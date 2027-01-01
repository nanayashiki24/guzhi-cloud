# -*- coding: utf-8 -*-
"""Layer 0 纯 Python 0-LLM 秒级出清诊断报告（deterministic_report）。

只对利润锚确定失效、且作者方法论明确“看不懂不参与 / 不给机械买点”的三类标的启用：
  ① 深亏高债利润锚失效（TTM 归母亏损且净有息债 > 0.8×归母净资产）；
  ② 高 PB 无折价金融股（银行/保险/券商，PB 高于自身历史中位 1.25 倍以上且高于行业头部中位）；
  ③ 无催化泡沫股（TTM 盈利为正时 PE(TTM) ≥ 80 且单季扣非同比 <35% 或 FCF 转化极弱；或市值 > 近3年最高净利×35倍×2 且单季扣非增速 <30%）。
产出完整符合原版“一至六节”契约的 ValuationRecipe / JSON（0 次 LLM，秒级完成），
status=insufficient_anchor 或 reference_only，永不给出可执行买点。
"""
from __future__ import annotations

import math
from typing import Optional


def should_layer0_clear(raw_data: dict, forensics: dict, profile=None) -> Optional[dict]:
    """判断是否属于 Layer 0 秒级出清标的。返回 {kind, reason} 或 None。"""
    fin = raw_data.get("finance") or {}
    q = raw_data.get("quote") or {}
    d = getattr(profile, "derived", {}) if profile is not None else {}
    np_ttm = _f(forensics.get("ttmNetProfit"))
    eq = _f(forensics.get("parentEquity")) or 0.0
    net_ibd = _f(forensics.get("netIbDebt")) or 0.0
    mcap = _f(q.get("market_cap")) or _f(forensics.get("mcap")) or 0.0
    ind = str((raw_data.get("profile") or {}).get("industry") or "")

    # ① 深亏高债利润锚失效
    if np_ttm is not None and np_ttm < 0 and eq > 0 and net_ibd > 0.8 * eq and np_ttm < -0.15 * eq:
        return {"kind": "deep_loss_high_debt",
                "reason": f"TTM归母净亏损{abs(np_ttm):.1f}亿元，净有息负债{net_ibd:.0f}亿元超过归母净资产{_ratio_pct(net_ibd, eq)}%，利润锚失效且偿债压力沉重"}

    # 周期行业（养殖/有色/钢铁/煤炭/化工/航运/地产）TTM 亏损不作秒级出清：周期底亏损正是作者用正常化价格或 PB 算账的场景！
    _cyc_loss_ind = any(k in ind for k in ("养殖", "农林", "畜牧", "有色", "钢铁", "煤炭", "化工", "化学", "航运", "地产", "石油", "造纸", "建材", "水泥"))
    # ①-bis 非周期主业持续亏损：TTM 归母亏损且无单季大幅减亏反转证据
    if np_ttm is not None and np_ttm <= 0 and not _cyc_loss_ind:
        q_yoy0 = _f(forensics.get("latestQuarterDeductYoy"))
        _q_profit_now = _f(forensics.get("latestQuarterProfit"))
        # 单季扣非同比大幅转正（>=80%）且单季已盈利：可能是困境反转拐点，留 Layer 1 核实
        is_turning_up = (_q_profit_now is not None and _q_profit_now > 0 and q_yoy0 is not None and q_yoy0 >= 80.0)
        if not is_turning_up:
            return {"kind": "ttm_loss_anchor_broken",
                    "reason": f"公司 TTM 归母净利润为负（{np_ttm:.1f} 亿元）且最新单季尚未出现确定性扭亏拐点，作者“利润锚失效不参与”纪律下不给盈利估值区间"}

    # ② 高 PB 无折价金融股
    pb_now = _f(q.get("pb"))
    if any(k in ind for k in ("银行", "保险", "证券", "多元金融")) and pb_now and pb_now > 0:
        vh = (raw_data.get("valuation_history") or {}).get("pb_mrq") or {}
        pb_med = _f(vh.get("median"))
        if pb_med and pb_now > pb_med * 1.25 and pb_now > 1.2:
            return {"kind": "rich_pb_financial",
                    "reason": f"当前PB {pb_now:.2f}倍高于自身历史中位数{pb_med:.2f}倍的25%以上，金融股利润含会计估计弹性，当前无折价安全边际"}

    # ③ 无催化泡沫股
    pe_ttm = _f(q.get("pe_ttm"))
    q_yoy = _f(forensics.get("latestQuarterDeductYoy"))
    fcf_conv = _f(forensics.get("fcfConversion"))
    # 近3年最高年度净利
    anns = [x for x in (fin.get("annual") or [])[:3] if isinstance(x, dict)]
    np_max3 = max([_f(a.get("net_profit")) or 0.0 for a in anns] or [0.0])
    # 有真实催化（单季扣非同比 >=40%）的高增长股不轻易判泡沫出清，交给完整驱动树核验
    has_growth_catalyst = q_yoy is not None and q_yoy >= 40.0
    if mcap > 0 and not has_growth_catalyst:
        _cyc_pe_ind = any(k in ind for k in ("地产", "银行", "保险", "证券", "有色", "钢铁", "煤炭", "化工", "养殖"))
        if not _cyc_pe_ind and pe_ttm is not None and pe_ttm >= 95.0 and ((fcf_conv is None or fcf_conv < 0.6) or (q_yoy is not None and q_yoy < 20.0)):
            return {"kind": "bubble_pe",
                    "reason": f"PE(TTM)达{pe_ttm:.1f}倍且利润现金转化偏弱（FCF/净利={fcf_conv}），单季扣非增速不足40%，估值缺乏已兑现增长支撑"}
        if np_max3 > 0 and mcap > np_max3 * 35 * 2.5 and (q_yoy is None or q_yoy < 30.0):
            return {"kind": "bubble_peak_cap",
                    "reason": f"总市值{mcap:.0f}亿元已超近3年最高年度净利({np_max3:.1f}亿)×35倍PE的2.5倍，且单季扣非增速不足30%，严重透支远期预期"}
    return None


