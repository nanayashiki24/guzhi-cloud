# -*- coding: utf-8 -*-
"""确定性估值 Recipe 引擎（作者案例方法 → 可复现的情景骨架/公式步骤）

build_recipe(profile, playbook_id, raw_data, evidence) 返回 ValuationRecipe：
- scenario_caps：有确定性锚的 Playbook（C1 周期、C7 成长/重资产/终局豁免、C4 分红/国债）直接给 caps；
- formula_steps：作者式数量关系/公式步骤（含证据值/来源）；
- kpis：诊断指标（C2 含债 PE/偿还年数、C3 单位经济、市场隐含反推等）；
- gaps/status/buy_discount/validator_hints。

batch_runner 在 LLM 返回后按 Recipe 校准 caps/fairRange/levels（LLM 只负责叙述与交叉验证）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass
class ValuationRecipe:
    playbook_id: str
    class_id: str
    status: str = "reliable"  # reliable / reference_only / insufficient_anchor
    mode: str = ""
    buy_discount: float = 0.9
    scenario_caps: Optional[dict] = None  # {bearCap, baseCap, bullCap, anchor_note, ...}
    fair_hint: Optional[dict] = None
    formula_steps: list[str] = field(default_factory=list)
    inputs: list[dict] = field(default_factory=list)
    kpis: dict = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    validator_hints: list[str] = field(default_factory=list)
    evidence_items: list[dict] = field(default_factory=list)
    evidence_unanswered: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "playbook": self.playbook_id,
            "class": self.class_id,
            "status": self.status,
            "mode": self.mode,
            "buyDiscount": self.buy_discount,
            "caps": self.scenario_caps,
            "formulaSteps": self.formula_steps[:8],
            "kpis": self.kpis,
            "gaps": self.gaps[:10],
            "evidenceCount": len(self.evidence_items),
            "unanswered": self.evidence_unanswered[:8],
        }


def _f(v) -> Optional[float]:
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _evidence_steps(evidence) -> list[str]:
    steps: list[str] = []
    if evidence is None:
        return steps
    for it in getattr(evidence, "items", []) or []:
        if it.value is None:
            continue
        tag = "推算/代理" if it.quality in ("derived", "estimate") else ("传闻" if it.quality == "rumor" else "公开事实")
        steps.append(f"[{it.field}] {it.value} {it.unit or ''}（{tag}；{it.source_title or '来源见检索原文'}；{it.raw_quote[:100]}）")
    return steps[:8]


def _dedupe_gaps(*lists) -> list[str]:
    out, seen = [], set()
    for lst in lists:
        for g in lst or []:
            s = str(g).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _cycle_recipe(profile, playbook_id: str, raw_data: dict, evidence) -> ValuationRecipe:
    from .anchors import compute_cycle_pb_anchors
    a = compute_cycle_pb_anchors(raw_data or {})
    rec = ValuationRecipe(playbook_id=playbook_id, class_id="C1_cycle_price",
                          buy_discount=0.7, mode="cycle")
    rec.formula_steps = [
        "主锚：PB历史分位×归母净资产 或 中周期正常化盈利×周期PE（8/10/12倍）",
        "交叉：公开经营量价表（产量/销量×(中周期均价−单位成本) 或 单箱/头均经济性）",
    ] + _evidence_steps(evidence)
    if a:
        rec.scenario_caps = {
            "bearCap": a["bearCap"], "baseCap": a["baseCap"], "bullCap": a["bullCap"],
            "anchor_note": (f"程序化周期锚：PB {a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']}"
                            + ("；含中周期正常化盈利锚" if a.get("profit_anchor") else "")),
            "pb": a.get("pb"), "cycle_position": a.get("cycle_position"),
            "profit_anchor": a.get("profit_anchor"),
        }
        if a.get("loss_floor"):
            rec.status = "reference_only"
            rec.gaps.append("TTM亏损：周期正常化盈利锚为情景假设（作者牧原/新五丰口径），仅参考")
        if a.get("profit_anchor"):
            pa = a["profit_anchor"]
            rec.formula_steps.insert(0, f"正常化盈利={pa['normalized_net_profit']}亿×8/10/12PE → "
                                        f"{pa['bearCap']}/{pa['baseCap']}/{pa['bullCap']}亿")
    else:
        rec.status = "reference_only"
        rec.gaps.append("缺PB历史分位/归母净资产/年度利润，无法建立周期PB/盈利锚")
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    rec.inputs = [
        {"key": "ttm_net_profit", "value": (profile.derived or {}).get("ttm_net_profit") if profile else None, "source": "底座TTM"},
        {"key": "pb_median", "value": (a.get("pb") or {}).get("history_median") if a else None, "source": "底座历史PB分位"},
    ]
    return rec


def _dividend_recipe(profile, raw_data: dict, evidence) -> ValuationRecipe:
    d = (profile.derived if profile is not None else {}) if profile is not None else {}
    rec = ValuationRecipe(playbook_id="DIVIDEND_BOND", class_id="C4_dividend_stable",
                          buy_discount=0.9, mode="dividend_bond")
    div = _f(d.get("annual_dividend_total"))
    y = _f(d.get("yield_10y"))
    np0 = _f(d.get("ttm_net_profit"))
    if np0 is None or np0 <= 0:
        np0 = _f(d.get("recent4_positive_avg"))
    rec.kpis = {"annual_dividend": div, "yield_10y": y, "normalized_profit": np0}
    rec.formula_steps = [
        "作者公式：合理市值 = 年度分红总额 ÷ 10年期国债收益率；+100bp 压力情景",
        "交叉：正常化归母净利×PE（低利率使类债锚远高于利润锚时，base 以可验证利润PE为上限并解释）",
    ] + _evidence_steps(evidence)
    if div and y and y > 0 and np0 and np0 > 0:
        bond_cap = div / (y / 100.0)
        stress_cap = div / ((y + 1.0) / 100.0)
        p_bear, p_base, p_bull = np0 * 12.0, np0 * 19.0, np0 * 23.0
        base_cap = min(bond_cap, p_base)
        bull_cap = min(bond_cap, max(p_bull, base_cap))
        bear_cap = min(stress_cap, max(p_bear, base_cap * 0.6))
        if bear_cap >= base_cap:
            bear_cap = base_cap * 0.6
        cur_pb_cap = None
        eq = _f(d.get("parent_equity"))
        pb = _f(d.get("pb"))
        if eq and eq > 0:
            cur_pb_cap = eq * 3.0
            # 利润锚 12/19/23PE 通常已低于 3×PB；若仍超过，至少保持相对顺序
        rec.scenario_caps = {
            "bearCap": round(bear_cap, 2), "baseCap": round(base_cap, 2), "bullCap": round(bull_cap, 2),
            "anchor_note": (f"分红/国债锚 {round(bond_cap, 2)}亿（分红{div}亿÷{y}%）；"
                            f"+100bp压力 {round(stress_cap, 2)}亿；利润PE锚 {round(p_base, 2)}亿"),
            "bond_cap": round(bond_cap, 2), "stress_cap": round(stress_cap, 2),
            "profit_caps": {"bear": round(p_bear, 2), "base": round(p_base, 2), "bull": round(p_bull, 2)},
        }
        rec.formula_steps.insert(0, f"类债锚：{div}亿÷{y}%={round(bond_cap, 2)}亿；+100bp压力={round(stress_cap, 2)}亿；"
                                    f"利润锚：{np0}亿×12/19/23PE={round(p_bear, 2)}/{round(p_base, 2)}/{round(p_bull, 2)}亿")
        if bond_cap > p_bull * 1.5:
            rec.gaps.append(f"当前10年国债收益率仅{y}%，类债锚({round(bond_cap, 2)}亿)显著高于利润PE锚，"
                            "base以可验证正常化利润PE为上限（作者伊利案例：利率+100bp压力见cross）")
    else:
        rec.status = "reference_only"
        rec.gaps.append("缺年度分红总额/10年期国债收益率/正常化利润，无法建立分红国债锚")
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _growth_recipe(profile, playbook_id: str, raw_data: dict, evidence) -> ValuationRecipe:
    rec = ValuationRecipe(playbook_id=playbook_id, class_id="C7_growth_endgame",
                          buy_discount=0.7, mode="growth_anchor")
    rec.formula_steps = [
        "成长锚：TTM归母净利×(1+增速情景)×PE(20/30/40)；bull≤base×1.5",
        "作者纪律：不线性外推；终局推演只入bull/交叉并标靠猜",
    ] + _evidence_steps(evidence)
    if playbook_id == "GROWTH_TERMINAL":
        rec.mode = "terminal_growth"
        rec.status = "reference_only"
        rec.scenario_caps = None
        rec.formula_steps.insert(0, "终局情景法：三档明年归母利润(悲观/中性/乐观)×赛道PE(50-80x)=市值；base=中性情景，不做概率折回")
        rec.gaps.append("终局情景/催化为靠猜假设，区间仅reference_only参考")
    elif playbook_id == "CAPITAL_INTENSIVE_PB":
        from .anchors import compute_heavy_asset_pb_anchors
        a = compute_heavy_asset_pb_anchors(raw_data or {})
        rec.mode = "heavy_asset_pb"
        rec.formula_steps = [
            "重资产PB锚：PB P10/中位/P90×归母净资产；PE/PS/EV-EBITDA/重置成本交叉验证",
            "FCF<0或高投入期不得PE作唯一主锚",
        ] + _evidence_steps(evidence)
        if a:
            rec.scenario_caps = {
                "bearCap": a["bearCap"], "baseCap": a["baseCap"], "bullCap": a["bullCap"],
                "anchor_note": f"程序化重资产PB锚：{a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']}",
                "pb": a.get("pb"),
            }
        else:
            rec.status = "reference_only"
            rec.gaps.append("重资产PB历史分位不足，无法建立PB锚")
    else:
        from .anchors import compute_growth_anchors
        a = compute_growth_anchors(raw_data or {},
                                   peer_data=(profile.derived.get("peers") if profile is not None else None))
        if a:
            rec.scenario_caps = {
                "bearCap": a["bearCap"], "baseCap": a["baseCap"], "bullCap": a["bullCap"],
                "anchor_note": (f"程序化成长锚：cap {a['bearCap']}/{a['baseCap']}/{a['bullCap']}；"
                                f"收入增速封顶 {a.get('revenue_growth_capped')}%"),
            }
            rec.formula_steps.insert(0, f"成长锚：TTM利润 {a.get('ttm_net_profit')} 亿 × 增速/PE情景 → "
                                        f"{a['bearCap']}/{a['baseCap']}/{a['bullCap']}亿")
        else:
            rec.status = "reference_only"
            rec.gaps.append("TTM利润/增长证据不足，无法建立成长锚")
        if playbook_id == "GROWTH_ANCHOR":
            pe = _f((profile.derived if profile is not None else {}).get("pe_ttm"))
            fcf = _f((profile.derived if profile is not None else {}).get("fcf"))
            if (pe is not None and pe > 80) or (fcf is not None and fcf < 0):
                rec.status = "reference_only"
                rec.gaps.append("PE(TTM)>80或FCF为负：成长区间为情景推演，仅参考")
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _high_debt_recipe(profile, raw_data: dict, evidence) -> ValuationRecipe:
    from .anchors import compute_market_implied
    d = (profile.derived if profile is not None else {}) if profile is not None else {}
    rec = ValuationRecipe(playbook_id="HIGH_DEBT", class_id="C2_high_debt",
                          buy_discount=0.7, mode="high_debt")
    mcap = _f(d.get("market_cap"))
    tl = _f(d.get("total_liabilities"))
    cash = _f(d.get("monetary_funds")) or 0.0
    cl = _f(d.get("contract_liab")) or 0.0
    np_ttm = _f(d.get("ttm_net_profit"))
    ib = _f(d.get("interest_bearing_debt"))
    if mcap and tl is not None and np_ttm and np_ttm > 0:
        ev = mcap + tl - cash - cl
        rec.kpis = {
            "ev_total": round(ev, 2), "true_pe_total": round(ev / np_ttm, 2),
            "repay_years": round(max(0.0, tl - cash - cl) / np_ttm, 2),
        }
        if ib is not None:
            ev2 = mcap + ib - cash
            rec.kpis["true_pe_interest_bearing"] = round(ev2 / np_ttm, 2)
        rec.formula_steps = [
            f"作者公式：(市值{mcap}+总负债{tl}−货币现金{cash}−合同负债{cl})÷归母净利{np_ttm}="
            f"{rec.kpis['true_pe_total']}倍；负债消化年数={rec.kpis['repay_years']}年",
            "口径：合同负债可扣（迟早确认收入）；有息负债口径另列交叉",
        ] + _evidence_steps(evidence)
        roe = _f(d.get("roe_ttm"))
        if roe is not None and roe < 25:
            rec.status = "reference_only"
            rec.gaps.append(f"高负债C2且ROE(TTM){roe}%<25%：作者口径原则上不碰，仅参考")
    else:
        rec.status = "reference_only"
        rec.gaps.append("缺市值/总负债/归母净利，无法计算含债PE")
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _capacity_recipe(profile, raw_data: dict, evidence) -> ValuationRecipe:
    d = (profile.derived if profile is not None else {}) if profile is not None else {}
    rec = ValuationRecipe(playbook_id="CAPACITY_UNIT", class_id="C3_capacity_driven",
                          buy_discount=0.7, mode="capacity_unit")
    rec.formula_steps = [
        "作者五因子：产能/数量×单价×利用率→营收×净利率→利润×PE(20-40)",
        "价格敏感性：关键产品价格±10%对利润影响；单P经济=分部收入/净利÷P数（标注推算口径）",
    ] + _evidence_steps(evidence)
    rec.kpis = {"capex_to_revenue": d.get("capex_to_revenue"), "fcf": d.get("fcf"),
                "ttm_net_margin": d.get("ttm_net_margin")}
    pe = _f(d.get("pe_ttm"))
    fcf = _f(d.get("fcf"))
    if (pe is not None and pe > 80) or (fcf is not None and fcf < 0):
        rec.status = "reference_only"
        rec.gaps.append("PE(TTM)>80或FCF为负：产能驱动区间为情景推演，仅参考")
    # 证据不足维度给 gaps
    if evidence is not None:
        unanswered = set(getattr(evidence, "unanswered", []) or [])
        if {"op.capacity", "op.unit_price"} & unanswered:
            rec.gaps.append("缺产能/单价关键证据：五因子表只能部分推演，缺失项须标假设/靠猜")
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _general_recipe(profile, playbook_id: str, class_id: str, raw_data: dict, evidence) -> ValuationRecipe:
    rec = ValuationRecipe(playbook_id=playbook_id, class_id=class_id, buy_discount=0.9, mode="general")
    rec.formula_steps = ["通用五步：选锚→假设→三情景→价格状态→验证", "至少两条独立交叉路径"] + _evidence_steps(evidence)
    d = (profile.derived if profile is not None else {}) if profile is not None else {}
    rec.kpis = {"ttm_net_profit": d.get("ttm_net_profit"), "ttm_revenue": d.get("ttm_revenue"),
                "pe_ttm": d.get("pe_ttm"), "pb": d.get("pb")}
    if playbook_id == "GENERAL" and not d.get("profit_anchor_broken"):
        np0 = _f(d.get("ttm_net_profit"))
        if np0 and np0 > 0:
            # 2026-12-31 审计：GENERAL 由 LLM 自由选锚时出现 0.3~1×PB 远低于盈利的异常
            # （300300 海峡创新：净利1.13亿/净资产2.34亿，被估成0.7~2.34亿=0.6~2×净利）。
            # 设绝对盈利地板：bear/base/bull ≥ 8/12/16×TTM归母净利；若 LLM 区间更高则保留。
            rec.kpis["profit_floor_caps"] = {
                "bearCap": round(np0 * 8.0, 2), "baseCap": round(np0 * 12.0, 2), "bullCap": round(np0 * 16.0, 2),
            }
            rec.formula_steps.append(
                f"盈利地板保护：TTM归母净利{np0}亿×8/12/16PE={round(np0*8,2)}/{round(np0*12,2)}/{round(np0*16,2)}亿（模型低于此则抬升）")
    if playbook_id == "REVERSE_PE":
        from .anchors import compute_market_implied
        mi = compute_market_implied(raw_data or {})
        peers = d.get("peers") or []
        pe_vals = [p.get("pe_ttm") for p in peers if isinstance(p, dict)
                   and isinstance(p.get("pe_ttm"), (int, float)) and p.get("pe_ttm", 0) > 0]
        if pe_vals:
            import statistics
            peer_pe = round(statistics.median(pe_vals), 2)
            rec.kpis["peer_pe_median"] = peer_pe
            np_ttm = _f(d.get("ttm_net_profit"))
            if peer_pe > 0 and np_ttm and np_ttm > 0:
                rec.kpis["required_profit_at_peer_pe"] = round((_f(d.get("market_cap")) or 0) / peer_pe, 2)
        if mi.get("available"):
            rec.kpis["market_implied"] = mi.get("cases")
        rec.formula_steps.insert(0, "作者反推：市值÷参考/同业PE→所需净利→÷TTM净利率→所需营收")
    # 高负债 overlay：即便利润锚失效走资产地板/通用，也保留作者万科式 EV/净负债 lens
    try:
        debt_ratio = _f(d.get("debt_ratio"))
        ib_eff = _f(d.get("interest_bearing_ratio_eff"))
        is_dev = bool(d.get("is_developer"))
        if debt_ratio is not None and debt_ratio > 60 and ((ib_eff is not None and ib_eff >= 0.35) or is_dev):
            mcap0 = _f(d.get("market_cap"))
            tl0 = _f(d.get("total_liabilities"))
            cash0 = _f(d.get("monetary_funds")) or 0.0
            cl0 = _f(d.get("contract_liab")) or 0.0
            np0 = _f(d.get("ttm_net_profit"))
            ib0 = _f(d.get("interest_bearing_debt"))
            if mcap0 and tl0 is not None:
                ev0 = mcap0 + tl0 - cash0 - cl0
                rec.kpis["ev_total"] = round(ev0, 2)
                if np0 and np0 > 0:
                    rec.kpis["true_pe_total"] = round(ev0 / np0, 2)
                    rec.kpis["repay_years_total"] = round(max(0.0, tl0 - cash0 - cl0) / np0, 2)
                if ib0 is not None and np0 and np0 > 0:
                    rec.kpis["true_pe_interest_bearing"] = round((mcap0 + ib0 - cash0) / np0, 2)
                rec.formula_steps.append(
                    f"高负债交叉（作者万科口径）：(市值{mcap0:.1f}+总负债{tl0:.1f}−现金{cash0:.1f}−合同负债{cl0:.1f})="
                    f"{ev0:.1f}亿 EV；净利润{np0}亿→EV/净利={rec.kpis.get('true_pe_total', '不适用')}、"
                    f"负债消化年数={rec.kpis.get('repay_years_total', '不适用')}")
    except Exception:
        pass

    if playbook_id == "ASSET_FLOOR":
        rec.formula_steps.insert(0, "资产底：归母净资产×(0.5-1.0)或库存归零折扣；危机0.1-0.3PB仅参考")
        rec.buy_discount = 0.9
        # 2026-12-29 实测修正（九阳股份）：微利/利润塌缩但账面高PB的消费品牌，不能机械给 0.3~0.8PB
        # 导致合理市值低于账上净现金（九阳高沿 25.8 亿 < 净现金约 28.5 亿）。
        # 规则：破净股（当前PB<1）沿用 0.3/0.5/0.7PB 资产底；非破净股用历史PB低位（p10/中位）并设净现金地板。
        eq = _f(d.get("parent_equity"))
        if eq and eq > 0:
            mcap = _f(d.get("market_cap"))
            net_cash = max(0.0, (_f(d.get("monetary_funds")) or 0.0) - (_f(d.get("interest_bearing_debt")) or 0.0))
            current_pb = (mcap / eq) if (mcap and mcap > 0) else None
            pbh = d.get("pb_history") or {}
            p10, med, p90 = _f(pbh.get("p10")), _f(pbh.get("median")), _f(pbh.get("p90"))
            if current_pb is not None and current_pb < 1.0:
                bear_pb, base_pb, bull_pb = 0.3, 0.5, 0.7
            else:
                p10 = p10 if (p10 and p10 > 0) else 1.0
                med = med if (med and med > 0) else max(p10, 1.5)
                p90 = p90 if (p90 and p90 > 0) else max(med * 1.5, 2.5)
                bear_pb = max(0.5, min(p10 * 0.8, 1.5))
                base_pb = max(1.0, min(p10, 2.0))
                bull_pb = max(base_pb + 0.3, min(max(p90, med), 3.0))
            bear_cap = max(eq * bear_pb, net_cash)
            base_cap = max(eq * base_pb, net_cash, bear_cap)
            bull_cap = max(eq * bull_pb, base_cap)
            # 校验 profit_anchor_errors 要求：合理上沿不得高于 3×归母净资产
            cap3 = eq * 3.0
            bear_cap, base_cap, bull_cap = (min(x, cap3) for x in (bear_cap, base_cap, bull_cap))
            if bear_cap < base_cap < bull_cap:
                rec.scenario_caps = {
                    "bearCap": round(bear_cap, 2), "baseCap": round(base_cap, 2), "bullCap": round(bull_cap, 2),
                    "anchor_note": (f"资产地板锚：PB {round(bear_cap/eq,2)}/{round(base_cap/eq,2)}/{round(bull_cap/eq,2)}"
                                    f"×归母净资产{eq:.2f}亿；净现金地板 {round(net_cash,2)}亿"),
                }
                rec.formula_steps.insert(0, f"资产地板：归母净资产{eq:.2f}亿×PB {round(bear_cap/eq,2)}/"
                                              f"{round(base_cap/eq,2)}/{round(bull_cap/eq,2)}="
                                              f"{round(bear_cap,2)}/{round(base_cap,2)}/{round(bull_cap,2)}亿"
                                              + (f"；净现金{net_cash:.2f}亿为下限" if net_cash > 0 else ""))
        if d.get("profit_anchor_broken"):
            rec.status = "reference_only"
            rec.gaps.append("利润锚失效：资产地板/清算口径仅作参考，不代表持续经营价值")
    if playbook_id == "EVENT_TARGET":
        rec.formula_steps.insert(0, "事件满兑现市值×0.7=买点；证伪信号提前定义")
    if playbook_id == "SOTP":
        rec.formula_steps.insert(0, "SOTP：分部收入/利润×分层倍数（现金牛≤12x、成长≤20x、贸易≤1x PB）；少数股东权益>10%折回")
    if playbook_id == "BANK_PB":
        rec.formula_steps.insert(0, "银行PB×普通股权益；bear≤0.5PB；不良/拨备/净息差交叉")
    if class_id == "C0_general" and _f(d.get("parent_equity")) is not None and _f(d.get("parent_equity")) <= 0:
        rec.status = "insufficient_anchor"
        rec.gaps.append("归母净资产≤0：缺乏资产锚")
    elif d.get("profit_anchor_broken") and rec.status == "reliable":
        rec.status = "reference_only"
        rec.gaps.append("利润锚失效：利润/PE锚不可靠，区间仅参考")
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def build_recipe(profile, playbook_id: str, raw_data: dict | None = None,
                 evidence=None, classification: dict | None = None) -> ValuationRecipe:
    from .playbooks import get_playbook
    pb = get_playbook(playbook_id) or get_playbook("GENERAL")
    class_id = (classification or {}).get("company_class") or pb.legacy_class
    raw = raw_data if isinstance(raw_data, dict) else (getattr(profile, "raw_data", {}) or {})
    if pb.id in ("CYCLE_UNIT", "CYCLE_PROFIT", "CYCLE_PB"):
        rec = _cycle_recipe(profile, pb.id, raw, evidence)
    elif pb.id == "DIVIDEND_BOND":
        rec = _dividend_recipe(profile, raw, evidence)
    elif pb.id in ("GROWTH_ANCHOR", "GROWTH_TERMINAL", "CAPITAL_INTENSIVE_PB"):
        rec = _growth_recipe(profile, pb.id, raw, evidence)
    elif pb.id == "HIGH_DEBT":
        rec = _high_debt_recipe(profile, raw, evidence)
    elif pb.id == "CAPACITY_UNIT":
        rec = _capacity_recipe(profile, raw, evidence)
    else:
        rec = _general_recipe(profile, pb.id, class_id, raw, evidence)
    rec.buy_discount = pb.buy_discount
    if evidence is not None:
        rec.evidence_items = [dict(e) for e in [__import__("dataclasses").asdict(it) for it in getattr(evidence, "items", [])]]
        rec.evidence_unanswered = list(getattr(evidence, "unanswered", []) or [])
    return rec


def apply_caps_to_data(data: dict, caps: dict, buy_discount: float = 0.7) -> list:
    """把 Recipe/锚的 caps 一次性写入 scenarios/main/fairRange/levels/zones/buyLine。

    与 apply_cycle_pb_anchors 的区别：同时更新 fairRange/midPoint/levels/zones，避免
    锚点与股价区间口径分裂；后续 _prevalidate_fix(preserve_caps=True) 不再用 LLM 旧
    fairRange caps 反向覆盖。
    """
    notes: list[str] = []
    if not isinstance(data, dict) or not isinstance(caps, dict):
        return notes
    try:
        bear, base, bull = caps.get("bearCap"), caps.get("baseCap"), caps.get("bullCap")
        if not all(isinstance(x, (int, float)) and x > 0 for x in (bear, base, bull)):
            return notes
        if not (bear <= base <= bull):
            return notes
        sc = data.get("scenarios")
        if not isinstance(sc, dict):
            return notes
        # 缩放 main 分部行
        rows = sc.get("main")
        if isinstance(rows, list) and rows:
            non_total = [r for r in rows if isinstance(r, dict) and not r.get("total")]
            total_row = next((r for r in rows if isinstance(r, dict) and r.get("total")), None)

            def _ok(v):
                return isinstance(v, (int, float))

            if non_total and all(all(_ok(r.get(k)) for k in ("bear", "base", "bull")) for r in non_total):
                for field, row_key, new_val in (("bearCap", "bear", bear), ("baseCap", "base", base), ("bullCap", "bull", bull)):
                    old_total = total_row.get(row_key) if total_row and _ok(total_row.get(row_key)) else sum(r.get(row_key, 0) for r in non_total)
                    if old_total and old_total > 0:
                        factor = new_val / old_total
                        for r in non_total:
                            r[row_key] = round(r[row_key] * factor, 2)
                    if total_row is not None:
                        total_row[row_key] = round(sum(r[row_key] for r in non_total), 2)
        sc["bearCap"], sc["baseCap"], sc["bullCap"] = round(bear, 2), round(base, 2), round(bull, 2)
        if caps.get("anchor_note"):
            sc["anchor_note"] = caps["anchor_note"]
        shares = _f(data.get("shares"))
        if shares and shares > 0:
            low = round(bear / shares, 2)
            high = round(bull / shares, 2)
            mid = round(base / shares, 2)
            fr = data.get("fairRange") if isinstance(data.get("fairRange"), dict) else {}
            fr.update({"low": low, "high": high, "lowCap": round(bear, 2), "highCap": round(bull, 2),
                       "text": f"{low} ~ {high} 元", "capText": f"对应市值 {round(bear, 2)} ~ {round(bull, 2)} 亿元"})
            data["fairRange"] = fr
            buy = round(mid * float(buy_discount), 2)
            buy = min(max(buy, low), mid)
            lv = data.get("levels") if isinstance(data.get("levels"), dict) else {}
            lv.update({"fairLow": low, "fairHigh": high, "buyZone": buy, "watchLine": mid, "midPoint": mid})
            data["levels"] = lv
            data["midPoint"] = mid
            bl = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
            bl.update({"zone": buy, "watch": mid, "text": f"≤ {buy} 元", "watchText": f"≤ {mid} 元进入偏低区"})
            data["buyLine"] = bl
            zones = data.get("zones")
            if isinstance(zones, list) and len(zones) == 4:
                bounds = [(0, buy), (buy, mid), (mid, high), (high, 9999)]
                for z, (mn, mx) in zip(zones, bounds):
                    if isinstance(z, dict):
                        z["min"], z["max"] = mn, mx
        notes.append(f"Recipe caps 应用: {round(bear, 2)}/{round(base, 2)}/{round(bull, 2)}")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"apply_caps_to_data 异常: {e}")
    return notes
