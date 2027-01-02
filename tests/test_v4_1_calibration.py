# -*- coding: utf-8 -*-
"""V4.1 校准补丁具名测试：会计口径 TTM/归母不二次扣少数、稳态门禁、周期成本龙头、触发器与跨版本迁移。"""
from __future__ import annotations

import copy

from valuation_expert import assumption_auditor as aa
from valuation_expert import driver_pipeline as dp
from valuation_expert import formula_engine as fe
from valuation_expert.assumption_auditor import audit_bespoke_model
from valuation_expert.dynamic_evidence import collect_verified_evidence
from valuation_expert.model_synthesizer import MODEL_SPEC
from valuation_expert.thesis_tracker import compare_with_previous


def _var(vid, label, unit, lo, b, hi, role="profit", basis="fact_base", st="fact_base", direction="higher_better"):
    return {"id": vid, "var_role": role, "label": label, "unit": unit,
            "low": lo, "base": b, "high": hi, "direction": direction,
            "source_type": st, "anchor_basis": basis, "source_quote": "底座事实"}


def _good_fx(**kw):
    fx = {
        "ttmNetProfit": 10.0, "parentEquity": 100.0, "ordinaryParentEquity": 100.0,
        "currentGrossMarginYtd": 25.0, "annualGrossMarginMedian5": 25.0,
        "gm3yTrajectory": {"range_pp": 2.0, "monotonic_decline_3y": False},
        "roicTTM": 12.0, "fcfConversion": 1.0, "fcf3ySum": 30.0,
        "exContractDebtRatio": 0.3, "netIbDebt": -20.0, "minorityRatioEst": 0.0,
        "shares": 10.0, "capexToOcf5y": 0.5, "marketImpliedAnchors": {"pb": {"median": 2.0, "p10": 1.0, "p90": 3.0}},
        "truePeFullObligationNetCash": 8.0, "ocfTTM": 20.0, "profitPositive3Years": True,
        "downsideFloor": {"positive": True},
    }
    fx.update(kw)
    return fx


def _good_raw():
    return {
        "name": "测试公司", "code": "000000",
        "finance": {
            "ttm": {"net_profit": 10.0, "revenue": 100.0, "ocf": 20.0},
            "annual": [
                {"period": "2025-12-31", "revenue": 100.0, "net_profit": 10.0, "gross_margin": 25.0, "capex": 20.0, "ocf": 40.0, "fcf": 20.0},
                {"period": "2024-12-31", "revenue": 98.0, "net_profit": 9.8, "gross_margin": 24.0, "capex": 20.0, "ocf": 38.0, "fcf": 18.0},
                {"period": "2023-12-31", "revenue": 96.0, "net_profit": 9.5, "gross_margin": 25.0, "capex": 18.0, "ocf": 35.0, "fcf": 17.0},
                {"period": "2022-12-31", "revenue": 94.0, "net_profit": 9.0, "gross_margin": 26.0, "capex": 15.0, "ocf": 30.0, "fcf": 15.0},
            ],
            "balance": [{"period": "2026-09-30", "total_assets": 500.0, "total_liabilities": 200.0,
                         "contract_liab": 20.0, "parent_equity": 100.0, "fixed_asset": 80.0, "cip": 10.0}],
            "quarterly": [{"quarter": "2026Q3", "revenue": 25.0, "revenue_yoy_q": 5.0, "net_profit": 2.5, "deduct_yoy_q": 4.0, "gross_margin": 25.0}],
            "profit_extra": [],
        },
        "announcements": [],
        "valuation_history": {"pb_mrq": {"median": 2.0, "p10": 1.0, "p90": 3.0}},
    }


# ---------------------------------------------------------------------------
# P0-1：归母口径不二次扣少数股东
# ---------------------------------------------------------------------------
def test_resolve_profit_basis_parent_for_base_profit_and_associate_units():
    u1 = {"id": "u1", "topology": "T5", "variables": [
        _var("core_profit", "扣除联营及噪音后的核心经营利润", "亿元", 8.0, 8.6, 9.2, role="profit"),
    ]}
    u2 = {"id": "u2", "topology": "T5", "variables": [
        _var("assoc_income", "联营合营收益", "亿元", 9.0, 9.8, 10.5, role="associate_income"),
    ]}
    for u in (u1, u2):
        u["variables"][0]["anchor_basis"] = "fact_base"
    assert fe._resolve_profit_basis(u1, {}) == "parent"
    assert fe._resolve_profit_basis(u2, {}) == "parent"