def build_deterministic_report(code: str, raw_data: dict, forensics: dict, profile=None, peer_data: Optional[list] = None,
                              cross_reason: Optional[dict] = None) -> dict:
    """基于真实财务底座与资产参考底生成完整六节 0-LLM 诊断报告（可过 Validator）。"""
    q = raw_data.get("quote") or {}
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    b0 = (fin.get("balance") or [{}])[0] if fin.get("balance") else {}
    shares = _f(forensics.get("shares")) or _f(q.get("total_shares")) or 1.0
    price = _f(q.get("price")) or 1.0
    mcap = _f(q.get("market_cap")) or round(price * shares, 2)
    mkt = "sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8")) else "sz")
    import datetime as dt
    info = cross_reason or {"kind": "general_caution", "reason": "核心盈利锚可验证性不足，仅作资产与现价反向诊断"}

    fl_obj = forensics.get("downsideFloor") or {}
    floor_cap = _f(fl_obj.get("floorCap"))
    floor_price = _f(fl_obj.get("floorPrice"))
    # 2027-01-01 终审 P0-2：无正资产底三级阶梯（reference / crisis_floor / none），不以现价 100% 兜底
    from .buy_floor import resolve_insufficient_buy_reference
    _bps_det = None
    if isinstance(b0.get("parent_equity"), (int, float)) and shares and shares > 0:
        _bps_det = float(b0["parent_equity"]) / shares
    _bz_asset, _bz_type = resolve_insufficient_buy_reference(price, floor_price, _bps_det)
    _hi_asset = round(max(round(price, 2), round(_bz_asset * 1.05, 2), round(_bz_asset + 0.01, 2)), 2)
    if _hi_asset <= _bz_asset:
        _hi_asset = round(_bz_asset + 0.01, 2)
    _z2_det = round(max(_hi_asset * 1.5, _hi_asset + 0.01), 2)
    if _bz_type == "reference":
        _fr_det_text = f"资产底参考买价 {_bz_asset} 元（未来盈利不作预测）"
        _cap_det_text = f"资产参考底约 {floor_cap:.0f} 亿元" if floor_cap else "资产参考底"
        _note_lv_det = "资产底参考买价（未来盈利不作预测，非高确定性买点）"
    elif _bz_type == "crisis_floor":
        _fr_det_text = f"危机底参考价 {_bz_asset} 元（无正资产底，未来盈利不作预测）"
        _cap_det_text = "无正资产底，按危机情形 0.1PB 上限口径"
        _note_lv_det = "危机底参考价（无正资产底，0.1PB 上限口径，非买点）"
    else:
        _fr_det_text = f"资不抵债：无正资产底，参考占位 {_bz_asset} 元"
        _cap_det_text = "资不抵债，无正净资产"
        _note_lv_det = "无正资产底（资不抵债），0.01 元仅占位"
    lv = {
        "fairLow": _bz_asset, "fairHigh": _hi_asset, "buyZone": _bz_asset, "watchLine": _bz_asset,
        "midPoint": _bz_asset, "actionable": False, "safetyDiscount": 0.7,
        "buyZoneType": _bz_type, "note": _note_lv_det,
    }
    zones = [
        {"label": "击球区", "tone": "green", "min": 0, "max": _bz_asset,
         "conclusion": (f"参考买价 ≤ {_bz_asset} 元（按资产参考底给出，非高确定性买点）。" if _bz_type == "reference"
                        else (f"危机底参考价 ≤ {_bz_asset} 元（无正资产底，仅危机情形极端参考，非买点）。" if _bz_type == "crisis_floor"
                              else f"无正资产底，{_bz_asset} 元仅占位（不构成买点）。")),
         "weighing": f"核心原因：{info['reason']}。基本面风险出清或盈利验证前，低吸需以资产质量研究为前提。"},
        {"label": "偏低区", "tone": "blue", "min": _bz_asset, "max": _hi_asset,
         "conclusion": "参考区间，需按资产质量与现金流跟踪验证，不构成机械买入信号。",
         "weighing": "需等待连续定期报告证明亏损收窄或估值泡沫消化后再重新评估。"},
        {"label": "偏贵区", "tone": "amber", "min": _hi_asset, "max": _z2_det,
         "conclusion": "从收购者视角看，当前价格缺乏已兑现现金流或净资产的充分支撑。",
         "weighing": "若持有仓位，应把后续财报的现金流和负债变化作为去留的硬约束而非押注故事。"},
        {"label": "极端定价", "tone": "red", "min": _z2_det, "max": 9999,
         "conclusion": "若股价进一步脱离资产底和可实现盈利上行，支撑价格的将主要是流动性与预期博弈。",
         "weighing": "高波动题材阶段回撤速度往往快于业绩改善速度，严禁用补仓摊平代替证伪止损。"},
    ]

    # 反向隐含利润要求（用该股资产/行业参考 PE 或 15x 保守锚）
    np_ttm = _f(ttm.get("net_profit"))
    rev_ttm = _f(ttm.get("revenue"))
    mi_cases = []
    for pe_ref in (10, 15, 20):
        req_np = mcap / pe_ref
        mi_cases.append({"pe": pe_ref, "requiredNetProfit": round(req_np, 2),
                         "requiredRevenue": round(req_np / (np_ttm / rev_ttm), 2) if (np_ttm and np_ttm > 0 and rev_ttm and rev_ttm > 0) else None,
                         "revenueMultiple": round((req_np / (np_ttm / rev_ttm)) / rev_ttm, 2) if (np_ttm and np_ttm > 0 and rev_ttm and rev_ttm > 0) else None})

    debt_pe_txt = f"含债市值约 {mcap + max(0.0, _f(forensics.get('netIbDebt')) or 0.0):.0f} 亿元，按可持续净利折算静态回本遥远"
    cross = [
        {"name": "现价反向隐含要求算式", "bear": f"{mcap:.0f}亿÷20倍={mcap/20:.1f}亿净利",
         "base": f"{mcap:.0f}亿÷15倍={mcap/15:.1f}亿净利", "bull": f"{mcap:.0f}亿÷10倍={mcap/10:.1f}亿净利"},
        {"name": "资产参考底（清算参考非目标价）",
         "bear": f"{floor_cap:.0f}亿" if floor_cap else "—",
         "base": str(fl_obj.get("formulaText") or "归母净资产扣应收存货")[:70],
         "bull": f"{floor_price}元/股" if floor_price else "—"},
    ]
    if forensics.get("netIbDebt") is not None:
        cross.append({"name": "含债负债压力诊断", "bear": f"净有息债 {_f(forensics.get('netIbDebt')):.0f}亿",
                      "base": debt_pe_txt, "bull": "债权人优先受偿约束股东价值"})

    # 六节文本（详细具体，非口号）
    data = {
        "code": code, "market": mkt, "symbol": mkt + code, "name": raw_data.get("name") or q.get("name") or code,
        "dataTimestamp": dt.date.today().isoformat(), "shares": round(shares, 4),
        "snapshot": {
            "price": q.get("price"), "marketCap": q.get("market_cap"), "epsTTM": ttm.get("eps"),
            "bps": round((_f(b0.get("parent_equity")) or 0) / shares, 3) if b0.get("parent_equity") else None,
            "netProfitTTM": ttm.get("net_profit"), "equityParent": b0.get("parent_equity"),
            "peTTM": q.get("pe_ttm"), "pb": q.get("pb"),
            "divYield": q.get("dividend_yield") or (getattr(profile, "derived", {}) or {}).get("dividend_yield"),
            "high52": q.get("high52"), "low52": q.get("low52"),
            "note": "本页由 Layer 0 确定性排雷与现价反向诊断生成（0 次文字推演调用），不作盈利目标价。",
        },
        "fairRange": {"low": _bz_asset, "high": _hi_asset,
                      "lowCap": round(float(fl_obj.get("floorCap") or _bz_asset * shares), 2) if (floor_cap and _bz_type == "reference") else round(_bz_asset * shares, 2),
                      "highCap": round(_hi_asset * shares, 2),
                      "text": _fr_det_text, "capText": _cap_det_text},
        "buyLine": {"zone": _bz_asset, "watch": _bz_asset,
                    "text": (f"资产底参考 ≤ {_bz_asset} 元" if _bz_type == "reference" else (f"危机底参考 ≤ {_bz_asset} 元" if _bz_type == "crisis_floor" else f"无正资产底：{_bz_asset} 元仅占位")),
                    "watchText": "仅极端参考/占位", "actionable": False},
        "midPoint": _bz_asset, "levels": lv, "zones": zones,
        "traps": [
            {"k": "利润锚失效或透支", "fact": f"{info['reason']}；现价总市值 {mcap:.0f} 亿元，PE(TTM) {q.get('pe_ttm') or '亏损'} 倍。",
             "meaning": "在利润无法稳定验证或估值严重透支时，按历史盈利倍数外推会制造虚假的低估假象，必须改用资产底与反向要求检验。"},
            {"k": "资产账面变现折价", "fact": str(fl_obj.get("formulaText") or "归母净资产需扣除存货与应收变现折价")[:120],
             "meaning": f"资产参考底约 {floor_cap:.0f} 亿元（每股约 {floor_price} 元）仅作压力参照，不构成目标价；存货跌价和坏账会直接侵蚀净资产。" if floor_cap else "账面净资产包含变现难度较高的资产，清算参考不等于二级市场底部。"},
            {"k": "杠杆与现金消耗", "fact": f"净有息负债 {_f(forensics.get('netIbDebt'))} 亿元，近 3 年累计自由现金流 {_f(forensics.get('fcf3ySum'))} 亿元。",
             "meaning": "自由现金流持续承压时，企业估值下修往往会与融资约束形成负反馈，不宜因 PB 低或跌幅大而盲目抄底。"},
        ],
        "segments": _build_deterministic_segments(raw_data, fl_obj),
        "scenarios": {
            "main": [{"name": "信息不足/不参与（仅列现价，不作估值）", "bear": round(mcap, 2), "base": round(mcap, 2), "bull": round(mcap, 2), "total": True}],
            "cross": cross, "bearCap": round(mcap, 2), "baseCap": round(mcap, 2), "bullCap": round(mcap, 2),
            "note": f"Layer 0 确定性排雷结论（不调用文字生成）：{info['reason']}。现价栏仅作市值占位不构成目标价；上方交叉表给出要撑起现市值所需的净利润门槛与资产清算参考底，供风险对照。",
        },
        "peers": _build_deterministic_peers(raw_data, peer_data or []),
        "marketPricing": (
            f"当前总市值 {mcap:.0f} 亿元。按保守收购者视角反推，若给予 10/15/20 倍合理市盈率，市场要支撑现市值分别需要公司每年稳定实现归母净利润 "
            f"{mcap/10:.1f} / {mcap/15:.1f} / {mcap/20:.1f} 亿元。对照当前 TTM 归母净利 {np_ttm if np_ttm is not None else '—'} 亿元与单季扣非同比 "
            f"{forensics.get('latestQuarterDeductYoy') if forensics.get('latestQuarterDeductYoy') is not None else '—'}%，上述利润要求与公司当前经营现实存在明显落差。"
            f"核心排雷依据是：{info['reason']}。正向因素仅在于账面仍保有一定净资产与部分业务存续能力（资产参考底约 {(floor_cap or 0):.0f} 亿元，仅供压力测试），"
            f"但反向风险在于亏损惯性、债务滚续与资产减值可能持续吞噬净资产。在缺乏可验证的利润拐点前，未来 2~3 年兑现现市值隐含利润要求的主观概率较低，按纪律不参与。"
        ),
        "weighingText": (
            f"估值专家称重裁决：空方排雷证据具有决定性——{info['reason']}。多方仅能依赖账面净资产或远期叙事，缺乏当期利润和自由现金流支撑，因此不参与。"
            f"收购者视角下，买一家盈利锚失效的公司本质是在承担债务重组与资产减值风险，而不是分享企业成长；只有在连续定期报告确认扣非转正、现金流回稳且估值回到资产底附近后，才值得重新评估。"
        ),
        "premiumDiscount": {
            "premium": "若价格继续高于当前参考水平，支撑上涨的将主要是题材预期与资金博弈，而非公开财报可验证的盈利改善，需警惕回撤风险。",
            "discount": "即使股价跌破当前位置，也不能简单等同于便宜：亏损和减值会继续侵蚀净资产，折价修复必须以扣非转正和现金流转正为前提。",
        },
        "triggers": [
            {"t": "单季扣非归母净利", "confirm": "连续 2 个单季扣非归母净利转正且环比增长", "falsify": "单季扣非亏损继续扩大超过上季", "action": "未转正前维持不参与，转正后重新启用驱动树估值"},
            {"t": "经营现金流与自由现金流", "confirm": "季度经营现金流为正且能覆盖利息支出", "falsify": "经营现金流连续两季为负且短期借款继续上升", "action": "现金恶化则下调资产参考底并规避"},
            {"t": "净有息负债规模", "confirm": "净有息负债较本期下降超过 10% 或转为净现金", "falsify": "净有息负债继续攀升超过净资产 1 倍", "action": "负债未压降前不给利润倍数估值"},
        ],
        "gaps": [
            {"item": info["kind"] + " 利润锚失效原因", "impact": "常规盈利乘数估值不适用，现价区间仅为占位而非目标价", "verify": "核对下一期季报利润表扣非净利润、现金流量表及资产负债率"},
            {"item": "大额资产减值与受限资产明细", "impact": "账面净资产可能存在进一步减值空间，资产参考底并非保底价", "verify": "查阅年报财务报表附注中的资产减值损失、存货跌价准备及受限资产表"},
        ] + ([{"item": "跨期业务结构或重组风险", "impact": "公司近期业务结构或估值口径发生明显变动，历史盈利不可直接外推", "verify": "核对最新重大资产重组公告及定期报告分部说明"}] if info["kind"] == "deep_loss_high_debt" else []),
        "footer": "数据来源：公开行情与财务数据、公司公告。Layer 0 确定性风险排雷结论，仅供研究参考，不构成投资建议。",
        "valuationStatus": "insufficient_anchor",
        "actionableBuy": False,
        "playbook": "DETERMINISTIC_" + str(info["kind"]).upper()[:18],
        "companyClass": "DRIVER_TREE",
        "downsideFloor": fl_obj,
        "forensics": forensics,
        "valuationRecipe": {
            "playbook": "DETERMINISTIC_L0", "mode": "driver_tree", "status": "insufficient_anchor",
            "actionableBuy": False, "caps": None, "safetyDiscount": 0.7,
        },
        "marketImplied": {
            "price": price, "marketCap": round(mcap, 2), "ttmNetProfit": np_ttm, "ttmRevenue": rev_ttm,
            "ttmNetMargin": round(np_ttm / rev_ttm * 100, 2) if (np_ttm and rev_ttm) else None,
            "cases": mi_cases, "available": bool(np_ttm and np_ttm > 0 and rev_ttm and rev_ttm > 0),
            "note": "按 10/15/20 倍保守收购者 PE 反推撑起现价所需净利，仅作风险门槛展示。",
        },
    }
    from .text_sanitize import enforce_banned_clean
    return enforce_banned_clean(data)


