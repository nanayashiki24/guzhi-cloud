"""2026-12-29 作者案例测试后的路由修正回归测试（伊利/利通电子/寒武纪）"""
from valuation_expert.llm_router import route_by_llm
from valuation_expert.method_routing import classify


class FakeLLM:
    def __init__(self, out):
        self.out = out
        self.calls = 0

    def chat_json(self, system, user):
        self.calls += 1
        return self.out


def _yili_raw():
    return {
        "code": "600887", "name": "伊利股份",
        "quote": {"price": 34.0, "pe_ttm": 21.6, "pb": 3.8, "market_cap": 2149.0, "total_shares": 63.2,
                  "dividend_yield": 3.88},
        "profile": {"industry": "食品饮料", "sectors": ["食品加工"]},
        "highlight": {"industry_l3": ["乳品"], "concept_top": ["超级品牌"],
                      "describe": "雪糕、冰淇淋、超高温灭菌奶连续多年产销量居全国第一"},
        "finance": {
            "ttm": {"net_profit": 99.4, "revenue": 1200.0, "eps": 1.57},
            "income": [
                {"period": "2025-12-31", "net_profit": 115.65, "net_profit_yoy": -15.6, "revenue": 1200.0},
                {"period": "2024-12-31", "net_profit": 84.53, "net_profit_yoy": -20.0, "revenue": 1150.0},
                {"period": "2026-09-30", "net_profit": 88.04, "net_profit_yoy": -15.56, "revenue": 938.1},
            ],
            "balance": [{"debt_ratio": 61.45, "total_liabilities": 965.1, "short_loan": 598.77,
                         "long_loan": 6.08, "lease_liab": 2.79, "current_liab_1y": 1.81,
                         "parent_equity": 568.4}],
        },
        "segments": [
            {"item": "液体乳", "revenue": 360.0, "revenue_pct": 56.0, "gross_margin": 35.0},
            {"item": "奶粉", "revenue": 165.0, "revenue_pct": 26.0, "gross_margin": 40.0},
            {"item": "冷饮", "revenue": 90.0, "revenue_pct": 14.0, "gross_margin": 25.0},
        ],
        "dividend": [],
    }


def _litong_raw():
    return {
        "code": "603629", "name": "利通电子",
        "quote": {"price": 46.0, "pe_ttm": 16.2, "pb": 6.1, "market_cap": 169.5, "total_shares": 3.667},
        "profile": {"industry": "电子", "sectors": ["元件"]},
        "highlight": {"industry_l3": ["IT服务"], "concept_top": ["英伟达概念"],
                      "describe": "国内较早涉足算力领域、并较早实现收入与利润的企业之一"},
        "finance": {
            "ttm": {"net_profit": 10.47, "revenue": 40.7, "eps": 2.85},
            "income": [
                {"period": "2026-09-30", "net_profit": 9.71, "net_profit_yoy": 349.4,
                 "revenue": 32.28, "gross_margin": 46.7},
                {"period": "2026-03-31", "net_profit": 2.71, "net_profit_yoy": 821.1, "revenue": 9.97},
            ],
            "balance": [
                {"debt_ratio": 67.2, "total_liabilities": 58.59, "short_loan": 9.79, "long_loan": 3.52,
                 "bond_payable": 1.99, "lease_liab": 2.95, "current_liab_1y": 9.89,
                 "cip": 12.0, "fixed_asset": 10.0, "parent_equity": 28.5},
                {"debt_ratio": 60.0, "total_liabilities": 40.0, "cip": 5.0, "fixed_asset": 10.0},
            ],
            "cashflow": [{"period": "2026-09-30", "capex": 5.0}, {"period": "2025-09-30", "capex": 2.0}],
        },
        "segments": [
            {"item": "算力及相关服务", "revenue": 12.74, "revenue_pct": 60.6, "gross_margin": 68.2},
            {"item": "精密金属结构件", "revenue": 7.16, "revenue_pct": 34.1, "gross_margin": 12.6},
            {"item": "其他", "revenue": 1.11, "revenue_pct": 5.3, "gross_margin": 20.0},
        ],
        "dividend": [],
    }


def test_c2_does_not_hijack_consumer_brand_or_fast_growth():
    # 伊利：消费品牌 + 股息率 3.9% + 利润小幅波动 → C4 分红稳定型（不再被 C2 含债PE 劫持）
    c1 = classify(_yili_raw())
    assert c1["company_class"] == "C4_dividend_stable"
    # 利通电子：净利 +349% 的算力/产能成长 → C3 产能驱动（不再被 C2 含债PE 劫持）
    c2 = classify(_litong_raw())
    assert c2["company_class"] == "C3_capacity_driven"


def test_llm_router_accepts_non_broken_high_pe_strategic_terminal():
    raw = {
        "code": "688256", "name": "寒武纪",
        "quote": {"price": 853.0, "market_cap": 5364.0, "pe_ttm": 130.0, "pb": 35.0, "total_shares": 6.29},
        "profile": {"industry": "电子", "sectors": ["半导体"]},
        "highlight": {"industry_l3": ["数字芯片设计"], "concept_top": ["先进封装"],
                      "describe": "科创板AI芯片第一股，全球少数全面掌握通用性智能芯片及基础系统软件核心技术的企业"},
        "finance": {
            "ttm": {"net_profit": 41.69, "revenue": 114.16, "eps": 6.63},
            "income": [{"period": "2026-09-30", "revenue": 95.26, "revenue_yoy": 106.8,
                        "net_profit": 37.15, "net_profit_yoy": 131.5, "gross_margin": 56.5}],
            "balance": [{"debt_ratio": 32.4, "total_liabilities": 72.4, "parent_equity": 151.2}],
            "cashflow": [{"period": "2026-09-30", "ocf": 2.28, "capex": 7.88}],
        },
        "segments": [], "dividend": [],
    }
    rule = classify(raw)
    assert rule["company_class"] == "C7_growth_endgame"
    llm = FakeLLM({"company_class": "C7_growth_endgame", "terminal_growth": True,
                   "rationale": "AI芯片稀缺赛道，PE 130 倍高增长，按寒武纪式终局情景"})
    c = route_by_llm(llm, raw, rule)
    assert c and c["company_class"] == "C7_growth_endgame" and c["terminal_growth"] is True
    assert any(r.get("id") == "TG1" for r in c["rules"])
