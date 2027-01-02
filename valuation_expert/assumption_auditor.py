# -*- coding: utf-8 -*-
"""隐含假设审计器（纯 Python，0 LLM）。

每条规则显式标注 `origin`：
- `"author_case"`：有语料实战案例直接依据（牧原 0.9 少数股东/0.9 折扣、新五丰单季线性兑现门禁、
  立讯代工 10–15PE、天齐/牧原 10PE 周期、寒武纪 50PE 靠猜 reference、伊利分红÷国债等）；
- `"system"`：系统为防胡拍设置的分档或容差（如 0.8 中间折扣档、5% 均值回归容差、运行率取中点均值），
  输出报告与审计日志里明确区分，绝不把系统阈值伪装成作者原话。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional

from .formula_engine import FACT_SOURCE_TYPES, PROXY_SOURCE_TYPES, unit_group, revenue_factor_yi

# 生态位 PE 矩阵：字段 origin 标明该边界是否有作者案例直接背书
# 生态位 PE 硬边界： (low_hard_band, base_hard_band, high_hard_band, origin, note)
# 语义修正（2027-01-01）：三档各自限制在各自合理带内，但**允许在同带内自选**（如代工 low∈[10,12], base∈[10,13], high∈[12,15]）——
# 更合理的方式是限制全局硬区间与单调性：统一用 (abs_min, abs_max, origin, note)，保持 low<=base<=high 即可，
# 不把作者给的 10/10/10 强行拉成 8/10/10。
ECO_PE_HARD = {
    "oem_contract_mfg": (10.0, 15.0, "author_case", "立讯代工案例 10–15PE"),
    "commodity_cyclical": (7.0, 12.0, "author_case", "牧原/天齐正常化 10PE 中枢（7–12 周期带）"),
    "toll_spread_processor": (5.0, 15.0, "author_case", "海特 5–10PE、天齐/周期 10PE、南极下行期 15PE（综合带 5–15）"),
    "differentiated_leader": (9.0, 30.0, "system", "差异化成长基础硬带 9–30（仅防极小值算术异常，不替业绩下滑公司抬下限；按生命周期动态封顶）"),
    "monopoly_brand": (10.0, 25.0, "system", "成熟品牌参考硬带 10–25（系统护栏，需与分红÷国债交叉）"),
    "scarce_frontier": (40.0, 60.0, "author_case", "寒武纪 50PE 稀缺赛道情景（40–60，作者标注靠猜）"),
}


def _f(v) -> Optional[float]:
    try:
        if v is None:
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _is_fact_source(s: str) -> bool:
    return str(s or "") in FACT_SOURCE_TYPES


def _pe_is_int_bound(bnd: tuple[float, float]) -> list:
    a, b = bnd
    return [round(a, 2), round(b, 2)]


def _norm_source_type(raw: str) -> str:
    s = str(raw or "").strip().lower()
    mapping = {
        "official": "company_ir", "official_ir": "company_ir", "derived": "assumption",
        "media": "industry_data", "rumor": "unverified_plan", "base": "fact_base",
        "derived_base": "fact_base", "proxy": "competitor_proxy",
    }
    return mapping.get(s, s or "assumption")


def _fmt_t(x: float) -> str:
    x = float(x)
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    ax = abs(x)
    if ax >= 1.0:
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{x:.4g}"


def _pe_tiers_audit(pe_in: dict, abs_min: float, abs_max: float, notes, label: str, origin: str) -> dict:
    """只把越出生态位绝对硬区间的档位拉回边界，保持区间内输入原值不动（不强行替作者选倍数）。"""
    p_in = pe_in or {}
    lo = _f(p_in.get("low"))
    ba = _f(p_in.get("base"))
    hi = _f(p_in.get("high"))
    if lo is None and ba is None and hi is None:
        lo, ba, hi = abs_min, (abs_min + abs_max) / 2.0, abs_max
    else:
        vals = [x for x in (lo, ba, hi) if x is not None]
        lo = lo if lo is not None else min(vals)
        ba = ba if ba is not None else (lo + (hi if hi is not None else lo)) / 2.0
        hi = hi if hi is not None else max(vals)
    nlo = _clamp(lo, abs_min, abs_max)
    nba = _clamp(ba, abs_min, abs_max)
    nhi = _clamp(hi, abs_min, abs_max)
    nlo, nba, nhi = sorted([nlo, nba, nhi])
    changed = (abs(nlo - lo) > 1e-6 or abs(nba - ba) > 1e-6 or abs(nhi - hi) > 1e-6)
    notes.append({
        "origin": origin,
        "text": f"{'按生态位硬区间调整' if changed else '核验通过'} {label} PE：原 {_fmt_t(lo)}/{_fmt_t(ba)}/{_fmt_t(hi)} → {_fmt_t(nlo)}/{_fmt_t(nba)}/{_fmt_t(nhi)}（硬边界 {abs_min:g}–{abs_max:g}）",
    })
    return {"low": round(nlo, 2), "base": round(nba, 2), "high": round(nhi, 2)}


def audit_blueprint(blueprint: dict, forensics: dict, profile=None, raw_data: Optional[dict] = None) -> dict:
    bp = copy.deepcopy(blueprint or {})
    forensics = forensics or {}
    rules: list[dict] = []
    gaps: list[str] = []
    trigger_hints: list[str] = []
    status_cap = "reliable"  # 状态上限（规则只会往 reference_only / insufficient 收紧）

    def _rule(origin: str, code: str, detail: str, effect: str = ""):
        rules.append({"origin": origin, "code": code, "detail": detail, "effect": effect})

    units = bp.get("business_units") or []
    if not units:
        return {
            "blueprint": bp, "status": "insufficient_anchor", "actionable_buy": False,
            "safety_discount": 0.7, "minority_ratio": 0.0, "rules": rules,
            "notes": ["解构结果为空，不生成估值区间"], "gaps": ["业务解构为空，缺少可验证主透镜"],
            "trigger_hints": [],
        }

    # 纯资产参考底模式（T6）直接判信息不足（无利润锚，只看资产参考底，绝不用利润×PE硬拍）
    if units and all(u.get("topology") == "T6" for u in units):
        _rule("author_case", "T6_ASSET_ONLY", "采用纯资产参考底模式：无可靠利润预测锚，不生成盈利目标市值（商汤/双星案例口径）", "insufficient_anchor")
        return {
            "blueprint": bp, "status": "insufficient_anchor", "actionable_buy": False,
            "safety_discount": 0.7, "minority_ratio": _f(forensics.get("minorityRatioEst")) or 0.0,
            "rules": rules, "notes": ["纯资产参考底模式：信息不足，不给盈利目标市值，仅展示资产参考底"],
            "gaps": ["主业盈利前景不明（缺少可验证盈利锚），仅展示资产参考底，不构成目标价"],
            "trigger_hints": [],
        }

    # ---- 1. 画饼规划资金承载力红旗（国晟案例定性打假 + system 软阈值，不冒充作者公式）----
    unverified_plan_units = 0
    for u in units:
        for v in (u.get("variables") or []):
            v["source_type"] = _norm_source_type(v.get("source_type"))
            st = v.get("source_type")
            # 若带 quote 但未经 quote 校验（防幻觉未通过）一律降为 unverified_text
            if v.get("quote_verified") is False:
                st = v["source_type"] = "unverified_text"
                _rule("system", "QUOTE_UNVERIFIED",
                      f"变量 {v.get('label')} 的数值未能在原句引文中核验，不作为可靠输入", "reference_only")
                status_cap = _min_status(status_cap, "reference_only")

    # ---- 2. 新五丰进度兑现门禁（销量/产能类未兑现规划目标不得直接进 base）----
    run_rate_hints = bp.get("run_rate_hints") or {}
    for u in units:
        if u.get("role") == "pass_through_trade" or u.get("topology") == "T5":
            continue
        for v in (u.get("variables") or []):
            lbl = str(v.get("label") or "") + str(v.get("id") or "")
            ug = unit_group(v.get("unit") or "")
            is_vol_like = (ug == "volume" and ("吨" in str(v.get("unit")) or "头" in str(v.get("unit"))
                           or "辆" in str(v.get("unit")) or "P" in str(v.get("unit")) or "GW" in str(v.get("unit"))
                           or "GWh" in str(v.get("unit")) or "台" in str(v.get("unit")) or "TEU" in str(v.get("unit")))
                           or re.search(r"销量|产量|出栏|产能|交付|出货", lbl))
            if not is_vol_like:
                continue
            st = v.get("source_type")
            rr = _f(run_rate_hints.get(v["id"])) or _f(v.get("run_rate"))
            target_lo = _f(v.get("low"))
            target_hi = _f(v.get("high"))
            target_ba = _f(v.get("base"))
            if st == "unverified_plan" and rr is not None and rr > 0 and target_ba is not None and target_ba > rr * 1.05:
                # 作者案例规则（新五丰）：保守线性外推作下限（锁 bear），未兑现高目标放上限（bull）
                new_low = round(rr, 4)
                new_high = max(target_hi or target_ba, target_ba)
                # system 规则：取上下限中点作中枢（明确标 system，不冒充新五丰主观平衡点90亿）
                new_base = round((new_low + new_high) / 2.0, 4)
                old_t = (v.get("low"), v.get("base"), v.get("high"))
                v["low"], v["base"], v["high"] = new_low, new_base, new_high
                _rule("author_case", "RUN_RATE_GATE",
                      f"新五丰进度兑现规则：{v.get('label')} 规划目标未兑现，原三档 {old_t} → 下沿锁单季年化 {new_low}、上沿保留规划 {new_high} 作 bull",
                      "bear_lock_and_reference")
                _rule("system", "RUN_RATE_MIDPOINT",
                      f"{v.get('label')} 中枢取保守下限与规划上限的系统均值 {new_base}（系统取中规则，非作者指定数值）")
                status_cap = _min_status(status_cap, "reference_only")
                trigger_hints.append(
                    f"{u.get('name', '')}{v.get('label')}：后续季报/月报实际进度需达到全年规划节奏（年化不低于 {round(target_ba,1)} 方向）方可上调中枢；当前保守年化基数为 {new_low}")

    # ---- 3a. 周期品正常价格锚（牧原作者口径 + 外部均衡价经济学逻辑：均衡价由市场历史周期均价决定，不由单家公司成本决定！）----
    # 逻辑：正常猪价/铜价/煤价锚取“公司近 4 个完整年度营业收入中位数 ÷ 当前年化销量”反推的历史实现均价带（波动 ±8%）。
    # 这样低成本龙头在均衡价下赚超额价差（如成本 11.4 赚 3 元），高成本企业（成本 18 元）在均衡价下少赚甚至亏损，
    # 彻底消除“自身成本×1.35 导致成本越烂毛利越高”的逆向激励。
    # 计算年化销量：
    def _annual_vol_base_for_unit(u_obj: dict):
        for vv in (u_obj.get("variables") or []):
            _vu = str(vv.get("unit") or "")
            if unit_group(_vu) == "volume" and _f(vv.get("base")) and _f(vv.get("base")) > 0 and "体重" not in str(vv.get("label") or "") and "成本" not in str(vv.get("label") or ""):
                _vb = float(vv["base"])
                _qtxt = str(vv.get("source_quote") or "") + str(vv.get("label") or "") + str(vv.get("period") or "")
                if re.search(r"(第[一二三四1-4]季度|Q[1-4]|季度)", _qtxt) and "累计" not in _qtxt and "年化" not in str(vv.get("label") or ""):
                    _vb *= 4.0
                return _vb, _vu
        return None, ""

    _fin_annual = (((raw_data or {}).get("finance") or {}).get("annual")) or []
    _ann_revs_all = sorted([_f(a.get("revenue")) for a in _fin_annual[:4] if isinstance(a, dict) and _f(a.get("revenue")) and _f(a.get("revenue")) > 0])

    for u in units:
        if str(u.get("pricing_power") or bp.get("pricing_power")) != "commodity_cyclical" or u.get("topology") != "T1":
            continue
        cost_v = next((v for v in u.get("variables") or [] if v.get("var_role") == "cost" or "成本" in str(v.get("label"))), None)
        pr_v = next((v for v in u.get("variables") or [] if v.get("var_role") == "price" or ("价" in str(v.get("label")) and "%" not in str(v.get("unit") or "") and v is not cost_v)), None)
        if not cost_v or not pr_v:
            continue
        c_base = _f(cost_v.get("base"))
        p_base = _f(pr_v.get("base"))
        if not c_base or c_base <= 0 or p_base is None:
            continue
        if p_base < c_base * 1.05:
            spot_price = p_base
            pr_v["_orig_high_for_eq"] = _f(pr_v.get("high")) or p_base
            # 计算外部均衡价中枢：优先用“近4年营收中位数 ÷ 年化销量”推历史实现均价；推不出时用当前价的周期恢复参照（仍不与自身成本挂钩）
            _eq_price = None
            _vb, _vu = _annual_vol_base_for_unit(u)
            if _ann_revs_all and _vb and _vu and _vb > 0:
                _m = len(_ann_revs_all) // 2
                _med_rev_yi = _ann_revs_all[_m] if len(_ann_revs_all) % 2 else (_ann_revs_all[_m - 1] + _ann_revs_all[_m]) / 2.0
                # 用全公司历史营收中位数作分子（出栏量是生产端总量，F9 对外收入占比扣除了自宰自销内部抵消，乘占比会导致均价折半失真！）
                # 若业务分部有纯外部贸易杂质（如商贸占比极高），分部毛利率若显著低于合并则此处仅适用于大宗生产主业
                _rev_for_eq = _med_rev_yi
                try:
                    from .formula_engine import revenue_factor_with_weight as _rfw_eq
                    _fp_eq, _ = _rfw_eq(_vu, str(pr_v.get("unit") or ""), _f(u.get("weight_kg")) or 0.0)
                    if _fp_eq and _vb * _fp_eq > 0:
                        _eq_price = _rev_for_eq / (_vb * _fp_eq)
                except Exception:
                    pass
            # 反推均衡价合理性校验：历史均价与当前现货价的比值通常处于 0.6~3.5 倍周期带内；若反推出极端失真值（如夹具营收占位 100 亿导致算成 1.2 元猪价），弃用该反推
            if _eq_price is not None and (spot_price <= 0 or _eq_price < spot_price * 0.8 or _eq_price > spot_price * 3.2):
                _eq_price = None
            if _eq_price is None or _eq_price <= 0:
                # 历史收入序列缺失时的兜底参照：只取价格变量自身原始输入的上沿/初值，绝不引用 c_base（避免成本越高估值价越高）！
                _p_hi_orig = _f(pr_v.get("_orig_high_for_eq")) or _f(pr_v.get("high")) or _f(pr_v.get("base")) or p_base
                # 兜底也与本公司成本 c_base 无关：只由现货价 spot_price 与原始价格三档上沿决定（消除任何 c_base 依赖）
                # 兜底采用作者牧原案例固定金额价差思路（L1082：猪价 20 − 成本 15.5 = 4.5 元/kg 固定价差），但乘以公司价格尺度：
                # 此处用“当前价格初值尺度”而非 c_base 比例，避免高成本抬价；取现货价的 1.65 倍作为周期恢复中枢
                _eq_price = max(spot_price * 1.65, _p_hi_orig)
            # 均衡价三档：中枢±8% 窄幅波动带（贴近作者 20–22 元均衡波动带宽度，区间宽度约 1.6–1.9x）
            pr_v["low"] = round(_eq_price * 0.94, 4)
            norm_price = round(_eq_price, 4)
            pr_v["base"] = norm_price
            pr_v["high"] = round(_eq_price * 1.08, 4)
            # 成本三档保持实测/合理成本 ±3% 窄幅（不因本公司成本高就把售价同步抬更高）
            cost_v["low"] = round(c_base * 0.97, 4)
            cost_v["base"] = round(c_base, 4)
            cost_v["high"] = round(c_base * 1.03, 4)
            cost_v["source_type"] = "assumption"
            # 销量若为非空，收敛到 ±5% 窄幅（避免量差与价差双重杠杆）
            for vv in (u.get("variables") or []):
                if (vv.get("var_role") == "qty" or unit_group(vv.get("unit") or "") == "volume") and vv not in (pr_v, cost_v):
                    vb = _f(vv.get("base"))
                    if vb and vb > 0 and "体重" not in str(vv.get("label") or ""):
                        vv["low"], vv["base"], vv["high"] = round(vb * 0.95, 4), vb, round(vb * 1.05, 4)
            # 周期中枢 PE 固定为 10（作者牧原口径，不随乐观扩张）
            pe_fix = 10.0
            u["pe"] = {"low": pe_fix, "base": pe_fix, "high": pe_fix}
            bp["_cycle_pe_fixed_val"] = pe_fix
            if bp.get("valuation_mode") not in ("sotp_pe", "dividend_bond"):
                bp["pe"] = {"low": pe_fix, "base": pe_fix, "high": pe_fix}
            pr_v["_spot_price_low_ref"] = spot_price
            pr_v["source_type"] = "assumption"
            pr_v["source_quote"] = (f"周期外部均衡价锚：按近4年历史实现收入中位数与当前销量推算的均衡均价约 {norm_price} {pr_v.get('unit','')}（波动带 {pr_v['low']}–{pr_v['high']}），"
                                    f"与单家成本 {c_base} 解耦（低成本者赚超额、高成本者少赚）；当期现货 {spot_price} 跌破成本不作永续锚")[:170]
            _rule("author_case", "CYCLE_NORMAL_PRICE",
                  f"周期均衡价由外部历史均价锚定（非自身成本加成）：中枢 {norm_price}，现价现货 {spot_price}、完全成本 {c_base} → 价差由公司成本竞争力决定",
                  "cycle_normalization")
            _rule("system", "CYCLE_NORM_BAND", "均衡价波动带取中枢 ±6~8%（系统代理参数），正常化价格情景标 reference_only")
            status_cap = _min_status(status_cap, "reference_only")
            gaps.append(f"当期售价（{spot_price}）低于完全成本（{c_base}）：估值区间按外部均衡均价 {norm_price} 推演，利润取决于公司成本竞争力而非成本加成，区间仅作周期参考")
            if _f(bp.get("minority_ratio_override")) is None and (_f(forensics.get("minorityRatioEst")) or 0.0) < 0.05 and "猪" in str(u.get("name") or "") + str(raw_data.get("name") or ""):
                bp["minority_ratio_override"] = 0.1

    # ---- 3. 高景气均值回归（天齐/牧原/海控案例：商品价格周期不做暴利永续 PE）----
    gm_med5 = _f(forensics.get("annualGrossMarginMedian5"))
    for u in units:
        pp = str(u.get("pricing_power") or bp.get("pricing_power") or "")
        if pp not in ("commodity_cyclical", "toll_spread_processor"):
            continue
        # 净利率变量：向近5年稳态净利率中枢收敛（用 TTM 净利率与 5 年毛利中位推算净利率中枢，或直接用 base_profit/营收）
        for v in (u.get("variables") or []):
            if unit_group(v.get("unit") or "") != "percent":
                continue
            lbl = str(v.get("label") or "")
            if "毛利" in lbl or "毛利率" in lbl:
                med = gm_med5
            else:
                # 用稳态净利率：有 margin_history_median 用，否则用近5年毛利中位的一半作经验下界？不硬造：只有显式给 net_margin_median5 时才收敛净利率
                med = _f(v.get("median_5y")) or _f((forensics or {}).get("netMarginMedian5"))
            ba = _f(v.get("base"))
            if med is not None and med > 0 and ba is not None and ba > med + 5.0:
                old = (v.get("low"), v.get("base"), v.get("high"))
                n_base = round(med * 1.05, 4)  # 5% 容差标 system
                n_high = round(min(_f(v.get("high")) or n_base * 1.2, n_base * 1.2), 4)
                v["base"], v["high"] = n_base, max(n_base, n_high)
                v["low"] = min(_f(v.get("low")) or n_base * 0.85, n_base * 0.9)
                _rule("author_case", "MARGIN_REVERSION",
                      f"周期/加工费品种高景气利润不得线性外推（天齐/牧原/海控口径）：{v.get('label')} base {old[1]} → {v['base']}（近5年中枢 {round(med,2)}）",
                      "cap_base_margin")
                _rule("system", "MARGIN_TOLERANCE", f"收敛容差取近5年中位上浮 5%（系统参数），当期高景气利润另在 PB 交叉透镜体现")

    # ---- 4. 生态位 PE 矩阵硬边界 ----
    val_mode = bp.get("valuation_mode") or "pe"
    deduct_yoy_q = _f(forensics.get("latestQuarterDeductYoy"))
    fast_growth = deduct_yoy_q is not None and deduct_yoy_q > 40

    def _audit_one_pe(pp: str, pe_in: dict, label: str) -> dict:
        abs_min, abs_max, origin, note = ECO_PE_HARD.get(pp, ECO_PE_HARD["differentiated_leader"])
        rule_code = "ECO_PE_DETAIL"
        base_in = _f((pe_in or {}).get("base"))
        if pp == "differentiated_leader" and fast_growth:
            # 高景气扩产档：保持重债 26x / 轻债 40x 分流规则
            _eq_pp = _f(forensics.get("parentEquity")) or 0.0
            _ibd_pp = _f(forensics.get("netIbDebt")) or 0.0
            _ib_eq_pp = (_ibd_pp / _eq_pp) if _eq_pp > 0 else 0.0
            _heavy_lev = bool(forensics.get("debtRiskFlag")) or _ib_eq_pp > 0.5
            if _heavy_lev:
                abs_min, abs_max = 15.0, 26.0
                origin = "system"
                rule_code = "HIGH_GROWTH_HEAVY_DEBT_PE_CAP"
                note = "高负债重资产扩产（净有息债/净资产>0.5 或触发高债红旗）：高增不享受轻资产 40PE，上限压至 26PE（origin=system）"
            else:
                abs_min, abs_max = 20.0, 40.0
                origin = "author_case"
                rule_code = "HIGH_GROWTH_CAPEX_PE"
                note = "利通/胜宏扩产高增案例 20–40PE（单季扣非增速>40%，且净有息债/净资产≤0.5、无高债红旗）"
        elif pp in ("differentiated_leader", "monopoly_brand"):
            _roic_pe = _f(forensics.get("roic")) or _f(forensics.get("roicTTM"))
            if _roic_pe is None:
                _inc_l = ((raw_data or {}).get("finance") or {}).get("income") or []
                if _inc_l and isinstance(_inc_l[0], dict):
                    _roic_pe = _f(_inc_l[0].get("roic"))
            _rev_y_pe = _f(forensics.get("latestQuarterRevenueYoy"))
            _ttm_pe = _f(forensics.get("ttmNetProfit"))
            _norm_pe = _f(forensics.get("normalProfitRef"))
            _decline = (
                (deduct_yoy_q is not None and deduct_yoy_q < -10.0)
                or (_rev_y_pe is not None and _rev_y_pe < 0 and _norm_pe is not None and _norm_pe > 0
                    and _ttm_pe is not None and _ttm_pe < _norm_pe * 0.95)
            )
            if _decline:
                # 业绩衰退档：只封上限，绝不抬下限；ROIC<8 再压至 14x
                abs_min = 8.0
                abs_max = 14.0 if (_roic_pe is not None and _roic_pe < 8.0) else 15.0
                origin = "system"
                rule_code = "MATURE_DECLINE_PE_CAP"
                note = f"业绩衰退档（单季扣非{deduct_yoy_q if deduct_yoy_q is not None else '—'}%、营收同比{_rev_y_pe if _rev_y_pe is not None else '—'}%、ROIC {_roic_pe if _roic_pe is not None else '—'}%）：PE 硬区间收敛为 8–{abs_max:g}，禁止对称硬下限抬轿"
            elif pp == "differentiated_leader":
                _mature_low = (
                    (_rev_y_pe is not None and _rev_y_pe < 10.0 and (deduct_yoy_q is None or deduct_yoy_q < 15.0))
                    or (_roic_pe is not None and _roic_pe < 10.0)
                )
                if _mature_low:
                    abs_min, abs_max = 9.0, 18.0
                    origin = "system"
                    rule_code = "MATURE_LEADER_PE_CAP"
                    note = f"存量成熟低增档（营收同比{_rev_y_pe if _rev_y_pe is not None else '—'}%、ROIC {_roic_pe if _roic_pe is not None else '—'}%）：PE 上限锁死 18x"
                else:
                    abs_min, abs_max = 12.0, 28.0
                    origin = "author_case"
                    rule_code = "STEADY_GROWTH_PE_BAND"
                    note = "稳健成长档 12–28（常规有增长且 ROIC≥10%）"
        if pp == "scarce_frontier":
            nonlocal status_cap
            status_cap = _min_status(status_cap, "reference_only")
        _pn: list[dict] = []
        pe_out = _pe_tiers_audit(pe_in, abs_min, abs_max, _pn, label, origin)
        # 衰退档原本虚高（base > 13.5）→ 收敛至 10/12/14 量级
        if rule_code == "MATURE_DECLINE_PE_CAP" and base_in is not None and base_in > 13.5:
            _lo = max(abs_min, min(pe_out["low"], 10.0))
            _ba = max(_lo, min(pe_out["base"], 12.0))
            _hi = max(_ba, min(pe_out["high"], abs_max, 14.0))
            pe_out = {"low": round(_lo, 2), "base": round(_ba, 2), "high": round(_hi, 2)}
            _pn.append({"origin": "system", "text": f"{label} 原 PE 虚高（base {base_in} > 13.5）按 MATURE_DECLINE_PE_CAP 收敛为 {_lo}/{_ba}/{_hi}"})
        for _item in _pn:
            _rule(_item["origin"], "ECO_PE_DETAIL", _item["text"])
        if rule_code != "ECO_PE_DETAIL":
            _rule(origin if rule_code in ("STEADY_GROWTH_PE_BAND", "HIGH_GROWTH_CAPEX_PE") else "system",
                  rule_code, f"{label} PE 生命周期门禁 {rule_code}：硬边界 {abs_min:g}–{abs_max:g} → {pe_out['low']}/{pe_out['base']}/{pe_out['high']}")
        pe_out["_origin"] = origin
        pe_out["_rule_note"] = note
        if origin == "system":
            pe_out["_origin"] = "system"
        return pe_out

    # 银行专属 PE 硬带（4–8PE，origin=system，对应 PB 资产质量锚而非消费品牌 12–25PE）
    _ind_bank_check = str(((raw_data or {}).get("profile") or {}).get("industry") or "")
    _is_bank_bp = ("银行" in _ind_bank_check) or bp.get("_skeleton_kind") == "bank_profit_pe" or any("银行" in str(u.get("name") or "") for u in units if u.get("role") == "core_cashcow")
    if _is_bank_bp:
        _pin_b = bp.get("pe") or {}
        bp["pe"] = {"low": round(max(4.0, min(8.0, float(_pin_b.get("low") or 5.0))), 2),
                    "base": round(max(4.5, min(8.0, float(_pin_b.get("base") or 6.0))), 2),
                    "high": round(max(5.0, min(8.0, float(_pin_b.get("high") or 7.5))), 2)}
        _rule("system", "BANK_PE_BAND", "银行股 PE 采用 4–8 倍保守区间（PB 交叉为主），不套消费品牌 12–25PE")
    pp_top = str(bp.get("pricing_power") or units[0].get("pricing_power") or "differentiated_leader")
    _any_unit_direct_mcap = any(u.get("output_is_mcap") for u in units)
    if _is_bank_bp and val_mode != "sotp_pe":
        _pin_b = bp.get("pe") or {}
        bp["pe"] = {"low": round(max(4.0, min(8.0, float(_pin_b.get("low") or 5.0))), 2),
                    "base": round(max(4.5, min(8.0, float(_pin_b.get("base") or 6.0))), 2),
                    "high": round(max(5.0, min(8.0, float(_pin_b.get("high") or 7.5))), 2)}
    elif (not _any_unit_direct_mcap and units[0].get("topology") != "T6"
            and val_mode not in ("direct_mcap", "event_mcap", "sotp_pe") and not (bp.get("valuation_mode") == "T5_div")):
        bp["pe"] = _audit_one_pe(pp_top, bp.get("pe") or {}, "主透镜")
    if val_mode == "sotp_pe":
        for u in units:
            if u.get("role") == "loss_drag":
                # 亏损拖累单元不按 PE 乘市值，其亏损通过 bridge_items 负向扣减
                continue
            pp_u = str(u.get("pricing_power") or pp_top)
            u["pe"] = _audit_one_pe(pp_u, u.get("pe") or {}, f"分部[{u.get('name')}]")
    for pe_v in ([bp.get("pe")] if bp.get("pe") else []) + ([u["pe"] for u in units if u.get("pe")] if val_mode == "sotp_pe" else []):
        pe_v.pop("_origin", None)
        pe_v.pop("_rule_note", None)

    # A1-3 含债真实企业倍数（EV True-PE）交叉封顶：非银行/非类债且净有息债占市值>25%
    try:
        _mcap_ev = _f(forensics.get("mcap"))
        _nibd_ev = _f(forensics.get("netIbDebt")) or 0.0
        _skip_ev = bool(_is_bank_bp) or val_mode in ("dividend_bond", "direct_mcap", "event_mcap") or (units and all(u.get("topology") == "T6" for u in units))
        if (not _skip_ev) and _mcap_ev and _mcap_ev > 0 and _nibd_ev > 0 and (_nibd_ev / _mcap_ev) > 0.25:
            _fp_est = 0.0
            for _u_ev in units:
                for _v_ev in (_u_ev.get("variables") or []):
                    if _v_ev.get("var_role") == "profit" or ("利润" in str(_v_ev.get("label") or "") and unit_group(str(_v_ev.get("unit") or "")) == "money"):
                        _b_ev = _f(_v_ev.get("base"))
                        if _b_ev is not None and _b_ev > 0:
                            _fp_est += _b_ev
            if _fp_est <= 0:
                _fp_est = _f(forensics.get("sustainableProfit")) or _f(forensics.get("normalProfitRef")) or _f(forensics.get("ttmNetProfit")) or 0.0
            _base_cap_ev = 0.0
            if val_mode == "sotp_pe":
                for _u_ev in units:
                    if _u_ev.get("role") == "loss_drag" or _u_ev.get("topology") == "T6":
                        continue
                    _peb_ev = _f((_u_ev.get("pe") or {}).get("base"))
                    _up_ev = 0.0
                    for _v_ev in (_u_ev.get("variables") or []):
                        if _v_ev.get("var_role") == "profit" or ("利润" in str(_v_ev.get("label") or "") and unit_group(str(_v_ev.get("unit") or "")) == "money"):
                            _b_ev = _f(_v_ev.get("base"))
                            if _b_ev is not None and _b_ev > 0:
                                _up_ev += _b_ev
                    if _peb_ev and _up_ev:
                        _base_cap_ev += _up_ev * _peb_ev
                _pe_hi_ev = max([_f((u.get("pe") or {}).get("high")) or 0.0 for u in units if u.get("pe")] or [15.0])
            else:
                _peb_ev = _f((bp.get("pe") or {}).get("base")) or 15.0
                _pe_hi_ev = _f((bp.get("pe") or {}).get("high")) or 15.0
                _base_cap_ev = _fp_est * _peb_ev
            if val_mode == "sotp_pe" and _base_cap_ev <= 0 and _fp_est > 0:
                # SOTP 的主分部为 T1/T2/T3 量价模型时没有 profit 变量，按规格用非亏损分部 pe.base 均值 × 前瞻归母利润兜底估算
                _pe_vals = []
                for _u_ev in units:
                    if _u_ev.get("role") == "loss_drag" or _u_ev.get("topology") == "T6":
                        continue
                    _pf_u = _f((_u_ev.get("pe") or {}).get("base"))
                    if _pf_u and _pf_u > 0:
                        _pe_vals.append(_pf_u)
                if _pe_vals:
                    _avg_pe = sum(_pe_vals) / len(_pe_vals)
                    _base_cap_ev = _fp_est * _avg_pe
                    _pe_hi_ev = max([_f((u.get("pe") or {}).get("high")) or 0.0 for u in units if u.get("pe")] or [_avg_pe * 1.25])
            if _fp_est > 0 and _base_cap_ev > 0:
                _ev_pe = (_base_cap_ev + _nibd_ev) / max(_fp_est, 0.01)
                if _ev_pe > _pe_hi_ev * 1.25:
                    _rule("system", "EV_TRUE_PE_DEBT_PENALTY",
                          f"含债真实回本倍数 {_ev_pe:.1f}x（中性市值{_base_cap_ev:.1f}亿+净有息债{_nibd_ev:.1f}亿）÷前瞻归母利润{_fp_est:.1f}亿 > 允许PE上限{_pe_hi_ev:g}x×1.25={_pe_hi_ev*1.25:.1f}x，按原作者全负债真实市盈率铁律降为 reference_only",
                          "reference_only")
                    status_cap = _min_status(status_cap, "reference_only")
                    gaps.append(f"含债真实回本倍数 {_ev_pe:.1f}x 超过权益 PE 上限容许带，需先验证偿债与再投资能力")
    except Exception:
        pass

    # 周期股 PE 不随景气扩张（作者牧原/天齐口径：高景气利润高时倍数反而该收敛，不能利润×高 PE 双重乐观）
    if pp_top == "commodity_cyclical" and bp.get("pe") and not bp.get("_cycle_pe_fixed_val") and val_mode != "sotp_pe" and not _any_unit_direct_mcap and _f((bp.get("pe") or {}).get("high")) and _f((bp.get("pe") or {}).get("low")) and (_f(bp["pe"]["high"]) - _f(bp["pe"]["low"])) / max(b0 := (_f(bp["pe"].get("base")) or 10.0), 1.0) > 0.12:
        pe0 = bp["pe"]
        b0 = _f(pe0.get("base")) or 10.0
        new_pe = {"low": 8.5, "base": round(min(10.5, max(9.5, b0)), 2), "high": 11.0}
        if abs(new_pe["high"] - new_pe["low"]) / max(new_pe["base"], 1) < (pe0["high"] - pe0["low"]) / max(pe0["base"], 1) - 0.15:
            _rule("author_case", "CYCLE_PE_NOT_EXPANDING", f"周期股倍数不随乐观情景扩张（牧原/天齐案例口径）：PE 三档收敛至 {new_pe['low']}/{new_pe['base']}/{new_pe['high']}")
        bp["pe"] = new_pe

    # 稀缺赛道强制 reference_only 与“情景假设推演”提示
    if pp_top == "scarce_frontier" or any(u.get("pricing_power") == "scarce_frontier" and u.get("role") != "pass_through_trade" for u in units):
        status_cap = _min_status(status_cap, "reference_only")
        _rule("author_case", "SCARCE_FRONTIER_REF", "稀缺赛道/终局推演（寒武纪案例口径）：作者明确标注“靠猜”，只能作情景参考、不给买点", "reference_only")
        gaps.append("核心增量依赖稀缺赛道空间与份额情景假设（作者同类案例明确标注靠猜），仅作参考区间、不作可执行买点")

    # ---- 5. 少数股东权益归属 ----
    mr_explicit = _f(bp.get("minority_ratio_override"))
    mr_fx = _f(forensics.get("minorityRatioEst")) or 0.0
    minor_ratio = mr_explicit if mr_explicit is not None else mr_fx
    minor_ratio = _clamp(minor_ratio, 0.0, 0.45)
    if mr_explicit is not None:
        _rule("author_case", "MINORITY_EXPLICIT", f"按案例/明示口径扣除少数股东 {round(minor_ratio*100,1)}%（如牧原 0.9 折算）")
    elif minor_ratio > 0.01:
        _rule("system", "MINORITY_FROM_BASE", f"按利润表实测少数股东损益占比折算归母权益：扣 {round(minor_ratio*100,2)}%")

    # ---- 6. 证据完备度决定状态（author_case 事实锚 vs 公开代理/假设）----
    missing_crit = []
    non_fact_reasons = []
    # 确定核心主驱动业务单元：优先级 core_cashcow > growth_engine > 其他；多个并列时取首个 T1/T2/T3 量价单元
    _non_t6_u = [u for u in units if u.get("topology") != "T6"]
    _core_u = None
    for _r_pref in ("core_cashcow", "growth_engine"):
        for _u_c in _non_t6_u:
            if _u_c.get("role") == _r_pref and _u_c.get("topology") != "T5":
                _core_u = _u_c
                break
        if _core_u is not None:
            break
    if _core_u is None and _non_t6_u:
        _core_u = _non_t6_u[0]

    secondary_missing_dropped = []
    for u in units:
        _is_core_unit = (u is _core_u) or (_core_u is not None and u.get("id") == _core_u.get("id")) or len(_non_t6_u) == 1
        kept_vars_u = []
        for v in (u.get("variables") or []):
            v_orig_crit = v.get("critical", True)
            st = v.get("source_type")
            val = v.get("base") if v.get("base") is not None else v.get("value")
            is_miss = (st in ("not_found", "unverified_text") or val is None)
            if is_miss:
                if _is_core_unit and v_orig_crit:
                    # 核心主驱动单元缺关键输入：考虑是否在 bridge_items 或利润底座可回退
                    missing_crit.append(f"{u.get('name', '')}-{v.get('label', v.get('id'))}")
                    kept_vars_u.append(v)
                else:
                    # 变量缺失：绝不能把已剔除的变量从变量表删掉而公式表达式仍引用它（会报未声明变量或错配剩余变量）。
                    # 处理：标记该变量缺失，稍后若公式表达式仍引用缺失变量，则整体剔除该非核心单元（主核心单元直接判 insufficient）。
                    secondary_missing_dropped.append(f"{u.get('name', '')}-{v.get('label', v.get('id'))}")
            else:
                kept_vars_u.append(v)
                if v_orig_crit and st not in FACT_SOURCE_TYPES:
                    non_fact_reasons.append(f"{v.get('label', v.get('id'))}（{st}）")
        # 若某次要业务单元的变量全部缺失（空了）：直接从 business_units 剔除该空壳单元（前提是不只剩这一个单元或剩余有非空可算单元）
        if not kept_vars_u and u.get("topology") != "T6" and (len(units) > 1 or _core_u is u):
            other_valid_u = [x for x in units if x is not u and any((vv.get("base") is not None) for vv in (x.get("variables") or [])) and x.get("topology") != "T6"]
            if other_valid_u and not _is_core_unit:
                u["_drop_empty_unit"] = True
        u["variables"] = kept_vars_u
    # 额外检查：若某个非核心单元的表达式引用了 base 为 None 的变量（缺失变量），整个非核心单元剔除，不混拼初值
    _final_units = []
    for u in units:
        if u.get("_drop_empty_unit"):
            continue
        _is_core = (_core_u is not None and u.get("id") == _core_u.get("id")) or len([x for x in units if x.get("topology") != "T6"]) <= 1
        if u.get("topology") != "T6":
            _missing_in_u = [v["id"] for v in (u.get("variables") or []) if v.get("base") is None or v.get("source_type") == "not_found"]
            if _missing_in_u:
                if not _is_core:
                    # 不删除次要分部：原地改写为 T5 保守利润占位（由 pipeline 预检/分配精确份额；若此处走到说明利润份额已分配）
                    _t5v = next((vv for vv in u.get("variables") or [] if unit_group(vv.get("unit") or "") == "money" and vv.get("base") is not None), None)
                    if _t5v is not None and ("利润" in str(_t5v.get("label")) or "净利" in str(_t5v.get("label"))):
                        _rule("system", "DEGRADE_INCOMPLETE_SECONDARY_T5", f"次要业务单元[{u.get('name')}]因量价变量缺失，原地降级为 T5 保守利润口径纳入而非剔除")
                        u["topology"] = "T5"
                        u["profit_basis"] = "parent"
                        _pv = dict(_t5v, id=f"{u.get('id')}_np_degraded", var_role="profit", label=f"{str(u.get('name'))[:12]}保守分配利润", source_type="assumption")
                        u["variables"] = [_pv]
                        _final_units.append(u)
                        continue
                # 核心单元存在缺失：把其缺失变量加进 missing_crit（若尚未记录）
                for _mid in _missing_in_u:
                    _mlbl = next((v.get("label") for v in u["variables"] if v["id"] == _mid), _mid)
                    _mk = f"{u.get('name')}-{_mlbl}"
                    if _mk not in missing_crit and next((v for v in u["variables"] if v["id"] == _mid and v.get("critical", True)), None):
                        missing_crit.append(_mk)
        _final_units.append(u)
    units = _final_units
    bp["business_units"] = units

    for b in (bp.get("bridge_items") or []):
        bst = str(b.get("source_type") or "assumption")
        if bst not in FACT_SOURCE_TYPES and abs(_f(b.get("base")) or 0) > 0.05:
            non_fact_reasons.append(f"收支桥调整项[{b.get('label', '调整项')}]({bst})")

    if missing_crit:
        _rule("author_case", "MISSING_CRITICAL_NO_GUESS",
              f"核心主驱动业务缺少关键经营数值：{'、'.join(missing_crit[:5])}，不编造（作者“看不懂不参与”口径）",
              "insufficient_anchor")
        gaps.append("核心主驱动业务关键经营输入缺失，无法建立可靠盈利推演：" + "、".join(missing_crit[:5]) + "（仅展示资产参考底）")
        final_status = "insufficient_anchor"
    else:
        # 主业亏损且核心增量无 run_rate 支撑、纯靠远期规划 → 不参与
        _np_ttm_f = _f(forensics.get("ttmNetProfit"))
        _has_unverified_core = any(
            str(v.get("source_type")) == "unverified_plan" and v.get("critical", True)
            for u in units for v in (u.get("variables") or [])
        )
        if _np_ttm_f is not None and _np_ttm_f <= 0 and _has_unverified_core and not run_rate_hints:
            _rule("author_case", "LOSS_PLUS_UNVERIFIED_PLAN", "主业当前亏损且核心增量完全依赖未落地规划（规划打假案例口径）：不按画饼给基准市值，信息不足", "insufficient_anchor")
            gaps.append("主业亏损且核心规划未验证落地（画饼风险高）：不按远期规划产能给估值区间，仅参考资产底")
            final_status = "insufficient_anchor"
        else:
            if bp.get("event_case"):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("author_case", "EVENT_SCENARIO_REF", "事件/新品兑现型估值（北汽案例）：未兑现前为情景假设，区间 reference_only", "reference_only")
                gaps.append("事件/新品兑现为情景假设：必须绑定发布定价、大定/交付量证伪条件，不生成机械可执行买点")
            _raw_ind = str(((raw_data or {}).get("profile") or {}).get("industry") or getattr(profile, "industry", "") or "")
            _is_dev = ("房地产" in _raw_ind or "地产" in _raw_ind)
            if _is_dev and not (_f(forensics.get("netIbDebt")) is not None and _f(forensics.get("netIbDebt")) < 0):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("author_case", "DEVELOPER_CAUTION_REF", "地产开发公司（万科案例口径）：以含债还债年数为主校验且偏谨慎，区间 reference_only 不给买点", "reference_only")
                gaps.append("地产开发按含债还债年数与利润下行趋势交叉校验，作者口径偏谨慎，区间仅参考")
            if bp.get("cycle_high_scenario"):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("author_case", "CYCLE_PRICE_UNPREDICTABLE_REF", "强周期高景气价格不可预测（海控案例口径）：次年价格不可线性外推，区间仅参考，以 PB 透镜交叉", "reference_only")
            if bp.get("weight_kg_assumed"):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("system", "WEIGHT_KG_PROXY", "单头体重折算采用行业常规代理值（如生猪 120kg/头），非本次实测披露，区间仅参考", "reference_only")
                gaps.append("头数→公斤折算采用常规单重代理值（非公告实测出栏均重），区间仅参考")
            if bp.get("force_reference_only"):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("system", "CASE_SCENARIO_CONSERVATIVE", "该业务情景依赖假设区间而非无条件已兑现利润（按案例保守口径），区间仅作参考不给机械买点", "reference_only")
            if bp.get("external_gap_case"):
                status_cap = _min_status(status_cap, "reference_only")
            if bp.get("reverse_only"):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("author_case", "REVERSE_PE_NOT_TARGET", "反向反推方法（韦尔/长春高新案例口径）：只用于判断现价透支多少利润，不是目标价，强制 reference_only 无买点", "reference_only")
                gaps.append("反向 PE 反推只反映现价隐含要求，不作为目标价锚，区间仅参考")
            if secondary_missing_dropped:
                gaps.append("部分次要业务/辅助变量的公开数值未查到，已从算术模型中剔除（不影响主驱动计算）：" + "、".join(secondary_missing_dropped[:4]))
            if non_fact_reasons:
                status_cap = _min_status(status_cap, "reference_only")
                _rule("author_case", "PROXY_ASSUMPTION_REF",
                      f"主透镜部分核心输入来自公开代理量/行业估算/假设而非财报或公告事实（{'、'.join(non_fact_reasons[:4])}）：降为 reference_only、不设买点",
                      "reference_only")
                gaps.append("核心输入含公开推算/行业代理量或假设（" + "、".join(non_fact_reasons[:3]) + "），区间仅作参考，不生成可执行买点")
            if forensics.get("cipDepreciationCliff"):
                status_cap = _min_status(status_cap, "reference_only")
                _rule("system", "CIP_DEPRECIATION_CLIFF", "在建工程占固定资产比例高且持续扩张，转固折旧悬崖风险：区间降为 reference_only")
                gaps.append("在建工程转固后新增折旧可能显著压缩未来利润率，当前盈利区间仅作参考、不设机械买点")
            if forensics.get("capexHarvestInflection"):
                _rule("system", "CAPEX_HARVEST_INFLECTION", "在建工程回落与资本开支收缩出现自由现金流拐点，历史扩产期现金流缺口不作为永续惩罚项")
            if forensics.get("debtRiskFlag") and not bp.get("_div_bond_fact_eligible") and _f(forensics.get("ibRepayYears")) is not None and forensics["ibRepayYears"] > 6.0:
                status_cap = _min_status(status_cap, "reference_only")
                _rule("system", "DEBT_REPAY_LONG_REF",
                      f"净有息债还债年数 {forensics['ibRepayYears']} 年（>6 年系统阈值），债权人风险偏高，区间仅参考", "reference_only")
                gaps.append(f"净有息负债回本年数较长（约 {forensics['ibRepayYears']} 年），偿债压力约束估值倍数，区间仅参考")
            if _f(forensics.get("fatalRedFlagCount")) and forensics["fatalRedFlagCount"] >= 2:
                status_cap = _min_status(status_cap, "reference_only")
                _rule("system", "MULTI_FATAL_FLAGS_REF", "触发 2 项以上高严重度财务红旗，保守降为 reference_only", "reference_only")
            final_status = status_cap

    # ---- 7. 弹性安全边际折扣（reliable 下 0.9 / 0.8 / 0.7）----
    safety_discount = 0.7
    discount_origin = "system"
    discount_reason = ""
    # A3 周期底 0.9 硬门槛（V3 规格）：无高债红旗、净有息债/归母净资产≤0.75、近5年毛利中位≥15%、近3年累计FCF>0 同时满足才给 0.9。
    # 未达门槛：无债务红旗 → 0.8；有债务红旗 → 0.7。
    _eq_d = _f(forensics.get("parentEquity")) or 0.0
    _nd_d = _f(forensics.get("netIbDebt"))
    _lev_d = (_nd_d / _eq_d) if (_eq_d > 0 and _nd_d is not None) else None
    _gm5_d = _f(forensics.get("annualGrossMarginMedian5"))
    _fcf_d = _f(forensics.get("fcf3ySum"))
    _cyc_trough_gate = (
        not bool(forensics.get("debtRiskFlag"))
        and _lev_d is not None and _lev_d <= 0.75
        and _gm5_d is not None and _gm5_d >= 15.0
        and _fcf_d is not None and _fcf_d > 0
    )
    if final_status in ("reliable", "reference_only"):
        # 作者案例口径：reference_only 也给参考买价（参考买入价），同样按竞争力算弹性折扣
        div_y = _f(getattr(profile, "derived", {}).get("dividend_yield")) if profile is not None else None
        net_cash = (_f(forensics.get("netIbDebt")) or 0) < 0
        rev_yoy = _f(forensics.get("latestQuarterRevenueYoy"))
        if val_mode in ("dividend_bond",) or (bp.get("business_units") and all(u.get("topology") == "T5" for u in units) and val_mode == "dividend_bond"):
            safety_discount, discount_origin = 0.9, "author_case"
            discount_reason = "伊利类债案例口径：可持续分红资产保守参考价取约 9 折（“折扣10%”）"
        elif pp_top == "monopoly_brand" or (units and units[0].get("role") == "core_cashcow" and pp_top in ("monopoly_brand", "toll_spread_processor") and not forensics.get("debtRiskFlag")):
            safety_discount, discount_origin = 0.9, "author_case"
            discount_reason = "成熟现金牛/稳定盈利资产，按牧原/伊利 0.9 折扣纪律"
        elif pp_top == "commodity_cyclical" and (
            (net_cash and not forensics.get("debtRiskFlag"))
            or (
                _cyc_trough_gate
                and (
                    (_f(forensics.get("sustainableProfit")) is not None
                     and (_f(forensics.get("ttmNetProfit")) or 0) < forensics.get("sustainableProfit"))
                    or ((_f(forensics.get("normalProfitRef")) or 0) > 0 and (_f(forensics.get("ttmNetProfit")) or 0) <= 0)
                )
            )
        ):
            safety_discount, discount_origin = 0.9, "author_case"
            discount_reason = ("牧原周期底成本龙头口径：正常化盈利区间下沿×0.9（A3硬门槛：非高债红旗、净有息债/归母净资产≤0.75、"
                               "近5年毛利中位≥15%、近3年累计FCF>0；净现金且无高债红旗除外）")
        elif pp_top in ("scarce_frontier",) or bp.get("high_elasticity"):
            safety_discount, discount_origin = 0.7, "author_case"
            discount_reason = "高弹性爬坡/单品弹性，按北汽/赛力斯高弹性折扣口径 0.7"
        elif pp_top == "commodity_cyclical":
            if forensics.get("debtRiskFlag"):
                safety_discount, discount_origin = 0.7, "system"
                discount_reason = "周期股触发高债红旗：折扣收紧至 0.7（未达 0.9 硬门槛）"
            else:
                safety_discount, discount_origin = 0.8, "system"
                discount_reason = "周期股未达 0.9 硬门槛（杠杆≤0.75/毛利中位≥15%/FCF>0 未全满足）：取 0.8 中间档"
        elif net_cash and rev_yoy is not None and -10 <= rev_yoy <= 20 and not forensics.get("debtRiskFlag"):
            safety_discount, discount_origin = 0.9, "system"
            discount_reason = "净现金且收入平稳（±10~20%内）的低波动公司：系统给 0.9 档"
        else:
            safety_discount, discount_origin = 0.7, "author_case"
            discount_reason = "成长制造/产能弹性类，按弹性折价 0.7 档（北汽/赛力斯案例折扣带）"
        _rule(discount_origin, "SAFETY_DISCOUNT", f"买点折扣定为 {safety_discount}：{discount_reason}（买价=保守情景市值 bearCap×{safety_discount}，允许低于合理区间下沿）")

    notes = [f"{'[案例]' if r['origin'] == 'author_case' else '[系统]'} {r['detail']}" for r in rules]

    # 预计买价参考（即使 reference_only 的事件/案例锚也可在 cross/指标里给出“参考折扣价”，但不写入可执行 buyZone）
    ref_buy_note = None
    if bp.get("case_buy_reference"):
        cb = bp["case_buy_reference"]
        ref_buy_note = cb

    return {
        "blueprint": bp,
        "status": final_status,
        "actionable_buy": bool(final_status == "reliable"),
        "safety_discount": safety_discount,
        "discount_origin": discount_origin,
        "discount_reason": discount_reason,
        "minority_ratio": round(minor_ratio, 4),
        "minority_ratio_override": mr_explicit,
        "rules": rules,
        "notes": notes,
        "gaps": gaps,
        "trigger_hints": trigger_hints,
        "ref_buy_note": ref_buy_note,
    }


_ORDER = {"reliable": 2, "reference_only": 1, "insufficient_anchor": 0}


def _min_status(a: str, b: str) -> str:
    return a if _ORDER.get(a, 0) <= _ORDER.get(b, 0) else b


def _eq_price_global_ready(raw_data, ann_revs_all, u, pr_v) -> bool:
    """判断历史营收序列是否足以支撑统一外部均衡价锚（只要拿得到历史营收中位数，周期品就统一走外部均衡价，保证跨公司成本无关）。"""
    return bool(ann_revs_all)


# ===========================================================================
# V4：定制模型六条跨行业普适守恒律（0 行业关键词 / 0 股票代码特判）
# ===========================================================================

def _v4_fin_metric(forensics: dict, raw_data: dict) -> dict:
    """提取六律所需的客观财务序列指标（全部来自底座/forensics，无行业判断）。"""
    fx = forensics or {}
    raw = raw_data or {}
    fin = raw.get("finance") if isinstance(raw.get("finance"), dict) else {}
    annual = [a for a in (fin.get("annual") or []) if isinstance(a, dict)]
    inc = [x for x in (fin.get("income") or []) if isinstance(x, dict)]
    ttm = fin.get("ttm") if isinstance(fin.get("ttm"), dict) else {}
    eq = _f(fx.get("parentEquity"))
    ord_eq = _f(fx.get("ordinaryParentEquity"))
    np_ttm = _f(fx.get("ttmNetProfit"))
    if np_ttm is None:
        np_ttm = _f(ttm.get("net_profit"))
    roe = (np_ttm / eq * 100.0) if (np_ttm is not None and eq and eq > 0) else None
    # 营收与利润同比 / 3 年营收 CAGR
    rev_yoy = None
    np_yoy = None
    if len(annual) >= 2:
        r0, r1 = _f(annual[0].get("revenue")), _f(annual[1].get("revenue"))
        if r0 is not None and r1 and r1 > 0:
            rev_yoy = (r0 / r1 - 1.0) * 100.0
        n0, n1 = _f(annual[0].get("net_profit")), _f(annual[1].get("net_profit"))
        if n0 is not None and n1 and n1 > 0:
            np_yoy = (n0 / n1 - 1.0) * 100.0
    if rev_yoy is None:
        rev_yoy = _f(fx.get("latestQuarterRevenueYoy"))
    if rev_yoy is None and inc:
        rev_yoy = _f(inc[0].get("revenue_yoy"))
    deduct_yoy = _f(fx.get("latestQuarterDeductYoy"))
    if deduct_yoy is None:
        qs = fin.get("quarterly") or []
        if qs and isinstance(qs[0], dict):
            deduct_yoy = _f(qs[0].get("deduct_yoy_q"))
    if deduct_yoy is None and inc:
        deduct_yoy = _f(inc[0].get("deduct_profit_yoy")) or _f(inc[0].get("net_profit_yoy"))
    if deduct_yoy is None:
        deduct_yoy = np_yoy
    rev_cagr3 = None
    revs = [_f(a.get("revenue")) for a in annual[:4]]
    revs = [x for x in revs if x is not None and x > 0]
    if len(revs) >= 4 and revs[-1] > 0 and revs[0] > 0:
        rev_cagr3 = ((revs[0] / revs[-1]) ** (1.0 / 3.0) - 1.0) * 100.0
    # 合并净利率
    net_profit_for_margin = np_ttm
    revenue_for_margin = _f(ttm.get("revenue"))
    if revenue_for_margin is None and annual:
        revenue_for_margin = _f(annual[0].get("revenue"))
    if revenue_for_margin is None and inc:
        revenue_for_margin = _f(inc[0].get("revenue"))
        net_profit_for_margin = _f(inc[0].get("net_profit")) if net_profit_for_margin is None else net_profit_for_margin
    if net_profit_for_margin is None and inc:
        net_profit_for_margin = _f(inc[0].get("net_profit"))
    net_margin = ((net_profit_for_margin / revenue_for_margin) * 100.0
                  if (net_profit_for_margin is not None and revenue_for_margin and revenue_for_margin > 0) else None)
    # 历史毛利率序列
    gms = [_f(a.get("gross_margin")) for a in annual[:5]]
    gms = [x for x in gms if x is not None]
    gm_med = _f(fx.get("annualGrossMarginMedian5"))
    if gm_med is None and gms:
        s_g = sorted(gms)
        gm_med = s_g[len(s_g) // 2]
    gm_range = (max(gms) - min(gms)) if len(gms) >= 2 else None
    gm_now = _f(fx.get("currentGrossMarginYtd")) or _f(fx.get("latestQuarterGrossMargin"))
    if gm_now is None and gms:
        gm_now = gms[0]
    roic = _f(fx.get("roicTTM")) or _f(fx.get("roic"))
    ocf_ttm = _f(fx.get("ocfTTM"))
    if ocf_ttm is None:
        ocf_ttm = _f(ttm.get("ocf"))
    if ocf_ttm is None:
        cfs = fin.get("cashflow") if isinstance(fin.get("cashflow"), list) else []
        if cfs and isinstance(cfs[0], dict):
            ocf_ttm = _f(cfs[0].get("ocf"))
    _nms = []
    for a in annual[:4]:
        if not isinstance(a, dict):
            continue
        _r, _p = _f(a.get("revenue")), _f(a.get("net_profit"))
        if _r and _r > 0 and _p is not None:
            _nms.append(_p / _r * 100.0)
    net_margin_range_pp = (round(max(_nms) - min(_nms), 2) if len(_nms) >= 2 else None)
    return {
        "annual": annual, "inc": inc, "ttm": ttm, "equity": eq, "ordinaryEquity": ord_eq,
        "np_ttm": np_ttm, "roe": roe, "rev_yoy": rev_yoy, "np_yoy": np_yoy,
        "deduct_yoy": deduct_yoy, "rev_cagr3": rev_cagr3, "net_margin": net_margin,
        "revenue_for_margin": revenue_for_margin, "gm_now": gm_now, "gm_med": gm_med,
        "gm_range": gm_range, "gms": gms, "roic": roic, "ocf_ttm": ocf_ttm,
        "net_margin_range_pp": net_margin_range_pp,
    }


def _v4_is_deposit_structure(raw_data: dict, forensics: dict, model: dict) -> bool:
    """按会计结构（而非行业名）识别存款类资产负债表：含存款/同业/利息收入字段，或纯普通股权益×PB 且无毛利率序列。"""
    raw = raw_data or {}
    fin = raw.get("finance") if isinstance(raw.get("finance"), dict) else {}
    blob = str(fin) + str(raw.get("profile") or "")
    for k in ("deposit", "customer_deposit", "interbank", "net_interest_income", "interest_income", "loan_loss_provision"):
        if k in blob.lower():
            return True
    units = (model or {}).get("business_units") or []
    pb_only = bool(units) and all((u.get("profit_mode") == "pb_equity") for u in units if u.get("topology") != "T6")
    fx = forensics or {}
    no_gm = fx.get("currentGrossMarginYtd") is None and fx.get("annualGrossMarginMedian5") is None
    tl = None
    b0 = (fin.get("balance") or [{}])[0] if isinstance(fin.get("balance"), list) and fin.get("balance") else {}
    if isinstance(b0, dict):
        tl = _f(b0.get("total_liabilities"))
    eq = _f(fx.get("parentEquity"))
    return bool(pb_only and no_gm and tl is not None and eq and tl > 2.0 * eq)


def _v4_evidence_map(pack: dict) -> dict:
    if not isinstance(pack, dict):
        return {}
    if isinstance(pack.get("by_qid"), dict):
        return pack["by_qid"]
    return {e.get("q_id"): e for e in (pack.get("entries") or []) if isinstance(e, dict) and e.get("q_id")}


def _v4_is_multiple_var(v: dict) -> bool:
    """是否为估值倍数类变量（PE/PB/估值倍数）：属建模倍数选择，不算经营核心事实驱动变量。"""
    vid = str(v.get("id") or "").lower()
    lbl = (str(v.get("label") or "") + str(v.get("id") or "")).upper()
    role = str(v.get("var_role") or "").lower()
    if role in ("pe", "pb", "multiple", "valuation", "valuation_multiple"):
        return True
    if unit_group(str(v.get("unit") or "")) == "multiple":
        return True
    if any(k in lbl for k in ("市盈率", "市净率", "估值倍数", "目标PE", "合理PE", "PE倍数", "PB倍数")):
        return True
    if vid in ("pe", "pb", "pe_multiple", "pb_multiple", "target_pe", "target_pb"):
        return True
    return False


def _v4_is_pe_multiple_var(v: dict) -> bool:
    """是否以 PE（市盈率）口径列示的倍数变量（用于衰退 PE 上限 15x；PB 不适用）。"""
    if not _v4_is_multiple_var(v):
        return False
    lbl = (str(v.get("label") or "") + str(v.get("id") or "")).upper()
    if "PB" in lbl or "市净率" in lbl or str(v.get("var_role") or "").lower() == "pb":
        return False
    if "PE" in lbl or "市盈率" in lbl or "市盈率" in str(v.get("label") or ""):
        return True
    return str(v.get("var_role") or "").lower() == "pe" or "pe" in str(v.get("id") or "").lower()


def _v4_is_conversion_var(v: dict) -> bool:
    """单位换算/单重折算参数（非经营利润驱动变量，不参与核心驱动假设门禁）。"""
    role = str(v.get("var_role") or "").lower()
    lbl = str(v.get("label") or "") + str(v.get("id") or "")
    unit = str(v.get("unit") or "")
    if role in ("weight", "unit_weight", "conversion", "factor"):
        return True
    if any(w in lbl for w in ("单头重量", "单重", "折算系数", "单位换算")) and any(u in unit for u in ("公斤/头", "kg/头", "kg", "公斤")):
        return True
    return False


def _v4_classify_var_provenance(v: dict, ev_by: dict) -> tuple[str, str]:
    """返回 (prov_class: fact|proxy|assumption, detail)。

    fact = fact_base 或 已核验证据(q_id quote_verified=True 且有数值/结构事实且非 unverified_text)
    """
    ab = str(v.get("anchor_basis") or "").strip()
    st = _norm_source_type(v.get("source_type"))
    if v.get("quote_verified") is False:
        return "assumption", "quote_verified=False"
    if ab.startswith("verified_evidence:"):
        qid = ab.split(":", 1)[1].strip()
        ev = ev_by.get(qid)
        if isinstance(ev, dict) and ev.get("quote_verified") is True and ev.get("source_type") not in ("unverified_text", "not_found"):
            if ev.get("numeric_value") is not None or ev.get("is_structural") or ev.get("structural_fact"):
                return "fact", f"verified_evidence:{qid}"
        return "assumption", f"证据 {qid} 未通过核验或缺失"
    if ab == "fact_base" or (not ab and st == "fact_base"):
        if st in ("industry_data", "competitor_proxy", "unverified_plan", "assumption", "unverified_text", "not_found"):
            return ("proxy" if st in ("industry_data", "competitor_proxy") else "assumption"), f"来源类型 {st}"
        return "fact", "fact_base"
    if st in ("fact_base", "exchange_filing", "company_ir", "official_ir") and ab in ("", "fact"):
        return "fact", st
    if st in ("industry_data", "competitor_proxy"):
        return "proxy", st
    return "assumption", ab or st or "未标注"


def _v4_actual_run_rate(v: dict, raw_data: dict, forensics: dict, model: dict) -> Optional[float]:
    """获取变量对应的最新单季年化/已投产运行率（只认底座/单季数据/显式动力学提示）。"""
    vid = str(v.get("id") or "")
    for key in ("run_rate", "actual_run_rate", "current_run_rate", "latest_run_rate"):
        x = _f(v.get(key))
        if x is not None and x > 0:
            return x
    for container in ((model or {}).get("run_rate_hints"), (forensics or {}).get("runRateHints"),
                      (forensics or {}).get("run_rate_hints"), (raw_data or {}).get("run_rate_hints"),
                      (raw_data or {}).get("_run_rate_hints")):
        if isinstance(container, dict):
            x = _f(container.get(vid))
            if x is not None and x > 0:
                return x
    fin = (raw_data or {}).get("finance") if isinstance((raw_data or {}).get("finance"), dict) else {}
    qs = fin.get("quarterly") or []
    if qs and isinstance(qs[0], dict):
        q = qs[0]
        for k in (vid, "sales_volume", "volume", "output", "capacity", "shipment", "qty", "sales_qty"):
            x = _f(q.get(k))
            if x is not None and x > 0:
                # 单季数据年化（若行本身标年度口径则不再乘 4）
                per = str(q.get("quarter") or q.get("period") or "")
                is_annual = str(q.get("is_annual")).lower() == "true" or per.endswith("12-31")
                return x if is_annual else x * 4.0
    return None


def _v4_scale_pe_dict(pe: Any, factor: float) -> Any:
    if not isinstance(pe, dict):
        return pe
    out = dict(pe)
    for k in ("low", "base", "high"):
        if isinstance(out.get(k), (int, float)):
            out[k] = round(max(0.01, float(out[k]) * factor), 2)
    return out


def _v4_cap_pe_upper(pe: Any, upper: float) -> Any:
    if not isinstance(pe, dict):
        return pe
    vals = []
    for k in ("low", "base", "high"):
        if isinstance(pe.get(k), (int, float)):
            vals.append(min(float(pe[k]), upper))
    if not vals:
        return pe
    lo, ba, hi = sorted([min(_f(pe.get("low")) or vals[0], upper),
                         min(_f(pe.get("base")) or vals[0], upper),
                         min(_f(pe.get("high")) or vals[-1], upper)])
    out = dict(pe)
    out.update({"low": round(lo, 2), "base": round(ba, 2), "high": round(hi, 2)})
    return out


def _v4_safe_eval(model: dict, raw_data: dict, forensics: dict) -> Optional[dict]:
    try:
        return _v4_safe_eval.fe.evaluate_blueprint(
            model, raw_data=raw_data or {}, forensics=forensics or {},
            audit={"status": "reference_only", "actionable_buy": False, "safety_discount": 0.7, "gaps": [], "notes": []})
    except Exception:  # noqa: BLE001
        return None


from . import formula_engine as _v4_fe_for_eval
_v4_safe_eval.fe = _v4_fe_for_eval


def _v4_top5_customer_pct(raw_data: dict, evidence_pack: dict, fx: dict) -> Optional[float]:
    v = _f((fx or {}).get("top5CustomerPct"))
    if v is not None:
        return v
    texts = []
    for a in ((raw_data or {}).get("announcements") or []):
        if isinstance(a, dict) and a.get("text"):
            texts.append(str(a.get("text")))
    for e in ((evidence_pack or {}).get("entries") or []):
        if isinstance(e, dict):
            texts.append(str(e.get("fact_summary") or "") + " " + str(e.get("verbatim_quote") or ""))
    blob = " ".join(texts)
    if not blob:
        return None
    m = re.search(r"前[五5]名客户[^。；\n]{0,180}?(?:占(?:年度)?销售总额|占比|比例)[^0-9]{0,16}(\d{1,3}(?:\.\d+)?)\s*%", blob)
    if not m:
        m = re.search(r"前[五5]名客户[^。；\n]{0,180}?(\d{1,3}(?:\.\d+)?)\s*%", blob)
    try:
        return float(m.group(1)) if m else None
    except Exception:  # noqa: BLE001
        return None


def _v4_var_quote_verified(v: dict, ev_by: dict) -> bool:
    ab = str(v.get("anchor_basis") or "")
    if ab.startswith("verified_evidence:"):
        qid = ab.split(":", 1)[1].strip()
        ev = ev_by.get(qid)
        if isinstance(ev, dict) and ev.get("quote_verified") is True and ev.get("source_type") not in ("unverified_text", "not_found"):
            return ev.get("numeric_value") is not None or bool(ev.get("fact_summary") or ev.get("verbatim_quote"))
    return bool(v.get("quote_verified") is True)


def _v4_t1_cost_coverage(bp: dict, ev_by: dict) -> dict:
    """检查主模型是否采用 T1 物理量价成本模型，且当期销量与当期单位成本均获原句核验。"""
    out = {"is_t1": False, "qty_verified": False, "cost_verified": False,
           "qty_label": "", "cost_label": "", "qty_var": None, "cost_var": None}
    for u in (bp.get("business_units") or []):
        if not isinstance(u, dict) or u.get("topology") == "T6" or u.get("profit_mode") == "pb_equity":
            continue
        if str(u.get("topology") or "").upper() != "T1":
            continue
        qty_v = cost_v = None
        for v in (u.get("variables") or []):
            if not isinstance(v, dict):
                continue
            role = str(v.get("var_role") or "").lower()
            lbl = (str(v.get("label") or "") + str(v.get("id") or ""))
            if role in ("qty", "volume", "capacity") or re.search(r"销量|出栏|产量|产能|出货|交付|用户数|门店数", lbl):
                if qty_v is None:
                    qty_v = v
            if role in ("cost", "unit_cost", "full_cost") or re.search(r"完全成本|单位成本|单位利润", lbl):
                if cost_v is None:
                    cost_v = v
        if qty_v is not None and cost_v is not None:
            out["is_t1"] = True
            out["qty_var"] = qty_v
            out["cost_var"] = cost_v
            out["qty_label"] = str(qty_v.get("label") or qty_v.get("id") or "")
            out["cost_label"] = str(cost_v.get("label") or cost_v.get("id") or "")
            out["qty_verified"] = _v4_var_quote_verified(qty_v, ev_by)
            out["cost_verified"] = _v4_var_quote_verified(cost_v, ev_by)
            return out
    return out


def _v4_t3_backlog_turnaround(bp: dict, ev_by: dict) -> bool:
    """是否具备已原句核验的 T3 在手订单扭亏锚（用于连续亏损例外）。"""
    ev_ok_ids = set()
    for eid, ev in (ev_by or {}).items():
        if not isinstance(ev, dict) or ev.get("quote_verified") is not True:
            continue
        txt = " ".join(str(ev.get(k) or "") for k in ("target_fact", "fact_summary", "verbatim_quote"))
        if any(w in txt for w in ("在手订单", "新签订单", "新签合同", "重大合同", "中标", "订单金额")) and ev.get("numeric_value") is not None:
            ev_ok_ids.add(str(eid))
    for u in (bp.get("business_units") or []):
        if not isinstance(u, dict) or str(u.get("topology") or "").upper() != "T3":
            continue
        for v in (u.get("variables") or []):
            if not isinstance(v, dict) or _f(v.get("base")) is None:
                continue
            ab = str(v.get("anchor_basis") or "")
            qid = ab.split(":", 1)[1].strip() if ab.startswith("verified_evidence:") else str(v.get("q_id") or "")
            if (qid and qid in ev_ok_ids) or _v4_var_quote_verified(v, ev_by):
                lbl = str(v.get("label") or "") + str(v.get("id") or "") + str(v.get("var_role") or "")
                if any(w in lbl for w in ("订单", "合同", "backlog", "order")):
                    return True
    return False


def _v4_is_pb_var(v: dict) -> bool:
    role = str(v.get("var_role") or "").lower()
    lbl = (str(v.get("label") or "") + str(v.get("id") or "")).upper()
    if role in ("pb", "pb_multiple"):
        return True
    if unit_group(str(v.get("unit") or "")) == "multiple" and ("PB" in lbl or "市净率" in lbl or "pb" in str(v.get("id") or "").lower()):
        return True
    return False


def _v4_asset_quality_unverified(plan: dict, ev_by: dict) -> list[str]:
    """Stage 1 取证清单中涉及资产质量/减值/应收存货的关键项是否已获原句核验。"""
    out = []
    if not isinstance(plan, dict):
        return out
    kws = ("不良", "拨备", "资产质量", "信用风险", "资产减值", "存货跌价", "减值准备", "应收账款", "应收款项", "坏账", "受限资金", "质押")
    for it in (plan.get("evidence_hunt_list") or []):
        if not isinstance(it, dict):
            continue
        txt = " ".join(str(it.get(k) or "") for k in ("target_fact", "why_needed", "search_query"))
        if not any(w in txt for w in kws):
            continue
        qid = str(it.get("q_id") or "")
        ev = ev_by.get(qid)
        if not (isinstance(ev, dict) and ev.get("quote_verified") is True and ev.get("source_type") not in ("unverified_text", "not_found")):
            out.append(str(it.get("target_fact") or qid))
    return out


def _v4_trigger_topic(t: str) -> str:
    s = str(t or "")
    s = re.sub(r"（[^）]*当前基准[^）]*）", "", s)
    if "·" in s:
        s = s.split("·")[-1]
    s = re.sub(r"[\s（）()·：:，,。；;]", "", s)
    return s


def _v4_trigger_dup(t_new: str, existing: list[dict]) -> bool:
    a = _v4_trigger_topic(t_new)
    if not a:
        return False
    for x in existing:
        b = _v4_trigger_topic(x.get("t") or "")
        if not b:
            continue
        if a == b or (len(a) >= 4 and (a[:4] in b or b[:4] in a)):
            return True
    return False


def audit_bespoke_model(model: dict, plan: Optional[dict], evidence_pack: Optional[dict],
                        forensics: dict, profile=None, raw_data: Optional[dict] = None) -> dict:
    """V4 Stage 4：六条跨行业普适守恒律审计（0 行业关键词 / 0 股票代码特判）。

    返回与 audit_blueprint 兼容的字典（blueprint/status/actionable_buy/safety_discount/rules/notes/gaps/
    trigger_hints/minority_ratio/minority_ratio_override），并附加 stress_tests/triggers/bullCapSellLine/
    dimension_errors/provenance/resilience。
    """
    bp = copy.deepcopy(model or {})
    fx = forensics or {}
    raw = raw_data or {}
    fm = _v4_fin_metric(fx, raw)
    ev_by = _v4_evidence_map(evidence_pack or {})
    rules: list[dict] = []
    gaps: list[str] = []
    notes: list[str] = []
    trigger_hints: list[str] = []
    stress_tests: list[dict] = []
    dim_errors: list[dict] = []
    status_cap = "reliable"

    def _rule(origin: str, code: str, detail: str, effect: str = ""):
        rules.append({"origin": origin, "code": code, "detail": detail, "effect": effect})

    def _cap_status(new_cap: str):
        nonlocal status_cap
        status_cap = _min_status(status_cap, new_cap)

    units = bp.get("business_units") or []
    forced = str(bp.get("_forced_status") or "")
    if forced == "insufficient_anchor":
        _cap_status("insufficient_anchor")
    elif forced == "reference_only":
        _cap_status("reference_only")

    # 纯资产底（全部 T6）→ insufficient_anchor
    if units and all(u.get("topology") == "T6" and not u.get("variables") and not u.get("expression") for u in units):
        _rule("system", "T6_ASSET_ONLY", "全部单元为纯资产参考底：无可靠盈利锚，不发布盈利目标市值", "insufficient_anchor")
        res = {
            "blueprint": bp, "status": "insufficient_anchor", "actionable_buy": False,
            "safety_discount": 0.7, "discount_origin": "system", "discount_reason": "无盈利锚，折扣固定0.7",
            "minority_ratio": _f(fx.get("minorityRatioEst")) or 0.0, "minority_ratio_override": None,
            "rules": rules, "notes": ["仅展示资产参考底，不构成目标价"], "gaps": ["无可靠盈利预测锚，仅展示资产参考底"],
            "trigger_hints": [], "triggers": [], "bullCapSellLine": None,
            "stress_tests": [], "dimension_errors": [], "provenance": {}, "resilience": {},
        }
        return res

    # ---- 律 1：AST / 量纲守恒（量价隐含营收 vs 真实分部/合并营收 >3x 拦截） ----
    try:
        dim_errors = _v4_fe_for_eval.check_dimension_conservation(bp, raw, fx)
    except Exception as e:  # noqa: BLE001
        dim_errors = [{"message": f"量纲守恒检查异常: {type(e).__name__}: {str(e)[:100]}"}]
    if dim_errors:
        _cap_status("reference_only")
        _rule("system", "DIMENSION_CONSERVATION",
              f"量纲/量级守恒未通过（{len(dim_errors)} 项）：" + "；".join(str(d.get("message"))[:90] for d in dim_errors[:2]),
              "reference_only")
        for d in dim_errors[:2]:
            gaps.append(str(d.get("message") or "量纲守恒未通过"))
    else:
        _rule("system", "DIMENSION_CONSERVATION", "量纲/量级守恒检查通过（量价隐含营收与真实营收偏离未超过 3x）")

    # ---- 律 2：Provenance → Status ----
    prov_counts = {"fact": 0, "proxy": 0, "assumption": 0}
    non_fact_vars: list[str] = []
    core_var_n = 0
    for u in units:
        if u.get("topology") == "T6" and not (u.get("variables") or u.get("expression")):
            continue
        if u.get("role") == "pass_through_trade":
            continue
        for v in (u.get("variables") or []):
            if _v4_is_multiple_var(v):
                v["_v4_provenance"] = "multiple"
                continue
            if _v4_is_conversion_var(v):
                v["_v4_provenance"] = "conversion"
                continue
            prov, detail = _v4_classify_var_provenance(v, ev_by)
            v["_v4_provenance"] = prov
            v["anchor_basis"] = str(v.get("anchor_basis") or "")
            if prov == "fact" and str(v.get("anchor_basis") or "").startswith("verified_evidence:"):
                v["quote_verified"] = True
            prov_counts[prov] = prov_counts.get(prov, 0) + 1
            core_var_n += 1
            if prov != "fact":
                non_fact_vars.append(f"{u.get('name')}.{v.get('label') or v.get('id')}({detail})")
    for b in (bp.get("bridge_items") or []):
        if abs(_f(b.get("base")) or 0.0) <= 1e-9:
            continue
        prov, detail = _v4_classify_var_provenance(b, ev_by)
        b["_v4_provenance"] = prov
        prov_counts[prov] = prov_counts.get(prov, 0) + 1
        core_var_n += 1
        if prov != "fact":
            non_fact_vars.append(f"桥调整.{b.get('label') or b.get('id')}({detail})")
    if core_var_n == 0:
        _cap_status("insufficient_anchor")
        gaps.append("模型无非资产类核心驱动变量，盈利不可验证")
    elif non_fact_vars:
        _cap_status("reference_only")
        _rule("system", "PROVENANCE_NOT_FULLY_FACT",
              f"核心驱动变量中存在非事实/未核验来源 {len(non_fact_vars)} 个：{', '.join(non_fact_vars[:4])}",
              "reference_only")
        gaps.append("部分核心变量来自假设或未经原句核验的证据：" + "、".join(non_fact_vars[:3]))
    else:
        _rule("system", "PROVENANCE_FACT", f"全部 {core_var_n} 个核心驱动变量均为底座事实或已核验证据，可支撑 reliable")

    # 盈利不可测 + 主模型仅用普通股权益 PB / 资产锚 → insufficient_anchor（仅展示资产参考底/危机底，绝不用现价兜底）
    _asset_anchor_only = bool(units) and all(
        (u.get("topology") == "T6") or (u.get("profit_mode") == "pb_equity") for u in units
    ) and not any(
        u.get("profit_mode") not in ("pb_equity",) and u.get("topology") != "T6" for u in units
    )
    if _asset_anchor_only and fm["np_ttm"] is not None and fm["np_ttm"] <= 0:
        _cap_status("insufficient_anchor")
        _rule("system", "UNMEASURABLE_PROFIT_ASSET_ONLY",
              f"TTM 归母净利 {round(fm['np_ttm'],2)} 亿≤0，盈利锚不可测且主模型仅用普通股权益PB/资产底："
              "按 insufficient_anchor 仅展示资产参考底/危机底参考买价", "insufficient_anchor")
        gaps.append("盈利不可测（TTM 归母≤0）且模型仅采用资产/普通股权益锚：仅展示资产参考底/危机底，不发布盈利目标市值")

    # 连续亏损不可测：TTM 与最近 2 个完整年度归母净利均 ≤0，且无已核验 T1 物理成本锚或 T3 在手订单扭亏锚 → 直接资产参考底
    _ann_np_recent = [_f(a.get("net_profit")) for a in fm["annual"][:2] if isinstance(a, dict)]
    _cov_loss = _v4_t1_cost_coverage(bp, ev_by)
    _t1_turn_ok = bool(_cov_loss.get("is_t1") and _cov_loss.get("qty_verified") and _cov_loss.get("cost_verified"))
    if (fm["np_ttm"] is not None and fm["np_ttm"] <= 0 and len(_ann_np_recent) >= 2
            and all(x is not None and x <= 0 for x in _ann_np_recent)
            and not _t1_turn_ok and not _v4_t3_backlog_turnaround(bp, ev_by)):
        _cap_status("insufficient_anchor")
        _rule("system", "CONSECUTIVE_LOSS_UNMEASURABLE",
              f"连续亏损不可测：TTM 归母 {round(fm['np_ttm'], 2)} 亿、最近两年归母 "
              f"{[round(x, 2) for x in _ann_np_recent]} 亿均≤0，且无已原句核验的物理销量+成本或 T3 在手订单扭亏锚："
              "直接按 insufficient_anchor 展示资产参考底/危机底", "insufficient_anchor")
        gaps.append(f"连续两年及 TTM 归母净利均亏损（TTM {round(fm['np_ttm'], 2)} 亿），且无已核验扭亏锚，盈利不可测，仅展示资产参考底")

    # ---- 律 2B（V4.1）：纯财务稳态可预测性四门禁（历史事实数字 ≠ 前瞻稳态锚；零行业词） ----
    ev_gate = _v4_safe_eval(bp, raw, fx)
    _caps_g = (ev_gate or {}).get("caps") or {}
    _base_det_g = ((ev_gate or {}).get("scenario_details") or {}).get("base") or {}
    _base_cap_g = _f(_caps_g.get("baseCap"))
    _base_profit_g = _f(_base_det_g.get("parent_profit"))
    _bear_cap_g = _f(_caps_g.get("bearCap"))
    _bull_cap_g = _f(_caps_g.get("bullCap"))
    _base_pe_g = (_base_cap_g / _base_profit_g) if (_base_cap_g and _base_profit_g and _base_profit_g > 0) else None
    _ocf_ttm_g = _f(fm.get("ocf_ttm"))
    _div_g = None
    _ard = fx.get("arInvVsRevDivergence") if isinstance(fx.get("arInvVsRevDivergence"), dict) else {}
    if _ard.get("divergence_pp") is not None:
        _div_g = _f(_ard.get("divergence_pp"))
    _top5_g = _v4_top5_customer_pct(raw, evidence_pack or {}, fx)
    _capex_ocf_g = _f(fx.get("capexToOcf5y"))
    _capex_harvest_g = bool(fx.get("capexHarvestInflection"))
    _downside_pos_g = ((fx.get("downsideFloor") or {}).get("positive") if isinstance(fx.get("downsideFloor"), dict) else None)
    _fcf3_g = _f(fx.get("fcf3ySum"))

    # 门禁 1：高倍数（隐含基准 PE >22）且现金流/营运资本/客户集中未闭环；或任意 PE 的营运资本膨胀+CapEx 未覆盖+负资产底
    _cash_wc_hit = False
    _cash_wc_reasons = []
    if _base_pe_g is not None and _base_pe_g > 22.0:
        if _ocf_ttm_g is not None and _ocf_ttm_g <= 0:
            _cash_wc_hit = True
            _cash_wc_reasons.append(f"PE={round(_base_pe_g,1)}x 且 OCF(TTM)={round(_ocf_ttm_g,2)}亿≤0")
        if _fcf3_g is not None and _fcf3_g < 0 and not _capex_harvest_g:
            _cash_wc_hit = True
            _cash_wc_reasons.append(f"近3年累计FCF={round(_fcf3_g,2)}亿<0")
        if _div_g is not None and _div_g > 25.0:
            _cash_wc_hit = True
            _cash_wc_reasons.append(f"应收+存货增速超营收 {round(_div_g,1)}pp>25pp")
        if _top5_g is not None and _top5_g > 65.0:
            _cash_wc_hit = True
            _cash_wc_reasons.append(f"前五大客户占比 {round(_top5_g,1)}%>65%")
    if (_div_g is not None and _div_g > 20.0 and _capex_ocf_g is not None and _capex_ocf_g > 1.0
            and _downside_pos_g is False):
        _cash_wc_hit = True
        _cash_wc_reasons.append(f"营运资本背离 {round(_div_g,1)}pp>20pp 且 CapEx/OCF={round(_capex_ocf_g,2)}>1 且扣应收存货资产底为负")
    # V4.2 签收微调 1：不限 PE 高低，近期失速/负经营现金流/超长静态还债一律 reference_only
    _nonsteady_reasons = []
    if _ocf_ttm_g is not None and _ocf_ttm_g <= 0 and not _capex_harvest_g:
        _nonsteady_reasons.append(f"OCF(TTM)={round(_ocf_ttm_g, 2)}亿≤0 且无 CapEx 收获拐点")
    _dbe_g = fx.get("dynamicBookEquity") if isinstance(fx.get("dynamicBookEquity"), dict) else {}
    _latest2q_g = _f(_dbe_g.get("latest2qAnnualizedNp"))
    if _latest2q_g is None:
        _latest2q_g = _f(fx.get("latest2qAnnualizedNp"))
    if _latest2q_g is not None and _latest2q_g < 0:
        _nonsteady_reasons.append(f"近两季年化归母净利 {round(_latest2q_g, 2)} 亿<0（近两季已转亏）")
    _ib_repay_g = _f(fx.get("ibRepayYears"))
    if _ib_repay_g is not None and _ib_repay_g > 12.0:
        _nonsteady_reasons.append(f"净有息债静态还债期 {round(_ib_repay_g, 1)} 年>12 年")
    if _nonsteady_reasons:
        _cash_wc_hit = True
        _cash_wc_reasons.extend(_nonsteady_reasons)
    if _cash_wc_hit:
        _cap_status("reference_only")
        _rule("system", "STABILITY_CASH_WC_GATE",
              "经营稳态/现金流门禁触发：" + "；".join(_cash_wc_reasons[:3]), "reference_only")
        gaps.append("账面利润的现金流/营运资本转化未闭环（" + "；".join(_cash_wc_reasons[:2]) + "），仅给参考区间不给可执行买点")

    # 门禁 2：宽幅周期跨度（bull/bear > 2.35）或高毛利极差靠历史年度利润 T5 拍区间
    _width_g = (_bull_cap_g / _bear_cap_g) if (_bull_cap_g and _bear_cap_g and _bear_cap_g > 0) else None
    _gm_range_eff = fm.get("gm_range")
    _gmt = fx.get("gm3yTrajectory") if isinstance(fx.get("gm3yTrajectory"), dict) else {}
    if _gmt.get("range_pp") is not None:
        _gr = _f(_gmt.get("range_pp"))
        if _gr is not None:
            _gm_range_eff = _gr if _gm_range_eff is None else max(float(_gm_range_eff), _gr)
    _cov_g = _v4_t1_cost_coverage(bp, ev_by)
    _physical_cost_verified = bool(_cov_g.get("is_t1") and _cov_g.get("qty_verified") and _cov_g.get("cost_verified"))
    _cycle_width_hit = bool(_width_g is not None and _width_g > 2.35)
    _cycle_gm_hit = bool(_gm_range_eff is not None and _gm_range_eff >= 18.0 and not _physical_cost_verified)
    if _cycle_width_hit or _cycle_gm_hit:
        _cap_status("reference_only")
        _why = []
        if _cycle_width_hit:
            _why.append(f"bullCap/bearCap={round(_width_g,2)}x>2.35x")
        if _cycle_gm_hit:
            _why.append(f"毛利率极差 {round(_gm_range_eff,1)}pp≥18pp 且未采用已核验物理单位成本锚")
        _rule("system", "STABILITY_CYCLE_WIDTH_GATE",
              "周期跨度/稳态门禁触发：" + "；".join(_why), "reference_only")
        gaps.append("周期波动跨度过宽或历史利润区间未锚定物理成本（" + "；".join(_why) + "），仅给参考区间不给可执行买点")

    # 门禁 3：当期 TTM 亏损（历史盈利回退 T5 默认最高 reference_only；仅已核验物理销量+单位成本 T1 可例外）
    if fm["np_ttm"] is not None and fm["np_ttm"] <= 0:
        _ord_eq_g = fm["ordinaryEquity"] or fm["equity"]
        _nibd_g = _f(fx.get("netIbDebt"))
        _lev_ok_g = bool(_nibd_g is not None and _ord_eq_g and _ord_eq_g > 0 and (_nibd_g / _ord_eq_g) <= 0.75)
        _fcf_ok_g = bool((_fcf3_g is not None and _fcf3_g > 0) or _capex_harvest_g)
        _t1_loss_exception = bool(_physical_cost_verified and _fcf_ok_g and _lev_ok_g)
        if not _t1_loss_exception:
            _cap_status("reference_only")
            _rule("system", "STABILITY_TTM_LOSS_GATE",
                  f"当期 TTM 归母 {round(fm['np_ttm'],2)} 亿≤0，且未同时满足“已原句核验 T1 物理销量+单位成本、"
                  f"近3年FCF为正或CapEx过峰、净有息债/普通股权益≤0.75”的周期成本龙头例外：最高 reference_only",
                  "reference_only")
            gaps.append("当期 TTM 亏损且缺少已核验物理销量+单位成本闭环，杜绝用历史盈利直通 reliable")
        else:
            _rule("system", "STABILITY_TTM_LOSS_EXCEPTION",
                  "当期 TTM 亏损，但 T1 物理销量与单位成本均获原句核验、现金流与杠杆满足周期成本龙头例外，允许保留可靠状态")

    # 门禁 4：pb_equity 权益倍数主锚默认 reference_only，仅高稳定 ROE + 低 bear_pb + 资产质量已核验才放行
    _pb_units = []
    for u in units:
        if u.get("profit_mode") == "pb_equity" or any(_v4_is_pb_var(v) for v in (u.get("variables") or [])):
            _pb_units.append(u)
    if _pb_units:
        _bear_pbs = []
        for u in _pb_units:
            _pbvs = [v for v in (u.get("variables") or []) if _v4_is_pb_var(v)]
            if _pbvs:
                _pv = _f(_pbvs[0].get("low"))
                if _pv is not None:
                    _bear_pbs.append(_pv)
            if isinstance(u.get("pe"), dict) and _f(u["pe"].get("low")) is not None:
                _bear_pbs.append(_f(u["pe"].get("low")))
        if not _bear_pbs and isinstance(bp.get("pe"), dict) and _f(bp["pe"].get("low")) is not None:
            _bear_pbs.append(_f(bp["pe"].get("low")))
        _bear_pb = min(_bear_pbs) if _bear_pbs else None
        _anc4 = fx.get("marketImpliedAnchors") if isinstance(fx.get("marketImpliedAnchors"), dict) else {}
        _pbi4 = _anc4.get("pb") if isinstance(_anc4.get("pb"), dict) else {}
        _pb_p10 = _f(_pbi4.get("p10"))
        if _pb_p10 is None:
            _vh4 = raw.get("valuation_history") if isinstance(raw.get("valuation_history"), dict) else {}
            _pbh4 = _vh4.get("pb_mrq") if isinstance(_vh4.get("pb_mrq"), dict) else {}
            _pb_p10 = _f(_pbh4.get("p10"))
        _gm_r4 = _gm_range_eff
        _nm_r4 = fm.get("net_margin_range_pp")
        _stable_quality = bool(
            fx.get("profitPositive3Years") is True
            and fm["roe"] is not None and fm["roe"] >= 10.0
            and ((_gm_r4 is not None and _gm_r4 < 10.0) or (_nm_r4 is not None and _nm_r4 < 5.0))
        )
        _low_bear_pb = bool(_bear_pb is not None and _pb_p10 is not None and _bear_pb <= min(0.85, _pb_p10))
        _aq_unverified = _v4_asset_quality_unverified(plan or {}, ev_by)
        if not (_stable_quality and _low_bear_pb and not _aq_unverified):
            _cap_status("reference_only")
            _why4 = []
            if not _stable_quality:
                _why4.append(f"三年盈利/ROE≥10%/利润率稳定未同时满足(ROE={fm['roe']})")
            if not _low_bear_pb:
                _why4.append(f"bear_pb={_bear_pb} 未≤min(0.85,pb_p10={_pb_p10})")
            if _aq_unverified:
                _why4.append("资产质量关键取证未获原句核验：" + "、".join(_aq_unverified[:2]))
            _rule("system", "STABILITY_PB_EQUITY_GATE",
                  "pb_equity 主锚默认最高 reference_only：" + "；".join(_why4), "reference_only")
            gaps.append("普通股权益×PB 主锚未满足高稳定/低PB/资产质量核验门禁：" + "；".join(_why4[:2]))
        else:
            _rule("system", "STABILITY_PB_EQUITY_PASS",
                  f"pb_equity 主锚通过稳态门禁（bear_pb={_bear_pb} ≤ min(0.85,p10={_pb_p10})、ROE={round(fm['roe'],1)}%、资产质量已核验）")

    # 门禁 5（V4.2）：现价反推透支历史5年峰值倍数硬证伪
    _rvt = fx.get("reverseValuationTension") if isinstance(fx.get("reverseValuationTension"), dict) else {}
    _peak5 = _f(_rvt.get("histPeakProfit5y"))
    if _peak5 is not None and _peak5 > 0 and _base_cap_g and _base_cap_g > 0:
        _req15 = _base_cap_g / 15.0
        if _req15 > 2.0 * _peak5:
            _rev_support = False
            for _ev in ev_by.values():
                if not isinstance(_ev, dict) or _ev.get("quote_verified") is not True or _ev.get("numeric_value") is None:
                    continue
                _txt = " ".join(str(_ev.get(k) or "") for k in ("target_fact", "fact_summary", "verbatim_quote"))
                if any(w in _txt for w in ("新增产能", "新产能", "在建产能", "投产", "扩产", "产能释放",
                                           "在手订单", "新签订单", "新签合同", "订单金额", "重大合同", "中标")):
                    _rev_support = True
                    break
            _dbe = fx.get("dynamicBookEquity") if isinstance(fx.get("dynamicBookEquity"), dict) else {}
            _latest2q = _f(_dbe.get("latest2qAnnualizedNp")) or _f(fx.get("latest2qAnnualizedNp"))
            if _latest2q is not None and _latest2q >= _req15:
                _rev_support = True
            if not _rev_support:
                _cap_status("reference_only")
                _ratio_pk = round(_req15 / _peak5, 2)
                _rule("system", "REVERSE_PEAK_UNSUPPORTED",
                      f"基准市值隐含 15x 等效利润 {round(_req15,2)} 亿，超过近5年历史峰值归母净利 {round(_peak5,2)} 亿的 {_ratio_pk} 倍(>2.0x)，"
                      "且无已核验新增产能/在手订单/最新单季年化利润支撑：降为 reference_only", "reference_only")
                gaps.append(f"中性估值要求盈利达到历史 5 年峰值（{round(_peak5,2)} 亿）的 {_ratio_pk} 倍以上，但尚无已核验产能或订单增量支撑，降为参考区间")

    # 门禁 6（V4.2）：类债分红锚必须通过真自由现金流覆盖与真股息校验
    _div_units = [u for u in units if isinstance(u, dict) and (
        u.get("profit_mode") == "dividend_bond"
        or any(str(v.get("var_role") or "").lower() in ("dividend", "div", "yield", "yield_pct")
               or "分红" in str(v.get("label") or "") for v in (u.get("variables") or []))
    )]
    if _div_units:
        _dq_g = fx.get("dividendQuality") if isinstance(fx.get("dividendQuality"), dict) else {}
        if not _dq_g.get("trueDividendBondEligible"):
            _cap_status("reference_only")
            _rule("system", "DIVIDEND_QUALITY_GATE",
                  "类债分红模型未通过真自由现金流覆盖/真股息资格校验（需股息率≥3%、非停分红、3年FCF>0 且覆盖分红≥0.8、扣合同负债负债率≤0.68）："
                  "降为 reference_only 仅作参考", "reference_only")
            gaps.append("自由现金流未覆盖分红或不满足真类债资格，不构成类债保护")

    # ---- 律 3：未兑现扩张锁运行率 ----
    for u in units:
        if u.get("topology") == "T6" or u.get("role") == "pass_through_trade":
            continue
        for v in (u.get("variables") or []):
            lbl = str(v.get("label") or "") + str(v.get("id") or "")
            unit = str(v.get("unit") or "")
            ug = unit_group(unit)
            is_vol_like = (
                v.get("var_role") in ("qty", "volume", "capacity")
                or (ug == "volume" and any(tok in unit for tok in ("吨", "台", "辆", "套", "条", "颗", "件", "P", "GW", "GWh", "MWh", "TEU", "头", "只", "间", "户")))
                or re.search(r"销量|产量|出货|交付|产能|用户数|门店数", lbl)
            )
            if not is_vol_like:
                continue
            base_v = _f(v.get("base"))
            rr = _v4_actual_run_rate(v, raw, fx, bp)
            if base_v is None or rr is None or rr <= 0:
                continue
            deliv_verified = bool(v.get("delivery_verified"))
            ab = str(v.get("anchor_basis") or "")
            if ab.startswith("verified_evidence:"):
                ev = ev_by.get(ab.split(":", 1)[1])
                if isinstance(ev, dict) and ev.get("quote_verified") is True:
                    txt = str(ev.get("fact_summary") or "") + str(ev.get("verbatim_quote") or "")
                    if not any(w in txt for w in ("规划", "预计", "拟", "目标", "计划", "可研")):
                        deliv_verified = True
            if base_v > rr * 1.15 and not deliv_verified:
                old_t = (v.get("low"), v.get("base"), v.get("high"))
                new_low = round(rr, 4)
                v["low"] = new_low
                if _f(v.get("base")) is None or float(v["base"]) < new_low:
                    v["base"] = new_low
                if _f(v.get("high")) is not None and float(v["high"]) < new_low:
                    v["high"] = new_low
                v["run_rate_locked"] = new_low
                _cap_status("reference_only")
                _rule("system", "UNREALIZED_EXPANSION_LOCK",
                      f"{u.get('name')}.{v.get('label')} 基准 {base_v} 高于最新单季年化/现成运行率 {round(rr,2)} 超 15% 且无已验真实交付，"
                      f"bear 锁当前运行率（原三档 {old_t} → low={new_low}）", "bear_lock_and_reference")
                gaps.append(f"{u.get('name')}.{v.get('label')} 未兑现扩张已锁定当前运行率 {new_low}，状态降为 reference_only")

    # ---- 律 4：跨周期暴利顶 / 衰退低 ROIC PE 封顶（仅公司自身财务序列） ----
    roe = fm["roe"]
    gm_now, gm_med = fm["gm_now"], fm["gm_med"]
    capex_to_ocf = _f(fx.get("capexToOcf5y"))
    fixed_asset_ratio = None
    try:
        b0 = ((raw.get("finance") or {}).get("balance") or [{}])[0]
        if isinstance(b0, dict):
            fa = (_f(b0.get("fixed_asset")) or 0.0) + (_f(b0.get("cip")) or 0.0)
            ta = _f(b0.get("total_assets"))
            if ta and ta > 0:
                fixed_asset_ratio = fa / ta
    except Exception:  # noqa: BLE001
        fixed_asset_ratio = None
    is_light_asset = bool((capex_to_ocf is not None and capex_to_ocf < 0.25) and (fixed_asset_ratio is None or fixed_asset_ratio < 0.2))
    is_peak = (not is_light_asset) and (
        (roe is not None and roe > 35.0)
        or (gm_now is not None and gm_med is not None and gm_now > gm_med + 15.0)
    )
    if is_peak:
        _cap_status("reference_only")
        annual_revs = [_f(a.get("revenue")) for a in fm["annual"][:5]]
        annual_revs = [x for x in annual_revs if x is not None and x > 0]
        latest_rev = annual_revs[0] if annual_revs else None
        med_rev = sorted(annual_revs)[len(annual_revs) // 2] if annual_revs else None
        scale = 1.0
        if latest_rev and med_rev and med_rev > 0 and latest_rev > 0 and med_rev < latest_rev:
            scale = max(0.2, med_rev / latest_rev)
            for u in units:
                for v in (u.get("variables") or []):
                    if (unit_group(str(v.get("unit") or "")) == "price" or v.get("var_role") in ("price", "asp")):
                        ba = _f(v.get("base"))
                        if ba is not None and ba > 0:
                            nba = round(ba * scale, 4)
                            lo = _f(v.get("low"))
                            hi = _f(v.get("high"))
                            v["base"] = nba
                            if lo is not None and lo > nba:
                                v["low"] = nba
                            if hi is not None and hi < nba:
                                v["high"] = nba
            _rule("system", "PEAK_PRICE_NORMALIZED",
                  f"暴利顶信号（ROE={round(roe,1) if roe is not None else '—'}%，毛利率={round(gm_now,1) if gm_now is not None else '—'}% vs 5年中位 {round(gm_med,1) if gm_med is not None else '—'}%）"
                  f"：中性价格按近 4~5 年营收中位反推拉回 ×{round(scale,3)}", "reference_only")
        # PB 交叉封顶：(上年末普通股净资产 + 当年预计利润) × 历史中枢 PB
        ev_mid = _v4_safe_eval(bp, raw, fx)
        base_profit = None
        base_mcap = None
        if ev_mid:
            base_profit = _f(((ev_mid.get("scenario_details") or {}).get("base") or {}).get("parent_profit"))
            base_mcap = _f((ev_mid.get("caps") or {}).get("baseCap"))
        anc = fx.get("marketImpliedAnchors") if isinstance(fx.get("marketImpliedAnchors"), dict) else {}
        pb_info = anc.get("pb") if isinstance(anc.get("pb"), dict) else {}
        pb_med = _f(pb_info.get("median"))
        if pb_med is None:
            vh = raw.get("valuation_history") if isinstance(raw.get("valuation_history"), dict) else {}
            pbh = vh.get("pb_mrq") if isinstance(vh.get("pb_mrq"), dict) else {}
            pb_med = _f(pbh.get("median"))
        ord_eq = fm["ordinaryEquity"] or fm["equity"]
        if pb_med and ord_eq and ord_eq > 0 and base_profit is not None:
            cap_mcap = round((ord_eq + max(0.0, base_profit)) * pb_med, 2)
            if base_mcap and base_mcap > cap_mcap and cap_mcap > 0:
                fac = cap_mcap / base_mcap
                if isinstance(bp.get("pe"), dict):
                    bp["pe"] = _v4_scale_pe_dict(bp["pe"], fac)
                for u in units:
                    if isinstance(u.get("pe"), dict) and u.get("profit_mode") != "pb_equity":
                        u["pe"] = _v4_scale_pe_dict(u["pe"], fac)
                bp["_pb_cross_cap"] = {"capMcapYi": cap_mcap, "pbMedian": pb_med, "baseEquityYi": ord_eq,
                                       "baseProfitYi": round(base_profit, 2), "scaleFactor": round(fac, 4)}
                _rule("system", "PEAK_PB_CROSS_CAP",
                      f"暴利顶 PB 交叉封顶：({round(ord_eq,1)}+预计利润{round(base_profit,1)})×历史中枢PB {round(pb_med,2)} = {cap_mcap} 亿，"
                      f"原中性市值 {round(base_mcap,1)} 亿 → 按 ×{round(fac,3)} 压缩 PE", "reference_only")
                gaps.append(f"暴利顶阶段按 (普通股净资产+预计利润)×历史中枢PB 交叉封顶 {cap_mcap} 亿元，状态降为 reference_only")
            elif base_mcap and cap_mcap > 0:
                bp["_pb_cross_cap"] = {"capMcapYi": cap_mcap, "pbMedian": pb_med, "baseEquityYi": ord_eq,
                                       "baseProfitYi": round(base_profit, 2), "scaleFactor": 1.0}
        if "PEAK_PRICE_NORMALIZED" not in [r.get("code") for r in rules] and "PEAK_PB_CROSS_CAP" not in [r.get("code") for r in rules]:
            _rule("system", "PEAK_CROSS_CAP",
                  "暴利顶信号触发：无历史PB中枢/预计利润数据做交叉封顶，直接降为 reference_only", "reference_only")
            gaps.append("暴利顶阶段缺少历史PB中枢交叉验证，状态降为 reference_only")

    # 衰退低 ROIC PE 上限 14~15x（不抬下限；仅压缩上限）
    rev_yoy, deduct_yoy = fm["rev_yoy"], fm["deduct_yoy"]
    double_decline = (rev_yoy is not None and rev_yoy < 0 and deduct_yoy is not None and deduct_yoy < 0)
    low_cagr = (fm["rev_cagr3"] is not None and fm["rev_cagr3"] < 3.0 and fm["roic"] is not None and fm["roic"] < 10.0)
    if double_decline or low_cagr:
        def _cap_unit_pe(pe_obj):
            return _v4_cap_pe_upper(pe_obj, 15.0)
        if isinstance(bp.get("pe"), dict):
            bp["pe"] = _cap_unit_pe(bp["pe"])
        for u in units:
            if u.get("profit_mode") in ("pb_equity", "dividend_bond", "event_mcap") or u.get("topology") in ("T6",):
                continue
            if isinstance(u.get("pe"), dict):
                u["pe"] = _cap_unit_pe(u["pe"])
            for v in (u.get("variables") or []):
                if _v4_is_pe_multiple_var(v):
                    vals = sorted(min(float(v[k]), 15.0) for k in ("low", "base", "high") if _f(v.get(k)) is not None)
                    if len(vals) == 3:
                        v["low"], v["base"], v["high"] = [round(x, 4) for x in vals]
                        _rule("system", "DECLINE_PE_VAR_CAP",
                              f"衰退/低增长 PE 上限同步压缩变量[{v.get('label') or v.get('id')}]三档至 ≤15x")
        _rule("system", "DECLINE_PE_CAP",
              f"营收与扣非双降或 3 年营收 CAGR<3% 且 ROIC<10%（营收同比={rev_yoy if rev_yoy is None else round(rev_yoy,1)}%，"
              f"扣非同比={deduct_yoy if deduct_yoy is None else round(deduct_yoy,1)}%，营收CAGR3={fm['rev_cagr3'] if fm['rev_cagr3'] is None else round(fm['rev_cagr3'],1)}%，"
              f"ROIC={fm['roic']}）：权益 PE 上限压至 15x（不抬下限）")

    # ---- 律 5：资产负债表清偿优先 + 刚性成本杠杆 ----
    # 普通股净资产变量扣永续债/其他权益工具
    ord_eq = fm["ordinaryEquity"] or fm["equity"]
    if fm["ordinaryEquity"] is not None and fm["equity"] is not None and fm["ordinaryEquity"] < fm["equity"] - 1e-6:
        for u in units:
            for v in (u.get("variables") or []):
                lbl = str(v.get("label") or "") + str(v.get("id") or "")
                is_eq_var = (v.get("var_role") in ("equity", "book_equity") or u.get("profit_mode") == "pb_equity" and any(w in lbl for w in ("净资产", "权益", "equity")))
                if not is_eq_var:
                    continue
                ba = _f(v.get("base"))
                if ba is None or ba <= 0 or fm["ordinaryEquity"] <= 0:
                    continue
                if ba > fm["ordinaryEquity"] * 1.01:
                    fac = fm["ordinaryEquity"] / ba
                    for k in ("low", "base", "high"):
                        if _f(v.get(k)) is not None:
                            v[k] = round(float(v[k]) * fac, 4)
                    _rule("system", "OTHER_EQUITY_DEDUCTED",
                          f"普通股权益变量 {v.get('label') or v.get('id')} 按扣除其他权益工具/永续债后的普通股净资产 "
                          f"{round(fm['ordinaryEquity'],2)} 亿校正（原 {round(ba,2)} 亿，×{round(fac,4)}）")
                    gaps.append("普通股权益已扣除其他权益工具（永续债/优先股）后建模")
    ex_contract = _f(fx.get("exContractDebtRatio"))
    roe = fm["roe"]
    fcf3 = _f(fx.get("fcf3ySum"))
    ev_true_pe = _f(fx.get("truePeFullObligationNetCash")) or _f(fx.get("truePeFullLiabExContractLiab")) or _f(fx.get("truePeIbMarketCapAfterNetCash"))
    # 含债真实回本年数 (baseCap + netIbDebt) / 前瞻归母利润：仅对真正净有息负债且净有息债/市值>25% 的非存款类生效（V3 EV 门禁同口径）
    ev_payback = None
    ev_payback_bad = False
    try:
        _ev_l5 = _v4_safe_eval(bp, raw, fx)
        _caps_l5 = (_ev_l5 or {}).get("caps") or {}
        _base_cap_l5 = _f(_caps_l5.get("baseCap"))
        _fwd_np_l5 = _f((((_ev_l5 or {}).get("scenario_details") or {}).get("base") or {}).get("parent_profit"))
        if _fwd_np_l5 is None or _fwd_np_l5 <= 0:
            _fwd_np_l5 = _f(fx.get("sustainableProfit")) or _f(fx.get("normalProfitRef")) or fm["np_ttm"]
        _nibd_l5 = _f(fx.get("netIbDebt"))
        _mcap_l5 = _f(fx.get("mcap")) or _f(((raw.get("quote") or {}).get("market_cap")))
        if (_base_cap_l5 and _base_cap_l5 > 0 and _nibd_l5 is not None and _nibd_l5 > 0
                and _mcap_l5 and _mcap_l5 > 0 and (_nibd_l5 / _mcap_l5) > 0.25
                and _fwd_np_l5 is not None and _fwd_np_l5 > 0):
            ev_payback = round((_base_cap_l5 + _nibd_l5) / _fwd_np_l5, 2)
            ev_payback_bad = bool(ev_payback > 20.0)
    except Exception:  # noqa: BLE001
        ev_payback = None
        ev_payback_bad = False
    if (not _v4_is_deposit_structure(raw, fx, bp) and ex_contract is not None and ex_contract > 0.60
            and roe is not None and roe < 20.0 and ((fcf3 is not None and fcf3 < 0) or ev_payback_bad)):
        _cap_status("reference_only")
        _rule("system", "BALANCE_SHEET_PRIORITY",
              f"扣合同负债真实负债率 {round(ex_contract*100,1)}%>60%、ROE {round(roe,1)}%<20%，"
              f"且近3年累计FCF={fcf3}亿 / 含债真实回本年数={ev_payback} 超标：清偿优先，封顶 reference_only 不给可执行买点",
              "reference_only")
        gaps.append("资产负债表清偿优先：高扣合同负债负债率叠加低 ROE 与失血/含债回本偏长，仅给参考区间不给可执行买点")

    # 薄利业务刚性成本压力测试（合并净利率<8%）
    nm = fm["net_margin"]
    rev_m = fm["revenue_for_margin"]
    np_m = fm["np_ttm"]
    if nm is not None and nm < 8.0:
        if nm > 0 and np_m is not None and rev_m and rev_m > 0:
            for cut in (5, 10):
                evap = cut / nm * 100.0
                new_np = np_m - rev_m * cut / 100.0
                stress_tests.append({
                    "scenario": f"终端降价{cut}%", "profit_evaporation_pct": round(evap, 1),
                    "new_profit_yi": round(new_np, 2),
                    "note": f"净利率 {round(nm,1)}% 下刚性成本不变，终端降价 {cut}% 使净利润蒸发约 {round(evap,1)}%（{round(np_m,2)}→{round(new_np,2)} 亿元）",
                })
        else:
            for cut in (5, 10):
                stress_tests.append({
                    "scenario": f"终端降价{cut}%", "profit_evaporation_pct": None, "new_profit_yi": None,
                    "note": f"合并净利率 {round(nm,1)}%（≤0）：终端降价 {cut}% 将直接放大亏损，刚性成本缺乏缓冲",
                })
        _rule("system", "THIN_MARGIN_STRESS", "合并净利率低于 8%：已计算终端降价 5%/10% 的刚性成本利润蒸发压力测试", "sensitivity_first")

    # ---- 律 6：纯财务韧性折扣 + 定量触发器 / bullCap 减仓线 ----
    gm_traj = fx.get("gm3yTrajectory") if isinstance(fx.get("gm3yTrajectory"), dict) else {}
    gm_range = fm["gm_range"]
    if gm_traj.get("range_pp") is not None:
        gm_range = _f(gm_traj.get("range_pp")) if gm_range is None else max(gm_range, _f(gm_traj.get("range_pp")) or 0.0)
    gm_mono = bool(gm_traj.get("monotonic_decline_3y"))
    profit_stable = bool(gm_med is not None and gm_med > 10 and (gm_range is None or gm_range <= 10.0) and not gm_mono)
    fcf_conv = _f(fx.get("fcfConversion"))
    if fcf3 is not None and fcf3 < 0:
        fcf_cls = "weak"
    elif fcf_conv is not None and fcf_conv >= 0.8:
        fcf_cls = "strong"
    elif fcf_conv is not None and fcf_conv < 0.4:
        fcf_cls = "weak"
    else:
        fcf_cls = "medium"
    if ex_contract is not None:
        balance_cls = "strong" if ex_contract <= 0.45 else ("weak" if ex_contract > 0.65 else "medium")
    else:
        nibd = _f(fx.get("netIbDebt"))
        balance_cls = "strong" if (nibd is not None and nibd <= 0) else "medium"
    moat_evidence = False
    for ev in ev_by.values():
        if not isinstance(ev, dict):
            continue
        txt = " ".join(str(ev.get(k) or "") for k in ("fact_summary", "verbatim_quote", "structural_fact"))
        if ev.get("quote_verified") is True and any(w in txt for w in ("最低成本", "成本领先", "成本优势", "成本最低", "规模优势", "护城河")):
            moat_evidence = True
            break
        if (ev.get("quote_verified") is True and ev.get("numeric_value") is not None
                and "元/" in str(ev.get("unit") or "") and any(w in txt for w in ("完全成本", "单位成本"))):
            moat_evidence = True
            break
    strong_n = sum([1 if profit_stable else 0, 1 if fcf_cls == "strong" else 0,
                    1 if balance_cls == "strong" else 0, 1 if moat_evidence else 0])
    weak_n = sum([1 if (gm_mono or (gm_range is not None and gm_range > 15.0)) else 0,
                  1 if fcf_cls == "weak" else 0, 1 if balance_cls == "weak" else 0])
    fragile = bool((nm is not None and nm < 8.0) or (fcf3 is not None and fcf3 < 0)
                   or (ex_contract is not None and ex_contract > 0.65)
                   or (roe is not None and roe < 5.0))
    # V4.1：周期底部成本龙头校准（薄利/低 ROE 不等于脆弱组装厂）
    _ord_eq_6 = fm["ordinaryEquity"] or fm["equity"]
    _nibd_6 = _f(fx.get("netIbDebt"))
    _lev_ratio_6 = (_nibd_6 / _ord_eq_6) if (_nibd_6 is not None and _ord_eq_6 and _ord_eq_6 > 0) else None
    _fcf_ok_6 = bool((fcf3 is not None and fcf3 > 0) or bool(fx.get("capexHarvestInflection")))
    _bottom_distress = bool((nm is not None and nm < 8.0) or (roe is not None and roe < 5.0))
    _cost_leader_fin = bool((gm_med is not None and gm_med >= 15.0) and _fcf_ok_6
                            and _lev_ratio_6 is not None and _lev_ratio_6 <= 0.75)
    _cycle_cost_leader = bool(_bottom_distress and _cost_leader_fin
                              and ((fm["np_ttm"] is not None and fm["np_ttm"] <= 0)
                                   or (fm["roic"] is not None and fm["roic"] >= 6.0)))
    if _cycle_cost_leader:
        fragile = False
    if _cycle_cost_leader:
        if moat_evidence:
            safety_discount = 0.9 if fcf_cls in ("strong", "medium") else 0.85
        else:
            safety_discount = 0.8
        _rule("system", "CYCLE_COST_LEADER_RESILIENCE",
              f"周期底部成本龙头豁免薄利脆弱误判（5年毛利中位={gm_med}≥15、3年FCF/过峰与杠杆≤0.75满足、"
              f"已核成本护城河={moat_evidence}）→ 安全边际折扣 {safety_discount}", "discount")
    elif strong_n >= 3 and weak_n == 0 and not fragile:
        safety_discount = 0.9
    elif weak_n >= 2 or fcf_cls == "weak" or fragile:
        safety_discount = 0.7
    else:
        safety_discount = 0.8
    if fragile and safety_discount > 0.8:
        safety_discount = 0.8
    resilience = {
        "profitStable": profit_stable, "gmMedian": gm_med, "gmRangePp": gm_range,
        "gmMonotonicDecline3y": gm_mono, "fcfClass": fcf_cls, "fcfConversion": fcf_conv,
        "balanceClass": balance_cls, "exContractDebtRatio": ex_contract,
        "netMarginPct": round(nm, 2) if nm is not None else None,
        "moatEvidenceVerified": moat_evidence, "strongCount": strong_n, "weakCount": weak_n,
        "fragile": fragile, "safetyDiscount": safety_discount,
    }
    _rule("system", "RESILIENCE_DISCOUNT",
          f"纯财务韧性四指标（毛利稳定={profit_stable}, FCF={fcf_cls}, 负债={balance_cls}, 已核护城河={moat_evidence}）"
          f"→ 安全边际折扣 {safety_discount}；脆弱业务不得给 0.9", "discount")

    # 定量触发器（由叶变量三档反算；V4.1 剔除倍数变量与零带宽单点变量 + 负基准修复）
    triggers: list[dict] = []
    leaf_vars = []
    for u in units:
        if u.get("topology") == "T6" or u.get("role") == "pass_through_trade":
            continue
        for v in (u.get("variables") or []):
            ba0 = _f(v.get("base"))
            if ba0 is None:
                continue
            if _v4_is_multiple_var(v):
                continue
            _role0 = str(v.get("var_role") or "").lower()
            _lbl0 = str(v.get("label") or "") + str(v.get("id") or "")
            if fm["np_ttm"] is not None and fm["np_ttm"] <= 0 and ba0 <= 0 and (
                    _role0 in ("profit", "equity") or any(w in _lbl0 for w in ("利润", "净利", "净资产"))):
                continue  # TTM 亏损股禁止用负数利润变量生成“-12/-10/-8”式触发线
            lo0, hi0 = _f(v.get("low")), _f(v.get("high"))
            if lo0 is None or hi0 is None:
                continue
            if abs(hi0 - lo0) <= max(1e-6, 0.01 * abs(ba0)):
                continue  # 零带宽单点常数不作为触发器
            role_pri = {"qty": 0, "price": 1, "profit": 0, "equity": 0, "backlog": 1,
                        "margin": 2, "cost": 2, "revenue": 1}.get(str(v.get("var_role") or ""), 3)
            leaf_vars.append((role_pri, u, v))
    leaf_vars.sort(key=lambda x: x[0])
    for _, u, v in leaf_vars[:4]:
        if len(triggers) >= 2:
            break
        lbl = str(v.get("label") or v.get("id") or "")
        unit = str(v.get("unit") or "")
        lo, ba, hi = _f(v.get("low")), _f(v.get("base")), _f(v.get("high"))
        if None in (lo, ba, hi):
            continue
        if _v4_trigger_dup(lbl, triggers):
            continue
        direction = str(v.get("direction") or "higher_better")
        if direction == "lower_better":
            confirm_v, falsify_v = lo, hi
            confirm_txt = f"持续 ≤ {_fmt_t(confirm_v)}{unit}（乐观/低成本档）"
            falsify_txt = f"高于 {_fmt_t(falsify_v)}{unit}（保守档）"
            action = f"降至 ≤{_fmt_t(confirm_v)}{unit} 兑现乐观情景；升破 {_fmt_t(falsify_v)}{unit} 下修至悲观情景并减仓"
        else:
            confirm_v, falsify_v = hi, lo
            confirm_txt = f"持续 ≥ {_fmt_t(confirm_v)}{unit}（乐观档）"
            falsify_txt = f"跌破 {_fmt_t(falsify_v)}{unit}（保守档）"
            action = f"达到 ≥{_fmt_t(confirm_v)}{unit} 兑现乐观情景并分批减仓；跌破 {_fmt_t(falsify_v)}{unit} 下修至悲观情景"
        triggers.append({
            "t": f"{u.get('name') or ''} · {lbl}（当前基准 {_fmt_t(ba)}{unit}）",
            "confirm": confirm_txt, "falsify": falsify_txt, "action": action,
        })
        trigger_hints.append(f"{u.get('name') or ''}{lbl}：基准 {_fmt_t(ba)}{unit}，乐观 {_fmt_t(hi)}{unit} / 保守 {_fmt_t(lo)}{unit}")

    # 单点利润/无带宽度量：按基准归母净利 ±10% + 毛利率/扣非/现金流自动生成真实带宽度量
    auto_tr: list[dict] = []
    _np_ttm_t = fm["np_ttm"]
    if _np_ttm_t is not None and _np_ttm_t > 0:
        _hi_t, _lo_t = round(_np_ttm_t * 1.10, 2), round(_np_ttm_t * 0.90, 2)
        auto_tr.append({
            "t": "滚动归母净利润", "confirm": f"滚动归母净利 ≥ {_hi_t}亿元（基准 +10%）",
            "falsify": f"跌破 {_lo_t}亿元（基准 -10%）",
            "action": "高于 +10% 确认景气上修；低于 -10% 下修至悲观档并减仓",
        })
    elif _np_ttm_t is not None and _np_ttm_t <= 0:
        auto_tr.append({
            "t": "扣非归母与经营现金流",
            "confirm": "单季及滚动扣非归母净利扭亏转正（>0亿元）且经营现金流净额为正",
            "falsify": "单季及滚动扣非归母净利继续为负或经营现金流净额转负",
            "action": "扭亏且现金流转正确认修复；继续恶化维持谨慎并降低仓位",
        })
    _gm_t, _dy_t = fm.get("gm_now"), fm.get("deduct_yoy")
    if _gm_t is not None:
        auto_tr.append({
            "t": "单季毛利率与扣非同比",
            "confirm": f"单季毛利率不低于 {round(float(_gm_t), 1)}% 且扣非同比不再恶化",
            "falsify": "单季毛利率环比下滑超2个百分点或扣非同比明显恶化",
            "action": "毛利与扣非同步走弱则下修情景权重并降低仓位",
        })
    if len(auto_tr) < 2:
        auto_tr.append({
            "t": "经营现金流与资产负债安全垫",
            "confirm": "经营现金流为正且扣合同负债真实负债率不上升",
            "falsify": "经营现金流转负或真实负债率明显上升",
            "action": "恶化则降低仓位并复核清偿优先底线",
        })
    for _at in auto_tr:
        if len(triggers) >= 2:
            break
        if not _v4_trigger_dup(_at["t"], triggers):
            triggers.append(_at)

    # bullCap 乐观兑现减仓线（用当前模型评估的 bullCap 反算股价）
    ev_caps = _v4_safe_eval(bp, raw, fx)
    caps_now = (ev_caps or {}).get("caps") or {}
    bull_sell = None
    shares = _f(fx.get("shares"))
    if bull_sell is None and shares and shares > 0 and caps_now.get("bullCap"):
        bp_price = round(float(caps_now["bullCap"]) / shares, 2)
        bull_sell = {
            "bullPrice": bp_price,
            "price": round(bp_price * 0.9, 2),
            "note": f"乐观档目标价 {bp_price} 元；进入其 90%（{round(bp_price * 0.9, 2)} 元）以上分批兑现减仓",
        }

    final_status = status_cap
    if final_status == "reliable" and non_fact_vars:
        final_status = "reference_only"
    actionable = bool(final_status == "reliable")
    if final_status == "reference_only":
        actionable = False

    if stress_tests:
        notes.append("薄利刚性成本压力测试已写入敏感性首行")
    notes.extend([r["detail"] for r in rules[:8]])

    return {
        "blueprint": bp,
        "status": final_status,
        "actionable_buy": actionable,
        "safety_discount": safety_discount,
        "discount_origin": "system",
        "discount_reason": f"纯财务韧性折扣（强项 {strong_n}/4，弱项 {weak_n}，脆弱={fragile}）",
        "minority_ratio": _f(fx.get("minorityRatioEst")) or 0.0,
        "minority_ratio_override": None,
        "rules": rules,
        "notes": notes,
        "gaps": gaps,
        "trigger_hints": trigger_hints,
        "triggers": triggers,
        "bullCapSellLine": bull_sell,
        "stress_tests": stress_tests,
        "dimension_errors": dim_errors,
        "provenance": {"counts": prov_counts, "coreVars": core_var_n, "nonFactVars": non_fact_vars[:8]},
        "resilience": resilience,
        "ref_buy_note": (f"参考买价按安全边际折扣 {safety_discount} 计算；脆弱业务不得给可执行买点" if final_status != "reliable" else ""),
    }
