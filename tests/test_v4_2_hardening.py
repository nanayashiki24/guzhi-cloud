# -*- coding: utf-8 -*-
"""V4.2 本地深度攻坚测试：假股息清理、股息质量、动态净资产、六锚直抽、透支峰值门禁与红旗检测。"""
from __future__ import annotations

from valuation_expert.assumption_auditor import audit_bespoke_model
from valuation_expert.data_profile import compute_clean_dividend
from valuation_expert.forensics import compute_forensics
from valuation_expert.report_tables import (
    parse_backlog_and_orders,
    parse_capacity_and_monthly_brief,
    parse_customer_supplier_concentration,
    parse_report_tables,
)
from scripts.run_local_stage4_bench import detect_red_flags


def _raw_common():
    return {
        "name": "测试公司", "code": "000001",
        "quote": {"price": 10.0, "market_cap": 100.0, "total_shares": 10.0, "pb": 1.0, "pe_ttm": 10.0,
                  "dividend_yield": 0.0},
        "finance": {
            "ttm": {"net_profit": 10.0, "revenue": 100.0, "ocf": 12.0},
            "income": [{"period": "2026-09-30", "revenue": 75.0, "net_profit": 7.5, "deduct_profit": 7.0}],
            "balance": [{"period": "2026-09-30", "total_assets": 500.0, "total_liabilities": 200.0,
                         "contract_liab": 20.0, "parent_equity": 100.0, "other_equity_tool": 0.0,
                         "short_loan": 10.0, "long_loan": 10.0, "monetary_funds": 30.0,
                         "accounts_receivable": 20.0, "inventory": 20.0, "fixed_asset": 80.0, "cip": 10.0}],
            "annual": [
                {"period": "2025-12-31", "revenue": 100.0, "net_profit": 10.0, "gross_margin": 25.0, "capex": 20.0, "ocf": 40.0, "fcf": 20.0, "roic": 12.0},
                {"period": "2024-12-31", "revenue": 98.0, "net_profit": 9.8, "gross_margin": 24.0, "capex": 20.0, "ocf": 38.0, "fcf": 18.0, "roic": 11.0},
                {"period": "2023-12-31", "revenue": 96.0, "net_profit": 9.5, "gross_margin": 25.0, "capex": 18.0, "ocf": 35.0, "fcf": 17.0, "roic": 10.0},
            ],
            "quarterly": [{"quarter": "2026Q3", "revenue": 25.0, "net_profit": 2.5, "deduct_yoy_q": 2.0, "gross_margin": 25.0}],
            "profit_extra": [{"period": "2026-09-30", "invest_joint_income": 0.0, "invest_income": 0.0}],
            "cashflow": [{"period": "2026-09-30", "ocf": 9.0, "capex": 5.0, "fcf": 4.0}],
        },
        "dividend": [], "announcements": [], "segments": [],
        "valuation_history": {"pb_mrq": {"median": 1.5, "p10": 1.0, "p90": 2.0}},
        "macro": {"yield_10y": 1.8},
    }


def test_ghost_dividend_cleanup_and_dividend_quality():
    raw = _raw_common()
    raw["quote"]["price"] = 2.31
    raw["quote"]["dividend_yield"] = 29.44  # 旧行情残留静态假股息
    raw["finance"]["ttm"]["net_profit"] = -80.0
    raw["finance"]["annual"][0]["net_profit"] = -50.0
    raw["dividend"] = [{"date": "2022-12-31", "ex_date": "2022-08-01", "cash_div_per_10": 3.0}]
    dq = compute_clean_dividend(raw, price=2.31)
    assert dq["dividend_yield"] == 0.0 and dq["dividend_suspended"] is True
    fx = compute_forensics(raw, None)
    assert fx["dividendYieldClean"] == 0.0 and fx["dividendSuspended"] is True
    assert fx["dividendQuality"]["trueDividendBondEligible"] is False


