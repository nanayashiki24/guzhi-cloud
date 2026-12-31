# -*- coding: utf-8 -*-
"""Case-First 端到端回归：案例方法族选择、证据数值进 Recipe、caps 权威与边界。"""
from valuation_expert.data_profile import build_profile
from valuation_expert.evidence import EvidenceBundle, EvidenceItem, SearchPlan
from valuation_expert.method_routing import classify
from valuation_expert.playbooks import reselect_after_evidence, select_playbook
from valuation_expert.recipes import build_recipe


def _raw(code="000001", name="测试", industry="电子", price=10.0, mcap=100.0, shares=10.0,
         np_ttm=5.0, rev=50.0, equity=50.0, debt_ratio=40.0, total_liab=40.0,
         income=None, balance=None, annual=None, dividend=None, segments=None,
         forecast=None, desc="", l3=None, concepts=None, ttm=None, cashflow=None,
         highlight=None, **extra):
    raw = {
        "code": code, "name": name,
        "quote": {"price": price, "market_cap": mcap, "total_shares": shares, "pe_ttm": mcap / np_ttm if np_ttm else None,
                  "pb": mcap / equity if equity else None},
        "profile": {"industry": industry, "sectors": []},
        "highlight": {"describe": desc, "industry_l3": l3 or [], "concept_top": concepts or []},
        "finance": {
            "ttm": ttm or {"net_profit": np_ttm, "revenue": rev},
            "income": income or [{"period": "2025-12-31", "net_profit": np_ttm, "net_profit_yoy": 10.0,
                                  "revenue": rev, "gross_margin": 30.0}],
            "balance": balance or [{"debt_ratio": debt_ratio, "total_liabilities": total_liab,
                                    "parent_equity": equity}],
            "annual": annual or [{"period": "2025-12-31", "net_profit": np_ttm},
                                 {"period": "2024-12-31", "net_profit": np_ttm * 0.9}],
        },
        "dividend": dividend or [], "segments": segments or [], "forecast": forecast or [],
        "valuation_history": {"pb_mrq": {"median": 2.0, "p10": 1.5, "p90": 3.0}},
        "macro": {"yield_10y": 2.0},
    }
    if cashflow is not None:
        raw["finance"]["cashflow"] = cashflow
    if highlight is not None:
        raw["highlight"] = highlight
    raw.update(extra)
    return raw


def _ev(items):
    plan = SearchPlan(playbook_id="X", class_id="C0_general", terminal_growth=False, base_gaps=[], questions=[])
    out = []
    for i, x in enumerate(items, 1):
        out.append(EvidenceItem(field=x["field"], label=x["field"], value=x["value"], unit=x.get("unit", ""),
                                unit_canonical=x.get("unit", ""), value_num=float(x["value"]),
                                quality=x.get("quality", "official"), source_title=x.get("source", "公司公告"),
                                period=x.get("period", "2025"), evidence_id=f"E{i}"))
    return EvidenceBundle(plan=plan, items=out)


def test_contract_mfg_beats_c2_and_caps_10_15pe():
    raw = _raw(code="002475", name="立讯精密", industry="电子", price=40.0, mcap=2000.0, shares=50.0,
               np_ttm=70.0, rev=1500.0, equity=500.0, debt_ratio=70.0, total_liab=1000.0,
               income=[{"period": "2025-12-31", "net_profit": 70.0, "revenue": 1500.0, "gross_margin": 12.0}],
               balance=[{"debt_ratio": 70.0, "total_liabilities": 1000.0, "parent_equity": 500.0,
                         "short_loan": 600.0}],
               desc="消费电子精密制造代工龙头", l3=["消费电子"])
    assert classify(raw)["company_class"] != "C2_high_debt"
    prof = build_profile(raw)
    pb = select_playbook(prof, classify(raw))
    assert pb == "CONTRACT_MFG"
    rec = build_recipe(prof, pb, raw_data=raw)
    assert rec.scenario_caps and rec.scenario_caps["baseCap"] == 840.0  # 70×12PE
    assert rec.scenario_caps["bullCap"] == 1050.0


def test_tianqi_profit_pe_not_cycle_pb():
    raw = _raw(code="002466", name="天齐锂业", industry="有色金属", l3=["锂"], np_ttm=120.0,
               mcap=1200.0, shares=16.4, equity=500.0)
    cls = classify(raw)
    assert cls["company_class"] == "C1_cycle_price"
    prof = build_profile(raw)
    assert select_playbook(prof, cls) == "CYCLE_PROFIT"
    rec = build_recipe(prof, "CYCLE_PROFIT", raw_data=raw, classification=cls)
    assert rec.scenario_caps["baseCap"] == 1200.0


