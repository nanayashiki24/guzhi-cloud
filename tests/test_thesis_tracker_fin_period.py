# -*- coding: utf-8 -*-
"""Phase C 具名测试 6：B3 跨期语义键对齐 + finPeriod 实绩对账 falsified。"""
from __future__ import annotations

import json
import pytest

from valuation_expert.thesis_tracker import compare_with_previous, record_and_review


def _prev_report(fin_period="2026-06-30", assumed_np=100.0, with_var=True):
    variables = []
    if with_var:
        variables = [{
            "id": "u1_vol", "unitScope": "u1", "unitName": "生猪", "varRole": "qty",
            "label": "商品猪出栏", "unit": "万头", "low": 6500, "base": 7000, "high": 7500,
            "direction": "higher_better",
        }]
    return {
        "dataTimestamp": "2026-09-01", "midPoint": 50.0,
        "driverTree": {
            "valuationMode": "pe", "finPeriod": fin_period, "assumedForwardNp": assumed_np,
            "variables": variables,
            "businessUnits": [{"name": "生猪", "topology": "T1"}],
        },
    }


def test_variable_rename_still_matches_by_semantic_key():
    prev = _prev_report(fin_period="2026-06-30", assumed_np=100.0)
    # 变量 id 从 u1_vol 改名为 hog_qty，但同属“生猪”分部 qty/万头 → 语义键仍对齐
    cur_vars = {
        "hog_qty": {"id": "hog_qty", "label": "出栏量", "var_role": "qty", "unit": "万头",
                    "_unit_name": "生猪", "direction": "higher_better", "base": 6800.0},
    }
    r = compare_with_previous(prev, cur_vars)
    assert r is not None
    assert r["verdict"] == "on_track"
    assert r["items"] and r["items"][0]["label"] == "出栏量"
    assert r["items"][0]["changePct"] == pytest.approx((6800 - 7000) / 7000 * 100, abs=0.2)


def test_new_fin_period_big_miss_triggers_falsified_downgrade():
    prev = _prev_report(fin_period="2026-06-30", assumed_np=100.0, with_var=False)
    # 新三季报披露：TTM 归母 70 亿（较上期前瞻基准 100 亿恶化 30%>20%），单季扣非 -25%<-15%
    r = compare_with_previous(
        prev, {}, fin_period="2026-09-30", ttm_np=70.0,
        latest_qtr_deduct_yoy=-25.0, pricing_power="differentiated_leader", latest_qtr_gm=18.0,
    )
    assert r is not None and r["verdict"] == "falsified"
    assert r["items"][0]["label"] == "【跨季实绩复盘】"
    fpc = r["finPeriodCheck"]
    assert fpc["prevFinPeriod"] == "2026-06-30" and fpc["curFinPeriod"] == "2026-09-30"
    assert fpc["worsenPct"] == pytest.approx(30.0)
    assert fpc["actualTtmNp"] == pytest.approx(70.0)


def test_no_trigger_same_period_or_cyclical_or_mild_drop():
    prev = _prev_report(fin_period="2026-06-30", assumed_np=100.0, with_var=False)
    # 同一报告期不触发
    assert compare_with_previous(prev, {}, fin_period="2026-06-30", ttm_np=50.0, latest_qtr_deduct_yoy=-30.0) is None
    # 非强周期但恶化不足 20% 不触发
    assert compare_with_previous(prev, {}, fin_period="2026-09-30", ttm_np=85.0,
                                 latest_qtr_deduct_yoy=-20.0, pricing_power="differentiated_leader") is None
    # 强周期股豁免（周期底利润为负不代表假设证伪）
    assert compare_with_previous(prev, {}, fin_period="2026-09-30", ttm_np=-50.0,
                                 latest_qtr_deduct_yoy=-150.0, pricing_power="commodity_cyclical") is None


def test_history_archive_records_fin_period_and_semantic_vars(tmp_path):
    cur_vars = {
        "u1_vol": {"id": "u1_vol", "label": "商品猪出栏", "var_role": "qty", "unit": "万头",
                   "_unit_name": "生猪", "direction": "higher_better", "base": 7000.0},
    }
    record_and_review(tmp_path, "600001", cur_vars, 50.0, "reliable",
                      fin_period="2026-09-30", assumed_forward_np=100.0, ttm_np=90.0,
                      latest_qtr_deduct_yoy=-5.0, pricing_power="commodity_cyclical", latest_qtr_gm=20.0)
    hist = (tmp_path / "history" / "600001.jsonl").read_text(encoding="utf-8").splitlines()
    last = json.loads(hist[-1])
    assert last["finPeriod"] == "2026-09-30"
    assert last["assumedForwardNp"] == pytest.approx(100.0)
    assert last["varsSem"] and any("qty" in k for k in last["varsSem"])
