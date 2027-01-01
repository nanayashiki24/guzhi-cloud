# -*- coding: utf-8 -*-
"""Phase C 具名测试 1：A1 非对称生命周期 PE 门禁（成熟下滑封顶/高增保留/含债 EV True-PE）。"""
from __future__ import annotations

import pytest

from valuation_expert.assumption_auditor import audit_blueprint


def _bp(pp="differentiated_leader", pe=None, profit_base=100.0):
    pe = pe or {"low": 18, "base": 18, "high": 18}
    return {
        "title": "测试", "pricing_power": pp, "valuation_mode": "pe", "pe": pe,
        "business_units": [{
            "id": "u1", "name": "主业", "topology": "T5", "pricing_power": pp, "role": "core_cashcow",
            "variables": [{"id": "u1_profit", "var_role": "profit", "label": "归母利润", "unit": "亿元",
                           "low": profit_base * 0.8, "base": profit_base, "high": profit_base * 1.2,
                           "source_type": "fact_base"}],
            "pe": pe,
        }],
    }


def test_gree_like_declining_leader_is_capped_to_10_15x_not_18():
    fx = {
        "latestQuarterDeductYoy": -44.3, "latestQuarterRevenueYoy": -7.9,
        "normalProfitRef": 290.1, "ttmNetProfit": 248.2, "roic": 6.27, "roicTTM": 6.27,
        "parentEquity": 1504.9, "netIbDebt": -654.5, "debtRiskFlag": False,
        "annualGrossMarginMedian5": 29.4, "fcf3ySum": 1217.0, "mcap": 2203.0,
    }
    r = audit_blueprint(_bp("differentiated_leader", {"low": 18, "base": 18, "high": 18}), fx)
    pe = r["blueprint"]["pe"]
    assert 10.0 <= pe["low"] <= pe["base"] <= pe["high"] <= 15.0, pe
    assert pe["base"] <= 12.0 and pe["high"] <= 14.0, f"虚高 base=18 应被收敛到 10/12/14 量级：{pe}"
    assert any("MATURE_DECLINE_PE_CAP" in str(x) for x in r["rules"])
    # 原给 10/12/15 时不被抬高到 18，且高 ROIC<8 压到 14
    r2 = audit_blueprint(_bp("differentiated_leader", {"low": 10, "base": 12, "high": 15}), fx)
    pe2 = r2["blueprint"]["pe"]
    assert pe2["low"] == pytest.approx(10.0) and pe2["base"] == pytest.approx(12.0)
    assert pe2["high"] <= 14.0


def test_high_growth_leader_still_gets_20_35x():
    fx = {
        "latestQuarterDeductYoy": 50.0, "latestQuarterRevenueYoy": 30.0,
        "normalProfitRef": 80.0, "ttmNetProfit": 100.0, "roic": 18.0, "roicTTM": 18.0,
        "parentEquity": 500.0, "netIbDebt": -100.0, "debtRiskFlag": False,
        "annualGrossMarginMedian5": 25.0, "fcf3ySum": 200.0, "mcap": 3000.0,
    }
    r = audit_blueprint(_bp("differentiated_leader", {"low": 25, "base": 30, "high": 35}), fx)
    pe = r["blueprint"]["pe"]
    assert pe["low"] == pytest.approx(25.0) and pe["base"] == pytest.approx(30.0) and pe["high"] == pytest.approx(35.0)


def test_ev_true_pe_debt_penalty_downgrades_high_debt():
    # 净有息债/市值=400/1000=40%>25%; (baseCap 50*12 + 400) / 50 = 20x > 允许 PE 上限15×1.25=18.75 → reference_only
    fx = {
        "latestQuarterDeductYoy": 10.0, "latestQuarterRevenueYoy": 8.0,
        "normalProfitRef": 50.0, "ttmNetProfit": 50.0, "roic": 12.0, "roicTTM": 12.0,
        "parentEquity": 800.0, "netIbDebt": 400.0, "debtRiskFlag": False,
        "annualGrossMarginMedian5": 20.0, "fcf3ySum": 100.0, "mcap": 1000.0,
    }
    r = audit_blueprint(_bp("oem_contract_mfg", {"low": 10, "base": 12, "high": 15}, profit_base=50.0), fx)
    assert r["status"] == "reference_only"
    assert any("EV_TRUE_PE_DEBT_PENALTY" in str(x) for x in r["rules"])


def test_ev_true_pe_sotp_t1_fallback_estimates_base_cap_from_pe_mean():
    # SOTP 主分部 T1 量价模型（无 profit 变量），EV True-PE 应用非亏损分部 pe.base 均值×前瞻利润兜底校验
    bp = {
        "title": "周期量价 SOTP", "pricing_power": "commodity_cyclical", "valuation_mode": "sotp_pe",
        "business_units": [{
            "id": "u1", "name": "主业", "topology": "T1", "pricing_power": "commodity_cyclical", "role": "core_cashcow",
            "variables": [
                {"id": "u1_vol", "var_role": "qty", "label": "销量", "unit": "万吨", "low": 90, "base": 100, "high": 110, "source_type": "fact_base"},
                {"id": "u1_price", "var_role": "price", "label": "单价", "unit": "元/吨", "low": 4500, "base": 5000, "high": 5500, "source_type": "fact_base"},
            ],
            "pe": {"low": 8.0, "base": 10.0, "high": 12.0},
        }],
        "bridge_items": [], "pe": {"low": 8.0, "base": 10.0, "high": 12.0},
    }
    fx = {"mcap": 1000.0, "netIbDebt": 500.0, "parentEquity": 800.0, "debtRiskFlag": False,
          "normalProfitRef": 50.0, "ttmNetProfit": 50.0, "sustainableProfit": 50.0,
          "latestQuarterRevenueYoy": -5.0, "latestQuarterDeductYoy": -20.0, "roic": 5.0,
          "annualGrossMarginMedian5": 12.0, "fcf3ySum": -10.0}
    r = audit_blueprint(bp, fx)
    assert r["status"] == "reference_only"
    assert any("EV_TRUE_PE_DEBT_PENALTY" in str(x) for x in r["rules"])
