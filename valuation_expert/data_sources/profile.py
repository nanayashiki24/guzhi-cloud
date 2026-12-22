# -*- coding: utf-8 -*-
"""公司简况：公开公司资料接口（无鉴权）+ 本地 industry_map（L1）"""
from __future__ import annotations

import logging

from .common import get_json, make_session
from ..endpoints import require

logger = logging.getLogger(__name__)



def _prefix(code: str, market: str) -> str:
    return ("SH" if market == "sh" else ("BJ" if market == "bj" else "SZ")) + code


def fetch_profile(code: str, market: str, session=None) -> dict:
    """返回 {name, industry, main_business, listing_date, sectors}"""
    out: dict = {}
    s = session or make_session()

    # 1) 行业：优先用本地 tdxhy 行业映射（与同业选择同一口径）
    try:
        from ..industry_peers import load_map
        _m = load_map()
        v = _m.get(code) or {}
        if v.get("industry"):
            out["industry"] = v["industry"]
    except Exception as e:  # noqa: BLE001
        logger.debug(f"industry_map 读取失败 {code}: {e}")

    # 2) 东财 F10 公司简介
    try:
        d = get_json(s, require("profile_survey_url"), params={"code": _prefix(code, market)})
        if d:
            jb = (d.get("jbzl") or [{}])[0]
            fx = (d.get("fxxg") or [{}])[0]
            if jb.get("SECURITY_NAME_ABBR"):
                out["name"] = str(jb["SECURITY_NAME_ABBR"]).strip()
            mb = str(jb.get("ORG_PROFILE") or "").strip() or str(jb.get("BUSINESS_SCOPE") or "").strip()
            if mb:
                out["main_business"] = mb[:900]
            if fx.get("LISTING_DATE"):
                out["listing_date"] = str(fx["LISTING_DATE"])[:10]
            em = str(jb.get("EM2016") or "").strip()
            if em:
                out["sectors"] = [x.strip() for x in em.split("-") if x.strip()]
                if not out.get("industry"):
                    out["industry"] = out["sectors"][0]
            if jb.get("INDUSTRYCSRC1"):
                out["industry_csrc"] = str(jb["INDUSTRYCSRC1"]).strip()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"东财 CompanySurvey 失败 {code}: {e}")

    return out
