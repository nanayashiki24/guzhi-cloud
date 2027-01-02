# -*- coding: utf-8 -*-
"""V4 Stage 4：audit_bespoke_model 六条普适守恒律具名测试（全部无行业关键词）。"""
from __future__ import annotations

import copy
import inspect

from valuation_expert import assumption_auditor as aa
from valuation_expert import formula_engine as fe
from valuation_expert.assumption_auditor import audit_bespoke_model


def _var(vid, label, unit, lo, b, hi, role="profit", basis="fact_base", st="fact_base", direction="higher_better"):
    return {"id": vid, "var_role": role, "label": label, "unit": unit,
            "low": lo, "base": b, "high": hi, "direction": direction,
            "source_type": st, "anchor_basis": basis, "source_quote": "底座事实"}


def _profit_model(pe_lo=10, pe_ba=12, pe_hi=15, profit_lo=9, profit_ba=10, profit_hi=11, basis="fact_base", st="fact_base"):
    return {
        "title": "核心利润×PE", "pricing_power": "differentiated_leader",
        "valuation_mode": "pe",
        "pe": {"low": pe_lo, "base": pe_ba, "high": pe_hi},
        "business_units": [{
            "id": "u1", "name": "核心业务", "role": "core_cashcow",
            "pricing_power": "differentiated_leader", "topology": "T5",
            "variables": [_var("np", "归母利润", "亿元", profit_lo, profit_ba, profit_hi, role="profit", basis=basis, st=st)],
            "pe": {"low": pe_lo, "base": pe_ba, "high": pe_hi},
        }],
        "bridge_items": [],
    }


def _good_fx():
    return {
        "ttmNetProfit": 10.0, "parentEquity": 100.0, "ordinaryParentEquity": 100.0,
        "currentGrossMarginYtd": 25.0, "annualGrossMarginMedian5": 25.0,
        "gm3yTrajectory": {"range_pp": 2.0, "monotonic_decline_3y": False},
        "roicTTM": 12.0, "fcfConversion": 1.0, "fcf3ySum": 30.0,
        "exContractDebtRatio": 0.3, "netIbDebt": -20.0, "minorityRatioEst": 0.0,
        "shares": 10.0, "capexToOcf5y": 0.5, "marketImpliedAnchors": {"pb": {"median": 2.0}},
        "truePeFullObligationNetCash": 8.0,
    }


def _good_raw():
    return {
        "name": "测试公司", "code": "000000",
        "finance": {
            "ttm": {"net_profit": 10.0, "revenue": 100.0},
            "annual": [
                {"period": "2025-12-31", "revenue": 100.0, "net_profit": 10.0, "gross_margin": 25.0, "capex": 20.0, "ocf": 40.0},
                {"period": "2024-12-31", "revenue": 98.0, "net_profit": 9.8, "gross_margin": 24.0, "capex": 20.0, "ocf": 38.0},
                {"period": "2023-12-31", "revenue": 96.0, "net_profit": 9.5, "gross_margin": 25.0, "capex": 18.0, "ocf": 35.0},
                {"period": "2022-12-31", "revenue": 94.0, "net_profit": 9.0, "gross_margin": 26.0, "capex": 15.0, "ocf": 30.0},
            ],
            "balance": [{"period": "2026-09-30", "total_assets": 500.0, "total_liabilities": 200.0,
                         "contract_liab": 20.0, "parent_equity": 100.0, "fixed_asset": 80.0, "cip": 10.0}],
            "quarterly": [{"quarter": "2026Q3", "revenue": 25.0, "revenue_yoy_q": 5.0, "net_profit": 2.5, "deduct_yoy_q": 4.0}],
        },
        "valuation_history": {"pb_mrq": {"median": 2.0, "p10": 1.0, "p90": 3.0}},
    }


