# -*- coding: utf-8 -*-
"""实时行情：主行情接口优先，备用行情接口兜底（无鉴权）

端点地址由 endpoints 配置注入（本地 config.local.yaml / CI Secret）。
"""
from __future__ import annotations

import logging
import time

from .common import make_session, safe_float
from ..endpoints import require

logger = logging.getLogger(__name__)


class QuoteClient:
    """腾讯行情解析（字段映射见下方注释，实测确认）"""

    def __init__(self, timeout: float = 15):
        self.timeout = timeout
        self.session = make_session(timeout)

    def fetch_quote(self, code: str, market: str, symbol: str) -> dict:
        for attempt in range(2):
            try:
                r = self._primary(symbol)
                if r and r.get("price"):
                    return r
            except Exception as e:  # noqa: BLE001
                logger.debug(f"主行情失败 {code} (try {attempt+1}): {type(e).__name__}")
            time.sleep(0.2 * (attempt + 1))
        try:
            r = self._backup(code, market)
            if r and r.get("price"):
                return r
        except Exception as e:  # noqa: BLE001
            logger.debug(f"备用行情失败 {code}: {type(e).__name__}")
        logger.warning(f"行情获取失败 {code}")
        return {}

    def _primary(self, symbol: str) -> dict:
        """主行情接口字段映射（实际调试确认）：
        [1]=名称 [3]=现价 [4]=昨收 [31]=涨跌 [32]=涨跌幅%
        [33]=今高 [34]=今低 [38]=换手率% [39]=PE(TTM)
        [44]=流通市值(亿) [45]=总市值(亿) [46]=PB
        [57]=成交额(万) [67]=52周高 [68]=52周低
        [72]=流通股本(股) [73]=总股本(股)
        """
        base = str(require("quote_primary_host")).rstrip("/")
        url = f"{base}/q={symbol}"
        resp = self.session.get(url, timeout=self.timeout)
        resp.encoding = "gbk"
        text = resp.text
        parts = text.split("~")
        if len(parts) < 50:
            return {}
        price = safe_float(parts[3])
        if not price or price <= 0:
            return {}
        pe_ttm = safe_float(parts[39]) if len(parts) > 39 else None
        pb = safe_float(parts[46]) if len(parts) > 46 else None
        total_mcap = safe_float(parts[45]) if len(parts) > 45 else None
        total_shares_raw = safe_float(parts[73]) if len(parts) > 73 else None
        float_shares_raw = safe_float(parts[72]) if len(parts) > 72 else None
        high52 = safe_float(parts[67]) if len(parts) > 67 else None
        low52 = safe_float(parts[68]) if len(parts) > 68 else None
        change_pct = safe_float(parts[32]) if len(parts) > 32 else None
        eps = price / pe_ttm if (pe_ttm and pe_ttm > 0 and price) else None
        bps = price / pb if (pb and pb > 0 and price) else None
        name = parts[1].strip().strip('"') if len(parts) > 1 else ""
        return {
            "price": price, "name": name,
            "market_cap": total_mcap,
            "total_shares": total_shares_raw / 1e8 if total_shares_raw else None,
            "float_shares": float_shares_raw / 1e8 if float_shares_raw else None,
            "pe_ttm": pe_ttm, "pb": pb, "eps": eps, "bps": bps,
            "high52": high52, "low52": low52, "change_pct": change_pct,
            "source": "primary",
        }

    def _backup(self, code: str, market: str) -> dict:
        mkt = "1" if market == "sh" else "0"
        url = require("quote_backup_url")
        params = {
            "secid": f"{mkt}.{code}",
            "fields": "f43,f44,f45,f46,f57,f58,f60,f84,f85,f116,f162,f167,f170",
            "fltt": "2",
        }
        resp = self.session.get(url, params=params, timeout=self.timeout)
        d = (resp.json() or {}).get("data") or {}
        price = safe_float(d.get("f43"))
        if not price or price <= 0:
            return {}
        total_shares = safe_float(d.get("f84"))
        float_shares = safe_float(d.get("f85"))
        market_cap = safe_float(d.get("f116"))
        return {
            "price": price,
            "name": d.get("f58", ""),
            "market_cap": market_cap / 1e8 if market_cap else None,
            "total_shares": total_shares / 1e8 if total_shares else None,
            "float_shares": float_shares / 1e8 if float_shares else None,
            "pe_ttm": safe_float(d.get("f162")),
            "pb": safe_float(d.get("f167")),
            "high52": safe_float(d.get("f44")),
            "low52": safe_float(d.get("f45")),
            "change_pct": safe_float(d.get("f170")),
            "source": "backup",
        }