def test_shipping_cycle_pb_and_muyuan_evidence_upgrade():
    ship = _raw(code="601919", name="中远海控", industry="交通运输", l3=["航运港口"], np_ttm=300.0,
                mcap=2000.0, shares=100.0, equity=1500.0)
    cls = classify(ship)
    assert cls["company_class"] == "C1_cycle_price"
    assert select_playbook(build_profile(ship), cls) == "CYCLE_PB"

    pig = _raw(code="002714", name="牧原股份", industry="农林牧渔", l3=["生猪养殖"], np_ttm=-86.0,
               mcap=2360.0, shares=57.73, equity=775.0,
               annual=[{"net_profit": x} for x in (154.0, 178.0, -42.0, 132.0)])
    cls2 = classify(pig)
    prof = build_profile(pig)
    assert select_playbook(prof, cls2) == "CYCLE_PROFIT"
    ev = _ev([
        {"field": "op.volume", "value": 6000, "unit": "万头"},
        {"field": "op.unit_price", "value": 16.0, "unit": "元/公斤"},
        {"field": "op.unit_cost", "value": 14.0, "unit": "元/公斤"},
    ])
    assert reselect_after_evidence(prof, "CYCLE_PROFIT", ev) == "CYCLE_UNIT"
    rec = build_recipe(prof, "CYCLE_PROFIT", raw_data=pig, evidence=ev, classification=cls2)
    assert rec.status == "reference_only" and rec.scenario_caps  # 亏损周期正常化
    rec2 = build_recipe(prof, "CYCLE_UNIT", raw_data=pig, evidence=ev, classification=cls2)
    assert rec2.scenario_caps and rec2.scenario_caps["baseCap"] == 1296.0


def test_capacity_unit_evidence_numeric_caps():
    raw = _raw(code="603629", name="利通电子", industry="电子", l3=["IT服务"], np_ttm=10.47,
               mcap=300.0, shares=3.667, equity=28.5, rev=40.7, debt_ratio=67.0, total_liab=58.0,
               balance=[{"debt_ratio": 67.0, "total_liabilities": 58.0, "parent_equity": 28.5,
                         "cip": 12.0, "fixed_asset": 10.0}],
               cashflow=[{"period": "2026-09-30", "capex": 5.0}, {"period": "2025-09-30", "capex": 2.0}])
    raw["finance"]["cashflow"] = [{"period": "2026-09-30", "capex": 5.0}, {"period": "2025-09-30", "capex": 2.0}]
    ev = _ev([
        {"field": "op.capacity", "value": 3.3, "unit": "万P"},
        {"field": "op.unit_profit", "value": 3.28, "unit": "万元/P"},
    ])
    rec = build_recipe(build_profile(raw), "CAPACITY_UNIT", raw_data=raw, evidence=ev)
    assert rec.scenario_caps and rec.status == "reliable"
    assert abs(rec.scenario_caps["baseCap"] - 378.7) < 0.1  # 3.3×3.28=10.82亿×35PE
    assert rec.actionable_buy is True


def test_asset_light_loss_not_asset_floor():
    raw = _raw(code="300085", name="银之杰", industry="计算机", l3=["软件开发"], np_ttm=-1.0,
               mcap=180.0, shares=7.0, equity=3.0, rev=10.0, debt_ratio=20.0, total_liab=10.0,
               balance=[{"debt_ratio": 20.0, "total_liabilities": 10.0, "parent_equity": 3.0,
                         "fixed_asset": 0.5, "inventory": 0.2, "total_assets": 10.0}])
    prof = build_profile(raw)
    cls = classify(raw)
    pb = select_playbook(prof, cls)
    assert pb == "INSUFFICIENT"
    rec = build_recipe(prof, pb, raw_data=raw, classification=cls)
    assert rec.status == "insufficient_anchor" and rec.scenario_caps is None and rec.actionable_buy is False


def test_developer_high_debt_not_asset_floor():
    raw = _raw(code="600048", name="保利发展", industry="房地产", l3=["房地产开发"], np_ttm=150.0,
               mcap=900.0, shares=120.0, equity=1500.0, rev=3000.0, debt_ratio=76.0, total_liab=5000.0,
               balance=[{"debt_ratio": 76.0, "total_liabilities": 5000.0, "contract_liab": 3000.0,
                         "parent_equity": 1500.0, "short_loan": 500.0},
                        {"period": "2025-12-31"}])
    prof = build_profile(raw)
    cls = classify(raw)
    assert prof.derived["is_developer"] is True
    assert select_playbook(prof, cls) == "HIGH_DEBT"
    rec = build_recipe(prof, "HIGH_DEBT", raw_data=raw, classification=cls)
    assert rec.scenario_caps is not None or rec.status in ("reference_only", "insufficient_anchor")
    assert any(x.id == "high_debt_ev" for x in rec.lenses)