def test_law2_provenance_fact_reliable_and_assumption_reference():
    model = _profit_model()
    audit = audit_bespoke_model(model, {}, {}, _good_fx(), None, _good_raw())
    assert audit["status"] == "reliable" and audit["actionable_buy"] is True
    assert audit["provenance"]["counts"]["fact"] >= 1

    model2 = _profit_model(basis="assumption", st="assumption")
    audit2 = audit_bespoke_model(model2, {}, {}, _good_fx(), None, _good_raw())
    assert audit2["status"] == "reference_only" and audit2["actionable_buy"] is False
    assert any(r["code"] == "PROVENANCE_NOT_FULLY_FACT" for r in audit2["rules"])
    assert any("假设" in g or "核验" in g for g in audit2["gaps"])


def test_law2_verified_evidence_qid_required():
    pack = {"by_qid": {"q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing",
                               "numeric_value": 10.0, "fact_summary": "归母利润10亿元",
                               "verbatim_quote": "归母净利润10亿元"}}}
    model = _profit_model(basis="verified_evidence:q1", st="exchange_filing")
    audit = audit_bespoke_model(model, {}, pack, _good_fx(), None, _good_raw())
    assert audit["status"] == "reliable"
    # qid 未通过核验 → 降为 assumption → reference_only
    pack_bad = {"by_qid": {"q1": {"q_id": "q1", "quote_verified": False, "source_type": "unverified_text",
                                   "numeric_value": 10.0, "fact_summary": "x", "verbatim_quote": "x"}}}
    audit_bad = audit_bespoke_model(model, {}, pack_bad, _good_fx(), None, _good_raw())
    assert audit_bad["status"] == "reference_only"


def test_law1_dimension_conservation_blocks_3x():
    raw = _good_raw()
    raw["finance"]["annual"][0]["revenue"] = 70.0
    raw["segment_detail"] = {"segment_history": [{"period": "2025-12-31", "items": [{"item": "A产品", "revenue": 50.0}]}]}
    model = {
        "title": "量价模型", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "pe": {"low": 10, "base": 12, "high": 15},
        "business_units": [{
            "id": "u1", "name": "A产品", "role": "core_cashcow", "pricing_power": "differentiated_leader", "topology": "T1",
            "variables": [
                _var("vol", "销量", "万吨", 900, 1000, 1100, role="qty"),
                _var("price", "均价", "元/吨", 9000, 10000, 11000, role="price"),
                _var("m", "净利率", "%", 15, 18, 20, role="margin"),
            ],
            "expression": "vol * price * 0.0001 * (m / 100)",
            "revenue_expression": "vol * price * 0.0001",
            "pe": {"low": 10, "base": 12, "high": 15},
        }],
        "bridge_items": [],
    }
    audit = audit_bespoke_model(model, {}, {}, _good_fx(), None, raw)
    assert audit["status"] == "reference_only"
    assert audit["dimension_errors"] and audit["dimension_errors"][0]["ratio"] > 3
    assert any(r["code"] == "DIMENSION_CONSERVATION" and "未通过" in r["detail"] for r in audit["rules"])


def test_law3_unrealized_expansion_locks_run_rate():
    raw = _good_raw()
    raw["finance"]["quarterly"][0]["sales_volume"] = 10.0  # 年化 40
    model = {
        "title": "扩产模型", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "pe": {"low": 10, "base": 12, "high": 15},
        "business_units": [{
            "id": "u1", "name": "核心产品", "role": "growth_engine", "pricing_power": "differentiated_leader", "topology": "T1",
            "variables": [
                _var("vol", "产品销量", "万吨", 55, 60, 70, role="qty", basis="assumption", st="unverified_plan"),
                _var("price", "均价", "元/吨", 9000, 10000, 11000, role="price"),
                _var("m", "净利率", "%", 10, 12, 15, role="margin"),
            ],
            "expression": "vol * price * 0.0001 * (m / 100)",
            "revenue_expression": "vol * price * 0.0001",
            "pe": {"low": 10, "base": 12, "high": 15},
        }],
        "bridge_items": [],
    }
    # 让实际营收基数匹配 60万吨*1万元/吨=60亿（避免量纲律先拦截）
    raw["finance"]["annual"][0]["revenue"] = 60.0
    raw["segment_detail"] = {"segment_history": [{"period": "2025-12-31", "items": [{"item": "核心产品", "revenue": 60.0}]}]}
    audit = audit_bespoke_model(model, {}, {}, _good_fx(), None, raw)
    vol_now = audit["blueprint"]["business_units"][0]["variables"][0]
    assert abs(vol_now["low"] - 40.0) < 1e-6
    assert vol_now.get("run_rate_locked") == 40.0
    assert any(r["code"] == "UNREALIZED_EXPANSION_LOCK" for r in audit["rules"])
    assert audit["status"] == "reference_only"


