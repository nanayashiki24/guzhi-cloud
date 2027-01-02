# -*- coding: utf-8 -*-
"""V4 Stage 0 全景无偏原始数据档案（0 LLM，0 新增 HTTP）。

`build_full_spectrum_dossier(raw_data, profile, forensics, peer_data=None, max_chars=4200)`
把底座、5 年年报 + 单季差分、3 年产品/境内外分部轨迹、利润纯度三拆、四费/减值、
扣永续债普通股权益、扣合同负债真实负债率、CapEx 吞噬率、3 年毛利轨迹、
应收存货与营收背离、现价隐含利润锚、定期报告直抽三表与公告摘录、同业实时估值
拼成约 4200 字全景文档，供 Stage 1 `feature_investigator` / Stage 3 `model_synthesizer`
以及主文 writer 作为唯一事实底稿。所有段均为原始事实摘录，不做行业硬编码判断。
"""
from __future__ import annotations

import json
import math
from typing import Optional


def _f(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _fmt(v, nd=1):
    if v is None:
        return "—"
    if isinstance(v, bool):
        return str(v)
    x = _f(v)
    if x is None:
        return str(v)
    if abs(x - round(x)) < 1e-6 and abs(x) >= 10:
        return str(int(round(x)))
    return f"{x:.{nd}f}".rstrip("0").rstrip(".")


def _short_list(xs, n=6):
    return "、".join(str(x) for x in (xs or [])[:n] if x is not None)


def _forensics_v4_lines(fx: dict) -> str:
    if not isinstance(fx, dict):
        return ""
    bits = []
    oe = _f(fx.get("ordinaryParentEquity"))
    pe = _f(fx.get("parentEquity"))
    ot = _f(fx.get("otherEquityTool"))
    if oe is not None:
        bits.append(f"普通股归母权益 {_fmt(oe)} 亿（归母权益 {_fmt(pe)} 亿 − 其他权益工具/永续债 {_fmt(ot)} 亿）")
    if fx.get("exContractDebtRatio") is not None:
        bits.append(f"扣合同负债真实负债率 {round(float(fx['exContractDebtRatio']) * 100, 1)}%")
    if fx.get("capexToOcf5y") is not None:
        bits.append(f"近5年累计CapEx {_fmt(fx.get('capexSum5y'))} 亿 / 累计OCF {_fmt(fx.get('ocfSum5y'))} 亿 = 吞噬率 {round(float(fx['capexToOcf5y']) * 100, 1)}%")
    gm = fx.get("gm3yTrajectory") if isinstance(fx.get("gm3yTrajectory"), dict) else {}
    if gm.get("values"):
        bits.append(
            f"毛利率轨迹 {list(zip(gm.get('periods') or [], [round(x, 1) for x in (gm.get('values') or [])]))}，"
            f"斜率 {_fmt(gm.get('slope_pp_per_year'))}pp/年，极差 {_fmt(gm.get('range_pp'))}pp，"
            f"连续3年单调下滑={gm.get('monotonic_decline_3y')}（累计 {_fmt(gm.get('decline_3y_pp'))}pp）"
        )
    ar = fx.get("arInvVsRevDivergence") if isinstance(fx.get("arInvVsRevDivergence"), dict) else {}
    if ar.get("ar_inv_yoy") is not None:
        bits.append(f"应收+存货同比 {ar.get('ar_inv_yoy')}% vs 营收同比 {ar.get('rev_yoy')}%，背离 {ar.get('divergence_pp')}pp")
    pp = fx.get("profitPurity") if isinstance(fx.get("profitPurity"), dict) else {}
    if pp:
        bits.append(
            f"利润纯度三拆（TTM归母口径，最新报告期{pp.get('period') or '—'}，YTD={pp.get('periodMonths') or '—'}个月仅作结构占比诊断）："
            f"TTM归母 {_fmt(pp.get('baseProfitTTM'))} 亿，扣联营/噪音后核心经营归母利润约 {_fmt(pp.get('coreAdjustedProfit'))} 亿；"
            f"联营合营收益TTM {_fmt(pp.get('associateJointIncome'))} 亿（占TTM归母 {_fmt(pp.get('associateShareOfProfit'), 1)}%）；"
            f"非经常/公允/处置/补助噪音TTM {_fmt(pp.get('nonRecurringNoise'))} 亿"
        )
    if fx.get("top5CustomerPct") is not None:
        bits.append(f"前五大客户销售占比 {_fmt(fx.get('top5CustomerPct'))}%")
    if fx.get("ocfTTM") is not None:
        bits.append(f"经营现金流TTM {_fmt(fx.get('ocfTTM'))} 亿")
    ex = fx.get("expenseBreakdown") if isinstance(fx.get("expenseBreakdown"), dict) else {}
    if ex:
        bits.append(
            f"费用与减值（{ex.get('period') or '—'}）：销售 {_fmt(ex.get('sale_expense'))} 亿({_fmt(ex.get('sale_expense_ratio'), 1)}%)、"
            f"管理 {_fmt(ex.get('manage_expense'))} 亿({_fmt(ex.get('manage_expense_ratio'), 1)}%)、"
            f"研发 {_fmt(ex.get('research_expense'))} 亿({_fmt(ex.get('research_expense_ratio'), 1)}%)、"
            f"财务 {_fmt(ex.get('finance_expense'))} 亿({_fmt(ex.get('finance_expense_ratio'), 1)}%)；"
            f"资产减值 {_fmt(ex.get('asset_impairment_loss'))} 亿、信用减值 {_fmt(ex.get('credit_impairment_loss'))} 亿、"
            f"公允价值变动 {_fmt(ex.get('fairvalue_change_income'))} 亿、处置收益 {_fmt(ex.get('asset_disposal_income'))} 亿、其他收益 {_fmt(ex.get('other_income'))} 亿"
        )
    anchors = fx.get("marketImpliedAnchors") if isinstance(fx.get("marketImpliedAnchors"), dict) else {}
    if anchors:
        pb = anchors.get("pb") if isinstance(anchors.get("pb"), dict) else {}
        bits.append(
            f"现价隐含利润要求（总市值 {_fmt(anchors.get('marketCap'))} 亿）：10x需{_fmt(anchors.get('implied_net_profit_10x'))}亿 / "
            f"15x需{_fmt(anchors.get('implied_net_profit_15x'))}亿 / 20x需{_fmt(anchors.get('implied_net_profit_20x'))}亿 / 30x需{_fmt(anchors.get('implied_net_profit_30x'))}亿；"
            f"PB {_fmt(pb.get('current'), 2)}（近8年区间 p10 {_fmt(pb.get('p10'), 2)} / 中位 {_fmt(pb.get('median'), 2)} / p90 {_fmt(pb.get('p90'), 2)}，分位 {_fmt(pb.get('percentile_in_p10_p90'), 1)}）"
        )
    rvt = fx.get("reverseValuationTension") if isinstance(fx.get("reverseValuationTension"), dict) else {}
    if rvt.get("histPeakProfit5y"):
        bits.append(
            f"历史5年峰值归母净利 {_fmt(rvt.get('histPeakProfit5y'))} 亿（{rvt.get('peakYear') or '—'}），"
            f"现价15x隐含净利相当于历史峰值的 {_fmt(rvt.get('implied15xVsHistPeak'), 2)} 倍"
            f"（25x相当于 {_fmt(rvt.get('implied25xVsHistPeak'), 2)} 倍）；历史5年最高营收 {_fmt(rvt.get('histPeakRevenue5y'))} 亿"
        )
    dq = fx.get("dividendQuality") if isinstance(fx.get("dividendQuality"), dict) else {}
    if dq:
        bits.append(
            f"股息质量：清洗后股息率 {_fmt(dq.get('dividendYieldClean'))}%、停分红={dq.get('dividendSuspended')}、"
            f"3年FCF分红覆盖 {_fmt(dq.get('fcfDividendCoverage3y'), 2)}、真类债资格={dq.get('trueDividendBondEligible')}"
            + (f"（{dq.get('note')}）" if dq.get("note") else "")
        )
    dbe = fx.get("dynamicBookEquity") if isinstance(fx.get("dynamicBookEquity"), dict) else {}
    if dbe:
        bits.append(
            f"动态普通股权益锚：最新两单季年化归母 {_fmt(dbe.get('latest2qAnnualizedNp'))} 亿、"
            f"失血修正权益 {_fmt(dbe.get('erosionAdjustedEquity'))} 亿、现金利润增厚占比 {_fmt(dbe.get('cashProfitAccretionPct'))}%"
        )
    return "；".join(bits)


def _segment_lines(raw_data: dict) -> str:
    sd = raw_data.get("segment_detail") or {}
    if not isinstance(sd, dict):
        return ""
    parts = []
    hist = sd.get("segment_history") or []
    for h in hist[:3]:
        if not isinstance(h, dict):
            continue
        items = []
        for it in (h.get("items") or [])[:6]:
            if isinstance(it, dict):
                items.append(
                    f"{it.get('item')}(收入{_fmt(it.get('revenue'))}亿,占{_fmt(it.get('revenue_pct'))}%,毛利率{_fmt(it.get('gross_margin'))}%,同比{_fmt(it.get('revenue_yoy'))}%)"
                )
        if items:
            parts.append(f"[{h.get('period')} {h.get('kind') or '产品'}] " + " | ".join(items))
    rg_hist = sd.get("region_history") or []
    for rh in rg_hist[:3]:
        if isinstance(rh, dict) and rh.get("items"):
            items = []
            for it in (rh.get("items") or [])[:6]:
                items.append(f"{it.get('item')}(占{_fmt(it.get('revenue_pct'))}%,同比{_fmt(it.get('revenue_yoy'))}%,毛利率{_fmt(it.get('gross_margin'))}%)")
            parts.append(f"[{rh.get('period')} 地区] " + " | ".join(items))
    rs = sd.get("region_split")
    if isinstance(rs, dict):
        dom = rs.get("domestic") or {}
        ovs = rs.get("overseas") or {}
        parts.append(
            f"[境内外分化 {rs.get('period')}] 境内占{_fmt(rs.get('domestic_pct'))}%（同比{_fmt(dom.get('revenue_yoy'))}%,毛利率{_fmt(dom.get('gross_margin'))}%）；"
            f"境外占{_fmt(rs.get('overseas_pct'))}%（同比{_fmt(ovs.get('revenue_yoy'))}%,毛利率{_fmt(ovs.get('gross_margin'))}%）；"
            f"毛利率差 {_fmt(rs.get('gm_gap_pp'))}pp，增速差 {_fmt(rs.get('overseas_yoy_minus_domestic_yoy'))}pp"
        )
    return "；".join(parts)


def _report_tables_and_announcements(raw_data: dict, limit: int = 1600) -> str:
    parts = []
    rt = raw_data.get("_report_tables") if isinstance(raw_data.get("_report_tables"), dict) else {}
    if rt:
        vp = rt.get("volume_price") or []
        if vp:
            parts.append("定期报告/经营公告《产销量表》直抽：" + "；".join(
                f"{x.get('item')}(产量{_fmt(x.get('production'))},销量{_fmt(x.get('sales'))},{x.get('raw_unit') or ''},库存{_fmt(x.get('inventory'))},销量同比{_fmt(x.get('sales_yoy_pct'))}%)"
                for x in vp[:5] if isinstance(x, dict)
            ))
        subs = rt.get("subsidiaries") or []
        if subs:
            parts.append("《主要控股参股公司分析》直抽：" + "；".join(
                f"{s.get('name')}(持股{_fmt(s.get('holding_pct'))}%,营收{_fmt(s.get('revenue_yi'))}亿,净利{_fmt(s.get('net_profit_yi'))}亿)"
                for s in subs[:5] if isinstance(s, dict)
            ))
        if rt.get("loss_drag_parent_yi"):
            parts.append(f"亏损子公司权益拖累合计 {_fmt(rt.get('loss_drag_parent_yi'))} 亿元")
        if rt.get("restricted_cash_yi") is not None:
            parts.append(f"受限货币资金 {_fmt(rt.get('restricted_cash_yi'))} 亿元")
        if rt.get("inventory_pileup_items"):
            parts.append("库存压货信号：" + "、".join(str(x) for x in rt.get("inventory_pileup_items")[:5]))
        cs = rt.get("customer_supplier") if isinstance(rt.get("customer_supplier"), dict) else {}
        if cs.get("top5_customer_pct") is not None:
            parts.append(f"客户集中度：前五名客户占年度销售总额 {_fmt(cs.get('top5_customer_pct'))}%"
                         + (f"、第一大客户 {_fmt(cs.get('top1_customer_pct'))}%" if cs.get("top1_customer_pct") is not None else "")
                         + (f"、前五名供应商采购占比 {_fmt(cs.get('top5_supplier_pct'))}%" if cs.get("top5_supplier_pct") is not None else ""))
        bo = rt.get("backlog_orders") if isinstance(rt.get("backlog_orders"), dict) else {}
        if bo.get("backlog_yi") is not None or bo.get("new_orders_yi") is not None:
            parts.append(f"订单锚：在手订单 {_fmt(bo.get('backlog_yi'))} 亿元、新签订单 {_fmt(bo.get('new_orders_yi'))} 亿元"
                         + (f"（{bo.get('delivery_cycle_hint')}）" if bo.get("delivery_cycle_hint") else ""))
        cm = rt.get("capacity_monthly") if isinstance(rt.get("capacity_monthly"), dict) else {}
        if cm.get("design_capacity") is not None or cm.get("capacity_utilization_pct") is not None or cm.get("under_construction_capacity") is not None:
            parts.append(f"产能锚：设计产能 {_fmt(cm.get('design_capacity'))}{cm.get('design_capacity_unit') or ''}、"
                         f"产能利用率 {_fmt(cm.get('capacity_utilization_pct'))}%、在建产能 {_fmt(cm.get('under_construction_capacity'))}{cm.get('under_construction_unit') or ''}")
        mb = cm.get("monthly_brief") if isinstance(cm.get("monthly_brief"), dict) else {}
        if mb.get("volume") is not None or mb.get("avg_price") is not None:
            parts.append(f"月度经营简报（{mb.get('period') or ''}）：销量 {_fmt(mb.get('volume'))}{mb.get('volume_unit') or ''}、"
                         f"销售均价 {_fmt(mb.get('avg_price'))}{mb.get('price_unit') or ''}"
                         + (f"、累计销量 {_fmt(mb.get('cumulative_volume'))}{mb.get('cumulative_volume_unit') or ''}" if mb.get("cumulative_volume") is not None else ""))
    anns = raw_data.get("announcements") or []
    if anns:
        snippets = []
        for a in anns[:4]:
            if not isinstance(a, dict):
                continue
            title = str(a.get("title") or "")[:46]
            txt = " ".join(str(a.get("text") or "").split())[:240]
            snippets.append(f"[{a.get('date')}]{title}：{txt}")
        if snippets:
            parts.append("近 180 天公告摘录：" + " ∥ ".join(snippets))
    out = "；".join(parts)
    return out[:limit]


def _peer_lines(peer_data: list) -> str:
    rows = []
    for p in (peer_data or [])[:6]:
        if not isinstance(p, dict):
            continue
        nm = p.get("name")
        if not nm:
            continue
        fin = p.get("financial") if isinstance(p.get("financial"), dict) else {}
        bits = []
        if p.get("pe_ttm") is not None:
            bits.append(f"PE {_fmt(p.get('pe_ttm'))}")
        if p.get("pb") is not None:
            bits.append(f"PB {_fmt(p.get('pb'), 2)}")
        if fin.get("roe") is not None:
            bits.append(f"ROE {_fmt(fin.get('roe'))}%")
        if fin.get("gross_margin") is not None:
            bits.append(f"毛利率 {_fmt(fin.get('gross_margin'))}%")
        if fin.get("revenue_yoy") is not None:
            bits.append(f"营收同比 {_fmt(fin.get('revenue_yoy'))}%")
        if bits:
            rows.append(f"{nm}:" + "/".join(bits))
    return "；".join(rows[:6])


def build_full_spectrum_dossier(raw_data: dict, profile=None, forensics: Optional[dict] = None,
                                peer_data: Optional[list] = None, max_chars: int = 4200) -> str:
    """构造 V4 全景企业档案（约 4200 字）。所有内容来自 raw_data/forensics 的原始事实，不含行业硬编码判断。"""
    raw_data = raw_data if isinstance(raw_data, dict) else {}
    fx = forensics or {}
    lines = []
    # 1) 复用 build_base_summary 作为骨架（公司/行业/主营/行情/TTM/5年年报/5单季/分部/预告/资产负债）
    try:
        from .deconstructor import build_base_summary
        base_s = build_base_summary(raw_data, profile, fx)
        lines.append(base_s[:1900])
    except Exception:
        p = raw_data.get("profile") or {}
        q = raw_data.get("quote") or {}
        lines.append(f"公司：{raw_data.get('name')}（{raw_data.get('code')}），行业：{p.get('industry') or ''}；"
                     f"现价{_fmt(q.get('price'))}元，总市值{_fmt(q.get('market_cap'))}亿，PE(TTM){_fmt(q.get('pe_ttm'))}，PB{_fmt(q.get('pb'),2)}")
    # 2) 近 6 个真实单季（补充到上面 5 个之外）
    qs = ((raw_data.get("finance") or {}).get("quarterly") or [])[:6]
    if qs:
        lines.append("单季序列（营收/营收同比/归母/扣非同比/单季毛利率%）：" + "；".join(
            f"{x.get('quarter')}:{_fmt(x.get('revenue'))}/{_fmt(x.get('revenue_yoy_q'))}/{_fmt(x.get('net_profit'))}/{_fmt(x.get('deduct_yoy_q'))}/{_fmt(x.get('gross_margin'))}"
            for x in qs if isinstance(x, dict)))
    # 3) V4 普适会计事实
    v4 = _forensics_v4_lines(fx)
    if v4:
        lines.append("【V4会计事实】" + v4)
    # 4) 3 年分部 + 境内外
    seg_s = _segment_lines(raw_data)
    if seg_s:
        lines.append("【分部轨迹】" + seg_s[:1100])
    # 5) 三表直抽 + 公告
    rt_s = _report_tables_and_announcements(raw_data, limit=1200)
    if rt_s:
        lines.append("【公告/附注直抽】" + rt_s)
    # 6) 同业实时估值
    pl = _peer_lines(peer_data or raw_data.get("peer_data") or [])
    if pl:
        lines.append("【同业实时估值】" + pl)
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars]
    return out