def test_consumer_brand_dividend_not_asset_floor():
    raw = _raw(code="002242", name="九阳股份", industry="家用电器", l3=["小家电"], np_ttm=5.0,
               mcap=80.0, shares=7.6, equity=40.0, rev=100.0, debt_ratio=50.0, total_liab=40.0,
               dividend=[{"date": "2025-12-31", "cash_div_per_10": 100.0, "ex_date": "2026-06-01"}],
               desc="厨房小家电品牌", concepts=["超级品牌"])
    prof = build_profile(raw)
    cls = classify(raw)
    pb = select_playbook(prof, cls)
    assert pb in ("DIVIDEND_BOND", "GENERAL") and pb != "ASSET_FLOOR"


def test_event_reverse_and_sotp_caps():
    baic = _raw(code="600733", name="北汽蓝谷", industry="汽车", l3=["乘用车"], np_ttm=-20.0,
                mcap=300.0, shares=55.82, equity=200.0,
                forecast=[{"content": "公司新品量产并获大额订单"}],
                highlight={"describe": "新能源车新品量产", "industry_l3": ["乘用车"], "concept_top": ["华为汽车"]})
    prof = build_profile(baic)
    cls = classify(baic)
    assert cls["company_class"] == "C5_event_catalyst"
    assert select_playbook(prof, cls) == "EVENT_TARGET"
    ev = _ev([{"field": "op.event_target", "value": 550.0, "unit": "亿元"}])
    rec = build_recipe(prof, "EVENT_TARGET", raw_data=baic, evidence=ev, classification=cls)
    assert rec.scenario_caps and rec.status == "reference_only" and rec.actionable_buy is False

    seres = _raw(code="601127", name="赛力斯", industry="汽车", l3=["乘用车"], np_ttm=-30.0,
                 mcap=1300.0, shares=15.0, equity=100.0, desc="华为汽车智能驾驶新能源车",
                 concepts=["华为汽车", "智能驾驶"])
    prof = build_profile(seres)
    cls = classify(seres)
    pb = select_playbook(prof, cls)
    assert pb == "REVERSE_PE"
    rec = build_recipe(prof, pb, raw_data=seres, classification=cls)
    assert rec.status == "reference_only" and rec.actionable_buy is False

    nanji = _raw(code="002127", name="南极电商", industry="商贸零售", l3=["电商服务"], np_ttm=2.0,
                 mcap=60.0, shares=25.0, equity=50.0,
                 segments=[{"item": "品牌", "revenue": 10.0, "revenue_pct": 60.0, "gross_margin": 60.0},
                           {"item": "服务", "revenue": 4.0, "revenue_pct": 30.0, "gross_margin": 20.0}])
    ev2 = _ev([{"field": "op.segment_profit", "value": 6.0, "unit": "亿元"}])
    rec2 = build_recipe(build_profile(nanji), "SOTP", raw_data=nanji, evidence=ev2)
    assert rec2.scenario_caps["baseCap"] == 90.0 and rec2.status == "reference_only"


def test_asset_floor_only_eligible_with_inventory_haircut():
    raw = _raw(code="002585", name="双星新材", industry="塑料", l3=["塑料薄膜"], np_ttm=-2.0,
               mcap=40.0, shares=10.0, equity=9.5, rev=30.0, debt_ratio=30.0, total_liab=10.0,
               balance=[{"debt_ratio": 30.0, "total_liabilities": 10.0, "parent_equity": 9.5,
                         "inventory": 2.0, "fixed_asset": 20.0, "total_assets": 40.0}])
    prof = build_profile(raw)
    assert prof.derived["liquidation_eligible"] is True
    rec = build_recipe(prof, "ASSET_FLOOR", raw_data=raw)
    assert rec.scenario_caps and rec.scenario_caps["baseCap"] == 5.25  # (9.5-2.0)*0.7
    assert rec.actionable_buy is False


def test_general_profit_baseline_not_absurd_low():
    raw = _raw(code="300300", name="海峡创新", industry="计算机", np_ttm=1.13, mcap=100.0,
               shares=12.0, equity=2.34, rev=20.0)
    prof = build_profile(raw)
    rec = build_recipe(prof, "GENERAL", raw_data=raw)
    assert rec.scenario_caps["bearCap"] >= 11.3 and rec.scenario_caps["baseCap"] == 16.95
