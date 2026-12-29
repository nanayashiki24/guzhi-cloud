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

        # 2026-12-28 全量体检：TTM 亏损时不得用历史中位 PB 作中枢（历史中位多来自高景气年份；
        # 达安基因亏损 7.4 亿仍按 2.27×PB 给 238 亿上沿 = 3.6×现市值）。亏损公司按破净/危机口径：
        # base ≤ 1.0×PB，bear ≤ 0.6×base，bull ≤ 1.5×base。
        loss_floor = False
        profit_anchor = None
        if ttm_np is not None and ttm_np <= 0:
            loss_floor = True
            base_pb = min(base_pb, 1.0)
            bear_pb = max(0.3, min(bear_pb, base_pb * 0.6))
            bull_pb = max(base_pb * 1.1, min(bull_pb, base_pb * 1.5))

        def cap(pb_mul):
            return round(equity * pb_mul, 2)

        bear_cap, base_cap, bull_cap = cap(bear_pb), cap(base_pb), cap(bull_pb)

        # 2026-12-29 作者案例（牧原 2023）：周期亏损股不能只按破净 PB 拍“几毛/几块清算价”，
        # 作者用中周期盈利×周期 PE（10PE）估值。TTM 亏损时若最近 4 个完整年度中至少 2 年盈利，
        # 用正盈利年份均值作为“中周期正常化盈利”，按 8/10/12 倍周期 PE 给出正常化盈利锚，
        # 与 PB 破净锚取较高值（上限 3×PB，符合利润锚失效校验）。搜索到的出栏/成本/价格数量表
        # 仍用于 cross 验证与敏感性，不直接替换此确定性锚。
        if loss_floor:
            recent_pos = [x for x in annual_nps[:4] if x is not None and x > 0]
            if len(recent_pos) >= 2:
                norm_np = round(statistics.mean(recent_pos), 2)
                np_bear, np_base, np_bull = (round(norm_np * m, 2) for m in (8.0, 10.0, 12.0))
                cap3 = round(equity * 3.0, 2)
                new_bear = min(max(bear_cap, np_bear), cap3)
                new_base = min(max(base_cap, np_base), cap3)
                new_bull = min(max(bull_cap, np_bull), cap3)
                if new_bear < new_base < new_bull:
                    bear_cap, base_cap, bull_cap = new_bear, new_base, new_bull
                    bear_pb, base_pb, bull_pb = (round(c / equity, 2)
                                                 for c in (bear_cap, base_cap, bull_cap))
                    profit_anchor = {
                        "normalized_net_profit": norm_np,
                        "pe": {"bear": 8.0, "base": 10.0, "bull": 12.0},
                        "bearCap": np_bear, "baseCap": np_base, "bullCap": np_bull,
                        "method": "最近4个完整年度正盈利均值×8/10/12倍周期PE（作者牧原/天齐10PE口径）",
                    }

        return {
            "company_class": "C1_cycle_price",
            "cycle_position": cycle_pos,
            "loss_floor": loss_floor,
            "profit_anchor": profit_anchor,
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
    loss_note = _cycle_loss_note(a)
    return f"""

## 程序化周期PB锚（C1强制采用，程序已按历史估值与10年利润计算）
- 样本：{a.get('period')}（{a.get('trading_days')}个交易日）；TTM归母净利 {a.get('ttm_net_profit')} 亿，10年年度中位数 {a.get('median_annual_net_profit')} 亿，周期位置：{pos}
- 历史PB：中位数 {pb.get('history_median')}、P90 {pb.get('history_p90')}、最低 {pb.get('history_min')}
- 本股规定情景（不得自行更改倍数）：bearCap={a.get('bearCap')}亿（PB {pb.get('bear')}），baseCap={a.get('baseCap')}亿（PB {pb.get('base')}），bullCap={a.get('bullCap')}亿（PB {pb.get('bull')}）
- 对应股价：fairLow={a.get('fairLow')}元，基准中枢={a.get('fairMid')}元，fairHigh={a.get('fairHigh')}元
- scenarios.main 必须使用以上三个市值并拆分；极端 0.3~0.5PB 危机值只写入 cross/traps 作为压力测试，不作为 fairRange 下沿；不要用当前高盈利叠加历史中位PB推高 base。{loss_note}
"""


def _cycle_loss_note(a: dict) -> str:
    if a.get("loss_floor"):
        pa = a.get("profit_anchor") or {}
        if pa.get("normalized_net_profit"):
            return ("\n- 本股 TTM 亏损：采用 PB 破净锚与中周期正常化盈利锚取较高值（"
                    f"最近4年正盈利均值 {pa['normalized_net_profit']} 亿×8/10/12倍周期PE="
                    f"{pa['bearCap']}/{pa['baseCap']}/{pa['bullCap']} 亿），"
                    "不得仅用破净 PB 拍出几毛/几块清算价；cross 必须用搜索得到的经营量/成本/价格数量关系表做敏感性验证。")
        return ("\n- 本股 TTM 亏损：已按破净/危机口径覆盖历史中位 PB（base≤1.0×PB），"
                "不得用历史高景气期的中位 PB 作为中枢。")
    return ""


def apply_cycle_pb_anchors(data: dict, anchors: dict, label: str = "周期") -> list:
    """将程序化 PB 锚（C1 周期 / C7 资本密集型）写入 LLM 输出；按比例缩放 main 各分部，保持加总自洽。"""
    notes = []
    if not anchors or not isinstance(data, dict):
        return notes
    sc = data.get("scenarios")
    if not isinstance(sc, dict):
        return notes
    new_caps = {"bearCap": anchors["bearCap"], "baseCap": anchors["baseCap"],
                "bullCap": anchors["bullCap"]}
    tag = f"程序化{label}PB锚"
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
        _pos = f"；周期位置={anchors.get('cycle_position')}" if anchors.get("cycle_position") else ""
        _pa = "；含中周期正常化盈利锚" if anchors.get("profit_anchor") else ""
        sc["anchor_note"] = (f"{tag}：{anchors.get('period')}；"
                             f"PB bear/base/bull={anchors['pb']['bear']}/"
                             f"{anchors['pb']['base']}/{anchors['pb']['bull']}{_pos}{_pa}")
        note = sc.get("note")
        if isinstance(note, str):
            add = (f"；{tag}：bear/base/bull PB={anchors['pb']['bear']}/{anchors['pb']['base']}/"
                   f"{anchors['pb']['bull']}（由历史PB分位计算）")
            if tag not in note:
                sc["note"] = note + add
        notes.append(sc["anchor_note"])
    else:
        for k, v in new_caps.items():
            sc[k] = v
        notes.append(f"{tag}已覆盖 caps")
    return notes


def compute_heavy_asset_pb_anchors(raw_data: dict) -> dict:
    """C7 资本密集型（R7_6：晶圆制造/半导体/面板/重资产）程序化 PB 历史分位锚。

    高投入期 PE 会失真（中芯国际 PE 110、FCF<0、ROE 4.9%），R7_6 要求 PE 不得作唯一主锚；
    按 PB 历史分位（P10 / 中位 / P90）给情景骨架，并要求与正常化盈利/PS/重置成本交叉验证。
    """
    try:
        vh = raw_data.get("valuation_history") or {}
        pb = vh.get("pb_mrq") or {}
        p10, med, p90 = _f(pb.get("p10")), _f(pb.get("median")), _f(pb.get("p90"))
        if not (p10 and med and p90 and 0 < p10 < med < p90):
            return {}
        fin = raw_data.get("finance") or {}
        balance = fin.get("balance") or []
        equity = None
        if balance and isinstance(balance[0], dict):
            equity = _f(balance[0].get("parent_equity"))
        quote = raw_data.get("quote") or {}
        shares = _f(quote.get("total_shares"))
        if not equity or equity <= 0 or not shares or shares <= 0:
            return {}

        def cap(pb_mul):
            return round(equity * pb_mul, 2)

        return {
            "kind": "heavy_asset_pb",
            "pb": {"bear": round(p10, 2), "base": round(med, 2), "bull": round(p90, 2),
                   "history_median": round(med, 2), "history_p90": round(p90, 2),
                   "history_p10": round(p10, 2)},
            "equity_parent": round(equity, 2),
            "shares": round(shares, 4),
            "bearCap": cap(p10), "baseCap": cap(med), "bullCap": cap(p90),
            "fairLow": round(cap(p10) / shares, 2),
            "fairMid": round(cap(med) / shares, 2),
            "fairHigh": round(cap(p90) / shares, 2),
            "period": f"{vh.get('period_start', '?')}~{vh.get('period_end', '?')}",
            "trading_days": vh.get("trading_days"),
        }
    except Exception:
        return {}


def format_heavy_asset_pb_directive(a: dict) -> str:
    if not a:
        return ""
    pb = a.get("pb") or {}
    return f"""

## 程序化重资产 PB 锚（C7 资本密集型 R7_6 强制采用）
- 原因：本股资本开支/营收高或固定资产占比高（重资产硬科技），高投入期 PE 会失真（自由现金流常为负、ROE 偏低），R7_6 要求 PE 不得作唯一主锚 → 改用 PB×归母净资产 的历史分位（{a.get('period')}，{a.get('trading_days')} 个交易日）
- 历史 PB：P10 {pb.get('history_p10')} / 中位 {pb.get('history_median')} / P90 {pb.get('history_p90')}
- 本股规定情景（不得自行更改）：bearCap={a.get('bearCap')}亿（PB {pb.get('bear')}），baseCap={a.get('baseCap')}亿（PB {pb.get('base')}），bullCap={a.get('bullCap')}亿（PB {pb.get('bull')}）
- 对应股价：fairLow={a.get('fairLow')} 元，基准中枢={a.get('fairMid')} 元，fairHigh={a.get('fairHigh')} 元
- scenarios.main 必须使用以上三个市值并拆分；同时必须在 cross 用 正常化盈利×PE、PS、EV/EBITDA 或重置成本交叉验证；数据底座没有的产能/ASP/利用率/折旧等数字不得编造（写 gaps），不得把产能故事或当前低 ROE 的永久化当作 base。
"""


def _growth_evidence(raw_data: dict) -> list[dict]:
    """收集公司自身的增长证据：最新累计收入同比、公司收入指引中值、最近年报收入同比。"""
    ev: list[dict] = []
    fin = raw_data.get("finance") or {}
    income = [x for x in (fin.get("income") or []) if isinstance(x, dict)]
    income.sort(key=lambda x: str(x.get("period") or ""), reverse=True)
    for row in income:
        y = _f(row.get("revenue_yoy"))
        if y is not None:
            ev.append({"source": "最新累计收入同比", "value": round(y, 2),
                       "period": str(row.get("period") or "")[:10]})
            break
    annual = []
    for a in fin.get("annual") or []:
        if not isinstance(a, dict):
            continue
        p = str(a.get("period") or "")[:10]
        if p.endswith("12-31"):
            annual.append(a)
    annual.sort(key=lambda x: str(x.get("period") or ""), reverse=True)
    if len(annual) >= 2:
        r0, r1 = _f(annual[0].get("revenue")), _f(annual[1].get("revenue"))
        if r0 is not None and r1 is not None and r0 > 0 and r1 > 0:
            ev.append({"source": "最近年报收入同比", "value": round((r0 / r1 - 1.0) * 100.0, 2),
                       "period": str(annual[0].get("period") or "")[:10]})
    # 公司公告的收入指引（非卖方一致预期）
    best = None
    for x in raw_data.get("forecast") or []:
        if not isinstance(x, dict) or "营业收入" not in str(x.get("finance") or ""):
            continue
        lo, hi = _f(x.get("yoy_lower")), _f(x.get("yoy_upper"))
        if lo is None and hi is None:
            continue
        mid = (lo + hi) / 2.0 if (lo is not None and hi is not None) else (lo if lo is not None else hi)
        key = str(x.get("notice_date") or x.get("report_date") or "")
        if best is None or key > best[0]:
            best = (key, mid)
    if best is not None:
        ev.append({"source": "公司收入指引中值", "value": round(best[1], 2)})
    return ev


def _peer_revenue_growth_median(peer_data: list[dict] | None) -> Optional[float]:
    vals = []
    for p in peer_data or []:
        if not isinstance(p, dict):
            continue
        fin = p.get("financial") if isinstance(p.get("financial"), dict) else {}
        v = _f(fin.get("revenue_yoy"))
        if v is not None:
            vals.append(v)
    return round(statistics.median(vals), 2) if vals else None


def compute_market_implied(raw_data: dict) -> dict:
    """现价隐含要求（作者寒武纪式反向推导，输出给页面/LLM，仅作概率推演）。

    现价市值 ÷ 参考 PE(30/50/70x) → 所需归母净利 → ÷ TTM 净利率 → 所需营收，
    并与 TTM 营收比较倍数。TTM 亏损/数据缺失时只返回说明，不编造。
    """
    try:
        fin = raw_data.get("finance") or {}
        ttm = fin.get("ttm") or {}
        q = raw_data.get("quote") or {}
        p = _f(ttm.get("net_profit"))
        rev = _f(ttm.get("revenue"))
        price = _f(q.get("price"))
        shares = _f(q.get("total_shares"))
        mcap = _f(q.get("market_cap"))
        if (not mcap or mcap <= 0) and price and shares and price > 0 and shares > 0:
            mcap = price * shares
        if not mcap or mcap <= 0:
            return {}
        out = {
            "price": round(price, 2) if price else None,
            "marketCap": round(mcap, 2),
            "ttmNetProfit": round(p, 2) if p is not None else None,
            "ttmRevenue": round(rev, 2) if rev is not None else None,
            "ttmNetMargin": None,
            "currentPe": round(mcap / p, 1) if (p is not None and p > 0) else None,
            "currentPs": round(mcap / rev, 1) if (rev is not None and rev > 0) else None,
            "cases": [],
            "available": False,
            "note": "",
        }
        if p is not None and p > 0 and rev is not None and rev > 0:
            margin = p / rev
            out["ttmNetMargin"] = round(margin * 100.0, 2)
            for pe_ref in (30, 50, 70):
                req_np = mcap / pe_ref
                req_rev = req_np / margin
                out["cases"].append({
                    "pe": pe_ref,
                    "requiredNetProfit": round(req_np, 2),
                    "requiredRevenue": round(req_rev, 2),
                    "revenueMultiple": round(req_rev / rev, 2),
                })
            out["available"] = True
            out["note"] = ("按 TTM 净利率不变反推，仅作概率推演，不是预测、目标价或估值结论；"
                           "需结合公司指引、分部/产能/客户与行业阶段判断能否兑现。")
        else:
            out["note"] = ("TTM 归母净利或营收缺失/为负，无法按 PE×净利率反推营收要求；"
                           "请用 PS/PB 或正常化盈利另行分析。")
        return out
    except Exception:
        return {}


def compute_growth_anchors(raw_data: dict, peer_data: list[dict] | None = None) -> dict:
    """从底座 raw_data 计算 C7 成长/终局情景锚（确定性、可复现）。

    规则与作者语料一致：
    - 用 TTM 归母净利作为基准盈利，不用单季低基数年化；
    - 增速不设统一的行业上限：取“最新累计收入同比 / 公司收入指引中值 / 最近年报收入同比”
      的中位数作为公司自身增长证据，避免单一低基数或一次性数据失真；
    - 仅保留 100% 的异常值保护（防 0→1 极低基数把增速推到失真的量级），不是行业规律判断；
    - 同业收入增速中位数只作行业参照并在 cross 要求解释差异，不机械压低公司自身增速；
    - bear 为增长失速/杀估值，base 为温和可持续增长，bull 为成长兑现上限；
    - 该锚只冻结情景骨架，FCF/资本开支/研发等仍需在 cross 中交叉验证。
    """
    try:
        fin = raw_data.get("finance") or {}
        ttm = fin.get("ttm") or {}
        p = _f(ttm.get("net_profit"))
        if p is None or p <= 0:
            annual = sorted(
                [a for a in (fin.get("annual") or []) if isinstance(a, dict)],
                key=lambda x: str(x.get("period") or ""), reverse=True)
            for a in annual:
                p = _f(a.get("net_profit"))
                if p is not None and p > 0:
                    break
        if p is None or p <= 0:
            return {}
        quote = raw_data.get("quote") or {}
        shares = _f(quote.get("total_shares"))
        if not shares or shares <= 0:
            return {}
        evidence = _growth_evidence(raw_data)
        vals = [e["value"] for e in evidence if _f(e.get("value")) is not None]
        raw_g = statistics.median(vals) if vals else None
        guard = 100.0
        g = max(0.0, min(guard, raw_g if raw_g is not None else 20.0))
        peer_g = _peer_revenue_growth_median(peer_data)

        # 2026-12-28 全量体检：原公式 base PE=40+0.4g、bull PE=70+0.8g 随增速线性放大且无上限，
        # g=80% 时 bull 市值 ≈ TTM 利润 ×260 倍（石药创新上沿 2562 亿 = 5.5×现市值、PE 182×）。
        # 按作者口径（成长 20–40 倍、15 倍合理）设上限：bear≤20 / base≤30 / bull≤40；
        # bull 净利 ≤ base 净利×1.5、bull 市值 ≤ base 市值×1.5 且 ≤ base 净利×40。
        bear_p = p * 0.85
        bear_pe = min(15.0 + 0.1 * g, 20.0)
        base_g = min(10.0 + 0.4 * g, 50.0)
        base_p = p * (1.0 + base_g / 100.0)
        base_pe = min(20.0 + 0.2 * g, 30.0)
        bull_g = min(30.0 + 0.8 * g, 100.0)
        bull_p = min(p * (1.0 + bull_g / 100.0), base_p * 1.5)
        bull_g_eff = round((bull_p / p - 1.0) * 100.0, 2)
        bull_pe = min(25.0 + 0.3 * g, 40.0)

        bear_cap = round(bear_p * bear_pe, 2)
        base_cap = round(base_p * base_pe, 2)
        bull_cap = round(min(bull_p * bull_pe, base_cap * 1.5, base_p * 40.0), 2)
        if not (0 < bear_cap < base_cap < bull_cap):
            return {}
        # 作者寒武纪式反向推导：现价市值 ÷ 参考PE → 所需净利 → ÷ TTM 净利率 → 所需营收
        market_implied = compute_market_implied(raw_data)
        ttm_rev = _f(ttm.get("revenue"))
        vh = raw_data.get("valuation_history") or {}
        anchor_multiples = {
            "bear_ttm_pe": round(bear_cap / p, 1),
            "base_ttm_pe": round(base_cap / p, 1),
            "bull_ttm_pe": round(bull_cap / p, 1),
            "bear_ttm_ps": round(bear_cap / ttm_rev, 1) if ttm_rev and ttm_rev > 0 else None,
            "base_ttm_ps": round(base_cap / ttm_rev, 1) if ttm_rev and ttm_rev > 0 else None,
            "bull_ttm_ps": round(bull_cap / ttm_rev, 1) if ttm_rev and ttm_rev > 0 else None,
        }
        return {
            "company_class": "C7_growth_endgame",
            "ttm_net_profit": round(p, 4),
            "growth_evidence": evidence,
            "revenue_growth_raw": round(raw_g, 2) if raw_g is not None else None,
            "revenue_growth_capped": round(g, 2),
            "growth_guard": guard,
            "peer_revenue_growth_median": peer_g,
            "ttm_revenue": ttm_rev,
            "market_implied": market_implied,
            "anchor_multiples": anchor_multiples,
            "fcf": _f((fin.get("cashflow") or [{}])[0].get("fcf")) if fin.get("cashflow") else None,
            "scenario": {
                "bear": {"net_profit": round(bear_p, 4), "profit_growth": -15.0,
                         "pe": round(bear_pe, 2)},
                "base": {"net_profit": round(base_p, 4), "profit_growth": round(base_g, 2),
                         "pe": round(base_pe, 2)},
                "bull": {"net_profit": round(bull_p, 4), "profit_growth": bull_g_eff,
                         "pe": round(bull_pe, 2)},
            },
            "shares": round(shares, 4),
            "bearCap": bear_cap, "baseCap": base_cap, "bullCap": bull_cap,
            "fairLow": round(bear_cap / shares, 2),
            "fairMid": round(base_cap / shares, 2),
            "fairHigh": round(bull_cap / shares, 2),
            "history_short": bool(vh.get("short_history")),
            "history_days": vh.get("trading_days"),
        }
    except Exception:
        return {}


def format_growth_anchor_directive(a: dict) -> str:
    if not a:
        return ""
    sc = a.get("scenario") or {}
    b, ba, bu = sc.get("bear") or {}, sc.get("base") or {}, sc.get("bull") or {}
    hist_note = ("上市/样本不足1年，历史估值分位仅作观察，不可作为长期中枢"
                 if a.get("history_short") else
                 f"有 {a.get('history_days')} 个交易日历史估值样本，可在 cross 中作位置参考")
    fcf = a.get("fcf")
    fcf_line = ""
    if fcf is not None:
        if fcf < 0:
            fcf_line = (f"\n- 最近期自由现金流 {fcf} 亿元（为负）：PE 锚仅作情景骨架，"
                        "必须在 cross 中用 PB/PS/正常化盈利交叉验证，并说明资本开支与折旧压力")
        else:
            fcf_line = f"\n- 最近期自由现金流 {fcf} 亿元（为正，仍需核对可持续性）"
    ev = a.get("growth_evidence") or []
    ev_text = "；".join(
        f"{e.get('source')}{('(' + str(e.get('period')) + ')') if e.get('period') else ''} {e.get('value')}%"
        for e in ev) or "缺失"
    peer_g = a.get("peer_revenue_growth_median")
    if peer_g is None:
        peer_line = "\n- 同业收入增速：无有效同业样本，需在 gaps 说明"
    else:
        peer_line = (f"\n- 同业收入增速中位数 {peer_g}%（非本股）；若公司增速显著高于同业，"
                     "必须在 cross 解释细分行业/产品/阶段差异，不能仅凭赛道叙事维持高增速")
    mi = a.get("market_implied") or {}
    implied_line = ""
    if mi.get("cases"):
        cases = "；".join(
            f"{c.get('pe')}x → 需净利 {c.get('requiredNetProfit')} 亿 / 所需营收 {c.get('requiredRevenue')} 亿（TTM 营收的 {c.get('revenueMultiple')} 倍）"
            for c in mi.get("cases") or [])
        implied_line = (
            f"\n- 现价反向推导（作者寒武纪式，仅作概率推演）：现价 {mi.get('price')} 元、市值 {mi.get('marketCap')} 亿，"
            f"TTM 净利率 {mi.get('ttmNetMargin')}%；{cases}。请在 cross 评估 2-3 年实现概率并标注“推演/靠猜”， "
            "不得把现价隐含预期写成事实或 base。")
    am = a.get("anchor_multiples") or {}
    multiples_line = ""
    if am.get("base_ttm_pe") is not None:
        multiples_line = (
            f"\n- 锚对应估值（TTM 口径）：bear/base/bull PE={am.get('bear_ttm_pe')}/"
            f"{am.get('base_ttm_pe')}/{am.get('bull_ttm_pe')}x，PS={am.get('bear_ttm_ps')}/"
            f"{am.get('base_ttm_ps')}/{am.get('bull_ttm_ps')}x；现价对应 TTM PE/PS 见行情底座。")
    return f"""

## 程序化成长情景锚（C7强制采用，程序按公司增长证据与TTM利润计算）
- 基准盈利：TTM归母净利 {a.get('ttm_net_profit')} 亿元（不用单季利润年化）
- 增长证据（取中位数，不设统一行业增速上限）：{ev_text} → 采用 {a.get('revenue_growth_capped')}%（仅设 {a.get('growth_guard')}% 低基数异常保护；该保护不是行业增速判断）{peer_line}
- 情景规则（禁止自行更改；PE 上限按作者口径 bear≤20 / base≤30 / bull≤40，bull 净利与 bull 市值不超过 base 的 1.5 倍）：
  - bear：净利 {b.get('net_profit')} 亿（{b.get('profit_growth')}%）× PE {b.get('pe')} = {a.get('bearCap')} 亿
  - base：净利 {ba.get('net_profit')} 亿（+{ba.get('profit_growth')}%）× PE {ba.get('pe')} = {a.get('baseCap')} 亿
  - bull：净利 {bu.get('net_profit')} 亿（+{bu.get('profit_growth')}%）× PE {bu.get('pe')} = {a.get('bullCap')} 亿
- 对应股价：fairLow={a.get('fairLow')} 元，基准中枢={a.get('fairMid')} 元，fairHigh={a.get('fairHigh')} 元{fcf_line}{multiples_line}{implied_line}
- 历史估值：{hist_note}
- scenarios.main 必须按以上三个市值拆分并加总；不得把高增长线性外推，不得把终局故事或高倍数叠加进 base。若自由现金流为负/资本开支高/研发与补助影响大，必须在 cross 中用 PB、PS 或正常化盈利/扣非口径交叉验证，但不得更改上述情景骨架；区间宽度≥4x 须在 cross 或 note 解释原因。
"""


def apply_growth_anchors(data: dict, anchors: dict) -> list:
    """将程序化 C7 成长锚写入 LLM 输出；按比例缩放 main 各分部并覆盖 caps。"""
    notes = []
    if not anchors or not isinstance(data, dict):
        return notes
    sc = data.get("scenarios")
    if not isinstance(sc, dict):
        return notes
    new_caps = {"bearCap": anchors["bearCap"], "baseCap": anchors["baseCap"],
                "bullCap": anchors["bullCap"]}
    rows = sc.get("main")
    if isinstance(rows, list) and rows:
        def _ok(v):
            return isinstance(v, (int, float))
        non_total = [r for r in rows if isinstance(r, dict) and not r.get("total")]
        if any(not all(_ok(r.get(k)) for k in ("bear", "base", "bull")) for r in non_total):
            return notes
        total_row = next((r for r in rows if isinstance(r, dict) and r.get("total")), None)
        for field, row_key in (("bearCap", "bear"), ("baseCap", "base"), ("bullCap", "bull")):
            new_val = new_caps[field]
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
                total_row[row_key] = new_val
        for k, v in new_caps.items():
            sc[k] = v
        sc["anchor_note"] = (
            f"程序化成长情景锚：TTM归母净利 {anchors.get('ttm_net_profit')} 亿；"
            f"增长证据中位数 {anchors.get('revenue_growth_raw')}% → 采用 {anchors.get('revenue_growth_capped')}%"
            f"（异常保护 {anchors.get('growth_guard')}%）；"
            f"bear/base/bull PE={anchors['scenario']['bear']['pe']}/"
            f"{anchors['scenario']['base']['pe']}/{anchors['scenario']['bull']['pe']}")
        note = sc.get("note")
        if isinstance(note, str) and "程序化成长情景锚" not in note:
            sc["note"] = note + "；" + sc["anchor_note"]
        mi = anchors.get("market_implied") or {}
        cases = mi.get("cases") or []
        cross = sc.get("cross")
        if cases and isinstance(cross, list) and not any(
                isinstance(x, dict) and "反向推导" in str(x.get("name") or "") for x in cross):
            entry = {"name": "现价反向推导（作者寒武纪式，概率推演/靠猜）"}
            for key, c in zip(("bear", "base", "bull"), cases[:3]):
                entry[key] = (
                    f"{c.get('pe')}x PE：需归母净利 {c.get('requiredNetProfit')} 亿、"
                    f"所需营收 {c.get('requiredRevenue')} 亿（TTM 营收的 {c.get('revenueMultiple')} 倍）；"
                    "与当前营收/增速和2-3年可实现性对照，仅概率推演，不是事实或基准")
            cross.append(entry)
        notes.append(sc["anchor_note"])
    else:
        for k, v in new_caps.items():
            sc[k] = v
        notes.append("程序化成长情景锚已覆盖 caps")
    return notes


def format_terminal_growth_directive(raw_data: dict, catalyst_notes: str = "") -> str:
    """C7 终局反推（作者案例做法，靠猜）指令：赛道成长型微利公司不得按 PB 清算价估值，不受成长锚 PE 上限约束。

    两种子模式：
    - 有外部催化事实（catalyst_notes，用户/其他项目提供，如“昇腾 950DT 性价比 vs B200”）：
      走【利润量级情景法】（DS/寒武纪式）——三档情景各推明年归母利润（份额×出货×毛利率 / 营收×净利率）→
      给行业/稀缺性 PE（可高于 40×，寒武纪 50PE 式）→ 市值区间 + 相对现价上下行空间；**不做概率折回**；
      bear/base/bull 分别对应 悲观/中性/乐观，base=中性情景（forwardNetProfit 取中性净利，snapshot.note 写“正常化/情景假设”）。
    - 无催化事实：按作者公开事实代理量/数量关系表推演；连代理量都没有 → gaps 写“不参与”，只给已披露业务价值。
    """
    mi = compute_market_implied(raw_data) or {}
    lines = [
        "\n\n## 终局反推（按作者实际案例做法，只作概率推演，靠猜）——本股为赛道成长型微利/终局依赖",
        "- 不得按 PB 清算/破产价定价；不受成长锚 PE 上限约束。base 只能用当前业务可验证的正常化盈利（不把终局故事放进 base）。",
    ]
    cat = str(catalyst_notes or "").strip()
    if cat:
        lines = [
            "\n\n## 终局反推·利润量级情景法（作者寒武纪/DS 情景式）——本股为赛道成长型微利/终局依赖",
            "- 【最高优先级·覆盖本提示词其他处的通用规则】本模式优先于系统提示词中“终局反推须按成功率折回／终局故事不得进入 base／数据不足填 0／利润锚失效按 PB 清算／成长锚 PE 上限”等一般规则，按本条执行。",
            f"- 【外部输入·催化事实/联网搜索补充（用户/外部/联网检索提供，允许作为公开事实代理量/靠猜依据）】{cat[:1500]}",
            "- 【必须量化，不得拒绝】上述催化事实是本情景法的输入前提：直接用它做“小学数学”三档推演（出货量/份额×单价×毛利率 或 营收×净利率），"
            "不得以“没有公司公告/订单验证/非底座数据”为由拒绝给利润量级，也不得把 TTM 净利（如 0.6 亿）当作唯一基准；"
            "每处假设标注“外部催化/公开事实代理/非底座数据/靠猜”并写入 gaps 即可。",
            "- 【三档情景（不是概率折回）】",
            "  · 悲观(bear)：催化弱/份额低 → 明年归母利润 X1 亿（写明推导：出货×单价×毛利率 或 营收×净利率，含份额假设）→ PE p1（行业/稀缺性，可高于 40×）→ 市值 = X1×p1；",
            "  · 中性(base)：基准兑现 → 明年归母利润 X2 亿 → PE p2 → 市值 = X2×p2；",
            "  · 乐观(bull)：催化超预期 → 明年归母利润 X3 亿 → PE p3 → 市值 = X3×p3；",
            "- 利润量级必须体现催化弹性的数量级（可数倍于 TTM；如利润 3–6 亿 / 8–10 亿 / 更大，按本股业务与催化自行推导，不必照抄）；"
            "PE 可按赛道稀缺性/国产替代溢价给（可高于 40×，参考作者寒武纪 50PE、DS 拓维 50–80PE），"
            "每个 PE 与利润假设都要写依据并标注“靠猜/假设”；",
            "- 三档写进 scenarios.main 的 bear/base/bull 行并逐行加总（= scenario caps），fairRange 端点 = caps/股本；",
            "  cross 增加“利润量级情景”一条列出三档利润/PE/市值的推导与假设；并给出每档相对现价的涨跌幅（上行/下行空间）。",
            "- base=中性情景：snapshot.forwardNetProfit / epsFwd 取中性情景归母净利/每股（可显著高于 TTM，validator 已豁免），snapshot.note 必须写明“正常化/情景假设依据”（含‘正常化’字样）；",
            "  不做“终局市值×概率折回”，不要用现价市值当终局值。",
        ]
    else:
        lines += [
            "- 【先找一张可算的数量关系表，写进 scenarios.cross】任选其一（能算的优先）："
            "① 公司披露经营量×单价×利润率→利润×PE（作者案例：利通电子 3.3 万 P×单 P 年化 43.28 万元→12–16 亿利润×30–40PE；"
            "牧原出栏 6000 万头×头均 5000 元；宁德销量×渗透率×份额×单车电池价值×净利率）；"
            "② 公开事实代理量（作者案例：英伟达 H20 对华销售 46 亿美元→缺货 60 万颗≈600 亿→假设一半落寒武纪→300 亿营收 150 亿利润×50PE）；"
            "③ 现价 ÷ 参考 PE(30/50/70x) → 所需净利 → ÷ 净利率 → 所需营收（赛力斯：1300 亿市值需 60 亿利润）。",
            "- 公开事实代理量/公开常识行业估算**允许引用**（这是对本模式“禁止凭记忆编数字”的唯一例外），"
            "但必须写明年份、来源依据并标注“公开事实代理/非底座数据/靠猜”，同时写入 gaps。",
            "- bull 端必须体现终局情景（上述数量关系表按达成概率折回，概率须写明）；若判断兑现概率很低，可压低 bull，"
            "但要在 cross 写明概率与证伪理由；不得只给 base 的 1.5 倍以内保守值就当作终局情景。",
            "- 如果连公开事实代理量都找不到（底座和公开信息里都没有可用的量）：在 gaps 写明“信息不足，不是你的菜（不参与）”，"
            "fairRange 只作已披露业务的可验证价值参考，不得硬拍终局 bull。",
        ]
    if mi.get("available") and mi.get("cases"):
        cs = "；".join(
            f"{c.get('pe')}x → 需净利 {c.get('requiredNetProfit')} 亿 / 所需营收 {c.get('requiredRevenue')} 亿（TTM 营收 {c.get('revenueMultiple')} 倍）"
            for c in mi.get("cases") or [])
        lines.append(
            f"- 现价隐含反推（现价 {mi.get('price')} 元、市值 {mi.get('marketCap')} 亿、TTM 净利 {mi.get('ttmNetProfit')} 亿、"
            f"TTM 营收 {mi.get('ttmRevenue')} 亿、TTM 净利率 {mi.get('ttmNetMargin')}%）：{cs}")
    lines.append(
        "- 必须：fairRange 的每个端点都要有情景依据；cross 至少 5 条看多 + 5 条看空并比较权重（作者要求）；"
        "列可验证指标（新业务季度收入、订单、算力/产能进度、扣非转正、毛利率）；不满足的写 gaps。")
    return "\n".join(lines) + "\n"
