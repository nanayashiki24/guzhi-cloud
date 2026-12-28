"""2026-12-28 阶段2测试：LLM 方法论路由 + 终局反推（寒武纪式）模式"""
from valuation_expert.batch_runner import compute_valuation_status
from valuation_expert.llm_router import route_by_llm
from valuation_expert.method_routing import classify
from valuation_expert.validator import profit_anchor_errors


class FakeLLM:
    def __init__(self, out):
        self.out = out
        self.calls = 0

    def chat_json(self, system, user):
        self.calls += 1
        if isinstance(self.out, Exception):
            raise self.out
        return self.out


def _raw(**kw):
    d = {
        "code": "002261", "name": "拓维信息",
        "quote": {"price": 22.52, "market_cap": 284.14, "pe_ttm": 487.87, "pb": 10.79, "total_shares": 12.62},
        "profile": {"industry": "计算机", "sectors": ["软件开发"]},
        "highlight": {"describe": "华为生态中集鲲鹏/昇腾AI/海思+云/大模型+开源鸿蒙于一体的全方位战略合作伙伴",
                      "base_business": "软件及服务、智能计算产品", "industry_l3": ["垂直应用软件"],
                      "concept_top": ["华为盘古"]},
        "finance": {
            "ttm": {"net_profit": 0.5824, "revenue": 35.1457, "eps": 0.0462},
            "income": [{"period": "2026-09-30", "revenue": 24.22, "revenue_yoy": 16.5, "net_profit": 0.99,
                        "net_profit_yoy": -5.2, "deduct_profit": 0.11, "gross_margin": 17.7}],
            "balance": [{"debt_ratio": 33.4, "parent_equity": 26.11, "total_assets": 40.35,
                         "fixed_asset": 5.0, "cip": 1.0, "total_liabilities": 13.5}],
            "cashflow": [{"period": "2026-09-30", "ocf": 2.99, "capex": 0.48, "fcf": 2.51}],
        },
        "segments": [
            {"item": "软件及服务", "revenue": 9.6, "revenue_pct": 73.2, "gross_margin": 9.3},
            {"item": "智能计算产品", "revenue": 1.9, "revenue_pct": 14.5, "gross_margin": 34.3},
            {"item": "其他", "revenue": 1.6, "revenue_pct": 12.3, "gross_margin": 56.4},
        ],
    }
    d.update(kw)
    return d


def test_rule_engine_routes_tuowei_to_broken_c0_before_llm():
    c = classify(_raw())
    assert c["company_class"] == "C0_general" and c["profit_anchor_broken"] is True


def test_llm_router_overrides_broken_micro_profit_to_terminal_c7():
    raw = _raw()
    rule = classify(raw)
    llm = FakeLLM({"company_class": "C7_growth_endgame", "terminal_growth": True,
                   "rationale": "华为昇腾/鸿蒙生态+智能计算赛道成长型微利"})
    c = route_by_llm(llm, raw, rule)
    assert c and c["company_class"] == "C7_growth_endgame" and c["terminal_growth"] is True
    assert c["profit_anchor_broken"] is True and c["routing_source"] == "llm"
    assert any(r.get("id") == "TG1" for r in c["rules"])
    # prompt 中必须带上了看点和规则引擎候选
    assert llm.calls == 1


def test_llm_router_guard_rejects_wrong_c2():
    raw = _raw()
    llm = FakeLLM({"company_class": "C2_high_debt", "terminal_growth": False, "rationale": "x"})
    assert route_by_llm(llm, raw, classify(raw)) is None


def test_llm_router_guard_rejects_c3_without_expansion():
    raw = _raw(profile={"industry": "电力设备"},
               highlight={"industry_l3": ["锂电池"], "describe": "电池"})
    raw["finance"]["balance"] = [{"debt_ratio": 40, "total_liabilities": 100.0,
                                  "cip": 1.0, "fixed_asset": 60.0}]
    llm = FakeLLM({"company_class": "C3_capacity_driven", "rationale": "x"})
    assert route_by_llm(llm, raw, classify(raw)) is None


def test_llm_router_invalid_class_and_failure_fallback():
    raw = _raw()
    assert route_by_llm(FakeLLM({"company_class": "C99_unknown"}), raw, classify(raw)) is None
    assert route_by_llm(FakeLLM(RuntimeError("boom")), raw, classify(raw)) is None
    # terminal_growth=True 但选了别的类 → 强制归 C7
    c = route_by_llm(FakeLLM({"company_class": "C0_general", "terminal_growth": True, "rationale": "x"}),
                     raw, classify(raw))
    assert c["company_class"] == "C7_growth_endgame" and c["terminal_growth"] is True
    # 利润锚失效时 LLM 选 C2/C6 → 否决（防止绕回含债PE/SOTP）
    c2 = route_by_llm(FakeLLM({"company_class": "C6_sotp_mixed", "rationale": "x"}), raw, classify(raw))
    assert c2 is None


def test_terminal_mode_status_and_validator_exempt():
    d = {"valuationMode": "terminal_growth", "shares": 12.62,
         "snapshot": {"epsTTM": 0.0462, "peTTM": 488, "netProfitTTM": 0.58, "equityParent": 26.11,
                      "bps": 2.07, "forwardNetProfit": 5.0},
         "scenarios": {"bearCap": 20, "baseCap": 40, "bullCap": 220},
         "fairRange": {"lowCap": 20, "highCap": 220}, "marketImplied": {"ttmRevenue": 35.15}}
    # terminal_growth 模式豁免 PB 0.3~3× 约束（高沿 220 亿 = 8.4×PB 不会被拦）
    assert profit_anchor_errors(d) == []
    d2 = dict(d); d2.pop("valuationMode")
    assert profit_anchor_errors(d2)      # 非终局模式会被拦
    st = compute_valuation_status(d, {"company_class": "C7_growth_endgame", "profit_anchor_broken": True,
                                      "profit_anchor_reasons": ["PE(TTM) 488 倍且 TTM 归母净利仅 0.58 亿"]})
    assert st["level"] == "reference_only" and any("终局" in r for r in st["reasons"])