def test_kedia_like_split_does_not_double_deduct_minority():
    raw = _good_raw()
    bp = {
        "title": "核心经营利润+联营收益拆桥", "pricing_power": "differentiated_leader",
        "valuation_mode": "sotp_pe", "pe": {"low": 8, "base": 10, "high": 12},
        "business_units": [
            {"id": "u1", "name": "核心经营业务", "role": "core_cashcow", "pricing_power": "differentiated_leader",
             "topology": "T5", "variables": [_var("core_profit", "扣除联营及噪音后的核心经营利润", "亿元", 8.6, 8.6, 8.6)],
             "pe": {"low": 10, "base": 12, "high": 14}},
            {"id": "u2", "name": "联营合营收益", "role": "associate_equity", "pricing_power": "differentiated_leader",
             "topology": "T5", "variables": [_var("assoc_income", "联营合营收益", "亿元", 9.8, 9.8, 9.8, role="associate_income")],
             "pe": {"low": 6, "base": 8, "high": 10}},
        ],
        "bridge_items": [],
    }
    from valuation_expert.model_synthesizer import validate_bespoke_model
    model, errs = validate_bespoke_model(bp)
    assert errs == []
    assert all(u.get("profit_basis") == "parent" for u in model["business_units"])
    fx = _good_fx(minorityRatioEst=0.35, ttmNetProfit=18.4)
    ev = fe.evaluate_blueprint(model, raw_data=raw, forensics=fx,
                               audit={"status": "reference_only", "actionable_buy": False, "minority_ratio_override": None})
    # base = 8.6*12 + 9.8*8 = 103.2 + 78.4 = 181.6，若二次扣少数股东会错成 0.65 倍
    assert abs(ev["caps"]["baseCap"] - 181.6) < 0.05
    assert abs(ev["scenario_details"]["base"]["parent_profit"] - 18.4) < 1e-6


# ---------------------------------------------------------------------------
# P0-2：四条稳态门禁
# ---------------------------------------------------------------------------
def _profit_model(pe=(10, 12, 15), profit=(10, 10, 10), basis="fact_base", st="fact_base"):
    return {
        "title": "归母利润×PE", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "pe": {"low": pe[0], "base": pe[1], "high": pe[2]},
        "business_units": [{
            "id": "u1", "name": "核心业务", "role": "core_cashcow", "pricing_power": "differentiated_leader",
            "topology": "T5", "variables": [_var("np", "归母净利润", "亿元", profit[0], profit[1], profit[2], basis=basis, st=st)],
            "pe": {"low": pe[0], "base": pe[1], "high": pe[2]},
        }],
        "bridge_items": [],
    }


