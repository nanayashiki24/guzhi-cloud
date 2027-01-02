# -*- coding: utf-8 -*-
"""V4 Stage 3：model_synthesizer + formula_engine 扩展具名测试。"""
from __future__ import annotations

import copy

from valuation_expert import formula_engine as fe
from valuation_expert.model_synthesizer import (
    fallback_generic_model,
    model_brief,
    synthesize_bespoke_model,
    validate_bespoke_model,
)


class _FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.prompts = []

    def chat_json(self, system, prompt, **kw):
        self.calls += 1
        self.prompts.append(prompt)
        r = self.responses.pop(0) if self.responses else {}
        if isinstance(r, Exception):
            raise r
        return copy.deepcopy(r)


def _raw():
    return {
        "name": "测试制造", "code": "000000",
        "finance": {
            "annual": [{"period": "2025-12-31", "revenue": 70.0, "net_profit": 8.0}],
            "balance": [{"period": "2026-09-30", "parent_equity": 50.0}],
        },
        "segment_detail": {"segment_history": [{"period": "2025-12-31", "items": [
            {"item": "A产品", "revenue": 50.0, "gross_margin": 25.0},
            {"item": "B产品", "revenue": 20.0, "gross_margin": 10.0},
        ]}]},
    }


def _var(vid, label, unit, lo, b, hi, role="", basis="fact_base", source_type="fact_base", direction="higher_better"):
    return {"id": vid, "var_role": role, "label": label, "unit": unit,
            "low": lo, "base": b, "high": hi, "direction": direction,
            "source_type": source_type, "anchor_basis": basis, "source_quote": "底座/证据"}


def _model_custom_expression():
    return {
        "title": "多代际产品量价×净利率 + 参股权益桥",
        "pricing_power": "differentiated_leader",
        "valuation_mode": "pe",
        "model_rationale": "第一代稳盘、第二代放量，按分部量价建模并单列参股权益",
        "analog_case_note": "参考同构案例的拆桥方法",
        "pe": {"low": 10, "base": 12, "high": 15},
        "business_units": [{
            "id": "u1", "name": "A产品", "role": "core_cashcow",
            "pricing_power": "differentiated_leader", "topology": "T1",
            "variables": [
                _var("gen1_vol", "第一代销量", "万吨", 50, 60, 70, "qty"),
                _var("gen1_price", "第一代均价", "元/吨", 9000, 10000, 11000, "price"),
                _var("gen2_vol", "第二代销量", "万吨", 10, 12, 15, "qty"),
                _var("gen2_price", "第二代均价", "元/吨", 13000, 15000, 17000, "price"),
            ],
            "expression": "(gen1_vol * gen1_price + gen2_vol * gen2_price) * 0.0001 * 0.18",
            "revenue_expression": "(gen1_vol * gen1_price + gen2_vol * gen2_price) * 0.0001",
            "output_is_mcap": False,
            "pe": {"low": 10, "base": 12, "high": 15},
        }],
        "bridge_items": [
            {"id": "b1", "label": "参股权益收益", "unit": "亿元", "low": 1.0, "base": 1.5, "high": 2.0,
             "sign": 1, "direction": "higher_better", "anchor_basis": "verified_evidence:q3", "source_quote": "证据q3"},
            {"id": "b2", "label": "总部费用", "unit": "亿元", "low": 0.5, "base": 0.6, "high": 0.7,
             "sign": -1, "direction": "higher_better", "anchor_basis": "fact_base", "source_quote": "财报"},
        ],
    }


def test_custom_expression_multi_generation_and_bridge_evaluates():
    raw = _raw()
    model, errs = validate_bespoke_model(_model_custom_expression(), raw_data=raw)
    assert errs == []
    assert model["business_units"][0]["custom_expression_verified"] is True
    ev = fe.evaluate_blueprint(model, raw_data=raw, forensics={}, audit={"status": "reference_only", "actionable_buy": False})
    assert ev["caps"] and ev["caps"]["baseCap"] > 0
    # 净利 60*1万 + 12*1.5万 = 78 万? 60万吨*1万元/吨=60亿, 12*1.5=18亿，收入78亿; *0.18=14.04亿; +1.5 -0.6=14.94亿; base PE12 -> 179.28亿
    base_unit = next(u for u in ev["scenario_details"]["base"]["units"] if u["id"] == "u1")
    assert abs(base_unit["profit_yi"] - 14.04) < 0.05
    assert abs(ev["scenario_details"]["base"]["parent_profit"] - 14.94) < 0.05
    assert "expression" in model_brief(model)


