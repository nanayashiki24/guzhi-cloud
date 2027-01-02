# -*- coding: utf-8 -*-
"""2027-01-01 终审回执（a6fee64）P0/P1 微补丁回归测试。

覆盖：
- P0-1 differentiated_leader / monopoly_brand 业绩走弱时 PE 硬区间下调（格力不得被 18PE 下限托举）；
- P0-2 无正资产底三级阶梯（reference / crisis_floor / none）与 API actionableBuyZone；
- P1-2（问题3）周期底 0.9 折扣硬门槛；
- P1-3 财务红旗中文标题映射、P1-4 净债文本两位小数；
"""
from __future__ import annotations

import pytest

from valuation_expert.assumption_auditor import audit_blueprint
from valuation_expert.buy_floor import resolve_insufficient_buy_reference


def _bp(pp="differentiated_leader", pe=None, topology="T5"):
    pe = pe or {"low": 10, "base": 12, "high": 15}
    return {
        "title": "测试", "pricing_power": pp, "valuation_mode": "pe", "pe": pe,
        "business_units": [{
            "id": "u1", "name": "主业", "topology": topology, "pricing_power": pp, "role": "core_cashcow",
            "variables": [{"id": "u1_profit", "var_role": "profit", "label": "归母利润", "unit": "亿元",
                           "low": 90, "base": 100, "high": 110, "source_type": "fact_base"}],
            "pe": pe,
        }],
    }


def test_p0_1_weak_differentiated_leader_not_forced_to_18pe():
    # 格力型：单季扣非 -44%、净利低于正常化利润 95%、营收 -7.9%、ROIC 6.3%
    fx = {
        "latestQuarterDeductYoy": -44.32, "normalProfitRef": 290.1, "ttmNetProfit": 248.16,
        "latestQuarterRevenueYoy": -7.9, "roicTTM": 6.27, "parentEquity": 1504.85,
        "netIbDebt": -654.45, "debtRiskFlag": False, "annualGrossMarginMedian5": 29.43, "fcf3ySum": 1217.0,
    }
    r = audit_blueprint(_bp("differentiated_leader", {"low": 10, "base": 12, "high": 15}), fx)
    pe = r["blueprint"]["pe"]
    assert pe["base"] == pytest.approx(12.0)
    assert pe["high"] <= 16.0, f"格力型不应被抬高到 18PE：{pe}"
    assert pe["low"] >= 10.0
    # 任一弱信号（ROIC<10）也触发下调；无弱信号时维持成长带
    fx_ok = dict(fx, latestQuarterDeductYoy=50.0, ttmNetProfit=320.0, latestQuarterRevenueYoy=20.0, roicTTM=15.0)
    r_ok = audit_blueprint(_bp("differentiated_leader", {"low": 20, "base": 25, "high": 30}), fx_ok)
    assert r_ok["blueprint"]["pe"]["high"] >= 30.0


def test_p0_1_monopoly_brand_double_drop_clamped_to_18pe():
    fx = {
        "latestQuarterDeductYoy": -15.0, "latestQuarterRevenueYoy": -12.0, "ttmNetProfit": 190.0,
        "normalProfitRef": 200.0, "parentEquity": 1000.0, "netIbDebt": -100.0, "debtRiskFlag": False,
        "annualGrossMarginMedian5": 30.0, "fcf3ySum": 300.0, "roicTTM": 12.0,
    }
    r = audit_blueprint(_bp("monopoly_brand", {"low": 15, "base": 20, "high": 25}), fx)
    assert r["blueprint"]["pe"]["high"] <= 18.0


def _cyc_bp():
    return {
        "title": "生猪", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
        "pe": {"low": 8, "base": 10, "high": 12},
        "business_units": [{
            "id": "u1", "name": "生猪", "topology": "T5", "pricing_power": "commodity_cyclical", "role": "core_cashcow",
            "variables": [{"id": "u1_profit", "var_role": "profit", "label": "正常化利润", "unit": "亿元",
                           "low": 250, "base": 310, "high": 380, "source_type": "assumption"}],
            "pe": {"low": 8, "base": 10, "high": 12},
        }],
    }


def _my_fx(**overrides):
    fx = {
        "normalProfitRef": 154.87, "ttmNetProfit": -86.1, "sustainableProfit": -86.1,
        "netIbDebt": 534.89, "parentEquity": 775.18, "debtRiskFlag": False,
        "annualGrossMarginMedian5": 17.5, "fcf3ySum": 385.67,
        "latestQuarterDeductYoy": -166.95, "latestQuarterRevenueYoy": -7.18, "roicTTM": -5.15,
    }
    fx.update(overrides)
    return fx


