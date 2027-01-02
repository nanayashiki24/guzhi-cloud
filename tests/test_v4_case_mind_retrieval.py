# -*- coding: utf-8 -*-
"""V4 案例库升级 + 9 维财务特征检索具名测试。"""
from __future__ import annotations

from valuation_expert.case_library import load_cases
from valuation_expert.case_retriever import (
    format_case_mind_cards,
    retrieve_case_minds,
    retrieve_cases_pre_deconstruct,
)


def _ids(cases):
    return [c.id for c in cases]


def test_cases_have_reverse_chain_fields_and_new_prototypes():
    cases = load_cases(include_supplementary=True)
    assert len(cases) == 37
    by_id = {c.id: c for c in cases}
    for cid in ("xinyisheng_2025", "zoomlion_2025", "byd_2025", "kedao_2025",
                "csc_ec_2025", "pv_4kill_2025", "wantai_2025", "sanqi_2025"):
        assert cid in by_id, cid
        c = by_id[cid]
        assert len(c.feature_vector) == 9
        assert c.anomaly_trigger and c.evidence_hunted and c.assumption_rule and c.veto_or_exit, cid
    # 全部 37 条都补齐 4 逆向字段与 9 维向量
    for c in cases:
        assert c.anomaly_trigger and c.evidence_hunted and c.assumption_rule and c.veto_or_exit, c.id
        assert len(c.feature_vector) == 9, c.id
    # 主案例仍为 25 个（golden 兼容由既有 test_case_golden 守护）
    main = load_cases(include_supplementary=False)
    assert len(main) == 25


def test_white_goods_cash_cow_retrieves_yili_and_gree():
    raw = {
        "profile": {"industry": "家电"},
        "finance": {
            "annual": [{"gross_margin": 29.0}, {"gross_margin": 28.0}, {"gross_margin": 27.0}],
            "quarterly": [{"deduct_yoy_q": -5.0}],
        },
    }
    fx = {"ttmNetProfit": 220.0, "currentGrossMarginYtd": 28.5, "latestQuarterDeductYoy": -5.0,
          "fcfConversion": 1.0, "exContractDebtRatio": 0.52}
    ids = _ids(retrieve_case_minds(raw, fx, top_k=3))
    assert "gree" in ids and "yili_2023" in ids, ids


def test_heavy_debt_developer_retrieves_vanke():
    raw = {"profile": {"industry": "房地产"}, "finance": {}}
    fx = {"ttmNetProfit": -800.0, "debtRiskFlag": True, "fcfConversion": -0.4,
          "exContractDebtRatio": 0.85, "currentGrossMarginYtd": 6.0,
          "latestQuarterDeductYoy": -35.0, "latestQuarterRevenueYoy": -30.0,
          "gm3yTrajectory": {"slope_pp_per_year": -2.5}}
    ids = _ids(retrieve_case_minds(raw, fx, top_k=3))
    assert "vanke_2024" in ids, ids


def test_light_loss_tech_retrieves_sensetime_or_cambricon():
    raw = {"profile": {"industry": "软件服务"}, "finance": {}}
    fx = {"ttmNetProfit": -30.0, "parentEquity": 100.0, "netIbDebt": -80.0,
          "debtRiskFlag": False, "fcfConversion": -0.15, "exContractDebtRatio": 0.25,
          "latestQuarterRevenueYoy": 20.0, "latestQuarterDeductYoy": 10.0,
          "currentGrossMarginYtd": 55.0}
    ids = _ids(retrieve_case_minds(raw, fx, top_k=3))
    assert any(x in ids for x in ("sensetime_2024", "cambricon_2025")), ids
    assert "vanke_2024" not in ids[:2], ids


def test_loss_stock_never_matches_high_dividend_cash_cow():
    # fcf_conv is None 的亏损股不得被旧条件 `fcf_conv is None or >= 0.7` 误配高股息案例
    raw = {"quote": {"dividend_yield": 6.0, "price": 5.0},
           "profile": {"industry": "未知"}, "finance": {}}
    fx = {"ttmNetProfit": -50.0, "fcfConversion": None, "latestQuarterRevenueYoy": -10.0}
    ids = _ids(retrieve_cases_pre_deconstruct(raw, fx, top_k=3))
    assert "gree" not in ids and "yili_2023" not in ids, ids


def test_format_case_mind_cards_contains_four_step_chain():
    cases = retrieve_case_minds({}, {"ttmNetProfit": -20.0, "fcfConversion": -0.2}, top_k=2)
    cards = format_case_mind_cards(cases)
    assert "同构原案例思维卡" in cards and "9维财务特征" in cards
    assert "异动=" in cards and "查证=" in cards and "假设锚定=" in cards and "否决/退出=" in cards
