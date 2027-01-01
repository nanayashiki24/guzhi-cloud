#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落盘数据体检（云端版）：S1~S6 + 质量指标

S1 行情缺失；S2 区间量级异常；S3 levels 单调链；S4 分部加总；
S5 traps/triggers/peers 不足；S6 同业行业异常；S0 文件不可解析/结构损坏。

额外输出质量指标（不计入硬阻断）：区间宽度分布、分区分布、dataTimestamp
异常、gaps/traps/segments/peers 完整度、模板占位符数量等，便于长期趋势观察。

用法: python scripts/audit_data.py [--out output/audit_report.json] [--fail-on-issue]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_ZONE_ORDER = ["击球区", "偏低区", "偏贵区", "极端定价"]
_PLACEHOLDER_RE = re.compile(r"\{(price|cap|pe|peFwd|pb|divYield|premium)\}")


def _data_dir() -> Path:
    env = os.environ.get("GUZHI_OUTPUT_DIR", "").strip()
    base = Path(env) if env else ROOT / "output"
    return base / "data"


def _parse(text: str) -> dict:
    start = text.find("{", text.find("window.GUZHI["))
    if start < 0:
        raise ValueError("未找到 window.GUZHI 对象")
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(obj, dict):
        raise ValueError("对象不是 dict")
    return obj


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
        if hi / lo > 20 or not (0.01 <= lo < 20000):
            issues.append("S2")
        else:
            bear = sc.get("bearCap")
            if isinstance(sh, (int, float)) and sh > 0 and isinstance(bear, (int, float)) and bear > 0:
                if abs(bear / sh - lo) / max(lo, 0.01) > 0.15:
                    issues.append("S2")

    ks = ("fairLow", "buyZone", "watchLine", "midPoint", "fairHigh")
    _non_actionable = (lv.get("actionable") is False or o.get("actionableBuy") is False)
    if _non_actionable:
        ref_ks = ("fairLow", "watchLine", "midPoint", "fairHigh")
        if all(isinstance(lv.get(k), (int, float)) for k in ref_ks):
            if not all(lv[ref_ks[i]] <= lv[ref_ks[i + 1]] for i in range(3)):
                issues.append("S3")
            # 作者案例口径：reference_only / insufficient_anchor 也允许“参考买价 buyZone”（商汤/牧原案例），需 0<buyZone<=watchLine<=fairHigh
            if lv.get("buyZone") is not None:
                bz_a = lv.get("buyZone")
                if not (isinstance(bz_a, (int, float)) and 0 < bz_a <= lv["watchLine"] + 1e-6 <= lv["fairHigh"] + 1e-6):
                    issues.append("S3")
        else:
            issues.append("S3")
    elif all(isinstance(lv.get(k), (int, float)) for k in ks):
        # 允许买价低于合理下沿：0 < buyZone <= watchLine <= fairHigh 且 0 < fairLow <= fairHigh
        if not (0 < lv["buyZone"] <= lv["watchLine"] + 1e-6 <= lv["fairHigh"] + 1e-6
                and 0 < lv["fairLow"] <= lv["fairHigh"] + 1e-6):
            issues.append("S3")
    else:
        issues.append("S3")

    rows = sc.get("main")
    if isinstance(rows, list):
        segs = [r for r in rows if isinstance(r, dict) and r.get("total") is not True]
        tot = next((r for r in rows if isinstance(r, dict) and r.get("total") is True), None)
        if segs and tot:
            for k in ("bear", "base", "bull"):
                ss = sum((r.get(k) if isinstance(r.get(k), (int, float)) else 0) for r in segs)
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
    self_name = str(o.get("name") or "").replace(" ", "")
    outer_names = [n for n in _peer_names if n and n != self_name]
    if len(outer_names) < 2:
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
                _pinds = [_n2i[n][2] for n in outer_names if n in _n2i]
                if _pinds and all(x != _my for x in _pinds):
                    issues.append("S6")
        except Exception:
            pass
    return issues


