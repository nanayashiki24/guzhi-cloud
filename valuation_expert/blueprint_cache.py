# -*- coding: utf-8 -*-
"""解构蓝图跨期缓存（blueprint_cache.py）—— 同一财报报告期 + 同一引擎版本复用业务解构骨架。

收益：
1) 同一财报季内日常重估/重试不再重复调用 deconstruct（省 10~18s/只）；
2) 同一报告期解构骨架稳定，减少跨期假设追踪的噪音；
3) 业务量价具体数值仍由 resolve_assumptions 用最新公告/证据与底座回填更新，不缓存陈旧数值。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Optional

_BP_CACHE_VERSION = "v3-stage1"


def _cache_dir(out_dir: Path) -> Path:
    p = Path(out_dir) / "cache" / "blueprint"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _period_key(raw_data: dict) -> str:
    ttm = (raw_data.get("finance") or {}).get("ttm") or {}
    return str(ttm.get("period") or "unknown")


def _file_for(out_dir: Path, code: str, raw_data: dict, topology_hint: str = "") -> Path:
    pk = _period_key(raw_data)
    h = hashlib.sha1(f"{code}|{pk}|{_BP_CACHE_VERSION}|{topology_hint}".encode("utf-8")).hexdigest()[:16]
    return _cache_dir(out_dir) / f"{code}_{h}.json"


def load_cached_blueprint(out_dir: Path, code: str, raw_data: dict, topology_hint: str = "") -> Optional[dict]:
    f = _file_for(out_dir, code, raw_data, topology_hint)
    try:
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            if time.time() - float(d.get("_ts") or 0) < 45 * 86400 and isinstance(d.get("blueprint"), dict):
                return json.loads(json.dumps(d["blueprint"], ensure_ascii=False))
    except Exception:
        return None
    return None


def save_cached_blueprint(out_dir: Path, code: str, raw_data: dict, blueprint: dict, topology_hint: str = "") -> None:
    # 只缓存真实 LLM 解构成功的蓝图（不缓存 fallback 或带降级占位的临时结构）
    if not isinstance(blueprint, dict) or blueprint.get("_fallback_reason") or not blueprint.get("business_units"):
        return
    f = _file_for(out_dir, code, raw_data, topology_hint)
    try:
        clean = json.loads(json.dumps(blueprint, ensure_ascii=False))
        # 只保留结构、变量名/单位/角色/初值区间（下次 resolve 仍会重新用底座/证据覆盖数值）
        f.write_text(json.dumps({"_ts": time.time(), "period": _period_key(raw_data), "blueprint": clean}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
