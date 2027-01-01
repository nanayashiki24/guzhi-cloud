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
    return str(int(x)) if float(x).is_integer() else f"{x:.1f}"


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
