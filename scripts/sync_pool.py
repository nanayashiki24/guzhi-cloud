#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步固定池：从参考项目的固定池 JSON 拉取股票代码并更新 data/seed/pool_week.json

端点地址只通过 endpoints 配置（本地 config.local.yaml / CI Secret
GUZHI_ENDPOINTS_JSON 的 pool_url）读取，仓库中不保存地址。

用法:
  python scripts/sync_pool.py [--out data/seed/pool_week.json] [--lenient] [--min-count 200]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("sync_pool")

_CODE_RE = re.compile(r"^\d{6}$")
DEFAULT_OUT = ROOT / "data" / "seed" / "pool_week.json"


def _load_existing(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _normalize(raw: dict) -> tuple[list[dict], dict]:
    """从 pool_codes.v1 提取 [{code,name}] 及元信息"""
    meta = {k: raw.get(k) for k in ("schema", "trade_date", "pool_generated_at",
                                    "asset_policy", "generated_at") if k in raw}
    by_name: dict[str, str] = {}
    for s in raw.get("stocks") or []:
        if isinstance(s, dict) and _CODE_RE.match(str(s.get("code") or "")):
            by_name[str(s["code"])] = str(s.get("name") or "").strip()
    codes = []
    seen = set()
    for c in (raw.get("codes") or []):
        c = str(c).strip()
        if _CODE_RE.match(c) and c not in seen:
            seen.add(c)
            codes.append(c)
    # 有些版本只有 stocks 没有 codes
    if not codes:
        for c in by_name:
            if c not in seen:
                seen.add(c)
                codes.append(c)
    codes.sort()
    stocks = [{"code": c, "name": by_name.get(c, "")} for c in codes]
    return stocks, meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--lenient", action="store_true",
                    help="抓取/校验失败时保留旧池并返回 0（daily/revalue 用）")
    ap.add_argument("--min-count", type=int, default=200)
    ap.add_argument("--max-shrink-ratio", type=float, default=0.05,
                    help="允许相对旧池缩量的最大比例（默认 5%%；超过视为上游异常）")
    args = ap.parse_args()
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path

    try:
        from valuation_expert import endpoints
        from valuation_expert.redact import redact_text
        import requests

        url = endpoints.require("pool_url")
        s = requests.Session()
        s.trust_env = False
        s.headers.update({"User-Agent": "guzhi-pool-sync/1.0"})
        last_err = None
        raw = None
        for attempt in range(3):
            try:
                r = s.get(url, timeout=30)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                raw = r.json()
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < 2:
                    import time
                    time.sleep(3 * (attempt + 1))
        if raw is None:
            raise RuntimeError(f"固定池接口获取失败: {type(last_err).__name__}")
        if not isinstance(raw, dict):
            raise RuntimeError("固定池 JSON 顶层不是对象")
        stocks, meta = _normalize(raw)
        if len(stocks) < args.min_count:
            raise RuntimeError(f"固定池数量异常: {len(stocks)} < {args.min_count}")

        old = _load_existing(out_path)
        old_meta = {s0.get("code"): s0 for s0 in (old.get("stocks") or [])
                    if isinstance(s0, dict) and s0.get("code")}
        old_codes_pre = set(old_meta.keys())
        if old_codes_pre and len(stocks) < len(old_codes_pre) * (1.0 - max(0.0, args.max_shrink_ratio)):
            raise RuntimeError(
                f"固定池缩量异常: {len(stocks)} < 旧池 {len(old_codes_pre)} × "
                f"{1 - max(0.0, args.max_shrink_ratio):.2f}（拒绝覆盖，防上游截断）")
        old_td = str(old.get("trade_date") or "")
        new_td = str(meta.get("trade_date") or "")
        if old_td and new_td and new_td < old_td:
            raise RuntimeError(f"固定池 trade_date 回退: {new_td} < {old_td}")
        merged = []
        for st in stocks:
            prev = old_meta.get(st["code"]) or {}
            item = {"code": st["code"]}
            name = st.get("name") or prev.get("name") or ""
            if name:
                item["name"] = name
            for k in ("market_cap_yi", "safety_score"):
                if k in prev:
                    item[k] = prev[k]
            merged.append(item)

        payload = {
            "generated_at": meta.get("generated_at") or meta.get("pool_generated_at") or "",
            "source": "reference_pool",
            "schema": meta.get("schema") or "pool_codes.v1",
            "trade_date": meta.get("trade_date") or "",
            "pool_generated_at": meta.get("pool_generated_at") or "",
            "asset_policy": meta.get("asset_policy") or "",
            "count": len(merged),
            "stocks": merged,
        }
        old_codes = sorted(str(x) for x in (old.get("codes") or [])) if old.get("codes") else sorted(old_meta)
        new_codes = [x["code"] for x in merged]
        meta_keys = ("trade_date", "pool_generated_at", "asset_policy", "generated_at", "schema")
        changed = ((old_codes != new_codes) or (old.get("source") != payload["source"])
                   or any(str(old.get(k) or "") != str(payload.get(k) or "") for k in meta_keys))
        if changed:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(out_path)
            added = len(set(new_codes) - set(old_codes))
            removed = len(set(old_codes) - set(new_codes))
            logger.info(f"固定池已更新: {len(merged)} 只（新增 {added}，移除 {removed}，"
                        f"trade_date={payload['trade_date']}）")
        else:
            logger.info(f"固定池无变化: {len(merged)} 只（trade_date={payload['trade_date']}）")
        return 0
    except Exception as e:  # noqa: BLE001
        try:
            from valuation_expert.redact import redact_text
            msg = redact_text(type(e).__name__ + ": " + str(e))
        except Exception:
            msg = type(e).__name__
        if args.lenient:
            logger.warning(f"固定池同步失败（保留旧池继续）: {msg[:200]}")
            return 0
        logger.error(f"固定池同步失败: {msg[:200]}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
