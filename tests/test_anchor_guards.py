"""2026-12-28 全量体检后的锚护栏测试：利润锚失效路由、成长/周期/高负债上限、一致性与说明要求"""
from valuation_expert.anchors import compute_cycle_pb_anchors, compute_growth_anchors
from valuation_expert.batch_runner import ValuationEngine
from valuation_expert.method_routing import classify, profit_anchor_status
from valuation_expert.validator import (c2_profit_floor_errors, c7_growth_cap_errors,
                                        forward_profit_errors, profit_anchor_errors)


def _raw(pe=30.0, np_ttm=5.0, eps=0.5, revenue=20.0, debt=30.0, industry="软件开发", yoy=5.0):
    return {
        "name": "测试股份",
        "quote": {"price": 10.0, "pe_ttm": pe, "pb": 1.0, "market_cap": 100, "total_shares": 10},
        "profile": {"industry": industry, "main_business": "测试"},
        "finance": {
            "ttm": {"net_profit": np_ttm, "revenue": revenue, "eps": eps},
            "income": [
                {"period": "2025-12-31", "net_profit": np_ttm, "net_profit_yoy": yoy,
                 "revenue": revenue, "gross_margin": 20.0},
                {"period": "2024-12-31", "net_profit": np_ttm, "net_profit_yoy": 5.0,
                 "revenue": revenue, "gross_margin": 20.0},
            ],
            "balance": [{"debt_ratio": debt, "total_liabilities": 100.0}],
        },
        "segments": [], "dividend": [], "forecast": [],
    }


THREE_SEGS = [
    {"revenue_pct": 60, "gross_margin": 9.0},
    {"revenue_pct": 20, "gross_margin": 35.0},
    {"revenue_pct": 20, "gross_margin": 56.0},
]


def test_profit_anchor_status_conditions():
    assert profit_anchor_status(_raw(np_ttm=-1.0))["broken"]
    assert profit_anchor_status(_raw(eps=0.001))["broken"]                 # 北纬科技 0.0058 亿
    assert profit_anchor_status(_raw(pe=6000, np_ttm=0.0058, eps=0.001))["broken"]
    assert profit_anchor_status(_raw(np_ttm=0.5, eps=0.05, revenue=100))["broken"]   # 净利率 0.5%
    assert profit_anchor_status(_raw(pe=500, np_ttm=0.5, eps=0.05))["broken"]       # PE>200 且净利<1亿
    # 宇树科技/寒武纪类：利润已上亿、PE 数百倍 → 仍走 C7，不判失效
    ok = profit_anchor_status(_raw(pe=500, np_ttm=3.87, eps=0.9, revenue=18.17))
    assert ok["broken"] is False and ok["reasons"] == []
    assert profit_anchor_status(_raw())["broken"] is False


def test_classify_disables_profit_anchors_when_broken():
    raw = _raw(pe=6000, np_ttm=0.0058, eps=0.001, revenue=3.84)
    raw["segments"] = THREE_SEGS
    c = classify(raw)
    assert c["company_class"] == "C0_general"
    assert c["profit_anchor_broken"] is True
    assert "利润锚失效" in c["class_name"]
    assert any(r.get("id") == "PA1_1" for r in c["rules"])
    # 同结构但盈利正常 → 仍走 C6 SOTP
    healthy = _raw(pe=30, np_ttm=2.0, eps=0.2, revenue=20)
    healthy["segments"] = THREE_SEGS
    assert classify(healthy)["company_class"] == "C6_sotp_mixed"


def test_classify_c2_requires_interest_bearing_debt():
    raw = _raw(pe=10, np_ttm=5.0, eps=0.5, debt=85, industry="建筑装饰")
    # 经营负债为主（有息负债 10/总负债 100 = 10%）：不判 C2（厦门国贸类）
    raw["finance"]["balance"] = [{"debt_ratio": 85, "total_liabilities": 100.0,
                                  "short_loan": 5.0, "long_loan": 5.0}]
    assert classify(raw)["company_class"] == "C0_general"
    # 有息负债为主（80%）：正常判 C2
    raw2 = _raw(pe=10, np_ttm=5.0, eps=0.5, debt=85, industry="建筑装饰")
    raw2["finance"]["balance"] = [{"debt_ratio": 85, "total_liabilities": 100.0,
                                   "short_loan": 40.0, "long_loan": 40.0, "bond_payable": 5.0}]
    assert classify(raw2)["company_class"] == "C2_high_debt"


def test_growth_anchor_pe_caps():
    raw = {
        "finance": {
            "ttm": {"net_profit": 9.9278, "revenue": 60.0},
            "income": [{"period": "2026-09-30", "revenue": 40.0, "revenue_yoy": 80.0}],
            "annual": [{"period": "2025-12-31", "revenue": 35.0, "net_profit": 8.0}],
            "cashflow": [{"fcf": 1.0}],
        },
        "quote": {"total_shares": 10.0, "price": 33.05, "market_cap": 464.0},
    }
    a = compute_growth_anchors(raw)
    assert a["scenario"]["bear"]["pe"] <= 20 and a["scenario"]["base"]["pe"] <= 30
    assert a["scenario"]["bull"]["pe"] <= 40
    assert a["bullCap"] <= a["baseCap"] * 1.5 + 0.01
    assert a["bullCap"] <= a["scenario"]["base"]["net_profit"] * 40.0 + 0.01
    assert a["bearCap"] < a["baseCap"] < a["bullCap"]


