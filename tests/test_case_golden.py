# -*- coding: utf-8 -*-
"""作者案例库 golden 回归：每个案例的关键算式必须可机械复算，冲突如实记录。"""
from valuation_expert.case_library import load_cases, run_case_golden, case_by_code


def test_author_cases_golden_all_pass():
    cases = load_cases()
    assert len(cases) >= 25
    failures = []
    for c in cases:
        res = run_case_golden(c)
        if not res["ok"]:
            failures.append(res)
    assert not failures, failures


def test_supplementary_cases_golden():
    cases = load_cases(include_supplementary=True)
    by_id = {c.id: c for c in cases}
    res = run_case_golden(by_id["jichuan"])
    assert res["ok"], res


def test_main_cases_include_new_case_library_entries():
    cases = load_cases()
    ids = {c.id for c in cases}
    for cid in ("gree", "sse_2024_07", "sse_2024_11", "changan_2024", "sensetime_2024", "guosheng_2024"):
        assert cid in ids, cid
    gree = case_by_code("000651")
    assert gree and gree.id == "gree" and gree.buy_rule is None
    # 指数与港股案例不进个股代码冲突（code 前缀区分）
    s07 = [c for c in cases if c.id == "sse_2024_07"][0]
    assert s07.target_type == "index" and s07.expected_status == "reference_only"


def test_buy_discount_rules_match_case_library():
    cases = load_cases()
    by_code = {c.code: c for c in cases if c.code.isdigit()}
    # 北汽复盘案例：保守下沿500亿×0.7=350亿（6.27元，低于区间下沿）
    assert by_code["600733"].buy_rule["buy_mcap_yi"] == 350 and by_code["600733"].buy_rule["discount"] == 0.7
    # 牧原：区间下沿53.1元×0.9=47~48元（推翻统一 0.7）
    m = by_code["002714"].buy_rule
    assert m and m["discount"] == 0.9 and m["anchor_price_yuan"] == 53.1
    assert m["buy_price_yuan_low"] == 47.0 and m["buy_price_yuan_high"] == 48.0
    # 伊利：10% 折扣参考（L7535）
    assert by_code["600887"].buy_rule["discount"] == 0.9
    # 赛力斯：区间买价 1000–1080 亿（不再写死 0.68 为唯一值）
    s = by_code["601127"].buy_rule
    assert s["buy_mcap_range_yi"] == [1000, 1080]
    # 格力、新五丰：无固定折扣买点
    assert by_code["000651"].buy_rule is None
    assert by_code["600975"].buy_rule["type"] == "balance_zone_note"


def test_discrepancies_are_recorded_not_silently_fixed():
    catl = case_by_code("300750")
    assert catl and any("500万辆" in n for n in catl.discrepancy_notes)
    litong = case_by_code("603629")
    assert litong and any("43.28" in n for n in litong.discrepancy_notes)
    vanke = case_by_code("000002")
    assert vanke and any("31.0" in n for n in vanke.discrepancy_notes)
    shuang = case_by_code("002585")
    assert shuang and any("OCR" in n for n in shuang.discrepancy_notes)
    xwf = case_by_code("600975")
    assert xwf and any("96亿" in n or "90亿" in n for n in xwf.discrepancy_notes)
    sse2 = [c for c in load_cases() if c.id == "sse_2024_11"][0]
    assert any("1.183" in n for n in sse2.discrepancy_notes)
