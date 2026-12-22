# -*- coding: utf-8 -*-
"""数据源公共工具：直连 session / JSON 取数 / 安全数值"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

import requests

logger = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


def make_session(timeout: int = 15) -> requests.Session:
    s = requests.Session()
    # 容器/CI 上环境变量代理会导致行情接口超时 → 强制直连
    s.trust_env = False
    s.headers.update({"User-Agent": UA})
    s._default_timeout = timeout
    return s


def get_json(session: requests.Session, url: str, *, params: dict | None = None,
             headers: dict | None = None, timeout: Optional[float] = None,
             retries: int = 2) -> Optional[dict]:
    """GET JSON，带简单重试；失败返回 None（不抛）"""
    to = timeout or getattr(session, "_default_timeout", 15)
    last = None
    for i in range(retries + 1):
        try:
            r = session.get(url, params=params, headers=headers, timeout=to)
            r.encoding = "utf-8"
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
            else:
                return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.5 * (i + 1))
    logger.debug(f"get_json 失败 {url[:80]}: {last}")
    return None


def safe_float(v, default=None):
    try:
        f = float(v)
        if f != f:
            return default
        return f
    except (TypeError, ValueError):
        return default
