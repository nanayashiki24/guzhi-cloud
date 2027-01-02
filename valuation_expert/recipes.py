# -*- coding: utf-8 -*-
"""确定性多透镜 Recipe 引擎（Case-First）

ValuationRecipe：
- primary_lens：作者案例主方法族（决定 caps/fairRange/buyZone/status）
- lenses：辅助透镜（高负债 EV / 周期 PB / 利润 PE / 现价隐含反推 等）
- inputs/evidence_used：每个公式输入带来源/期间/质量
- LLM 只写叙述/cross/风险；不能修改 caps

规则：
- 能由案例公式机械算出 caps 才给 caps（reliable / 部分 reference_only）
- 缺关键输入或轻资产无锚 → caps=None + insufficient_anchor，不硬拍
- reference_only / terminal / insufficient 不生成可执行击球区
- 可靠结果 bull/bear ≤3x；终局/参考 ≤6x
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass, field
from typing import Any, Optional

from . import case_formulas as cf
from .inputs import resolve_inputs, missing_required, evidence_used as _ev_used

logger = logging.getLogger(__name__)


@dataclass
class LensResult:
    id: str
    label: str
    inputs: dict = field(default_factory=dict)
    steps: list[str] = field(default_factory=list)
    caps: Optional[dict] = None
    status: str = "info"
    confidence: float = 0.5
    gaps: list[str] = field(default_factory=list)
    kpis: dict = field(default_factory=dict)
    formula_id: str = ""

    def summary(self) -> dict:
        return {
            "id": self.id, "label": self.label, "formulaId": self.formula_id,
            "caps": self.caps, "status": self.status, "confidence": self.confidence,
            "steps": self.steps[:10], "kpis": self.kpis,
            "gaps": self.gaps[:8], "inputs": self.inputs,
        }


@dataclass
class ValuationRecipe:
    playbook_id: str
    class_id: str
    status: str = "reliable"  # reliable / reference_only / insufficient_anchor
    mode: str = ""
    buy_discount: float = 0.7
    scenario_caps: Optional[dict] = None
    fair_hint: Optional[dict] = None
    formula_steps: list[str] = field(default_factory=list)
    inputs: list[dict] = field(default_factory=list)
    kpis: dict = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    validator_hints: list[str] = field(default_factory=list)
    evidence_items: list[dict] = field(default_factory=list)
    evidence_unanswered: list[str] = field(default_factory=list)
    primary_lens: Optional[LensResult] = None
    lenses: list[LensResult] = field(default_factory=list)
    evidence_used: list[dict] = field(default_factory=list)
    actionable_buy: bool = True
    # 2027-01-01 DriverTree 通用引擎扩展（向后兼容，默认 None/空）
    driver_tree: Optional[dict] = None
    downside_floor: Optional[dict] = None
    odds_profile: Optional[dict] = None
    safety_discount: Optional[float] = None
    forensics: Optional[dict] = None
    red_team_trigger: bool = False

    def summary(self) -> dict:
        kpis_out = dict(self.kpis or {})
        # forensics 全量单独挂 summary.forensics，避免 kpis 里重复存一遍
        if self.forensics:
            kpis_out.pop("downsideFloor", None)
        out = {
            "playbook": self.playbook_id,
            "class": self.class_id,
            "status": self.status,
            "mode": self.mode,
            "buyDiscount": self.buy_discount,
            "safetyDiscount": self.safety_discount,
            "actionableBuy": self.actionable_buy,
            "caps": self.scenario_caps,
            "formulaSteps": self.formula_steps[:12],
            "inputs": self.inputs[:20],
            "evidenceUsed": self.evidence_used[:16],
            "primaryLens": self.primary_lens.summary() if self.primary_lens else None,
            "lenses": [x.summary() for x in self.lenses[:6]],
            "kpis": kpis_out,
            "gaps": self.gaps[:12],
            "evidenceCount": len(self.evidence_items),
            "unanswered": self.evidence_unanswered[:10],
        }
        if self.driver_tree is not None:
            out["driverTree"] = self.driver_tree
        if self.downside_floor is not None:
            out["downsideFloor"] = self.downside_floor
        if self.odds_profile is not None:
            out["oddsProfile"] = self.odds_profile
        if self.forensics is not None:
            fx_out = dict(self.forensics)
            fx_out.pop("downsideFloor", None)
            out["forensics"] = fx_out
        out["redTeamTrigger"] = bool(self.red_team_trigger)
        return out


def _f(v) -> Optional[float]:
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _iv(inputs: dict, key: str):
    return inputs.get(key)


def _num(inputs: dict, key: str) -> Optional[float]:
    iv = inputs.get(key)
    if iv is None:
        return None
    if hasattr(iv, "num"):
        return iv.num()
    return _f(iv)


def _caps_usable(inputs: dict, *keys) -> bool:
    for k in keys:
        iv = inputs.get(k)
        if iv is None:
            return False
        if hasattr(iv, "caps_usable") and not iv.caps_usable():
            return False
    return True


def _make_caps(bear, base, bull, note, **extra) -> Optional[dict]:
    if not all(isinstance(x, (int, float)) and x > 0 for x in (bear, base, bull)):
        return None
    if not (bear <= base <= bull):
        return None
    out = {"bearCap": round(float(bear), 2), "baseCap": round(float(base), 2),
           "bullCap": round(float(bull), 2), "anchor_note": note}
    out.update(extra)
    return out


def _clamp_width(caps: Optional[dict], max_ratio: float, gaps: list) -> Optional[dict]:
    if not caps:
        return caps
    bear, base, bull = caps.get("bearCap"), caps.get("baseCap"), caps.get("bullCap")
    if not all(isinstance(x, (int, float)) and x > 0 for x in (bear, base, bull)):
        return caps
    if bear > 0 and bull / bear > max_ratio:
        # 几何对称压缩：[base/sqrt(max_ratio), base×sqrt(max_ratio)]（3x → ±1.73x；6x → ±2.45x）
        half = max_ratio ** 0.5
        new_bear = max(bear, base / half)
        new_bull = min(bull, base * half)
        if new_bear >= new_bull or new_bull / new_bear > max_ratio * 1.0001:
            new_bear, new_bull = base / half, base * half
        gaps.append(f"区间宽度 {round(bull / bear, 1)}x 超过 {max_ratio}x，按中枢几何对称压缩为 "
                    f"{round(new_bear, 2)}~{round(new_bull, 2)}（±{round(half, 2)}x）")
        caps = dict(caps)
        caps["bearCap"], caps["bullCap"] = round(new_bear, 2), round(new_bull, 2)
    return caps


def _sanity_caps(caps: Optional[dict], profile, gaps: list) -> Optional[dict]:
    """caps 量级门禁（全自动泡沫/周期顶豁免，零人工复核话术）。

    - 向上爆表（base > max(mcap, equity) × 30）仍需拦截，防面积/单价乘错爆出万亿市值；
    - 向下远低于现市值（base < mcap / 30）时，只要 base ≥ 近5年最低真实正盈利年度 × 5PE，
      即证明模型取的是公司真实历史常态盈利锚，量纲无误，纯属市场极端估值溢价或强周期顶溢价：
      保留 caps（上层确保状态 reference_only、actionableBuy=False），给出大白话提示。
    """
    if not caps:
        return caps
    d = profile.derived if profile is not None else {}
    mcap = _f(d.get("market_cap"))
    equity = _f(d.get("parent_equity"))
    base = _f(caps.get("baseCap"))
    if not base or base <= 0:
        return caps

    # 汇总近 5 年完整年度 + TTM 正值利润作为真实历史盈利参考池
    pos_profits = []
    ann_nps = d.get("annual_net_profits") if isinstance(d.get("annual_net_profits"), list) else []
    for x in ann_nps[:5]:
        fx_v = _f(x)
        if fx_v is not None and fx_v > 0:
            pos_profits.append(fx_v)
    if not pos_profits:
        for a in (d.get("annual_rows") or []):
            if isinstance(a, dict):
                v = _f(a.get("net_profit"))
                if v is not None and v > 0:
                    pos_profits.append(v)
    np_ttm = _f(d.get("ttm_net_profit")) or _f(d.get("net_profit_ttm"))
    if np_ttm is not None and np_ttm > 0:
        pos_profits.append(np_ttm)

    is_down_anomaly = bool(mcap and mcap > 0 and base < mcap / 30)
    is_up_explosion = bool((mcap and mcap > 0 and base > mcap * 30)
                           or (equity and equity > 0 and base > equity * 30))

    if is_down_anomaly and not is_up_explosion:
        min_pos = min(pos_profits) if pos_profits else None
        if (min_pos is not None and base >= min_pos * 5.0) or (
                np_ttm and np_ttm > 0 and mcap / np_ttm >= 120.0 and base >= np_ttm * 3.0):
            gaps.append(f"当前总市值 {round(mcap, 1)} 亿元大幅超出公司多年历史常态盈利支撑的基本面参考中枢"
                        f"（{round(base, 1)} 亿元），现价包含极高景气周期或远期预期溢价，仅列基本面参考区间、不设高确定性买点")
            return caps
        reason_dbg = f"down_scale_mismatch base={base} mcap={mcap} min_pos={min_pos}"
        logger.warning(f"[sanity_caps] caps discarded ({reason_dbg})")
        gaps.append("公开分部量价口径不足以建立稳健盈利测算，按风控纪律不预测目标市值，仅以账面净资产折算安全底线供风险对照")
        return None

    if is_up_explosion:
        reason_dbg = f"up_explosion base={base} mcap={mcap} equity={equity}"
        logger.warning(f"[sanity_caps] caps discarded ({reason_dbg})")
        gaps.append("公开分部量价口径不足以建立稳健盈利测算，按风控纪律不预测目标市值，仅以账面净资产折算安全底线供风险对照")
        return None
    return caps


def _evidence_steps(evidence, limit: int = 8) -> list[str]:
    steps = []
    if evidence is None:
        return steps
    for it in getattr(evidence, "items", []) or []:
        if getattr(it, "value", None) is None:
            continue
        q = getattr(it, "quality", "")
        tag = "推算/代理" if q in ("derived", "estimate") else ("传闻" if q == "rumor" else "公开")
        period = f"（{it.period}）" if getattr(it, "period", "") else ""
        steps.append(f"[{it.field}] {it.value} {getattr(it, 'unit_canonical', '') or it.unit} {period}"
                     f"（{tag}；{getattr(it, 'source_title', '') or '来源见检索'}；{getattr(it, 'formula', '')[:60]}）")
    return steps[:limit]


def _dedupe_gaps(*lists) -> list[str]:
    out, seen = [], set()
    for lst in lists:
        for g in lst or []:
            s = str(g).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _inputs_dict(inputs: dict, keys) -> dict:
    out = {}
    for k in keys:
        iv = inputs.get(k)
        if iv is not None and getattr(iv, "value", None) is not None:
            out[k] = getattr(iv, "value", None)
    return out


def _lens_from(key: str, label: str, res: Optional[dict], status: str = "info",
               formula_id: str = "", gaps=None, kpis=None) -> LensResult:
    if res:
        return LensResult(id=key, label=label, inputs=res.get("inputs") or {},
                          steps=res.get("steps") or [], caps=None, status=status,
                          formula_id=formula_id, gaps=gaps or [], kpis=kpis or {})
    return LensResult(id=key, label=label, status=status, formula_id=formula_id,
                      gaps=gaps or [], kpis=kpis or {})


# ---------------------------------------------------------------------------
# 各方法族 Recipe
# ---------------------------------------------------------------------------
def _cycle_recipe(profile, playbook_id: str, raw_data: dict, evidence) -> ValuationRecipe:
    d = profile.derived if profile is not None else {}
    inputs = resolve_inputs(profile, evidence)
    rec = ValuationRecipe(playbook_id=playbook_id, class_id="C1_cycle_price",
                          buy_discount=0.7, mode="cycle_unit" if playbook_id == "CYCLE_UNIT" else "cycle")
    lenses = []
    kpis = {}

    # 辅助 PB 锚
    try:
        from .anchors import compute_cycle_pb_anchors
        a = compute_cycle_pb_anchors(raw_data or {})
    except Exception:
        a = {}
    if a:
        kpis["pb_anchor"] = {k: a.get(k) for k in ("bearCap", "baseCap", "bullCap", "cycle_position", "profit_anchor")}
        pb_lens = LensResult(
            id="cycle_pb", label="周期PB历史分位交叉", formula_id="cycle_pb",
            inputs={"pb_history": a.get("pb")}, steps=[
                f"PB {a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']}×归母净资产{a.get('equity_parent')}亿 → "
                f"{a['bearCap']}/{a['baseCap']}/{a['bullCap']}亿"
            ], caps={"bearCap": a["bearCap"], "baseCap": a["baseCap"], "bullCap": a["bullCap"]},
            status="reference" if a.get("loss_floor") else "info", kpis={"cycle_position": a.get("cycle_position")},
        )
        lenses.append(pb_lens)
    else:
        pb_lens = None

    # 辅助正常化盈利/当前盈利
    ttm_np = _f(d.get("ttm_net_profit"))
    pos_avg = _f(d.get("recent4_positive_avg"))
    equity = _f(d.get("parent_equity"))
    shares = _f(d.get("total_shares"))
    shipping = any(k in (getattr(profile, "industry_text", "") or "") for k in ("航运", "海运", "集运", "港口"))
    pe_trip = (5.0, 7.5, 10.0) if shipping else (8.0, 10.0, 12.0)
    profit_use = ttm_np if (ttm_np is not None and ttm_np > 0) else pos_avg
    if profit_use and profit_use > 0:
        p_res = cf.profit_pe_range(profit_use, pe_trip[0], pe_trip[2], shares_yi=shares)
        lenses.append(LensResult(
            id="cycle_profit", label="周期利润×PE交叉", formula_id="profit_pe_range",
            inputs=_inputs_dict(inputs, ("finance.ttm.net_profit", "finance.annual.net_profit")),
            steps=p_res["steps"], caps=_make_caps(p_res["outputs"]["market_cap_low_yi"],
                                                 round(profit_use * pe_trip[1], 2),
                                                 p_res["outputs"]["market_cap_high_yi"],
                                                 f"利润{profit_use}亿×{pe_trip[0]}/{pe_trip[1]}/{pe_trip[2]}PE"),
            status="info",
        ))
    elif pb_lens:
        lenses.append(LensResult(id="cycle_profit", label="周期利润×PE交叉", status="missing",
                                 gaps=["无正盈利/正常化利润"]))

    # 主透镜：CYCLE_UNIT 量价/头均 → 利润/市值
    if playbook_id == "CYCLE_UNIT":
        vol = _num(inputs, "op.volume")
        price = _num(inputs, "op.unit_price")
        cost = _num(inputs, "op.unit_cost")
        head = _num(inputs, "op.head_value")
        vol_iv, price_iv = inputs.get("op.volume"), inputs.get("op.unit_price")
        unit_ok = (vol is not None and head is not None) or (vol is not None and price is not None and cost is not None)
        rec.formula_steps = [
            "作者主透镜（量价/头均）：出栏×头均市值 OR (单价−完全成本)×出栏×0.9→利润×周期PE(8/10/12)",
            "PB历史分位与正常化盈利只作交叉透镜，不覆盖量价主透镜",
        ] + _evidence_steps(evidence)
        if unit_ok and _caps_usable(inputs, "op.volume", *( ("op.head_value",) if head is not None else ("op.unit_price","op.unit_cost") )):
            if head is not None:
                hv = cf.head_value(vol, head, shares_yi=shares)
                base_cap = hv["outputs"]["market_cap_yi"]
                res = hv
                cap = _make_caps(base_cap * 0.75, base_cap, base_cap * 1.25,
                                 f"量价头均：{vol}万头×{head}元/头={base_cap}亿；情景±25%")
            else:
                # 猪价/成本口径按 120kg/头；其他单位（万吨/元吨）用万元换算
                unit_p = (getattr(price_iv, "unit", "") or getattr(price_iv, "unit_canonical", "") or "")
                if "公斤" in unit_p or "头" in (getattr(vol_iv, "unit", "") or getattr(vol_iv, "unit_canonical", "") or ""):
                    up = cf.unit_profit(vol, price, cost, weight_kg=120.0, tax_factor=0.9)
                    p_base = up["outputs"]["profit_yi"]
                else:
                    p_base = (price - cost) * vol / 10000.0
                    up = {"steps": [f"(单价{price}−成本{cost})×{vol}万吨÷10000={round(p_base,2)}亿元"], "outputs": {"profit_yi": round(p_base, 2)}}
                    up["steps"].insert(0, f"利润={round(p_base,2)}亿元")
                res = up
                bear_p, base_p, bull_p = p_base * 0.8, p_base, p_base * 1.2
                cap = _make_caps(bear_p * pe_trip[0], base_p * pe_trip[1], bull_p * pe_trip[2],
                                 f"量价：{vol}×({price}−{cost})×0.9→利润{p_base}亿×{pe_trip[0]}/{pe_trip[1]}/{pe_trip[2]}PE")
            if cap:
                # 周期 PE 可能低于 PB 交叉；保留顺序
                cap = _clamp_width(cap, 3.0, rec.gaps)
                rec.scenario_caps = cap
                rec.status = "reliable" if _caps_usable(
                    inputs, *(("op.head_value",) if head is not None else ("op.unit_price", "op.unit_cost"))
                ) else "reference_only"
                rec.formula_steps.insert(0, "；".join(res["steps"]))
                rec.primary_lens = LensResult(id="cycle_unit", label="周期量价/头均主透镜",
                                              formula_id="head_value" if head is not None else "unit_profit",
                                              inputs=_inputs_dict(inputs, ("op.volume", "op.unit_price", "op.unit_cost", "op.head_value")),
                                              steps=res["steps"], caps=cap, status=rec.status,
                                              confidence=0.75)
                if rec.status != "reliable":
                    rec.gaps.append("量价证据质量为推算/非正式披露，主透镜仅 reference_only")
            else:
                if profit_use and profit_use > 0:
                    p_res = cf.profit_pe_range(profit_use, pe_trip[0], pe_trip[2], shares_yi=shares)
                    fcap = _make_caps(p_res["outputs"]["market_cap_low_yi"],
                                      round(profit_use * pe_trip[1], 2),
                                      p_res["outputs"]["market_cap_high_yi"],
                                      f"量价不成立，切换周期正常化盈利：{profit_use}亿×{pe_trip[0]}/{pe_trip[1]}/{pe_trip[2]}PE")
                    rec.scenario_caps = _clamp_width(fcap, 3.0, rec.gaps)
                    rec.status = "reference_only"
                    rec.mode = "cycle_profit_fallback"
                    rec.formula_steps.insert(0, "；".join(p_res["steps"]))
                    rec.primary_lens = LensResult(id="cycle_profit_fallback", label="周期正常化盈利（量价不成立回退）",
                                                  formula_id="profit_pe_range",
                                                  inputs=_inputs_dict(inputs, ("finance.ttm.net_profit", "finance.annual.net_profit")),
                                                  steps=p_res["steps"], caps=rec.scenario_caps, status="reference_only",
                                                  confidence=0.55)
                    rec.gaps.append("量价证据显示当期亏损/无法形成正利润：切换正常化盈利锚（作者牧原口径），仅 reference_only")
                else:
                    rec.status = "insufficient_anchor"
                    rec.gaps.append("量价输入无法形成有效情景 caps，且无正盈利可正常化")
                    rec.primary_lens = LensResult(id="cycle_unit", label="周期量价/头均主透镜",
                                                  status="insufficient_anchor", gaps=["量价无法形成正利润/有效caps"])
        else:
            rec.status = "insufficient_anchor"
            rec.primary_lens = LensResult(id="cycle_unit", label="周期量价/头均主透镜",
                                          status="insufficient_anchor",
                                          gaps=["缺 op.volume/op.unit_price/op.unit_cost 或 op.head_value 的可验证数值"])
            rec.gaps.append("CYCLE_UNIT 缺关键量价证据：不编造，转 insufficient 或等待补搜")
        if not rec.scenario_caps and pb_lens and pb_lens.caps:
            # 不冒充主透镜；仅把 PB 交叉作为参考说明
            rec.formula_steps.append("PB交叉（仅参考，不替代量价主透镜）："
                                     f"{pb_lens.caps['bearCap']}/{pb_lens.caps['baseCap']}/{pb_lens.caps['bullCap']}亿")
        rec.kpis = kpis
        rec.lenses = [l for l in lenses if not (rec.primary_lens and l.id == rec.primary_lens.id
                                                and l.caps == rec.primary_lens.caps)]
        rec.inputs = [iv.to_dict() for iv in inputs.values()]
        rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
        return rec

    # CYCLE_PROFIT：正常化/当前利润×周期PE
    if playbook_id == "CYCLE_PROFIT":
        rec.mode = "cycle_profit"
        rec.formula_steps = [
            f"作者主透镜：盈利周期股（{'航运/海运取5/7.5/10PE' if shipping else '8/10/12PE'}）→ 利润×周期PE；PB只做交叉",
            "TTM亏损时用近4年正盈利均值作正常化利润并标 reference_only",
        ] + _evidence_steps(evidence)
        if profit_use and profit_use > 0 and _caps_usable(inputs, "finance.ttm.net_profit" if ttm_np and ttm_np > 0 else "finance.annual.net_profit"):
            p_res = cf.profit_pe_range(profit_use, pe_trip[0], pe_trip[2], shares_yi=shares)
            cap = _make_caps(p_res["outputs"]["market_cap_low_yi"],
                             round(profit_use * pe_trip[1], 2),
                             p_res["outputs"]["market_cap_high_yi"],
                             f"周期利润锚：{profit_use}亿×{pe_trip[0]}/{pe_trip[1]}/{pe_trip[2]}PE")
            cap = _clamp_width(cap, 3.0, rec.gaps)
            rec.scenario_caps = cap
            rec.status = "reference_only" if (ttm_np is None or ttm_np <= 0) else "reliable"
            rec.formula_steps.insert(0, "；".join(p_res["steps"]))
            rec.primary_lens = LensResult(id="cycle_profit", label="周期正常化/当前利润×PE",
                                          formula_id="profit_pe_range",
                                          inputs=_inputs_dict(inputs, ("finance.ttm.net_profit", "finance.annual.net_profit")),
                                          steps=p_res["steps"], caps=cap, status=rec.status, confidence=0.7)
            if ttm_np is None or ttm_np <= 0:
                rec.gaps.append("TTM亏损：正常化盈利锚为情景假设（作者牧原/新五丰/天齐口径），仅参考")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("缺正盈利/可正常化年度利润，无法建立周期利润锚")
            rec.primary_lens = LensResult(id="cycle_profit", label="周期利润主透镜",
                                          status="insufficient_anchor", gaps=["缺正盈利/可正常化年度利润"])
        if pb_lens:
            rec.formula_steps.append("PB交叉（不覆盖利润主透镜）："
                                     f"{pb_lens.caps['bearCap']}/{pb_lens.caps['baseCap']}/{pb_lens.caps['bullCap']}亿")
        rec.kpis = kpis
        rec.lenses = [l for l in lenses if not (rec.primary_lens and l.id == rec.primary_lens.id
                                                and l.caps == rec.primary_lens.caps)]
        rec.inputs = [iv.to_dict() for iv in inputs.values()]
        rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
        return rec

    # CYCLE_PB：PB历史分位主锚；利润/单箱做交叉
    rec.mode = "cycle_pb"
    rec.formula_steps = [
        "作者主透镜（海控/海特）：PB历史分位×归母净资产；高景气用(净资产+当期利润)恢复PB作交叉",
        "利润/单箱经济性只做交叉，不把不可预测的运价利润当主锚",
    ] + _evidence_steps(evidence)
    if pb_lens and pb_lens.caps:
        pb_c = pb_lens.caps
        pa = a.get("profit_anchor") or {}
        rec.status = "reference_only" if a.get("loss_floor") else "reliable"
        if pa.get("baseCap") and a.get("loss_floor"):
            # 作者牧原 2023：周期亏损股不能只按破净 PB 拍清算价 → PB 破净锚与中周期正常化盈利锚逐档取高
            merged = {k: max(float(pb_c[k]), float(pa[k])) for k in ("bearCap", "baseCap", "bullCap")}
            cap = _make_caps(merged["bearCap"], merged["baseCap"], merged["bullCap"],
                             f"PB破净锚 {pb_c['bearCap']}/{pb_c['baseCap']}/{pb_c['bullCap']}亿 与 "
                             f"中周期正常化盈利锚 {pa['normalized_net_profit']}亿×8/10/12PE="
                             f"{pa['bearCap']}/{pa['baseCap']}/{pa['bullCap']}亿 逐档取高",
                             pb=a.get("pb"), cycle_position=a.get("cycle_position"), profit_anchor=pa)
            label, conf = "周期PB破净锚+中周期正常化盈利锚（逐档取高）", 0.55
            rec.formula_steps.insert(0, cap["anchor_note"] if cap else "")
            rec.gaps.append("TTM亏损：PB破净锚（≤1.0×PB）与中周期正常化盈利锚逐档取高，仅 reference_only")
        else:
            cap = _make_caps(pb_c["bearCap"], pb_c["baseCap"], pb_c["bullCap"],
                             f"周期PB锚：{a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']}×净资产{a.get('equity_parent')}亿",
                             pb=a.get("pb"), cycle_position=a.get("cycle_position"))
            label, conf = "周期PB历史分位主透镜", 0.65
            rec.formula_steps.insert(0, f"PB锚：{pb_c['bearCap']}/{pb_c['baseCap']}/{pb_c['bullCap']}亿")
        cap = _clamp_width(cap, 3.0, rec.gaps)
        rec.scenario_caps = cap
        rec.primary_lens = LensResult(id="cycle_pb", label=label, formula_id="cycle_pb",
                                      inputs={"pb_history": a.get("pb"), "profit_anchor": pa or None},
                                      steps=pb_lens.steps, caps=cap, status=rec.status, confidence=conf)
        if a.get("cycle_position") == "high" and profit_use and profit_use > 0 and equity:
            kpis["high_cycle_asset_plus_profit_pb"] = {
                "base": round((equity + profit_use) * 2.5, 2),
                "note": "作者海控高景气案例 (净资产+当期利润)×2–3PB 交叉（未作为主锚，避免与历史分位重复计算）",
            }
    else:
        rec.status = "insufficient_anchor"
        rec.gaps.append("缺PB历史分位/归母净资产，无法建立周期PB锚")
        rec.primary_lens = LensResult(id="cycle_pb", label="周期PB主透镜",
                                      status="insufficient_anchor", gaps=["缺PB历史分位/归母净资产"])
    rec.kpis = kpis
    rec.lenses = [l for l in lenses if not (rec.primary_lens and l.id == rec.primary_lens.id
                                            and l.caps == rec.primary_lens.caps)]
    rec.inputs = [iv.to_dict() for iv in inputs.values()]
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _dividend_recipe(profile, raw_data: dict, evidence) -> ValuationRecipe:
    d = profile.derived if profile is not None else {}
    inputs = resolve_inputs(profile, evidence)
    rec = ValuationRecipe(playbook_id="DIVIDEND_BOND", class_id="C4_dividend_stable",
                          buy_discount=0.7, mode="dividend_bond")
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
        res = cf.dividend_bond(div, div, y, stress_bp=100.0, shares_yi=_f(d.get("total_shares")))
        bond_cap = div / (y / 100.0)
        stress_cap = div / ((y + 1.0) / 100.0)
        p_bear, p_base, p_bull = np0 * 12.0, np0 * 19.0, np0 * 23.0
        base_cap = min(bond_cap, p_base)
        bull_cap = min(bond_cap, max(p_bull, base_cap))
        bear_cap = min(stress_cap, max(p_bear, base_cap * 0.6))
        if bear_cap >= base_cap:
            bear_cap = base_cap * 0.6
        cap = _make_caps(bear_cap, base_cap, bull_cap,
                         f"分红/国债锚 {round(bond_cap, 2)}亿（分红{div}亿÷{y}%）；"
                         f"+100bp压力 {round(stress_cap, 2)}亿；利润PE锚 {round(p_base, 2)}亿",
                         bond_cap=round(bond_cap, 2), stress_cap=round(stress_cap, 2),
                         profit_caps={"bear": round(p_bear, 2), "base": round(p_base, 2), "bull": round(p_bull, 2)})
        if cap:
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.formula_steps.insert(0, f"类债锚：{div}亿÷{y}%={round(bond_cap, 2)}亿；+100bp压力={round(stress_cap, 2)}亿；"
                                        f"利润锚：{np0}亿×12/19/23PE={round(p_bear, 2)}/{round(p_base, 2)}/{round(p_bull, 2)}亿")
            rec.primary_lens = LensResult(id="cash_dividend", label="分红÷国债类债主透镜",
                                          formula_id="dividend_bond",
                                          inputs=_inputs_dict(inputs, ("dividend", "macro.yield_10y", "finance.ttm.net_profit")),
                                          steps=res["steps"], caps=rec.scenario_caps, status="reliable",
                                          confidence=0.8)
            if bond_cap > p_bull * 1.5:
                rec.gaps.append(f"当前10年国债收益率仅{y}%，类债锚({round(bond_cap, 2)}亿)显著高于利润PE锚，"
                                "base以可验证正常化利润PE为上限（作者伊利案例：利率+100bp压力见cross）")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("分红/国债锚无法形成有效 caps")
    else:
        rec.status = "insufficient_anchor"
        rec.gaps.append("缺年度分红总额/10年期国债收益率/正常化利润，无法建立分红国债锚")
        rec.primary_lens = LensResult(id="cash_dividend", label="分红÷国债类债主透镜",
                                      status="insufficient_anchor", gaps=["缺分红/10Y国债/正常化利润"])
    rec.lenses = _common_lenses(profile, inputs, rec)
    rec.kpis.update(rec.primary_lens.kpis if rec.primary_lens else {})
    rec.inputs = [iv.to_dict() for iv in inputs.values()]
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _growth_recipe(profile, playbook_id: str, raw_data: dict, evidence) -> ValuationRecipe:
    d = profile.derived if profile is not None else {}
    inputs = resolve_inputs(profile, evidence)
    shares = _f(d.get("total_shares"))
    rec = ValuationRecipe(playbook_id=playbook_id, class_id="C7_growth_endgame",
                          buy_discount=0.7,
                          mode={"GROWTH_TERMINAL": "terminal_growth", "CAPITAL_INTENSIVE_PB": "heavy_asset_pb",
                                "GROWTH_VOLUME": "growth_volume"}.get(playbook_id, "growth_anchor"))
    rec.formula_steps = _evidence_steps(evidence)

    if playbook_id == "GROWTH_TERMINAL":
        rec.status = "reference_only"
        rec.formula_steps.insert(0, "终局情景法：三档明年归母利润(悲观/中性/乐观)×赛道PE(50-80x)=市值；base=中性情景，不做概率折回")
        pb = _num(inputs, "op.profit_bear")
        p0 = _num(inputs, "op.profit_base")
        pu = _num(inputs, "op.profit_bull")
        if pb is not None and p0 is not None and pu is not None and all(x > 0 for x in (pb, p0, pu)) \
                and _caps_usable(inputs, "op.profit_bear", "op.profit_base", "op.profit_bull"):
            pe_tiers = {"bear": 50.0, "base": 50.0, "bull": 80.0}
            res = cf.terminal_profit_pe({"bear": pb, "base": p0, "bull": pu}, pe_tiers, shares_yi=shares)
            cap = _make_caps(res["outputs"]["market_cap_yi"]["bear"], res["outputs"]["market_cap_yi"]["base"],
                             res["outputs"]["market_cap_yi"]["bull"],
                             f"终局三档利润：{pb}/{p0}/{pu}亿×50/50/80PE；靠猜/情景假设")
            cap = _clamp_width(cap, 6.0, rec.gaps)
            rec.scenario_caps = cap
            rec.formula_steps.insert(0, "；".join(res["steps"]))
            rec.primary_lens = LensResult(id="growth_terminal", label="终局利润量级情景主透镜",
                                          formula_id="terminal_profit_pe",
                                          inputs=_inputs_dict(inputs, ("op.profit_bear", "op.profit_base", "op.profit_bull")),
                                          steps=res["steps"], caps=cap, status="reference_only", confidence=0.35)
            rec.gaps.append("终局情景/催化为靠猜假设，区间仅 reference_only 参考；不生成可执行买点")
        elif p0 is not None and p0 > 0:
            rec.gaps.append("只有单点利润 op.profit_base，缺三档利润；不做概率折回，不给 caps（insufficient）")
            rec.status = "insufficient_anchor"
            rec.primary_lens = LensResult(id="growth_terminal", label="终局利润量级情景主透镜",
                                          status="insufficient_anchor", gaps=["缺 op.profit_bear/op.profit_bull"])
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("缺三档利润/催化证据：终局情景无法成立（不硬拍 PE）")
            rec.primary_lens = LensResult(id="growth_terminal", label="终局利润量级情景主透镜",
                                          status="insufficient_anchor", gaps=["缺三档利润/催化证据"])

    elif playbook_id == "GROWTH_VOLUME":
        rec.status = "reference_only"
        rec.formula_steps.insert(0, "作者需求空间模型：总市场×渗透率×份额×单车价值×净利率×20PE（空间上限，非目标价）")
        keys = ("op.total_units", "op.penetration", "op.share", "op.unit_value", "op.net_margin")
        vals = [_num(inputs, k) for k in keys]
        if all(v is not None for v in vals) and _caps_usable(inputs, *keys):
            units, pen, share, uval, nm = vals
            res = cf.growth_volume(units, pen, share, uval, nm, 20.0, shares_yi=shares)
            base_cap = res["outputs"]["market_cap_yi"]
            cap = _make_caps(base_cap * 0.7, base_cap, base_cap * 1.25,
                             f"需求空间上限：销量{res['outputs']['units_wan']}万辆×{uval}元×{nm}%净利×20PE={base_cap}亿")
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.formula_steps.insert(0, "；".join(res["steps"]))
            rec.primary_lens = LensResult(id="growth_volume", label="需求空间量价主透镜",
                                          formula_id="growth_volume", inputs=_inputs_dict(inputs, keys),
                                          steps=res["steps"], caps=rec.scenario_caps, status="reference_only", confidence=0.45)
            rec.gaps.append("需求空间模型是空间上限，非目标价；渗透率/份额/单价均为假设时仅参考")
        else:
            rec.status = "insufficient_anchor"
            miss = [k for k, v in zip(keys, vals) if v is None]
            rec.gaps.append("缺需求空间关键输入：" + ", ".join(miss))
            rec.primary_lens = LensResult(id="growth_volume", label="需求空间量价主透镜",
                                          status="insufficient_anchor", gaps=["缺 " + ", ".join(miss)])

    elif playbook_id == "CAPITAL_INTENSIVE_PB":
        from .anchors import compute_heavy_asset_pb_anchors
        a = compute_heavy_asset_pb_anchors(raw_data or {})
        rec.formula_steps = [
            "重资产PB锚：PB P10/中位/P90×归母净资产；PE/PS/EV-EBITDA/重置成本交叉验证",
            "FCF<0或高投入期不得PE作唯一主锚",
        ] + _evidence_steps(evidence)
        if a:
            cap = _make_caps(a["bearCap"], a["baseCap"], a["bullCap"],
                             f"程序化重资产PB锚：{a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']}",
                             pb=a.get("pb"))
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.primary_lens = LensResult(id="capital_intensive_pb", label="重资产PB主透镜",
                                          formula_id="cycle_pb", inputs={"pb_history": a.get("pb")},
                                          steps=[f"PB {a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']}×净资产"],
                                          caps=rec.scenario_caps, status="reliable", confidence=0.65)
            pe = _f(d.get("pe_ttm"))
            fcf = _f(d.get("fcf"))
            if (pe is not None and pe > 80) or (fcf is not None and fcf < 0):
                rec.status = "reference_only"
                rec.gaps.append("PE(TTM)>80或FCF为负：重资产PB仅参考")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("重资产PB历史分位不足，无法建立PB锚")
            rec.primary_lens = LensResult(id="capital_intensive_pb", label="重资产PB主透镜",
                                          status="insufficient_anchor", gaps=["缺PB历史分位"])
    else:  # GROWTH_ANCHOR
        from .anchors import compute_growth_anchors
        a = compute_growth_anchors(raw_data or {}, peer_data=(d.get("peers") or []))
        rec.formula_steps = [
            "成长锚：TTM归母净利×(1+增速情景)×PE(20/30/40)；bull≤base×1.5",
            "作者纪律：不线性外推；终局推演只入bull/交叉并标靠猜",
        ] + _evidence_steps(evidence)
        if a:
            cap = _make_caps(a["bearCap"], a["baseCap"], a["bullCap"],
                             f"程序化成长锚：cap {a['bearCap']}/{a['baseCap']}/{a['bullCap']}；"
                             f"收入增速封顶 {a.get('revenue_growth_capped')}%")
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.formula_steps.insert(0, f"成长锚：TTM利润 {a.get('ttm_net_profit')} 亿 × 增速/PE情景 → "
                                        f"{a['bearCap']}/{a['baseCap']}/{a['bullCap']}亿")
            rec.primary_lens = LensResult(id="growth_anchor", label="成长PE锚主透镜",
                                          formula_id="profit_pe_range",
                                          inputs=_inputs_dict(inputs, ("finance.ttm.net_profit",)),
                                          steps=[f"{a.get('ttm_net_profit')}亿×增速/PE→{a['bearCap']}/{a['baseCap']}/{a['bullCap']}亿"],
                                          caps=rec.scenario_caps, status="reliable", confidence=0.6)
            pe = _f(d.get("pe_ttm"))
            fcf = _f(d.get("fcf"))
            if (pe is not None and pe > 80) or (fcf is not None and fcf < 0):
                rec.status = "reference_only"
                rec.gaps.append("PE(TTM)>80或FCF为负：成长区间为情景推演，仅参考")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("TTM利润/增长证据不足，无法建立成长锚")
            rec.primary_lens = LensResult(id="growth_anchor", label="成长PE锚主透镜",
                                          status="insufficient_anchor", gaps=["TTM利润/增长证据不足"])
    rec.lenses = _common_lenses(profile, inputs, rec)
    rec.inputs = [iv.to_dict() for iv in inputs.values()]
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _high_debt_recipe(profile, raw_data: dict, evidence) -> ValuationRecipe:
    """高负债：含债 EV / 真实 PE / 偿债年数 是作者的“主校验”口径（万科案例），不是目标价公式。

    2027-01-01：作者案例没有给出 EV→权益价值的确定性换算，原先“利润×8/10/12真实PE−净负债”的
    caps 属于自创公式，已移除。含债 EV 只做诊断透镜/KPI；caps 用利润×保守 PE（高负债折价），
    地产开发股一律 reference_only（作者口径：高负债不碰、谨慎）。
    """
    d = profile.derived if profile is not None else {}
    inputs = resolve_inputs(profile, evidence)
    rec = ValuationRecipe(playbook_id="HIGH_DEBT", class_id="C2_high_debt",
                          buy_discount=0.7, mode="high_debt_ev")
    mcap = _f(d.get("market_cap"))
    tl = _f(d.get("total_liabilities"))
    cash = _f(d.get("monetary_funds")) or 0.0
    cl = _f(d.get("contract_liab")) or 0.0
    np_ttm = _f(d.get("ttm_net_profit"))
    ib = _f(d.get("interest_bearing_debt"))
    net_debt_ev = ib if ib is not None else ((tl - cl) if tl is not None else None)
    diag = None
    if mcap and net_debt_ev is not None and np_ttm and np_ttm > 0:
        ev = mcap + net_debt_ev - cash
        rec.kpis = {
            "ev_total": round(ev, 2), "true_pe_total": round(ev / np_ttm, 2),
            "repay_years": round(max(0.0, net_debt_ev - cash) / np_ttm, 2),
        }
        if tl is not None:
            ev_total = mcap + tl - cash - cl
            rec.kpis["ev_total_with_liab_contract"] = round(ev_total, 2)
            rec.kpis["true_pe_with_liab_contract"] = round(ev_total / np_ttm, 2)
        net_debt = max(0.0, net_debt_ev - cash)
        rec.kpis["equity_if_true_pe_10_15"] = {
            "low": round(np_ttm * 10.0 - net_debt, 2), "high": round(np_ttm * 15.0 - net_debt, 2),
            "note": "作者万科口径：真实PE 10–15×对应 EV 扣净负债后的权益价值；仅作诊断对照，不直接作 caps",
        }
        rec.formula_steps = [
            f"作者主校验：(市值{mcap}+有息负债{net_debt_ev}−现金{cash})÷归母净利{np_ttm}="
            f"{rec.kpis['true_pe_total']}倍；偿债年数={rec.kpis['repay_years']}年",
            "另列总负债−合同负债口径交叉；地产开发（万科/保利）以真实EV/偿债年数为主校验，不作为目标价公式",
        ] + _evidence_steps(evidence)
        diag = LensResult(id="high_debt_ev", label="含债EV/真实PE/偿债年数（诊断）", formula_id="high_debt_ev",
                          inputs=_inputs_dict(inputs, ("quote.market_cap", "finance.balance.total_liabilities",
                                                       "finance.balance.monetary_funds", "finance.ttm.net_profit")),
                          steps=rec.formula_steps[:2], status="info", kpis=rec.kpis)
    else:
        rec.formula_steps = ["含债EV缺市值/有息负债/正利润，无法计算；仅列利润基线"] + _evidence_steps(evidence)
    is_dev = bool(d.get("is_developer"))
    np0 = np_ttm if (np_ttm is not None and np_ttm > 0) else _f(d.get("recent4_positive_avg"))
    if np0 and np0 > 0 and _caps_usable(
            inputs, "finance.ttm.net_profit" if (np_ttm is not None and np_ttm > 0) else "finance.annual.net_profit"):
        res = cf.profit_pe_range(np0, 8.0, 16.0, shares_yi=_f(d.get("total_shares")))
        low, base, high = np0 * 8.0, np0 * 12.0, np0 * 16.0
        net_cash = max(0.0, (cash or 0.0) - (ib or 0.0))
        if net_cash > 0:
            low, base, high = max(low, net_cash), max(base, net_cash), max(high, net_cash)
        cap = _make_caps(low, base, high,
                         f"高负债保守基线：{np0}亿×8/12/16PE={round(low, 2)}/{round(base, 2)}/{round(high, 2)}亿"
                         + (f"；净现金{round(net_cash, 2)}亿为下限" if net_cash > 0 else "")
                         + "；含债EV为诊断口径不参与caps")
        rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
        rec.status = "reference_only" if (is_dev or d.get("profit_anchor_broken") or np_ttm is None or np_ttm <= 0) else "reliable"
        rec.formula_steps.insert(0, "；".join(res["steps"]))
        rec.primary_lens = LensResult(id="profit_baseline", label="利润×保守PE基线主透镜（含债EV为诊断）",
                                      formula_id="profit_pe_range",
                                      inputs=_inputs_dict(inputs, ("finance.ttm.net_profit", "finance.annual.net_profit")),
                                      steps=res["steps"], caps=rec.scenario_caps, status=rec.status,
                                      confidence=0.5 if rec.status != "reliable" else 0.6, kpis=rec.kpis)
        if is_dev:
            rec.gaps.append("地产开发：作者口径以真实EV/偿债年数为主校验且偏谨慎，区间仅 reference_only、不生成买点")
        elif rec.status != "reliable":
            rec.gaps.append("高负债且TTM非正盈利/利润锚失效：保守基线仅 reference_only")
    else:
        rec.status = "insufficient_anchor"
        rec.gaps.append("缺正利润（TTM及近4年），利润基线不成立；含债EV口径仅作诊断")
        rec.primary_lens = LensResult(id="profit_baseline", label="利润×保守PE基线主透镜",
                                      status="insufficient_anchor", gaps=["缺正利润"], kpis=rec.kpis)
    rec.lenses = _common_lenses(profile, inputs, rec)
    if diag is not None and not any(l.id == "high_debt_ev" for l in rec.lenses):
        rec.lenses.insert(0, diag)
    elif diag is not None:
        rec.lenses = [diag if l.id == "high_debt_ev" else l for l in rec.lenses]
    rec.inputs = [iv.to_dict() for iv in inputs.values()]
    rec.evidence_used = _ev_used(inputs)
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _capacity_recipe(profile, raw_data: dict, evidence) -> ValuationRecipe:
    d = profile.derived if profile is not None else {}
    inputs = resolve_inputs(profile, evidence)
    shares = _f(d.get("total_shares"))
    rec = ValuationRecipe(playbook_id="CAPACITY_UNIT", class_id="C3_capacity_driven",
                          buy_discount=0.7, mode="capacity_unit")
    rec.formula_steps = [
        "作者五因子：产能/规模×单价×利用率→营收×净利率→利润×PE(20-40；案例利通30-40)",
        "价格敏感性：关键产品价格±10%对利润影响；单P经济=分部收入/净利÷P数（标注推算口径）",
    ] + _evidence_steps(evidence)
    rec.kpis = {"capex_to_revenue": d.get("capex_to_revenue"), "fcf": d.get("fcf"),
                "ttm_net_margin": d.get("ttm_net_margin")}
    cap = None
    # 路径 A：算力/单P（利通）：op.capacity + op.unit_profit
    cap_val = _num(inputs, "op.capacity")
    up_val = _num(inputs, "op.unit_profit")
    cap_unit = str(getattr(inputs.get("op.capacity"), "unit", "") or getattr(inputs.get("op.capacity"), "unit_canonical", "") or "")
    up_unit = str(getattr(inputs.get("op.unit_profit"), "unit", "") or getattr(inputs.get("op.unit_profit"), "unit_canonical", "") or "")
    if (cap_val is not None and up_val is not None and cap_val > 0 and up_val > 0
            and "P" in cap_unit and "P" in up_unit and _caps_usable(inputs, "op.capacity", "op.unit_profit")):
        vol_wan_p = cap_val if ("万P" in cap_unit or not cap_unit) else (cap_val / 10000.0 if cap_unit == "P" else cap_val)
        # 若 cap 是单点当前规模，给 ±20% 规模情景；有订单/扩产证据时取上沿
        res0 = cf.unit_profit_scale(vol_wan_p, up_val)
        p_mid = res0["outputs"]["profit_yi"]
        if p_mid and p_mid > 0:
            low_profit, high_profit = p_mid * 0.8, p_mid * 1.25
            res = cf.unit_profit_pe(round(low_profit / up_val, 2), round(high_profit / up_val, 2),
                                    up_val, 30.0, 40.0, shares_yi=shares)
            cap = _make_caps(res["outputs"]["market_cap_low_yi"],
                             round(p_mid * 35.0, 2),
                             res["outputs"]["market_cap_high_yi"],
                             f"单P经济：{round(vol_wan_p,2)}万P×{up_val}万元/P={p_mid}亿；30/35/40PE")
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.formula_steps.insert(0, "；".join(res["steps"]))
            rec.primary_lens = LensResult(id="capacity_unit", label="产能/单P五因子主透镜",
                                          formula_id="unit_profit_pe",
                                          inputs=_inputs_dict(inputs, ("op.capacity", "op.unit_profit")),
                                          steps=res["steps"], caps=rec.scenario_caps, status="reliable", confidence=0.65)
    # 路径 B：GW × 单价 × 利用率 × 净利率（鹏辉/胜宏）
    if cap is None and cap_val is not None:
        up = _num(inputs, "op.unit_price")
        util = _num(inputs, "op.utilization")
        nm = _num(inputs, "op.net_margin")
        price_unit = str(getattr(inputs.get("op.unit_price"), "unit", "") or getattr(inputs.get("op.unit_price"), "unit_canonical", "") or "")
        if up is not None and util is not None and nm is not None and "GW" in cap_unit and "Wh" in price_unit \
                and _caps_usable(inputs, "op.capacity", "op.unit_price", "op.utilization", "op.net_margin"):
            res = cf.capacity_profit(cap_val, up, util, nm, pe=30.0)
            p_mid = res["outputs"]["profit_yi"]
            base_rev = res["outputs"]["revenue_yi"]
            cap = _make_caps(p_mid * 20.0, p_mid * 30.0, p_mid * 40.0,
                             f"五因子：{cap_val}GW×{up}元/Wh×{util}%×{nm}%={p_mid}亿利润；20/30/40PE")
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.formula_steps.insert(0, "；".join(res["steps"]))
            rec.primary_lens = LensResult(id="capacity_unit", label="产能五因子主透镜",
                                          formula_id="capacity_profit",
                                          inputs=_inputs_dict(inputs, ("op.capacity", "op.unit_price", "op.utilization", "op.net_margin")),
                                          steps=res["steps"], caps=rec.scenario_caps, status="reliable", confidence=0.7)
            sens = cf.price_sensitivity(base_rev / up if up else 0, 0.10 * up)
            rec.kpis["price_sensitivity_10pct"] = sens["outputs"]["delta_profit_yi"]
    # 路径 C：只有分部收入/净利证据，至少写单P推算
    if cap is None:
        rec.status = "insufficient_anchor" if not rec.scenario_caps else "reference_only"
        miss = [k for k in ("op.capacity", "op.unit_price", "op.utilization", "op.net_margin", "op.unit_profit")
                if _num(inputs, k) is None]
        if miss:
            rec.gaps.append("产能五因子关键输入缺失：" + ", ".join(miss) + "；不编造，仅列口径")
        rec.primary_lens = LensResult(id="capacity_unit", label="产能/单P五因子主透镜",
                                      status="insufficient_anchor", gaps=["缺 " + ", ".join(miss)])
    pe = _f(d.get("pe_ttm"))
    fcf = _f(d.get("fcf"))
    if cap is not None and ((pe is not None and pe > 80) or (fcf is not None and fcf < 0)):
        rec.status = "reference_only"
        rec.gaps.append("PE(TTM)>80或FCF为负：产能驱动区间为情景推演，仅参考")
    if cap is not None and rec.status == "insufficient_anchor":
        rec.status = "reference_only"
    rec.lenses = _common_lenses(profile, inputs, rec)
    rec.inputs = [iv.to_dict() for iv in inputs.values()]
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def _common_lenses(profile, inputs: dict, rec: ValuationRecipe) -> list[LensResult]:
    """所有股票都算的辅助透镜：现价隐含利润/PE、高负债EV（如有息显著）。"""
    out: list[LensResult] = []
    d = profile.derived if profile is not None else {}
    mcap = _f(d.get("market_cap"))
    np_ttm = _f(d.get("ttm_net_profit"))
    if mcap and np_ttm is not None and np_ttm > 0:
        res = cf.implied_pe(mcap, np_ttm)
        out.append(LensResult(id="market_implied_pe", label="现价隐含PE", formula_id="implied_pe",
                              inputs={"market_cap": mcap, "ttm_net_profit": np_ttm},
                              steps=res["steps"], kpis=res["outputs"], status="info"))
    peer = _num(inputs, "peer_pe")
    if mcap and peer and peer > 0:
        res = cf.reverse_pe(mcap, peer)
        out.append(LensResult(id="reverse_pe", label="市值÷同业PE所需利润", formula_id="reverse_pe",
                              inputs={"market_cap": mcap, "peer_pe": peer}, steps=res["steps"],
                              kpis=res["outputs"], status="info"))
    ib = _f(d.get("interest_bearing_debt"))
    cash = _f(d.get("monetary_funds")) or 0.0
    if mcap and ib is not None and (d.get("debt_ratio") or 0) > 60 and np_ttm and np_ttm > 0:
        res = cf.high_debt_ev(mcap, ib, cash, np_ttm, years_profit=np_ttm)
        out.append(LensResult(id="high_debt_ev", label="含债EV/偿债年数交叉", formula_id="high_debt_ev",
                              inputs={"market_cap": mcap, "debt": ib, "cash": cash, "profit": np_ttm},
                              steps=res["steps"], kpis=res["outputs"], status="info"))
    return out


def _general_recipe(profile, playbook_id: str, class_id: str, raw_data: dict, evidence) -> ValuationRecipe:
    d = profile.derived if profile is not None else {}
    inputs = resolve_inputs(profile, evidence)
    shares = _f(d.get("total_shares"))
    rec = ValuationRecipe(playbook_id=playbook_id, class_id=class_id, buy_discount=0.7, mode="general")
    rec.formula_steps = _evidence_steps(evidence)
    rec.kpis = {"ttm_net_profit": d.get("ttm_net_profit"), "ttm_revenue": d.get("ttm_revenue"),
                "pe_ttm": d.get("pe_ttm"), "pb": d.get("pb")}

    if playbook_id == "INSUFFICIENT":
        rec.status = "insufficient_anchor"
        rec.formula_steps.insert(0, "信息不足/不参与：缺可验证锚，不生成 caps/买点（作者“看不懂不参与”）")
        rec.gaps.append("信息不足：缺少利润/硬资产/可验证量价锚，不参与")
        rec.primary_lens = LensResult(id="insufficient", label="信息不足/不参与",
                                      status="insufficient_anchor", gaps=["缺可验证锚"])

    elif playbook_id == "GENERAL":
        np0 = _f(d.get("ttm_net_profit"))
        if np0 is None or np0 <= 0:
            np0 = _f(d.get("recent4_positive_avg"))
        rec.formula_steps.insert(0, "通用盈利基线：正常化归母净利×10/15/20PE（作者保守PE口径）；不套资产底、不万能兜底")
        if np0 and np0 > 0:
            res = cf.profit_pe_range(np0, 10.0, 20.0, shares_yi=shares)
            eq = _f(d.get("parent_equity"))
            net_cash = max(0.0, (_f(d.get("monetary_funds")) or 0.0) - (_f(d.get("interest_bearing_debt")) or 0.0))
            low, base, high = np0 * 10.0, np0 * 15.0, np0 * 20.0
            if net_cash > 0:
                low, base, high = max(low, net_cash), max(base, net_cash), max(high, net_cash)
            cap = _make_caps(low, base, high,
                             f"通用盈利基线：{np0}亿×10/15/20PE={round(low,2)}/{round(base,2)}/{round(high,2)}亿"
                             + (f"；净现金{round(net_cash,2)}亿为下限" if net_cash > 0 else ""))
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.status = "reliable" if not d.get("profit_anchor_broken") else "reference_only"
            rec.formula_steps.insert(0, "；".join(res["steps"]))
            rec.primary_lens = LensResult(id="general_baseline", label="通用盈利基线主透镜",
                                          formula_id="profit_pe_range",
                                          inputs=_inputs_dict(inputs, ("finance.ttm.net_profit",)),
                                          steps=res["steps"], caps=rec.scenario_caps, status=rec.status,
                                          confidence=0.55)
            if d.get("profit_anchor_broken"):
                rec.gaps.append("利润锚失效：通用盈利基线仅参考，缺可验证锚")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("无正盈利：通用盈利基线不成立（不套资产底，转 insufficient）")
            rec.primary_lens = LensResult(id="general_baseline", label="通用盈利基线主透镜",
                                          status="insufficient_anchor", gaps=["无正盈利"])

    elif playbook_id == "REVERSE_PE":
        from .anchors import compute_market_implied
        mi = compute_market_implied(raw_data or {})
        peer = _num(inputs, "peer_pe") or _f(d.get("peer_pe_median"))
        np_ttm = _f(d.get("ttm_net_profit"))
        mcap = _f(d.get("market_cap"))
        if peer and peer > 0 and mcap:
            res = cf.reverse_pe(mcap, peer)
            rec.kpis["peer_pe_median"] = peer
            rec.kpis["required_profit_at_peer_pe"] = res["outputs"]["required_profit_yi"]
            rec.formula_steps.insert(0, f"作者反推：市值{mcap}亿÷同业PE{peer}→所需利润{res['outputs']['required_profit_yi']}亿；"
                                        f"当前TTM净利{np_ttm}亿")
            rec.primary_lens = LensResult(id="reverse_pe", label="市值÷同业PE反向要求",
                                          formula_id="reverse_pe",
                                          inputs={"market_cap": mcap, "peer_pe": peer}, steps=res["steps"],
                                          kpis=res["outputs"], status="reference_only")
        else:
            rec.formula_steps.insert(0, "作者反推：市值÷同业PE→所需利润；但缺同业PE/市值，不能用固定30/50/70硬拍")
            rec.gaps.append("缺同业PE中位数或市值：reverse PE 仅列公式，不硬拍")
            rec.primary_lens = LensResult(id="reverse_pe", label="市值÷同业PE反向要求",
                                          status="reference_only", gaps=["缺同业PE/市值"])
        rec.status = "reference_only"  # 反推不是目标价
        rec.scenario_caps = None
        if mi.get("available"):
            rec.kpis["market_implied"] = mi.get("cases")

    elif playbook_id == "SOTP":
        rec.formula_steps.insert(0, "SOTP：分部利润×分层PE加总；缺分部利润/经济数据不硬拍")
        segs = inputs.get("segments").value if inputs.get("segments") else (d.get("segments") if False else None)
        # 多分部：对检索到的不同分部利润逐条求和（同值去重），而不是只取第一行
        seg_vals = []
        for it in getattr(evidence, "items", []) or []:
            if getattr(it, "field", "") == "op.segment_profit" and getattr(it, "value_num", None)                     and it.value_num not in seg_vals:
                seg_vals.append(it.value_num)
        seg_profit = sum(seg_vals) if len(seg_vals) > 1 else _num(inputs, "op.segment_profit")
        np_ttm_s = _f(d.get("ttm_net_profit"))
        ratio_ok = (seg_profit is not None and seg_profit > 0 and np_ttm_s is not None and np_ttm_s > 0
                    and 0.25 <= seg_profit / np_ttm_s <= 4.0)
        if seg_profit is not None and seg_profit > 0 and _caps_usable(inputs, "op.segment_profit") and ratio_ok:
            # 南极案例：6亿利润×15PE=90亿；给12/15/20分层
            cap = _make_caps(seg_profit * 12.0, seg_profit * 15.0, seg_profit * 20.0,
                             f"SOTP：分部利润{round(seg_profit, 2)}亿×12/15/20PE")
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.status = "reference_only"
            rec.primary_lens = LensResult(id="sotp", label="分部加总主透镜", formula_id="sotp_segments",
                                          inputs={"segment_profit": round(seg_profit, 2)}, steps=[f"{round(seg_profit, 2)}亿×12/15/20PE"],
                                          caps=rec.scenario_caps, status="reference_only", confidence=0.45)
            rec.gaps.append(f"SOTP 使用搜索分部利润{round(seg_profit, 2)}亿（为TTM净利的{seg_profit / np_ttm_s:.2f}倍），"
                            "需核对分部口径与少数股东权益")
        else:
            rec.status = "reference_only" if segs else "insufficient_anchor"
            if seg_profit is None or seg_profit <= 0:
                why = "缺各分部利润/经济数据"
            else:
                why = (f"搜索分部利润{round(seg_profit, 2)}亿与TTM净利{np_ttm_s}亿量级不一致"
                       f"（比值 {(seg_profit / np_ttm_s) if np_ttm_s else float('inf'):.1f} 不在 0.25~4 内），疑为口径/单位错误")
            rec.gaps.append(why + "：SOTP 不给确定性 caps（避免 002693/飞亚达 类空拍）")
            rec.primary_lens = LensResult(id="sotp", label="分部加总主透镜",
                                          status=rec.status, gaps=[why])

    elif playbook_id == "EVENT_TARGET":
        rec.formula_steps.insert(0, "事件满兑现市值×0.7=买点；证伪信号提前定义；无事件目标→insufficient/reference")
        target = _num(inputs, "op.event_target")
        vol = _num(inputs, "op.volume")
        asp = _num(inputs, "op.unit_price")
        if target is not None and target > 0 and _caps_usable(inputs, "op.event_target"):
            low = target * 0.9
            high = target * 1.1
            cap = _make_caps(low * 0.7, low, high, f"事件目标市值{target}亿；买点=目标低端×0.7={round(low*0.7,2)}亿")
        elif vol and asp and vol > 0 and asp > 0 and _caps_usable(inputs, "op.volume", "op.unit_price"):
            # 北汽口径：销量(万辆)×ASP(元/辆)→市值；简化单车价值=asp
            low = vol * asp * 0.9 / 10000.0
            high = vol * asp * 1.0 / 10000.0
            cap = _make_caps(low, (low + high) / 2.0, high,
                             f"事件满兑现：{vol}万×{asp}元={round(low,2)}~{round(high,2)}亿；买点=低端×0.7")
        else:
            cap = None
        if cap:
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.status = "reference_only"
            rec.primary_lens = LensResult(id="event_target", label="事件满兑现主透镜",
                                          formula_id="event_target",
                                          inputs=_inputs_dict(inputs, ("op.event_target", "op.volume", "op.unit_price")),
                                          steps=[cap["anchor_note"]], caps=rec.scenario_caps,
                                          status="reference_only", confidence=0.35)
            rec.gaps.append("事件/新品兑现为情景假设，仅 reference_only；必须写证伪信号")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("缺事件目标/销量/定价证据，事件型无法成立")
            rec.primary_lens = LensResult(id="event_target", label="事件满兑现主透镜",
                                          status="insufficient_anchor", gaps=["缺事件目标/量价证据"])

    elif playbook_id == "ASSET_FLOOR":
        rec.buy_discount = 0.7
        rec.formula_steps.insert(0, "资产底（双星案例）：净资产−库存/应收减值折扣；仅资产重/清算资格")
        eq = _f(d.get("parent_equity"))
        eligible = bool(d.get("liquidation_eligible"))
        if eq and eq > 0 and eligible:
            inv = _f(d.get("inventory")) or 0.0
            res = cf.asset_floor(eq, inv, inventory_haircut_pct=100.0, base_discount_pct=70.0)
            adj = res["outputs"]["adjusted_equity_yi"]
            low, base, high = adj * 0.6, adj * 0.7, adj * 0.85
            net_cash = max(0.0, (_f(d.get("monetary_funds")) or 0.0) - (_f(d.get("interest_bearing_debt")) or 0.0))
            if net_cash > 0:
                low, base, high = max(low, net_cash), max(base, net_cash), max(high, net_cash)
            cap = _make_caps(low, base, high,
                             f"资产底：净资产{eq}−库存{inv}后{adj}亿×0.6/0.7/0.85"
                             + (f"；净现金{round(net_cash,2)}亿为下限" if net_cash > 0 else ""))
            if cap:
                rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
                rec.status = "reference_only"
                rec.formula_steps.insert(0, "；".join(res["steps"]))
                rec.primary_lens = LensResult(id="asset_floor", label="资产/清算底线主透镜",
                                              formula_id="asset_floor", inputs=_inputs_dict(inputs, ("finance.balance.parent_equity", "finance.balance.inventory")),
                                              steps=res["steps"], caps=rec.scenario_caps, status="reference_only", confidence=0.45)
                rec.gaps.append("资产底为清算参考，不代表持续经营价值；库存/应收折扣需审计")
            else:
                # 净资产扣库存后 ≤0（或无正底）：资产底不成立，不能标 reference_only 却没有区间
                rec.status = "insufficient_anchor"
                rec.gaps.append(f"净资产{eq}亿扣库存{inv}亿后无正底（adj={adj}）：作者资产底不成立，转信息不足")
                rec.primary_lens = LensResult(id="asset_floor", label="资产/清算底线主透镜",
                                              status="insufficient_anchor", gaps=["扣库存后无正底"])
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("非资产重/清算资格或无归母净资产：作者资产底不适用（轻资产高PB亏损→不参与）")
            rec.primary_lens = LensResult(id="asset_floor", label="资产/清算底线主透镜",
                                          status="insufficient_anchor", gaps=["非资产重/清算资格"])

    elif playbook_id == "BANK_PB":
        rec.formula_steps.insert(0, "银行：PB×普通股权益（扣其他权益工具）；bear 0.3-0.5PB、极端0.1PB仅参考")
        eq = _f(d.get("parent_equity"))
        other_eq = _f(d.get("other_equity_tool")) or 0.0
        common = (eq - other_eq) if eq else None
        pbh = d.get("pb_history") or {}
        p10, med, p90 = _f(pbh.get("p10")), _f(pbh.get("median")), _f(pbh.get("p90"))
        if common and common > 0:
            bear_pb = max(0.2, min(0.5, p10 if p10 and p10 > 0 else 0.5))
            base_pb = med if med and med > 0 else 0.7
            bull_pb = max(base_pb * 1.2, min(p90 if p90 and p90 > 0 else base_pb * 1.5, 1.2))
            cap = _make_caps(common * bear_pb, common * base_pb, common * bull_pb,
                             f"银行PB：普通股权益{round(common,2)}亿×{round(bear_pb,2)}/{round(base_pb,2)}/{round(bull_pb,2)}PB",
                             pb={"bear": round(bear_pb, 2), "base": round(base_pb, 2), "bull": round(bull_pb, 2)})
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.status = "reference_only"  # 资产质量证据缺失/搜索后仍保守
            rec.formula_steps.insert(0, f"PB×普通股权益：{round(common,2)}亿×{round(bear_pb,2)}/{round(base_pb,2)}/{round(bull_pb,2)}")
            rec.primary_lens = LensResult(id="bank_pb", label="银行PB主透镜", formula_id="bank_pb",
                                          inputs={"common_equity": round(common, 2), "pb_history": pbh},
                                          steps=[f"{round(common,2)}亿×{round(bear_pb,2)}/{round(base_pb,2)}/{round(bull_pb,2)}PB"],
                                          caps=rec.scenario_caps, status="reference_only", confidence=0.5)
            rec.gaps.append("银行资产质量（不良/拨备/净息差）需搜索/核验；未核验前仅 reference_only")
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("缺普通股权益，无法建银行PB锚")
            rec.primary_lens = LensResult(id="bank_pb", label="银行PB主透镜", status="insufficient_anchor",
                                          gaps=["缺普通股权益"])

    elif playbook_id == "CONTRACT_MFG":
        rec.formula_steps.insert(0, "作者立讯案例：代工制造 10–15PE；不套高负债C2")
        np0 = _f(d.get("ttm_net_profit"))
        if np0 and np0 > 0:
            res = cf.contract_mfg(np0, 10.0, 15.0)
            cap = _make_caps(np0 * 10.0, np0 * 12.0, np0 * 15.0,
                             f"代工PE：{np0}亿×10/12/15PE")
            rec.scenario_caps = _clamp_width(cap, 3.0, rec.gaps)
            rec.status = "reliable"
            rec.formula_steps.insert(0, "；".join(res["steps"]))
            rec.primary_lens = LensResult(id="contract_mfg", label="代工PE主透镜", formula_id="contract_mfg",
                                          inputs=_inputs_dict(inputs, ("finance.ttm.net_profit",)),
                                          steps=res["steps"], caps=rec.scenario_caps, status="reliable", confidence=0.65)
            fcf_m = _f(d.get("fcf"))
            ib_m = _f(d.get("interest_bearing_debt"))
            mcap_m = _f(d.get("market_cap"))
            if fcf_m is not None and fcf_m < 0 and ib_m is not None and mcap_m and ib_m / mcap_m > 0.35:
                # 作者立讯案例本身按 10–15PE 估值（案例库为准），这里不降级；只补含债EV诊断透镜与风险提示
                rec.gaps.append(f"代工PE需关注：FCF为负（{fcf_m}亿）且有息负债/市值={ib_m / mcap_m:.0%}，"
                                "含债EV/偿债年数见辅助透镜（作者万科口径），负债结构恶化时按 case 降级")
                if not any(l.id == "high_debt_ev" for l in rec.lenses):
                    ev_res = cf.high_debt_ev(mcap_m, ib_m, _f(d.get("monetary_funds")) or 0.0, np0, years_profit=np0)
                    rec.lenses.append(LensResult(id="high_debt_ev", label="含债EV/偿债年数交叉", formula_id="high_debt_ev",
                                                 inputs={"market_cap": mcap_m, "debt": ib_m}, steps=ev_res["steps"],
                                                 kpis=ev_res["outputs"], status="info"))
        else:
            rec.status = "insufficient_anchor"
            rec.gaps.append("缺正归母净利，代工PE锚不成立")
            rec.primary_lens = LensResult(id="contract_mfg", label="代工PE主透镜", status="insufficient_anchor",
                                          gaps=["缺正归母净利"])

    rec.lenses = _common_lenses(profile, inputs, rec)
    rec.inputs = [iv.to_dict() for iv in inputs.values()]
    rec.evidence_used = _ev_used(inputs)
    rec.gaps = _dedupe_gaps(rec.gaps, getattr(profile, "gaps", []) if profile is not None else [])
    return rec


def build_recipe(profile, playbook_id: str, raw_data: dict | None = None,
                 evidence=None, classification: dict | None = None) -> ValuationRecipe:
    from .playbooks import get_playbook
    pb = get_playbook(playbook_id) or get_playbook("INSUFFICIENT")
    class_id = (classification or {}).get("company_class") or pb.legacy_class
    raw = raw_data if isinstance(raw_data, dict) else (getattr(profile, "raw_data", {}) or {})
    if pb.id in ("CYCLE_UNIT", "CYCLE_PROFIT", "CYCLE_PB"):
        rec = _cycle_recipe(profile, pb.id, raw, evidence)
    elif pb.id == "DIVIDEND_BOND":
        rec = _dividend_recipe(profile, raw, evidence)
    elif pb.id in ("GROWTH_ANCHOR", "GROWTH_TERMINAL", "CAPITAL_INTENSIVE_PB", "GROWTH_VOLUME"):
        rec = _growth_recipe(profile, pb.id, raw, evidence)
    elif pb.id == "HIGH_DEBT":
        rec = _high_debt_recipe(profile, raw, evidence)
    elif pb.id == "CAPACITY_UNIT":
        rec = _capacity_recipe(profile, raw, evidence)
    else:
        rec = _general_recipe(profile, pb.id, class_id, raw, evidence)
    rec.buy_discount = pb.buy_discount
    if rec.scenario_caps:
        _kept = _sanity_caps(rec.scenario_caps, profile, rec.gaps)
        if _kept is None:
            rec.scenario_caps = None
            rec.status = "insufficient_anchor"
            if rec.primary_lens is not None:
                rec.primary_lens.status = "insufficient_anchor"
                rec.primary_lens.caps = None
    if rec.scenario_caps and rec.status == "reliable":
        # P1-5：主透镜用到 estimate 级证据（公开推算/代理量）→ 只能 reference_only，不生成买点
        _used = set((rec.primary_lens.inputs or {}).keys()) if rec.primary_lens is not None else set()
        _est = [i.get("key") for i in (rec.inputs or [])
                if i.get("origin") == "evidence" and i.get("quality") == "estimate" and i.get("key") in _used]
        if _est:
            rec.status = "reference_only"
            if rec.primary_lens is not None:
                rec.primary_lens.status = "reference_only"
            rec.gaps.append("主透镜含公开推算/代理量（" + "、".join(str(k) for k in _est) + "）：仅作参考区间，不生成买点")
    if rec.scenario_caps:
        # 与现市值的 3 倍门禁：中枢高于现市值 3 倍以上时几乎总是输入口径问题（或市场尚未反映的重大变化），
        # 不能标 reliable 生成买点；现市值高于中枢 3 倍以上只加说明（按当前盈利的保守定价 vs 市场隐含增长）。
        _mc = _f((profile.derived if profile is not None else {}).get("market_cap"))
        _b = _f(rec.scenario_caps.get("baseCap"))
        if _mc and _b and _mc > 0 and _b > 0:
            if _b > _mc * 3:
                if rec.status == "reliable":
                    rec.status = "reference_only"
                    if rec.primary_lens is not None:
                        rec.primary_lens.status = "reference_only"
                rec.gaps.append(f"Recipe 中枢 {round(_b, 1)} 亿为现市值 {round(_mc, 1)} 亿的 {_b / _mc:.1f} 倍（>3×）："
                                "疑似输入口径问题或市场未反映的重大变化，区间仅参考、不生成买点")
            elif _mc > _b * 3:
                rec.gaps.append(f"现市值 {round(_mc, 1)} 亿为 Recipe 中枢 {round(_b, 1)} 亿的 {_mc / _b:.1f} 倍："
                                "现价隐含的利润/增长远超案例公式口径（当前盈利×保守PE），区间表达的是按当前盈利的保守定价")
    # 可执行买点：仅 reliable 且主透镜有确定性 caps；reference/terminal/insufficient 不生成
    rec.actionable_buy = bool(rec.status == "reliable" and rec.scenario_caps and
                              pb.id not in ("INSUFFICIENT", "GROWTH_TERMINAL", "EVENT_TARGET", "REVERSE_PE", "SOTP"))
    if rec.scenario_caps:
        rec.scenario_caps["actionable_buy"] = rec.actionable_buy
        rec.scenario_caps["playbook"] = pb.id
    if evidence is not None:
        import dataclasses as _dc
        rec.evidence_items = [_dc.asdict(it) for it in getattr(evidence, "items", [])]
        rec.evidence_unanswered = list(getattr(evidence, "unanswered", []) or [])
    if profile is not None:
        rec.inputs = rec.inputs or []
        rec.evidence_used = rec.evidence_used or []
    return rec


def apply_caps_to_data(data: dict, caps: dict, buy_discount: float = 0.7) -> list:
    """把 Recipe caps 一次性写入 scenarios/main/fairRange/levels/zones/buyLine。

    - caps 是唯一权威；非数值 main 行不参与缩放，不覆盖 caps
    - actionable_buy=False（reference/terminal/insufficient）不生成可执行击球区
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
        rows = sc.get("main")
        if isinstance(rows, list) and rows:
            non_total = [r for r in rows if isinstance(r, dict) and not r.get("total")]
            total_row = next((r for r in rows if isinstance(r, dict) and r.get("total")), None)
            if caps.get("playbook") != "SOTP" and len(non_total) > 1:
                # P1-7：整体估值 playbook（代工PE/周期利润/分红/银行PB…）把整体 caps 等比摊回多条分部行
                # 会制造“伪 SOTP”（每个分部倍数其实相同）。规范化为单一整体主行 + 加总行，分部细节留在 segments。
                sc["main"] = [{"name": "整体口径（主透镜）", "bear": round(bear, 2), "base": round(base, 2), "bull": round(bull, 2)},
                              {"name": "归母口径加总", "bear": round(bear, 2), "base": round(base, 2), "bull": round(bull, 2), "total": True}]
                notes.append(f"scenarios.main 规范化为整体口径（原 {len(non_total)} 条分部行不再等比缩放）")
                non_total, total_row = sc["main"][:1], sc["main"][1]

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
        actionable = caps.get("actionable_buy", True)
        if shares and shares > 0:
            low = round(bear / shares, 2)
            high = round(bull / shares, 2)
            mid = round(base / shares, 2)
            fr = data.get("fairRange") if isinstance(data.get("fairRange"), dict) else {}
            fr.update({"low": low, "high": high, "lowCap": round(bear, 2), "highCap": round(bull, 2),
                       "text": f"{low} ~ {high} 元", "capText": f"对应市值 {round(bear, 2)} ~ {round(bull, 2)} 亿元"})
            data["fairRange"] = fr
            buy_cap_raw = caps.get("buyCap")
            if isinstance(buy_cap_raw, (int, float)) and buy_cap_raw > 0:
                buy = round(buy_cap_raw / shares, 2)
            else:
                # 参考区间（reference_only）也按作者弹性折扣给“参考买价”，不因含估算就丢掉买价参考
                buy = round((float(caps.get("bearCap") or low * shares) / shares) * float(buy_discount or 0.7), 2)
            buy = max(0.01, round(min(buy, low * 1.2), 2))
            wl = mid
            lv = data.get("levels") if isinstance(data.get("levels"), dict) else {}
            sd_out = round(float(caps.get("safetyDiscount") or buy_discount or 0.7), 3)
            # 作者案例口径：参考区间给参考买价（actionable=False 但 buyZone 数值非空），与 zones 击球区上沿完全一致
            lv.update({"fairLow": low, "fairHigh": high, "buyZone": buy, "watchLine": mid, "midPoint": mid,
                       "actionable": bool(actionable), "safetyDiscount": sd_out,
                       "buyZoneType": ("actionable" if actionable else "reference"),
                       "note": ("可执行击球区" if actionable else "参考买价区间（情景含估算假设，需跟踪验证，非高确定性买点）")})
            data["levels"] = lv
            data["midPoint"] = mid
            bl = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
            bl.update({"zone": buy, "text": f"≤ {buy} 元", "watch": mid,
                       "watchText": f"≤ {mid} 元为偏低区参考", "actionable": bool(actionable)})
            data["buyLine"] = bl
            z_in = data.get("zones") if isinstance(data.get("zones"), list) else []
            labels4 = ("击球区", "偏低区", "偏贵区", "极端定价")
            tones4 = ("green", "blue", "amber", "red")
            bounds = [(0, buy), (buy, mid), (mid, high), (high, 9999)]
            new_zones = []
            for i, (mn, mx) in enumerate(bounds):
                prev = z_in[i] if i < len(z_in) and isinstance(z_in[i], dict) else {}
                new_zones.append({
                    "label": labels4[i], "tone": prev.get("tone") or tones4[i], "min": mn, "max": mx,
                    "conclusion": str(prev.get("conclusion") or ("低于参考买价时具备参考安全边际" if i == 0 and not actionable else "")),
                    "weighing": str(prev.get("weighing") or "结合驱动变量与验证指标跟踪"),
                })
            data["zones"] = new_zones
        notes.append(f"Recipe caps 应用: {round(bear, 2)}/{round(base, 2)}/{round(bull, 2)}"
                     f"{'' if actionable else ' (仅参考，无买点)'}")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"apply_caps_to_data 异常: {e}")
    return notes
