# -*- coding: utf-8 -*-
"""通用财务排雷与收购者视角体检（纯 Python，0 LLM，跨行业通用）。

设计原则：
- 净有息负债（有息债 − 广义现金）与“全负债扣合同负债”口径并列展示，标明出处，不混写；
- 只有净有息负债为正且确实高杠杆/现金流消耗时才触发高负债风险标志，
  账面净现金公司绝不会因“应付/预收高导致资产负债率>60%”被误判为偿债困境；
- 资产参考底只用作者案例里出现过的算式：
  1) 商汤式：归母净资产 − 应收 − 存货（案例作为“折扣参考买入价”，不减货币资金）；
  2) 双星式：归母净资产 − 存货（扣库存口径）。
  不采用蓝图自创的“票据0.85/应收0.5/存货0.3/固资0.35”混合系数（无原文出处）。
"""
from __future__ import annotations
import re

from typing import Any, Optional


def _f(v) -> Optional[float]:
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _l(v) -> list:
    return v if isinstance(v, list) else []


IB_KEYS = ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y")


def interest_bearing_debt(b0: dict) -> tuple[Optional[float], bool]:
    vals = [_f(b0.get(k)) for k in IB_KEYS]
    if not any(v is not None for v in vals):
        return None, False
    return round(sum(v for v in vals if v is not None), 4), True