def test_true_dividend_bond_requires_fcf_coverage():
    raw = _raw_common()
    raw["quote"]["price"] = 10.0
    raw["finance"]["annual"] = [
        {"period": "2025-12-31", "revenue": 100.0, "net_profit": 10.0, "gross_margin": 25.0, "ocf": 55.0, "capex": 15.0, "fcf": 40.0},
        {"period": "2024-12-31", "revenue": 98.0, "net_profit": 10.0, "gross_margin": 24.0, "ocf": 55.0, "capex": 15.0, "fcf": 40.0},
        {"period": "2023-12-31", "revenue": 96.0, "net_profit": 10.0, "gross_margin": 25.0, "ocf": 55.0, "capex": 15.0, "fcf": 40.0},
    ]
    # 每年现金分红 0.4 元/股 × 10亿股 = 4亿/年，3年12亿；3年FCF=120亿，覆盖10倍
    raw["dividend"] = [
        {"date": "2025-12-31", "ex_date": "2026-06-01", "cash_div_per_10": 4.0},
        {"date": "2024-12-31", "ex_date": "2025-06-01", "cash_div_per_10": 4.0},
        {"date": "2023-12-31", "ex_date": "2024-06-01", "cash_div_per_10": 4.0},
    ]
    fx = compute_forensics(raw, None)
    dq = fx["dividendQuality"]
    assert fx["dividendYieldClean"] == 4.0
    assert fx["dividendSuspended"] is False
    assert dq["fcfDividendCoverage3y"] >= 0.8
    assert dq["trueDividendBondEligible"] is True

    # 分红超过自由现金流覆盖 -> 不得作为类债保护
    raw2 = _raw_common()
    raw2["quote"]["price"] = 10.0
    raw2["finance"]["annual"] = [
        {"period": "2025-12-31", "revenue": 100.0, "net_profit": 10.0, "gross_margin": 25.0, "ocf": 12.0, "capex": 10.0, "fcf": 2.0},
        {"period": "2024-12-31", "revenue": 98.0, "net_profit": 10.0, "gross_margin": 24.0, "ocf": 12.0, "capex": 10.0, "fcf": 2.0},
        {"period": "2023-12-31", "revenue": 96.0, "net_profit": 10.0, "gross_margin": 25.0, "ocf": 12.0, "capex": 10.0, "fcf": 2.0},
    ]
    raw2["dividend"] = list(raw["dividend"])
    fx2 = compute_forensics(raw2, None)
    assert fx2["dividendQuality"]["trueDividendBondEligible"] is False


def test_dynamic_book_equity_erosion_and_cash_accretion():
    raw = _raw_common()
    raw["finance"]["ttm"]["net_profit"] = -10.0
    raw["finance"]["ttm"]["ocf"] = -20.0
    raw["finance"]["quarterly"] = [
        {"quarter": "2026Q3", "net_profit": -8.0}, {"quarter": "2026Q2", "net_profit": -6.0},
    ]
    fx = compute_forensics(raw, None)
    dbe = fx["dynamicBookEquity"]
    assert fx["latest2qAnnualizedNp"] == -28.0
    assert fx["erosionAdjustedEquity"] == 86.0  # 100 + 0.5*min(-10,-28)=86
    assert dbe["erosionAdjustedEquity"] == 86.0

    raw2 = _raw_common()
    raw2["finance"]["ttm"]["net_profit"] = 30.0
    raw2["finance"]["ttm"]["ocf"] = 30.0
    raw2["finance"]["balance"][0]["parent_equity"] = 100.0
    fx2 = compute_forensics(raw2, None)
    assert fx2["dynamicBookEquity"]["cashProfitAccretionPct"] == 30.0


def test_six_anchor_parsers_and_report_tables():
    cust = parse_customer_supplier_concentration(
        "前五名客户销售额合计576,030.47万元，占年度销售总额88.66%；其中前五名客户销售额中关联方销售额0.00万元。"
        "前五名供应商采购额占年度采购总额比例为42.35%。")
    assert cust["top5_customer_pct"] == 88.66 and cust["top5_supplier_pct"] == 42.35
    orders = parse_backlog_and_orders(
        "报告期末在手订单金额约123.45亿元，新签订单金额35.6亿元，预计1-2年内确认收入。")
    assert orders["backlog_yi"] == 123.45 and orders["new_orders_yi"] == 35.6
    assert "1-2年" in orders["delivery_cycle_hint"]
    cap = parse_capacity_and_monthly_brief(
        "设计产能50万吨，产能利用率85.3%，在建产能10万吨，预计2027年投产。")
    assert cap["design_capacity"] == 50.0 and cap["capacity_utilization_pct"] == 85.3
    assert cap["under_construction_capacity"] == 10.0
    anns = [{"title": "2026年11月份销售简报", "date": "2026-12-05", "kind": "销售简报",
             "text": "2026 年 11 月份，公司销售商品猪 598.9 万头；商品猪销售均价 8.93 元/公斤。"}]
    mb = parse_capacity_and_monthly_brief("", anns=anns)["monthly_brief"]
    assert mb["volume"] == 598.9 and mb["volume_unit"] == "万头"
    assert mb["avg_price"] == 8.93 and mb["price_unit"] == "元/公斤"
    r = parse_report_tables("前五名客户销售额占年度销售总额88.66%。在手订单金额100亿元。设计产能50万吨，产能利用率80%。")
    assert r["customer_supplier"]["top5_customer_pct"] == 88.66
    assert r["backlog_orders"]["backlog_yi"] == 100.0
    assert r["capacity_monthly"]["design_capacity"] == 50.0