def test_law4_peak_pb_cross_cap_and_decline_pe_cap():
    fx = _good_fx()
    fx.update({"ttmNetProfit": 40.0, "parentEquity": 100.0, "ordinaryParentEquity": 90.0,
               "currentGrossMarginYtd": 55.0, "annualGrossMarginMedian5": 30.0, "capexToOcf5y": 0.8})
    raw = _good_raw()
    raw["finance"]["annual"] = [
        {"period": "2025-12-31", "revenue": 120.0, "net_profit": 40.0, "gross_margin": 55.0, "capex": 40.0, "ocf": 50.0},
        {"period": "2024-12-31", "revenue": 100.0, "net_profit": 20.0, "gross_margin": 35.0, "capex": 30.0, "ocf": 45.0},
        {"period": "2023-12-31", "revenue": 90.0, "net_profit": 15.0, "gross_margin": 30.0, "capex": 25.0, "ocf": 40.0},
        {"period": "2022-12-31", "revenue": 80.0, "net_profit": 12.0, "gross_margin": 28.0, "capex": 20.0, "ocf": 35.0},
    ]
    model = _profit_model(pe_lo=15, pe_ba=20, pe_hi=25, profit_lo=30, profit_ba=40, profit_hi=50)
    audit = audit_bespoke_model(model, {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only"
    assert any(r["code"] in ("PEAK_PRICE_NORMALIZED", "PEAK_PB_CROSS_CAP") for r in audit["rules"])
    bp = audit["blueprint"]
    assert bp.get("_pb_cross_cap") and bp["_pb_cross_cap"]["capMcapYi"] == 260.0
    ev = fe.evaluate_blueprint(bp, raw_data=raw, forensics=fx, audit={"status": "reference_only", "actionable_buy": False})
    assert ev["caps"]["baseCap"] <= 260.2

    # 衰退低 ROIC：营收与扣非双降 → 权益 PE 上限 15x（不抬下限）
    fx2 = _good_fx()
    fx2.update({"roicTTM": 5.0, "latestQuarterRevenueYoy": -10.0, "latestQuarterDeductYoy": -15.0})
    raw2 = _good_raw()
    raw2["finance"]["annual"][0]["revenue"] = 90.0
    raw2["finance"]["annual"][0]["net_profit"] = 8.0
    model2 = _profit_model(pe_lo=8, pe_ba=18, pe_hi=25)
    audit2 = audit_bespoke_model(model2, {}, {}, fx2, None, raw2)
    assert any(r["code"] == "DECLINE_PE_CAP" for r in audit2["rules"])
    p_after = audit2["blueprint"]["pe"]
    u_pe = audit2["blueprint"]["business_units"][0]["pe"]
    assert p_after["high"] <= 15.0 and p_after["base"] <= 15.0 and p_after["low"] == 8.0
    assert u_pe["high"] <= 15.0 and u_pe["low"] == 8.0


def test_law5_balance_sheet_veto_and_deposit_structure_exemption():
    fx = _good_fx()
    fx.update({"exContractDebtRatio": 0.72, "ttmNetProfit": 8.0, "fcf3ySum": -50.0, "roicTTM": 6.0})
    model = _profit_model(profit_lo=7, profit_ba=8, profit_hi=9)
    audit = audit_bespoke_model(model, {}, {}, fx, None, _good_raw())
    assert audit["status"] == "reference_only"
    assert any(r["code"] == "BALANCE_SHEET_PRIORITY" for r in audit["rules"])

    # 存款类会计结构（纯普通股权益×PB、无毛利率、负债>2倍权益）豁免清偿否决
    raw_dep = {
        "name": "金融结构", "code": "000000",
        "finance": {
            "balance": [{"period": "2026-09-30", "total_assets": 10000.0, "total_liabilities": 9000.0,
                         "parent_equity": 900.0, "other_equity_tool": 100.0}],
            "ttm": {"net_profit": 100.0, "revenue": 400.0},
            "income": [{"period": "2026-09-30", "revenue": 400.0, "net_profit": 100.0}],
        },
    }
    fx_dep = {
        "ttmNetProfit": 100.0, "parentEquity": 900.0, "ordinaryParentEquity": 800.0,
        "exContractDebtRatio": 0.9, "fcf3ySum": -100.0, "shares": 100.0,
        "fcfConversion": 0.5, "minorityRatioEst": 0.0,
    }
    model_dep = {
        "title": "普通股权益×PB", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "普通股权益", "role": "core_cashcow", "pricing_power": "monopoly_brand",
            "topology": "T5", "profit_mode": "pb_equity",
            "variables": [
                _var("ordinary_equity", "普通股归母净资产", "亿元", 900, 900, 900, role="equity"),
                _var("pb", "普通股PB", "倍", 0.5, 0.6, 0.8, role="pb"),
            ],
        }],
        "bridge_items": [],
    }
    audit_dep = audit_bespoke_model(model_dep, {}, {}, fx_dep, None, raw_dep)
    assert not any(r["code"] == "BALANCE_SHEET_PRIORITY" for r in audit_dep["rules"])
    assert any(r["code"] == "OTHER_EQUITY_DEDUCTED" for r in audit_dep["rules"])
    eq_var = audit_dep["blueprint"]["business_units"][0]["variables"][0]
    assert abs(eq_var["base"] - 800.0) < 1e-6


