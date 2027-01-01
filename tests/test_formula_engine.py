# -*- coding: utf-8 -*-
"""formula_engine / dynamic_evidence / assumption_auditor / text_sanitize 单元测试（纯离线）。"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from valuation_expert import formula_engine as fe
from valuation_expert.dynamic_evidence import (
    _from_llm_json, _local_announcement_extract, coarse_group_of, unit_group_ok,
)
from valuation_expert.assumption_auditor import audit_blueprint
from valuation_expert.text_sanitize import enforce_banned_clean, sanitize_public_text


def test_eval_expr_security_and_math():
    assert fe.eval_expr("2 + 3 * (4 - 1) / 2", {}) == pytest.approx(6.5)
    assert fe.eval_expr("min(a, b) * max(c, 0)", {"a": 3, "b": 5, "c": -1}) == 0
    for bad in ("__import__('os').system('echo 1')", "a.b", "2 ** 10", "x[0]", "open('/etc/passwd')", "unknown_var + 1"):
        with pytest.raises(fe.FormulaError):
            fe.eval_expr(bad, {"a": 1, "x": 2})
    with pytest.raises(fe.FormulaError):
        fe.eval_expr("1 / 0", {})


def test_cost_direction_maps_bear_to_high_cost():
    v = {"id": "cost", "low": 14.0, "base": 15.0, "high": 16.0, "direction": "lower_better"}
    assert fe.scenario_env(v, "bear") == 16.0
    assert fe.scenario_env(v, "base") == 15.0
    assert fe.scenario_env(v, "bull") == 14.0


def test_cross_unit_conversions_exact():
    # 万头 × 120kg/头 × 元/公斤 → 亿元：factor=0.012
    factor, _ = fe.revenue_factor_with_weight("万头", "元/公斤", 120.0)
    assert factor == pytest.approx(0.012)
    # 6000万头 × 价差4.5元/kg × 0.012 = 324亿元（与作者原文 L1082 完全一致）
    assert round(6000 * factor * 4.5, 2) == 324.0
    # 万吨 × 元/公斤 → 0.1
    f2, _ = fe.revenue_factor_yi("万吨", "元/公斤")
    assert f2 == pytest.approx(0.1)
    # GW × 元/Wh → 10（鹏辉 40GW×0.29×10 = 116 亿元）
    f3, _ = fe.revenue_factor_yi("GW", "元/Wh")
    assert f3 == pytest.approx(10.0)
    assert round(40 * 0.29 * f3, 2) == 116.0
    # 万间夜 × 元/间夜 → 0.0001；万元/P/年 × 万P → 1
    f4, _ = fe.revenue_factor_yi("万间夜", "元/间夜")
    assert f4 == pytest.approx(0.0001)
    f5, _ = fe.revenue_factor_yi("万P", "万元/P/年")
    assert f5 == pytest.approx(1.0)
    # 非人民币单价明确拒绝（不静默当人民币）
    with pytest.raises(fe.FormulaError):
        fe.revenue_factor_yi("万TEU", "美元/TEU")


def test_peng_hui_price_sensitivity_replay():
    # 鹏辉案例：44.5亿Wh × 0.04元/Wh = 1.78亿元 增量，占原净利2.03亿的 87.7%
    delta, _ = 0.04, None
    d_profit = 44.5 * 0.04  # 1.78
    assert round(d_profit / 2.03 * 100, 1) == pytest.approx(87.7, abs=0.1)


def test_penghui_sensitivity_scan_in_engine():
    bp = {
        "title": "电芯量价", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "电芯", "role": "core_cashcow", "pricing_power": "differentiated_leader", "topology": "T1",
            "qty_is_capacity": False,
            "variables": [
                {"id": "vol", "label": "出货量", "unit": "亿只", "low": 10, "base": 10, "high": 10, "source_type": "fact_base"},
                {"id": "price", "label": "单价", "unit": "元/只", "low": 5, "base": 5, "high": 5, "source_type": "fact_base"},
                {"id": "margin", "label": "净利率", "unit": "%", "low": 10, "base": 10, "high": 10, "source_type": "fact_base"},
            ],
        }],
        "pe": {"low": 20, "base": 20, "high": 20}, "bridge_items": [],
    }
    # 亿只×元/只 量纲族名不同（unit:只 vs unit:只 -> 一致！亿=1e8, factor=1e8/1e8=1）：10亿只×5元=50亿元? 算一下：10×1=10亿×10%=1亿×20=20亿
    out = fe.evaluate_blueprint(bp, audit={"minority_ratio": 0.0})
    assert out["topSensitivity"] is not None
    # 线性量价净利率模型里，价/量/净利率对市值弹性均接近 1（因为无固定成本项）
    assert out["topSensitivity"]["delta10PctProfitImpactPct"] > 5.0


def test_quote_anti_hallucination():
    pr_var = {"id": "price", "label": "生猪均价", "unit": "元/公斤"}
    raw = (
        '[{"var_id":"price","value":14.2,"unit":"元/公斤","source_type":"exchange_filing",'
        '"quote":"11月生猪均价为8.93元/公斤"},'
        '{"var_id":"cost","value":12.5,"unit":"元/公斤","source_type":"company_ir",'
        '"quote":"完全成本降至12.5元/公斤"}]'
    )
    m, okn = _from_llm_json(raw, {"price": pr_var, "cost": {"id": "cost", "label": "完全成本", "unit": "元/公斤"}})
    assert okn == 1
    assert m["price"]["source_type"] == "unverified_text" and m["price"]["quote_verified"] is False
    assert m["cost"]["quote_verified"] is True and m["cost"]["source_type"] == "company_ir"


def test_unit_group_guard_blocks_investment_as_volume():
    assert coarse_group_of("亿元") == "money" and not unit_group_ok("volume", "亿元")
    assert unit_group_ok("volume", "万吨") and unit_group_ok("price", "元/吨")
    assert unit_group_ok("price", "万元/辆") and not unit_group_ok("price", "亿元")


def test_local_announcement_extraction_priority():
    anns = [{
        "date": "2026-12-08", "title": "2026年11月份销售简报", "kind": "销售简报",
        "text": "一、销售情况：11月份，公司销售商品猪 598.9 万头，同比变动-9.29%；商品猪销售均价 8.93 元/公斤。子公司屠宰生猪 327.8 万头。",
    }]
    vol = _local_announcement_extract({"id": "v", "label": "出栏量", "unit": "万头"}, anns)
    pr = _local_announcement_extract({"id": "p", "label": "生猪销售价格", "unit": "元/公斤"}, anns)
    cap = _local_announcement_extract({"id": "c", "label": "生猪产能", "unit": "万头"}, anns)
    assert vol and vol["value"] == 598.9 and vol["source_type"] == "exchange_filing"
    assert pr and pr["value"] == 8.93
    assert cap is None  # 屠宰量 327.8 不能冒充产能


def test_text_sanitize_removes_banned_and_pen_name():
    t = sanitize_public_text("引用https://example.com/a关于" + "\u96f7\u96e8\u5b63\u8282" + "的光伏组件与工具调用分析")
    assert "http" not in t and "\u96f7\u96e8" not in t
    from valuation_expert.validator import Validator, ValidationResult
    obj = enforce_banned_clean({"a": "模型输出与工具调用导致观察区误判，光伏组件出货", "b": ["调用"]})
    r = Validator()
    fake = ValidationResult(code="000001")
    r._check_banned(__import__("json").dumps(obj, ensure_ascii=False), fake)
    assert not fake.errors, fake.errors


def test_frontend_js_sandbox_matches_python():
    if shutil.which("node") is None:
        pytest.skip("node 不可用，跳过前端 JS 一致性测试")
    root = Path(__file__).resolve().parents[1]
    node_script = (
        "const sb = require(" + __import__("json").dumps(str(root / "assets" / "driver_sandbox.js")) + ");"
        "const expr = 'vol * (price - cost) * 0.012 * (1 - 0.1)';"
        "const env = {vol: 6000, price: 20, cost: 16};"
        "const v = sb.evalExpr(expr, env);"
        "const dt = {title: 't', valuationMode: 'pe', minorityRatio: 0.1, pe: {low: 10, base: 10, high: 10},"
        " businessUnits: [{id: 'u1', topology: 'T1', profitExpr: 'vol * (price - cost) * 0.012'}],"
        " variables: [{id: 'vol', unitScope: 'u1', low: 6000, base: 6000, high: 6000},"
        "             {id: 'price', unitScope: 'u1', low: 20, base: 20, high: 20},"
        "             {id: 'cost', unitScope: 'u1', low: 14, base: 16, high: 16, direction: 'lower_better'}]};"
        "const sim = sb.simulateTree(dt, {});"
        "console.log(JSON.stringify({v, sim}));"
    )
    out = subprocess.check_output(["node", "-e", node_script], text=True, timeout=20)
    import json
    r = json.loads(out.strip())
    py_v = fe.eval_expr("vol * (price - cost) * 0.012 * (1 - 0.1)", {"vol": 6000, "price": 20, "cost": 16})
    assert abs(r["v"] - py_v) < 1e-9
    # cost direction=lower_better: bear 用 high=16 → (20-16)*6000*0.012=288 → *0.9*10PE=2592
    assert r["sim"]["bearCap"] == pytest.approx(2592.0, abs=1e-6)


def test_js_sandbox_on_engine_driver_tree():
    if shutil.which("node") is None:
        pytest.skip("node 不可用")
    import json as _j
    bp = {
        "title": "测试量价", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
        "business_units": [{
            "id": "u1", "name": "核心产品", "role": "core_cashcow", "pricing_power": "differentiated_leader", "topology": "T1",
            "qty_is_capacity": False,
            "variables": [
                {"id": "vol", "label": "销量", "unit": "万吨", "low": 18, "base": 20, "high": 22, "source_type": "fact_base"},
                {"id": "price", "label": "吨均价", "unit": "万元/吨", "low": 1.6, "base": 1.7, "high": 1.8, "source_type": "fact_base"},
                {"id": "margin", "label": "净利率", "unit": "%", "low": 16, "base": 18, "high": 20, "source_type": "fact_base"},
            ],
        }],
        "pe": {"low": 18, "base": 20, "high": 22}, "bridge_items": [],
    }
    from valuation_expert.assumption_auditor import audit_blueprint as _ab
    au = _ab(bp, {"ttmNetProfit": 10}, profile=None)
    ev = fe.evaluate_blueprint(au["blueprint"], forensics={"price": 30, "shares": 10}, audit=au)
    rc = fe.to_recipe(ev, au, {"price": 30, "shares": 10}, au["blueprint"], None, {})
    dt = rc.driver_tree
    js_in = _j.dumps(dt, ensure_ascii=False)
    script = "const fs=require('fs');const sb=require(" + _j.dumps(str(Path(__file__).resolve().parents[1] / "assets" / "driver_sandbox.js")) + ");const dt=JSON.parse(fs.readFileSync(0,'utf8'));console.log(JSON.stringify(sb.simulateTree(dt, {})));"
    out = subprocess.check_output(["node", "-e", script], input=js_in, text=True, timeout=20)
    sim = _j.loads(out.strip())
    for k in ("bearCap", "baseCap", "bullCap"):
        assert sim[k] == pytest.approx(rc.scenario_caps[k], rel=0.01), (k, sim[k], rc.scenario_caps[k])


@pytest.mark.parametrize("unit_in,expected_expr_part", [
    ({"id": "u1", "name": "代工", "topology": "T1", "pricing_power": "differentiated_leader", "variables": [
        {"id": "vol", "var_role": "qty", "label": "产品销量", "unit": "亿件", "low": 10, "base": 12, "high": 14},
        {"id": "up", "var_role": "unit_profit", "label": "单位净利", "unit": "元/件", "low": 1.5, "base": 1.8, "high": 2.0},
        {"id": "margin", "var_role": "margin", "label": "净利率", "unit": "%", "low": 8, "base": 10, "high": 12},
    ]}, "vol * up * 1"),
    ({"id": "u1", "name": "算力服务", "topology": "T1", "pricing_power": "differentiated_leader", "variables": [
        {"id": "u1_rev", "label": "算力服务收入", "unit": "亿元", "low": 20, "base": 25, "high": 30},
        {"id": "u1_price", "label": "净利率", "unit": "%", "low": 15, "base": 18, "high": 20},
    ]}, "u1_rev * u1_price / 100"),
])
def test_unit_slot_disambiguation(unit_in, expected_expr_part):
    spec = fe.build_unit_expression(unit_in)
    assert spec["profit_expr"] == expected_expr_part, spec
    # 求值不报错
    env = {v["id"]: v["base"] for v in unit_in["variables"]}
    assert fe.eval_expr(spec["profit_expr"], env) > 0


def test_table_column_parser_sailun_unit():
    anns = [{
        "date": "2026-10-31", "title": "2026年第三季度主要经营数据公告", "kind": "经营数据",
        "text": "一、产量、销量\n主要产品 产量（万条） 销量（万条） 收入（万元）\n轮胎 2,528.09 2,433.79 1,048,975.37\n同比增长",
    }]
    r = _local_announcement_extract({"id": "v", "label": "轮胎销量", "unit": "万条"}, anns)
    assert r is not None and r["value"] == 2433.79 and r["unit"] == "万条"
    assert "产量（万条）" in r["quote"] and "2,433.79" in r["quote"]


def test_segment_revenue_never_filled_with_company_total():
    """回归：云端 canary 曾出现 3 个分部收入变量都被填成合并 TTM 营收 3964 亿导致市值虚高 4 倍。"""
    from valuation_expert.data_profile import build_profile
    from valuation_expert.deconstructor import resolve_assumptions
    raw = {
        "code": "002475", "name": "立讯精密",
        "quote": {"price": 48.94, "market_cap": 3791.49, "total_shares": 77.47},
        "finance": {"ttm": {"net_profit": 181.38, "revenue": 3964.42}, "income": [{"period": "2026-09-30", "gross_margin": 11.9}],
                    "balance": [{"parent_equity": 1204.7}]},
        "segments": [{"item": "消费电子", "revenue": 2642.6, "gross_margin": 10.25},
                     {"item": "汽车电子", "revenue": 495.5, "gross_margin": 14.14}],
    }
    prof = build_profile(raw)
    fx = {"ttmNetProfit": 181.38, "sustainableProfit": 175.0, "netIbDebt": 500.0}
    bp = {
        "title": "分部收入估值", "pricing_power": "oem_contract_mfg", "valuation_mode": "pe",
        "business_units": [
            {"id": "u1", "name": "消费电子", "role": "core_cashcow", "pricing_power": "oem_contract_mfg", "topology": "T1",
             "variables": [{"id": "rev1", "label": "消费电子产品销售额收入", "unit": "亿元", "low": 3500, "base": 3964, "high": 4200},
                           {"id": "m1", "label": "消费电子净利率", "unit": "%", "low": 4.1, "base": 4.5, "high": 5.0}]},
        ],
        "pe": {"low": 10, "base": 12, "high": 15}, "bridge_items": [],
    }
    out, _, _ = resolve_assumptions(bp, prof, fx, raw, {})
    rev_var = out["business_units"][0]["variables"][0]
    assert rev_var["base"] < 3000.0 and rev_var["base"] == 2642.6
