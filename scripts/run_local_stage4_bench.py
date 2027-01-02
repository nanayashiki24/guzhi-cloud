# -*- coding: utf-8 -*-
"""V4.2 本地 Stage0~4 极速算账试炼器（--stage4-only，不跑 Stage 5 写手，不污染 output/data/*.js）。

用法：
  python scripts/run_local_stage4_bench.py --codes 600499,002714 --workers 3
  python scripts/run_local_stage4_bench.py --archetypes-file output/diagnostics/archetypes_45.json --workers 3
输出：output/diagnostics/stage4_bench/{code}.json 与 output/diagnostics/stage4_bench_report.md
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from valuation_expert.config import load_config
from valuation_expert.batch_runner import ValuationEngine

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")

_THREAD = threading.local()
_WORKERS = 3


def _get_engine(use_search: bool) -> ValuationEngine:
    eng = getattr(_THREAD, "engine", None)
    if eng is None:
        cfg = load_config(ROOT)
        cfg.pipeline.mode = "feature_first"
        cfg.search_supplement = bool(use_search)
        cfg.defer_scan_index = True
        cfg.writer_allow_retry = False
        try:
            cfg.llm.max_concurrency = max(int(getattr(cfg.llm, "max_concurrency", 1) or 1), int(_WORKERS))
        except Exception:
            pass
        eng = ValuationEngine(cfg)
        _THREAD.engine = eng
    return eng


def _num(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except Exception:
        return None


def _has_verified_physical_cost(snap: dict) -> bool:
    verified_qids = {
        str(e.get("key")) for e in (snap.get("evidenceUsed") or [])
        if isinstance(e, dict) and e.get("quote_verified") is True
    }
    for u in (snap.get("businessUnits") or []):
        if not isinstance(u, dict):
            continue
        qty_ok = cost_ok = False
        for v in (u.get("variables") or []):
            if not isinstance(v, dict):
                continue
            role = str(v.get("var_role") or "").lower()
            lbl = str(v.get("label") or "") + str(v.get("id") or "")
            ab = str(v.get("anchor_basis") or "")
            qid = ab.split(":", 1)[1].strip() if ab.startswith("verified_evidence:") else ""
            is_ver = bool(qid and qid in verified_qids) or v.get("source_type") == "exchange_filing" and qid in verified_qids
            if role in ("qty", "volume", "capacity") or any(w in lbl for w in ("销量", "产量", "出栏", "出货")):
                if is_ver:
                    qty_ok = True
            if role in ("cost", "unit_cost", "full_cost") or any(w in lbl for w in ("单位成本", "完全成本", "单位利润")):
                if is_ver:
                    cost_ok = True
        if qty_ok and cost_ok:
            return True
    return False


def detect_red_flags(snap: dict) -> list[str]:
    flags: list[str] = []
    status = str(snap.get("status") or "")
    caps = snap.get("caps") or {}
    bear = _num(caps.get("bearCap"))
    base = _num(caps.get("baseCap"))
    bull = _num(caps.get("bullCap"))
    np_ttm = _num(snap.get("ttmNetProfit"))
    ocf = _num(snap.get("ocfTTM"))
    base_profit = _num(snap.get("baseParentProfit"))
    implied_pe = (base / base_profit) if (base and base_profit and base_profit > 0) else None
    width = (bull / bear) if (bull and bear and bear > 0) else None
    if status == "reliable":
        if ((ocf is not None and ocf <= 0 and implied_pe is not None and implied_pe > 22.0)
                or (width is not None and width > 2.35)
                or (np_ttm is not None and np_ttm <= 0 and not _has_verified_physical_cost(snap))):
            flags.append("RF1_FAKE_RELIABLE")
    price = _num(snap.get("price"))
    buy = _num(snap.get("buyPrice"))
    if status == "reliable" and buy is not None and price is not None and buy >= price:
        flags.append("RF2_BUY_ABOVE_PRICE")
    mcap = _num(snap.get("marketCap"))
    if np_ttm is not None and np_ttm > 0 and base and mcap and mcap > 0:
        ratio = base / mcap
        if ratio > 2.5 or ratio < 0.22:
            flags.append("RF3_EXTREME_DEVIATION")
    dy = _num(snap.get("dividendYieldClean"))
    if np_ttm is not None and np_ttm <= 0 and dy is not None and dy > 3.0:
        flags.append("RF4_STALE_DIVIDEND")
    for tr in (snap.get("quantitativeTriggers") or []):
        if not isinstance(tr, dict):
            continue
        t = str(tr.get("t") or "")
        c = str(tr.get("confirm") or "")
        f = str(tr.get("falsify") or "")
        if c and f and c == f:
            flags.append("RF5_ZERO_BAND_TRIGGER")
            break
        # 确认阈值与证伪阈值相同（如 ≥248.2 与 跌破 248.2；或提取数字集合完全相同）
        nums_c = re.findall(r"-?\d+(?:\.\d+)?", c)
        nums_f = re.findall(r"-?\d+(?:\.\d+)?", f)
        if nums_c and nums_c == nums_f:
            flags.append("RF5_ZERO_BAND_TRIGGER")
            break
        # 仅拦截“负数盈利基准”（如 当前基准 -86.11亿元 / 不低于基准 -86亿元）；不把“跌破 -1.6亿元”这类周期低档证伪线误判
        if re.search(r"(?:当前基准|不低于基准|基准)\s*-\d+(?:\.\d+)?\s*(?:亿元|亿)", t + c + f):
            flags.append("RF5_ZERO_BAND_TRIGGER")
            break
    if snap.get("dimensionErrors"):
        flags.append("RF6_DIM_ERROR")
    return list(dict.fromkeys(flags))


def _run_one(code: str, use_search: bool) -> dict:
    t0 = time.time()
    code = str(code).zfill(6)
    # 纯盲测隔离：临时移走该股本地旧 output/data 与 history，避免历史快照触发业务变动护栏；结束后原样恢复
    _moved = []
    _bak_root = ROOT / "output" / "diagnostics" / "pre_bench_backup" / code
    for _p in (ROOT / "output" / "data" / f"{code}.js", ROOT / "output" / "history" / f"{code}.jsonl"):
        if _p.exists():
            try:
                _bak_root.mkdir(parents=True, exist_ok=True)
                _bak = _bak_root / _p.name
                if _bak.exists():
                    _bak.unlink()
                shutil.move(str(_p), str(_bak))
                _moved.append((_p, _bak))
            except Exception:
                pass
    try:
        eng = _get_engine(use_search)
        ok, data, errs = eng.value_single(code, stage4_only=True)
        if not ok:
            return {"code": code, "ok": False, "errors": errs[:5], "elapsedS": round(time.time() - t0, 1)}
        data = dict(data or {})
        data["ok"] = True
        data["errors"] = []
        data["elapsedS"] = round(time.time() - t0, 1)
        data["redFlags"] = detect_red_flags(data)
        return data
    except Exception as e:  # noqa: BLE001
        return {"code": code, "ok": False, "errors": [f"{type(e).__name__}: {str(e)[:200]}"],
                "elapsedS": round(time.time() - t0, 1)}
    finally:
        for _p, _bak in _moved:
            try:
                if _bak.exists():
                    _p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(_bak), str(_p))
            except Exception:
                pass


def _fmt_caps(caps: Any) -> str:
    if not isinstance(caps, dict):
        return "—"
    vals = [_num(caps.get(k)) for k in ("bearCap", "baseCap", "bullCap")]
    if not any(v is not None for v in vals):
        return "—"
    return "/".join("—" if v is None else f"{v:.1f}" for v in vals)


def build_report(results: list[dict], labels: dict[str, str]) -> str:
    lines = [
        "# V4.2 本地 Stage0~4 极速算账总表（跳过 Stage 5 写手）",
        "",
        "| 代码 | 名称 | 形态标签 | 现价/市值(亿) | TTM净利(亿) | 命中思维卡 | 选定公式/主单元 | Bear/Base/Bull(亿) | 买点(折扣) | 状态(可执行?) | 耗时 | 自动红旗 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in sorted(results, key=lambda x: str(x.get("code") or "")):
        code = str(r.get("code") or "")
        name = str(r.get("name") or "")
        label = labels.get(code, "")
        price = _num(r.get("price"))
        mcap = _num(r.get("marketCap"))
        np_ttm = _num(r.get("ttmNetProfit"))
        mind = ",".join(str(x) for x in (r.get("mindCaseIds") or [])[:3]) or "—"
        units = []
        for u in (r.get("businessUnits") or [])[:2]:
            if isinstance(u, dict):
                units.append(f"{u.get('name') or u.get('id')}({u.get('topology') or ''}{'/' + str(u.get('profit_mode')) if u.get('profit_mode') else ''})")
        formula = str(r.get("title") or "—")[:48] + (("：" + "；".join(units)) if units else "")
        caps_s = _fmt_caps(r.get("caps"))
        buy = _num(r.get("buyPrice"))
        sd = _num(r.get("safetyDiscount"))
        buy_s = f"{buy:.2f}({sd:.2f})" if buy is not None else "—"
        status = str(r.get("status") or "ERROR")
        act = "可执行" if r.get("actionableBuy") else "否"
        flags = str(r.get("redFlags") or "")
        if r.get("redFlags"):
            status = "⚠️ " + status
        errs = "; ".join(str(x) for x in (r.get("errors") or [])[:2])
        lines.append(
            f"| {code} | {name} | {label} | "
            f"{'—' if price is None else f'{price:.2f}'}/{ '—' if mcap is None else f'{mcap:.1f}'} | "
            f"{'—' if np_ttm is None else f'{np_ttm:.2f}'} | {mind} | {formula.replace('|', '/')} | {caps_s} | {buy_s} | "
            f"{status}({act}) | {r.get('elapsedS', '—')}s | {flags or ('ERRS:' + errs if errs else '')} |"
        )
    lines.append("")
    lines.append("> 红旗：RF1_FAKE_RELIABLE / RF2_BUY_ABOVE_PRICE / RF3_EXTREME_DEVIATION / RF4_STALE_DIVIDEND / RF5_ZERO_BAND_TRIGGER / RF6_DIM_ERROR")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔代码；与 --archetypes-file 二选一")
    ap.add_argument("--archetypes-file", default="", help="select_45_archetypes.py 生成的 JSON 文件")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "output" / "diagnostics" / "stage4_bench_report.md"))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--search", dest="search", action="store_true", default=True, help="开启 Stage2 单次联网取证（默认开启）")
    g.add_argument("--no-search", dest="search", action="store_false", help="仅本地公告/六锚取证，不联网")
    args = ap.parse_args()
    global _WORKERS
    _WORKERS = max(1, int(args.workers))

    codes: list[str] = []
    labels: dict[str, str] = {}
    if args.archetypes_file:
        obj = json.loads(Path(args.archetypes_file).read_text(encoding="utf-8"))
        for it in (obj.get("stocks_flat") or []):
            if isinstance(it, dict) and it.get("code"):
                c = str(it["code"]).zfill(6)
                codes.append(c)
                labels[c] = str(it.get("archetype_label") or it.get("archetype_id") or "")
        if not codes:
            for ar in (obj.get("archetypes") or []):
                for s in (ar.get("stocks") or []):
                    if isinstance(s, dict) and s.get("code"):
                        c = str(s["code"]).zfill(6)
                        codes.append(c)
                        labels[c] = str(ar.get("label") or ar.get("id") or "")
    if args.codes:
        codes = [x.strip().zfill(6) for x in args.codes.split(",") if x.strip()]
    codes = list(dict.fromkeys(codes))
    if args.limit:
        codes = codes[:args.limit]
    if not codes:
        print("no codes")
        return 2
    print(f"[bench] codes={len(codes)} workers={args.workers} search={args.search}", flush=True)
    results = []
    t_all = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(args.workers))) as ex:
        futs = {ex.submit(_run_one, c, args.search): c for c in codes}
        for i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            c = futs[fut]
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001
                r = {"code": c, "ok": False, "errors": [f"{type(e).__name__}: {e}"]}
            results.append(r)
            print(f"[bench] {i}/{len(codes)} {c} {r.get('name') or ''} status={r.get('status') or 'ERR'} "
                  f"elapsed={r.get('elapsedS')}s flags={r.get('redFlags') or []}", flush=True)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_report(results, labels), encoding="utf-8")
    summary = {
        "total": len(codes), "completed": sum(1 for r in results if r.get("ok")),
        "errors": [{"code": r.get("code"), "errors": r.get("errors")} for r in results if not r.get("ok")],
        "redFlagCounts": {},
        "elapsedS": round(time.time() - t_all, 1),
    }
    for r in results:
        for f in (r.get("redFlags") or []):
            summary["redFlagCounts"][f] = summary["redFlagCounts"].get(f, 0) + 1
    (out.parent / "stage4_bench_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[bench] done in {summary['elapsedS']}s -> {out}", flush=True)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if summary["completed"] == len(codes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
