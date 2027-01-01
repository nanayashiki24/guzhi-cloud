# -*- coding: utf-8 -*-
"""阶段 3 测试：独立空头红队证伪降级与横向赔率排名。"""
from __future__ import annotations

import pytest

from valuation_expert.deep_research import apply_red_team_verdict
from valuation_expert.cross_ranker import score_candidate_opp, compute_cross_rankings


def test_red_team_downgrades_false_buy_to_reference_and_preserves_six_sections():
    report = {
        "code": "600001", "name": "假现金牛股", "valuationStatus": "reliable", "actionableBuy": True,
        "levels": {"fairLow": 20.0, "fairHigh": 40.0, "buyZone": 18.0, "watchLine": 30.0, "midPoint": 30.0, "actionable": True},
        "buyLine": {"zone": 18.0, "watch": 30.0, "text": "≤ 18 元", "actionable": True},
        "fairRange": {"low": 20.0, "high": 40.0},
        "zones": [{"label": "击球区", "min": 0, "max": 18.0}, {"label": "偏低区", "min": 18.0, "max": 30.0},
                  {"label": "偏贵区", "min": 30.0, "max": 40.0}, {"label": "极端定价", "min": 40.0, "max": 9999}],
        "traps": [{"k": "原有风险", "fact": "原有事实", "meaning": "原有影响"}],
        "scenarios": {"bearCap": 200, "baseCap": 300, "bullCap": 400},
        "peers": {"names": ["本股", "同业A"], "pe": [10, 12], "pb": [1, 1.2], "note": "同业对比", "bullets": ["a"]},
        "weighingText": "原多方总裁决文字",
        "valuationRecipe": {"status": "reliable", "actionableBuy": True, "caps": {"bearCap": 200, "baseCap": 300, "bullCap": 400, "buyCap": 180}},
    }
    rt = {
        "executed": True, "pass": False, "shouldDowngrade": True, "fatalThesisFlaw": True, "bearWeight": 75,
        "topFlaws": [{"k": "利润靠一次性投资收益", "fact": "投资收益占净利60%", "why_breaks": "不可持续利润不能给PE"}],
        "counterSummary": "除非下期扣非净利恢复增长否则估值将继续下修",
    }
    out = apply_red_team_verdict(report, rt, cross_rank_txt="同赛道性价比第 1/8 名")
    assert out["valuationStatus"] == "reference_only"
    assert out["actionableBuy"] is False
    # 红队证伪降级 reference_only：保留参考买价（fairLow 20×0.7=14），但 actionable=False
    assert out["levels"]["buyZone"] == pytest.approx(14.0) and out["buyLine"]["zone"] == pytest.approx(14.0)
    assert out["levels"]["actionable"] is False and out["buyLine"]["actionable"] is False
    assert out["valuationRecipe"]["status"] == "reference_only"
    assert out["traps"][0]["k"].startswith("红队证伪")
    assert "取消原买点" in out["weighingText"]
    assert "同赛道性价比" in out["peers"]["note"]
    assert not any("driverSandbox" in str(k) for k in out.keys())


def test_red_team_pass_keeps_buy_and_appends_pressure_note():
    report = {
        "valuationStatus": "reliable", "actionableBuy": True,
        "levels": {"buyZone": 18.0, "fairLow": 20.0}, "buyLine": {"zone": 18.0},
        "traps": [], "weighingText": "多方占优。", "valuationRecipe": {"status": "reliable", "actionableBuy": True},
    }
    rt = {"executed": True, "pass": True, "shouldDowngrade": False, "bearWeight": 30, "counterSummary": "需跟踪应收周转，目前未构成致命硬伤"}
    out = apply_red_team_verdict(report, rt, cross_rank_txt="同赛道第 2/5 名")
    assert out["valuationStatus"] == "reliable" and out["levels"]["buyZone"] == 18.0
    assert "红队压力测试补充" in out["weighingText"]


def test_cross_ranker_orders_candidates_and_assigns_sector_rank():
    e1 = {"code": "600001", "name": "A", "l3": "乳品", "oppScore": 80, "status": "reliable"}
    e2 = {"code": "600002", "name": "B", "l3": "乳品", "oppScore": 60, "status": "reference_only"}
    e3 = {"code": "600003", "name": "C", "l3": "乳品", "oppScore": 90, "status": "reliable"}
    r = compute_cross_rankings([e1, e2, e3])
    assert r["600003"]["rank"] == 1 and r["600003"]["totalInSector"] == 3
    assert r["600001"]["rank"] == 2 and r["600002"]["rank"] == 3
