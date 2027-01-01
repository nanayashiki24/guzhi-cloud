# -*- coding: utf-8 -*-
"""Phase C 具名测试 4：B1 解构前置客观财务画像同构原案例检索。"""
from __future__ import annotations

from valuation_expert.case_retriever import retrieve_cases_pre_deconstruct, format_case_cards


def _ids(cases):
    return [c.id for c in cases]


def test_white_goods_cash_cow_retrieves_yili_and_gree():
    raw = {"quote": {"dividend_yield": 5.2, "price": 40.0},
           "profile": {"industry": "家电"}, "highlight": {"industry_l3": ["白色家电"]}, "finance": {}}
    fx = {"ttmNetProfit": 220.0, "parentEquity": 1000.0, "netIbDebt": -600.0, "fcfConversion": 0.95,
          "latestQuarterRevenueYoy": 3.0, "latestQuarterDeductYoy": -5.0,
          "latestQuarterGrossMargin": 28.0, "annualGrossMarginMedian5": 29.0}
    cases = retrieve_cases_pre_deconstruct(raw, fx, top_k=3)
    ids = _ids(cases)
    assert "gree" in ids and "yili_2023" in ids, ids
    cards = format_case_cards(cases)
    assert "解构前置同构原案例" in cards


def test_heavy_debt_developer_retrieves_vanke_shuangxing():
    raw = {"quote": {"price": 2.3}, "profile": {"industry": "房地产"}, "highlight": {}, "finance": {}}
    fx = {"ttmNetProfit": -800.0, "parentEquity": 900.0, "netIbDebt": 2700.0, "debtRiskFlag": True,
          "fcfConversion": None, "latestQuarterRevenueYoy": -30.0}
    ids = _ids(retrieve_cases_pre_deconstruct(raw, fx, top_k=3))
    assert "vanke_2024" in ids or "shuangxing_2024" in ids, ids


def test_light_asset_loss_tech_retrieves_sensetime_or_cambricon():
    raw = {"quote": {"price": 1.2}, "profile": {"industry": "软件服务"}, "highlight": {}, "finance": {}}
    fx = {"ttmNetProfit": -30.0, "parentEquity": 100.0, "netIbDebt": -80.0, "debtRiskFlag": False,
          "latestQuarterRevenueYoy": 20.0}
    ids = _ids(retrieve_cases_pre_deconstruct(raw, fx, top_k=3))
    assert any(x in ids for x in ("sensetime_2024", "cambricon_2025")), ids
    # 商汤 target_type=hk_stock 必须被放行（修复 bce5549 中只认 stock 导致 100% 漏检的 Bug）
    assert "sensetime_2024" in ids, ids


def test_deconstruct_prompt_carries_cases_and_analog_note():
    from valuation_expert.deconstructor import validate_blueprint, build_deconstruct_prompt
    bp = {
        "title": "白电利润×PE", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "business_units": [{"id": "u1", "name": "消费电器", "role": "core_cashcow",
                            "pricing_power": "differentiated_leader", "topology": "T5",
                            "variables": [{"id": "profit", "var_role": "profit", "label": "归母利润", "unit": "亿元",
                                           "low": 100, "base": 110, "high": 120, "source_type": "assumption"}]}],
        "bridge_items": [], "pe": {"low": 10, "base": 12, "high": 15},
        "analog_case_note": "参考格力/伊利成熟现金牛产品组合，差异在渠道与盈利下滑幅度",
    }
    out = validate_blueprint(bp)
    assert out.get("analog_case_note") and "格力" in out["analog_case_note"]
    prompt = build_deconstruct_prompt({"name": "测试", "quote": {}, "finance": {}}, None, {}, "【解构前置同构原案例】" + chr(10) + "- 格力电器")
    assert "解构前置同构原案例" in prompt