def _good_fx(**kw):
    fx = {
        "ttmNetProfit": 10.0, "parentEquity": 100.0, "ordinaryParentEquity": 100.0,
        "currentGrossMarginYtd": 25.0, "annualGrossMarginMedian5": 25.0,
        "gm3yTrajectory": {"range_pp": 2.0, "monotonic_decline_3y": False},
        "roicTTM": 12.0, "fcfConversion": 1.0, "fcf3ySum": 30.0,
        "exContractDebtRatio": 0.3, "netIbDebt": -20.0, "minorityRatioEst": 0.0,
        "shares": 10.0, "capexToOcf5y": 0.5, "marketImpliedAnchors": {"pb": {"median": 2.0}},
        "truePeFullObligationNetCash": 8.0, "ocfTTM": 20.0, "profitPositive3Years": True,
        "downsideFloor": {"positive": True},
        "reverseValuationTension": {"histPeakProfit5y": 50.0, "peakYear": "2025", "implied15xVsHistPeak": 2.67},
        "dividendQuality": {"trueDividendBondEligible": False},
    }
    fx.update(kw)
    return fx


def _good_raw():
    r = _raw_common()
    return r


def _profit_model(pe=(10, 12, 15), profit=(10, 10, 10)):
    return {
        "title": "归母利润×PE", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "pe": {"low": pe[0], "base": pe[1], "high": pe[2]},
        "business_units": [{
            "id": "u1", "name": "核心业务", "role": "core_cashcow", "pricing_power": "differentiated_leader",
            "topology": "T5", "variables": [{
                "id": "np", "var_role": "profit", "label": "归母净利润", "unit": "亿元",
                "low": profit[0], "base": profit[1], "high": profit[2], "direction": "higher_better",
                "source_type": "fact_base", "anchor_basis": "fact_base", "source_quote": "底座事实",
            }],
            "pe": {"low": pe[0], "base": pe[1], "high": pe[2]},
        }],
        "bridge_items": [],
    }


def test_reverse_peak_gate_blocks_unsupported_and_allows_verified_order():
    model = _profit_model(pe=(15, 20, 24), profit=(100, 100, 100))
    # baseCap=2000 → 15x 等效 133.3 亿 > 历史峰值 50 亿 × 2
    audit = audit_bespoke_model(model, {}, {}, _good_fx(ttmNetProfit=100.0), None, _good_raw())
    assert any(r["code"] == "REVERSE_PEAK_UNSUPPORTED" for r in audit["rules"])
    assert audit["status"] == "reference_only"

    pack = {"by_qid": {"q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing",
                              "numeric_value": 500.0, "target_fact": "在手订单金额",
                              "fact_summary": "在手订单金额500亿元", "verbatim_quote": "在手订单金额500亿元"}}}
    audit2 = audit_bespoke_model(model, {}, pack, _good_fx(ttmNetProfit=100.0), None, _good_raw())
    assert not any(r["code"] == "REVERSE_PEAK_UNSUPPORTED" for r in audit2["rules"])


def test_dividend_bond_gate_requires_true_eligibility():
    model = {
        "title": "分红折现类债", "pricing_power": "monopoly_brand", "valuation_mode": "dividend_bond",
        "pe": {"low": 10, "base": 12, "high": 15},
        "business_units": [{
            "id": "u1", "name": "分红资产", "role": "core_cashcow", "pricing_power": "monopoly_brand",
            "topology": "T5", "profit_mode": "dividend_bond",
            "variables": [
                {"id": "div", "var_role": "dividend", "label": "年度分红", "unit": "亿元", "low": 5, "base": 5, "high": 5,
                 "source_type": "fact_base", "anchor_basis": "fact_base"},
                {"id": "yield_pct", "var_role": "yield", "label": "要求回报率", "unit": "%", "low": 3.0, "base": 3.0, "high": 3.0,
                 "direction": "lower_better", "source_type": "assumption", "anchor_basis": "assumption"},
            ],
        }],
        "bridge_items": [],
    }
    audit = audit_bespoke_model(model, {}, {}, _good_fx(ttmNetProfit=10.0, dividendQuality={"trueDividendBondEligible": False}), None, _good_raw())
    assert any(r["code"] == "DIVIDEND_QUALITY_GATE" for r in audit["rules"])
    assert audit["status"] == "reference_only"


def test_bench_red_flag_detector_all_categories():
    snap = {
        "status": "reliable", "caps": {"bearCap": 100.0, "baseCap": 2000.0, "bullCap": 3000.0},
        "ttmNetProfit": 10.0, "ocfTTM": -5.0, "baseParentProfit": 50.0, "price": 1.0, "marketCap": 100.0,
        "buyPrice": 2.0, "dividendYieldClean": 0.0,
        "quantitativeTriggers": [{"t": "滚动归母净利润（当前基准 10 亿元）", "confirm": "≥10亿", "falsify": "<10亿"}],
        "dimensionErrors": [{"message": "x"}],
    }
    flags = detect_red_flags(snap)
    for f in ("RF1_FAKE_RELIABLE", "RF2_BUY_ABOVE_PRICE", "RF3_EXTREME_DEVIATION", "RF5_ZERO_BAND_TRIGGER", "RF6_DIM_ERROR"):
        assert f in flags, flags
    snap2 = {"status": "reference_only", "ttmNetProfit": -5.0, "dividendYieldClean": 4.5, "caps": None, "dimensionErrors": []}
    assert "RF4_STALE_DIVIDEND" in detect_red_flags(snap2)

