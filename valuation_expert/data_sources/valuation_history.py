# -*- coding: utf-8 -*-
"""历史估值分位与宏观利率数据（复用现有公开财务数据接口，无鉴权）

- `RPT_VALUEANALYSIS_DET`：个股日频历史估值（PE_TTM / PB_MRQ / PS_TTM 等），
  可用于计算当前估值在历史区间中的分位；东方财富公开接口一般可回溯至 2018 年
  （约 9 年；上市较晚的股票从上市日开始）。
- `RPTA_WEB_TREASURYYIELD`：中国国债收益率曲线，其中 `EMM00166466` 为中国
  10 年期国债收益率（已用历史日期对照验证）。

两个数据源都复用 endpoints.finance_api_url，不新增私有端点地址。
"""
from __future__ import annotations

import math
import statistics
import threading
import time
from typing import Optional

from .common import get_json, make_session
from ..endpoints import require

_BOND_LOCK = threading.Lock()
_BOND_CACHE: dict = {"ts": 0.0, "value": {}}
_BOND_TTL_S = 12 * 3600


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _stats(values: list[float], current: Optional[float]) -> dict:
    vals = sorted(v for v in values if isinstance(v, (int, float)) and math.isfinite(v) and v > 0)
    if not vals:
        return {}
    def at(q: float) -> float:
        idx = int(round((len(vals) - 1) * q))
        return round(vals[max(0, min(idx, len(vals) - 1))], 2)
    cur = current if (isinstance(current, (int, float)) and math.isfinite(current) and current > 0) else None
    pct = round(100.0 * sum(1 for v in vals if v <= cur) / len(vals), 1) if cur is not None else None
    return {
        "current": round(cur, 2) if cur is not None else None,
        "median": round(statistics.median(vals), 2),
        "p10": at(0.10), "p90": at(0.90),
        "min": round(vals[0], 2), "max": round(vals[-1], 2),
        "percentile": pct,
    }


def fetch_valuation_history(code: str, market: str = "", session=None) -> dict:
    """返回个股历史估值分位摘要；失败返回 {}。"""
    s = session or make_session()
    params = {
        "reportName": "RPT_VALUEANALYSIS_DET",
        "columns": "SECURITY_CODE,TRADE_DATE,PE_TTM,PB_MRQ,PS_TTM,CLOSE_PRICE",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageSize": 2500,
        "pageNumber": 1,
        "sortColumns": "TRADE_DATE",
        "sortTypes": "-1",
    }
    try:
        d = get_json(s, require("finance_api_url"), params=params)
    except Exception:
        return {}
    rows = ((d or {}).get("result") or {}).get("data") or []
    if not isinstance(rows, list) or not rows:
        return {}
    rows = [r for r in rows if isinstance(r, dict) and r.get("TRADE_DATE")]
    if not rows:
        return {}
    rows.sort(key=lambda r: str(r.get("TRADE_DATE")))
    pes = [_num(r.get("PE_TTM")) for r in rows]
    pbs = [_num(r.get("PB_MRQ")) for r in rows]
    pss = [_num(r.get("PS_TTM")) for r in rows]
    latest = rows[-1]
    start_date = str(rows[0].get("TRADE_DATE") or "")[:10]
    end_date = str(latest.get("TRADE_DATE") or "")[:10]
    span_days = None
    try:
        from datetime import date
        span_days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
    except ValueError:
        span_days = None
    short_history = len(rows) < 250 or (span_days is not None and span_days < 365)
    out = {
        "source": "public_valuation_history",
        "period_start": start_date,
        "period_end": end_date,
        "trading_days": len(rows),
        "span_days": span_days,
        "short_history": short_history,
        "note": ("上市/数据样本不足 1 年，历史分位仅反映上市以来短样本，"
                 "不能作为长期估值中枢或周期高低位依据") if short_history else "",
        "pe_ttm": _stats([x for x in pes if x is not None], _num(latest.get("PE_TTM"))),
        "pb_mrq": _stats([x for x in pbs if x is not None], _num(latest.get("PB_MRQ"))),
        "ps_ttm": _stats([x for x in pss if x is not None], _num(latest.get("PS_TTM"))),
    }
    return out if out.get("pe_ttm") or out.get("pb_mrq") else {}


def fetch_bond_yield(session=None, force: bool = False) -> dict:
    """返回中国 10 年期国债收益率（12 小时进程内缓存）。"""
    now = time.time()
    if not force:
        with _BOND_LOCK:
            if _BOND_CACHE["value"] and (now - _BOND_CACHE["ts"]) < _BOND_TTL_S:
                return dict(_BOND_CACHE["value"])
    s = session or make_session()
    params = {
        "reportName": "RPTA_WEB_TREASURYYIELD",
        "columns": "SOLAR_DATE,EMM00166466",
        "pageSize": 3,
        "pageNumber": 1,
        "sortColumns": "SOLAR_DATE",
        "sortTypes": "-1",
    }
    try:
        d = get_json(s, require("finance_api_url"), params=params)
    except Exception:
        return {}
    rows = ((d or {}).get("result") or {}).get("data") or []
    for r in rows:
        if not isinstance(r, dict):
            continue
        v = _num(r.get("EMM00166466"))
        if v is not None and v > 0:
            val = {"yield_10y": round(v, 4),
                   "date": str(r.get("SOLAR_DATE") or "")[:10],
                   "source": "public_macro"}
            with _BOND_LOCK:
                _BOND_CACHE["ts"] = now
                _BOND_CACHE["value"] = val
            return dict(val)
    return {}
