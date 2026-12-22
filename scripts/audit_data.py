#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落盘数据体检（云端版）：S1~S6

用法: python scripts/audit_data.py [--out output/audit_report.json] [--fail-on-issue]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _data_dir() -> Path:
    env = os.environ.get("GUZHI_OUTPUT_DIR", "").strip()
    base = Path(env) if env else ROOT / "output"
    return base / "data"


def _parse(text: str) -> dict:
    i = text.index("] = ") + len("] = ")
    return json.loads(text[i:text.rfind(";")])


def audit_one(o: dict) -> list:
    issues = []
    sn = o.get("snapshot") or {}
    fr = o.get("fairRange") or {}
    lv = o.get("levels") or {}
    sc = o.get("scenarios") or {}
    sh = o.get("shares")

    p = sn.get("price")
    if p is None or (isinstance(p, (int, float)) and p <= 0):
        issues.append("S1")

    lo, hi = fr.get("low"), fr.get("high")
    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > 0 and hi > 0:
        if hi / lo > 40 or not (0.01 <= lo < 20000):
            issues.append("S2")
        else:
            bear = sc.get("bearCap")
            if isinstance(sh, (int, float)) and sh > 0 and isinstance(bear, (int, float)) and bear > 0:
                if abs(bear / sh - lo) / max(lo, 0.01) > 0.15:
                    issues.append("S2")

    ks = ("fairLow", "buyZone", "watchLine", "midPoint", "fairHigh")
    if all(isinstance(lv.get(k), (int, float)) for k in ks):
        if not all(lv[ks[i]] <= lv[ks[i + 1]] for i in range(4)):
            issues.append("S3")
    else:
        issues.append("S3")

    rows = sc.get("main")
    if isinstance(rows, list):
        segs = [r for r in rows if isinstance(r, dict) and r.get("total") is not True]
        tot = next((r for r in rows if isinstance(r, dict) and r.get("total") is True), None)
        if segs and tot:
            for k in ("bear", "base", "bull"):
                ss = sum(r.get(k, 0) for r in segs if isinstance(r.get(k), (int, float)))
                tv = tot.get(k)
                if isinstance(tv, (int, float)) and ss and abs(ss - tv) > max(abs(ss) * 0.10, 1):
                    issues.append("S4")
                    break

    if len(o.get("traps") or []) < 3:
        issues.append("S5")
    if len(o.get("triggers") or []) < 3:
        issues.append("S5")
    _peer_names = [str(x).replace(" ", "") for x in
                   ((o.get("peers") or {}).get("names") or [])]
    if len(_peer_names) < 2:
        issues.append("S5")
    else:
        try:
            from valuation_expert.industry_peers import load_map
            _m = load_map()
            _my = (_m.get(str(o.get("code") or "")) or {}).get("industry")
            if _my:
                _n2i = {}
                for _c, _v in _m.items():
                    _n = str(_v.get("name") or "").replace(" ", "")
                    if _n and (_n not in _n2i or (_v.get("mcap") or 0) > (_n2i[_n][1] or 0)):
                        _n2i[_n] = (_c, _v.get("mcap") or 0, _v.get("industry"))
                _pinds = [_n2i[n][2] for n in _peer_names if n in _n2i]
                if _pinds and all(x != _my for x in _pinds):
                    issues.append("S6")
        except Exception:
            pass
    return issues


def run_audit(out_path: Path | None = None) -> dict:
    data_dir = _data_dir()
    files = sorted(data_dir.glob("[0-9]" * 6 + ".js")) if data_dir.exists() else []
    report = {"total": len(files), "hard": {}, "soft": {}, "details": {}}
    for f in files:
        try:
            o = _parse(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        iss = audit_one(o)
        if not iss:
            continue
        report["details"][f.stem] = iss
        for x in iss:
            bucket = "soft" if x == "S5" else "hard"
            report[bucket].setdefault(x, []).append(f.stem)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--fail-on-issue", action="store_true")
    args = ap.parse_args()
    out = Path(args.out) if args.out else (ROOT / "output" / "audit_report.json")
    if not out.is_absolute():
        out = ROOT / out
    r = run_audit(out)
    hard_total = sum(len(v) for v in r["hard"].values())
    print(f"体检 {r['total']} 只，硬问题 {hard_total} 只: "
          + ", ".join(f"{k}={len(v)}" for k, v in sorted(r["hard"].items())))
    if r["soft"]:
        print("提示项: " + ", ".join(f"{k}={len(v)}" for k, v in sorted(r["soft"].items())))
    print(f"报告: {out}")
    if args.fail_on_issue and hard_total:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
