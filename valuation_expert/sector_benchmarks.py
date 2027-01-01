# -*- coding: utf-8 -*-
"""行业公共价格与估值标尺底座（sector_benchmarks.py，纯 Python 0 LLM）。

把同行业多家公司的公开财报指标聚合为一把共享标尺，让同类周期企业使用统一的行业均衡价参考，
避免“每家公司各自拍一个价格中枢”的离散问题。所有输出带 origin="system"（系统统计标尺，非作者固定原话）。
"""
from __future__ import annotations

import json
import math
import statistics
import time
from pathlib import Path
from typing import Optional


def _f(v) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _median(vals: list) -> Optional[float]:
    xs = [float(v) for v in vals if isinstance(v, (int, float)) and math.isfinite(v)]
    return round(statistics.median(xs), 4) if xs else None


def _l3_key(raw_data: dict) -> str:
    hl = raw_data.get("highlight") or {}
    l3 = hl.get("industry_l3") or []
    if isinstance(l3, list) and l3:
        return str(l3[0])
    return str((raw_data.get("profile") or {}).get("industry") or "未知行业")


def build_industry_benchmark_entry(raw_data: dict, forensics: dict) -> dict:
    """从单家公司底座提取一条用于行业聚合的样本。"""
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    annual = fin.get("annual") or []
    rev_ttm = _f(ttm.get("revenue"))
    eq = _f(forensics.get("parentEquity"))
    mcap = _f(forensics.get("mcap"))
    net_ibd = _f(forensics.get("netIbDebt"))
    gm_ann5 = [_f(a.get("gross_margin")) for a in annual[:5] if _f(a.get("gross_margin")) is not None]
    np_ann5 = [_f(a.get("net_profit")) for a in annual[:5] if _f(a.get("net_profit")) is not None and _f(a.get("net_profit")) > 0]
    debt_pe = round((mcap + net_ibd) / forensics["ttmNetProfit"], 2) if (mcap and net_ibd and net_ibd > 0 and forensics.get("ttmNetProfit") and forensics["ttmNetProfit"] > 0) else None
    return {
        "code": raw_data.get("code"),
        "l3": _l3_key(raw_data),
        "industry": str((raw_data.get("profile") or {}).get("industry") or ""),
        "mcap": mcap,
        "gross_margin_ttm": _f(forensics.get("currentGrossMarginYtd")),
        "gross_margin_5y_median": _median(gm_ann5),
        "debt_pe": debt_pe,
        "pb": _f((raw_data.get("quote") or {}).get("pb")),
        "roe": _f((raw_data.get("finance") or {}).get("annual", [{}])[0].get("roe")) if annual else None,
    }


def aggregate_sector_benchmarks(entries: list[dict]) -> dict:
    """聚合同三级行业的公共统计标尺（要求同组 ≥3 家才给出行业中位数，否则标样本不足）。"""
    by_l3: dict[str, list[dict]] = {}
    for e in entries or []:
        if not isinstance(e, dict) or not e.get("l3"):
            continue
        by_l3.setdefault(str(e["l3"]), []).append(e)
    out = {}
    for l3, rows in by_l3.items():
        if not rows:
            continue
        out[l3] = {
            "origin": "system", "n": len(rows),
            "gross_margin_median": _median([r.get("gross_margin_ttm") for r in rows]) if len(rows) >= 3 else None,
            "gross_margin_5y_median": _median([r.get("gross_margin_5y_median") for r in rows]) if len(rows) >= 3 else None,
            "pb_median": _median([r.get("pb") for r in rows if (_f(r.get("pb")) or 0) > 0]) if len(rows) >= 3 else None,
            "debt_pe_median": _median([r.get("debt_pe") for r in rows]) if len(rows) >= 3 else None,
            "note": f"{l3} 同组样本 {len(rows)} 家" + ("（样本少于 3 家不出行业中位数，仅作内部统计）" if len(rows) < 3 else ""),
        }
    return out


def save_sector_benchmarks(out_dir: Path, entries: list[dict]) -> Path:
    p = Path(out_dir) / "cache" / "sector_benchmarks.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    agg = {"_ts": time.time(), "items": aggregate_sector_benchmarks(entries)}
    p.write_text(json.dumps(agg, ensure_ascii=False), encoding="utf-8")
    return p


def load_sector_benchmarks(out_dir: Optional[Path] = None) -> dict:
    try:
        if out_dir is None:
            out_dir = Path(__file__).resolve().parent.parent / "output"
        p = Path(out_dir) / "cache" / "sector_benchmarks.json"
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if time.time() - float(d.get("_ts") or 0) < 30 * 86400:
                return d.get("items") or {}
    except Exception:
        pass
    return {}
