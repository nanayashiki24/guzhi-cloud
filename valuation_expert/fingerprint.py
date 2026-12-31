# -*- coding: utf-8 -*-
"""估值底座数据指纹：用于每日检测基本面数据是否变化，决定是否需要重估。

设计目标：
- 只纳入会影响估值结论的“慢变量”：最近财务报告期/主要指标、业绩预告、分红
  方案、公司简况/行业；不纳入实时行情、估值历史、宏观利率等高频数据。
- 确定性、可复现：对相同底座数据重复计算结果一致，便于与落盘 dataFingerprint 比对。
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

_FP_VERSION = "fp2-case-first-2026-12-31"


def _num(v: Any):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    # 数据源字段本身多保留 2~4 位小数；统一 4 位避免微小表示误差导致误判
    return round(f, 4)


def _str(v: Any) -> str:
    return " ".join(str(v or "").split())[:500]


def _normalize_income(rows: list) -> list[dict]:
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        out.append({
            "period": _str(r.get("period")),
            "revenue": _num(r.get("revenue")),
            "net_profit": _num(r.get("net_profit")),
            "deduct_profit": _num(r.get("deduct_profit")),
            "gross_margin": _num(r.get("gross_margin")),
            "eps": _num(r.get("eps")),
            "roe": _num(r.get("roe")),
            "net_profit_yoy": _num(r.get("net_profit_yoy")),
            "revenue_yoy": _num(r.get("revenue_yoy")),
        })
    out.sort(key=lambda x: x.get("period") or "", reverse=True)
    return out[:4]


def _normalize_forecast(rows: list) -> list[dict]:
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        out.append({
            "notice_date": _str(r.get("notice_date")),
            "report_date": _str(r.get("report_date")),
            "type": _str(r.get("type")),
            "finance": _str(r.get("finance")),
            "amount_lower": _num(r.get("amount_lower")),
            "amount_upper": _num(r.get("amount_upper")),
            "yoy_lower": _num(r.get("yoy_lower")),
            "yoy_upper": _num(r.get("yoy_upper")),
            "content": _str(r.get("content")),
        })
    out.sort(key=lambda x: (x.get("notice_date") or "", x.get("report_date") or "",
                            x.get("finance") or ""), reverse=True)
    return out[:8]


def _normalize_dividend(rows: list) -> list[dict]:
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        out.append({
            "date": _str(r.get("date")),
            "cash_div_per_10": _num(r.get("cash_div_per_10")),
            "stock_div_per_10": _num(r.get("stock_div_per_10")),
            "progress": _str(r.get("progress")),
            "ex_date": _str(r.get("ex_date")),
            "plan": _str(r.get("plan")),
        })
    out.sort(key=lambda x: (x.get("date") or "", x.get("ex_date") or "",
                            x.get("plan") or ""), reverse=True)
    return out[:6]


def _normalize_profile(p: dict) -> dict:
    p = p if isinstance(p, dict) else {}
    sectors = p.get("sectors") if isinstance(p.get("sectors"), list) else []
    return {
        "industry": _str(p.get("industry")),
        "industry_csrc": _str(p.get("industry_csrc")),
        "listing_date": _str(p.get("listing_date")),
        "sectors": sorted(_str(x) for x in sectors if str(x or "").strip()),
        "main_business": _str(p.get("main_business")),
    }


def build_fingerprint_payload(raw_data: dict) -> dict:
    data = raw_data if isinstance(raw_data, dict) else {}
    fin = data.get("finance") if isinstance(data.get("finance"), dict) else {}
    return {
        "v": _FP_VERSION,
        "income": _normalize_income(fin.get("income") or []),
        "forecast": _normalize_forecast(data.get("forecast") or []),
        "dividend": _normalize_dividend(data.get("dividend") or []),
        "profile": _normalize_profile(data.get("profile") or {}),
    }


def compute_data_fingerprint(raw_data: dict) -> str:
    """返回 16 位十六进制数据指纹；核心财务数据为空时返回空串。"""
    try:
        payload = build_fingerprint_payload(raw_data)
        if not payload.get("income"):
            return ""
        s = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        return ""