def test_t6_pb_equity_with_variables_not_misclassified_insufficient():
    """正利润 T6+pb_equity 携带变量时，核心普通股权益须计入 provenance，不得被 core_var_n==0 误判信息不足。"""
    model = {
        "title": "普通股权益×PB", "pricing_power": "differentiated_leader",
        "valuation_mode": "pb_equity", "pe": {"low": 0.6, "base": 0.9, "high": 1.2},
        "business_units": [{
            "id": "u1", "name": "普通股归母权益", "role": "core_cashcow",
            "pricing_power": "differentiated_leader", "topology": "T6", "profit_mode": "pb_equity",
            "pe": {"low": 0.6, "base": 0.9, "high": 1.2},
            "variables": [
                {"id": "equity", "var_role": "equity", "label": "普通股归母权益", "unit": "亿元",
                 "low": 100, "base": 100, "high": 100, "source_type": "fact_base", "anchor_basis": "fact_base"},
                {"id": "pb", "var_role": "multiple", "label": "PB", "unit": "x",
                 "low": 0.6, "base": 0.9, "high": 1.2, "source_type": "assumption", "anchor_basis": "assumption"},
            ],
        }],
        "bridge_items": [],
    }
    fx = _good_fx()
    fx["roicTTM"] = 2.0
    fx["roic"] = 2.0
    audit = audit_bespoke_model(model, {}, {}, fx, None, _good_raw())
    assert audit["status"] != "insufficient_anchor"
    assert audit["provenance"]["coreVars"] >= 1
    assert not any("模型无非资产类核心驱动变量" in str(g) for g in (audit.get("gaps") or []))
    # 纯 T6 无变量无表达式仍须判信息不足
    pure = {"title": "纯资产底", "valuation_mode": "direct_mcap",
            "business_units": [{"id": "u1", "name": "资产", "topology": "T6", "variables": []}],
            "bridge_items": []}
    audit2 = audit_bespoke_model(pure, {}, {}, _good_fx(), None, _good_raw())
    assert audit2["status"] == "insufficient_anchor"


# ================= V4.2 签收裁定 3 处微调回归测试 =================

def test_microfix1_negative_ocf_low_pe_blocked():
    """宝钢包装式漏网：PE<=22 但 ocfTTM<=0，无 CapEx 收获拐点时必须降 reference_only。"""
    model = _profit_model(pe=(10, 12, 14), profit=(2.5, 2.5, 2.5))
    fx = _good_fx(ttmNetProfit=2.5, ocfTTM=-4.24, capexHarvestInflection=False)
    fx["capexHarvestInflection"] = False
    audit = audit_bespoke_model(model, {}, {}, fx, None, _good_raw())
    assert audit["status"] == "reference_only"
    assert any(r["code"] == "STABILITY_CASH_WC_GATE" for r in audit["rules"])

    # CapEx 收获拐点已成立时，不因本条 OCF 负值触发（若无其他门禁应可保持 reliable）
    fx2 = _good_fx(ttmNetProfit=2.5, ocfTTM=-4.24)
    fx2["capexHarvestInflection"] = True
    audit2 = audit_bespoke_model(model, {}, {}, fx2, None, _good_raw())
    assert not any(r["code"] == "STABILITY_CASH_WC_GATE" for r in audit2["rules"])


