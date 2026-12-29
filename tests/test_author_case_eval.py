"""2026-12-29 重构 Phase0：作者案例 fixtures 与结构性评估脚本测试"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_author_case_fixtures_cover_key_cases():
    data = json.loads((ROOT / "data" / "seed" / "author_case_fixtures.json").read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) >= 17
    by_code = {c["code"]: c for c in cases}
    assert "002714" in by_code and "CYCLE_PROFIT" in by_code["002714"]["expected_playbooks"]
    assert "600887" in by_code and by_code["600887"]["expected_playbooks"] == ["DIVIDEND_BOND"]
    assert "603629" in by_code and "CAPACITY_UNIT" in by_code["603629"]["expected_playbooks"]
    assert "688256" in by_code and "GROWTH_TERMINAL" in by_code["688256"]["expected_playbooks"]
    for c in cases:
        assert c.get("formula_keywords") and c.get("required_inputs")


def test_playbooks_registry_and_selection():
    from valuation_expert.playbooks import all_playbooks, get_playbook, select_playbook
    pbs = all_playbooks()
    assert len(pbs) >= 12
    for pid in ("CYCLE_PROFIT", "CYCLE_PB", "DIVIDEND_BOND", "CAPACITY_UNIT", "GROWTH_TERMINAL", "HIGH_DEBT", "SOTP", "BANK_PB"):
        assert pid in pbs and get_playbook(pid).formula

    class P:
        derived = {"ttm_net_profit": -86.0, "recent4_positive_avg": 155.0,
                   "capital_intensive": False, "profit_anchor_broken": True, "parent_equity": 775.0}
    assert select_playbook(P(), {"company_class": "C1_cycle_price"}) == "CYCLE_PROFIT"
    assert select_playbook(P(), {"company_class": "C7_growth_endgame", "terminal_growth": True}) == "GROWTH_TERMINAL"
    assert select_playbook(P(), {"company_class": "C4_dividend_stable"}) == "DIVIDEND_BOND"
    assert select_playbook(None, {"company_class": "C2_high_debt"}) == "HIGH_DEBT"


def test_data_profile_and_dictionary_loadable():
    from valuation_expert.data_profile import build_profile
    dd = json.loads((ROOT / "data" / "seed" / "data_dictionary.json").read_text(encoding="utf-8"))
    assert "quote" in dd["top_level"] and "finance" in dd["top_level"]
    raw = {
        "code": "600887", "name": "伊利股份",
        "quote": {"price": 34.0, "market_cap": 2149.0, "total_shares": 63.2, "pe_ttm": 21.6, "pb": 3.8,
                  "dividend_yield": 3.88},
        "profile": {"industry": "食品饮料"},
        "highlight": {"industry_l3": ["乳品"], "concept_top": ["超级品牌"]},
        "finance": {"ttm": {"net_profit": 99.4, "revenue": 1200.0},
                    "annual": [{"period": "2025-12-31", "net_profit": 115.0},
                               {"period": "2024-12-31", "net_profit": 84.0}],
                    "balance": [{"parent_equity": 568.0, "debt_ratio": 61.0, "total_liabilities": 965.0,
                                 "contract_liab": 100.0, "short_loan": 598.0}]},
        "macro": {"yield_10y": 1.55}, "dividend": [{"ex_date": "2026-06-01", "cash_div_per_10": 12.0}],
        "segments": [], "forecast": [], "valuation_history": {"pb_mrq": {"median": 3.0}},
    }
    p = build_profile(raw)
    assert p.code == "600887" and p.derived["ttm_net_profit"] == 99.4
    assert p.derived["consumer_brand"] is True and p.derived["yield_10y"] == 1.55
    assert p.has("finance.balance.parent_equity") and not p.has("segments.gross_margin")
