# -*- coding: utf-8 -*-
"""输入合同：把底座画像 + 搜索证据解析成统一的 InputValue。

- 每个数值必须带 source/quality/period/origin，Recipe 才能把它写进公式并输出 evidenceUsed
- 口径：base / derived / evidence；evidence 的 quality official/derived 可进 reliable caps，
  estimate（公开研报一致测算/行业代理量推算）只可进 reference_only 区间（强制无买点），
  media/rumor 只做 cross/gaps（2027-01-01 P1-5：作者案例允许带来源的公开代理量，但只作参考）
- 缺失就是缺失：不补默认值、不编造
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

RELIABLE_QUALITY = {"base", "derived", "official"}
_ALLOWED_CAPS_QUALITY = {"base", "derived", "official", "estimate"}


@dataclass
class InputValue:
    key: str
    value: Any
    unit: str = ""
    period: str = ""
    source: str = ""
    origin: str = "base"  # base / derived / evidence
    quality: str = "base"  # base / official / derived / estimate / media / rumor
    evidence_id: str = ""
    formula: str = ""
    raw: str = ""

    def num(self) -> Optional[float]:
        v = self.value
        if isinstance(v, (int, float)) and v == v and abs(v) != float("inf"):
            return float(v)
        return None

    def caps_usable(self) -> bool:
        """可进入 caps（含 estimate → 仅 reference_only）。"""
        return self.quality in _ALLOWED_CAPS_QUALITY

    def reliable(self) -> bool:
        """可支撑 reliable 状态与可执行买点。"""
        return self.quality in RELIABLE_QUALITY

    def to_dict(self) -> dict:
        return {
            "key": self.key, "value": self.value, "unit": self.unit, "period": self.period,
            "source": self.source, "origin": self.origin, "quality": self.quality,
            "evidenceId": self.evidence_id, "formula": self.formula,
        }


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _add(out: dict, key: str, value: Any, **kw):
    if value is None or value == "" or value == []:
        return
    out[key] = InputValue(key=key, value=value, **kw)


def _unit_matches(field: str, unit: str) -> bool:
    """按字段语义判断单位是否匹配（避免把项目投资59亿当成算力规模P数）。"""
    u = str(unit or "")
    if field == "op.capacity":
        return any(k in u for k in ("P", "GW"))
    if field == "op.unit_profit":
        return ("万元/P" in u) or ("元/P" in u)
    if field == "op.head_value":
        return any(k in u for k in ("元/头", "元/吨", "元/箱", "元/TEU"))
    if field == "op.volume":
        return any(k in u for k in ("万头", "万吨", "万TEU", "万辆", "万P", "GW", "辆", "吨", "台"))
    if field in ("op.unit_price", "op.unit_cost"):
        return any(k in u for k in ("元/公斤", "元/吨", "元/Wh", "元/辆", "万元/辆", "万元/P", "元/P"))
    if field in ("op.net_margin", "op.utilization", "op.penetration", "op.share", "op.yield_10y"):
        return "%" in u
    if field in ("op.profit_bear", "op.profit_base", "op.profit_bull", "op.event_target"):
        return ("亿" in u) or ("万" in u)
    return True


def _best_evidence(evidence) -> dict[str, Any]:
    """按字段选择最可信/单位匹配/最新的一条；保留 estimate/media 供 narrative/cross。"""
    rank = {"official": 5, "derived": 4, "estimate": 3, "media": 2, "rumor": 1, "unknown": 0}
    best: dict[str, Any] = {}
    for it in getattr(evidence, "items", []) or []:
        fld = str(getattr(it, "field", "") or "")
        if not fld:
            continue
        cur = best.get(fld)
        unit_new = str(getattr(it, "unit_canonical", "") or getattr(it, "unit", "") or "")
        unit_cur = str(getattr(cur, "unit_canonical", "") or getattr(cur, "unit", "") or "") if cur is not None else ""
        key_new = (1 if _unit_matches(fld, unit_new) else 0,
                   rank.get(getattr(it, "quality", ""), 0), getattr(it, "confidence", 0.0),
                   str(getattr(it, "period", "")))
        key_cur = (1 if (cur is not None and _unit_matches(fld, unit_cur)) else 0,
                   rank.get(getattr(cur, "quality", ""), 0), getattr(cur, "confidence", 0.0),
                   str(getattr(cur, "period", ""))) if cur is not None else (-1, -1, -1, "")
        if cur is None or key_new > key_cur:
            best[fld] = it
    return best


def resolve_inputs(profile, evidence=None) -> dict[str, InputValue]:
    """返回 key → InputValue（底座字段 + derived + 证据 op.*）。"""
    out: dict[str, InputValue] = {}
    if profile is None:
        profile = type("P", (), {"derived": {}, "facts": {}, "available_fields": set(), "raw_data": {}})()
    d = _d(getattr(profile, "derived", {}))
    facts = _d(getattr(profile, "facts", {}))
    raw = _d(getattr(profile, "raw_data", {}))

    # 行情/市值
    for k, dk in (("quote.price", "price"), ("quote.market_cap", "market_cap"),
                  ("quote.total_shares", "total_shares"), ("quote.pe_ttm", "pe_ttm"), ("quote.pb", "pb")):
        _add(out, k, d.get(dk), unit="元" if dk == "price" else ("亿元" if dk == "market_cap" else ""),
             source="底座行情", origin="base", quality="base")
    # 财务/负债
    for k, dk, src in (
        ("finance.ttm.net_profit", "ttm_net_profit", "finance.ttm"),
        ("finance.ttm.revenue", "ttm_revenue", "finance.ttm"),
        ("finance.balance.parent_equity", "parent_equity", "finance.balance[0]"),
        ("finance.balance.total_liabilities", "total_liabilities", "finance.balance[0]"),
        ("finance.balance.contract_liab", "contract_liab", "finance.balance[0]"),
        ("finance.balance.monetary_funds", "monetary_funds", "finance.balance[0]"),
        ("finance.balance.interest_bearing_debt", "interest_bearing_debt", "finance.balance[0]"),
        ("finance.balance.inventory", "inventory", "finance.balance[0]"),
        ("finance.balance.accounts_receivable", "accounts_receivable", "finance.balance[0]"),
        ("finance.balance.fixed_asset", "fixed_asset", "finance.balance[0]"),
        ("finance.balance.cip", "cip", "finance.balance[0]"),
        ("finance.cashflow.capex", "capex", "finance.cashflow[0]"),
        ("finance.cashflow.fcf", "fcf", "finance.cashflow[0]"),
        ("finance.cashflow.ocf", "ocf", "finance.cashflow[0]"),
    ):
        _add(out, k, d.get(dk), unit="亿元", source=src, origin="derived", quality="derived")
    ann = d.get("annual_net_profits") or []
    if ann:
        _add(out, "finance.annual.net_profit", ann[0], unit="亿元", period="latest_annual",
             source="finance.annual", origin="base", quality="base", raw=ann[:5])
    for k, dk in (("annual_dps", "annual_dps"), ("dividend_yield", "dividend_yield"),
                  ("finance.annual.payout_ratio", "payout_ratio")):
        _add(out, k, d.get(dk), unit="元/股" if "dps" in dk else "%", source="dividend/财报",
             origin="derived", quality="derived")
    _add(out, "dividend", d.get("annual_dividend_total"), unit="亿元", source="dividend(年度汇总)",
         origin="derived", quality="derived")
    _add(out, "annual_dividend_total", d.get("annual_dividend_total"), unit="亿元",
         source="dividend(年度汇总)", origin="derived", quality="derived")
    _add(out, "macro.yield_10y", d.get("yield_10y"), unit="%", source="macro.yield_10y",
         origin="base", quality="base")
    _add(out, "valuation_history.pb_mrq", _d(d.get("pb_history")).get("median"), unit="倍",
         source="valuation_history.pb_mrq", origin="base", quality="base",
         raw=d.get("pb_history"))
    _add(out, "valuation_history.pe_ttm", _d(d.get("pe_history")).get("median"), unit="倍",
         source="valuation_history.pe_ttm", origin="base", quality="base")
    _add(out, "peer_pe", d.get("peer_pe_median"), unit="倍", source="peer_data", origin="derived",
         quality="derived")
    _add(out, "segments", facts.get("segments"), source="segments", origin="base", quality="base")
    _add(out, "segment_count", d.get("segment_count"), unit="个", source="segments", origin="derived",
         quality="derived")
    _add(out, "segment_gross_margin_spread", d.get("segment_gross_margin_spread"), unit="pp",
         source="segments", origin="derived", quality="derived")
    _add(out, "segment_profit_available", d.get("segment_profit_available"), source="segments",
         origin="derived", quality="derived")
    _add(out, "highlight.describe", _d(facts.get("highlight")).get("describe"), source="highlight",
         origin="base", quality="base")
    _add(out, "forecast", facts.get("forecast"), source="forecast", origin="base", quality="base")

    # 证据 op.*
    ev_best = _best_evidence(evidence)
    for fld, it in ev_best.items():
        val = getattr(it, "value_num", None)
        if val is None:
            val = getattr(it, "value", None)
        if val is None:
            continue
        q = str(getattr(it, "quality", "unknown") or "unknown")
        _add(out, fld, val,
             unit=str(getattr(it, "unit_canonical", "") or getattr(it, "unit", "") or ""),
             period=str(getattr(it, "period", "") or ""),
             source=str(getattr(it, "source_title", "") or "research"),
             origin="evidence", quality=q,
             evidence_id=str(getattr(it, "evidence_id", "") or ""),
             formula=str(getattr(it, "formula", "") or ""),
             raw=str(getattr(it, "raw_quote", "") or "")[:200])
    return out


def missing_required(inputs: dict[str, InputValue], required_fields: Iterable[str]) -> list[str]:
    """返回尚未解析（无值）的必需字段；不把低质量证据当缺失（由 recipe 分级处理）。"""
    miss = []
    for f in required_fields or []:
        iv = inputs.get(str(f))
        if iv is None or iv.value is None:
            miss.append(str(f))
    return miss


def evidence_used(inputs: dict[str, InputValue]) -> list[dict]:
    """输出用 evidenceUsed（包含 base/derived/evidence 的来源与是否用于 caps）。"""
    return [iv.to_dict() for iv in inputs.values() if iv.origin == "evidence"]