def test_microfix1_latest2q_loss_and_ib_repay_and_cost_leader_discount():
    """武商式边界：近两季年化转亏 或 净有息债还债>12 年 → reference_only，且 ROIC<6% 正利润不享受成本龙头豁免。"""
    model = _profit_model(pe=(8, 10, 12), profit=(1.2, 1.2, 1.2))
    # 正利润微利衰退百货：gm_med=47、fcf3y>0、低杠杆，但 np_ttm>0 且 roic=1.34
    fx = _good_fx(ttmNetProfit=1.47, ocfTTM=11.96, roicTTM=1.34, roic=1.34,
                  fcf3ySum=15.0, netIbDebt=58.4, exContractDebtRatio=0.3,
                  annualGrossMarginMedian5=47.0, gm3yTrajectory={"range_pp": 3.0, "monotonic_decline_3y": False})
    raw = _good_raw()
    # 构造低净利率、低 ROE 触发薄利困境条件
    raw["finance"]["ttm"]["revenue"] = 60.0
    raw["finance"]["ttm"]["net_profit"] = 1.47
    raw["finance"]["balance"][0]["parent_equity"] = 90.0
    raw["finance"]["balance"][0]["monetary_funds"] = 30.0
    fx["latest2qAnnualizedNp"] = -0.583
    fx["dynamicBookEquity"] = {"latest2qAnnualizedNp": -0.583}
    fx["ibRepayYears"] = 48.6
    audit = audit_bespoke_model(model, {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only"
    rule_codes = [r["code"] for r in audit["rules"]]
    assert "STABILITY_CASH_WC_GATE" in rule_codes
    assert "CYCLE_COST_LEADER_RESILIENCE" not in rule_codes
    assert float(audit["safety_discount"]) <= 0.7 + 1e-6

    # 仅 ibRepayYears>12（近两季和 OCF 正常）也须拦截
    fx3 = _good_fx(ttmNetProfit=2.5, ocfTTM=20.0)
    fx3["ibRepayYears"] = 15.5
    audit3 = audit_bespoke_model(model, {}, {}, fx3, None, _good_raw())
    assert audit3["status"] == "reference_only"


def test_microfix2_sanity_caps_high_pe_exemption_and_unit_guard():
    from valuation_expert.recipes import _sanity_caps

    class _P:
        derived = {"market_cap": 205.81, "parent_equity": 54.0, "ttm_net_profit": 0.428}
    gaps = []
    # 600316 洪都航空：baseCap=6.0（约 mcap/34），真实 PE=481x，base >= 5*np_ttm(2.14) → 保留
    kept = _sanity_caps({"bearCap": 4.0, "baseCap": 6.0, "bullCap": 8.0}, _P(), gaps)
    assert kept is not None and kept["baseCap"] == 6.0
    assert any("预期溢价" in g for g in gaps)
    assert not any("风控纪律" in g for g in gaps)

    # 正常 PE 股（np_ttm=10亿，PE=20x）若 baseCap=1亿（差200倍）仍判单位错误丢弃
    class _P2:
        derived = {"market_cap": 200.0, "parent_equity": 50.0, "ttm_net_profit": 10.0}
    gaps2 = []
    assert _sanity_caps({"bearCap": 0.5, "baseCap": 1.0, "bullCap": 2.0}, _P2(), gaps2) is None
    assert any("按风控纪律不预测目标市值" in g for g in gaps2)


def test_microfix2_consecutive_loss_unmeasurable_gate():
    """汇金科技式：TTM<0 且最近 2 个完整年度归母净利均<=0，无已核验扭亏锚 → 直接 insufficient_anchor。"""
    model = _profit_model(pe=(10, 12, 15), profit=(0.2, 1.1, 2.0))
    raw = _good_raw()
    raw["finance"]["annual"][0]["net_profit"] = -0.15
    raw["finance"]["annual"][1]["net_profit"] = -0.21
    fx = _good_fx(ttmNetProfit=-0.33, ocfTTM=-1.0)
    audit = audit_bespoke_model(model, {}, {}, fx, None, raw)
    assert audit["status"] == "insufficient_anchor"
    assert any(r["code"] == "CONSECUTIVE_LOSS_UNMEASURABLE" for r in audit["rules"])

    # 对照：仅最近 1 年亏损（倒数第 2 年盈利），不触发连续亏损无锚
    raw2 = _good_raw()
    raw2["finance"]["annual"][0]["net_profit"] = -0.15
    raw2["finance"]["annual"][1]["net_profit"] = 3.0
    audit2 = audit_bespoke_model(model, {}, {}, _good_fx(ttmNetProfit=-0.33, ocfTTM=-1.0), None, raw2)
    assert audit2["status"] != "insufficient_anchor" or not any(r["code"] == "CONSECUTIVE_LOSS_UNMEASURABLE" for r in audit2["rules"])


def test_microfix3_annual_window_and_page_indices():
    from valuation_expert.data_sources.announcements import (
        _is_official_annual_title, _estimate_mda_page_indices, _ANN_CACHE_VER,
    )
    assert _is_official_annual_title("福能股份:福能股份2025年年度报告") is True
    assert _is_official_annual_title("2025年年度报告") is True
    assert _is_official_annual_title("2025年年度报告（修订版）") is True
    for bad in ("2025年年度报告摘要", "2026年半年度报告", "关于2025年年度报告披露的提示性公告",
                "兴业证券关于2025年持续督导年度报告", "关于举办2025年度报告网上业绩说明会的公告"):
        assert _is_official_annual_title(bad) is False, bad

    # 洪都航空目录：第三节 9 页、第四节 21 页
    toc1 = "第一节 释义 ...... 5\n第二节 公司简介和主要财务指标 ...... 5\n第三节 管理层讨论与分析 ......9\n第四节 公司治理、环境和社会 ...... 21\n第八节 财务报告 ......54"
    pgs1 = _estimate_mda_page_indices(toc1, 43)
    assert 2 <= len(pgs1) <= 3
    assert all(2 <= x <= 43 for x in pgs1)

    # 杭州银行目录：第四节 经营情况讨论与分析 17 页、第五节 58 页
    toc2 = "第一节 释义...... 8\n第四节 经营情况讨论与分析 ...... 17\n第五节 公司治理、环境和社会...... 58\n第九节 财务报告 ...... 102"
    pgs2 = _estimate_mda_page_indices(toc2, 78)
    assert len(pgs2) == 3 and all(2 <= x <= 78 for x in pgs2)
    assert pgs2[0] < pgs2[-1]
    assert _ANN_CACHE_VER == 4


def test_microfix3_fetch_announcements_window_and_no_urls(monkeypatch, tmp_path):
    import datetime as dt
    import json
    import valuation_expert.data_sources.announcements as ann_mod

    today = dt.date.today()
    d_annual = (today - dt.timedelta(days=280)).isoformat()  # 约 9 个月前，超 180 天但在 420 天内
    d_old_ann = (today - dt.timedelta(days=200)).isoformat()
    d_old_q = (today - dt.timedelta(days=250)).isoformat()   # 超 180 天的季报应剔除
    rows = [
        {"title": "测试股份:2025年年度报告摘要", "notice_date": d_annual, "art_code": "A0"},
        {"title": "测试股份:2025年年度报告", "notice_date": d_annual, "art_code": "A1"},
        {"title": "测试股份:2024年年度报告", "notice_date": d_old_ann, "art_code": "A2"},
        {"title": "测试股份:2025年第三季度报告", "notice_date": d_old_q, "art_code": "Q1"},
    ]

    class _S:
        def get(self, *a, **kw):
            class _R:
                status_code = 200
                def json(self):
                    return {"data": {"list": rows}}
            return _R()

    monkeypatch.setattr(ann_mod, "make_session", lambda timeout=12: _S())
    monkeypatch.setattr(ann_mod, "_ep_get", lambda k, d=None: "http://example.invalid/api" if k in ("announcement_list_url", "announcement_content_url") else None)
    monkeypatch.setattr(ann_mod, "_cninfo_recent_index", lambda *a, **kw: ([], ""))
    monkeypatch.setattr(ann_mod, "_cninfo_pdf_annual", lambda *a, **kw: (
        "测试股份2025年年度报告", d_annual, "pdf_1",
        "前五名客户销售额50000万元，占年度销售总额50.00%。2025 年年度报告管理层讨论与分析" + "经营数据详述。" * 60,
        {"customer_supplier": {"top5_customer_pct": 50.0, "verbatim_quote": "前五名客户销售额50000万元，占年度销售总额50.00%"}}))
    # 防止东财正文请求发出
    monkeypatch.setattr(ann_mod, "_BODY_CIRCUIT_OPEN", {"open": True})
    cf = tmp_path / "000001.json"
    monkeypatch.setattr(ann_mod, "_cache_file", lambda code: cf)

    out = ann_mod.fetch_announcements("000001", days=180, max_docs=4, use_cache=True)
    assert len(out) == 1 and out[0]["kind"] == "年度报告"
    assert out[0]["report_tables"]["customer_supplier"]["top5_customer_pct"] == 50.0
    assert "url" not in out[0]
    cached = json.loads(cf.read_text(encoding="utf-8"))
    assert cached["v"] == 4 and "url" not in cached["items"][0]


def test_volume_price_pdf_row_unit_and_spare_subsidiary():
    from valuation_expert.report_tables import parse_volume_price_table, parse_subsidiary_table
    txt = (
        "生产量比上年 销售量比上年 库存量比上年\n"
        "主要产品 单位 生产量 销售量 库存量\n"
        "增减（%） 增减（%） 增减（%）\n"
        "1、电力 万千瓦时 2,357,693.38 2,242,516.60 -2.36 -2.37\n"
        "其中：燃煤发电 万千瓦时 1,382,521.38 1,289,032.03 -2.24 -2.28\n"
    )
    vp = parse_volume_price_table(txt)
    assert vp and vp[0]["raw_unit"] == "万千瓦时"
    assert vp[0]["inventory"] is None  # 库存列空缺时不可把 -2.36 同比当库存量
    # 子公司空数字行不得 IndexError
    r = parse_subsidiary_table("主要控股参股公司分析\n某公司有限公司 净利润")
    assert isinstance(r.get("subsidiaries"), list)

def test_t1_force_gate_rejects_electric_price_and_macro_consumption():
    """电力股已核验发电量/上网电量 + 电价/燃料成本总额，不得误判为 T1 物理销量+完全成本对而强制 T1 打回。"""
    from valuation_expert.model_synthesizer import _v41_pack_verified_volume_cost
    pack = {"by_qid": {
        "q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 10.37,
               "unit": "亿千瓦时", "target_fact": "2025年全社会用电量", "fact_summary": "全国全社会用电量10.37亿千瓦时",
               "verbatim_quote": "2025年，全国全社会用电量10.37 万亿千瓦时，同比增长5.0%"},
        "q2": {"q_id": "q2", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 0.42,
               "unit": "元/千瓦时", "target_fact": "2025年平均上网电价", "fact_summary": "上网电价0.42元/千瓦时",
               "verbatim_quote": "2025年公司平均上网电价0.42元/千瓦时，同比持平"},
        "q3": {"q_id": "q3", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 97.99,
               "unit": "亿元", "target_fact": "2025年燃料成本总额", "fact_summary": "营业成本97.99亿元",
               "verbatim_quote": "营业成本97.99 亿元，同比降低8.39%"},
    }}
    vol_q, cost_q = _v41_pack_verified_volume_cost(pack)
    assert vol_q == [] and cost_q == []  # 三者都不构成可强制 T1 的成本对

    # 对照：生猪已核验真实销量（万头）+ 单位完全成本（元/kg）仍应正常触发 T1
    pack_pig = {"by_qid": {
        "q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 600.0,
               "unit": "万头", "target_fact": "2025年生猪出栏销量", "fact_summary": "生猪出栏600万头",
               "verbatim_quote": "公司2025年销售商品猪600万头"},
        "q2": {"q_id": "q2", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 12.5,
               "unit": "元/公斤", "target_fact": "生猪单位完全成本", "fact_summary": "完全成本12.5元/公斤",
               "verbatim_quote": "2025年公司生猪完全成本约12.5元/公斤"},
    }}
    vol2, cost2 = _v41_pack_verified_volume_cost(pack_pig)
    assert vol2 == ["q1"] and cost2 == ["q2"]