def test_p1_2_cyclical_trough_discount_hard_gate():
    # A3 硬门槛（V3）：非高债红旗、净有息债/归母净资产≤0.6、毛利中位≥15%、近3年FCF>0 → 0.9
    r = audit_blueprint(_cyc_bp(), _my_fx(netIbDebt=450.0))  # ratio 0.58 ≤0.6
    assert r["safety_discount"] == pytest.approx(0.9)
    # 杠杆≤0.75（牧原真实 0.69）且毛利/FCF达标 → 0.9
    assert audit_blueprint(_cyc_bp(), _my_fx(netIbDebt=534.89))["safety_discount"] == pytest.approx(0.9)
    # 高杠杆（>0.75）无高债红旗退回 0.8
    assert audit_blueprint(_cyc_bp(), _my_fx(netIbDebt=600.0))["safety_discount"] == pytest.approx(0.8)
    # 高杠杆且有债务红旗退回 0.7
    assert audit_blueprint(_cyc_bp(), _my_fx(netIbDebt=700.0, debtRiskFlag=True))["safety_discount"] == pytest.approx(0.7)
    # 低毛利中位（<15%）退回 0.8
    assert audit_blueprint(_cyc_bp(), _my_fx(netIbDebt=450.0, annualGrossMarginMedian5=10.0))["safety_discount"] == pytest.approx(0.8)
    # 近3年累计FCF<=0 退回 0.8
    assert audit_blueprint(_cyc_bp(), _my_fx(netIbDebt=450.0, fcf3ySum=-10.0))["safety_discount"] == pytest.approx(0.8)


def test_p0_2_buy_floor_three_tiers():
    # ① 有正资产底 → 直接用 floorPrice（商汤口径，不二次打折）
    assert resolve_insufficient_buy_reference(price=41.85, floor_price=7.12, bps=13.43) == (7.12, "reference")
    # ② floorPrice<=0 且 bps>0 → crisis_floor = max(0.01, min(bps*0.1, price*0.25))
    assert resolve_insufficient_buy_reference(price=2.31, floor_price=None, bps=7.803) == (0.58, "crisis_floor")
    # ③ 资不抵债 bps<=0 → 0.01 占位
    assert resolve_insufficient_buy_reference(price=2.31, floor_price=-1.0, bps=-0.5) == (0.01, "none")
    assert resolve_insufficient_buy_reference(price=None, floor_price=None, bps=None) == (0.01, "none")


def test_p0_2_insufficient_structure_uses_crisis_floor_not_price():
    from valuation_expert.batch_runner import _ensure_insufficient_structure
    raw = {"quote": {"price": 2.31, "market_cap": 100.0, "total_shares": 43.29},
           "finance": {"balance": [{"parent_equity": 337.8}]}}  # bps ≈ 7.80 → crisis floor 0.58
    data = {"shares": 43.29, "snapshot": {"price": 2.31, "marketCap": 100.0}}
    _ensure_insufficient_structure(data, raw, forensics={"downsideFloor": {"floorPrice": None, "floorCap": None}})
    assert data["levels"]["buyZoneType"] == "crisis_floor"
    assert data["levels"]["buyZone"] == pytest.approx(0.58)
    assert data["levels"]["buyZone"] < 2.31
    assert data["actionableBuy"] is False
    labels = [z["label"] for z in data["zones"]]
    assert labels == ["击球区", "偏低区", "偏贵区", "极端定价"]
    assert data["zones"][1]["min"] == pytest.approx(0.58) and data["zones"][1]["max"] > 0.58


def test_p1_3_redflag_labels_are_chinese_not_metric_truncation():
    from valuation_expert.driver_pipeline import _redflag_label
    codes = {
        "FCF_NEG_DEBT_UP": "排雷：现金流为负且举债",
        "WC_HEAVY_CASH_WEAK": "排雷：应收存货占压现金",
        "GM_Q_JUMP": "排雷：单季毛利异常跳变",
        "ROE_LEVERAGE_DRIVEN": "排雷：高ROE靠杠杆放大",
        "INVEST_INCOME_HIGH": "排雷：投资收益占比偏高",
        "MINORITY_LEAK": "排雷：少数股东损益漏损",
        "GOODWILL_HIGH": "排雷：商誉减值敞口偏高",
        "GOV_PLEDGE_REDUCE": "排雷：质押减持或问询",
    }
    for code, label in codes.items():
        got = _redflag_label(code, "some_metric_name")
        assert got == label and got.startswith("排雷：")
        assert "_" not in got and got == got.upper().replace("ROE", "ROE") and "ROE" in got or not any(c.isascii() and c.islower() for c in got), got


def test_deconstructor_undefined_name_regressions():
    # 回归：_unit_equiv_ratio 必须自带 money_unit_to_yi_factor 导入（全池 000811/000581 NameError）
    from valuation_expert.deconstructor import _unit_equiv_ratio
    r = _unit_equiv_ratio("万元", "元")
    assert r is not None and r > 0
    # 回归：T1 季度销量年化分支变量名为 vol_u_s，不得出现 _vol_u_s（全池 000893 NameError）
    import inspect
    import valuation_expert.deconstructor as _dc
    src = inspect.getsource(_dc.resolve_assumptions)
    assert "_vol_u_s" not in src and "vol_u_s" in src
