#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日 diff：池内缺估 / 产出损坏或缺失 / 重试队列 / 过期数据 → 待重估清单

用法:
  python scripts/daily_diff.py [--out output/diff_codes.txt] [--json]
      [--stale-days 35] [--live-base URL]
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
from scripts.site_state import backfill_from_live, fetch_live_manifest, valid_stock_js  # noqa: E402

_CODE_RE = re.compile(r"^\d{6}$")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--stale-days", type=int, default=35,
                    help=">0 时把 dataTimestamp 早于 N 天或无法解析的也纳入；0=不检查")
    ap.add_argument("--extra-codes", default="",
                    help="附加代码文件（如 detect_changes.py 产出的基本面变化清单）")
    ap.add_argument("--live-base", default=os.environ.get("GUZHI_LIVE_BASE", "").strip())
    args = ap.parse_args()

    pool = load_pool()
    pool_set = set(pool)
    out_dir = Path(os.environ.get("GUZHI_OUTPUT_DIR", "").strip() or ROOT / "output")
    data_dir = out_dir / "data"

    # Actions cache 可能丢失/分叉：先把线上已有产物回填到本地，避免把全池误判成缺估。
    live_info = ""
    if args.live_base:
        try:
            live_codes = fetch_live_manifest(args.live_base)
            if live_codes:
                ok, failed = backfill_from_live(args.live_base, out_dir, live_codes)
                live_info = f"，线上回填 {ok}（失败 {failed}）"
        except Exception as e:  # noqa: BLE001
            live_info = f"，线上回填跳过({type(e).__name__})"

    have = set()
    corrupt = []
    if data_dir.exists():
        for p in data_dir.glob("[0-9]" * 6 + ".js"):
            if valid_stock_js(p):
                have.add(p.stem)
            else:
                corrupt.append(p.stem)

    missing = [c for c in pool if c not in have]

    retry = []
    retry_file = out_dir / "retry_codes.txt"
    if retry_file.exists():
        retry = [x.strip() for x in retry_file.read_text(encoding="utf-8").splitlines()
                 if _CODE_RE.match(x.strip()) and x.strip() in pool_set]

    stale = []
    if args.stale_days > 0 and data_dir.exists():
        today = date.today()
        for c in pool:
            if c not in have:
                continue
            try:
                raw = (data_dir / f"{c}.js").read_text(encoding="utf-8")
                m = re.search(r'"dataTimestamp"\s*:\s*"(\d{4}-\d{2}-\d{2})"', raw)
                if not m:
                    stale.append(c)
                    continue
                d = date.fromisoformat(m.group(1))
                if (today - d).days > args.stale_days:
                    stale.append(c)
            except Exception:
                stale.append(c)

    changed = []
    if args.extra_codes:
        ep = Path(args.extra_codes)
        if not ep.is_absolute():
            if ep.exists():
                pass
            elif (out_dir / ep).exists():
                ep = out_dir / ep
            else:
                ep = out_dir / ep.name
        if ep.exists():
            changed = [x.strip() for x in ep.read_text(encoding="utf-8").splitlines()
                       if _CODE_RE.match(x.strip()) and x.strip() in pool_set and x.strip() in have]
            changed = list(dict.fromkeys(changed))

    # 去重并保持优先级：重试 + 基本面变化 + 缺估/损坏 + 过期
    codes = list(dict.fromkeys(retry + changed + missing + corrupt + stale))
    result = {"pool": len(pool), "have": len(have), "missing": len(missing),
              "corrupt": len(corrupt), "stale": len(stale), "retry": len(retry),
              "changed": len(changed), "codes": codes}

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"池 {len(pool)}，已产出 {len(have)}{live_info}，缺 {len(missing)}"
              + (f"，损坏 {len(corrupt)}" if corrupt else "")
              + (f"，过期 {len(stale)}" if stale else "")
              + (f"，重试队列 {len(retry)}" if retry else "")
              + (f"，基本面变化 {len(changed)}" if changed else ""))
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
