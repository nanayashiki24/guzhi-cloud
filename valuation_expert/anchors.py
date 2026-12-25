# -*- coding: utf-8 -*-
"""作者方法论的确定性情景锚：周期价格型（C1）PB 锚。

用历史估值分位（PE/PB）与近10年利润/毛利率中位数，给出可复现的
bear/base/bull PB 区间，避免不同 LLM 调用在 0.5PB~3.75PB 之间随机漂移。
规则与《雷雨季节》语料一致：
- 主锚 PB×归母净资产；PB 历史分位只做位置参考
- 当前利润明显高于 10 年中枢时，base PB 应低于历史中位 PB（周期回归）
- 极端 0.3~0.5PB 只作为压力测试，不作为常规合理区间下沿
"""
from __future__ import annotations

import statistics
from typing import Optional


def _f(v) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def compute_cycle_pb_anchors(raw_data: dict) -> dict:
    """从底座 raw_data 计算 C1 周期 PB 情景锚；数据不足返回 {}。"""
    try:
        vh = raw_data.get("valuation_history") or {}
        pb = vh.get("pb_mrq") or {}
        median_pb = _f(pb.get("median"))
        p90_pb = _f(pb.get("p90"))
        min_pb = _f(pb.get("min"))
        if not median_pb or median_pb <= 0 or not p90_pb or p90_pb <= 0:
            return {}
        fin = raw_data.get("finance") or {}
        balance = fin.get("balance") or []
        equity = None
        if balance and isinstance(balance[0], dict):
            equity = _f(balance[0].get("parent_equity"))
        if not equity or equity <= 0:
            # 退而用最新快照 BPS×股本
            try:
                from .data_sources.finance import fetch_balance  # noqa: F401
            except Exception:
                pass
            return {}
        quote = raw_data.get("quote") or {}
        shares = _f(quote.get("total_shares"))
        if not shares or shares <= 0:
            return {}
        ttm_np = _f((fin.get("ttm") or {}).get("net_profit"))
        annual_nps = [_f(a.get("net_profit")) for a in (fin.get("annual") or [])
                      if isinstance(a, dict) and _f(a.get("net_profit")) is not None]
        if not annual_nps:
            return {}
        med_np = statistics.median(annual_nps)
        if med_np <= 0:
            return {}
        cycle_pos = "mid"
        if ttm_np is not None:
            if ttm_np >= med_np * 1.25:
                cycle_pos = "high"
            elif ttm_np <= med_np * 0.75:
                cycle_pos = "low"

        # 中位 PB 为基准；高景气回归时 base 低于中位；低景气时略低于中位
        if cycle_pos == "high":
            base_pb = median_pb * 0.75
        elif cycle_pos == "low":
            base_pb = median_pb * 0.85
        else:
            base_pb = median_pb
        bear_pb = max(0.5, min(min_pb if min_pb and min_pb > 0 else base_pb * 0.7, base_pb * 0.8))
        bull_pb = min(p90_pb, base_pb * 1.5)
        if bull_pb <= base_pb * 1.05:
            bull_pb = max(base_pb * 1.3, p90_pb)
        if bear_pb >= base_pb * 0.95:
            bear_pb = max(0.5, base_pb * 0.6)

        def cap(pb_mul):
            return round(equity * pb_mul, 2)

        bear_cap, base_cap, bull_cap = cap(bear_pb), cap(base_pb), cap(bull_pb)
        return {
            "company_class": "C1_cycle_price",
            "cycle_position": cycle_pos,
            "ttm_net_profit": ttm_np,
            "median_annual_net_profit": round(med_np, 2),
            "pb": {"bear": round(bear_pb, 2), "base": round(base_pb, 2),
                   "bull": round(bull_pb, 2),
                   "history_median": round(median_pb, 2),
                   "history_p90": round(p90_pb, 2),
                   "history_min": round(min_pb, 2) if min_pb else None},
            "equity_parent": round(equity, 2),
            "shares": round(shares, 4),
            "bearCap": bear_cap, "baseCap": base_cap, "bullCap": bull_cap,
            "fairLow": round(bear_cap / shares, 2),
            "fairMid": round(base_cap / shares, 2),
            "fairHigh": round(bull_cap / shares, 2),
            "period": f"{vh.get('period_start', '?')}~{vh.get('period_end', '?')}",
            "trading_days": vh.get("trading_days"),
        }
    except Exception:
        return {}


