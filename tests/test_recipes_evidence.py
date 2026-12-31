"""2026-12-29 重构：Recipe 确定性锚 + Evidence 计划/抽取 + guard 回归测试"""
from valuation_expert.data_profile import build_profile
from valuation_expert.evidence import build_evidence_plan, extract_evidence, render_evidence_context, EvidenceBundle
from valuation_expert.method_routing import guard_class, classify
from valuation_expert.recipes import build_recipe


def _yili_raw():
    return {
        "code": "600887", "name": "伊利股份",
        "quote": {"price": 34.0, "market_cap": 2149.0, "total_shares": 63.2, "pe_ttm": 21.6, "pb": 3.8,
                  "dividend_yield": 3.88},
        "profile": {"industry": "食品饮料"},
        "highlight": {"industry_l3": ["乳品"], "concept_top": ["超级品牌"]},
        "finance": {
            "ttm": {"net_profit": 99.4, "revenue": 1200.0},
            "annual": [{"period": "2025-12-31", "net_profit": 115.0, "net_profit_yoy": -15.0},
                       {"period": "2024-12-31", "net_profit": 84.0, "net_profit_yoy": -20.0},
                       {"period": "2023-12-31", "net_profit": 104.0, "net_profit_yoy": 10.0}],
            "balance": [{"parent_equity": 568.0, "debt_ratio": 61.0, "total_liabilities": 965.0,
                         "contract_liab": 100.0, "monetary_funds": 170.0, "short_loan": 598.0}],
        },
        "macro": {"yield_10y": 1.55},
        "dividend": [{"ex_date": "2026-06-01", "cash_div_per_10": 12.0}],
        "segments": [], "forecast": [],
        "valuation_history": {"pb_mrq": {"median": 3.0, "p90": 5.0, "min": 2.0}},
    }


def _muyuan_raw():
    return {
        "code": "002714", "name": "牧原股份",
        "quote": {"price": 41.0, "market_cap": 2360.0, "total_shares": 57.73},
        "profile": {"industry": "农林牧渔"},
        "highlight": {"industry_l3": ["生猪养殖"]},
        "finance": {
            "ttm": {"net_profit": -86.0, "revenue": 1245.0},
            "annual": [{"net_profit": x} for x in (154.87, 178.81, -42.63, 132.66, 69.04)],
            "balance": [{"parent_equity": 775.18, "debt_ratio": 55.0,
                         "short_loan": 499.5, "long_loan": 36.3, "bond_payable": 19.9,
                         "lease_liab": 19.6, "current_liab_1y": 207.5, "total_liabilities": 982.0}],
        },
        "valuation_history": {"pb_mrq": {"median": 5.01, "p90": 11.34, "min": 2.17}},
        "segments": [], "dividend": [], "forecast": [],
    }


def test_guard_c2_developer_and_exclusions():
    # 伊利：消费品牌不按 C2（即使有息占比高）
    ok, why = guard_class("C2_high_debt", _yili_raw())
    assert ok is False and "消费品牌" in why
    # 万科类地产：合同负债大，扣除后负债口径仍允许 C2
    raw = {"code": "000002", "name": "万科A", "quote": {"price": 8, "market_cap": 800, "pe_ttm": 20},
           "profile": {"industry": "房地产"}, "highlight": {},
           "finance": {"balance": [{"debt_ratio": 75, "total_liabilities": 1200.0, "contract_liab": 600.0,
                                    "short_loan": 200.0, "long_loan": 100.0}],
                       "ttm": {"net_profit": 50.0}, "income": [{"net_profit": 50.0, "net_profit_yoy": -20.0}]},
           "segments": [], "forecast": []}
    ok2, _ = guard_class("C2_high_debt", raw)
    assert ok2 is True


def test_recipe_dividend_bond_synthetic():
    raw = _yili_raw()
    profile = build_profile(raw)
    rec = build_recipe(profile, "DIVIDEND_BOND", raw_data=raw, classification={"company_class": "C4_dividend_stable"})
    caps = rec.scenario_caps
    assert caps and caps["bearCap"] < caps["baseCap"] < caps["bullCap"]
    assert caps["bond_cap"] > caps["baseCap"]  # 低利率下类债锚极高，用利润PE上限约束base
    assert rec.buy_discount == 0.7 and any("分红" in s for s in rec.formula_steps)


def test_recipe_cycle_profit_synthetic():
    raw = _muyuan_raw()
    profile = build_profile(raw)
    rec = build_recipe(profile, "CYCLE_PROFIT", raw_data=raw, classification={"company_class": "C1_cycle_price"})
    assert rec.status == "reference_only"
    assert rec.scenario_caps and rec.scenario_caps["bearCap"] < rec.scenario_caps["baseCap"] < rec.scenario_caps["bullCap"]
    assert any("正常化" in s for s in rec.formula_steps)


def test_evidence_plan_extract_render():
    raw = {"code": "603629", "name": "利通电子", "profile": {"industry": "电子"},
           "highlight": {"base_business": "算力及相关服务", "industry_l3": ["IT服务"]},
           "finance": {"annual": [], "balance": [{}]}}
    profile = build_profile(raw)
    plan = build_evidence_plan(profile, classification={"company_class": "C3_capacity_driven"})
    assert plan.playbook_id == "CAPACITY_UNIT"
    assert any(q.field == "op.unit_profit" for q in plan.questions)
    txt = ("[op.capacity] 38,000 万P | 2026半年报 | 事实\n"
           "[op.unit_profit] 3.34 万元/P/年 | 推算：6.34亿÷38000P×2 | 公司半年报 | 推算/代理\n"
           "[op.orders] 未查到")
    items, unanswered = extract_evidence(txt, plan)
    fields = {it.field: it for it in items}
    assert "op.capacity" in fields and fields["op.capacity"].value == 38000
    assert fields["op.unit_profit"].quality == "derived" and "推算" in fields["op.unit_profit"].formula
    assert "op.orders" in unanswered
    bundle = EvidenceBundle(plan=plan, items=items, unanswered=unanswered, cleaned_text=txt)
    rendered = render_evidence_context(bundle)
    assert "结构化证据" in rendered and "op.unit_profit" in rendered and "CAPACITY_UNIT" in rendered