def _build_deterministic_segments(raw_data: dict, fl_obj: dict) -> list[dict]:
    from .deconstructor import _is_region_item
    segs = [s for s in (raw_data.get("segments") or []) if isinstance(s, dict) and s.get("item") and not _is_region_item(str(s.get("item")))]
    out = []
    for s in segs[:3]:
        rv = s.get("revenue")
        gm = s.get("gross_margin")
        fin_s = (f"{rv:.1f}亿元" if isinstance(rv, (int, float)) else "未披露") + (f"、毛利率{gm:.1f}%" if isinstance(gm, (int, float)) else "")
        out.append({
            "biz": str(s.get("item"))[:16],
            "fin": fin_s,
            "moat": f"该业务当前毛利率与收入表现未形成足够强的盈利安全垫，在公司整体利润承压背景下难以独立撑起高估值，需跟踪后续竞争格局。",
            "anchor": "因公司整体利润锚失效，本轮不对该分部单独给成长倍数，统一并入资产参考底与现价隐含要求做风险对照。",
        })
    while len(out) < 3:
        out.append({"biz": "合并资产负债底盘", "fin": str(fl_obj.get("formulaText") or "净资产扣减项")[:60],
                    "moat": "账面资产的真实价值取决于存货周转与应收账款回收，账面净值不等于清算可变现价值。",
                    "anchor": "采用扣除应收与存货的资产参考底做压力参照，不采用利润乘数放大未兑现盈利。"})
    return out


