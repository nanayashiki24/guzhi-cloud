# -*- coding: utf-8 -*-
"""分红历史：公开分红数据接口 RPT_SHAREBONUS_DET（无鉴权）

实测字段（600519）：
  REPORT_DATE 报告期 / EX_DIVIDEND_DATE 除权除息日 / PLAN_NOTICE_DATE 公告日
  PRETAX_BONUS_RMB 每10股派息(税前,元) / ASSIGN_PROGRESS 进度
  IMPL_PLAN_PROFILE 方案文本 / BONUS_RATIO 送股 / IT_RATIO 转增 / DIVIDENT_RATIO 股息率
"""
from __future__ import annotations

import logging

from .common import get_json, make_session, safe_float
from ..endpoints import require

logger = logging.getLogger(__name__)



def fetch_dividend(code: str, limit: int = 10, session=None) -> list[dict]:
    """返回 [{date, cash_div_per_10, stock_div_per_10, progress, ex_date, plan}]"""
    s = session or make_session()
    params = {
        "reportName": "RPT_SHAREBONUS_DET",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")',
        "pageSize": max(limit + 6, 16),
        "pageNumber": 1,
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
    }
    d = get_json(s, require("dividend_api_url"), params=params)
    rows = ((d or {}).get("result") or {}).get("data") or []
    out = []
    for r in rows:
        cash = safe_float(r.get("PRETAX_BONUS_RMB"))
        prog = str(r.get("ASSIGN_PROGRESS") or "").strip()
        plan = str(r.get("IMPL_PLAN_PROFILE") or "").strip()
        # 只保留有实际分红方案的行（排除"预披露/不分配"之类空行）
        if cash is None and not plan:
            continue
        if prog in ("预披露", "董事会预案") and cash is None:
            continue
        ex = str(r.get("EX_DIVIDEND_DATE") or "")[:10]
        out.append({
            "date": str(r.get("REPORT_DATE") or r.get("PLAN_NOTICE_DATE") or "")[:10],
            "cash_div_per_10": cash,
            "stock_div_per_10": (safe_float(r.get("BONUS_RATIO"), 0) or 0)
                                + (safe_float(r.get("IT_RATIO"), 0) or 0),
            "progress": prog,
            "ex_date": ex,
            "plan": plan,
            "source": "public_dividend",
        })
        if len(out) >= limit:
            break
    return out
