import datetime as dt

from valuation_expert.method_routing import classify


def _base(industry="测试", price=10.0, pe=10.0, debt=20.0, yoy=5.0):
    return {
        "name": "测试股份",
        "quote": {"price": price, "pe_ttm": pe, "pb": 1.0, "market_cap": 100, "total_shares": 10},
        "profile": {"industry": industry, "main_business": "测试"},
        "finance": {
            "income": [
                {"period": "2025-12-31", "net_profit": 1.0, "net_profit_yoy": yoy,
                 "revenue": 10.0, "gross_margin": 20.0},
                {"period": "2024-12-31", "net_profit": 0.9, "net_profit_yoy": 5.0,
                 "revenue": 9.0, "gross_margin": 20.0},
            ],
            "balance": [{"debt_ratio": debt}],
        },
        "segments": [], "dividend": [], "forecast": [],
    }


def test_c8_bank():
    d = _base(industry="银行", pe=5, debt=92)
    assert classify(d)["company_class"] == "C8_bank"


def test_c2_high_debt():
    d = _base(industry="建筑装饰", pe=10, debt=85)
    assert classify(d)["company_class"] == "C2_high_debt"


def test_c1_cycle_industry():
    d = _base(industry="有色金属", pe=12, debt=40)
    assert classify(d)["company_class"] == "C1_cycle_price"


def test_c3_capacity_pcb():
    d = _base(industry="PCB", pe=30, debt=40)
    # 2026-12-28：C3 需产能扩张证据（在建工程/固定资产≥20%）
    d["finance"]["balance"] = [{"debt_ratio": 40, "cip": 20.0, "fixed_asset": 50.0}]
    assert classify(d)["company_class"] == "C3_capacity_driven"
    # 没有产能扩张证据 → 不判 C3
    d2 = _base(industry="PCB", pe=30, debt=40)
    assert classify(d2)["company_class"] != "C3_capacity_driven"


def test_c7_growth_endgame():
    d = _base(industry="软件服务", pe=60, debt=20, yoy=60)
    d["finance"]["income"] = [
        {"period": "2025-12-31", "net_profit": 2.0, "net_profit_yoy": 100,
         "revenue": 10, "gross_margin": 50},
        {"period": "2024-12-31", "net_profit": 1.0, "net_profit_yoy": 50,
         "revenue": 5, "gross_margin": 50},
    ]
    assert classify(d)["company_class"] == "C7_growth_endgame"


def test_c7_growth_not_misrouted_as_c1_by_gross_margin_range():
    """宇树科技类新股：收入利润高增+高PE，毛利率因产品结构处于区间低端，不应判 C1。"""
    d = _base(industry="机械设备", pe=500, debt=12, yoy=191)
    d["finance"]["income"] = [
        {"period": "2026-09-30", "net_profit": 3.87, "net_profit_yoy": 271,
         "revenue": 18.17, "gross_margin": 54.0},
        {"period": "2026-06-30", "net_profit": 2.74, "net_profit_yoy": 956,
         "revenue": 11.52, "gross_margin": 56.0},
        {"period": "2026-03-31", "net_profit": 0.50, "net_profit_yoy": -48,
         "revenue": 4.23, "gross_margin": 58.4},
        {"period": "2025-12-31", "net_profit": 2.78, "net_profit_yoy": 191,
         "revenue": 16.99, "gross_margin": 60.4},
        {"period": "2024-12-31", "net_profit": 0.95, "net_profit_yoy": 956,
         "revenue": 3.93, "gross_margin": 57.2},
        {"period": "2023-12-31", "net_profit": -0.11, "net_profit_yoy": 50,
         "revenue": 1.59, "gross_margin": 44.8},
    ]
    c = classify(d)
    assert c["company_class"] == "C7_growth_endgame"


def test_c1_gross_margin_high_extreme_without_growth():
    d = _base(industry="纺织制造", pe=15, debt=30, yoy=5)
    d["finance"]["income"] = [
        {"period": "2025-12-31", "net_profit": 1.0, "net_profit_yoy": 5,
         "revenue": 10, "gross_margin": 25.0},
        {"period": "2024-12-31", "net_profit": 0.9, "net_profit_yoy": 5,
         "revenue": 9, "gross_margin": 18.0},
        {"period": "2023-12-31", "net_profit": 0.8, "net_profit_yoy": 5,
         "revenue": 8, "gross_margin": 12.0},
        {"period": "2022-12-31", "net_profit": 0.7, "net_profit_yoy": 5,
         "revenue": 7, "gross_margin": 10.0},
    ]
    assert classify(d)["company_class"] == "C1_cycle_price"


def test_c4_dividend_stable():
    d = _base(industry="食品饮料", pe=15, debt=20, yoy=5)
    ex = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    d["dividend"] = [{"ex_date": ex, "cash_div_per_10": 4.0}]
    d["finance"]["income"] = [
        {"period": "2025-12-31", "net_profit": 1.0, "net_profit_yoy": 5,
         "revenue": 10, "gross_margin": 30},
        {"period": "2024-12-31", "net_profit": 1.0, "net_profit_yoy": 4,
         "revenue": 10, "gross_margin": 30},
        {"period": "2023-12-31", "net_profit": 1.0, "net_profit_yoy": -3,
         "revenue": 10, "gross_margin": 30},
    ]
    assert classify(d)["company_class"] == "C4_dividend_stable"


def test_c5_forecast_event():
    d = _base(industry="建筑装饰", pe=10, debt=30)
    d["forecast"] = [{"content": "公司中标重大项目"}]
    assert classify(d)["company_class"] == "C5_event_catalyst"


def test_c6_sotp_mixed():
    d = _base(industry="综合", pe=10, debt=30)
    d["segments"] = [
        {"revenue_pct": 30, "gross_margin": 10},
        {"revenue_pct": 30, "gross_margin": 20},
        {"revenue_pct": 30, "gross_margin": 50},
    ]
    assert classify(d)["company_class"] == "C6_sotp_mixed"


def test_c0_general_consumer():
    d = _base(industry="食品饮料", pe=25, debt=20)
    d["finance"]["income"][0]["gross_margin"] = 90
    assert classify(d)["company_class"] == "C0_general"