def compute_forensics(raw_data: dict, profile=None) -> dict:
    raw_data = _d(raw_data)
    fin = _d(raw_data.get("finance"))
    quote = _d(raw_data.get("quote"))
    balances = [b for b in _l(fin.get("balance")) if isinstance(b, dict)]
    cashflows = [c for c in _l(fin.get("cashflow")) if isinstance(c, dict)]
    quarterly = [q for q in _l(fin.get("quarterly")) if isinstance(q, dict)]
    profit_extra = [p for p in _l(fin.get("profit_extra")) if isinstance(p, dict)]
    annual = [a for a in _l(fin.get("annual")) if isinstance(a, dict)]
    b0 = balances[0] if balances else {}
    pderived = _d(getattr(profile, "derived", None)) if profile is not None else {}

    mcap = _f(quote.get("market_cap")) or _f(pderived.get("market_cap"))
    shares = _f(quote.get("total_shares")) or _f(pderived.get("total_shares"))
    price = _f(quote.get("price"))
    equity = _f(b0.get("parent_equity")) or _f(pderived.get("parent_equity"))
    minority_eq = _f(b0.get("minority_equity")) or 0.0
    tl = _f(b0.get("total_liabilities"))
    cl = _f(b0.get("contract_liab")) or 0.0
    monetary = _f(b0.get("monetary_funds")) or 0.0
    tfa = _f(b0.get("trading_fin_assets")) or 0.0
    notes_re = _f(b0.get("notes_receivables")) or 0.0
    rece_fin = _f(b0.get("receivables_financing")) or 0.0
    ar = _f(b0.get("accounts_receivable") if b0.get("accounts_receivable") is not None else b0.get("accounts_rece")) or 0.0
    inv = _f(b0.get("inventory")) or 0.0
    goodwill = _f(b0.get("goodwill")) or 0.0
    intangible = _f(b0.get("intangible_asset")) or 0.0
    long_eq_inv = _f(b0.get("long_equity_invest")) or 0.0

    ib, ib_known = interest_bearing_debt(b0)
    ib_v = ib or 0.0
    # 广义可动用现金：货币资金 + 交易性金融资产(理财)×0.85（0.85 为系统折扣假设）
    broad_cash = round(monetary + tfa * 0.85, 4)
    net_ib_debt = round(ib_v - broad_cash, 4) if ib_known else None
    net_cash_yi = round(-net_ib_debt, 4) if (net_ib_debt is not None and net_ib_debt < 0) else 0.0

    # 可持续利润：优先 TTM 扣非（如果有）与 TTM 归母中较保守的正值口径；无扣非 TTM 时看近 4 个正单季/年度
    np_ttm = _f(_d(fin.get("ttm")).get("net_profit"))
    ded_ytd = None
    incs = [x for x in _l(fin.get("income")) if isinstance(x, dict)]
    inc0 = incs[0] if incs else {}
    ded_ytd = _f(inc0.get("deduct_profit"))
    np_ytd = _f(inc0.get("net_profit"))
    rev_ytd = _f(inc0.get("revenue"))
    if np_ttm and rev_ytd and np_ytd and rev_ytd > 0 and np_ytd > 0:
        ded_ttm_est = round(np_ttm * (ded_ytd / np_ytd), 4) if ded_ytd is not None and np_ytd > 0 else np_ttm
    else:
        ded_ttm_est = None
    # 可持续利润（当期口径）：扣非与归母 TTM 均不为 None 时取较保守者（亏损期如实保留负值，不再只挑正值导致虚增！）
    cand_np_all = [x for x in (np_ttm, ded_ttm_est) if x is not None]
    np_sus = min(cand_np_all) if cand_np_all else None
    # 正常化利润参考（用于周期亏损期“子业务保守利润份额”分配基数，绝不用于给整股硬拍现价估值）：
    # 近 4 个完整年度归母净利中正值年份的中位数；若近 4 年均非正，用归母净资产×6% 保守盈利力代理。
    pos_ann_nps = sorted([_f(a.get("net_profit")) for a in annual[:4] if _f(a.get("net_profit")) is not None and _f(a.get("net_profit")) > 0])
    if pos_ann_nps:
        m_idx = len(pos_ann_nps) // 2
        norm_np_ref = pos_ann_nps[m_idx] if len(pos_ann_nps) % 2 else (pos_ann_nps[m_idx - 1] + pos_ann_nps[m_idx]) / 2.0
        norm_np_ref = round(norm_np_ref, 4)
        norm_np_origin = f"近{len(pos_ann_nps)}个盈利年度归母净利中位数 {norm_np_ref} 亿（避免合并当期亏损倒扣子业务）"
    elif equity and equity > 0:
        norm_np_ref = round(equity * 0.06, 4)
        norm_np_origin = f"历史盈利年度不足，按归母净资产×6%保守盈利力参考 {norm_np_ref} 亿"
    else:
        norm_np_ref = None
        norm_np_origin = None

    # 还债年数与三口径含债真实PE（所有口径明写公式，不伪造唯一“作者统一公式”）
    true_pe_ib = round((mcap + net_ib_debt) / np_sus, 2) if (mcap and net_ib_debt is not None and net_ib_debt > 0 and np_sus and np_sus > 0) else None
    true_pe_ib_net_cash = round(max(0.0, (mcap + (net_ib_debt or 0.0))) / np_sus, 2) if (mcap and net_ib_debt is not None and np_sus and np_sus > 0) else None
    ib_repay_years = round(net_ib_debt / np_sus, 2) if (net_ib_debt is not None and net_ib_debt > 0 and np_sus and np_sus > 0) else (0.0 if net_ib_debt is not None and net_ib_debt <= 0 else None)
    net_total_obligation = round((tl - cl) - broad_cash, 4) if tl is not None else None
    # 全负债扣合同负债口径（不减现金，对应格力原式 (市值+总负债−合同负债)/利润）
    true_pe_full_liab_ex_cl = (round((mcap + tl - cl) / np_sus, 2)
                               if (mcap and tl is not None and np_sus and np_sus > 0) else None)
    # 全负债扣合同负债并扣广义现金（收购者现金抵偿口径）
    true_pe_full_obligation_net_cash = (round((mcap + net_total_obligation) / np_sus, 2)
                                        if (mcap and net_total_obligation is not None and np_sus and np_sus > 0) else None)

    # 高负债风险标志（系统护栏 origin=system）：净有息债 > 0 且有实质偿债压力
    fcf_3y = [ _f(c.get("fcf")) for c in cashflows if str(c.get("period", "")).endswith("12-31") ][:3]
    if len(fcf_3y) < 3:
        # cashflow 可能被 num_periods 截断或年报顺序排列，补充 annual.fcf
        fcf_3y = [ _f(a.get("fcf")) for a in annual[:3] ]
    fcf_3y_sum = round(sum(v for v in fcf_3y if v is not None), 2) if any(v is not None for v in fcf_3y) else None
    ib_to_equity = (net_ib_debt / equity) if (net_ib_debt is not None and equity and equity > 0) else None
    debt_risk_flag = bool(
        net_ib_debt is not None and net_ib_debt > 0
        and ((ib_to_equity is not None and ib_to_equity > 0.7)
             or (ib_repay_years is not None and ib_repay_years > 4.5)
             or (fcf_3y_sum is not None and fcf_3y_sum < 0))
    )

    # ---- 资产参考底（商汤/双星案例口径）----
    downside_floor = None
    shuangxing_floor = None
    _ta_floor = _f(b0.get("total_assets"))
    _ex_cl_floor = None
    if _ta_floor is not None and tl is not None and (_ta_floor - cl) > 0:
        _ex_cl_floor = (tl - cl) / (_ta_floor - cl)
    _fa_cip_floor = (_f(b0.get("fixed_asset")) or 0.0) + (_f(b0.get("cip")) or 0.0)
    _fin_bs_floor = bool(
        equity is not None and equity > 0 and _ex_cl_floor is not None and _ex_cl_floor >= 0.85
        and _ta_floor is not None and _ta_floor > 0 and (ar + inv) < _ta_floor * 0.05
        and _fa_cip_floor < _ta_floor * 0.15
    )
    if _fin_bs_floor:
        # 高杠杆金融/信贷资产负债表：资产主体并非工商应收与存货，净资产−应收−存货底价公式不适用
        downside_floor = {
            "floorCap": None, "rawFloorCap": None, "floorPrice": None,
            "method": "financial_balance_sheet_no_working_capital_floor",
            "caseOrigin": "system", "caseOriginLabel": "高杠杆金融资产负债表（不适用工商营运资本扣减底）",
            "positive": False,
            "note": ("扣合同负债真实负债率≥85% 且应收+存货<总资产5%，属高杠杆金融/信贷资产负债表，"
                     "不适用工商企业净资产−应收−存货公式；底线取决于极端不良出清后的折价PB（如0.5PB）"),
            "formulaText": (f"扣合同负债真实负债率{round(_ex_cl_floor*100,1)}%且应收+存货仅占总资产"
                            f"{round((ar+inv)/_ta_floor*100,1)}%：不适用工商营运资本扣减底"),
        }
        shuangxing_floor = None
    elif equity is not None and equity > 0:
        sens_cap = round(equity - ar - inv, 2)
        sx_cap = round(equity - inv, 2)
        sens_price = round(sens_cap / shares, 2) if (shares and shares > 0) else None
        sx_price = round(sx_cap / shares, 2) if (shares and shares > 0) else None
        shuangxing_floor = {
            "floorCap": sx_cap, "floorPrice": sx_price, "method": "equity_minus_inventory",
            "caseOrigin": "shuangxing", "caseOriginLabel": "双星扣库存口径",
            "formulaText": f"归母净资产{eq_round(equity)}−存货{round(inv, 2)}={sx_cap}亿元",
        }
        downside_floor = {
            "floorCap": sens_cap if sens_cap > 0 else None, "rawFloorCap": sens_cap,
            "floorPrice": sens_price if sens_cap > 0 else None, "method": "equity_minus_ar_inv",
            "caseOrigin": "sensetime", "caseOriginLabel": "资产参考底（扣应收/存货口径）",
            "positive": bool(sens_cap > 0),
            "note": "该口径扣应收与存货后≤0：净资产主要由应收/存货占用支撑，无独立营运资产安全垫（不代表破产价为负）" if sens_cap <= 0 else None,
            "formulaText": f"归母净资产{round(equity, 2)}−应收账款{round(ar, 2)}−存货{round(inv, 2)}={sens_cap}亿元",
        }

    # ---- 8 项跨行业通用红旗（全部标 origin=system）----
    red_flags: list[dict] = []

    def _flag(code: str, severity: str, metric: str, value: Any, note: str):
        red_flags.append({"code": code, "severity": severity, "metric": metric,
                          "value": value, "note": note, "origin": "system"})

    # ① 近3年累计 FCF < 0 且有息债上升
    ib_prev = None
    for b in reversed(balances[1:]):
        ibp, ok = interest_bearing_debt(b)
        if ok and str(b.get("period", "")).endswith("12-31"):
            ib_prev = ibp
            break
    if fcf_3y_sum is not None and fcf_3y_sum < 0 and ib_prev is not None and ib_v > ib_prev * 1.05:
        _flag("FCF_NEG_DEBT_UP", "high", "fcf_3y_sum", fcf_3y_sum,
              f"近3个年度累计自由现金流 {fcf_3y_sum} 亿为负，同时有息负债从 {round(ib_prev,1)} 升至 {round(ib_v,1)} 亿")

    # ② (应收+存货)/归母净资产 > 80% 且 OCF/净利 < 0.5
    ocf_ttm = _f(_d(fin.get("ttm")).get("ocf"))
    ocf_to_np = (ocf_ttm / np_ttm) if (ocf_ttm is not None and np_ttm and np_ttm > 0) else None
    if equity and equity > 0 and (ar + inv) / equity > 0.8 and ocf_to_np is not None and ocf_to_np < 0.5:
        _flag("WC_HEAVY_CASH_WEAK", "medium", "ar_inv_to_equity", round((ar + inv) / equity, 3),
              f"应收+存货占净资产 {round((ar+inv)/equity*100)}%，经营现金流/净利仅 {round(ocf_to_np, 2)}")

    # ③ 单季毛利率跳变 >15pp（提示净额法/总额法口径切换或极端价格异动）
    if len(quarterly) >= 2:
        g0, g1 = _f(quarterly[0].get("gross_margin")), _f(quarterly[1].get("gross_margin"))
        if g0 is not None and g1 is not None and abs(g0 - g1) > 15:
            _flag("GM_Q_JUMP", "medium", "gm_q_jump_pp", round(g0 - g1, 2),
                  f"最新单季毛利率 {g0}% 较上一单季 {g1}% 跳变 {round(g0-g1,2)}pp，需核对净额法/口径变更或价格剧变")

    # ④ 高 ROE 但低 ROIC（杠杆驱动）
    roe_ttm = (np_ttm / equity * 100.0) if (np_ttm is not None and equity and equity > 0) else None
    roic = _f(inc0.get("roic"))
    if roe_ttm is not None and roic is not None and roe_ttm > 15 and roic < roe_ttm * 0.55:
        _flag("ROE_LEVERAGE_DRIVEN", "medium", "roe_vs_roic", f"{round(roe_ttm,1)}%/{round(roic,1)}%",
              f"ROE(TTM估算) {round(roe_ttm,1)}% 但 ROIC {round(roic,1)}%，高回报主要由杠杆放大")

    # ⑤ 投资收益占比 >25%（联营/表外收益或一次性处置）
    pe0 = profit_extra[0] if profit_extra else {}
    inv_inc = _f(pe0.get("invest_income"))
    # 同口径对比：累计投资收益 ÷ 累计归母净利（不拿 YTD 分子除以 TTM 分母）
    np_for_ratio = np_ytd if (np_ytd is not None and np_ytd > 0) else None
    if inv_inc is not None and np_for_ratio and np_for_ratio > 0 and inv_inc / np_for_ratio > 0.25:
        _flag("INVEST_INCOME_HIGH", "medium", "invest_income_ratio", round(inv_inc / np_for_ratio, 3),
              f"报告期累计投资收益 {round(inv_inc,2)} 亿占同期累计归母净利 {round(inv_inc/np_for_ratio*100,1)}%（其中对联营合营 {pe0.get('invest_joint_income')} 亿），利润受参股/处置影响大")

    # ⑥ 少数股东损益占比远高于权益占比
    mi_profit = _f(pe0.get("minority_profit"))
    total_profit_est = (np_ytd + mi_profit) if (np_ytd is not None and mi_profit is not None) else None
    if mi_profit is not None and mi_profit > 0 and total_profit_est and total_profit_est > 0 and equity and equity > 0:
        mi_share_profit = mi_profit / total_profit_est
        mi_share_eq = minority_eq / (equity + minority_eq) if (equity + minority_eq) > 0 else 0
        if mi_share_profit > max(0.25, mi_share_eq * 1.8):
            _flag("MINORITY_LEAK", "medium", "minority_profit_share", round(mi_share_profit, 3),
                  f"少数股东分走利润 {round(mi_share_profit*100)}%，但少数股东权益仅占 {round(mi_share_eq*100)}%，需扣减归母权益")

    # ⑦ 商誉/净资产 > 25%
    if equity and equity > 0 and goodwill / equity > 0.25:
        _flag("GOODWILL_HIGH", "medium", "goodwill_to_equity", round(goodwill / equity, 3),
              f"商誉 {round(goodwill,2)} 亿占归母净资产 {round(goodwill/equity*100)}%，并购减值敏感")

    # ⑧ 近 90 天高质押/减持/监管问询公告
    ann_tags = set()
    ann_titles = []
    for a in _l(raw_data.get("announcements")):
        if isinstance(a, dict):
            for t in (a.get("tags") or []):
                ann_tags.add(t)
            if a.get("tags"):
                ann_titles.append(str(a.get("title") or "")[:30])
    bad_ann = [t for t in ann_tags if t in ("pledge", "sell_down", "inquiry")]
    if bad_ann:
        _flag("GOV_PLEDGE_REDUCE", "medium", "announcement_tags", ",".join(sorted(bad_ann)),
              "近期公告标题出现质押/冻结/减持/监管问询关键词：" + "；".join(ann_titles[:3]))

    # 最近单季扣非同比、毛利率分位（供假设审计用）
    lq = quarterly[0] if quarterly else {}
    ann_gms = sorted([g for g in (_f(a.get("gross_margin")) for a in annual[:5]) if g is not None])
    gm_med5 = None
    if ann_gms:
        mid = len(ann_gms) // 2
        gm_med5 = ann_gms[mid] if len(ann_gms) % 2 else (ann_gms[mid - 1] + ann_gms[mid]) / 2.0
    cur_gm = _f(inc0.get("gross_margin"))

    biz_change_signals = []
    reorg_titles = []
    for a in _l(raw_data.get("announcements")):
        if not isinstance(a, dict):
            continue
        if "reorg" in (a.get("tags") or []) or any(k in str(a.get("title") or "") for k in ("重大资产重组", "发行股份购买资产", "重大资产出售", "资产置换")):
            reorg_titles.append(str(a.get("title") or "")[:36])
    # 裁定 4：高信号转型公告（直接高危词 或 普通收购金额≥归母净资产15%），日常“设立子公司/变更经营范围/小额收购”不触发
    _direct_kw = ("控制权拟发生变更", "控股股东拟发生变更", "实际控制人变更", "主营业务变更", "战略转型",
                  "筹划重大资产重组", "筹划发行股份购买资产", "签署股权收购意向", "重大资产出售", "资产剥离")
    for _ta in _l(raw_data.get("announcements")):
        if not isinstance(_ta, dict):
            continue
        _tt = str(_ta.get("title") or "")
        _tx = str(_ta.get("text") or "")
        _eq_th = (equity * 0.15) if equity and equity > 0 else None
        _hit_direct = any(k in _tt for k in _direct_kw)
        _hit_acq_title = bool(re.search(r"收购|购买.{0,6}股权|增资参股", _tt))
        if not (_hit_direct or (_hit_acq_title and "transition_sig" in (_ta.get("tags") or []))):
            continue
        if _hit_direct:
            biz_change_signals.append({"type": "transition_high_signal", "severity": "high",
                                       "note": f"公告出现高信号转型/筹划重组事项《{_tt[:28]}》（尚未体现在财报分部中，进入观察期）", "origin": "system"})
            break
        # 普通收购标题：必须有正文且能提取到金额 ≥ 归母净资产×15%（提取不到金额时不误杀）
        import re as _re_amt
        _amt_yi = _f(_ta.get("deal_amount_yi"))
        if _amt_yi is None and _tx:
            for _m in _re_amt.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(亿元|万元|亿|万)(?:元)?", _tx[:1500]):
                _ctx = _tx[:1500][max(0, _m.start()-12):_m.end()+8]
                if any(k in _ctx for k in ("交易", "价款", "对价", "作价", "收购", "购买", "出资", "增资")):
                    _vv = float(_m.group(1).replace(",", ""))
                    _yi = _vv if _m.group(2) in ("亿元", "亿") else _vv / 10000.0
                    _amt_yi = max(_amt_yi or 0, round(_yi, 3))
        if _amt_yi is not None and _eq_th is not None and _amt_yi >= _eq_th:
            biz_change_signals.append({"type": "large_acquisition_deal", "severity": "high",
                                       "note": f"收购交易金额约 {_amt_yi} 亿元达归母净资产 {round(_eq_th,1)} 亿元的 {_amt_yi/max(_eq_th,0.01)*100:.0f}%（≥15%门槛）《{_tt[:26]}》", "origin": "system"})
            break

    if reorg_titles:
        biz_change_signals.append({"type": "reorg_announcement", "severity": "high",
                                   "note": "近180天存在重大资产重组/购买出售资产公告：" + "；".join(reorg_titles[:2]), "origin": "system"})
    seg_hist = _l(_d(raw_data.get("segment_detail")).get("segment_history"))
    if len(seg_hist) >= 2:
        h_cur, h_prev = seg_hist[0], seg_hist[1]
        if str(h_cur.get("kind")) == str(h_prev.get("kind")):
            prev_map = {str(s.get("item")): (_f(s.get("revenue_pct")) or 0.0) for s in _l(h_prev.get("items"))
                        if isinstance(s, dict) and not _is_region_or_elim(str(s.get("item") or ""))}
            for s in _l(h_cur.get("items")):
                if not (isinstance(s, dict)) or _is_region_or_elim(str(s.get("item") or "")):
                    continue
                it_name = str(s.get("item"))
                rp_now = _f(s.get("revenue_pct")) or 0.0
                old_rp = None
                for k_old, v_old in prev_map.items():
                    if k_old == it_name or (len(it_name) >= 4 and it_name[:4] == k_old[:4]) or (len(it_name) >= 3 and it_name[:3] in k_old):
                        old_rp = v_old
                        break
                if old_rp is not None and old_rp <= 10.0 and rp_now >= 25.0 and rp_now - old_rp >= 15.0:
                    biz_change_signals.append({"type": "segment_share_surge", "severity": "high",
                                               "note": f"分部[{it_name}]营收占比由 {round(old_rp,1)}% 快速升至 {round(rp_now,1)}%，新业务正成为重要支柱", "origin": "system"})
                elif old_rp is not None and old_rp >= 40.0 and (old_rp - rp_now) >= 25.0:
                    biz_change_signals.append({"type": "main_business_erosion", "severity": "high",
                                               "note": f"原主要分部[{it_name}]营收占比由 {round(old_rp,1)}% 降至 {round(rp_now,1)}%，主业结构明显迁移", "origin": "system"})

    # 近 3 年累计分红估算：分红记录按 date(报告期)/ex_date 归年汇总每股现金分红×股本（只取“实施分配”或含现金分红记录，近 3 个自然年）
    import datetime as _dt_div
    _yr_now = _dt_div.date.today().year
    _div_by_yr: dict[int, float] = {}
    for _drec in _l(raw_data.get("dividend")):
        if not isinstance(_drec, dict):
            continue
        _prog = str(_drec.get("progress") or "")
        if _prog and ("未通过" in _prog or "终止" in _prog or "预案" == _prog):
            continue
        _dstr = str(_drec.get("ex_date") or _drec.get("date") or "")[:10]
        try:
            _yy = int(_dstr[:4])
        except Exception:
            continue
        if _yr_now - 4 <= _yy <= _yr_now:
            _c10 = _f(_drec.get("cash_div_per_10")) or 0.0
            if _c10 > 0 and shares and shares > 0:
                _div_by_yr[_yy] = _div_by_yr.get(_yy, 0.0) + (_c10 / 10.0) * shares
    _sorted_yrs = sorted(_div_by_yr.keys(), reverse=True)[:3]
    _cum_div_3y = round(sum(_div_by_yr[y] for y in _sorted_yrs), 2) if len(_sorted_yrs) >= 2 else None
    # 最近年度归母净利同比与近 3 年净利是否持续为正
    _np_ann_0 = _f(annual[0].get("net_profit")) if len(annual) >= 1 else None
    _np_ann_1 = _f(annual[1].get("net_profit")) if len(annual) >= 2 else None
    _np_ann_2 = _f(annual[2].get("net_profit")) if len(annual) >= 3 else None
    _ann_np_yoy = round((_np_ann_0 - _np_ann_1) / abs(_np_ann_1) * 100.0, 2) if (_np_ann_0 is not None and _np_ann_1 and abs(_np_ann_1) > 0) else None
    _3y_prof_pos = all(v is not None and v > 0 for v in (_np_ann_0, _np_ann_1, _np_ann_2))

    # ---- 资本开支周期与在建转固折旧算子（0 LLM，origin="system"）----
    _cip0 = _f(b0.get("cip")) or 0.0
    _fa0 = _f(b0.get("fixed_asset")) or 0.0
    _cip1 = _f(balances[1].get("cip")) if len(balances) >= 2 else None
    _cip_prev = _f(balances[3].get("cip")) if len(balances) >= 4 else None  # 约 1 年前同期
    _fa_prev = _f(balances[3].get("fixed_asset")) if len(balances) >= 4 else None
    _capex_anns = [_f(a.get("capex")) for a in annual[:3] if _f(a.get("capex")) is not None]
    # 折旧悬崖：在建工程 / 固定资产 > 40% 且在建工程仍快速扩张（同比 +25%）→ 转固后新增折旧将吞噬利润率
    cip_cliff = bool(_fa0 > 0 and _cip0 / _fa0 >= 0.40 and _cip_prev and _cip_prev > 0 and (_cip0 - _cip_prev) / _cip_prev >= 0.25)
    # CapEx 收官拐点：历史连续扩产（此前 FCF 因大额资本开支承压）但最新在建工程回落、资本开支收缩、OCF 仍强 → 自由现金流拐点
    _capex_prev3y = sum(v for v in _capex_anns[1:3] if v is not None)
    _capex_latest = _capex_anns[0] if _capex_anns else None
    _ocf_ttm = _f(_d(fin.get("ttm")).get("ocf"))
    capex_harvest = bool(_cip_prev and _cip0 < _cip_prev * 0.90 and _capex_latest is not None and _capex_prev3y > 0
                         and _capex_latest < (_capex_prev3y / 2.0) * 0.75 and (_ocf_ttm or 0) > 0)
    capex_signals = []
    if cip_cliff:
        capex_signals.append({"type": "CIP_DEPRECIATION_CLIFF", "origin": "system",
                              "note": f"在建工程 {_cip0:.1f} 亿占固定资产 {round(_cip0/_fa0*100)}% 且同比扩张明显，未来转固新增折旧将压制利润释放"})
    if capex_harvest:
        capex_signals.append({"type": "CAPEX_HARVEST_INFLECTION", "origin": "system",
                              "note": f"在建工程回落且资本开支较前期扩产均值明显收缩，而经营现金流 TTM 仍达 {_ocf_ttm} 亿，自由现金流迎拐点（不应被历史负FCF误杀）"})

    # ---- V4 Stage0 普适会计事实（零行业词，全部容错） ----
    other_equity_tool = _f(b0.get("other_equity_tool")) or 0.0
    ordinary_parent_equity = round(equity - other_equity_tool, 4) if equity is not None else None
    total_assets = _f(b0.get("total_assets"))
    ex_contract_debt_ratio = None
    if total_assets is not None and tl is not None and (total_assets - cl) > 0:
        ex_contract_debt_ratio = round((tl - cl) / (total_assets - cl), 4)
    full_obligation_payback_years = None
    if net_total_obligation is not None and net_total_obligation > 0 and np_sus is not None and np_sus > 0:
        full_obligation_payback_years = round(net_total_obligation / np_sus, 2)
    # 5 年累计 CapEx / 累计 OCF 吞噬率
    _ann_caps = [_f(a.get("capex")) for a in annual[:5] if _f(a.get("capex")) is not None]
    _ann_ocfs = [_f(a.get("ocf")) for a in annual[:5] if _f(a.get("ocf")) is not None]
    _capex_sum5 = round(sum(_ann_caps), 4) if _ann_caps else None
    _ocf_sum5 = round(sum(_ann_ocfs), 4) if _ann_ocfs else None
    capex_to_ocf5y = (round(_capex_sum5 / _ocf_sum5, 4) if (_capex_sum5 is not None and _ocf_sum5 is not None and _ocf_sum5 > 0) else None)
    # 3 年毛利率轨迹：annual 倒序（最新在前），取最近 4 个年度值倒成时间正序
    _gm_rows = [(str(a.get("period") or "")[:4], _f(a.get("gross_margin"))) for a in annual[:4] if _f(a.get("gross_margin")) is not None]
    _gm_series = list(reversed([x[1] for x in _gm_rows]))
    _gm_periods = list(reversed([x[0] for x in _gm_rows]))
    gm3y_trajectory = None
    if _gm_series:
        _slope = None
        if len(_gm_series) >= 2:
            _n = len(_gm_series)
            _xs = list(range(_n))
            _mx = sum(_xs) / _n
            _my = sum(_gm_series) / _n
            _den = sum((x - _mx) ** 2 for x in _xs)
            _slope = round(sum((x - _mx) * (y - _my) for x, y in zip(_xs, _gm_series)) / _den, 3) if _den else None
        _mono_decline = False
        _decline_pp = None
        if len(_gm_series) >= 3:
            _last3 = _gm_series[-3:]
            _mono_decline = bool(_last3[0] > _last3[1] > _last3[2])
            _decline_pp = round(_last3[0] - _last3[2], 2)
        gm3y_trajectory = {
            "periods": _gm_periods, "values": [round(x, 2) for x in _gm_series],
            "slope_pp_per_year": _slope,
            "range_pp": round(max(_gm_series) - min(_gm_series), 2) if len(_gm_series) >= 2 else None,
            "monotonic_decline_3y": _mono_decline,
            "decline_3y_pp": _decline_pp,
        }
    # 应收/存货同比 vs 营收同比 背离（用最新期与上年同期末 balance 对照）
    ar_inv_rev_div = None
    try:
        _b_period = str(b0.get("period") or "")
        _prev_b = None
        if len(_b_period) >= 10:
            _prev_prefix = str(int(_b_period[:4]) - 1) + _b_period[4:7]
            for _bb in balances[1:]:
                if str(_bb.get("period") or "").startswith(_prev_prefix):
                    _prev_b = _bb
                    break
        if _prev_b is not None:
            _ar0 = _f(b0.get("accounts_receivable") if b0.get("accounts_receivable") is not None else b0.get("accounts_rece"))
            _inv0 = _f(b0.get("inventory"))
            _ar1 = _f(_prev_b.get("accounts_receivable") if _prev_b.get("accounts_receivable") is not None else _prev_b.get("accounts_rece"))
            _inv1 = _f(_prev_b.get("inventory"))
            if None not in (_ar0, _inv0, _ar1, _inv1) and (_ar1 + _inv1) > 0:
                _ai_yoy = round((( _ar0 + _inv0) / (_ar1 + _inv1) - 1.0) * 100.0, 2)
                _rev_yoy_ar = _f(inc0.get("revenue_yoy"))
                if _rev_yoy_ar is None and len(annual) >= 2:
                    _r0, _r1 = _f(annual[0].get("revenue")), _f(annual[1].get("revenue"))
                    if _r0 and _r1:
                        _rev_yoy_ar = round((_r0 / _r1 - 1.0) * 100.0, 2)
                ar_inv_rev_div = {"ar_inv_yoy": _ai_yoy, "rev_yoy": _rev_yoy_ar,
                                  "divergence_pp": round(_ai_yoy - _rev_yoy_ar, 2) if _rev_yoy_ar is not None else None}
    except Exception:
        ar_inv_rev_div = None
    # 现价隐含利润锚 + PB 历史分位
    market_implied_anchors = None
    _pb_now = _f(quote.get("pb"))
    _vh = raw_data.get("valuation_history") if isinstance(raw_data.get("valuation_history"), dict) else {}
    _pb_hist = _vh.get("pb_mrq") if isinstance(_vh.get("pb_mrq"), dict) else {}
    _pb_med = _f(_pb_hist.get("median"))
    _pb_p10 = _f(_pb_hist.get("p10"))
    _pb_p90 = _f(_pb_hist.get("p90"))
    _pb_pct = None
    if _pb_now is not None and _pb_p10 is not None and _pb_p90 is not None and _pb_p90 > _pb_p10:
        _pb_pct = round(max(0.0, min(100.0, (_pb_now - _pb_p10) / (_pb_p90 - _pb_p10) * 100.0)), 1)
    if mcap:
        market_implied_anchors = {
            "marketCap": mcap,
            "implied_net_profit_10x": round(mcap / 10.0, 2),
            "implied_net_profit_15x": round(mcap / 15.0, 2),
            "implied_net_profit_20x": round(mcap / 20.0, 2),
            "implied_net_profit_30x": round(mcap / 30.0, 2),
            "pb": {"current": _pb_now, "median": _pb_med, "p10": _pb_p10, "p90": _pb_p90, "percentile_in_p10_p90": _pb_pct},
        }
    # 利润纯度三拆（V4.1：统一输出 TTM 12个月滚动金额锚；YTD 仅保留结构诊断）
    def _pdigits(x):
        return "".join(ch for ch in str(x or "") if ch.isdigit())[:8]
    _pe_rows = sorted(
        [p for p in profit_extra if isinstance(p, dict) and p.get("period")],
        key=lambda x: _pdigits(x.get("period")), reverse=True)
    if not _pe_rows and isinstance(pe0, dict) and pe0.get("period"):
        _pe_rows = [pe0]
    _pe0 = _pe_rows[0] if _pe_rows else {}
    _period0 = str(_pe0.get("period") or inc0.get("period") or "")[:10]
    _pd0 = _pdigits(_period0)
    _pm0 = 12
    if len(_pd0) >= 8 and _pd0[4:6].isdigit():
        _mm0 = int(_pd0[4:6])
        if _mm0 in (3, 6, 9, 12):
            _pm0 = _mm0
    _np_ytd_base = np_ytd if np_ytd is not None else np_ttm
    _np_ttm_base = np_ttm if np_ttm is not None else _np_ytd_base

    def _ttm_metric(key):
        if not _pe0:
            return None
        latest = _f(_pe0.get(key))
        if latest is None:
            return None
        if _pm0 >= 12 or _pd0.endswith("1231"):
            return round(latest, 4)
        prev_year = int(_pd0[:4]) - 1 if _pd0[:4].isdigit() else None
        prev_annual = prev_same = None
        if prev_year:
            for _r in _pe_rows:
                _d = _pdigits(_r.get("period"))
                if len(_d) < 8:
                    continue
                if _d == f"{prev_year}1231":
                    prev_annual = _r
                if _d == f"{prev_year}{_pd0[4:8]}":
                    prev_same = _r
        if prev_annual is not None and prev_same is not None:
            _pa, _ps = _f(prev_annual.get(key)), _f(prev_same.get(key))
            if _pa is not None and _ps is not None:
                # 真正的 12 个月滚动 TTM = 本期 YTD + 上年全年 − 上年同期 YTD
                return round(latest + _pa - _ps, 4)
        # 历史同期缺失时：按 pe0 项占归母 YTD 比例映射到 TTM 归母（同号时）
        if _np_ytd_base and _np_ttm_base and _np_ytd_base != 0 and (_np_ytd_base * _np_ttm_base > 0):
            return round(latest * (_np_ttm_base / _np_ytd_base), 4)
        # 最后兜底：仅同号且合理时按 12/月数年化
        if 0 < _pm0 < 12 and (_np_ytd_base is None or latest * _np_ytd_base >= 0):
            return round(latest * 12.0 / _pm0, 4)
        return round(latest, 4)

    _joint_ttm = _ttm_metric("invest_joint_income")
    _invest_ttm = _ttm_metric("invest_income")
    _deduct_ttm = _f(_d(fin.get("ttm")).get("deduct_profit"))
    _purity_identity_basis = "pretax_estimate_0.85"
    if _deduct_ttm is not None and _np_ttm_base is not None:
        # V4.2 严格税后归母恒等式：非经常噪音 = 归母TTM − 扣非归母TTM；核心自营 = 扣非归母TTM − 联营合营TTM
        _noise_ttm = round(_np_ttm_base - _deduct_ttm, 4)
        _core_adj_ttm = round(_deduct_ttm - (_joint_ttm or 0.0), 4)
        _purity_identity_basis = "deduct_profit_ttm"
    else:
        _noise_parts_ttm = [_ttm_metric(k) for k in ("fairvalue_change_income", "asset_disposal_income", "other_income")]
        _noise_ttm = round(sum(x for x in _noise_parts_ttm if x is not None), 4) if any(x is not None for x in _noise_parts_ttm) else None
        if _noise_ttm is not None:
            _noise_ttm = round(_noise_ttm * 0.85, 4)
        _core_adj_ttm = None
        if _np_ttm_base is not None:
            _core_adj_ttm = round(_np_ttm_base - (_joint_ttm or 0.0) - (_noise_ttm or 0.0), 4)

    def _pp_share(v):
        return round(v / _np_ttm_base * 100.0, 1) if (v is not None and _np_ttm_base and _np_ttm_base > 0) else None

    profit_purity = {
        "baseProfitTTM": round(_np_ttm_base, 4) if isinstance(_np_ttm_base, (int, float)) else None,
        "period": _period0,
        "periodMonths": _pm0,
        "ttmBasis": "rolling_4q" if _pm0 < 12 and len(_pe_rows) >= 3 else ("latest_annual" if _pm0 >= 12 else "scaled_to_np_ttm"),
        "identityBasis": _purity_identity_basis,
        "deductParentProfitTTM": _deduct_ttm,
        "coreAdjustedProfit": _core_adj_ttm,
        "coreAdjustedParentProfitTTM": _core_adj_ttm,
        "associateJointIncome": _joint_ttm,
        "associateJointIncomeTTM": _joint_ttm,
        "associateShareOfProfit": _pp_share(_joint_ttm),
        "associateShareOfProfitTTM": _pp_share(_joint_ttm),
        "investIncomeTotal": _invest_ttm,
        "investIncomeTTM": _invest_ttm,
        "investShareOfProfit": _pp_share(_invest_ttm),
        "investShareOfProfitTTM": _pp_share(_invest_ttm),
        "nonRecurringNoise": _noise_ttm,
        "nonRecurringNoiseTTM": _noise_ttm,
        "note": f"统一 TTM 归母口径金额锚（最新报告期 {_period0}，YTD 为 {_pm0} 个月累计仅作占比诊断）",
    }
    # 原 YTD 口径单独保留为 profitPurityYtd 供结构占比诊断
    _joint_ytd = _f(_pe0.get("invest_joint_income"))
    _invest_ytd = _f(_pe0.get("invest_income"))
    _noise_parts_ytd = [_f(_pe0.get(k)) for k in ("fairvalue_change_income", "asset_disposal_income", "other_income")]
    _noise_ytd = round(sum(x for x in _noise_parts_ytd if x is not None), 4) if any(x is not None for x in _noise_parts_ytd) else None
    _core_ytd = (round(_np_ytd_base - (_joint_ytd or 0.0) - (_noise_ytd or 0.0), 4)
                 if _np_ytd_base is not None else None)
    profit_purity_ytd = {
        "period": _period0, "periodMonths": _pm0,
        "baseProfitYtd": _np_ytd_base,
        "coreAdjustedProfitYtd": _core_ytd,
        "associateJointIncomeYtd": _joint_ytd,
        "investIncomeYtd": _invest_ytd,
        "nonRecurringNoiseYtd": _noise_ytd,
        "associateShareOfYtd": _pp_share(_joint_ytd),
        "note": f"仅 {_pm0} 个月累计 YTD 结构诊断，不得直接当全年金额锚",
    }
    _fv = _f(_pe0.get("fairvalue_change_income"))
    _disp = _f(_pe0.get("asset_disposal_income"))
    _oth = _f(_pe0.get("other_income"))
    # 前五大客户集中度（公告原文正则提取，无则 None）
    top5_customer_pct = None
    try:
        _rts = []
        if isinstance(raw_data.get("_report_tables"), dict):
            _rts.append(raw_data["_report_tables"])
        for _a in (raw_data.get("announcements") or []):
            if isinstance(_a, dict) and isinstance(_a.get("report_tables"), dict):
                _rts.append(_a["report_tables"])
        for _rt0 in _rts:
            _cs0 = _rt0.get("customer_supplier") if isinstance(_rt0.get("customer_supplier"), dict) else {}
            if _cs0.get("top5_customer_pct") is not None:
                top5_customer_pct = float(_cs0["top5_customer_pct"])
                break
        if top5_customer_pct is None:
            _ann_blob = " ".join(str(a.get("text") or "") for a in (raw_data.get("announcements") or []) if isinstance(a, dict))
            if _ann_blob:
                _cm = re.search(r"前[五5]名客户[^。；\n]{0,180}?(?:占(?:年度)?销售总额|占比|比例)[^0-9]{0,16}(\d{1,3}(?:\.\d+)?)\s*%", _ann_blob)
                if not _cm:
                    _cm = re.search(r"前[五5]名客户[^。；\n]{0,180}?(\d{1,3}(?:\.\d+)?)\s*%", _ann_blob)
                if _cm:
                    top5_customer_pct = float(_cm.group(1))
    except Exception:
        top5_customer_pct = None
    _rev_base = rev_ytd if (rev_ytd and rev_ytd > 0) else None
    def _ratio_pct(v):
        return round(v / _rev_base * 100.0, 2) if (v is not None and _rev_base) else None
    expense_breakdown = {
        "period": pe0.get("period"),
        "revenue": _rev_base,
        "sale_expense": _f(pe0.get("sale_expense")), "manage_expense": _f(pe0.get("manage_expense")),
        "research_expense": _f(pe0.get("research_expense")), "finance_expense": _f(pe0.get("finance_expense")),
        "sale_expense_ratio": _ratio_pct(_f(pe0.get("sale_expense"))),
        "manage_expense_ratio": _ratio_pct(_f(pe0.get("manage_expense"))),
        "research_expense_ratio": _ratio_pct(_f(pe0.get("research_expense"))),
        "finance_expense_ratio": _ratio_pct(_f(pe0.get("finance_expense"))),
        "asset_impairment_loss": _f(pe0.get("asset_impairment_loss")),
        "credit_impairment_loss": _f(pe0.get("credit_impairment_loss")),
        "asset_impairment_ratio": _ratio_pct(_f(pe0.get("asset_impairment_loss"))),
        "credit_impairment_ratio": _ratio_pct(_f(pe0.get("credit_impairment_loss"))),
        "operate_profit": _f(pe0.get("operate_profit")),
        "fairvalue_change_income": _fv, "asset_disposal_income": _disp, "other_income": _oth,
    }

    # ---- V4.2 动态运行率普通股净资产锚 ----
    _q_nps = []
    for _q in quarterly[:3]:
        if isinstance(_q, dict) and _f(_q.get("net_profit")) is not None:
            _q_nps.append(_f(_q.get("net_profit")))
    _latest2q_ann = None
    if len(_q_nps) >= 2:
        _latest2q_ann = round((_q_nps[0] + _q_nps[1]) * 2.0, 4)
    elif len(_q_nps) == 1:
        _latest2q_ann = round(_q_nps[0] * 4.0, 4)
    _erosion_adj_eq = None
    if (ordinary_parent_equity is not None and np_ttm is not None and np_ttm < 0
            and ocf_ttm is not None and ocf_ttm < 0):
        _erosion_ref = min(np_ttm, _latest2q_ann if _latest2q_ann is not None else np_ttm)
        _erosion_adj_eq = round(max(0.0, ordinary_parent_equity + 0.5 * _erosion_ref), 4)
    _cash_accretion_pct = None
    if (np_ttm is not None and np_ttm > 0 and ocf_ttm is not None and ocf_ttm >= 0.85 * np_ttm
            and ordinary_parent_equity and ordinary_parent_equity > 0
            and np_ttm / ordinary_parent_equity >= 0.25):
        _cash_accretion_pct = round(np_ttm / ordinary_parent_equity * 100.0, 1)
    dynamic_book_equity = {
        "latest2qAnnualizedNp": _latest2q_ann,
        "erosionAdjustedEquity": _erosion_adj_eq,
        "cashProfitAccretionPct": _cash_accretion_pct,
        "note": ("TTM 亏损且 OCF 为负：按半年失血缓冲保守下调普通股净资产" if _erosion_adj_eq is not None else
                 ("高 ROE 现金暴利年：未分配现金利润将增厚期末普通股净资产" if _cash_accretion_pct is not None else "")),
    }

    # ---- V4.2 真自由现金流分红质量校验 ----
    dividend_quality = {}
    dividend_yield_clean = None
    dividend_suspended = False
    try:
        from .data_profile import compute_clean_dividend
        _dq = compute_clean_dividend(raw_data, price=price, annual=annual, np_ttm=np_ttm)
        dividend_yield_clean = _f(_dq.get("dividend_yield"))
        dividend_suspended = bool(_dq.get("dividend_suspended"))
        _cum_div = _f(_cum_div_3y) or 0.0
        _fcf_cov = (round(fcf_3y_sum / _cum_div, 3)
                    if (fcf_3y_sum is not None and _cum_div > 0) else None)
        _true_bond = bool(
            dividend_yield_clean is not None and dividend_yield_clean >= 3.0
            and np_ttm is not None and np_ttm > 0 and not dividend_suspended
            and fcf_3y_sum is not None and fcf_3y_sum > 0
            and _fcf_cov is not None and _fcf_cov >= 0.80
            and ex_contract_debt_ratio is not None and ex_contract_debt_ratio <= 0.68
        )
        dividend_quality = {
            "dividendYieldClean": dividend_yield_clean,
            "annualDps": _dq.get("annual_dps"),
            "dividendSuspended": dividend_suspended,
            "fcf3ySum": fcf_3y_sum,
            "cumulativeDividend3yEst": _cum_div_3y,
            "fcfDividendCoverage3y": _fcf_cov,
            "trueDividendBondEligible": _true_bond,
            "note": ("" if _true_bond else
                     ("自由现金流未覆盖分红或高杠杆，不构成类债保护" if _fcf_cov is not None and _fcf_cov < 0.80 else
                      ("最新财年停分红/亏损残留股息率已清洗" if dividend_suspended else "未满足真类债分红资格"))),
        }
    except Exception:  # noqa: BLE001
        dividend_quality = {"dividendYieldClean": dividend_yield_clean, "dividendSuspended": dividend_suspended,
                            "trueDividendBondEligible": False, "note": "股息质量计算异常，按不满足类债处理"}

    # ---- V4.2 现价反推透支历史5年峰值倍数 ----
    _peak_candidates = []
    for _a in annual[:5]:
        if isinstance(_a, dict) and _f(_a.get("net_profit")) is not None:
            _peak_candidates.append((_f(_a.get("net_profit")), str(_a.get("period") or "")[:4]))
    if np_ttm is not None:
        _peak_candidates.append((np_ttm, "TTM"))
    _hist_peak_profit = None
    _hist_peak_year = None
    if _peak_candidates:
        _hp_v, _hp_y = max(_peak_candidates, key=lambda x: x[0])
        if _hp_v is not None and _hp_v > 0:
            _hist_peak_profit = round(_hp_v, 4)
            _hist_peak_year = _hp_y
    _hist_revs5 = [_f(a.get("revenue")) for a in annual[:5] if isinstance(a, dict) and _f(a.get("revenue")) is not None]
    _hist_peak_rev = round(max(_hist_revs5), 4) if _hist_revs5 else None
    reverse_tension = {
        "implied15xProfit": round(mcap / 15.0, 2) if mcap else None,
        "implied25xProfit": round(mcap / 25.0, 2) if mcap else None,
        "histPeakProfit5y": _hist_peak_profit,
        "peakYear": _hist_peak_year,
        "histPeakRevenue5y": _hist_peak_rev,
        "implied15xVsHistPeak": (round((mcap / 15.0) / _hist_peak_profit, 2)
                                 if (mcap and _hist_peak_profit and _hist_peak_profit > 0) else None),
        "implied25xVsHistPeak": (round((mcap / 25.0) / _hist_peak_profit, 2)
                                 if (mcap and _hist_peak_profit and _hist_peak_profit > 0) else None),
    }

    _l3_for_rank = ((raw_data.get("highlight") or {}).get("industry_l3") or [None])[0] or str((raw_data.get("profile") or {}).get("industry") or "")
    return {
        "industryL3": str(_l3_for_rank or ""),
        "cipRatioToFixedAsset": round(_cip0 / _fa0, 3) if _fa0 > 0 else None,
        "cipDepreciationCliff": cip_cliff,
        "capexHarvestInflection": capex_harvest,
        "capexCycleSignals": capex_signals,
        "cumulativeDividend3yEst": _cum_div_3y,
        "annualNetProfitYoy": _ann_np_yoy,
        "profitPositive3Years": _3y_prof_pos,
        "businessChangeFlags": biz_change_signals[:5],
        "hasHighBusinessChange": any(x.get("severity") == "high" for x in biz_change_signals),
        "mcap": mcap, "shares": shares, "price": price, "parentEquity": equity,
        "otherEquityTool": round(other_equity_tool, 4),
        "ordinaryParentEquity": ordinary_parent_equity,
        "exContractDebtRatio": ex_contract_debt_ratio,
        "fullObligationPaybackYears": full_obligation_payback_years,
        "capexToOcf5y": capex_to_ocf5y,
        "capexSum5y": _capex_sum5, "ocfSum5y": _ocf_sum5,
        "gm3yTrajectory": gm3y_trajectory,
        "arInvVsRevDivergence": ar_inv_rev_div,
        "marketImpliedAnchors": market_implied_anchors,
        "profitPurity": profit_purity,
        "profitPurityYtd": profit_purity_ytd,
        "expenseBreakdown": expense_breakdown,
        "ocfTTM": ocf_ttm,
        "top5CustomerPct": top5_customer_pct,
        "dynamicBookEquity": dynamic_book_equity,
        "latest2qAnnualizedNp": _latest2q_ann,
        "erosionAdjustedEquity": _erosion_adj_eq,
        "dividendQuality": dividend_quality,
        "dividendYieldClean": dividend_yield_clean,
        "dividendSuspended": dividend_suspended,
        "reverseValuationTension": reverse_tension,
        "roicTTM": round(roic, 2) if roic is not None else None,
        "roic": round(roic, 2) if roic is not None else None,
        "sustainableProfit": round(np_sus, 4) if np_sus is not None else None,
        "normalProfitRef": norm_np_ref,
        "normalProfitRefNote": norm_np_origin,
        "ttmNetProfit": np_ttm,
        "broadCash": broad_cash, "cashBasisNote": "货币资金+交易性金融资产(理财)×0.85（0.85为系统折扣）",
        "interestBearingDebt": ib_v if ib_known else None,
        "netIbDebt": net_ib_debt, "netCashYi": net_cash_yi,
        "ibRepayYears": ib_repay_years, "trueDebtPeIb": true_pe_ib,
        "truePeIbMarketCapAfterNetCash": true_pe_ib_net_cash,
        "netTotalObligationExContract": net_total_obligation,
        "truePeFullLiabExContractLiab": true_pe_full_liab_ex_cl,
        "truePeFullObligationNetCash": true_pe_full_obligation_net_cash,
        "ibToEquity": round(ib_to_equity, 3) if ib_to_equity is not None else None,
        "debtRiskFlag": debt_risk_flag,
        "fcf3ySum": fcf_3y_sum, "fcfConversion": _fcf_conversion(annual),
        "longEquityInvest": round(long_eq_inv, 2), "goodwill": round(goodwill, 2),
        "associateIncomeLatest": pe0.get("invest_joint_income"),
        "investIncomeLatest": pe0.get("invest_income"),
        "minorityProfitLatest": pe0.get("minority_profit"),
        "minorityRatioEst": _minority_ratio(pe0, inc0),
        "latestQuarter": lq.get("quarter") or None,
        "latestQuarterRevenue": _f(lq.get("revenue")),
        "latestQuarterProfit": _f(lq.get("net_profit")),
        "latestQuarterDeduct": _f(lq.get("deduct_profit")),
        "latestQuarterRevenueYoy": _f(lq.get("revenue_yoy_q")),
        "latestQuarterDeductYoy": _f(lq.get("deduct_yoy_q")),
        "latestQuarterGrossMargin": _f(lq.get("gross_margin")),
        "annualGrossMarginMedian5": round(gm_med5, 2) if gm_med5 is not None else None,
        "currentGrossMarginYtd": cur_gm,
        "downsideFloor": downside_floor,
        "shuangxingFloor": shuangxing_floor,
        "redFlags": red_flags,
        "redFlagCount": len(red_flags),
        "fatalRedFlagCount": sum(1 for f in red_flags if f["severity"] == "high"),
    }


def eq_round(x):
    return round(x, 2)


def _fcf_conversion(annual: list[dict]) -> Optional[float]:
    rows = [a for a in annual[:5] if _f(a.get("net_profit")) is not None and _f(a.get("fcf")) is not None]
    if len(rows) < 3:
        return None
    np_sum = sum(float(a["net_profit"]) for a in rows)
    fcf_sum = sum(float(a["fcf"]) for a in rows)
    if np_sum <= 0:
        return None
    return round(fcf_sum / np_sum, 3)


def _minority_ratio(pe0: dict, inc0: dict) -> Optional[float]:
    np_parent = _f(inc0.get("net_profit"))
    mi = _f(pe0.get("minority_profit"))
    if mi is None or mi <= 0 or np_parent is None or (np_parent + mi) <= 0:
        return None
    r = mi / (np_parent + mi)
    return round(min(max(r, 0.0), 0.45), 4)


def _is_region_or_elim(item: str) -> bool:
    return any(w in item for w in ("境内", "境外", "国内", "海外", "内销", "外销", "抵消", "抵销", "合计", "总计", "未分配", "其他业务"))
