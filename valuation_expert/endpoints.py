# -*- coding: utf-8 -*-
"""数据源端点配置（不在仓库中保存任何地址常量）

优先读取环境变量 `GUZHI_ENDPOINTS_JSON`（GitHub Actions Secret，JSON 字符串），
否则读取本地 `config.local.yaml` 的 `endpoints:` 段（已 gitignore）。

需要的键：
  quote_primary_host / live_quote_secondary_base / quote_backup_url /
  finance_api_url / dividend_api_url / profile_survey_url /
  f9_host / tdx_hosts(list) / pool_url
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent
_cache: dict | None = None


def _load() -> dict:
    global _cache
    if _cache is not None:
        return _cache
    data: dict = {}
    raw = os.environ.get("GUZHI_ENDPOINTS_JSON", "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                data = obj
        except Exception as e:  # noqa: BLE001
            logger.warning("GUZHI_ENDPOINTS_JSON 解析失败: %s", type(e).__name__)
    if not data:
        local = _ROOT / "config.local.yaml"
        if local.exists():
            try:
                y = yaml.safe_load(local.read_text(encoding="utf-8")) or {}
                ep = y.get("endpoints")
                if isinstance(ep, dict):
                    data = ep
            except Exception as e:  # noqa: BLE001
                logger.warning("config.local.yaml endpoints 读取失败: %s", type(e).__name__)
    _cache = data
    return data


def reset_cache() -> None:
    global _cache
    _cache = None


def get(key: str, default: Any = None) -> Any:
    return _load().get(key, default)


def require(key: str) -> Any:
    v = _load().get(key)
    if v in (None, "", []):
        raise RuntimeError(
            f"缺少数据源端点配置 `{key}`："
            "CI 请在仓库 Secrets 配置 GUZHI_ENDPOINTS_JSON，本地请在 config.local.yaml 的 endpoints 段配置"
        )
    return v
