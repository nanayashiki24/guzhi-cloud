# -*- coding: utf-8 -*-
"""作者案例库 golden 回归：每个案例的关键算式必须可机械复算。"""
from valuation_expert.case_library import load_cases, run_case_golden, case_by_code


def test_author_cases_golden_all_pass():
    cases = load_cases()
    assert len(cases) >= 19
    failures = []
    for c in cases:
        res = run_case_golden(c)
        if not res["ok"]:
            failures.append(res)
    assert not failures, failures


def test_supplementary_cases_golden():
    cases = load_cases(include_supplementary=True)
    by_id = {c.id: c for c in cases}
    for cid in ("jichuan", "gree"):
        res = run_case_golden(by_id[cid])
        assert res["ok"], res


def test_buy_rule_only_author_cases():
    cases = {c.code: c for c in load_cases()}
    assert cases["600733"].buy_rule and cases["600733"].buy_rule["buy_mcap_yi"] == 350
    assert cases["601127"].buy_rule and cases["601127"].buy_rule["discount_low"] == 0.68
    # 其余核心案例作者没有明确买点，不制造买点
    others = [c for code, c in cases.items() if code not in ("600733", "601127")]
    assert all(c.buy_rule is None for c in others)


def test_discrepancies_are_recorded_not_silently_fixed():
    catl = case_by_code("300750")
    assert catl and any("500万辆" in n for n in catl.discrepancy_notes)
    litong = case_by_code("603629")
    assert litong and any("43.28" in n for n in litong.discrepancy_notes)
    vanke = case_by_code("000002")
    assert vanke and any("31.0" in n for n in vanke.discrepancy_notes)
