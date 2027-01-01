# -*- coding: utf-8 -*-
"""Phase C 具名测试 3：A3 周期底 0.9 折扣硬门槛（高毛利+正 FCF+可控负债→0.9；差股→0.7）。"""
from __future__ import annotations

import pytest

from valuation_expert.assumption_auditor import audit_blueprint


def _bp():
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


def _fx(**over):
    fx = {
        "normalProfitRef": 154.87, "ttmNetProfit": -86.1, "sustainableProfit": -86.1,
        "netIbDebt": 450.0, "parentEquity": 775.18, "debtRiskFlag": False,
        "annualGrossMarginMedian5": 17.5, "fcf3ySum": 385.67,
        "latestQuarterDeductYoy": -166.95, "latestQuarterRevenueYoy": -7.18, "roic": -5.15, "roicTTM": -5.15,
    }
    fx.update(over)
    return fx


def test_muyuan_like_strong_balance_gets_09():
    r = audit_blueprint(_bp(), _fx())  # 450/775.18=0.58 ≤ 0.6 + 毛利17.5 + FCF>0 + 无红旗
    assert r["safety_discount"] == pytest.approx(0.9)


def test_high_debt_weak_cyclical_gets_only_07():
    # 低毛利 + 负 FCF + 高负债 + 高债红旗 → 0.7
    r = audit_blueprint(_bp(), _fx(netIbDebt=700.0, annualGrossMarginMedian5=10.0, fcf3ySum=-20.0, debtRiskFlag=True))
    assert r["safety_discount"] == pytest.approx(0.7)
    # 未达门槛但无高债红旗 → 0.8（不拿 0.9）
    r2 = audit_blueprint(_bp(), _fx(netIbDebt=600.0, annualGrossMarginMedian5=10.0, fcf3ySum=-20.0))
    assert r2["safety_discount"] == pytest.approx(0.8)
    # 微利下滑（ttm 0.5 < sustainable 3）但高负债+负FCF → 不得短路拿 0.9，应为 0.8
    r5 = audit_blueprint(_bp(), _fx(ttmNetProfit=0.5, sustainableProfit=3.0, netIbDebt=600.0, fcf3ySum=-20.0))
    assert r5["safety_discount"] == pytest.approx(0.8)
    # 杠杆超过 0.75（0.78）不能拿 0.9
    r3 = audit_blueprint(_bp(), _fx(netIbDebt=600.0))
    assert r3["safety_discount"] == pytest.approx(0.8)
    # 牧原画像（杠杆 0.69≤0.75，毛利/FCF达标）→ 0.9
    r4 = audit_blueprint(_bp(), _fx(netIbDebt=534.89))
    assert r4["safety_discount"] == pytest.approx(0.9)