def test_stability_gate_high_pe_negative_cashflow_caps_reference():
    fx = _good_fx(ocfTTM=-5.0, fcf3ySum=-20.0, arInvVsRevDivergence={"divergence_pp": 40.0},
                  top5CustomerPct=88.66)
    raw = _good_raw()
    audit = audit_bespoke_model(_profit_model(pe=(30, 40, 50)), {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only" and audit["actionable_buy"] is False
    assert any(r["code"] == "STABILITY_CASH_WC_GATE" for r in audit["rules"])


def test_stability_gate_working_capital_and_capex_caps_reference():
    fx = _good_fx(exContractDebtRatio=0.5, arInvVsRevDivergence={"divergence_pp": 25.86},
                  capexToOcf5y=1.02, downsideFloor={"positive": False})
    raw = _good_raw()
    audit = audit_bespoke_model(_profit_model(pe=(10, 12, 15)), {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only"
    assert any(r["code"] == "STABILITY_CASH_WC_GATE" for r in audit["rules"])


def test_stability_gate_cycle_width_and_gm_range_caps_reference():
    fx = _good_fx(gm3yTrajectory={"range_pp": 27.9, "monotonic_decline_3y": False})
    raw = _good_raw()
    # bear 10*6=60, bull 30*10=300 → 5x > 2.35x
    bp = _profit_model(pe=(6, 8, 10), profit=(10, 20, 30))
    audit = audit_bespoke_model(bp, {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only"
    assert any(r["code"] == "STABILITY_CYCLE_WIDTH_GATE" for r in audit["rules"])


def test_ttm_loss_gate_blocks_historical_profit_but_allows_verified_t1_cost_exception():
    # 历史盈利 T5 回退：TTM 亏损 -> reference_only
    fx = _good_fx(ttmNetProfit=-10.0, profitPositive3Years=False, fcf3ySum=30.0,
                  netIbDebt=30.0, ordinaryParentEquity=100.0)
    raw = _good_raw()
    raw["finance"]["ttm"]["net_profit"] = -10.0
    audit = audit_bespoke_model(_profit_model(pe=(8, 10, 12), profit=(9, 10, 11)), {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only"
    assert any(r["code"] == "STABILITY_TTM_LOSS_GATE" for r in audit["rules"])

    # T1 物理量价成本 + 当期销量/单位成本原句核验 + FCF/杠杆达标 -> 允许 reliable
    pack = {"by_qid": {
        "q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 100.0,
               "fact_summary": "年销量100万吨", "verbatim_quote": "年销量100万吨"},
        "q2": {"q_id": "q2", "quote_verified": True, "source_type": "company_ir", "numeric_value": 1550.0,
               "unit": "元/吨", "fact_summary": "单位完全成本1550元/吨", "verbatim_quote": "单位完全成本1550元/吨"},
    }}
    t1 = {
        "title": "单位经济模型", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
        "pe": {"low": 8, "base": 10, "high": 12},
        "business_units": [{
            "id": "u1", "name": "核心产品", "role": "core_cashcow", "pricing_power": "commodity_cyclical",
            "topology": "T1",
            "variables": [
                _var("vol", "年销量", "万吨", 95, 100, 105, role="qty", basis="verified_evidence:q1", st="exchange_filing"),
                _var("price", "销售均价", "元/吨", 2050, 2100, 2150, role="price", basis="verified_evidence:q1", st="exchange_filing"),
                _var("cost", "单位完全成本", "元/吨", 1520, 1550, 1580, role="cost", basis="verified_evidence:q2", st="company_ir", direction="lower_better"),
            ],
            "expression": "vol * (price - cost) * 0.0001",
            "revenue_expression": "vol * price * 0.0001",
            "pe": {"low": 8, "base": 10, "high": 12},
        }],
        "bridge_items": [],
    }
    fx2 = _good_fx(ttmNetProfit=-10.0, profitPositive3Years=False, fcf3ySum=30.0,
                   netIbDebt=30.0, ordinaryParentEquity=100.0, ocfTTM=20.0,
                   netIbDebtRatio=0.3, annualGrossMarginMedian5=20.0,
                   gm3yTrajectory={"range_pp": 5.0, "monotonic_decline_3y": False})
    raw2 = _good_raw()
    raw2["finance"]["ttm"]["net_profit"] = -10.0
    raw2["finance"]["annual"][0]["revenue"] = 21.0
    raw2["finance"]["annual"][0]["gross_margin"] = 25.0
    raw2["finance"]["annual"][0]["net_profit"] = -10.0
    audit2 = audit_bespoke_model(t1, {}, pack, fx2, None, raw2)
    assert audit2["status"] == "reliable", (audit2["status"], [r["code"] for r in audit2["rules"]], audit2["gaps"])
    assert audit2["actionable_buy"] is True
    assert audit2["resilience"]["fragile"] is False
    assert audit2["safety_discount"] >= 0.85


def test_pb_equity_gate_blocks_bank_and_allows_only_low_pb_verified_quality():
    raw = _good_raw()
    model = copy.deepcopy(_profit_model())
    model["business_units"] = [{
        "id": "u1", "name": "普通股权益", "role": "core_cashcow", "pricing_power": "monopoly_brand",
        "topology": "T5", "profit_mode": "pb_equity",
        "variables": [
            _var("ordinary_equity", "普通股归母净资产", "亿元", 1000, 1000, 1000, role="equity"),
            _var("pb", "普通股市净率情景", "倍", 0.87, 0.96, 1.25, role="pb", basis="assumption", st="assumption"),
        ],
    }]
    fx = _good_fx(ttmNetProfit=120.0, parentEquity=1000.0, ordinaryParentEquity=1000.0,
                  marketImpliedAnchors={"pb": {"median": 1.2, "p10": 0.87, "p90": 1.8}},
                  profitPositive3Years=True, roeTTM=12.0)
    raw["finance"]["annual"] = [dict(a, gross_margin=21.0) for a in raw["finance"]["annual"]]
    audit = audit_bespoke_model(model, {}, {}, fx, None, raw)
    assert audit["status"] == "reference_only"
    assert any(r["code"] == "STABILITY_PB_EQUITY_GATE" for r in audit["rules"])

    # 低 bear_pb + 稳定 ROE + 资产质量已核验 -> 可放行
    model2 = copy.deepcopy(model)
    model2["business_units"][0]["variables"][1]["low"] = 0.6
    fx2 = _good_fx(ttmNetProfit=120.0, parentEquity=1000.0, ordinaryParentEquity=1000.0,
                   marketImpliedAnchors={"pb": {"median": 1.2, "p10": 0.8, "p90": 1.8}},
                   profitPositive3Years=True, roeTTM=12.0)
    raw2 = _good_raw()
    raw2["finance"]["annual"] = [dict(a, gross_margin=21.0) for a in raw2["finance"]["annual"]]
    plan = {"evidence_hunt_list": [{"q_id": "q1", "target_fact": "资产质量/不良率", "expected_unit_hint": "%", "search_query": "x", "why_needed": "y"}]}
    pack = {"by_qid": {"q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 1.0}}}
    audit2 = audit_bespoke_model(model2, plan, pack, fx2, None, raw2)
    assert audit2["status"] == "reliable", [r["code"] for r in audit2["rules"]]


# ---------------------------------------------------------------------------
# P0-3：规则优先级 & 周期成本龙头韧性折扣
# ---------------------------------------------------------------------------
def test_model_spec_prioritizes_verified_physical_unit_economics():
    assert "必须优先采用 T1 物理单位经济模型" in MODEL_SPEC
    assert MODEL_SPEC.index("必须优先采用 T1 物理单位经济模型") < MODEL_SPEC.index("只有当物理销量或单位成本未核验")


def test_cost_leader_resilience_exemption_in_law6():
    # 与上条 T1 异常模型构造相同，验证已核成本护城河 + 底部困境给 0.85~0.9，不再被当脆弱薄利厂
    pack = {"by_qid": {
        "q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 100.0,
               "fact_summary": "年销量100万吨", "verbatim_quote": "年销量100万吨"},
        "q2": {"q_id": "q2", "quote_verified": True, "source_type": "company_ir", "numeric_value": 1550.0,
               "unit": "元/吨", "fact_summary": "单位完全成本1550元/吨", "verbatim_quote": "单位完全成本1550元/吨，成本领先"},
    }}
    t1 = _profit_model(pe=(8, 10, 12), profit=(10, 10, 10))
    t1["business_units"][0].update({
        "topology": "T1", "variables": [
            _var("vol", "年销量", "万吨", 95, 100, 105, role="qty", basis="verified_evidence:q1", st="exchange_filing"),
            _var("price", "销售均价", "元/吨", 2050, 2100, 2150, role="price", basis="verified_evidence:q1", st="exchange_filing"),
            _var("cost", "单位完全成本", "元/吨", 1520, 1550, 1580, role="cost", basis="verified_evidence:q2", st="company_ir", direction="lower_better"),
        ],
        "expression": "vol * (price - cost) * 0.0001", "revenue_expression": "vol * price * 0.0001",
    })
    fx = _good_fx(ttmNetProfit=-10.0, profitPositive3Years=False, fcf3ySum=30.0,
                  netIbDebt=-50.0, ordinaryParentEquity=100.0, annualGrossMarginMedian5=20.0,
                  gm3yTrajectory={"range_pp": 8.0, "monotonic_decline_3y": False})
    raw = _good_raw()
    raw["finance"]["annual"][0]["revenue"] = 21.0
    raw["finance"]["annual"][0]["gross_margin"] = 25.0
    fx["netMarginPct"] = 3.0
    audit = audit_bespoke_model(t1, {}, pack, fx, None, raw)
    assert audit["resilience"]["fragile"] is False
    assert audit["safety_discount"] >= 0.85


# ---------------------------------------------------------------------------
# P1-4：触发器与跨版本迁移/文本截断
# ---------------------------------------------------------------------------
def test_triggers_skip_zero_band_and_auto_generate_profit_band():
    bp = _profit_model(pe=(8, 10, 12), profit=(10, 10, 10))
    audit = audit_bespoke_model(bp, {}, {}, _good_fx(), None, _good_raw())
    trs = audit["triggers"]
    assert len(trs) >= 2
    t1 = trs[0]
    assert "滚动归母净利润" in t1["t"]
    assert "+10%" in t1["confirm"] and "-10%" in t1["falsify"]
    # 不能出现确认线 == 证伪线
    assert t1["confirm"] != t1["falsify"]


def test_negative_profit_triggers_avoid_negative_baseline():
    bp = _profit_model(pe=(8, 10, 12), profit=(-12, -10, -8))
    audit = audit_bespoke_model(bp, {}, {}, _good_fx(ttmNetProfit=-10.0, profitPositive3Years=False), None, _good_raw())
    joined = " ".join((x.get("t", "") + x.get("confirm", "") + x.get("falsify", "")) for x in audit["triggers"])
    assert "扭亏转正" in joined
    assert "不低于基准 -" not in joined and "跌破 -" not in joined


def test_thesis_tracker_v3_to_v4_cross_version_no_structure_shift():
    prev = {
        "code": "000651", "name": "格力电器", "dataTimestamp": "2027-01-01", "midPoint": 40.0,
        "scenarios": {"baseCap": 2000.0}, "levels": {"midPoint": 40.0},
        "driverTree": {"valuationMode": "sotp_pe", "finPeriod": "2026-09-30",
                       "businessUnits": [{"name": "空调", "topology": "T1"}, {"name": "工业", "topology": "T5"}],
                       "variables": []},
    }
    cur_vars = {"u1_np": {"id": "u1_np", "label": "归母净利润", "var_role": "profit", "unit": "亿元", "base": 248.2}}
    r = compare_with_previous(prev, cur_vars, cur_val_mode="pe",
                              cur_topology_sig=[("消费电器", "T1")], cur_unit_names=["消费电器"],
                              fin_period="2026-09-30", has_high_business_change=False)
    assert r is not None and r["verdict"] != "structure_shifted"
    # 高等级业务变更时仍应识别结构迁移
    r2 = compare_with_previous(prev, cur_vars, cur_val_mode="pe",
                               cur_topology_sig=[("消费电器", "T1")], cur_unit_names=["消费电器"],
                               fin_period="2026-09-30", has_high_business_change=True)
    assert r2 is not None and r2["verdict"] == "structure_shifted"


def test_scenarios_note_clip_keeps_complete_sentence():
    txt = "第一句完整内容。第二句也非常完整，但后面这一大段会被截断到半截词"
    cut = dp._v41_clip_sentence_tail(txt, 22)
    assert cut.endswith("。") and "半截" not in cut
    prefix = dp._v41_sentence_prefix(txt, 12)
    assert prefix == "第一句完整内容。"
    merged = dp._v41_merge_triggers(
        [{"t": "核心业务 · 归母净利润（当前基准 10 亿元）", "confirm": "≥11亿", "falsify": "<9亿", "action": "调仓"}],
        [{"t": "归母净利润", "confirm": "≥11亿", "falsify": "<9亿", "action": "重复"},
         {"t": "单季毛利率", "confirm": "≥25%", "falsify": "<20%", "action": "跟踪"}])
    assert len(merged) == 2 and merged[1]["t"] == "单季毛利率"


def test_stage2_deterministic_short_circuits():
    plan = {"evidence_hunt_list": [
        {"q_id": "q1", "target_fact": "核心产品销量", "expected_unit_hint": "万吨", "search_query": "q", "why_needed": "w", "priority": "critical"},
        {"q_id": "q2", "target_fact": "行业均价", "expected_unit_hint": "元/吨", "search_query": "q", "why_needed": "w", "priority": "normal"},
    ]}
    raw = {"name": "测试公司", "code": "000001",
           "announcements": [{"date": "2026-10-10", "kind": "经营数据简报", "title": "9月经营数据",
                              "text": "公司核心产品销量12.5万吨。"}],
           "finance": {"ttm": {"net_profit": 5.0}, "annual": [{"net_profit": 1.0}, {"net_profit": 1.0}, {"net_profit": 1.0}]}}
    class _FailLLM:
        def chat_json(self, *a, **k):
            raise AssertionError("short-circuit 不应调用联网 LLM")
    pack, meta = collect_verified_evidence(None, raw, plan, llm=_FailLLM(), search_enabled=True)
    assert meta["web_used"] is False and meta.get("web_short_circuit") == "all_critical_local_hit"
    assert meta["llm_calls"] == 0
    assert pack["by_qid"]["q2"]["source_type"] == "not_found"

    raw2 = {"name": "亏损公司", "code": "000002", "announcements": [],
            "finance": {"ttm": {"net_profit": -10.0},
                        "annual": [{"net_profit": -1.0}, {"net_profit": -2.0}, {"net_profit": 0.5}]}}
    plan2 = {"evidence_hunt_list": [
        {"q_id": "q1", "target_fact": "新业务订单", "expected_unit_hint": "亿元", "search_query": "q", "why_needed": "w", "priority": "critical"},
        {"q_id": "q2", "target_fact": "资产处置", "expected_unit_hint": "亿元", "search_query": "q", "why_needed": "w", "priority": "normal"},
        {"q_id": "q3", "target_fact": "产能", "expected_unit_hint": "万吨", "search_query": "q", "why_needed": "w", "priority": "normal"},
    ]}
    pack2, meta2 = collect_verified_evidence(None, raw2, plan2, llm=_FailLLM(), search_enabled=True,
                                             forensics={"ttmNetProfit": -10.0, "profitPositive3Years": False,
                                                        "capexHarvestInflection": False})
    assert meta2["web_used"] is False and meta2.get("web_short_circuit") == "deterministic_no_profit_anchor"
    assert pack2["missing_qids"] == ["q1", "q2", "q3"]



def test_model_synthesizer_enforces_t1_when_volume_and_cost_verified():
    from valuation_expert.model_synthesizer import synthesize_bespoke_model

    pack = {"by_qid": {
        "q1": {"q_id": "q1", "quote_verified": True, "source_type": "exchange_filing", "numeric_value": 598.9,
               "unit": "万头", "target_fact": "商品猪销量", "fact_summary": "销售商品猪598.9万头", "verbatim_quote": "销售商品猪598.9万头"},
        "q2": {"q_id": "q2", "quote_verified": True, "source_type": "company_ir", "numeric_value": 11.7,
               "unit": "元/公斤", "target_fact": "完全成本", "fact_summary": "完全成本11.7元/公斤", "verbatim_quote": "完全成本11.7元/公斤"},
    }}
    t5 = _profit_model(pe=(8, 10, 12), profit=(9, 10, 11))
    t5["business_units"][0]["topology"] = "T5"
    t1 = {
        "title": "销量×（均衡价−完全成本）", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
        "pe": {"low": 8, "base": 10, "high": 12},
        "business_units": [{
            "id": "u1", "name": "核心产品", "role": "core_cashcow", "pricing_power": "commodity_cyclical",
            "topology": "T1", "profit_basis": "parent",
            "variables": [
                _var("vol", "年销量", "万吨", 95, 100, 105, role="qty", basis="verified_evidence:q1", st="exchange_filing"),
                _var("price", "均衡均价", "元/吨", 2050, 2100, 2150, role="price", basis="fact_base", st="fact_base"),
                _var("cost", "单位完全成本", "元/吨", 1520, 1550, 1580, role="cost", basis="verified_evidence:q2", st="company_ir", direction="lower_better"),
            ],
            "expression": "vol * (price - cost) * 0.0001",
            "revenue_expression": "vol * price * 0.0001",
            "pe": {"low": 8, "base": 10, "high": 12},
        }],
        "bridge_items": [],
    }

    class _SeqLLM:
        def __init__(self, seq):
            self.seq = list(seq); self.calls = 0; self.prompts = []
        def chat_json(self, sp, up, **kw):
            self.calls += 1; self.prompts.append(up)
            return copy.deepcopy(self.seq.pop(0))

    llm = _SeqLLM([t5, t1])
    raw = _good_raw()
    raw["finance"]["annual"][0]["revenue"] = 21.0
    model, meta = synthesize_bespoke_model("档案", {"evidence_hunt_list": []}, pack, "卡", llm,
                                           raw_data=raw, forensics=_good_fx(ttmNetProfit=-10.0, profitPositive3Years=False))
    assert meta["llm_calls"] == 2 and not meta["fallback"]
    assert "必须优先采用 T1 物理单位经济模型" in llm.prompts[1]
    assert model["business_units"][0]["topology"] == "T1"