def test_local_extract_rejects_macro_consumption_as_company_volume():
    """本地取证不得把‘全国全社会用电量’当成公司产销量证据，且千瓦时单位不被截断成‘万/亿’。"""
    from valuation_expert.verified_evidence import _local_extract_item
    srcs = [{"source_type": "exchange_filing", "date": "2026-04", "title": "测试股份2025年年度报告",
             "text": "2025年，全国全社会用电量10.37万亿千瓦时，同比增长5.0%。公司全年上网电量224.25亿千瓦时，同比增长1.2%。"}]
    r = _local_extract_item({"q_id": "q1", "target_fact": "公司2025年上网电量", "expected_unit_hint": "亿千瓦时"}, srcs, "测试股份")
    assert r is not None and "全国全社会" not in r["verbatim_quote"]
    assert r["numeric_value"] == 224.25



def test_structured_anchor_extract_with_rt_root_only():
    """仅有 _report_tables（无 announcements 正文）时结构化六锚抽取不崩溃，且 rt_root 路径正常处理。"""
    from valuation_expert.verified_evidence import _structured_anchor_extract
    raw = {"name": "测试", "_report_tables": {
        "customer_supplier": {"top5_customer_pct": 82.7, "top5_supplier_pct": 42.89,
                              "verbatim_quote": "前五名客户销售额1,137,106.47万元，占年度销售总额82.70%"},
        "backlog_orders": {"new_orders_yi": 27509.0, "backlog_yi": None,
                           "verbatim_quote": "报告期内，公司实现新签合同额27,509.0 亿元，同比增长1.3%"},
    }}
    r1 = _structured_anchor_extract({"q_id": "q1", "target_fact": "前五大客户销售额占比", "expected_unit_hint": "%"}, raw)
    assert r1 and r1["numeric_value"] == 82.7 and r1["quote_verified"] is True
    r2 = _structured_anchor_extract({"q_id": "q2", "target_fact": "新签合同金额", "expected_unit_hint": "亿元"}, raw)
    assert r2 and r2["numeric_value"] == 27509.0