def test_cycle_anchor_loss_floor():
    vh = {"pb_mrq": {"median": 2.6, "p90": 4.0, "min": 1.0}, "period_start": "2018", "period_end": "2026"}
    raw = {
        "valuation_history": vh,
        "finance": {"balance": [{"parent_equity": 100.0}],
                    "annual": [{"net_profit": 5.0}, {"net_profit": 3.0}],
                    "ttm": {"net_profit": -7.0}},
        "quote": {"total_shares": 10.0},
    }
    a = compute_cycle_pb_anchors(raw)
    assert a["loss_floor"] is True and a["pb"]["base"] <= 1.0 and a["pb"]["bear"] <= a["pb"]["base"]
    assert a["bullCap"] <= a["baseCap"] * 1.5 + 0.01
    # 盈利时不受该规则影响：base PB 仍为历史中位附近
    r2 = dict(raw); r2["finance"] = dict(raw["finance"]); r2["finance"]["ttm"] = {"net_profit": 4.0}
    b = compute_cycle_pb_anchors(r2)
    assert b["loss_floor"] is False and b["pb"]["base"] > 1.5


def _obj(eps=0.1, pe=30, np_ttm=1.0, eq=10.0, base=10.0, bull=15.0, fwd=1.0,
         highcap=None, lowcap=None, gaps=None):
    return {
        "shares": 10.0,
        "snapshot": {"epsTTM": eps, "peTTM": pe, "netProfitTTM": np_ttm,
                     "equityParent": eq, "forwardNetProfit": fwd, "bps": eq / 10.0},
        "scenarios": {"bearCap": (lowcap if lowcap is not None else base * 0.6),
                      "baseCap": base, "bullCap": bull},
        "fairRange": {"lowCap": (lowcap if lowcap is not None else base * 0.6),
                      "highCap": (highcap if highcap is not None else bull)},
        "marketImplied": {"ttmRevenue": 20.0},
        "gaps": gaps or [],
    }


def test_profit_anchor_errors_bounds():
    # 北纬科技式：微利 + 上沿 0.9 亿 = 0.07×归母净资产 → 报错
    e = profit_anchor_errors(_obj(eps=0.001, pe=6000, np_ttm=0.0058, eq=12.3, base=0.39, bull=0.9))
    assert any("0.3×归母净资产" in x for x in e)
    # 上沿为 2×归母净资产 → 通过
    assert profit_anchor_errors(_obj(eps=0.001, pe=6000, np_ttm=0.0058, eq=12.3, base=15.0, bull=24.6)) == []
    # 上沿超 3×归母净资产 → 报错
    e2 = profit_anchor_errors(_obj(eps=-0.5, pe=-10, np_ttm=-1.0, eq=10.0, base=25.0, bull=40.0))
    assert any("3×归母净资产" in x for x in e2)
    # 正常盈利公司不受影响
    assert profit_anchor_errors(_obj(eps=0.5, pe=30, np_ttm=5.0, eq=50.0, base=100.0, bull=150.0)) == []


def test_c2_profit_floor_errors():
    # 海峡创新式：baseCap 1.2 亿 vs TTM 净利 1.13 亿（1.1×）
    e = c2_profit_floor_errors(_obj(eps=0.17, pe=52, np_ttm=1.13, eq=2.34, base=1.2, bull=4.7))
    assert any("3×TTM归母净利" in x for x in e)
    # 厦门国贸式：上沿 75 亿 vs 归母净资产 337 亿（0.22×PB）
    e2 = c2_profit_floor_errors(_obj(eps=0.2, pe=26, np_ttm=4.4, eq=337.0, base=50.9, bull=74.96))
    assert any("0.5×归母净资产" in x for x in e2)
    # 中国中铁式：base 1000 亿 vs 净利 178 亿（5.6×），bull 1350 亿 vs eq 3721 亿（0.36×）→ 触 PB 下沿
    assert c2_profit_floor_errors(_obj(eps=0.73, pe=6, np_ttm=178.0, eq=3721.0, base=1000.0, bull=1350.0))
    # 正常：PE 10×、0.8×PB → 通过
    assert c2_profit_floor_errors(_obj(eps=1.0, pe=10, np_ttm=10.0, eq=100.0, base=100.0, bull=140.0)) == []


def test_c7_growth_cap_errors():
    e = c7_growth_cap_errors(_obj(base=1008.9, bull=2562.0, fwd=14.07, np_ttm=9.93, pe=46.8))
    assert any("1.5×baseCap" in x for x in e) and any("30×" in x for x in e) and any("40×" in x for x in e)
    assert c7_growth_cap_errors(_obj(base=421.8, bull=562.4, fwd=14.07, np_ttm=9.93, pe=46.8)) == []


