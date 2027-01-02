# -*- coding: utf-8 -*-
"""V4 Stage 2：collect_verified_evidence 具名测试。"""
from __future__ import annotations

import json

from valuation_expert.dynamic_evidence import _quote_has_number, collect_verified_evidence
from valuation_expert.verified_evidence import evidence_brief


class _FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = 0
        self.prompts = []

    def chat_json(self, system, prompt, **kw):
        self.calls += 1
        self.prompts.append(prompt)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _plan(items):
    return {"company_name": "测试公司", "evidence_hunt_list": items}


def _item(qid, target, hint="", query=""):
    return {"q_id": qid, "target_fact": target, "expected_unit_hint": hint,
            "search_query": query or target, "why_needed": "估值需要"}


def test_quote_has_number_rejects_year_substring():
    assert _quote_has_number("2026年公司营收增长", 20) is False
    assert _quote_has_number("销量20万辆", 20) is True
    assert _quote_has_number("销量 1,234.5 万吨", 1234.5) is True
    # 原文以元列示、模型换算为亿元：万亿/千分位量级容差
    assert _quote_has_number("本年度派发现金红利总额为8,728,997,720.46元。", 87.29) is True
    assert _quote_has_number("货币资金 17,282,182,964.00；", 172.82) is True
    assert _quote_has_number("2026年营收", 0.2026) is False


def test_local_announcement_extracted_first_and_all_local_skips_web():
    raw = {
        "name": "测试公司", "code": "000001",
        "announcements": [{
            "date": "2026-10-10", "kind": "经营数据简报", "title": "2026年9月经营数据简报",
            "text": "公司2026年9月核心产品销量12.5万吨，同比增长8%；销售均价4200元/吨。",
        }],
    }
    plan = _plan([
        _item("q1", "核心产品销量", "万吨", "测试公司 核心产品 销量"),
        _item("q2", "销售均价", "元/吨", "测试公司 销售均价"),
    ])
    llm = _FakeLLM([{"q_id": "q1", "numeric_value": 999}])
    pack, meta = collect_verified_evidence(None, raw, plan, llm=llm, search_enabled=True)
    assert meta["local_hits"] == 2 and meta["llm_calls"] == 0 and not meta["web_used"]
    assert llm.calls == 0
    e1 = pack["by_qid"]["q1"]
    assert e1["numeric_value"] == 12.5 and e1["unit"] == "万吨" and e1["quote_verified"]
    assert e1["source_type"] == "exchange_filing"
    e2 = pack["by_qid"]["q2"]
    assert e2["numeric_value"] == 4200 and e2["unit"] == "元/吨"
    assert pack["verified_count"] == 2


def test_unhit_items_merged_into_single_web_call_with_quote_verification():
    raw = {"name": "测试公司", "code": "000001", "announcements": []}
    plan = _plan([
        _item("q1", "核心产品销量", "万吨"),
        _item("q2", "海外收入占比", "%"),
        _item("q3", "新产线投产时点", ""),
        _item("q4", "参股公司持股比例", "%"),
    ])
    resp = [
        {"q_id": "q1", "fact_summary": "销量 88 万吨", "numeric_value": 88, "unit": "万吨",
         "period": "2026H1", "source_type": "exchange_filing",
         "verbatim_quote": "上半年销量88万吨（来源公告）", "structural_fact": ""},
        {"q_id": "q2", "fact_summary": "海外占比 35%", "numeric_value": 35, "unit": "%",
         "period": "2026H1", "source_type": "company_ir",
         "verbatim_quote": "海外收入占比约35%", "structural_fact": ""},
        {"q_id": "q3", "fact_summary": "新产线2027年投产", "numeric_value": None,
         "unit": "", "period": "2027", "source_type": "company_ir",
         "verbatim_quote": "新产线预计2027年投产", "structural_fact": "新产线预计2027年投产"},
        {"q_id": "q4", "fact_summary": "持股比例40%", "numeric_value": 40, "unit": "%",
         "period": "", "source_type": "exchange_filing",
         "verbatim_quote": "公司持有该公司股权（原文未写数字）", "structural_fact": "公司持有该公司股权"},
    ]
    llm = _FakeLLM(resp)
    pack, meta = collect_verified_evidence(None, raw, plan, llm=llm, search_enabled=True)
    assert meta["llm_calls"] == 1 and meta["web_used"] and llm.calls == 1
    assert len(llm.prompts) == 1 and "q1" in llm.prompts[0] and "q4" in llm.prompts[0]
    # 数字在原句中 → 通过
    assert pack["by_qid"]["q1"]["quote_verified"] is True
    assert pack["by_qid"]["q2"]["quote_verified"] is True
    # 结构事实原样保留
    e3 = pack["by_qid"]["q3"]
    assert e3["is_structural"] is True and "2027年投产" in e3["structural_fact"]
    # 数字不在原句中 → 强制 unverified_text，不得支撑 reliable
    e4 = pack["by_qid"]["q4"]
    assert e4["quote_verified"] is False and e4["source_type"] == "unverified_text"
    assert e4["unverified_text"]
    assert pack["verified_count"] == 2
    assert pack["structural_count"] == 1
    brief = evidence_brief(pack)
    assert "已核验" in brief and "未通过原句核验" in brief


def test_search_disabled_marks_remaining_not_found():
    raw = {"name": "测试公司", "code": "000001", "announcements": []}
    plan = _plan([_item("q1", "核心产品销量", "万吨")])
    pack, meta = collect_verified_evidence(None, raw, plan, llm=None, search_enabled=False)
    assert meta["llm_calls"] == 0 and not meta["web_used"]
    e = pack["by_qid"]["q1"]
    assert e["source_type"] == "not_found" and e["numeric_value"] is None and not e["quote_verified"]
    assert pack["missing_qids"] == ["q1"]