def test_v43_sanity_caps_cycle_profit_anchor_exemption():
    """德明利式周期锚：base 11.8 亿 < mcap/30 但 >= 5年最低正盈利(0.25亿)*5 → 保留并给泡沫溢价提示，不提单位错误。"""
    from valuation_expert.recipes import _sanity_caps
    class _P:
        derived = {"market_cap": 453.52, "parent_equity": 120.27,
                   "ttm_net_profit": 94.611, "annual_net_profits": [0.25, 6.88, 0.4, 2.1, 3.0]}
    gaps = []
    kept = _sanity_caps({"bearCap": 3.0, "baseCap": 11.8, "bullCap": 30.0}, _P(), gaps)
    assert kept is not None and kept["baseCap"] == 11.8
    joined = " ".join(gaps)
    assert "极高景气周期或远期预期溢价" in joined
    assert "单位" not in joined and "人工" not in joined


def test_v43_customer_parser_strips_related_party_zero_pct():
    from valuation_expert.report_tables import parse_customer_supplier_concentration
    txt = (
        "前五名客户合计销售金额占年度销售总额比例\n12.34%\n"
        "前五名客户销售额中关联方销售额占年度销售总额比例 0.00%\n"
        "前五名供应商采购额 8000 万元，占年度采购总额 35.6%\n"
        "其中前五名供应商采购额中关联方采购额 0 万元，占年度采购总额 0.00%"
    )
    r = parse_customer_supplier_concentration(txt)
    assert r["top5_customer_pct"] == 12.34 and r["related_party_customer_pct"] == 0.0
    assert r["top5_supplier_pct"] == 35.6