def test_forward_profit_needs_normalization_note():
    obj = _obj(eps=0.04, pe=947, np_ttm=0.62, eq=464.0, base=880.0, bull=1430.0, fwd=45.0)
    obj["snapshot"]["forwardNetProfit"] = 45.0
    e = forward_profit_errors(obj)
    assert e and "正常化" in e[0]
    obj2 = dict(obj); obj2["gaps"] = [{"item": "利润正常化依据：以 2023-2024 正常化盈利 45 亿为基础（TTM 受一次性因素影响）"}]
    assert forward_profit_errors(obj2) == []
    # 偏离 2 倍以内不要求说明
    assert forward_profit_errors(_obj(fwd=1.5, np_ttm=1.0)) == []


def test_prevalidate_aligns_small_fairrange_drift():
    """端点一律以 caps/股本 为准（原实现只在偏差>5% 才改，留下 2~5% 漂移）"""
    eng = object.__new__(ValuationEngine)
    data = {
        "shares": 10.0,
        "fairRange": {"low": 6.2, "high": 25.6, "lowCap": 60.0, "highCap": 250.0,
                      "text": "6.2 ~ 25.6 元", "capText": "对应市值 60 ~ 250 亿元"},
        "scenarios": {
            "main": [
                {"name": "A", "bear": 40, "base": 90, "bull": 150},
                {"name": "B", "bear": 20, "base": 50, "bull": 100},
                {"name": "加总", "bear": 60, "base": 140, "bull": 250, "total": True},
            ],
            "bearCap": 60, "baseCap": 140, "bullCap": 250,
        },
    }
    notes = eng._prevalidate_fix(data, "600000")
    fr = data["fairRange"]
    assert fr["low"] == 6.0 and fr["high"] == 25.0
    assert any("端点对齐" in n for n in notes)


def test_cycle_loss_normalized_profit_anchor():
    """2026-12-29 作者案例（牧原）：TTM 亏损但有近年正盈利 → 中周期正常化盈利锚，不再只给 1×PB 清算价。"""
    vh = {"pb_mrq": {"median": 5.01, "p90": 11.34, "min": 2.17}, "period_start": "2018", "period_end": "2026"}
    raw = {
        "valuation_history": vh,
        "finance": {
            "balance": [{"parent_equity": 775.18}],
            "ttm": {"net_profit": -86.11},
            "annual": [{"net_profit": x} for x in (154.87, 178.81, -42.63, 132.66, 69.04, 274.51)],
        },
        "quote": {"total_shares": 57.73},
    }
    a = compute_cycle_pb_anchors(raw)
    assert a["loss_floor"] is True and a.get("profit_anchor")
    pa = a["profit_anchor"]
    assert abs(pa["normalized_net_profit"] - 155.45) < 0.1
    # 2027-01-01：PB 锚保持纯 PB 破净口径（base ≤ 1.0×净资产），正常化盈利锚独立返回，不再互相覆盖
    assert a["pb"]["base"] <= 1.0
    assert abs(a["baseCap"] - a["pb"]["base"] * 775.18) < 0.5
    assert abs(pa["baseCap"] - pa["normalized_net_profit"] * 10.0) < 0.1 and pa["baseCap"] > a["baseCap"]
    assert abs(a["fairMid"] - a["baseCap"] / 57.73) < 0.05
    # Recipe 层（CYCLE_PB）：两锚逐档取高，且诚实注明
    from valuation_expert.recipes import build_recipe
    from valuation_expert.data_profile import build_profile
    prof = build_profile({"code": "002714", "name": "牧原股份", "finance": raw["finance"],
                          "quote": {"price": 40.0, "total_shares": 57.73, "market_cap": 2309.2},
                          "valuation_history": vh})
    raw_full = dict(raw, code="002714", name="牧原股份", quote={"price": 40.0, "total_shares": 57.73, "market_cap": 2309.2})
    rec = build_recipe(prof, "CYCLE_PB", raw_data=raw_full, classification={"company_class": "C1_cycle_price"})
    assert rec.status == "reference_only" and not rec.actionable_buy
    assert abs(rec.scenario_caps["baseCap"] - max(a["baseCap"], pa["baseCap"])) < 0.01
    assert "逐档取高" in rec.scenario_caps["anchor_note"] and "逐档取高" in rec.primary_lens.label
    # PB 透镜仍是纯 PB 口径
    pb_lens = next(l for l in rec.lenses if l.id == "cycle_pb")
    assert abs(pb_lens.caps["baseCap"] - a["baseCap"]) < 0.01
    # 无正盈利年份（新五丰类）仍回退 PB 破净锚
    raw2 = {"valuation_history": vh, "finance": {"balance": [{"parent_equity": 8.36}],
            "ttm": {"net_profit": -21.68}, "annual": [{"net_profit": x} for x in (-8.76, 0.39, -12.03, -0.78, 2.83, 0.63, 1.97)]},
            "quote": {"total_shares": 12.5}}
    b = compute_cycle_pb_anchors(raw2)
    assert b["loss_floor"] is True and not b.get("profit_anchor") and b["pb"]["base"] <= 1.0
