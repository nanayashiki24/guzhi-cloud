# -*- coding: utf-8 -*-
"""同构实战案例检索（纯 Python，0 LLM）：按商业拓扑与定价权而非申万行业匹配案例卡。"""
from __future__ import annotations

from typing import Optional

from .case_library import load_cases


def _f_pre(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float('inf') else None
    except (TypeError, ValueError):
        return None

# topology / pricing_power → 典型案例 ID（仅作精排先验权重，最终以打分排序）
_TOPO_CASE_BOOST = {
    "T1": ["muyuan_2023", "litong_2026", "penghui_2025", "tianqi_2022", "xinwufeng_2023", "luxshare_2021"],
    "T2": [],
    "T3": [],
    "T4": ["cambricon_2025", "baic_2024"],
    "T5": ["yili_2023", "luxshare_2021", "tianqi_2022"],
    "T6": ["shuangxing_2024", "sensetime_2024", "guosheng_2024"],
    "BRIDGE": ["nanji_2022", "changan_2024", "vanke_2024", "gree"],
}

_PP_CASE_BOOST = {
    "monopoly_brand": ["yili_2023"],
    "differentiated_leader": ["luxshare_2021", "penghui_2025", "litong_2026", "shenghong_2025"],
    "toll_spread_processor": ["cosco_special_2024", "tianqi_2022"],
    "oem_contract_mfg": ["luxshare_2021"],
    "commodity_cyclical": ["muyuan_2023", "tianqi_2022", "xinwufeng_2023", "cosco_2021"],
    "scarce_frontier": ["cambricon_2025"],
}


def retrieve_cases(topology_hint: str = "", pricing_power_hint: str = "",
                   loss_hint: bool = False, high_debt_hint: bool = False, top_k: int = 2) -> list:
    cases = load_cases()
    scores: dict[str, int] = {}
    for t, ids in _TOPO_CASE_BOOST.items():
        for rank, cid in enumerate(ids):
            scores[cid] = scores.get(cid, 0) + (18 - rank * 2 if t == topology_hint else 0)
    for pp, ids in _PP_CASE_BOOST.items():
        for rank, cid in enumerate(ids):
            if pp == pricing_power_hint:
                scores[cid] = scores.get(cid, 0) + (12 - rank)
    if loss_hint:
        for c in cases:
            if c.topology in ("T6", "T4"):
                scores[c.id] = scores.get(c.id, 0) + 8
            if c.id in ("sensetime_2024", "shuangxing_2024", "cambricon_2025"):
                scores[c.id] = scores.get(c.id, 0) + 6
    if high_debt_hint:
        scores["vanke_2024"] = scores.get("vanke_2024", 0) + 8
        scores["gree"] = scores.get("gree", 0) + 6
    ranked = sorted(cases, key=lambda c: (-scores.get(c.id, 0), c.id))
    # 同结构优先：保证最高分的两个不同案例
    picked = []
    for c in ranked:
        if scores.get(c.id, 0) <= 0 and len(picked) >= 1:
            break
        if c.target_type not in ("stock", "hk_stock"):
            continue
        picked.append(c)
        if len(picked) >= top_k:
            break
    return picked[:top_k]


def format_case_cards(cases: list, max_chars: int = 1500) -> str:
    lines = ["【解构前置同构原案例（按客观财务画像匹配，作建模参照；与本案底座事实冲突时以本案事实为准）】"]
    for c in cases:
        kw = "、".join(c.formula_keywords[:5])
        br = c.buy_rule or {}
        buy_txt = f"买点规则：{br.get('type')} 折扣/区间 {br.get('discount') or br.get('buy_mcap_range_yi') or br.get('buy_price_yuan_low')}" if br else "原文未给机械买点"
        disc = "；".join(c.discrepancy_notes[:1])[:80]
        lines.append(f"- {c.name}（{c.topology}/{c.pricing_power}）：{c.author_case[:160]} | 结果：{c.author_stated_result[:110]} | {buy_txt}")
        if disc:
            lines.append(f"  口径注意：{disc} | 关键词：{kw}")
    out = "\n".join(lines)
    return out[:max_chars]



def retrieve_cases_pre_deconstruct(raw_data: dict, forensics: dict, top_k: int = 3, profile=None) -> list:
    """B1：解构前纯 Python 客观财务画像 → 同构原案例 Top-k（0 LLM，含 supplementary_cases）。

    覆盖 6 类画像：
    1) 亏损+重资产高净债 → 万科/双星（含债还债年数+扣存货资产底）；
    2) 亏损+净现金/轻资产科技 → 商汤/寒武纪（区分 T6 资产底 vs T4 稀缺缺口）；
    3) 高股息+高 FCF 转化+低增速消费/公用 → 伊利/格力（类债分红 vs 成熟制造低 PE）；
    4) 单一实物大宗/毛利率周期巨震（5 年极差>15pp） → 牧原/天齐/海控；
    5) 大客户集中制造/低毛利组装（毛利率<18%） → 立讯；
    6) 单季扣非高增>40% + 产能扩张 → 利通/胜宏/新五丰。
    """
    cases = [c for c in load_cases(include_supplementary=True) if c.target_type in ("stock", "hk_stock")]
    by_id = {c.id: c for c in cases}
    scores: dict[str, float] = {}

    def _add(ids, base_pts):
        for rank, cid in enumerate(ids):
            if cid in by_id:
                scores[cid] = scores.get(cid, 0.0) + max(1.0, float(base_pts) - rank * 2.0)

    fx = forensics or {}
    q = raw_data.get("quote") or {}
    p = raw_data.get("profile") or {}
    hl = raw_data.get("highlight") or {}
    fin = raw_data.get("finance") or {}
    ttm = _f_pre(fx.get("ttmNetProfit"))
    if ttm is None:
        ttm = _f_pre((fin.get("ttm") or {}).get("net_profit"))
    eq = _f_pre(fx.get("parentEquity"))
    if eq is None:
        b0 = (fin.get("balance") or [{}])[0] if isinstance(fin.get("balance"), list) and fin.get("balance") else {}
        eq = _f_pre(b0.get("parent_equity"))
    nibd = _f_pre(fx.get("netIbDebt"))
    lev = (nibd / eq) if (nibd is not None and eq and eq > 0) else None
    div_y = _f_pre(q.get("dividend_yield"))
    if div_y is None and profile is not None:
        try:
            div_y = _f_pre((getattr(profile, "derived", {}) or {}).get("dividend_yield"))
        except Exception:
            div_y = None
    if div_y is None:
        div_y = _f_pre((fin.get("dividend_yield")))
    fcf_conv = _f_pre(fx.get("fcfConversion"))
    rev_yoy = _f_pre(fx.get("latestQuarterRevenueYoy"))
    if rev_yoy is None:
        qs = fin.get("quarterly") or []
        if qs and isinstance(qs[0], dict):
            rev_yoy = _f_pre(qs[0].get("revenue_yoy_q"))
    ded_yoy = _f_pre(fx.get("latestQuarterDeductYoy"))
    if ded_yoy is None:
        qs = fin.get("quarterly") or []
        if qs and isinstance(qs[0], dict):
            ded_yoy = _f_pre(qs[0].get("deduct_yoy_q"))
    gm_now = _f_pre(fx.get("latestQuarterGrossMargin")) or _f_pre(fx.get("currentGrossMarginYtd"))
    gm5 = _f_pre(fx.get("annualGrossMarginMedian5"))
    ann_gms = [_f_pre(a.get("gross_margin")) for a in (fin.get("annual") or [])[:5] if isinstance(a, dict)]
    ann_gms = [x for x in ann_gms if x is not None]
    gm_range5 = (max(ann_gms) - min(ann_gms)) if len(ann_gms) >= 2 else None
    ind = str(p.get("industry") or "") + " " + " ".join(str(x) for x in (hl.get("industry_l3") or []))

    # 1) 亏损 + 重资产高净债
    if ttm is not None and ttm < 0 and lev is not None and lev > 0.7:
        _add(["vanke_2024", "shuangxing_2024", "guosheng_2024"], 34)
    elif ttm is not None and ttm < 0 and (fx.get("debtRiskFlag") or (lev is not None and lev > 0.5)):
        _add(["shuangxing_2024", "vanke_2024"], 22)
    # 2) 亏损 + 净现金/轻资产科技
    if ttm is not None and ttm < 0 and nibd is not None and nibd < 0:
        _add(["sensetime_2024", "cambricon_2025", "baic_2024"], 32)
    elif ttm is not None and ttm < 0 and any(k in ind for k in ("软件", "半导体", "电子", "计算机", "通信", "医药", "传媒")):
        _add(["sensetime_2024", "cambricon_2025"], 22)
    # 3) 高股息 + 高 FCF 转化 + 低增速消费/公用
    if div_y is not None and div_y >= 3.0 and (fcf_conv is not None and fcf_conv >= 0.7) and (rev_yoy is None or rev_yoy < 12.0):
        _add(["yili_2023", "gree"], 30)
        if any(k in ind for k in ("家电", "白电", "空调", "厨电", "小家电")):
            _add(["gree"], 14)
            _add(["yili_2023"], 4)
        else:
            _add(["yili_2023"], 10)
            _add(["gree"], 4)
    # 4) 周期品 / 毛利率 5 年巨震 >15pp
    cyc_kw = ("养殖", "畜牧", "农林", "有色", "煤炭", "钢铁", "化工", "化学", "航运", "石油", "采矿", "锂", "农", "猪", "饲料")
    if any(k in ind for k in cyc_kw) or (gm_range5 is not None and gm_range5 > 15.0):
        _add(["muyuan_2023", "tianqi_2022", "cosco_2021", "xinwufeng_2023", "cosco_special_2024"], 26)
        if gm_range5 is not None and gm_range5 > 15.0:
            _add(["muyuan_2023", "tianqi_2022", "cosco_2021"], 8)
    # 5) 低毛利/组装制造/大客户集中
    if (gm_now is not None and gm_now < 18.0) or (gm5 is not None and gm5 < 18.0) or any(k in ind for k in ("电子", "元件", "消费电子", "汽车零部件", "零部件", "代工", "组装", "制造", "设备")):
        _add(["luxshare_2021", "changan_2024"], 24)
    # 6) 高增扩产
    if (ded_yoy is not None and ded_yoy > 40.0) or (rev_yoy is not None and rev_yoy > 35.0):
        _add(["litong_2026", "shenghong_2025", "xinwufeng_2023", "penghui_2025", "catl_2021"], 24)

    ranked = sorted(cases, key=lambda c: (-scores.get(c.id, 0.0), c.id))
    picked = [c for c in ranked if scores.get(c.id, 0.0) > 0][:top_k]
    if len(picked) < top_k:
        _fallback_ids = ("vanke_2024", "shuangxing_2024", "sensetime_2024", "cambricon_2025") if (ttm is not None and ttm < 0) else ("muyuan_2023", "yili_2023", "luxshare_2021", "vanke_2024", "sensetime_2024")
        for cid in _fallback_ids:
            c = by_id.get(cid)
            if c and c not in picked:
                picked.append(c)
            if len(picked) >= top_k:
                break
    return picked[:top_k]



# ---------------------------------------------------------------------------
# V4：9 维财务特征向量检索（纯财务特征，不依赖申万行业名）
# ---------------------------------------------------------------------------

def _clip01(x):
    return max(0.0, min(1.0, float(x))) if isinstance(x, (int, float)) else 0.0


def _company_feature_vector(raw_data: dict, forensics: dict) -> list[float]:
    """从底座/forensics 构造 9 维归一化财务特征向量（与案例 feature_vector 同语义）。"""
    fx = forensics or {}
    fin = (raw_data or {}).get("finance") or {}
    ttm = _f_pre(fx.get("ttmNetProfit"))
    if ttm is None:
        ttm = _f_pre(((fin.get("ttm") or {}).get("net_profit")))
    loss = 1.0 if (ttm is not None and ttm < 0) else 0.0
    gm = _f_pre(fx.get("currentGrossMarginYtd")) or _f_pre(fx.get("annualGrossMarginMedian5"))
    if gm is None:
        ann = fin.get("annual") or []
        if ann and isinstance(ann[0], dict):
            gm = _f_pre(ann[0].get("gross_margin"))
    dim_gm = _clip01((gm or 0.0) / 100.0)
    gm_series = []
    for a in (fin.get("annual") or [])[:4]:
        if isinstance(a, dict) and _f_pre(a.get("gross_margin")) is not None:
            gm_series.append(_f_pre(a.get("gross_margin")))
    gm_series = list(reversed(gm_series))
    gm_slope_norm = 0.0
    if len(gm_series) >= 2:
        slope = (gm_series[-1] - gm_series[0]) / max(1, len(gm_series) - 1)
        gm_slope_norm = max(-1.0, min(1.0, slope / 10.0))
    else:
        tr = fx.get("gm3yTrajectory")
        if isinstance(tr, dict) and tr.get("slope_pp_per_year") is not None:
            gm_slope_norm = max(-1.0, min(1.0, float(tr["slope_pp_per_year"]) / 10.0))
    ded_yoy = _f_pre(fx.get("latestQuarterDeductYoy"))
    if ded_yoy is None:
        qs = fin.get("quarterly") or []
        if qs and isinstance(qs[0], dict):
            ded_yoy = _f_pre(qs[0].get("deduct_yoy_q"))
    dim_growth = max(-1.0, min(1.0, (ded_yoy or 0.0) / 100.0))
    # 联营/投资收益占比
    assoc_ratio = 0.0
    pp = fx.get("profitPurity")
    if isinstance(pp, dict):
        assoc_ratio = _clip01((_f_pre(pp.get("associateShareOfProfit")) or 0.0) / 100.0)
    else:
        pe0 = (fin.get("profit_extra") or [{}])[0] if isinstance(fin.get("profit_extra"), list) and fin.get("profit_extra") else {}
        inc0 = (fin.get("income") or [{}])[0] if isinstance(fin.get("income"), list) and fin.get("income") else {}
        j = _f_pre(pe0.get("invest_joint_income")) if isinstance(pe0, dict) else None
        np0 = _f_pre(inc0.get("net_profit")) if isinstance(inc0, dict) else None
        if j is not None and np0 and np0 > 0:
            assoc_ratio = _clip01(j / np0)
    # 分部毛利率极差
    seg_range = 0.0
    sd = (raw_data or {}).get("segment_detail") or {}
    if isinstance(sd, dict):
        hist = sd.get("segment_history") or []
        if hist and isinstance(hist[0], dict):
            gms = [_f_pre(it.get("gross_margin")) for it in (hist[0].get("items") or []) if isinstance(it, dict)]
            gms = [x for x in gms if x is not None]
            if len(gms) >= 2:
                seg_range = min(1.0, (max(gms) - min(gms)) / 100.0)
    # 境内外增速差
    region_diff = 0.0
    if isinstance(sd, dict):
        rs = sd.get("region_split")
        if isinstance(rs, dict) and rs.get("overseas_yoy_minus_domestic_yoy") is not None:
            region_diff = max(-1.0, min(1.0, float(rs["overseas_yoy_minus_domestic_yoy"]) / 100.0))
    # 杠杆（优先扣合同负债真实负债率，退化到净有息债/权益）
    lev = fx.get("exContractDebtRatio")
    if lev is None:
        b0 = (fin.get("balance") or [{}])[0] if isinstance(fin.get("balance"), list) and fin.get("balance") else {}
        if isinstance(b0, dict):
            tl = _f_pre(b0.get("total_liabilities"))
            ta = _f_pre(b0.get("total_assets"))
            cl = _f_pre(b0.get("contract_liab")) or 0.0
            if tl is not None and ta is not None and ta - cl > 0:
                lev = (tl - cl) / (ta - cl)
    if lev is None:
        lev = fx.get("ibToEquity")
    if lev is None:
        eq = _f_pre(fx.get("parentEquity"))
        nd = _f_pre(fx.get("netIbDebt"))
        if eq and eq > 0 and nd is not None:
            lev = nd / eq
    dim_lev = max(-1.5, min(1.5, float(lev or 0.0)))
    fcf_conv = _f_pre(fx.get("fcfConversion"))
    dim_fcf = max(-1.0, min(1.5, float(fcf_conv if fcf_conv is not None else 0.5)))
    return [loss, dim_gm, gm_slope_norm, dim_growth, assoc_ratio, seg_range, region_diff, dim_lev, dim_fcf]


def _cosine_weighted(a: list[float], b: list[float]) -> float:
    weights = [1.4, 1.0, 1.2, 1.0, 1.0, 0.8, 0.8, 1.2, 1.0]
    num = den_a = den_b = 0.0
    for i in range(9):
        av = float(a[i]) if i < len(a) else 0.0
        bv = float(b[i]) if i < len(b) else 0.0
        w = weights[i]
        num += w * av * bv
        den_a += w * av * av
        den_b += w * bv * bv
    if den_a <= 1e-12 or den_b <= 1e-12:
        return 0.0
    return num / ((den_a ** 0.5) * (den_b ** 0.5))


def retrieve_case_minds(raw_data: dict, forensics: dict, top_k: int = 3) -> list:
    """V4：按 9 维财务特征向量（非行业词）检索最同构原案例思维卡。"""
    cases = [c for c in load_cases(include_supplementary=True)
             if c.target_type in ("stock", "hk_stock")]
    vec = _company_feature_vector(raw_data or {}, forensics or {})
    scored = []
    for c in cases:
        cv = list(c.feature_vector) if getattr(c, "feature_vector", None) else []
        if len(cv) < 9:
            continue
        # 亏损股禁止被高股息/稳态现金牛案例高分匹配（旧 bug 的结构性防线）
        if vec[0] >= 0.99 and cv[0] < 0.5:
            sim = _cosine_weighted(vec, cv) - 0.25
        else:
            sim = _cosine_weighted(vec, cv)
        scored.append((sim, c.id, c))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [x[2] for x in scored[:max(1, top_k)]]


def format_case_mind_cards(cases: list, max_chars: int = 1600) -> str:
    lines = ["【同构原案例思维卡（按9维财务特征匹配，只作“原作者怎么找锚/去水分”的启发；与本案底座事实冲突时以本案事实为准）】"]
    for c in cases:
        lines.append(
            f"- {c.name}（{c.id}）：异动={str(getattr(c, 'anomaly_trigger', '') or c.author_case)[:90]} | "
            f"查证={str(getattr(c, 'evidence_hunted', '') or '')[:90]} | "
            f"假设锚定={str(getattr(c, 'assumption_rule', '') or '')[:100]} | "
            f"否决/退出={str(getattr(c, 'veto_or_exit', '') or '')[:70]}"
        )
    return "\n".join(lines)[:max_chars]
