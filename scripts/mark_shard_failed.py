#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""shard 预检失败时写一条失败 run 记录，供 finalize 把整个 shard 加入重试队列"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", required=True)
    ap.add_argument("--label", default="shard")
    ap.add_argument("--reason", default="shard 预检失败（LLM 最小请求不可达）")
    args = ap.parse_args()
    codes = [c for c in re.split(r"[，,\s]+", args.codes.strip()) if re.match(r"^\d{6}$", c)]
    if not codes:
        return 0
    runs = ROOT / "output" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + re.sub(r"[^A-Za-z0-9_-]+", "-", args.label)
    run = {
        "runId": run_id,
        "parentRunId": None,
        "targetCodes": codes,
        "outputDir": str(ROOT / "output"),
        "status": "failed",
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "completedCodes": [],
        "failedCodes": codes,
        "notes": [args.reason],
        "waveAgents": [],
    }
    (runs / f"{run_id}.json").write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[mark] 写入预检失败 run 记录: {run_id}（{len(codes)} 只）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
