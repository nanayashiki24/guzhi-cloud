# -*- coding: utf-8 -*-
"""V4.2 从全池 Stage 0 体检画像中按 15 类财报形态自动抽取 45 只纯盲测集。

排除案例库已有股票（确保盲测），固定随机种子；每类 3 只。
用法：python scripts/select_45_archetypes.py --input output/diagnostics/stage0_pool_health.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from valuation_expert.case_library import load_cases


def _n(v) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except Exception:
        return None


ARCHETYPES = [
    ("A01_financial_balance_sheet", "高杠杆信贷/非银金融表",
     lambda r: r.get("is_fin_bs") is True or (_n(r.get("ex_contract_ratio")) is not None and _n(r.get("ex_contract_ratio")) >= 0.85
                                               and _n(r.get("ar")) is not None and _n(r.get("inventory")) is not None
                                               and _n(r.get("total_assets")) and (_n(r.get("ar")) + _n(r.get("inventory"))) < _n(r.get("total_assets")) * 0.05),
     lambda r: f"exContractDebtRatio={r.get('ex_contract_ratio')}, AR+inv/TA<5%={r.get('is_fin_bs')}"),
    ("A02_high_contract_liab", "高合同负债长单/预收表",
     lambda r: _n(r.get("contract_liab_ratio")) is not None and _n(r.get("contract_liab_ratio")) >= 0.15,
     lambda r: f"contract_liab/total_assets={r.get('contract_liab_ratio')}"),
    ("A03_low_pe_advance_trap", "低表观 PE 高垫资工程陷阱表",
     lambda r: _n(r.get("pe_ttm")) is not None and 0 < _n(r.get("pe_ttm")) < 10
     and _n(r.get("ex_contract_ratio")) is not None and _n(r.get("ex_contract_ratio")) >= 0.68
     and _n(r.get("equity_minus_ar_inv")) is not None and _n(r.get("equity_minus_ar_inv")) <= 0,
     lambda r: f"PE={r.get('pe_ttm')}, exContract={r.get('ex_contract_ratio')}, equity-AR-inv={r.get('equity_minus_ar_inv')}"),
    ("A04_heavy_asset_true_bond", "重资产高折旧真类债现金牛表",
     lambda r: _n(r.get("fixed_plus_cip_ratio")) is not None and _n(r.get("fixed_plus_cip_ratio")) >= 45.0
     and r.get("true_dividend_bond") is True,
     lambda r: f"(FA+CIP)/TA={r.get('fixed_plus_cip_ratio')}%, yieldClean={r.get('dividend_yield_clean')}%, fcfCov={r.get('fcf_dividend_coverage')}"),
    ("A05_associate_dominant", "联营/参股利润主导或倒挂表",
     lambda r: _n(r.get("associate_ratio")) is not None and _n(r.get("associate_ratio")) >= 0.35,
     lambda r: f"associate/baseProfit={r.get('associate_ratio')}, jointTTM={r.get('associate_joint_ttm')}"),
    ("A06_cycle_gm_swing", "强周期毛利巨震表",
     lambda r: _n(r.get("gm_range")) is not None and _n(r.get("gm_range")) >= 18.0 and (_n(r.get("np_ttm")) or 0) > 0,
     lambda r: f"GM range={r.get('gm_range')}pp, npTTM={r.get('np_ttm')}"),
    ("A07_cycle_bottom_cashflow", "周期底部亏损但现金流过峰龙头表",
     lambda r: _n(r.get("np_ttm")) is not None and _n(r.get("np_ttm")) <= 0
     and _n(r.get("hist_peak_profit5y")) is not None and _n(r.get("hist_peak_profit5y")) >= 10
     and _n(r.get("ocf_sum5y")) is not None and _n(r.get("capex_sum5y")) is not None
     and _n(r.get("ocf_sum5y")) > _n(r.get("capex_sum5y")),
     lambda r: f"npTTM={r.get('np_ttm')}, peak5y={r.get('hist_peak_profit5y')}, OCF5y={r.get('ocf_sum5y')}>CapEx5y={r.get('capex_sum5y')}"),
    ("A08_loss_negative_floor", "连续亏损且负资产底危机表",
     lambda r: _n(r.get("np_ttm")) is not None and _n(r.get("np_ttm")) < 0
     and r.get("profit_positive3y") is False
     and _n(r.get("equity_minus_ar_inv")) is not None and _n(r.get("equity_minus_ar_inv")) <= 0,
     lambda r: f"npTTM={r.get('np_ttm')}, positive3y={r.get('profit_positive3y')}, equity-AR-inv={r.get('equity_minus_ar_inv')}"),
    ("A09_high_rd_tech_med", "高研发强度高倍数/未盈利科技医药表",
     lambda r: _n(r.get("rd_ratio")) is not None and _n(r.get("rd_ratio")) >= 15.0
     and ((_n(r.get("pe_ttm")) is not None and _n(r.get("pe_ttm")) > 50) or (_n(r.get("np_ttm")) is not None and _n(r.get("np_ttm")) <= 0)),
     lambda r: f"R&D={r.get('rd_ratio')}%, PE={r.get('pe_ttm')}, npTTM={r.get('np_ttm')}"),
    ("A10_q_surge_divergence", "单季利润暴增但现金流/营运资本背离表",
     lambda r: _n(r.get("latest_qtr_deduct_yoy")) is not None and _n(r.get("latest_qtr_deduct_yoy")) >= 50.0
     and (((_n(r.get("ar_inv_divergence_pp")) or -999) > 20.0) or ((_n(r.get("capex_ocf5y")) or 0) > 1.0)),
     lambda r: f"Q扣非yoy={r.get('latest_qtr_deduct_yoy')}%, divergence={r.get('ar_inv_divergence_pp')}pp, CapEx/OCF={r.get('capex_ocf5y')}"),
    ("A11_high_goodwill", "高商誉并购表",
     lambda r: _n(r.get("goodwill_ratio")) is not None and _n(r.get("goodwill_ratio")) >= 0.35,
     lambda r: f"goodwill/ordinaryEquity={r.get('goodwill_ratio')}"),
    ("A12_thin_margin_volume", "极薄利高周转代工/分销表",
     lambda r: _n(r.get("gm_now")) is not None and _n(r.get("gm_now")) < 10.0
     and (_n(r.get("np_ttm")) or 0) > 0 and (_n(r.get("revenue_ttm")) or 0) >= 100.0,
     lambda r: f"GM={r.get('gm_now')}%, npTTM={r.get('np_ttm')}, revenueTTM={r.get('revenue_ttm')}"),
    ("A13_overseas_divergence", "出海高分化表",
     lambda r: _n(r.get("overseas_pct")) is not None and _n(r.get("overseas_pct")) >= 30.0
     and (abs(_n(r.get("region_yoy_diff")) or 0.0) >= 20.0 or abs(_n(r.get("region_gm_gap")) or 0.0) >= 8.0),
     lambda r: f"overseas={r.get('overseas_pct')}%, yoyDiff={r.get('region_yoy_diff')}pp, gmGap={r.get('region_gm_gap')}pp"),
    ("A14_ghost_dividend_trap", "幽灵股息/停分红暴跌陷阱表",
     lambda r: r.get("had_dividend_5y") is True
     and (r.get("dividend_suspended") is True or (_n(r.get("fcf3y_sum")) is not None and _n(r.get("fcf3y_sum")) < 0))
     and _n(r.get("price_drop_from_52w_high_pct")) is not None and _n(r.get("price_drop_from_52w_high_pct")) <= -25.0,
     lambda r: f"divSuspended={r.get('dividend_suspended')}, fcf3y={r.get('fcf3y_sum')}, dropFromHigh={r.get('price_drop_from_52w_high_pct')}%"),
    ("A15_high_net_cash_low_growth", "高净现金低增/温和衰退成熟表",
     lambda r: _n(r.get("net_cash_ratio")) is not None and _n(r.get("net_cash_ratio")) >= 0.25
     and (((_n(r.get("annual_np_yoy")) is not None and _n(r.get("annual_np_yoy")) < 0))
          or ((_n(r.get("annual_rev_yoy")) is not None and _n(r.get("annual_rev_yoy")) < 0))),
     lambda r: f"netCash/mcap={r.get('net_cash_ratio')}, npYoy={r.get('annual_np_yoy')}%, revYoy={r.get('annual_rev_yoy')}%"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=str(ROOT / "output" / "diagnostics" / "stage0_pool_health.json"))
    ap.add_argument("--out", default=str(ROOT / "output" / "diagnostics" / "archetypes_45.json"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--per-category", type=int, default=3)
    args = ap.parse_args()

    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    records = [r for r in (data.get("records") or []) if r.get("ok")]
    case_codes = set()
    try:
        for c in load_cases(include_supplementary=True):
            cd = "".join(ch for ch in str(c.code or "") if ch.isdigit())
            if len(cd) == 6:
                case_codes.add(cd)
    except Exception:
        pass
    rng = random.Random(int(args.seed))
    used: set[str] = set()
    archetypes_out = []
    flat = []
    for aid, label, pred, reason_fn in ARCHETYPES:
        cands = [r for r in records if str(r.get("code")) not in case_codes and pred(r)]
        cands.sort(key=lambda r: str(r.get("code")))
        rng.shuffle(cands)
        picked = []
        for r in cands:
            c = str(r.get("code"))
            if c in used:
                continue
            picked.append(r)
            used.add(c)
            if len(picked) >= int(args.per_category):
                break
        stock_rows = []
        for r in picked:
            try:
                reason = reason_fn(r)
            except Exception:
                reason = ""
            row = {"code": str(r.get("code")), "name": r.get("name") or "", "reason": reason,
                   "metrics": {k: r.get(k) for k in (
                       "pe_ttm", "np_ttm", "revenue_ttm", "ex_contract_ratio", "contract_liab_ratio",
                       "gm_now", "gm_range", "dividend_yield_clean", "dividend_suspended",
                       "fcf3y_sum", "fcf_dividend_coverage", "true_dividend_bond", "associate_ratio",
                       "rd_ratio", "goodwill_ratio", "overseas_pct", "net_cash_ratio",
                       "latest_qtr_deduct_yoy", "ar_inv_divergence_pp", "capex_ocf5y")}}
            stock_rows.append(row)
            flat.append({"code": row["code"], "name": row["name"], "archetype_id": aid,
                         "archetype_label": label, "reason": reason})
        archetypes_out.append({"id": aid, "label": label, "candidate_count": len(cands),
                               "picked": len(stock_rows), "stocks": stock_rows})
    obj = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "source": str(args.input),
        "seed": int(args.seed), "excluded_case_codes": sorted(case_codes),
        "archetype_count": len(ARCHETYPES), "count": len(flat),
        "archetypes": archetypes_out, "stocks_flat": flat,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    for a in archetypes_out:
        print(f"{a['id']:34s} candidates={a['candidate_count']:4d} picked={a['picked']} "
              f"{[s['code'] for s in a['stocks']]}")
    print(f"[archetypes] total={len(flat)} written -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