def _quality_one(o: dict, issues: list) -> dict:
    sn = o.get("snapshot") or {}
    fr = o.get("fairRange") or {}
    peers = o.get("peers") or {}
    gaps = o.get("gaps") or []
    traps = o.get("traps") or []
    segs = o.get("segments") or []
    lo, hi = fr.get("low"), fr.get("high")
    width = None
    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > 0:
        width = round(hi / lo, 2)
    price = sn.get("price")
    zone = None
    if isinstance(price, (int, float)) and price > 0:
        for z in o.get("zones") or []:
            if not isinstance(z, dict):
                continue
            try:
                mn, mx = float(z.get("min")), float(z.get("max"))
            except (TypeError, ValueError):
                continue
            if price >= mn and (price < mx or z.get("label") == "极端定价"):
                zone = z.get("label")
                break
    ts = str(o.get("dataTimestamp") or "")[:10]
    ts_bad = False
    try:
        td = _dt.date.fromisoformat(ts)
        today = _dt.date.today()
        ts_bad = td > today or (today - td).days > 45
    except ValueError:
        ts_bad = True
    note = str(peers.get("note") or "") if isinstance(peers, dict) else ""
    names = peer_names = peers.get("names") if isinstance(peers, dict) else []
    pes = peers.get("pe") if isinstance(peers, dict) else []
    pbs = peers.get("pb") if isinstance(peers, dict) else []
    p_len_mismatch = False
    if isinstance(names, list) and isinstance(pes, list) and isinstance(pbs, list):
        p_len_mismatch = not (len(names) == len(pes) == len(pbs))
    _vr = o.get("valuationRecipe") if isinstance(o.get("valuationRecipe"), dict) else {}
    # Case-First 状态口径：信息不足不按价格分区；仅参考区间（非买点）的现价低于参考下沿不叫击球区
    _status = o.get("valuationStatus") or _vr.get("status")
    _actionable = o.get("actionableBuy", _vr.get("actionableBuy", True))
    if _status == "insufficient_anchor":
        zone = "信息不足"
    elif zone == "击球区" and _actionable is False:
        zone = "低于参考下沿"
    return {
        "width": width,
        "zone": zone,
        "playbook": o.get("playbook") or _vr.get("playbook"),
        "topology": (o.get("driverTree") or {}).get("topology") if isinstance(o.get("driverTree"), dict) else None,
        "red_flag_count": len((o.get("forensics") or {}).get("redFlags") or []) if isinstance(o.get("forensics"), dict) else 0,
        "valuationStatus": o.get("valuationStatus"),
        "actionableBuy": o.get("actionableBuy", True),
        "ts_bad": ts_bad,
        "timestamp_gap": any(isinstance(g, dict) and "数据日期由系统修正" in str(g.get("item", ""))
                             for g in gaps),
        "placeholder": bool(_PLACEHOLDER_RE.search(json.dumps(o, ensure_ascii=False))),
        "gaps": len(gaps), "traps": len(traps), "segments": len(segs),
        "peers_len_mismatch": p_len_mismatch,
        "peer_note_inconsistent": "不一致" in note,
        "issues": issues,
    }


def _count_by(items: list[dict], key: str) -> dict:
    out: dict = {}
    for q in items:
        k = q.get(key)
        if k:
            out[str(k)] = out.get(str(k), 0) + 1
    return out


def _aggregate_quality(items: list[dict]) -> dict:
    widths = [q["width"] for q in items if isinstance(q.get("width"), (int, float))]
    zones = {z: 0 for z in list(_ZONE_ORDER) + ["低于参考下沿", "信息不足"]}
    for q in items:
        if q.get("zone") in zones:
            zones[q["zone"]] += 1
        elif q.get("zone"):
            zones[q["zone"]] = zones.get(q["zone"], 0) + 1
    status_dist: dict = {}
    for q in items:
        k = str(q.get("valuationStatus") or "unknown")
        status_dist[k] = status_dist.get(k, 0) + 1
    n = len(items) or 1

    def avg(key):
        return round(sum(q.get(key, 0) for q in items) / n, 2)

    out = {
        "stocks": len(items),
        "width": {
            "median": round(statistics.median(widths), 2) if widths else None,
            "p90": round(sorted(widths)[int(len(widths) * 0.9)], 2) if widths else None,
            "max": round(max(widths), 2) if widths else None,
            "gt5": sum(1 for w in widths if w > 5),
            "gt10": sum(1 for w in widths if w > 10),
        },
        "zone_distribution": zones,
        "status_distribution": status_dist,
        "topology_distribution": _count_by(items, "topology"),
        "avg_red_flags": avg("red_flag_count"),
        "actionable": sum(1 for q in items if q.get("actionableBuy", True)),
        "timestamp_bad": sum(1 for q in items if q["ts_bad"]),
        "timestamp_gap_noise": sum(1 for q in items if q["timestamp_gap"]),
        "placeholder_stocks": sum(1 for q in items if q["placeholder"]),
        "avg_gaps": avg("gaps"), "avg_traps": avg("traps"), "avg_segments": avg("segments"),
        "peers_len_mismatch": sum(1 for q in items if q["peers_len_mismatch"]),
        "peer_note_inconsistent": sum(1 for q in items if q["peer_note_inconsistent"]),
    }
    return out


def run_audit(out_path: Path | None = None) -> dict:
    data_dir = _data_dir()
    files = sorted(data_dir.glob("[0-9]" * 6 + ".js")) if data_dir.exists() else []
    report = {"total": len(files), "hard": {}, "soft": {}, "details": {}, "quality": {}}
    quality_items = []
    for f in files:
        try:
            o = _parse(f.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            o = None
            iss = ["S0"]
            report["details"][f.stem] = {"issues": iss, "error": type(e).__name__}
        if o is not None:
            iss = audit_one(o)
            if iss:
                report["details"][f.stem] = {"issues": iss}
            quality_items.append(_quality_one(o, iss))
        else:
            quality_items.append({"ts_bad": False, "timestamp_gap": False, "placeholder": False,
                                  "gaps": 0, "traps": 0, "segments": 0,
                                  "peers_len_mismatch": False, "peer_note_inconsistent": False,
                                  "zone": None, "issues": iss})
        if iss:
            for x in iss:
                bucket = "soft" if x == "S5" else "hard"
                report[bucket].setdefault(x, []).append(f.stem)
    report["quality"] = _aggregate_quality(quality_items)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        # 质量摘要单独落盘（部署白名单不会发布它）
        try:
            (out_path.parent / "quality_report.json").write_text(
                json.dumps(report["quality"], ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass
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
    print("质量: " + json.dumps(r.get("quality", {}), ensure_ascii=False))
    print(f"报告: {out}")
    if args.fail_on_issue and hard_total:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
