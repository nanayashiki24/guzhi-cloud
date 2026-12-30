"""2026-12-30 云端结果审计发现的误路由/分红口径回归测试"""
from valuation_expert.data_profile import build_profile
from valuation_expert.method_routing import classify, guard_class


def test_non_bank_financial_not_c8():
    raw = {
        "code": "001236", "name": "弘业期货",
        "quote": {"price": 6.07, "market_cap": 61.17, "total_shares": 10.08, "pe_ttm": 201.0, "pb": 3.26},
        "profile": {"industry": "非银金融", "sectors": ["金融", "非银行金融", "其他非银行金融"]},
        "highlight": {"describe": "期货行业首家A+H上市公司", "industry_l3": ["期货"], "concept_top": ["期货概念"]},
        "finance": {"ttm": {"net_profit": 0.3043, "revenue": 5.0},
                    "income": [{"period": "2026-09-30", "net_profit": 0.30, "net_profit_yoy": 5.0,
                                "revenue": 5.0, "gross_margin": 30.0}],
                    "balance": [{"debt_ratio": 60.0, "total_liabilities": 100.0}]},
        "segments": [], "forecast": [],
    }
    c = classify(raw)
    assert c["company_class"] != "C8_bank" and c.get("playbook") != "BANK_PB"
    ok, why = guard_class("C8_bank", raw)
    assert ok is False and "银行" in why


def test_non_cycle_electronics_not_c1_by_gm_extreme():
    raw = {
        "code": "002189", "name": "中光学",
        "quote": {"price": 14.53, "market_cap": 37.95, "total_shares": 2.61, "pe_ttm": -24.1, "pb": 10.58},
        "profile": {"industry": "电子", "sectors": ["电子设备"]},
        "highlight": {"industry_l3": ["军工电子"], "concept_top": ["兵装重组概念"]},
        "finance": {"ttm": {"net_profit": -1.574, "revenue": 20.0},
                    "income": [{"period": "2026-09-30", "net_profit": -1.5, "net_profit_yoy": -10.0,
                                "revenue": 15.0, "gross_margin": 7.7},
                               {"period": "2026-06-30", "net_profit": -0.9, "net_profit_yoy": -5.0,
                                "revenue": 10.0, "gross_margin": 7.4},
                               {"period": "2026-03-31", "net_profit": -0.3, "net_profit_yoy": -2.0,
                                "revenue": 5.0, "gross_margin": -0.7},
                               {"period": "2025-12-31", "net_profit": 0.1, "net_profit_yoy": 0.0,
                                "revenue": 20.0, "gross_margin": 5.6}],
                    "balance": [{"debt_ratio": 40.0, "total_liabilities": 50.0, "parent_equity": 3.59}]},
        "segments": [], "forecast": [],
    }
    c = classify(raw)
    assert c["company_class"] != "C1_cycle_price"


def test_dividend_uses_latest_fiscal_year_not_trailing_window():
    raw = {
        "code": "000651", "name": "格力电器",
        "quote": {"price": 39.7, "market_cap": 2223.76, "total_shares": 55.9},
        "profile": {"industry": "家电"},
        "highlight": {"industry_l3": ["空调"]},
        "finance": {"ttm": {"net_profit": 248.0, "revenue": 1600.0},
                    "annual": [{"period": "2025-12-31", "net_profit": 248.0},
                               {"period": "2024-12-31", "net_profit": 300.0}],
                    "balance": [{"parent_equity": 1504.85, "total_liabilities": 2000.0, "debt_ratio": 55.0}]},
        "dividend": [
            {"date": "2025-12-31", "cash_div_per_10": 20.0, "ex_date": "2026-08-27"},
            {"date": "2025-09-30", "cash_div_per_10": 10.0, "ex_date": "2026-01-23"},
            {"date": "2026-09-30", "cash_div_per_10": 10.0, "ex_date": ""},
        ],
        "macro": {"yield_10y": 1.53}, "segments": [], "forecast": [],
    }
    p = build_profile(raw)
    # 2025 年度：年度 2.0 + 中期 1.0 = 3.0 元/股；不把 2026 中期 1.0 叠进去
    assert abs(p.derived["annual_dps"] - 3.0) < 0.01
    assert abs(p.derived["annual_dividend_total"] - 3.0 * 55.9) < 0.2
