# -*- coding: utf-8 -*-
"""V4 Stage 1：feature_investigator 具名测试。"""
from __future__ import annotations

from valuation_expert.feature_investigator import (
    build_investigation_prompt,
    fallback_investigation_plan,
    investigate_company,
    plan_brief,
    validate_investigation_plan,
)


def _valid_obj():
    return {
        "company_name": "测试公司",
        "business_anatomy": {
            "real_profit_engines": ["核心产品A销售"],
            "pass_through_or_noise": ["低毛利贸易通道"],
            "equity_associates_or_drags": ["参股公司B权益收益"],
        },
        "core_contradiction": "报表利润高度依赖参股权益，主业现金创造待核实",
        "market_pricing_riddle": "现价隐含利润高于报表扣非，市场在赌参股权益持续放大",
        "candidate_valuation_design": {
            "primary_approach": "分拆主业利润与参股权益加总",
            "fallback_approach": "普通股净资产资产底",
            "cross_check_approach": "现价隐含利润锚与历史PB分位",
            "true_comparable_peers": ["同业甲"],
        },
        "evidence_hunt_list": [
            {"q_id": "q1", "target_fact": "产品A销量", "expected_unit_hint": "万吨",
             "search_query": "测试公司 产品A 销量", "why_needed": "决定量价模型基准"},
            {"q_id": "q2", "target_fact": "产品A均价", "expected_unit_hint": "元/吨",
             "search_query": "测试公司 产品A 均价", "why_needed": "决定单位收入"},
            {"q_id": "q3", "target_fact": "参股公司B持股比例与净利润", "expected_unit_hint": "%、亿元",
             "search_query": "测试公司 参股公司B 净利润", "why_needed": "决定权益法投资收益"},
        ],
    }


class _MockLLM:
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
        return r


def test_valid_plan_one_call():
    llm = _MockLLM([_valid_obj()])
    plan, meta = investigate_company("档案正文", "案例卡", llm, raw_data={"name": "测试公司"})
    assert meta["llm_calls"] == 1 and not meta["fallback"]
    assert plan["business_anatomy"]["real_profit_engines"] == ["核心产品A销售"]
    assert len(plan["evidence_hunt_list"]) == 3
    brief = plan_brief(plan)
    assert "核心矛盾" in brief and "q1" in brief


def test_forbidden_arithmetic_fields_rejected_then_retried():
    bad = _valid_obj()
    bad["business_units"] = [{"id": "u1", "topology": "T1"}]
    bad["evidence_hunt_list"][0]["base"] = 123
    llm = _MockLLM([bad, _valid_obj()])
    plan, meta = investigate_company("档案", "卡片", llm)
    assert meta["llm_calls"] == 2 and not meta["fallback"]
    assert "business_units" not in plan
    assert "校验未通过" in llm.prompts[1]


def test_invalid_twice_falls_back_to_rule_plan():
    llm = _MockLLM([{"foo": "bar"}, ValueError("bad json"), {"still": "bad"}])
    plan, meta = investigate_company("公司：测试公司 年度营收 100 亿元", "卡", llm, max_retries=2)
    assert meta["llm_calls"] == 3 and meta["fallback"]
    errs = validate_investigation_plan(plan)[1]
    assert errs == []
    assert len(plan["evidence_hunt_list"]) == 3
    assert plan["company_name"] == "测试公司"


def test_validation_requires_3_to_6_evidence_items_and_unique_ids():
    obj = _valid_obj()
    obj["evidence_hunt_list"] = obj["evidence_hunt_list"][:2]
    plan, errs = validate_investigation_plan(obj)
    assert any("至少 3 项" in e for e in errs)
    obj2 = _valid_obj()
    obj2["evidence_hunt_list"][1]["q_id"] = "q1"
    _p, errs2 = validate_investigation_plan(obj2)
    assert any("重复" in e for e in errs2)


def test_fallback_plan_has_no_forbidden_keys_and_prompt_has_cards():
    plan = fallback_investigation_plan("全景档案摘要", {"name": "某公司", "quote": {"market_cap": 88}}, {"mcap": 88})
    assert validate_investigation_plan(plan)[1] == []
    prompt = build_investigation_prompt("全景数据XYZ", "【同构原案例思维卡】- 某案例", raw_data={"name": "某公司", "code": "000000"})
    assert "全景数据XYZ" in prompt and "同构原案例思维卡" in prompt
    assert "禁止出现 business_units" in prompt