def test_pb_equity_with_pb_variable_and_pe_bands():
    raw = _raw()
    m1 = {
        "title": "普通股净资产×PB", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "普通股权益", "role": "core_cashcow",
            "pricing_power": "monopoly_brand", "topology": "T5", "profit_mode": "pb_equity",
            "variables": [
                _var("ordinary_equity", "普通股归母净资产", "亿元", 950, 1000, 1050, "equity"),
                _var("pb", "普通股PB", "倍", 0.5, 0.6, 0.8, "pb"),
            ],
        }],
        "bridge_items": [],
    }
    model, errs = validate_bespoke_model(m1)
    assert errs == []
    ev = fe.evaluate_blueprint(model, raw_data=raw, forensics={}, audit={"status": "reference_only", "actionable_buy": False})
    assert ev["caps"] == {"bearCap": 475.0, "baseCap": 600.0, "bullCap": 840.0}

    m2 = copy.deepcopy(m1)
    m2["business_units"][0]["variables"] = [_var("ordinary_equity", "普通股归母净资产", "亿元", 1000, 1000, 1000, "equity")]
    m2["business_units"][0]["pe"] = {"low": 0.5, "base": 0.7, "high": 0.9}
    model2, errs2 = validate_bespoke_model(m2)
    assert errs2 == []
    ev2 = fe.evaluate_blueprint(model2, raw_data=raw, forensics={}, audit={"status": "reference_only", "actionable_buy": False})
    assert ev2["caps"]["baseCap"] == 700.0


def test_validation_rejects_bad_expression_and_retries_with_hint():
    bad = _model_custom_expression()
    bad["business_units"][0]["expression"] = "gen1_vol ** 2 + unknown_var"
    good = _model_custom_expression()
    llm = _FakeLLM([bad, good])
    model, meta = synthesize_bespoke_model("档案", {"evidence_hunt_list": []}, {}, "卡", llm, raw_data=_raw())
    assert meta["llm_calls"] == 2 and not meta["fallback"]
    assert "expression 语法错误" in llm.prompts[1] or "语法" in llm.prompts[1]


def test_dimension_bound_retries_once_then_passes():
    bad = _model_custom_expression()
    # 把销量放大 20 倍：隐含营收 ~1170 亿 vs 真实 70 亿（偏离 >3x）
    for v in bad["business_units"][0]["variables"]:
        if v["id"].endswith("_vol"):
            v["low"], v["base"], v["high"] = v["low"] * 20, v["base"] * 20, v["high"] * 20
    good = _model_custom_expression()
    llm = _FakeLLM([bad, good])
    model, meta = synthesize_bespoke_model("档案", {"evidence_hunt_list": []}, {}, "卡", llm, raw_data=_raw())
    assert meta["llm_calls"] == 2 and not meta["fallback"]
    assert "量纲守恒未通过" in llm.prompts[1]
    assert meta["dimension_errors"] and meta["dimension_errors"][0]["ratio"] > 3


def test_two_failures_fall_back_generic_not_sector_skeleton():
    llm = _FakeLLM([{"business_units": []}, ValueError("bad json")])
    model, meta = synthesize_bespoke_model("档案", {"evidence_hunt_list": []}, {}, "卡", llm,
                                           raw_data=_raw(), forensics={"sustainableProfit": 12.0})
    assert meta["llm_calls"] == 2 and meta["fallback"]
    assert model["_fallback_generic"] is True and model["_fallback_generic"] is True
    assert model["_forced_status"] == "reference_only"
    assert model["business_units"][0]["topology"] == "T5"
    assert model["business_units"][0]["variables"][0]["base"] == 12.0
    # 不调用旧行业骨架：不允许出现骨架标记/行业关键词硬编码字段
    assert "bank_profit_pe" not in str(model) and "pure_t5_by_f9" not in str(model)
    ev = fe.evaluate_blueprint(model, raw_data=_raw(), forensics={}, audit={"status": "reference_only", "actionable_buy": False})
    assert ev["caps"]["baseCap"] == 144.0


def test_fallback_without_profit_uses_asset_floor():
    model = fallback_generic_model(_raw(), {"ttmNetProfit": -10.0})
    assert model["business_units"][0]["topology"] == "T6"
    assert model["_forced_status"] == "insufficient_anchor"