def test_v43_pb_equity_cross_formula_not_empty_left():
    from valuation_expert.driver_pipeline import _build_six_section_cross
    bp = {
        "title": "普通股权益×PB", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "普通股权益锚", "topology": "T6", "profit_mode": "pb_equity",
            "pe": {"low": 0.7, "base": 0.9, "high": 1.2},
            "variables": [
                {"id": "eq", "label": "普通股净资产", "unit": "亿元", "var_role": "equity", "low": 1400, "base": 1441, "high": 1450},
                {"id": "pb", "label": "市净率PB", "unit": "倍", "var_role": "pb", "low": 0.7, "base": 0.9, "high": 1.2},
            ],
        }],
    }
    class _R:
        scenario_caps = {"bearCap": 1100.0, "baseCap": 1282.0, "bullCap": 1786.0}
        lenses = []
    eval_out = {"scenario_details": {"base": {"units": [], "mcap": 1282.0},
                                     "bear": {"units": [], "mcap": 1100.0},
                                     "bull": {"units": [], "mcap": 1786.0}}}
    rows = _build_six_section_cross(_R(), bp, eval_out, {}, {})
    assert rows and rows[0]["base"]
    assert not rows[0]["base"].startswith(" → ") and not rows[0]["bear"].startswith(" → ")


def test_v43_no_manual_check_phrase_in_production_code():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for rel in ("valuation_expert/recipes.py", "valuation_expert/driver_pipeline.py",
                "valuation_expert/data_profile.py", "valuation_expert/assumption_auditor.py"):
        txt = (root / rel).read_text(encoding="utf-8")
        assert "需人工核对" not in txt and "疑似单位" not in txt

def test_muyuan_price_not_misclassified_as_cost_and_t1_qid_formats():
    from valuation_expert.model_synthesizer import _v41_pack_verified_volume_cost, _v41_model_uses_verified_t1
    q1 = {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 598.9, "unit": "万头",
          "target_fact": "生猪出栏量", "fact_summary": "销量598.9万头", "verbatim_quote": "2026年11月份，公司销售商品猪598.9万头"}
    q_price = {"q_id": "q3", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 8.93, "unit": "元/公斤",
               "target_fact": "核实单位完全养殖成本", "fact_summary": "成本8.93元/公斤",
               "verbatim_quote": "销量 598.9万头，销售均价 8.93元/公斤"}
    vq, cq = _v41_pack_verified_volume_cost({"by_qid": {"q1": q1, "q3": q_price}})
    assert vq == ["q1"] and cq == []

    q_cost = {"q_id": "q2", "quote_verified": True, "source_type": "company_ir", "numeric_value": 12.3, "unit": "元/公斤",
              "target_fact": "生猪完全成本", "fact_summary": "完全成本12.3元/公斤",
              "verbatim_quote": "公司生猪养殖完全成本约为12.3元/公斤"}
    vq2, cq2 = _v41_pack_verified_volume_cost({"by_qid": {"q1": q1, "q2": q_cost}})
    assert vq2 == ["q1"] and cq2 == ["q2"]
    model = {"business_units": [{"topology": "T1", "variables": [
        {"id": "vol", "label": "生猪出栏销量", "var_role": "qty", "unit": "万头", "base": 6000, "q_id": "q1"},
        {"id": "cost", "label": "单位完全成本", "var_role": "cost", "unit": "元/公斤", "base": 12.3, "anchor_basis": "q2"},
    ]}]}
    assert _v41_model_uses_verified_t1(model, {"by_qid": {"q1": q1, "q2": q_cost}}) is True


def test_local_extract_cost_target_rejects_sales_price_sentence():
    from valuation_expert.verified_evidence import _local_extract_item
    srcs = [{"source_type": "exchange_filing", "date": "2026-12", "title": "11月生猪销售简报",
             "text": "2026年11月份，公司销售商品猪598.9万头，商品猪销售均价8.93元/公斤。"}]
    r = _local_extract_item({"q_id": "q3", "target_fact": "商品猪单位完全养殖成本", "expected_unit_hint": "元/公斤"}, srcs, "牧原股份")
    assert r is None