def test_law5_thin_margin_stress_and_law6_resilience_triggers():
    fx = _good_fx()
    fx.update({"ttmNetProfit": 4.0, "currentGrossMarginYtd": 8.0, "annualGrossMarginMedian5": 9.0,
               "fcfConversion": 0.2, "fcf3ySum": -10.0, "exContractDebtRatio": 0.7, "shares": 10.0})
    model = _profit_model(profit_lo=3.8, profit_ba=4.0, profit_hi=4.2)
    audit = audit_bespoke_model(model, {}, {}, fx, None, _good_raw())
    assert audit["stress_tests"]
    st5 = audit["stress_tests"][0]
    assert st5["scenario"] == "终端降价5%" and abs(st5["profit_evaporation_pct"] - 125.0) < 0.1
    assert abs(audit["stress_tests"][1]["profit_evaporation_pct"] - 250.0) < 0.1
    assert audit["safety_discount"] != 0.9
    assert any(r["code"] == "THIN_MARGIN_STRESS" for r in audit["rules"])
    assert len(audit["triggers"]) >= 2
    for tr in audit["triggers"][:2]:
        assert all(k in tr and tr[k] for k in ("t", "confirm", "falsify", "action"))
    assert audit["bullCapSellLine"] and audit["bullCapSellLine"]["price"] > 0
    assert audit["resilience"]["fragile"] is True

    # 四指标强 + 已核护城河证据 → 0.9 折扣
    pack = {"by_qid": {"m1": {"q_id": "m1", "quote_verified": True, "source_type": "exchange_filing",
                              "numeric_value": 1.0, "fact_summary": "公司具备最低成本优势",
                              "verbatim_quote": "公司为全球最低成本产能之一"}}}
    fx_good = _good_fx()
    fx_good.update({"exContractDebtRatio": 0.3, "fcfConversion": 1.0, "fcf3ySum": 30.0})
    audit_good = audit_bespoke_model(_profit_model(), {}, pack, fx_good, None, _good_raw())
    assert audit_good["safety_discount"] == 0.9
    assert audit_good["resilience"]["moatEvidenceVerified"] is True


