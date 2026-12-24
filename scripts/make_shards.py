#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""固定池 → GitHub Actions matrix 分片清单

用法:
  python scripts/make_shards.py --size 180            # 输出 matrix JSON（stdout）
  python scripts/make_shards.py --size 180 --codes 600519,002307
  python scripts/make_shards.py --size 180 --print-codes
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POOL = ROOT / "data" / "seed" / "pool_week.json"


def load_pool(pool_path: Path = POOL) -> list[str]:
    d = json.loads(pool_path.read_text(encoding="utf-8"))
    if isinstance(d, list):
        return [str(x.get("code") if isinstance(x, dict) else x).zfill(6) for x in d]
    stocks = d.get("stocks") or []
    return [str(x.get("code")).zfill(6) for x in stocks if isinstance(x, dict) and x.get("code")]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", default=str(POOL))
    ap.add_argument("--codes", default="", help="逗号分隔的指定代码（覆盖池）")
    ap.add_argument("--codes-file", default="", help="从文件读取指定代码（每行/逗号分隔）")
    ap.add_argument("--size", type=int, default=180)
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 只（调试用）")
    ap.add_argument("--print-codes", action="store_true")
    args = ap.parse_args()

    raw_codes = args.codes.strip()
    if args.codes_file.strip():
        cf = Path(args.codes_file)
        raw_codes = cf.read_text(encoding="utf-8").strip() if cf.exists() else ""
    if raw_codes:
        codes = [c.zfill(6) for c in re.split(r"[，,\s]+", raw_codes) if c.strip()]
    else:
        codes = load_pool(Path(args.pool))
    codes = list(dict.fromkeys(codes))
    if args.limit and args.limit > 0:
        codes = codes[: args.limit]

    size = max(1, args.size)
    shards = [codes[i:i + size] for i in range(0, len(codes), size)]

    if args.print_codes:
        print(",".join(codes))
        return 0

    matrix = {"include": [
        {"shard": i, "count": len(c), "codes": ",".join(c)}
        for i, c in enumerate(shards)
    ]}
    print(json.dumps(matrix, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