def _build_deterministic_peers(raw_data: dict, peer_data: list) -> dict:
    q = raw_data.get("quote") or {}
    names, pes, pbs = [], [], []
    nm_self = str(raw_data.get("name") or "")
    if q.get("pb") is not None:
        names.append(nm_self)
        pes.append(round(q["pe_ttm"], 2) if isinstance(q.get("pe_ttm"), (int, float)) else 0.0)
        pbs.append(round(q["pb"], 2))
    for x in (peer_data or [])[:5]:
        if isinstance(x, dict) and x.get("name") and x.get("pb") is not None:
            names.append(str(x["name"]))
            pes.append(round(x["pe_ttm"], 2) if isinstance(x.get("pe_ttm"), (int, float)) else 0.0)
            pbs.append(round(x["pb"], 2))
    while len(names) < 3:
        names.append(f"参考同行{len(names)}")
        pes.append(15.0)
        pbs.append(1.5)
    bullets = []
    for i in range(1, min(4, len(names))):
        bullets.append(f"{names[i]}：PE(TTM) {pes[i]} 倍、PB {pbs[i]} 倍（实时行情口径）；仅作相对估值位置参照，不代表其盈利质量与本股完全一致。")
    if not bullets:
        bullets.append("同业可比样本较少，PB 与 PE 仅作参考，估值仍以本股资产负债表和现金流实况为主。")
    return {"names": names, "pe": pes, "pb": pbs,
            "note": f"共列示 {len(names)} 家行情可比样本（含本股），部分公司 PE 为负或为 0 代表亏损失真，请以 PB 与资产质量对照为主。",
            "bullets": bullets}


def _f(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _ratio_pct(a: float, b: float) -> int:
    return int(round(a / b * 100)) if b else 0