def test_no_sector_keywords_in_new_audit_source():
    src = (inspect.getsource(aa.audit_bespoke_model)
           + inspect.getsource(aa._v4_fin_metric)
           + inspect.getsource(aa._v4_is_deposit_structure))
    banned = ["银行", "地产", "房地产", "猪", "养殖", "光伏", "白酒", "券商", "保险", "半导体", "软件", "医药", "家电", "汽车", "煤炭", "钢铁", "化工", "航运", "有色"]
    hits = [w for w in banned if w in src]
    assert hits == [], hits



def test_law2_multiple_variable_exempt_and_law4_caps_multiple_var():
    model = {
        "title": "利润×PE变量", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "核心业务", "role": "core_cashcow", "pricing_power": "differentiated_leader",
            "topology": "T5", "variables": [
                _var("np", "归母利润", "亿元", 9, 10, 11, role="profit"),
                {"id": "pe_multiple", "var_role": "other", "label": "估值市盈率", "unit": "倍",
                 "low": 16, "base": 20, "high": 25, "direction": "higher_better",
                 "source_type": "assumption", "anchor_basis": "assumption", "source_quote": "建模假设"},
            ],
            "expression": "np * pe_multiple", "output_is_mcap": True,
            "pe": {"low": 16, "base": 20, "high": 25},
        }],
        "bridge_items": [],
    }
    fx = _good_fx()
    fx.update({"latestQuarterRevenueYoy": -5.0, "latestQuarterDeductYoy": -8.0, "roicTTM": 5.0})
    raw = _good_raw()
    raw["finance"]["annual"][0]["revenue"] = 92.0
    audit = audit_bespoke_model(model, {}, {}, fx, None, raw)
    # PE 倍数变量不属于经营核心驱动，不因 assumption 触发 PROVENANCE
    assert not any(r["code"] == "PROVENANCE_NOT_FULLY_FACT" for r in audit["rules"])
    # 但衰退 PE 上限 15x 会压缩该倍数变量三档
    pe_var = next(v for v in audit["blueprint"]["business_units"][0]["variables"] if v["id"] == "pe_multiple")
    assert pe_var["base"] == 15.0 and pe_var["high"] == 15.0 and pe_var["low"] == 15.0
    assert audit["status"] == "reliable"



def test_unmeasurable_profit_asset_anchor_only_insufficient():
    fx = _good_fx()
    fx.update({"ttmNetProfit": -50.0, "exContractDebtRatio": 0.8, "fcf3ySum": -100.0, "roicTTM": -2.0})
    model = {
        "title": "普通股权益×PB", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "普通股权益", "role": "core_cashcow", "pricing_power": "monopoly_brand",
            "topology": "T5", "profit_mode": "pb_equity",
            "variables": [
                _var("ordinary_equity", "普通股归母净资产", "亿元", 900, 900, 900, role="equity"),
                _var("pb", "普通股PB", "倍", 0.1, 0.2, 0.4, role="pb"),
            ],
        }],
        "bridge_items": [],
    }
    audit = audit_bespoke_model(model, {}, {}, fx, None, _good_raw())
    assert audit["status"] == "insufficient_anchor"
    assert audit["actionable_buy"] is False
    assert any(r["code"] == "UNMEASURABLE_PROFIT_ASSET_ONLY" for r in audit["rules"])
