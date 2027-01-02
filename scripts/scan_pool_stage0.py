# -*- coding: utf-8 -*-
"""V4.2 全池 Stage 0 纯 Python 0-LLM 离线体检器。

读取 data/seed/pool_week.json，多线程拉取/复用本地缓存底座，执行 build_profile + compute_forensics +
六锚本地直抽，不调用任何大模型，输出 output/diagnostics/stage0_pool_health.json 与控制台统计表。

用法：
  python scripts/scan_pool_stage0.py --workers 8
  python scripts/scan_pool_stage0.py --codes 000002,600036 --workers 2
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import logging
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from valuation_expert.config import load_config
from valuation_expert.data_sources.fetcher import DataFetcher
from valuation_expert.data_profile import build_profile
from valuation_expert.forensics import compute_forensics

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
_TL = threading.local()


def _num(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except Exception:
        return None


def _get_fetcher(timeout: float) -> DataFetcher:
    f = getattr(_TL, "fetcher", None)
    if f is None:
        f = DataFetcher(timeout=timeout)
        _TL.fetcher = f
    return f


def _load_cached_ann(code: str) -> list[dict]:
    """轻量扫描复用的本地公告缓存（仅 v3 六锚缓存）。"""
    try:
        p = ROOT / "output" / "cache" / "ann" / f"{code}.json"
        if not p.exists():
            return []
        obj = json.loads(p.read_text(encoding="utf-8"))
        if obj.get("v") in (3, 4) and isinstance(obj.get("items"), list):
            return obj["items"]
    except Exception:
        pass
    return []


def _fetch_scan_raw(code: str, timeout: float) -> dict:
    """V4.2 轻量底座抓取：仅并行拉取扫池必需 4 源（行情/财务/分红/分部），跳过预告/亮点/估值历史/同业等非必需请求。"""
    from concurrent.futures import ThreadPoolExecutor
    from valuation_expert.data_sources.quote import QuoteClient
    from valuation_expert.data_sources.finance import fetch_finance
    from valuation_expert.data_sources.dividend import fetch_dividend
    from valuation_expert.data_sources.f9 import fetch_segment_detail
    from valuation_expert.data_sources.common import make_session
    from valuation_expert.utils import market_of, symbol_of

    mkt = market_of(code)
    tasks = {
        "quote": lambda: QuoteClient(timeout).fetch_quote(code, mkt, symbol_of(code)),
        "finance": lambda: fetch_finance(code, mkt, num_periods=10, session=make_session(timeout)),
        "dividend": lambda: fetch_dividend(code, session=make_session(timeout)),
        "segment_detail": lambda: fetch_segment_detail(code),
    }
    defaults = {"quote": {}, "finance": {}, "dividend": [], "segment_detail": {"segment_history": [], "region_segments": []}}
    out = {"code": code, "market": mkt, "symbol": symbol_of(code), "quote": {}, "finance": {},
           "profile": {}, "dividend": [], "segments": [], "forecast": [], "valuation_history": {},
           "macro": {}, "highlight": {}, "announcements": [], "segment_detail": defaults["segment_detail"]}
    errs = {}
    ex = ThreadPoolExecutor(max_workers=4)
    try:
        futs = {k: ex.submit(fn) for k, fn in tasks.items()}
        for k, fut in futs.items():
            try:
                out[k] = fut.result(timeout=timeout + 2.0)
            except Exception as e:  # noqa: BLE001
                errs[k] = type(e).__name__
                out[k] = defaults[k]
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    out["_fetch_errors"] = errs
    out["name"] = (out["quote"] or {}).get("name") or ""
    return out


def _scan_one(code: str, timeout: float, with_announcements: bool = False) -> dict:
    code = str(code).zfill(6)
    t0 = time.time()
    rec: dict[str, Any] = {"code": code, "ok": False}
    try:
        if with_announcements:
            fetcher = _get_fetcher(timeout)
            raw = fetcher.fetch_all(code, include_announcements=True) or {}
        else:
            raw = _fetch_scan_raw(code, timeout)
            raw["announcements"] = _load_cached_ann(code)
        from valuation_expert.driver_pipeline import _collect_report_tables_local
        try:
            raw["_report_tables"] = _collect_report_tables_local(raw)
        except Exception:
            raw["_report_tables"] = {}
        rt = raw.get("_report_tables") or {}
        profile = build_profile(raw, peer_data=raw.get("peer_data") or [])
        fx = compute_forensics(raw, profile)
        q = raw.get("quote") or {}
        price = _num(q.get("price"))
        shares = _num(q.get("total_shares")) or _num(fx.get("shares"))
        mcap = _num(q.get("market_cap")) or _num(fx.get("mcap"))
        diff_pct = None
        if price is not None and shares is not None and mcap and mcap > 0:
            diff_pct = round(abs(price * shares - mcap) / mcap * 100.0, 2)
        fin = raw.get("finance") or {}
        b0 = (fin.get("balance") or [{}])[0] if isinstance(fin.get("balance"), list) and fin.get("balance") else {}
        ta = _num(b0.get("total_assets"))
        cl = _num(b0.get("contract_liab")) or 0.0
        ar = _num(b0.get("accounts_receivable") if b0.get("accounts_receivable") is not None else b0.get("accounts_rece"))
        if ar is None:
            ar = _num(b0.get("accounts_rece")) or 0.0
        inv = _num(b0.get("inventory")) or 0.0
        oe = _num(fx.get("ordinaryParentEquity"))
        oet = _num(fx.get("otherEquityTool")) or 0.0
        peq = _num(fx.get("parentEquity"))
        pp = fx.get("profitPurity") if isinstance(fx.get("profitPurity"), dict) else {}
        np_ttm = _num(fx.get("ttmNetProfit"))
        purity_diff = None
        if pp.get("baseProfitTTM") is not None and np_ttm is not None:
            purity_diff = round(float(pp.get("baseProfitTTM")) - np_ttm, 4)
        rd_ratio = None
        ex = fx.get("expenseBreakdown") if isinstance(fx.get("expenseBreakdown"), dict) else {}
        if ex.get("research_expense") is not None and ex.get("revenue"):
            rd_ratio = round(float(ex["research_expense"]) / float(ex["revenue"]) * 100.0, 2)
        elif ex.get("research_expense_ratio") is not None:
            rd_ratio = _num(ex.get("research_expense_ratio"))
        gms = [_num(a.get("gross_margin")) for a in (fin.get("annual") or [])[:4] if isinstance(a, dict)]
        gms = [x for x in gms if x is not None]
        gm_range = round(max(gms) - min(gms), 2) if len(gms) >= 2 else None
        annual = [a for a in (fin.get("annual") or []) if isinstance(a, dict)]
        rv_yoy = np_yoy = None
        if len(annual) >= 2:
            r0, r1 = _num(annual[0].get("revenue")), _num(annual[1].get("revenue"))
            if r0 is not None and r1 and r1 > 0:
                rv_yoy = round((r0 / r1 - 1) * 100.0, 2)
            n0, n1 = _num(annual[0].get("net_profit")), _num(annual[1].get("net_profit"))
            if n0 is not None and n1 and n1 > 0:
                np_yoy = round((n0 / n1 - 1) * 100.0, 2)
        fcf3 = _num(fx.get("fcf3ySum"))
        div_yield_clean = _num(fx.get("dividendYieldClean"))
        div_susp = bool(fx.get("dividendSuspended"))
        # 近 5 年曾分红
        cur_yr = dt.date.today().year
        had_div5 = False
        for d in (raw.get("dividend") or []):
            if isinstance(d, dict):
                ds = str(d.get("date") or d.get("ex_date") or "")[:4]
                if ds.isdigit() and cur_yr - 6 <= int(ds) <= cur_yr:
                    had_div5 = True
                    break
        region_split = ((raw.get("segment_detail") or {}).get("region_split")
                        if isinstance(raw.get("segment_detail"), dict) else {}) or {}
        divq = fx.get("dividendQuality") if isinstance(fx.get("dividendQuality"), dict) else {}
        rvt = fx.get("reverseValuationTension") if isinstance(fx.get("reverseValuationTension"), dict) else {}
        p = raw.get("profile") or {}
        rec.update({
            "ok": True, "name": raw.get("name") or p.get("name") or "",
            "price": price, "shares": shares, "market_cap": mcap,
            "price_shares_mcap_diff_pct": diff_pct,
            "cap_mismatch_gt8": bool(diff_pct is not None and diff_pct > 8.0),
            "pe_ttm": _num(q.get("pe_ttm")),
            "np_ttm": np_ttm, "revenue_ttm": _num((fin.get("ttm") or {}).get("revenue")),
            "ocf_ttm": _num(fx.get("ocfTTM")),
            "fcf3y_sum": fcf3,
            "profit_positive3y": fx.get("profitPositive3Years"),
            "dividend_yield_clean": div_yield_clean,
            "dividend_suspended": div_susp,
            "had_dividend_5y": had_div5,
            "stale_dividend": bool(np_ttm is not None and np_ttm <= 0 and div_yield_clean is not None and div_yield_clean > 3.0),
            "profit_purity_diff": purity_diff,
            "ordinary_equity": oe, "other_equity_tool": oet, "parent_equity": peq,
            "other_equity_ratio_pct": round(oet / peq * 100.0, 2) if (peq and peq > 0) else None,
            "ex_contract_ratio": _num(fx.get("exContractDebtRatio")),
            "total_assets": ta, "contract_liab": cl,
            "contract_liab_ratio": round(cl / ta, 4) if (ta and ta > 0) else None,
            "ar": ar, "inventory": inv,
            "equity_minus_ar_inv": round((oe or 0.0) - ar - inv, 2) if oe is not None else None,
            "is_fin_bs": bool(_num(fx.get("exContractDebtRatio")) is not None and _num(fx.get("exContractDebtRatio")) >= 0.85
                               and ta and ta > 0 and (ar + inv) < ta * 0.05
                               and ((_num(b0.get("fixed_asset")) or 0.0) + (_num(b0.get("cip")) or 0.0)) < ta * 0.15),
            "floor_positive": ((fx.get("downsideFloor") or {}).get("positive") if isinstance(fx.get("downsideFloor"), dict) else None),
            "true_dividend_bond": bool(divq.get("trueDividendBondEligible")),
            "fcf_dividend_coverage": _num(divq.get("fcfDividendCoverage3y")),
            "associate_ratio": (round(abs(_num(pp.get("associateJointIncomeTTM")) or 0.0) / max(abs(_num(pp.get("baseProfitTTM")) or 0.0), 1.0), 3)
                                if pp else None),
            "associate_joint_ttm": _num(pp.get("associateJointIncomeTTM")),
            "gm_range": gm_range,
            "gm_now": _num(fx.get("currentGrossMarginYtd")) or _num(fx.get("latestQuarterGrossMargin")),
            "gm_median5": _num(fx.get("annualGrossMarginMedian5")),
            "fixed_plus_cip_ratio": ((round(((_num(b0.get("fixed_asset")) or 0.0) + (_num(b0.get("cip")) or 0.0)) / ta * 100.0, 2)
                                      if ta and ta > 0 else None) if b0 else None),
            "hist_peak_profit5y": _num(rvt.get("histPeakProfit5y")),
            "ocf_sum5y": _num(fx.get("ocfSum5y")), "capex_sum5y": _num(fx.get("capexSum5y")),
            "rd_ratio": rd_ratio,
            "latest_qtr_deduct_yoy": _num(fx.get("latestQuarterDeductYoy")),
            "ar_inv_divergence_pp": ((_num((fx.get("arInvVsRevDivergence") or {}).get("divergence_pp"))
                                      if isinstance(fx.get("arInvVsRevDivergence"), dict) else None)),
            "capex_ocf5y": _num(fx.get("capexToOcf5y")),
            "goodwill": _num(fx.get("goodwill")),
            "goodwill_ratio": (round((_num(fx.get("goodwill")) or 0.0) / oe, 4) if oe and oe > 0 else None),
            "overseas_pct": _num(region_split.get("overseas_pct")),
            "region_yoy_diff": _num(region_split.get("overseas_yoy_minus_domestic_yoy")),
            "region_gm_gap": _num(region_split.get("gm_gap_pp")),
            "net_cash_yi": _num(fx.get("netCashYi")),
            "net_cash_ratio": round((_num(fx.get("netCashYi")) or 0.0) / mcap, 4) if (mcap and mcap > 0) else None,
            "annual_rev_yoy": rv_yoy, "annual_np_yoy": np_yoy or _num(fx.get("annualNetProfitYoy")),
            "price_drop_from_52w_high_pct": (round((price / _num(q.get("high52")) - 1) * 100.0, 2)
                                             if (price and _num(q.get("high52")) and _num(q.get("high52")) > 0) else None),
            "segment_missing": not bool((raw.get("segment_detail") or {}).get("segment_history") or raw.get("segments")),
            "peer_median_missing": (getattr(profile, "derived", {}) or {}).get("peer_pe_median") is None,
            "anchors": {
                "volume_price": bool(rt.get("volume_price")),
                "subsidiaries": bool(rt.get("subsidiaries")),
                "restricted_cash": rt.get("restricted_cash_yi") is not None,
                "customer_supplier": bool(((rt.get("customer_supplier") or {}).get("top5_customer_pct") is not None)
                                          or ((rt.get("customer_supplier") or {}).get("top5_supplier_pct") is not None)),
                "backlog_orders": bool(((rt.get("backlog_orders") or {}).get("backlog_yi") is not None)
                                       or ((rt.get("backlog_orders") or {}).get("new_orders_yi") is not None)),
                "capacity_monthly": bool(any((rt.get("capacity_monthly") or {}).get(k) is not None
                                             for k in ("design_capacity", "capacity_utilization_pct", "under_construction_capacity"))
                                         or (rt.get("capacity_monthly") or {}).get("monthly_brief")),
            },
            "top5_customer_pct": _num(fx.get("top5CustomerPct")),
            "elapsedS": round(time.time() - t0, 1),
        })
        rec["ok"] = True
        return rec
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        rec["elapsedS"] = round(time.time() - t0, 1)
        return rec


def summarize(records: list[dict], pool_count: int) -> dict:
    ok = [r for r in records if r.get("ok")]
    n = len(ok) or 1
    stale = [r for r in ok if r.get("stale_dividend")]
    cap_mm = [r for r in ok if r.get("cap_mismatch_gt8")]
    cap_missing = [r for r in ok if r.get("price") is None or r.get("shares") is None or r.get("market_cap") is None]
    purity_mm = [r for r in ok if r.get("profit_purity_diff") is not None and abs(r["profit_purity_diff"]) > 0.01]
    eq_issue = [r for r in ok if (r.get("ordinary_equity") is not None and r["ordinary_equity"] <= 0)
                or (r.get("other_equity_ratio_pct") is not None and r["other_equity_ratio_pct"] > 30.0)]
    fin_bs = [r for r in ok if r.get("is_fin_bs")]
    anchor_keys = ("volume_price", "subsidiaries", "restricted_cash", "customer_supplier", "backlog_orders", "capacity_monthly")
    anchor_hits = {k: sum(1 for r in ok if (r.get("anchors") or {}).get(k)) for k in anchor_keys}
    seg_missing = sum(1 for r in ok if r.get("segment_missing"))
    peer_missing = sum(1 for r in ok if r.get("peer_median_missing"))
    ah_watch = {r["code"]: r.get("price_shares_mcap_diff_pct") for r in ok if r["code"] in ("601600", "600036", "601919", "000157")}
    return {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "pool_count": pool_count,
        "scanned": len(records), "ok": len(ok), "failed": len(records) - len(ok),
        "failed_codes": [{"code": r.get("code"), "error": r.get("error")} for r in records if not r.get("ok")][:80],
        "invariant_1_market_cap": {
            "missing_quote_or_shares": len(cap_missing),
            "price_times_shares_vs_mcap_diff_gt8pct": len(cap_mm),
            "examples": [{"code": r["code"], "name": r.get("name"), "diff_pct": r.get("price_shares_mcap_diff_pct"),
                          "price": r.get("price"), "shares": r.get("shares"), "market_cap": r.get("market_cap")}
                         for r in sorted(cap_mm, key=lambda x: -(x.get("price_shares_mcap_diff_pct") or 0))[:30]],
            "ah_watch_diff_pct": ah_watch,
        },
        "invariant_2_stale_dividend": {
            "count": len(stale),
            "examples": [{"code": r["code"], "name": r.get("name"), "np_ttm": r.get("np_ttm"),
                          "dividend_yield_clean": r.get("dividend_yield_clean"),
                          "dividend_suspended": r.get("dividend_suspended")} for r in stale[:30]],
            "target_zero_pass": len(stale) == 0,
        },
        "invariant_3_profit_purity": {
            "baseProfitTTM_vs_ttmNetProfit_diff_gt_0.01": len(purity_mm),
            "examples": [{"code": r["code"], "name": r.get("name"), "diff": r.get("profit_purity_diff")} for r in purity_mm[:30]],
        },
        "invariant_4_equity_structure": {
            "ordinary_equity_le0_or_other_equity_gt30pct": len(eq_issue),
            "examples": [{"code": r["code"], "name": r.get("name"), "ordinary_equity": r.get("ordinary_equity"),
                          "other_equity_ratio_pct": r.get("other_equity_ratio_pct")} for r in eq_issue[:40]],
        },
        "invariant_5_financial_balance_sheet": {
            "count": len(fin_bs),
            "codes": [r["code"] for r in fin_bs[:80]],
        },
        "invariant_6_six_anchor_hit_rates": {
            "counts": anchor_hits,
            "rates_pct": {k: round(v / n * 100.0, 1) for k, v in anchor_hits.items()},
        },
        "invariant_7_segment_missing": {"count": seg_missing, "rate_pct": round(seg_missing / n * 100.0, 1)},
        "invariant_8_peer_median_missing": {"count": peer_missing, "rate_pct": round(peer_missing / n * 100.0, 1),
                                            "note": "0-LLM 体检未额外拉实时同业行情，按底座已有 peer_data 统计"},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="调试用：逗号分隔代码，覆盖全池")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "output" / "diagnostics" / "stage0_pool_health.json"))
    ap.add_argument("--with-announcements", action="store_true",
                    help="联网抓取全池公告正文（较慢）；默认复用本地公告缓存以保证全池体检数分钟内完成")
    ap.add_argument("--source-timeout", type=float, default=8.0,
                    help="单数据源超时秒数（默认 8s；降低超时等待以提速离线体检）")
    ap.add_argument("--retry-from", default="",
                    help="低并发补抓：从已有体检 JSON 中挑出 price/np_ttm/ordinary_equity 缺失的标的重新扫描并合并写回")
    args = ap.parse_args()

    cfg = load_config(ROOT)
    timeout = float(args.source_timeout) if args.source_timeout else float(getattr(cfg.data, "timeout", 15) or 15) + 5.0
    existing = None
    if args.retry_from:
        _rp = Path(args.retry_from)
        existing = json.loads(_rp.read_text(encoding="utf-8"))
        _recs = existing.get("records") or []
        codes = [str(r.get("code")) for r in _recs if isinstance(r, dict) and (
            not r.get("ok") or r.get("price") is None or r.get("shares") is None or r.get("market_cap") is None
            or r.get("np_ttm") is None or r.get("ordinary_equity") is None
        )]
        print(f"[scan] retry mode: existing={len(_recs)} missing={len(codes)}", flush=True)
    elif args.codes:
        codes = [c.strip().zfill(6) for c in args.codes.split(",") if c.strip()]
    else:
        pool = json.loads((ROOT / "data" / "seed" / "pool_week.json").read_text(encoding="utf-8"))
        codes = [str(x.get("code") or "").zfill(6) for x in (pool.get("stocks") or []) if x.get("code")]
    codes = list(dict.fromkeys(codes))
    if args.limit:
        codes = codes[:args.limit]
    print(f"[scan] codes={len(codes)} workers={args.workers} timeout={timeout}s "
          f"announcements={'live' if args.with_announcements else 'local_cache'} (0 LLM)", flush=True)
    t0 = time.time()
    records = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(args.workers))) as ex:
        futs = {ex.submit(_scan_one, c, timeout, bool(args.with_announcements)): c for c in codes}
        for i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            c = futs[fut]
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001
                r = {"code": c, "ok": False, "error": f"{type(e).__name__}: {e}"}
            records.append(r)
            if i % 50 == 0 or i == len(codes):
                print(f"[scan] {i}/{len(codes)} ok={sum(1 for x in records if x.get('ok'))} "
                      f"elapsed={round(time.time()-t0,1)}s", flush=True)
    records.sort(key=lambda x: str(x.get("code") or ""))
    if existing is not None:
        by_code = {str(r.get("code")): r for r in existing.get("records") or [] if isinstance(r, dict)}
        for r in records:
            by_code[str(r.get("code"))] = r
        records = sorted(by_code.values(), key=lambda x: str(x.get("code") or ""))
        summary = summarize(records, len(existing.get("records") or records))
        summary["announcements_scope"] = existing.get("announcements_scope") or ("live" if args.with_announcements else "local_cache_only")
    else:
        summary = summarize(records, len(codes))
        summary["announcements_scope"] = "live" if args.with_announcements else "local_cache_only"
    summary["retried_codes"] = len(codes) if existing is not None else 0
    summary["elapsedS"] = round(time.time() - t0, 1)
    summary["records"] = records
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    printable = {k: v for k, v in summary.items() if k != "records"}
    print(json.dumps(printable, ensure_ascii=False, indent=2), flush=True)
    print(f"[scan] written -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
