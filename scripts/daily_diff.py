#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日 diff：池内缺估 / 产出缺失的代码 → 待重估清单

用法:
  python scripts/daily_diff.py [--out output/diff_codes.txt] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.make_shards import load_pool  # noqa: E402

_CODE_RE = re.compile(r"^\d{6}$")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--stale-days", type=int, default=0,
                    help=">0 时把 dataTimestamp 早于 N 天的也纳入")
    args = ap.parse_args()

    pool = load_pool()
    out_dir = Path(os.environ.get("GUZHI_OUTPUT_DIR", "").strip() or ROOT / "output")
    data_dir = out_dir / "data"
    have = {p.stem for p in data_dir.glob("[0-9]" * 6 + ".js")} if data_dir.exists() else set()

    missing = [c for c in pool if c not in have]
    retry = []
    retry_file = out_dir / "retry_codes.txt"
    if retry_file.exists():
        retry = [x.strip() for x in retry_file.read_text(encoding="utf-8").splitlines()
                 if _CODE_RE.match(x.strip())]
    stale = []
    if args.stale_days > 0 and data_dir.exists():
        today = date.today()
        for c in pool:
            if c not in have:
                continue
            try:
                raw = (data_dir / f"{c}.js").read_text(encoding="utf-8")
                m = re.search(r'"dataTimestamp"\s*:\s*"(\d{4}-\d{2}-\d{2})"', raw)
                if m:
                    d = date.fromisoformat(m.group(1))
                    if (today - d).days > args.stale_days:
                        stale.append(c)
            except Exception:
                pass

    codes = list(dict.fromkeys(retry + missing + stale))
    result = {"pool": len(pool), "have": len(have), "missing": len(missing),
              "stale": len(stale), "retry": len(retry), "codes": codes}

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"池 {len(pool)}，已产出 {len(have)}，缺 {len(missing)}"
              + (f"，过期 {len(stale)}" if args.stale_days else "")
              + (f"，重试队列 {len(retry)}" if retry else ""))
        if codes:
            print("待重估: " + ",".join(codes[:30]) + (" ..." if len(codes) > 30 else ""))

    if args.out:
        p = Path(args.out)
        if not p.is_absolute():
            p = out_dir / p
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(codes) + ("\n" if codes else ""), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
