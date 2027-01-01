# -*- coding: utf-8 -*-
"""Phase C 具名测试 5：B2 多空称重自相矛盾拦截 / 同业比价离群 / 巨幅折价必审门。"""
from __future__ import annotations

from types import SimpleNamespace

from valuation_expert.driver_pipeline import _post_prose_consistency_gate


def _recipe(caps=None):
    return SimpleNamespace(
        status="reliable", actionable_buy=True,
        scenario_caps=caps or {"bearCap": 200.0, "baseCap": 300.0, "bullCap": 400.0, "actionable_buy": True},
        primary_lens=SimpleNamespace(status="reliable"),
        gaps=[],
    )


def test_bull_bear_contradiction_downgrades_reliable_buy_zone():
    data = {
        "name": "测试股", "valuationStatus": "reliable", "actionableBuy": True,
        "snapshot": {"price": 30.0},
        "levels": {"buyZone": 40.0, "watchLine": 45.0, "fairHigh": 60.0, "actionable": True, "buyZoneType": "actionable"},
        "buyLine": {"zone": 40.0, "actionable": True},
        "bullBearBalance": {"bullScore": 42.0, "bearScore": 58.0, "bullArgs": [], "bearArgs": []},
        "gaps": [], "valuationStatusReasons": [],
    }
    rec = _recipe()
    _post_prose_consistency_gate(data, {"peer_data": []}, {}, rec, {})
    assert data["valuationStatus"] == "reference_only"
    assert data["actionableBuy"] is False
    assert data["levels"]["actionable"] is False
    assert data["levels"]["buyZoneType"] == "reference"
    assert data["levels"]["buyZone"] == 40.0  # 保留参考买价
    assert data["buyLine"]["actionable"] is False
    assert rec.status == "reference_only" and rec.actionable_buy is False
    assert any("多空称重一致门拦截" in str(g) for g in data["gaps"][:2])
    assert any("空方≥55%" in str(x) for x in data["valuationStatusReasons"])


def test_peer_cross_section_outlier_marks_needs_red_team():
    data = {
        "name": "测试股", "valuationStatus": "reliable", "actionableBuy": True,
        "snapshot": {"price": 20.0},
        "levels": {"buyZone": 19.0, "watchLine": 22.0, "fairHigh": 30.0, "actionable": True},
        "buyLine": {"zone": 19.0, "actionable": True},
        "bullBearBalance": {"bullScore": 60.0, "bearScore": 40.0},
        "gaps": [],
    }
    rec = _recipe({"bearCap": 200.0, "baseCap": 300.0, "bullCap": 400.0, "actionable_buy": True})
    raw = {"peer_data": [
        {"name": "同行A", "pe_ttm": 10.0, "pb": 1.0, "financial": {"roe": 15.0}},
        {"name": "同行B", "pe_ttm": 12.0, "pb": 1.2, "financial": {"roe": 20.0}},
        {"name": "同行C", "pe_ttm": 11.0, "pb": 1.1, "financial": {"roe": 17.0}},
    ]}
    fx = {"ttmNetProfit": 10.0, "parentEquity": 400.0, "latestQuarterRevenueYoy": -12.0,
          "sustainableProfit": 10.0, "netIbDebt": -50.0}
    _post_prose_consistency_gate(data, raw, fx, rec, {})
    assert data.get("needsRedTeam") is True
    assert any("横截面比价离群警示" in str(g) for g in data.get("gaps", [])[:2])


def test_deep_discount_below_buy_zone_marks_needs_red_team():
    data = {
        "name": "测试股B", "valuationStatus": "reliable", "actionableBuy": True,
        "snapshot": {"price": 10.0},
        "levels": {"buyZone": 12.0, "watchLine": 13.0, "fairHigh": 20.0, "actionable": True},
        "buyLine": {"zone": 12.0, "actionable": True},
        "bullBearBalance": {"bullScore": 55.0, "bearScore": 45.0},
        "gaps": [],
    }
    rec = _recipe()
    _post_prose_consistency_gate(data, {"peer_data": []}, {}, rec, {})
    assert data.get("needsRedTeam") is True
    assert data["valuationStatus"] == "reliable"  # 巨幅折价只打标必审，不自动降级