def format_cycle_anchor_directive(a: dict) -> str:
    if not a:
        return ""
    pb = a.get("pb") or {}
    pos = {"high": "高位（TTM净利明显高于10年中位数）",
           "low": "低位（TTM净利明显低于10年中位数）",
           "mid": "中枢附近"}.get(a.get("cycle_position"), "中枢附近")
    return f"""

## 程序化周期PB锚（C1强制采用，程序已按历史估值与10年利润计算）
- 样本：{a.get('period')}（{a.get('trading_days')}个交易日）；TTM归母净利 {a.get('ttm_net_profit')} 亿，10年年度中位数 {a.get('median_annual_net_profit')} 亿，周期位置：{pos}
- 历史PB：中位数 {pb.get('history_median')}、P90 {pb.get('history_p90')}、最低 {pb.get('history_min')}
- 本股规定情景（不得自行更改倍数）：bearCap={a.get('bearCap')}亿（PB {pb.get('bear')}），baseCap={a.get('baseCap')}亿（PB {pb.get('base')}），bullCap={a.get('bullCap')}亿（PB {pb.get('bull')}）
- 对应股价：fairLow={a.get('fairLow')}元，基准中枢={a.get('fairMid')}元，fairHigh={a.get('fairHigh')}元
- scenarios.main 必须使用以上三个市值并拆分；极端 0.3~0.5PB 危机值只写入 cross/traps 作为压力测试，不作为 fairRange 下沿；不要用当前高盈利叠加历史中位PB推高 base。
"""


def apply_cycle_pb_anchors(data: dict, anchors: dict) -> list:
    """将程序化 C1 PB 锚写入 LLM 输出；按比例缩放 main 各分部，保持加总自洽。"""
    notes = []
    if not anchors or not isinstance(data, dict):
        return notes
    sc = data.get("scenarios")
    if not isinstance(sc, dict):
        return notes
    new_caps = {"bearCap": anchors["bearCap"], "baseCap": anchors["baseCap"],
                "bullCap": anchors["bullCap"]}
    rows = sc.get("main")
    # 仅当 main 全部为数字行时才能安全按比例缩放；否则交给 validator 修复
    if isinstance(rows, list) and rows:
        def _ok(v):
            return isinstance(v, (int, float))
        non_total = [r for r in rows if isinstance(r, dict) and not r.get("total")]
        if any(not all(_ok(r.get(k)) for k in ("bear", "base", "bull"))
               for r in non_total):
            return notes
        total_row = next((r for r in rows if isinstance(r, dict) and r.get("total")), None)
        for field, row_key in (("bearCap", "bear"), ("baseCap", "base"), ("bullCap", "bull")):
            new_val = new_caps[field]
            old_total = None
            if total_row and _ok(total_row.get(row_key)):
                old_total = total_row[row_key]
            else:
                vals = [r.get(row_key) for r in non_total if _ok(r.get(row_key))]
                old_total = sum(vals) if vals else None
            if old_total and old_total > 0:
                factor = new_val / old_total
                for r in non_total:
                    r[row_key] = round(r[row_key] * factor, 2)
                if total_row is not None:
                    total_row[row_key] = round(sum(r[row_key] for r in non_total), 2)
            if total_row is not None:
                total_row[row_key] = new_val
        for k, v in new_caps.items():
            sc[k] = v
        sc["anchor_note"] = (f"程序化周期PB锚：{anchors.get('period')}；"
                             f"PB bear/base/bull={anchors['pb']['bear']}/"
                             f"{anchors['pb']['base']}/{anchors['pb']['bull']}；"
                             f"周期位置={anchors.get('cycle_position')}")
        note = sc.get("note")
        if isinstance(note, str):
            add = f"；程序化周期PB锚：bear/base/bull PB={anchors['pb']['bear']}/{anchors['pb']['base']}/{anchors['pb']['bull']}（由历史PB分位与10年利润中枢计算）"
            if "程序化周期PB锚" not in note:
                sc["note"] = note + add
        notes.append(sc["anchor_note"])
    else:
        for k, v in new_caps.items():
            sc[k] = v
        notes.append("程序化周期PB锚已覆盖 caps")
    return notes
