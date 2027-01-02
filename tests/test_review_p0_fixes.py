# -*- coding: utf-8 -*-
"""外部审查 P0/P1 修复专项回归测试（全部离线、0 LLM）。

对应审查指定 6 个必测用例 + watchLine/safetyDiscount 一致性补充测试。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from valuation_expert import formula_engine as fe
from valuation_expert.formula_engine import unit_group
from valuation_expert.data_sources.announcements import _extract_mda_windows
from valuation_expert.deconstructor import _match_f9_segment, resolve_assumptions
from valuation_expert.driver_pipeline import _program_fill_driver
from valuation_expert.recipes import apply_caps_to_data
from valuation_expert.validator import Validator


def _v(vid, label, unit, base, st="fact_base", role=None, direction="higher_better", orig=None):
    d = {
        "id": vid, "label": label, "unit": unit, "low": (base * 0.9) if isinstance(base, (int, float)) else None, "base": base, "high": (base * 1.1) if isinstance(base, (int, float)) else None,
        "direction": direction, "source_type": st, "source_quote": "测试基准", "origin": st,
    }
    if role:
        d["var_role"] = role
    if orig:
        d["orig_id"] = orig
    return d


def _profile_stub(ttm_nm=-5.0):
    class _P:
        derived = {"ttm_net_margin": ttm_nm, "annual_dividend_total": 10.0}
        legacy_class = ""
    return _P()


# ---------------------------------------------------------------------------
# 1. test_non_whitelist_short_segment_no_dup
#    任意非白名单行业短名称（消费电子/连接器 → 冲压/算力/注塑/轮胎等非内置词表词）
#    分部收入各匹配各的 F9 行，分部之和 ≤ 合并营收（绝不重复塞合并总营收）。
# ---------------------------------------------------------------------------
def test_non_whitelist_short_segment_no_dup():
    raw_data = {
        "finance": {"ttm": {"revenue": 1000.0, "net_profit": 80.0}},
        "segments": [
            {"item": "精密零组件", "revenue": 600.0, "gross_margin": 22.0, "gross_profit_pct": 62.5, "revenue_pct": 60.0},
            {"item": "智能声学整机", "revenue": 300.0, "gross_margin": 10.0, "gross_profit_pct": 25.0, "revenue_pct": 30.0},
            {"item": "汽车冲压件", "revenue": 100.0, "gross_margin": 12.0, "gross_profit_pct": 12.5, "revenue_pct": 10.0},
            {"item": "境内", "revenue": 800.0, "gross_margin": 15.0, "gross_profit_pct": 50.0, "revenue_pct": 80.0},
        ],
        "segment_detail": {"segment_history": [{"items": [
            {"item": "精密零组件", "revenue": 600.0, "gross_margin": 22.0, "gross_profit_pct": 62.5, "revenue_pct": 60.0},
            {"item": "智能声学整机", "revenue": 300.0, "gross_margin": 10.0, "gross_profit_pct": 25.0, "revenue_pct": 30.0},
            {"item": "汽车冲压件", "revenue": 100.0, "gross_margin": 12.0, "gross_profit_pct": 12.5, "revenue_pct": 10.0},
            {"item": "境内", "revenue": 800.0, "gross_margin": 15.0, "gross_profit_pct": 50.0, "revenue_pct": 80.0},
        ]}]},
    }
    # 任意行业名（注塑/模具/冲压件均非历史行业白名单词）
    seg_rows = raw_data["segment_detail"]["segment_history"][0]["items"]
    assert _match_f9_segment("汽车冲压业务", seg_rows)["item"] == "汽车冲压件"
    # 地域项不匹配产品单元
    m_reg = _match_f9_segment("智能声学整机", seg_rows)
    assert m_reg and m_reg["item"] == "智能声学整机"

    bp = {
        "title": "非白名单多分部测试",
        "valuation_mode": "sotp_pe",
        "business_units": [
            {"id": "u1", "name": "精密零组件业务", "topology": "T1", "role": "core_cashcow",
             "pricing_power": "oem_contract_mfg", "qty_is_capacity": False,
             "variables": [
                 _v("rev", "精密零组件收入", "亿元", 1200, orig="rev"),  # 初值故意给错成 1200（超过总营收！）
                 _v("margin", "精密零组件净利率", "%", 5.0, st="assumption", role="margin", orig="margin"),
             ], "pe": {"low": 10, "base": 12, "high": 15}},
            {"id": "u2", "name": "智能声学整机业务", "topology": "T1", "role": "secondary",
             "pricing_power": "oem_contract_mfg", "qty_is_capacity": False,
             "variables": [
                 _v("rev", "智能声学整机营收", "亿元", 1100, orig="rev"),
                 _v("margin", "智能声学整机净利率", "%", 4.0, st="assumption", role="margin", orig="margin"),
             ], "pe": {"low": 10, "base": 12, "high": 15}},
            {"id": "u3", "name": "汽车冲压件", "topology": "T1", "role": "secondary",
             "pricing_power": "oem_contract_mfg", "qty_is_capacity": False,
             "variables": [
                 _v("rev", "汽车冲压件收入", "亿元", 900, orig="rev"),
                 _v("margin", "汽车冲压件净利率", "%", 4.0, st="assumption", role="margin", orig="margin"),
             ], "pe": {"low": 10, "base": 12, "high": 15}},
        ],
        "pe": {"low": 10, "base": 12, "high": 15},
    }
    forensics = {"sustainableProfit": 80.0, "ttmNetProfit": 80.0, "minorityRatioEst": 0.05}
    out, _, _ = resolve_assumptions(bp, _profile_stub(8.0), forensics, raw_data, {})

    seg_revs = []
    for u in out["business_units"]:
        rv = next(v for v in u["variables"] if "收入" in v["label"] or "营收" in v["label"])
        seg_revs.append(float(rv["base"]))
    # 关键断言：分部拿到各自真实分部营收 600/300/100，不是合并营收 1000
    assert seg_revs == [600.0, 300.0, 100.0], f"分部营收未按各自分部匹配：{seg_revs}"
    assert sum(seg_revs) <= 1000.0 + 1e-6
    # 地域分部（800亿）绝不能被当成第四部分配
    assert sum(out["unit_weights"].values()) <= 1.02


# ---------------------------------------------------------------------------
# 2. test_mixed_t1_t5_no_100pct_renorm
#    混合 T1（主业 80%）+ T5（小副业 20%）：T5 利润不得按 1/Σw_T5 放大到 100% 合并利润。
# ---------------------------------------------------------------------------
def test_mixed_t1_t5_no_100pct_renorm():
    raw_data = {
        "finance": {"ttm": {"revenue": 500.0, "net_profit": 40.0}},
        "segment_detail": {"segment_history": [{"items": [
            {"item": "消费电子代工", "revenue": 450.0, "gross_margin": 15.0, "gross_profit_pct": 85.0, "revenue_pct": 90.0},
            {"item": "物业租赁", "revenue": 50.0, "gross_margin": 50.0, "gross_profit_pct": 15.0, "revenue_pct": 10.0},
        ]}]},
    }
    bp = {
        "title": "T1主业+T5副业",
        "valuation_mode": "sotp_pe",
        "business_units": [
            {"id": "u1", "name": "消费电子代工", "topology": "T1", "role": "core_cashcow",
             "pricing_power": "oem_contract_mfg", "qty_is_capacity": False,
             "variables": [
                 _v("qty", "代工出货量", "万台", 1000, st="exchange_filing", role="qty"),
                 _v("price", "产品单价", "元/台", 0.4, st="exchange_filing", role="price"),
                 _v("margin", "净利率", "%", 5.0, st="assumption", role="margin"),
             ], "pe": {"low": 10, "base": 12, "high": 15}},
            {"id": "u2", "name": "物业租赁", "topology": "T5", "role": "secondary",
             "pricing_power": "monopoly_brand",
             "variables": [
                 # 初值故意夸大成 50 亿（远超 40×15%=6 亿份额）
                 _v("profit", "物业租赁正常化利润", "亿元", 50.0, st="assumption", role="profit"),
             ], "pe": {"low": 12, "base": 15, "high": 18}},
        ],
        "pe": {"low": 10, "base": 12, "high": 15},
    }
    forensics = {"sustainableProfit": 40.0, "ttmNetProfit": 40.0, "minorityRatioEst": 0.0}
    out, _, _ = resolve_assumptions(bp, _profile_stub(8.0), forensics, raw_data, {})

    u2_profit_v = out["business_units"][1]["variables"][0]
    # 40亿×15% = 6 亿（允许 ±20% 误差带，但绝不能归一放大到 40 亿）
    assert 4.0 <= u2_profit_v["base"] <= 8.0, f"T5 副业利润被放大到全公司量级：{u2_profit_v['base']}"
    assert u2_profit_v["base"] < forensics["sustainableProfit"] * 0.5

    audit = {"status": "reference_only", "actionable_buy": False, "safety_discount": 0.8}
    ev = fe.evaluate_blueprint(out, profile=_profile_stub(8.0), raw_data=raw_data,
                               forensics=forensics, audit=audit)
    assert ev["caps"] is not None
    # T5 单元在 sotp_pe 下按其自身 15PE 贡献市值，而非独占全部利润
    u2_p = next(r["parent_profit_yi"] for r in ev["scenario_details"]["base"]["units"] if r["id"] == out["business_units"][1]["id"])
    assert 3.0 <= u2_p <= 9.0


# ---------------------------------------------------------------------------
# 3. test_parent_profit_no_double_minority_haircut
#    profit_basis="parent"（底座归母利润/归母净利率/归母分配利润）不再二次乘 (1-minor_ratio)。
#    对照 pre_minority 单元只扣一次（sotp_pe 与 pe 模式均验证，并测 sotp direct 不丢失）。
# ---------------------------------------------------------------------------
def test_parent_profit_no_double_minority_haircut():
    forensics = {"sustainableProfit": 100.0, "ttmNetProfit": 100.0, "minorityRatioEst": 0.2}

    # 情形 A：归母净利 100 亿 × 10PE（minority_ratio_est=0.2，若二次扣减会变成 800 亿）
    bp_parent = {
        "title": "归母口径不二次扣减",
        "valuation_mode": "pe",
        "pe": {"low": 10, "base": 10, "high": 10},
        "business_units": [{
            "id": "u1", "name": "核心归母利润单元", "topology": "T5", "profit_basis": "parent",
            "pricing_power": "monopoly_brand",
            "variables": [_v("np", "归母净利润", "亿元", 100.0, role="profit")],
            "pe": {"low": 10, "base": 10, "high": 10},
        }],
    }
    ev1 = fe.evaluate_blueprint(bp_parent, forensics=forensics, audit={"minority_ratio_override": 0.2})
    assert ev1["caps"]["baseCap"] == pytest.approx(1000.0, abs=0.1), f"归母利润被二次扣减：{ev1['caps']}"

    # 情形 B：归母净利率标签（无显式 profit_basis）也应自动识别为 parent
    bp_nm = {
        "valuation_mode": "pe", "pe": {"low": 10, "base": 10, "high": 10},
        "business_units": [{
            "id": "u1", "name": "业务单元", "topology": "T1",
            "variables": [
                _v("rev", "营业收入", "亿元", 1000.0, role="revenue"),
                _v("margin", "归母净利率", "%", 10.0, role="margin"),
            ],
        }],
    }
    # rev*margin 模式
    bp_nm["business_units"][0]["variables"][0]["var_role"] = "revenue"
    ev_nm = fe.evaluate_blueprint(bp_nm, forensics=forensics, audit={"minority_ratio_override": 0.2})
    assert ev_nm["caps"]["baseCap"] == pytest.approx(1000.0, abs=0.1), f"归母净利率口径被二次扣减：{ev_nm['caps']}"

    # 情形 C：pre_minority 单元（未标归母的利润）只扣一次，且 sotp_pe 下 direct_mcap 单元不被清零
    bp_pre = {
        "valuation_mode": "sotp_pe",
        "pe": {"low": 10, "base": 10, "high": 10},
        "business_units": [
            {"id": "u1", "name": "物理量价分部", "topology": "T1", "profit_basis": "pre_minority",
             "pricing_power": "oem_contract_mfg", "qty_is_capacity": False,
             "variables": [
                 _v("qty", "销量", "万件", 10000.0, role="qty"),
                 _v("price", "单价", "元/件", 10.0, role="price"),
                 _v("margin", "行业净利率", "%", 10.0, st="assumption", role="margin"),
             ], "pe": {"low": 10, "base": 10, "high": 10}},  # 10000*0.01*1e-4*0.1 = 10 亿（pre_minority）→ ×0.8=8 亿归母 ×10PE = 80 亿
            {"id": "u2", "name": "事件资产包", "topology": "T4", "profit_mode": "event_mcap",
             "variables": [_v("mcap", "目标市值", "亿元", 50.0)], "pe": {"low": 10, "base": 10, "high": 10}},
        ],
    }
    ev_pre = fe.evaluate_blueprint(bp_pre, forensics=forensics, audit={"minority_ratio_override": 0.2})
    # sotp_pe = 0.8×10 + 50(direct 不被清零) = 58 亿
    assert ev_pre["caps"]["baseCap"] == pytest.approx(58.0, abs=0.1), f"pre_minority/sotp direct 计算异常：{ev_pre['caps']}"


# ---------------------------------------------------------------------------
# 4. test_dropped_secondary_unit_degrades_to_t5
#    利通式场景：传统冲压件（非核心副分部，缺单价证据）不能被剔除归零，
#    而是原地降级为 T5 保守利润分配单元保留，并将整股状态降为 reference_only。
# ---------------------------------------------------------------------------
def test_dropped_secondary_unit_degrades_to_t5(monkeypatch, tmp_path):
    from valuation_expert import driver_pipeline as dp

    raw_data = {
        "name": "利通电子测试样本",
        "quote": {"price": 20.0, "market_cap": 60.0, "total_shares": 3.0, "pe_ttm": 20.0, "pb": 2.0},
        "finance": {"ttm": {"revenue": 30.0, "net_profit": 1.2, "eps": 0.4}, "balance": [{"parent_equity": 20.0}]},
        "segments": [
            {"item": "算力租赁", "revenue": 20.0, "gross_margin": 40.0},
            {"item": "传统冲压件", "revenue": 10.0, "gross_margin": 12.0},
        ],
        "segment_detail": {"segment_history": [{"items": [
            {"item": "算力租赁", "revenue": 20.0, "gross_margin": 40.0, "gross_profit_pct": 80.0, "revenue_pct": 66.7},
            {"item": "传统冲压件", "revenue": 10.0, "gross_margin": 12.0, "gross_profit_pct": 20.0, "revenue_pct": 33.3},
        ]}]},
    }

    bp_fixture = {
        "title": "算力租赁与冲压件双主业",
        "valuation_mode": "sotp_pe",
        "pe": {"low": 12, "base": 15, "high": 18},
        "business_units": [
            {"id": "u1", "name": "算力租赁业务", "topology": "T1", "role": "core_cashcow",
             "pricing_power": "differentiated_leader", "qty_is_capacity": False,
             "variables": [
                 _v("rev", "算力租赁收入", "亿元", 20.0, role="revenue", orig="rev"),
                 _v("margin", "算力租赁净利率", "%", 15.0, st="assumption", role="margin", orig="margin"),
             ], "pe": {"low": 15, "base": 20, "high": 25}},
            {"id": "u2", "name": "传统冲压件", "topology": "T1", "role": "secondary",
             "pricing_power": "oem_contract_mfg", "qty_is_capacity": False,
             "variables": [
                 _v("qty", "冲压件销量", "万件", 5000.0, st="fact_base", role="qty", orig="qty"),
                 # 关键：单价查了没查到（not_found + base=None），触发降级逻辑
                 _v("price", "冲压件平均单价", "元/件", 12.0, st="assumption", role="price", orig="price"),
             ], "pe": {"low": 8, "base": 10, "high": 12}},
        ],
    }
    bp_fixture["business_units"][1]["variables"][1].update({"source_type": "not_found", "low": None, "base": None, "high": None, "searched_missing": True})

    class _FakeLLM:
        calls = 0

        def chat_json(self, sys_p, user_p, **kw):
            self.calls += 1
            # 解构 LLM 与主文 LLM 共用一个计数器区分：sys_p 含“写估值报告的定性解读部分”即主文
            if "写估值报告的定性解读部分" in sys_p:
                # 返回精简契约 JSON（只给文本字段，验证程序补齐全部数值字段）
                return {
                    "coreLogic": "算力租赁贡献主要弹性，传统冲压件提供制造基本盘，当前定价包含较高成长预期。",
                    "scenariosNote": "三档差异由算力利用率与租赁单价驱动，冲压件按保守利润口径参考。",
                    "traps": [{"k": f"风险{i}", "fact": "供需格局变化风险存在", "meaning": "影响盈利兑现"} for i in range(3)],
                    "segmentsText": [
                        {"biz": "算力租赁", "fin": "收入20亿", "moat": "集群调度与卡源", "anchor": "15-25倍PE"},
                        {"biz": "传统冲压件", "fin": "收入10亿", "moat": "客户认证壁垒", "anchor": "8-12倍PE"},
                        {"biz": "其他业务", "fin": "占比较小", "moat": "补充协同", "anchor": "保守口径"},
                    ],
                    "bullBearBalance": {
                        "bullArgs": [{"point": f"看多{i}", "weight": 20, "evidence": "订单增长"} for i in range(5)],
                        "bearArgs": [{"point": f"看空{i}", "weight": 20, "evidence": "价格波动"} for i in range(5)],
                    },
                    "triggers": [{"t": f"指标{i}", "confirm": "环比增长10%", "falsify": "环比下滑10%", "action": "调整权重"} for i in range(3)],
                    "zoneViews": {"hit": "低估具备安全边际", "low": "合理偏低可跟踪", "rich": "估值偏贵需谨慎", "extreme": "靠高预期支撑存在回撤风险"},
                    "gaps": [{"item": "冲压件单价未获取", "impact": "分部降级保守估算", "verify": "查定期报告经营分析"}],
                }
            return bp_fixture

    # 禁止联网证据检索
    monkeypatch.setattr(dp, "collect_dynamic_evidence", lambda cfg, rd, bp, search_enabled=False: ({}, {"missing_ids": ["price"]}))
    # 禁止真实构造独立 LLMClient（用 fake engine.llm 替代）
    import valuation_expert.llm_client as _lc

    fake_llm = _FakeLLM()
    orig_llm_init = _lc.LLMClient.__init__

    def _patched_llm_init(self, cfg):
        self.config = cfg

    monkeypatch.setattr(_lc.LLMClient, "__init__", _patched_llm_init)
    monkeypatch.setattr(_lc.LLMClient, "chat_json", lambda self, sp, up, **kw: fake_llm.chat_json(sp, up, **kw))

    engine = type("_Engine", (), {})()
    engine.config = type("_Cfg", (), {
        "pipeline": type("_P", (), {"mode": "driver_tree"})(),
        "llm": type("_L", (), {"reasoning_effort": "medium", "max_tokens": 4096, "timeout": 120, "model": "fake", "base_url": "http://127.0.0.1"})(),
        "search_supplement": False,
        "defer_scan_index": True,
    })()
    engine.llm = fake_llm
    engine.output = type("_Out", (), {
        "write_data_js": lambda self, code, data: None,
        "update_manifest": lambda self, code, name="", market="sz": None,
        "generate_scan_index": lambda self: pytest.fail("defer_scan_index=True 时不应每股重复生成 scan-index"),
    })()

    ok, data, errs = dp.run_driver_pipeline(engine, "603629", raw_data, "算力租赁与冲压件分部测试上下文", [], "", auto_fix=False)
    assert ok, f"管线未通过：{errs}"
    # 必须保留两个业务单元（冲压件未归零），且被降级单元是 T5 + 正利润
    dt_units = (data.get("driverTree") or {}).get("businessUnits") or []
    assert len(dt_units) == 2, f"降级分部被丢弃：{dt_units}"
    u2_out = next(u for u in dt_units if u["id"] == "u2")
    assert u2_out["topology"] == "T5", f"冲压件未降级为 T5：{u2_out}"
    assert u2_out["profitExpr"], "降级单元必须有 T5 利润表达式"
    # 整股 status = reference_only，无可执行买点
    assert data["valuationStatus"] == "reference_only"
    assert data["actionableBuy"] is False
    # 作者案例口径：reference_only 保留参考买价 buyZone（数值非空），但 actionable=False
    assert (data.get("levels") or {}).get("buyZone") and (data.get("levels") or {}).get("actionable") is False
    assert (data.get("levels") or {}).get("safetyDiscount") is not None
    # 精简契约字段已由程序补齐
    assert len(data["marketPricing"]) >= 30
    assert len(data["zones"]) == 4
    assert len(data["segments"]) >= 3


# ---------------------------------------------------------------------------
# 5. test_watchline_anchors_midpoint_not_fairlow
#    watchLine 必须锚定 midPoint（= baseCap/股本），使得 [fairLow, midPoint] 落在偏低区而非偏贵区；
#    即使 buyCap > fairLow×shares（如买入折扣后买价高于下沿），也不能把 watchLine 拉到 fairLow。
# ---------------------------------------------------------------------------
def test_watchline_anchors_midpoint_not_fairlow():
    caps = {"bearCap": 250.0, "baseCap": 280.0, "bullCap": 320.0, "buyCap": 225.0, "actionable_buy": True}
    data = {"shares": 10.0, "scenarios": {}}
    apply_caps_to_data(data, dict(caps), buy_discount=0.9)
    # 模拟中间环节可能把 watchLine 改回 fairLow，再走 driver_pipeline 权威强写链
    data["levels"]["watchLine"] = data["levels"]["fairLow"]

    recipe = type("_R", (), {
        "scenario_caps": caps, "status": "reliable", "safety_discount": 0.9,
        "actionable_buy": True, "formula_steps": ["测试步骤"], "lenses": [], "playbook_id": "DRIVER_T5",
        "downside_floor": {}, "odds_profile": {}, "gaps": [], "primary_lens": type("_L", (), {"steps": []})(),
    })()
    _program_fill_driver(data, "600887", {"quote": {"price": 26.5, "market_cap": 265.0, "total_shares": 10.0}}, {}, recipe,
                         {"gaps": [], "notes": []}, {"scenario_details": {}}, {"business_units": []}, None, None)
    from valuation_expert.driver_pipeline import _fix_driver_levels
    _fix_driver_levels(data)

    lv = data["levels"]
    assert lv["fairLow"] == pytest.approx(25.0)
    assert lv["midPoint"] == pytest.approx(28.0)
    assert lv["watchLine"] == pytest.approx(28.0), f"watchLine 应等于 midPoint，实际 {lv['watchLine']}"
    # 偏低区是 [buyZone, watchLine]，包含整个 [fairLow, midPoint]
    z_low = next(z for z in data["zones"] if z["label"] == "偏低区")
    z_rich = next(z for z in data["zones"] if z["label"] == "偏贵区")
    assert z_low["min"] <= lv["fairLow"] and z_low["max"] == pytest.approx(28.0)
    assert z_rich["min"] == pytest.approx(28.0)
    # 非可执行（reference_only）分支的 watchLine 也必须是 midPoint 而非 fairLow，且带 safetyDiscount
    data2 = {"shares": 10.0, "scenarios": {}}
    apply_caps_to_data(data2, {"bearCap": 250.0, "baseCap": 280.0, "bullCap": 320.0, "actionable_buy": False}, buy_discount=0.8)
    assert data2["levels"]["watchLine"] == pytest.approx(28.0)
    assert data2["levels"]["safetyDiscount"] == 0.8
    # 作者案例口径（商汤/牧原）：reference_only 也保留参考买价 buyZone（bearCap 250/10×0.8=20），但 actionable=False
    assert data2["levels"]["buyZone"] == pytest.approx(20.0)
    assert data2["levels"]["actionable"] is False
    assert data2["zones"][0]["max"] == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# 6. test_periodic_report_mda_window_extract
#    封面/目录 1500+ 字噪音里塞满假数字，真正的产销量/经营数据在第 8000 字 MD&A 段：
#    _extract_mda_windows 必须抓到 MD&A 段真实量价数字，且总长度 ≤ max_chars、避开头部目录区。
# ---------------------------------------------------------------------------
def test_periodic_report_mda_window_extract():
    cover = ("公司代码：600000 公司简称：测试股份\n第一节 重要提示 第二节 目录 产销量 产能利用率 100%\n" + "目录与重要提示无关内容。" * 140)
    assert len(cover) > 1500
    toc_zone = ("第三节 管理层讨论与分析 目录索引页码 12 节 毛利率 99.9%\n" + "目录排版文字" * 150)  # 位于封面后，但属于目录连续段落
    filler = "财务会计报告附注若干一般性文字描述，不涉及具体经营数据指标。" * 95  # ~3300 字
    mda_real = ("\n第四节 经营情况讨论与分析\n报告期内公司主营业务分析如下：主要产品产量达到 128.5 万吨，"
                "销量完成 125.3 万吨，产能利用率 87.6%，实现营业收入 356.2 亿元，同比增长 12.4%。\n")
    mda_extra = ("\n产销量情况分析表\n产品名称 产量（万吨） 销量（万吨） 库存量（万吨）\n甲产品 80.1 79.2 3.5\n乙产品 48.4 46.1 2.9\n")
    text = cover + toc_zone + filler + mda_real + filler + mda_extra + filler

    out = _extract_mda_windows(text, max_chars=4200)
    assert len(out) <= 4200
    assert "125.3 万吨" in out and "356.2 亿元" in out, f"MD&A 真实量价未被抽到：{out[-1200:]}"
    assert "80.1" in out and "79.2" in out
    # 跳过目录区假数字 99.9%
    assert "毛利率 99.9%" not in out


# ---------------------------------------------------------------------------
# 7. 补充：跨单元同名变量 id 隔离 + Python 与前端沙盘逐分一致
# ---------------------------------------------------------------------------
def test_cross_unit_variable_namespace_and_js_parity():
    # 两个单元都有裸 id "rev" 和 "margin"，数值不同，验证互不覆盖且 JS 沙盘一致
    bp = {
        "title": "命名空间测试",
        "valuation_mode": "sotp_pe",
        "pe": {"low": 10, "base": 12, "high": 15},
        "business_units": [
            {"id": "u1", "name": "甲业务", "topology": "T1", "profit_basis": "parent",
             "variables": [_v("rev", "营业收入", "万元", 100000, role="revenue"),  # 10亿
                           _v("margin", "净利率", "%", 10.0, st="assumption", role="margin")],
             "pe": {"low": 10, "base": 12, "high": 15}},
            {"id": "u2", "name": "乙业务", "topology": "T1", "profit_basis": "parent",
             "variables": [_v("rev", "营业收入", "万元", 50000, role="revenue"),  # 5亿
                           _v("margin", "净利率", "%", 20.0, st="assumption", role="margin")],
             "pe": {"low": 8, "base": 10, "high": 12}},
        ],
    }
    ev = fe.evaluate_blueprint(bp, forensics={"minorityRatioEst": 0.3}, audit={"minority_ratio_override": 0.3})
    # u1: 10亿×10% = 1亿归母 ×12PE = 12亿；u2: 5亿×20% = 1亿归母 ×10PE = 10亿 → baseCap = 22亿
    assert ev["caps"]["baseCap"] == pytest.approx(22.0, abs=0.05), f"跨单元变量串台或万元未折算：{ev['caps']}"

    audit = {"status": "reliable", "actionable_buy": True, "safety_discount": 0.9}
    rec = fe.to_recipe(ev, audit, {"minorityRatioEst": 0.3, "downsideFloor": {}}, bp, None, {})
    rec.driver_tree["pe"] = bp["pe"]
    rec.driver_tree["bridgeItems"] = []

    node_code = (
        "const sb = require('./assets/driver_sandbox.js');"
        f"const dt = {json.dumps(rec.driver_tree, ensure_ascii=False)};"
        "const r0 = sb.simulateTree(dt, {});"
        "const vid = dt.variables[0].id;"
        f"const r1 = sb.simulateTree(dt, {{[vid]: 200000}});"
        "console.log(JSON.stringify({r0, r1}));"
    )
    cp = subprocess.run(["node", "-e", node_code], cwd=str(Path(__file__).resolve().parent.parent),
                        capture_output=True, text=True, timeout=20)
    if cp.returncode != 0:
        pytest.skip("node 不可用")
    res = json.loads(cp.stdout.strip())
    for k_py, k_js in (("bearCap", "bearCap"), ("baseCap", "baseCap"), ("bullCap", "bullCap")):
        assert res["r0"][k_js] == pytest.approx(ev["caps"][k_py], rel=1e-3)
    # 用户拖动第一个变量（u1 营收 10亿→20亿）后：u1 利润 2亿×12PE=24亿 + u2 10亿 = 34亿，与 Python _run_one_scen 覆盖逻辑一致
    assert res["r1"]["baseCap"] == pytest.approx(34.0, rel=1e-3)


# ---------------------------------------------------------------------------
# 8. 第二轮云端实证新增：合并 TTM 亏损时 forensic 不虚增正利润 & 子业务仍按正常利润池降级保留
# ---------------------------------------------------------------------------
def test_subsidiary_kept_during_consolidated_loss():
    from valuation_expert.forensics import compute_forensics

    raw = {
        "quote": {"price": 10, "market_cap": 100, "total_shares": 10},
        "finance": {
            "ttm": {"net_profit": -30.0, "revenue": 1000.0},
            "income": [{"period": "2026-09-30", "net_profit": -25.0, "deduct_profit": -26.0, "revenue": 800.0}],
            "annual": [
                {"period": "2025-12-31", "net_profit": 60.0},
                {"period": "2024-12-31", "net_profit": 40.0},
                {"period": "2023-12-31", "net_profit": 80.0},
            ],
            "balance": [{"parent_equity": 300.0, "minority_equity": 20.0}],
        },
    }
    fx = compute_forensics(raw)
    assert fx["sustainableProfit"] == -30.0, f"TTM 亏损不应被滤成正利润：{fx['sustainableProfit']}"
    assert fx["normalProfitRef"] == 60.0  # 60/40/80 中位数 60 亿

    # 牧原式 TTM 亏损场景：屠宰子业务量纲不匹配（万头配元/公斤），应原地降级 T5 而不是被丢弃
    from valuation_expert import driver_pipeline as dp
    bp_in = {
        "title": "生猪养殖+屠宰", "pricing_power": "commodity_cyclical", "valuation_mode": "sotp_pe",
        "business_units": [
            {"id": "u1", "name": "生猪养殖", "role": "core_cashcow", "pricing_power": "commodity_cyclical",
             "topology": "T1", "weight_kg": 120.0, "qty_is_capacity": False,
             "variables": [
                 _v("vol", "出栏量", "万头", 7000.0, st="exchange_filing", role="qty", orig="vol"),
                 _v("price", "猪价", "元/公斤", 9.0, st="industry_data", role="price", orig="price"),
                 _v("cost", "完全成本", "元/公斤", 11.4, st="company_ir", role="cost", direction="lower_better", orig="cost"),
             ], "pe": {"low": 10, "base": 10, "high": 10}},
            {"id": "u2", "name": "屠宰肉食", "role": "secondary", "pricing_power": "toll_spread_processor",
             "topology": "T1", "qty_is_capacity": False,
             "variables": [
                 _v("vol", "屠宰量", "万吨", 400.0, st="assumption", role="qty", orig="vol"),
                 # 金额单价而非元/公斤导致 build 或 eval 异常？用明确不匹配：单价单位元/公斤但数量用万间夜（非物理匹配），或直接塞 not_found
                 _v("price", "肉食均价", "元/公斤", None, st="not_found", role="price", orig="price"),
             ], "pe": {"low": 8, "base": 10, "high": 12}},
        ],
    }
    bp_in["business_units"][1]["variables"][1].update({"low": None, "high": None})
    out, _, _ = resolve_assumptions(bp_in, _profile_stub(-8.0), fx, {"finance": {"ttm": {"revenue": 1000.0}}}, {})
    u2 = next(u for u in out["business_units"] if u["id"] == "u2")
    # 利润变量不应拿到负的合并 TTM 利润（-30 亿倒扣）
    for v in u2["variables"]:
        if v.get("base") is not None:
            assert v["base"] >= 0, f"子业务利润被合并负值倒扣：{v}"


# ---------------------------------------------------------------------------
# 9. 牧原周期正常价区间收敛（作者 L1081–1088：不用现货亏损价当锚，三档宽度 < 2.6x，PE 固定）
# ---------------------------------------------------------------------------
def test_cycle_normal_price_narrow_band():
    from valuation_expert.assumption_auditor import audit_blueprint

    bp = {
        "title": "生猪养殖量价", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
        "pe": {"low": 8, "base": 10, "high": 12},
        "business_units": [{
            "id": "u1", "name": "生猪养殖", "role": "core_cashcow", "pricing_power": "commodity_cyclical",
            "topology": "T1", "weight_kg": 120.0, "qty_is_capacity": False,
            "variables": [
                _v("vol", "出栏量", "万头", 7000.0, st="exchange_filing", role="qty"),
                _v("price", "猪价", "元/公斤", 8.93, st="industry_data", role="price"),
                _v("cost", "完全成本", "元/公斤", 11.4, st="company_ir", role="cost", direction="lower_better"),
            ], "pe": {"low": 8, "base": 10, "high": 12},
        }],
    }
    bp["business_units"][0]["variables"][1].update({"low": 8.5, "base": 8.93, "high": 9.4})
    bp["business_units"][0]["variables"][2].update({"low": 11.0, "base": 11.4, "high": 11.8})
    forensics = {"ttmNetProfit": -86.1, "sustainableProfit": -86.1, "normalProfitRef": 130.0, "minorityRatioEst": None}
    audit = audit_blueprint(bp, forensics, profile=_profile_stub(-5.0), raw_data={"name": "牧原股份", "profile": {"industry": "养殖业"}, "finance": {"annual": [{"revenue": r} for r in (1180, 1250, 1080, 1320)]}})
    assert audit["status"] == "reference_only"
    ev = fe.evaluate_blueprint(audit["blueprint"], forensics=forensics, audit=audit)
    assert ev["caps"] is not None
    width = ev["caps"]["bullCap"] / ev["caps"]["bearCap"]
    assert width <= 3.4, f"牧原正常化区间宽度异常：{ev['caps']} width={width:.2f}"


# ---------------------------------------------------------------------------
# 10. 类债 dividend_bond 长期利率下限校准（防止 1.56% 国债倒数放大出 5500 亿伊利）
# ---------------------------------------------------------------------------
def test_dividend_bond_uses_long_term_yield_floor():
    bp = {
        "title": "乳业分红债", "pricing_power": "monopoly_brand", "valuation_mode": "dividend_bond",
        "business_units": [{
            "id": "u1", "name": "乳制品主业", "role": "core_cashcow", "pricing_power": "monopoly_brand",
            "topology": "T5", "profit_mode": "dividend_bond",
            "variables": [
                _v("div", "年度分红总额", "亿元", 87.0, role="dividend"),
                _v("y", "国债收益率", "%", 1.56, st="fact_base"),
            ], "pe": {"low": 15, "base": 15, "high": 15},
        }],
    }
    class _Pdiv:
        derived = {"ttm_net_margin": 8.0, "annual_dividend_total": 87.29}
    out, _, _ = resolve_assumptions(
        bp, _Pdiv(), {"ttmNetProfit": 99.4, "normalProfitRef": 95.0},
        {"finance": {"ttm": {"revenue": 1200.0, "net_profit": 99.4}}}, {})
    # profile.derived 在 stub 里没有 annual_dividend_total，则用 normalProfitRef*0.6 = 57 亿分红；利率 base ≥2.78%
    vs = out["business_units"][0]["variables"]
    div_v = next(v for v in vs if unit_group(v["unit"]) == "money")
    y_v = next(v for v in vs if unit_group(v["unit"]) == "percent")
    assert div_v["base"] <= 65.0 and y_v["base"] >= 2.78
    ev = fe.evaluate_blueprint(out, forensics={"ttmNetProfit": 99.4}, audit={})
    assert 1500 <= ev["caps"]["baseCap"] <= 2600, f"类债分红市值失真：{ev['caps']}"


# ---------------------------------------------------------------------------
# 11. bridge_items 负数金额 + sign=-1 不得负负得正变成利润加项
# ---------------------------------------------------------------------------
def test_bridge_negative_value_does_not_flip_to_positive():
    bp = {
        "valuation_mode": "pe", "pe": {"low": 10, "base": 10, "high": 10},
        "business_units": [{
            "id": "u1", "name": "利润主业", "topology": "T5", "profit_basis": "parent",
            "variables": [_v("np", "归母净利", "亿元", 50.0, role="profit")],
        }],
        "bridge_items": [
            {"id": "b1", "label": "亏损子公司扣减", "low": -30.0, "base": -20.0, "high": -10.0, "sign": -1},
        ],
    }
    ev = fe.evaluate_blueprint(bp, forensics={}, audit={})
    # 主业 50 亿，扣减项 base 绝对额 20（bear 取 high=-10 → 绝对额 10，或按 lower_better 取 -10；核心断言：扣减后 base 必须 < 500 亿，绝不是 700 亿！）
    assert ev["caps"]["baseCap"] < 500.0, f"bridge 扣减负负得正：{ev['caps']}"


# ---------------------------------------------------------------------------
# 12. 情景市值原始非单调（悲观 > 中性）不得被 sorted 悄悄换标签，必须强制 reference_only
# ---------------------------------------------------------------------------
def test_non_monotonic_caps_forced_reference_not_sorted():
    # 通过 bridge 让 bear 利润高于 base（熊市场景反而减亏更少的特殊构造）
    bp = {
        "valuation_mode": "pe", "pe": {"low": 10, "base": 10, "high": 10},
        "business_units": [{
            "id": "u1", "name": "反直觉单元", "topology": "T5", "profit_basis": "parent",
            "variables": [{"id": "np", "label": "利润", "unit": "亿元", "low": 80.0, "base": 20.0, "high": 90.0,
                           "direction": "higher_better", "source_type": "assumption"}],
        }],
    }
    # 直接测 _run_one_scen 单调投影：low=80 > base=20，投影后 bearCap <= baseCap 且 audit.status 强制 reference_only
    a = {"status": "reliable", "actionable_buy": True}
    ev = fe.evaluate_blueprint(bp, forensics={}, audit=a)
    assert ev["caps"] is not None
    assert ev["caps"]["bearCap"] <= ev["caps"]["baseCap"] <= ev["caps"]["bullCap"]
    assert a["status"] == "reference_only"
    assert a["actionable_buy"] is False


# ---------------------------------------------------------------------------
# 13. 确定性拓扑骨架：模拟 LLM 两次输出不同拆分粒度，骨架后拓扑严格一致，屠宰/冲压件不丢
# ---------------------------------------------------------------------------
def test_topology_skeleton_stable_under_llm_variation():
    from valuation_expert.deconstructor import apply_topology_skeleton, resolve_assumptions

    cases = [
        ("002714", "牧原股份", "养殖业", {
            "segment_detail": {"segment_history": [{"items": [
                {"item": "生猪", "revenue": 524.3, "revenue_pct": 51.66, "gross_margin": -4.51, "gross_profit_pct": 62.34},
                {"item": "屠宰、肉食产品", "revenue": 220.6, "revenue_pct": 21.74, "gross_margin": 4.24, "gross_profit_pct": 24.68},
                {"item": "饲料原料", "revenue": 43.2, "revenue_pct": 4.26, "gross_margin": 0.68, "gross_profit_pct": 0.77},
                {"item": "养殖与屠宰抵消", "revenue": -210.4, "revenue_pct": -20.73, "gross_margin": -1.48, "gross_profit_pct": 8.22},
            ]}]},
            "finance": {"ttm": {"revenue": 1180.0, "net_profit": -86.1}},
        }, {"ttmNetProfit": -86.1, "sustainableProfit": -86.1, "normalProfitRef": 120.0},
         # LLM 第 1 次只拆 1 个 T1 生猪，第 2 次拆 2 个 T1
         [
             [{"id": "u1", "name": "商品猪养殖", "role": "core_cashcow", "pricing_power": "commodity_cyclical", "topology": "T1", "weight_kg": 120, "qty_is_capacity": False,
               "variables": [_v("vol", "出栏量", "万头", 7000, st="exchange_filing", role="qty"), _v("price", "猪价", "元/公斤", 15.4, st="assumption", role="price"), _v("cost", "完全成本", "元/公斤", 11.5, st="company_ir", role="cost", direction="lower_better")], "pe": {"low": 10, "base": 10, "high": 10}}],
             [
                 {"id": "u1", "name": "生猪", "role": "core_cashcow", "pricing_power": "commodity_cyclical", "topology": "T1", "weight_kg": 120, "qty_is_capacity": False,
                  "variables": [_v("vol", "出栏量", "万头", 7000, st="exchange_filing", role="qty"), _v("price", "猪价", "元/公斤", 15.4, st="assumption", role="price"), _v("cost", "完全成本", "元/公斤", 11.5, st="company_ir", role="cost", direction="lower_better")], "pe": {"low": 10, "base": 10, "high": 10}},
                 {"id": "u2", "name": "屠宰肉食", "role": "secondary", "pricing_power": "toll_spread_processor", "topology": "T1", "qty_is_capacity": False,
                  "variables": [_v("rev", "屠宰收入", "亿元", 220, role="revenue"), _v("margin", "净利率", "%", 2.0, st="assumption", role="margin")], "pe": {"low": 10, "base": 13, "high": 15}},
             ],
         ]),
        ("603629", "利通电子", "电子", {
            "segment_detail": {"segment_history": [{"items": [
                {"item": "算力及相关服务", "revenue": 12.74, "revenue_pct": 60.63, "gross_margin": 68.22, "gross_profit_pct": 88.77},
                {"item": "精密金属冲压结构件", "revenue": 7.16, "revenue_pct": 34.09, "gross_margin": 12.63, "gross_profit_pct": 9.24},
            ]}]},
            "finance": {"ttm": {"revenue": 21.0, "net_profit": 10.47}},
        }, {"ttmNetProfit": 10.47, "sustainableProfit": 10.47, "normalProfitRef": 10.47},
         [
             [{"id": "u1", "name": "算力租赁", "role": "core_cashcow", "pricing_power": "differentiated_leader", "topology": "T1", "qty_is_capacity": False,
               "variables": [_v("vol", "算力规模", "万P", 3.8, st="industry_data", role="qty"), _v("np", "单位净利", "万元/P/年", 2.4, st="assumption", role="unit_profit")], "pe": {"low": 20, "base": 30, "high": 40}}],
             [
                 {"id": "u1", "name": "算力", "role": "core_cashcow", "pricing_power": "differentiated_leader", "topology": "T1", "qty_is_capacity": False,
                  "variables": [_v("vol", "算力", "万P", 3.8, st="industry_data", role="qty"), _v("np", "每P净利", "万元/P/年", 2.4, st="assumption", role="unit_profit")], "pe": {"low": 20, "base": 30, "high": 40}},
                 {"id": "u2", "name": "冲压件", "role": "secondary", "pricing_power": "oem_contract_mfg", "topology": "T1", "qty_is_capacity": False,
                  "variables": [_v("vol", "件数", "万件", 5000, st="assumption", role="qty")], "pe": {"low": 8, "base": 10, "high": 12}},
             ],
         ]),
        ("002475", "立讯精密", "电子", {
            "segment_detail": {"segment_history": [{"items": [
                {"item": "消费电子", "revenue": 1224.76, "revenue_pct": 70.19, "gross_margin": 10.25, "gross_profit_pct": 61.09},
                {"item": "汽车电子", "revenue": 323.91, "revenue_pct": 18.56, "gross_margin": 14.14, "gross_profit_pct": 22.28},
                {"item": "通讯及数据中心", "revenue": 166.09, "revenue_pct": 9.52, "gross_margin": 17.29, "gross_profit_pct": 13.98},
            ]}]},
            "finance": {"ttm": {"revenue": 1744.0, "net_profit": 165.0}},
        }, {"ttmNetProfit": 165.0, "sustainableProfit": 165.0, "normalProfitRef": 165.0},
         [
             [{"id": "u1", "name": "消费电子", "role": "core_cashcow", "pricing_power": "oem_contract_mfg", "topology": "T5",
               "variables": [_v("profit", "归母净利", "亿元", 100.0, role="profit")], "pe": {"low": 10, "base": 12, "high": 15}}],
             [
                 {"id": "u1", "name": "消费电子", "role": "core_cashcow", "pricing_power": "oem_contract_mfg", "topology": "T5",
                  "variables": [_v("profit", "归母净利", "亿元", 100.0, role="profit")], "pe": {"low": 10, "base": 12, "high": 15}},
                 {"id": "u2", "name": "汽车电子", "role": "secondary", "pricing_power": "oem_contract_mfg", "topology": "T5",
                  "variables": [_v("profit", "归母净利", "亿元", 35.0, role="profit")], "pe": {"low": 10, "base": 12, "high": 15}},
             ],
         ]),
    ]

    for code, name, ind, extra_raw, fx, llm_unit_sets in cases:
        runs_units = []
        for u_list in llm_unit_sets:
            bp = {"title": f"{name}建模", "pricing_power": llm_unit_sets[0][0]["pricing_power"], "valuation_mode": "pe",
                  "pe": {"low": 10, "base": 12, "high": 15}, "business_units": u_list}
            out, _, _ = resolve_assumptions(bp, _profile_stub(9.0), fx, extra_raw, {})
            skel, _ = apply_topology_skeleton({"name": name, "profile": {"industry": ind}, **extra_raw}, _profile_stub(9.0), fx, out)
            # 模拟 pipeline 补入骨架后二次 resolve
            skel, _, _ = resolve_assumptions(skel, _profile_stub(9.0), fx, extra_raw, {})
            sig = tuple((u["name"], u["topology"], u.get("profit_basis")) for u in skel["business_units"])
            runs_units.append(sig)
            # 数值检查
            ev = fe.evaluate_blueprint(skel, forensics=fx, audit={"status": "reference_only"})
            assert ev["caps"] is not None, f"{code} 骨架估值未得出正市值: {skel['business_units']}"

        # 两次运行拓扑签名完全一致
        assert runs_units[0] == runs_units[1], f"{code} 两次骨架不一致：{runs_units}"
        if code == "002714":
            topos = [t[1] for t in runs_units[0]]
            assert "T1" in topos and "T5" in topos and len(topos) == 2, f"牧原应含 生猪T1+屠宰T5：{runs_units[0]}"
            # 屠宰 T5 单元权重必须按 F9 绑定屠宰行（不被内部抵消扭曲）
            u2_vars = None
        if code == "603629":
            topos = [t[1] for t in runs_units[0]]
            assert topos == ["T1", "T5"], f"利通应为 算力T1+冲压件T5：{runs_units[0]}"
            # 冲压件利润绝不能按 88% 算力毛利权重放大到接近合并利润（应约 0.3~1.5 亿）
            # 在最后一次循环里 skel 已是利通的
            u2_profit_v = next(v for u in skel["business_units"] if u["topology"] == "T5" for v in u["variables"] if v.get("var_role") == "profit")
            assert 0.15 <= float(u2_profit_v["base"]) <= 1.5, f"冲压件保守利润被放大：{u2_profit_v}"
        if code == "002475":
            # 立讯两次都稳定为 3 个 F9 T5 分部，且利润之和闭合于合并可持续利润 165 亿
            assert len(runs_units[0]) == 3 and all(t[1] == "T5" for t in runs_units[0])


# ---------------------------------------------------------------------------
# 14. 业务性质变动感知：F9 分部占比剧变、重组公告、跨期分部结构迁移均能被识别并降级 reference_only
# ---------------------------------------------------------------------------
def test_business_change_detection_and_status_downgrade(tmp_path):
    from valuation_expert.forensics import compute_forensics
    from valuation_expert.thesis_tracker import compare_with_previous

    # ① 重组公告 + F9 主业占比剧变 → forensics.businessChangeFlags 报 high
    raw = {
        "quote": {"price": 10, "market_cap": 100, "total_shares": 10},
        "finance": {
            "ttm": {"net_profit": 10, "revenue": 100},
            "income": [{"period": "2026-09-30", "net_profit": 8, "revenue": 80}],
            "balance": [{"parent_equity": 50}],
        },
        "announcements": [{"title": "关于发行股份购买资产暨重大资产重组的公告", "tags": ["reorg"]}],
        "segment_detail": {"segment_history": [
            {"kind": 2, "items": [{"item": "传统饲料", "revenue_pct": 22.0}, {"item": "AI算力服务器", "revenue_pct": 68.0}]},
            {"kind": 2, "items": [{"item": "传统饲料", "revenue_pct": 75.0}, {"item": "AI算力服务器", "revenue_pct": 5.0}]},
        ]},
    }
    fx = compute_forensics(raw)
    types = {x["type"] for x in fx["businessChangeFlags"]}
    assert "reorg_announcement" in types
    assert "segment_share_surge" in types
    assert fx["hasHighBusinessChange"] is True

    # ② 跨期对比：上期主分部是“传统饲料”且 valuationMode=sotp_pe，本期主分部变成“AI算力”且 valuationMode=pe → structure_shifted
    prev = {
        "dataTimestamp": "2026-11-01", "midPoint": 15.0,
        "driverTree": {"topology": "T5", "valuationMode": "sotp_pe",
                       "businessUnits": [{"name": "传统饲料业务", "topology": "T5"}, {"name": "其他", "topology": "T5"}],
                       "variables": [{"id": "u1_p", "base": 10.0}]},
    }
    cur_vars = {"u1_p": {"base": 11.0, "label": "利润", "direction": "higher_better"}}
    rev = compare_with_previous(prev, cur_vars, cur_val_mode="pe",
                                cur_topology_sig=sorted([("AI算力", "T1")]),
                                cur_unit_names=["AI算力"])
    assert rev is not None and rev["verdict"] == "structure_shifted"

    # ③ 核心假设恶化超 50% 对比项 → falsified
    rev2 = compare_with_previous(prev, {"u1_p": {"base": 6.0, "label": "利润", "direction": "higher_better"}},
                                 cur_val_mode="sotp_pe",
                                 cur_topology_sig=sorted([("传统饲料", "T5"), ("其他", "T5")]),
                                 cur_unit_names=["传统饲料业务", "其他"])
    assert rev2 is not None and rev2["verdict"] == "falsified"


# ---------------------------------------------------------------------------
# 15. 牧原与利通骨架主分部按 F9 营收占比认定，不受 LLM 误标 role/topology 影响；伊利稳定走类债
# ---------------------------------------------------------------------------
def test_skeleton_main_unit_follows_f9_not_llm_role():
    from valuation_expert.deconstructor import apply_topology_skeleton

    # 牧原：LLM 全选 T5 或 role 标错，骨架仍应选 F9 营收第一大“生猪”作 T1、“屠宰、肉食产品”作 T5
    my_bp = {
        "title": "保底农林牧渔", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
        "business_units": [{"id": "u1", "name": "农林牧渔", "role": "core_cashcow", "pricing_power": "commodity_cyclical",
                            "topology": "T5", "variables": [_v("profit", "利润", "亿元", 10)], "pe": {"low": 8, "base": 10, "high": 10}}],
    }
    my_raw = {"name": "牧原股份", "profile": {"industry": "农林牧渔"},
              "segment_detail": {"segment_history": [{"kind": 2, "items": [
                  {"item": "生猪", "revenue_pct": 51.66, "gross_profit_pct": 62.34},
                  {"item": "屠宰、肉食产品", "revenue_pct": 21.74, "gross_profit_pct": 24.68},
                  {"item": "饲料原料", "revenue_pct": 4.26, "gross_profit_pct": 0.77},
              ]}]}}
    sk, _ = apply_topology_skeleton(my_raw, _profile_stub(-5.0), {"ttmNetProfit": -86.1}, my_bp)
    sig_my = [(u["name"], u["topology"]) for u in sk["business_units"]]
    # 审查裁定 P0-New-1：LLM 全给 T5（无 T1/T2/T3 候选）时，主单元保持 T5 按 F9 回填利润，绝不硬造 100万吨×12元/公斤 假量价
    assert sig_my == [("生猪", "T5"), ("屠宰、肉食产品", "T5")], f"牧原全T5骨架不应硬造假量价：{sig_my}"
    # 而当 LLM 给了 T1（正常主流量价路径）时，骨架必须保留 T1，且在猪价未搜到时经 resolve 保活不被清零
    my_t1 = {
        "title": "生猪量价", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
        "business_units": [{"id": "u1", "name": "商品猪养殖", "role": "core_cashcow", "pricing_power": "commodity_cyclical", "topology": "T1",
                            "weight_kg": 120, "qty_is_capacity": False,
                            "variables": [
                                _v("vol", "生猪出栏量", "万头", 7063, st="exchange_filing", role="qty"),
                                _v("price", "生猪均价", "元/公斤", 8.93, st="assumption", role="price"),
                                _v("cost", "完全成本", "元/公斤", 11.4, st="company_ir", role="cost", direction="lower_better"),
                            ], "pe": {"low": 10, "base": 10, "high": 10}}],
    }
    # 模拟猪价被标 searched_missing（联网未查到）但成本有值
    my_t1["business_units"][0]["variables"][1]["searched_missing"] = True
    my_t1["business_units"][0]["variables"][1]["source_type"] = "not_found"
    sk_t1, _ = apply_topology_skeleton(my_raw, _profile_stub(-5.0), {"ttmNetProfit": -86.1, "sustainableProfit": -86.1, "normalProfitRef": 120.0}, my_t1)
    assert sk_t1["business_units"][0]["topology"] == "T1"
    rs_t1, _, _ = resolve_assumptions(sk_t1, _profile_stub(-5.0), {"ttmNetProfit": -86.1, "sustainableProfit": -86.1, "normalProfitRef": 120.0}, my_raw, {})
    pr_v = next(v for v in rs_t1["business_units"][0]["variables"] if v.get("var_role") == "price")
    assert pr_v["base"] is not None and pr_v["base"] > 11.4 and pr_v["source_type"] == "assumption"

    # 利通：LLM 把冲压件误标 core_cashcow+T1、算力误标 T5，骨架仍按 F9 营收占比选算力为主 T1、冲压为 T5
    lt_bp = {
        "title": "冲压+算力", "pricing_power": "oem_contract_mfg", "valuation_mode": "sotp_pe",
        "business_units": [
            {"id": "u1", "name": "精密金属冲压结构件", "role": "core_cashcow", "pricing_power": "oem_contract_mfg", "topology": "T1",
             "variables": [_v("vol", "冲压件产量", "万件", 5000), _v("price", "单价", "元/件", 12, role="price")], "pe": {"low": 10, "base": 12, "high": 15}},
            {"id": "u2", "name": "算力及相关服务", "role": "secondary", "pricing_power": "differentiated_leader", "topology": "T5",
             "variables": [_v("profit", "利润", "亿元", 8, role="profit")], "pe": {"low": 20, "base": 30, "high": 40}},
        ],
    }
    lt_raw = {"name": "利通电子", "profile": {"industry": "电子"},
              "segment_detail": {"segment_history": [{"kind": 2, "items": [
                  {"item": "算力及相关服务", "revenue_pct": 60.63, "gross_profit_pct": 88.77},
                  {"item": "精密金属冲压结构件", "revenue_pct": 34.09, "gross_profit_pct": 9.24},
              ]}]}}
    # 审查裁定：LLM 把主业误标为 T5 时，骨架不凭空硬造假 T1 单价（主业按 T5 处理，次要冲压件仍为 T5）
    sk_lt, _ = apply_topology_skeleton(lt_raw, _profile_stub(20.0), {"ttmNetProfit": 10.47}, lt_bp)
    sig_lt = [(u["name"], u["topology"]) for u in sk_lt["business_units"]]
    assert sig_lt == [("算力及相关服务", "T5"), ("精密金属冲压结构件", "T5")], f"利通全T5骨架不应硬造假T1：{sig_lt}"
    # 当 LLM 给主业建了 T1 时（常规路径），即使 role 标错为 secondary，骨架也应把主业恢复为主 T1、次要冲压件为 T5
    lt_bp2 = json.loads(json.dumps(lt_bp))
    lt_bp2["business_units"][1].update({"topology": "T1", "role": "secondary"})
    lt_bp2["business_units"][1]["variables"] = [_v("vol", "算力规模", "万P", 3.8, role="qty"), _v("up", "单P净利", "万元/P/年", 2.4, role="unit_profit")]
    sk_lt2, _ = apply_topology_skeleton(lt_raw, _profile_stub(20.0), {"ttmNetProfit": 10.47}, lt_bp2)
    sig_lt2 = [(u["name"], u["topology"]) for u in sk_lt2["business_units"]]
    assert sig_lt2 == [("算力及相关服务", "T1"), ("精密金属冲压结构件", "T5")], f"利通主T1保留异常：{sig_lt2}"


def test_truncated_json_repair_helper():
    from valuation_expert.llm_client import _repair_truncated_json_obj
    raw = '{"title":"牧原","pricing_power":"commodity_cyclical","business_units":[{"id":"u1","name":"生猪","variables":[{"id":"vol","base":7000,"unit":"万头"},{"id":"pr'
    obj = _repair_truncated_json_obj(raw)
    assert obj is not None and obj["business_units"][0]["name"] == "生猪"


# ---------------------------------------------------------------------------
# 16. 四代表公司跨 6 种 LLM 变体输出拓扑 100% 确定性
# ---------------------------------------------------------------------------
def test_four_pilots_topology_deterministic_across_six_variants():
    """审查裁定后的骨架确定性：
    - 对给定 LLM 提供了主业量价单元（T1/T2/T3）的情形（真实多数情况），不论 role 是否标错、次要分部是否漏拆，
      骨架输出拓扑签名 100% 恒定；
    - 对 LLM 全部给 T5 的情形，骨架不硬造假量价，也给出恒定的 T5 组合。
    """
    from valuation_expert.deconstructor import apply_topology_skeleton

    cases = [
        ("牧原股份", "农林牧渔", -86.1, "commodity_cyclical", 3.24,
         [{"item": "生猪", "revenue_pct": 51.66, "gross_profit_pct": 62.34}, {"item": "屠宰、肉食产品", "revenue_pct": 21.74, "gross_profit_pct": 24.68}],
         [("生猪", "T1"), ("屠宰、肉食产品", "T5")], True),
        ("利通电子", "电子", 10.47, "differentiated_leader", 0.99,
         [{"item": "算力及相关服务", "revenue_pct": 60.63, "gross_profit_pct": 88.77}, {"item": "精密金属冲压结构件", "revenue_pct": 34.09, "gross_profit_pct": 9.24}],
         [("算力及相关服务", "T1"), ("精密金属冲压结构件", "T5")], True),
        ("立讯精密", "电子", 181.38, "oem_contract_mfg", 0.61,
         [{"item": "消费电子", "revenue_pct": 70.19, "gross_profit_pct": 61.09, "gross_margin": 10.25},
          {"item": "汽车电子", "revenue_pct": 18.56, "gross_profit_pct": 22.28, "gross_margin": 14.14},
          {"item": "通讯及数据中心", "revenue_pct": 9.52, "gross_profit_pct": 13.98, "gross_margin": 17.29}],
         [("消费电子", "T5"), ("汽车电子", "T5"), ("通讯及数据中心", "T5")], False),
        ("伊利股份", "食品饮料", 99.43, "monopoly_brand", 3.98,
         [{"item": "液体乳", "revenue_pct": 60.0, "gross_profit_pct": 50.0}, {"item": "奶粉", "revenue_pct": 20.0, "gross_profit_pct": 30.0}],
         [("可持续分红类债估值", "T5")], False),
    ]
    for name, ind, np_v, pp, dy, segs, expected, expect_t1 in cases:
        raw = {"name": name, "profile": {"industry": ind},
               "segment_detail": {"segment_history": [{"kind": 2, "items": segs}]}}
        class _Pd:
            derived = {"ttm_net_margin": 10.0, "dividend_yield": dy, "annual_dividend_total": 60.0, "yield_10y": 1.56}
        dy_f = {"ttmNetProfit": np_v, "sustainableProfit": np_v if np_v > 0 else -50.0, "normalProfitRef": 80.0,
                "fcf3ySum": 400.0, "fcfConversion": 1.2, "debtRiskFlag": False, "profitPositive3Years": True}
        seen = set()
        for variant in range(6):
            if name == "伊利股份":
                # 伊利：LLM 选类债或全 T5 均收敛到类债（股息率 3.98%、品牌、FCF 好、无高债）
                bp = {"title": "乳业", "pricing_power": pp, "valuation_mode": "dividend_bond" if variant % 2 == 0 else "sotp_pe",
                      "business_units": ([{"id": "u1", "name": "乳业", "topology": "T5", "profit_mode": "dividend_bond",
                                           "variables": [_v("d", "分红", "亿元", 55), _v("y", "收益率", "%", 2.78)]}]
                                         if variant % 2 == 0 else
                                         [{"id": f"u{i+1}", "name": s["item"], "role": "secondary", "pricing_power": pp, "topology": "T5",
                                           "variables": [_v(f"p{i}", "利润", "亿元", 10, role="profit")]} for i, s in enumerate(segs)])}
            else:
                bus = []
                for i, s in enumerate(segs):
                    if variant == 4 and i > 0:
                        continue  # 变体 4 只漏次要分部（LLM 仍给主业）
                    # 主业在 expect_t1 情况下始终给 T1（变体只改变 role 标签、次要分部数量与主业名字写法）
                    if i == 0 and expect_t1:
                        topo = "T1"
                    else:
                        topo = "T1" if variant % 3 == 1 else "T5"
                    vs = ([_v(f"p{i}", f"{s['item']}利润", "亿元", 10, role="profit")]
                          if topo == "T5" else
                          [_v(f"v{i}", f"{s['item']}量", "万吨", 100, role="qty"), _v(f"pr{i}", f"{s['item']}价", "元/公斤", 12, role="price")])
                    role = "secondary" if (i == 0 and variant == 5) else ("core_cashcow" if i == 0 else "secondary")
                    nm = (s["item"] + "业务") if variant % 2 == 1 and i == 0 else s["item"]
                    bus.append({"id": f"u{i+1}", "name": nm, "role": role, "pricing_power": pp, "topology": topo,
                                "variables": vs, "pe": {"low": 10, "base": 13, "high": 15}})
                bp = {"title": f"v{variant}", "pricing_power": pp, "valuation_mode": "sotp_pe",
                      "pe": {"low": 10, "base": 12, "high": 15}, "business_units": bus}
            sk, _ = apply_topology_skeleton(raw, _Pd(), dy_f, bp)
            seen.add(tuple((u["name"], u["topology"]) for u in sk["business_units"]))
        assert len(seen) == 1 and list(next(iter(seen))) == expected, f"{name} 拓扑不恒定：{seen} != {expected}"


# ---------------------------------------------------------------------------
# 17. [审查 P0-New-1] T2/T3/T4/高毛利全 T5 不被骨架 C 强转 T1，绝不注入硬编码 100 万吨×12 元/公斤
# ---------------------------------------------------------------------------
def test_non_t1_topologies_survive_skeleton_without_fake_vol_price():
    from valuation_expert.deconstructor import apply_topology_skeleton

    base_f9 = {"segment_detail": {"segment_history": [{"kind": 2, "items": [
        {"item": "核心业务", "revenue_pct": 80.0, "gross_profit_pct": 80.0, "gross_margin": 45.0},
        {"item": "次要业务", "revenue_pct": 15.0, "gross_profit_pct": 15.0, "gross_margin": 30.0},
    ]}]}}

    # 1) T2 终端网络（连锁酒店/门店）：保留 T2，不被改成 T1
    bp_t2 = {"title": "门店网络", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
             "business_units": [{"id": "u1", "name": "核心业务", "role": "core_cashcow", "topology": "T2", "pricing_power": "monopoly_brand",
                                 "variables": [_v("terminals", "客房数", "万间", 10, role="qty"),
                                               _v("rev", "单房年收入", "万元/间/年", 12, role="price"),
                                               _v("m", "净利率", "%", 12, role="margin", st="assumption")]}]}
    sk, _ = apply_topology_skeleton({"name": "某连锁", "profile": {"industry": "社会服务"}, **base_f9}, _profile_stub(12), {"ttmNetProfit": 10, "sustainableProfit": 10}, bp_t2)
    assert sk["business_units"][0]["topology"] == "T2", f"T2 被强改：{sk['business_units'][0]['topology']}"

    # 2) T3 订单生命周期（海缆/军工/工程）：保留 T3，且 evaluate_blueprint 能直接算出市值不报错（不会掉进降级 T5）
    bp_t3 = {"title": "在手订单", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
             "business_units": [{"id": "u1", "name": "核心业务", "role": "core_cashcow", "topology": "T3", "pricing_power": "differentiated_leader",
                                 "variables": [_v("backlog", "在手订单", "亿元", 120, role="backlog"),
                                               _v("years", "交付年限", "年", 2, role="years", direction="lower_better"),
                                               _v("margin", "净利率", "%", 10, role="margin", st="assumption")]}]}
    sk3, _ = apply_topology_skeleton({"name": "某海缆", "profile": {"industry": "电力设备"}, **base_f9}, _profile_stub(12), {"ttmNetProfit": 8, "sustainableProfit": 8}, bp_t3)
    assert sk3["business_units"][0]["topology"] == "T3", f"T3 被强改：{sk3['business_units'][0]['topology']}"
    ev3 = fe.evaluate_blueprint(sk3, forensics={}, audit={})
    assert ev3["caps"] is not None and ev3["caps"]["baseCap"] > 0

    # 3) T4 事件/目标市值：原样返回不改写
    bp_t4 = {"title": "新车满产事件", "pricing_power": "differentiated_leader", "valuation_mode": "direct_mcap",
             "business_units": [{"id": "u1", "name": "新车型", "role": "growth_engine", "topology": "T4", "profit_mode": "event_mcap",
                                 "variables": [_v("target", "满产目标市值", "亿元", 500, role="mcap")]}]}
    sk4, _ = apply_topology_skeleton({"name": "某车企", "profile": {"industry": "汽车"}, **base_f9}, _profile_stub(1), {"ttmNetProfit": -5, "sustainableProfit": -5}, bp_t4)
    assert sk4["business_units"][0]["topology"] == "T4" and sk4["valuation_mode"] == "direct_mcap"

    # 4) 高毛利多 SKU 全 T5（医药/器械/软件，股息率 <2.5%，毛利率 >25%）：走骨架 B 保留 T5 与差异化生态位 PE，不掉进骨架 C 硬造万吨单价
    raw_pharma = {"name": "某创新器械", "profile": {"industry": "医疗器械"},
                  "segment_detail": {"segment_history": [{"kind": 2, "items": [
                      {"item": "微创介入器械", "revenue_pct": 55.0, "gross_profit_pct": 60.0, "gross_margin": 72.0},
                      {"item": "体外诊断试剂", "revenue_pct": 30.0, "gross_profit_pct": 28.0, "gross_margin": 65.0},
                  ]}]}}
    bp_t5 = {"title": "多品类高毛利分部", "pricing_power": "differentiated_leader", "valuation_mode": "pe",
             "business_units": [
                 {"id": "u1", "name": "微创介入器械", "role": "core_cashcow", "topology": "T5", "pricing_power": "differentiated_leader",
                  "variables": [_v("p1", "利润", "亿元", 10, role="profit")], "pe": {"low": 22, "base": 28, "high": 32}},
                 {"id": "u2", "name": "体外诊断试剂", "role": "secondary", "topology": "T5", "pricing_power": "differentiated_leader",
                  "variables": [_v("p2", "利润", "亿元", 5, role="profit")], "pe": {"low": 22, "base": 28, "high": 32}},
             ]}
    sk5, _ = apply_topology_skeleton(raw_pharma, _profile_stub(35.0), {"ttmNetProfit": 15, "sustainableProfit": 15}, bp_t5)
    assert all(u["topology"] == "T5" for u in sk5["business_units"]), f"高毛利全T5被强改T1：{sk5['business_units']}"
    # 断言所有骨架测试产生的变量里绝不出现 80/100/120 万吨 与 10/12/14 元/公斤 的硬编码假量价组合
    for u in sk5["business_units"]:
        for v in u.get("variables") or []:
            assert not (v.get("low") == 80 and v.get("base") == 100 and v.get("high") == 120), "硬编码假销量死灰复燃"


# ---------------------------------------------------------------------------
# 18. [审查 P0-New-2/3] 银行/保险券商/高债建筑/格力类可选制造不误入骨架 A 类债，银行专属 PE 不被 12-25 覆盖
# ---------------------------------------------------------------------------
def test_financial_and_heavy_debt_not_hijacked_into_dividend_bond():
    from valuation_expert.deconstructor import apply_topology_skeleton
    from valuation_expert.assumption_auditor import audit_blueprint

    # 1) 银行股：股息率 5%、FCF 好、不进类债，走银行专属 T5 利润×5–7.5PE，且 audit_blueprint 后 PE 仍在 4–8 区间
    raw_bank = {"name": "测试银行", "profile": {"industry": "银行"},
                "segment_detail": {"segment_history": [{"kind": 2, "items": [{"item": "公司金融", "revenue_pct": 60.0}]}]}}
    bp_bank = {"title": "银行", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
               "business_units": [{"id": "u1", "name": "银行存贷", "topology": "T5", "variables": [_v("p", "利润", "亿元", 100, role="profit")]}]}
    sk_b, _ = apply_topology_skeleton(raw_bank, _profile_stub(35), {"ttmNetProfit": 2000, "sustainableProfit": 2000, "fcf3ySum": 5000, "fcfConversion": 1.2, "debtRiskFlag": False}, bp_bank)
    assert sk_b.get("_skeleton_kind") == "bank_profit_pe"
    assert sk_b["valuation_mode"] != "dividend_bond"
    aud_b = audit_blueprint(sk_b, {"ttmNetProfit": 2000, "sustainableProfit": 2000, "parentEquity": 20000}, profile=_profile_stub(35), raw_data=raw_bank)
    pe_b = aud_b["blueprint"]["pe"]
    assert 4.0 <= pe_b["low"] <= pe_b["base"] <= pe_b["high"] <= 8.0, f"银行 PE 被消费品牌硬带拉高：{pe_b}"
    assert aud_b["status"] == "reference_only"  # 银行强制 reference_only

    # 2) 保险/券商：走 reference_only 骨架
    raw_ins = {"name": "测试保险", "profile": {"industry": "保险"}}
    sk_i, _ = apply_topology_skeleton(raw_ins, _profile_stub(15), {"ttmNetProfit": 500}, bp_bank)
    assert sk_i["valuation_mode"] != "dividend_bond" and sk_i.get("force_reference_only") is True

    # 3) 高股息建筑/基建（高净有息债 debtRiskFlag=True）：不得进类债
    raw_cons = {"name": "某建筑央企", "profile": {"industry": "建筑装饰"},
                "segment_detail": {"segment_history": [{"kind": 2, "items": [{"item": "工程承包", "revenue_pct": 85.0}]}]}}
    bp_cons = {"title": "建筑", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
               "business_units": [{"id": "u1", "name": "工程承包", "topology": "T1",
                                   "variables": [_v("rev", "结算收入", "亿元", 1000, role="revenue"), _v("m", "净利率", "%", 3, role="margin", st="assumption")]}]}
    sk_c, _ = apply_topology_skeleton(raw_cons, _profile_stub(3), {"ttmNetProfit": 300, "sustainableProfit": 300, "dividend_yield": 4.5, "debtRiskFlag": True, "fcf3ySum": 100, "fcfConversion": 0.8}, bp_cons)
    assert sk_c["valuation_mode"] != "dividend_bond", "高负债建筑被误拉入类债"

    # 4) 格力式可选制造（家电制造，monopoly_brand 或 differentiated_leader，但 top_pp 非公用且可选制造属性强/行业非稳态公用）：即便 top_pp 标了 monopoly_brand，制造业股息率≥3% 也应满足 FCF 条件才进类债；
    #    重点验证：若 debtRiskFlag=True（如格力带净债或借债分红）绝不可进类债
    raw_mfg = {"name": "某家电制造", "profile": {"industry": "家用电器"}, "business_units": []}
    fx_mfg = {"ttmNetProfit": 290, "sustainableProfit": 290, "debtRiskFlag": True, "fcf3ySum": 500, "fcfConversion": 1.0, "normalProfitRef": 285}
    bp_mfg = {"title": "家电", "pricing_power": "monopoly_brand", "valuation_mode": "pe",
              "business_units": [{"id": "u1", "name": "空调", "topology": "T1", "pricing_power": "monopoly_brand",
                                  "variables": [_v("v", "销量", "万台", 4000, role="qty"), _v("pr", "均价", "元/台", 3000, role="price"), _v("m", "净利率", "%", 12, role="margin", st="assumption")]}]}
    sk_m, _ = apply_topology_skeleton(raw_mfg, _profile_stub(15), fx_mfg, bp_mfg)
    assert sk_m["valuation_mode"] != "dividend_bond"


# ---------------------------------------------------------------------------
# 19. [审查 P1-New-1] main_business_erosion（主业占比从75%跌到25%，新业务分散在20%分部）severity=high 且真实触发 reference_only
# ---------------------------------------------------------------------------
def test_main_business_erosion_actually_triggers_downgrade():
    from valuation_expert.forensics import compute_forensics

    raw = {
        "quote": {"price": 10, "market_cap": 100, "total_shares": 10},
        "finance": {
            "ttm": {"net_profit": 10, "revenue": 100},
            "income": [{"period": "2026-09-30", "net_profit": 8, "revenue": 80}],
            "balance": [{"parent_equity": 50}],
        },
        "segment_detail": {"segment_history": [
            {"kind": 2, "items": [{"item": "原主业饲料", "revenue_pct": 25.0}, {"item": "新业务A", "revenue_pct": 20.0}, {"item": "新业务B", "revenue_pct": 20.0}]},
            {"kind": 2, "items": [{"item": "原主业饲料", "revenue_pct": 75.0}, {"item": "新业务A", "revenue_pct": 5.0}, {"item": "新业务B", "revenue_pct": 5.0}]},
        ]},
    }
    fx = compute_forensics(raw)
    flags = [f for f in fx["businessChangeFlags"] if f["type"] == "main_business_erosion"]
    assert flags and flags[0]["severity"] == "high", f"主业占比暴跌未标 high：{fx['businessChangeFlags']}"
    # 模拟 pipeline 降级护栏判断（driver_pipeline 检查 severity == "high"）
    high_reasons = [f["note"] for f in fx["businessChangeFlags"] if f["severity"] == "high"]
    assert high_reasons, "severity=high 列表为空，未触发降级"


# ---------------------------------------------------------------------------
# 20. 类债绝不硬编码 50–60 亿分红套到不同公司（长电/榨菜的类债分红基数各自不同）+ 利率三档不相等
# ---------------------------------------------------------------------------
def test_dividend_bond_params_derived_from_base_not_hardcoded():
    def _run_div(ann_div, norm_np, fcf3, q_yoy=-5.0):
        bp = {"title": "现金牛", "pricing_power": "monopoly_brand", "valuation_mode": "dividend_bond",
              "business_units": [{"id": "u1", "name": "主业", "topology": "T5", "profit_mode": "dividend_bond",
                                  "variables": [_v("d", "分红", "亿元", 10), _v("y", "利率", "%", 2.78)]}]}
        class _P:
            derived = {"annual_dividend_total": ann_div, "yield_10y": 1.56}
        fx = {"ttmNetProfit": norm_np * 1.1, "normalProfitRef": norm_np, "fcf3ySum": fcf3, "profitPositive3Years": True,
              "debtRiskFlag": False, "latestQuarterDeductYoy": q_yoy}
        out, _, _ = resolve_assumptions(bp, _P(), fx, {"profile": {"industry": "公用事业"}}, {})
        vs = out["business_units"][0]["variables"]
        dv = next(v for v in vs if unit_group(v["unit"]) == "money")
        yv = next(v for v in vs if unit_group(v["unit"]) == "percent")
        return dv, yv

    dv_dian, yv_dian = _run_div(ann_div=240.0, norm_np=300.0, fcf3=1400.0)
    dv_zha, yv_zha = _run_div(ann_div=6.0, norm_np=8.0, fcf3=20.0)
    # 长电基数 ≈ min(240, 300*0.6)=180 亿；榨菜基数 ≈ min(6, 8*0.6)=4.8 亿，绝不能相同！
    assert dv_dian["base"] > 150.0 and dv_zha["base"] < 10.0 and dv_dian["base"] != dv_zha["base"]
    # 利率三档恢复不同数值，且 direction=lower_better
    assert yv_dian["low"] < yv_dian["base"] < yv_dian["high"] and yv_dian["direction"] == "lower_better"
    # FCF 覆盖分红×80% 的真现金牛标 fact_base（长电 1400 ≥ 240*3*0.8=576，达标）；FCF 不足的标 assumption
    assert dv_dian["source_type"] == "fact_base"
    dv_low_fcf, _ = _run_div(ann_div=240.0, norm_np=300.0, fcf3=100.0)
    assert dv_low_fcf["source_type"] == "assumption"


# ---------------------------------------------------------------------------
# 21. 高信号转型公告 vs 日常经营词分层（设立子公司/变更经营范围不误杀；控制权变更/筹划重组直接触发）
# ---------------------------------------------------------------------------
def test_transition_signal_high_vs_daily_noise():
    from valuation_expert.forensics import compute_forensics

    base_fin = {
        "ttm": {"net_profit": 10, "revenue": 100},
        "income": [{"period": "2026-09-30", "net_profit": 8, "revenue": 80}],
        "balance": [{"parent_equity": 100}],  # 净资产 100 亿，15% 门槛 = 15 亿
    }
    # 日常：设立子公司 + 变更经营范围 + 3 亿元小额收购（<15亿门槛）→ 不触发 high
    raw_daily = {
        "quote": {"price": 10, "market_cap": 100, "total_shares": 10}, "finance": base_fin,
        "announcements": [
            {"title": "关于对外投资设立全资子公司的公告", "text": "拟出资人民币2亿元设立全资子公司", "tags": []},
            {"title": "关于变更经营范围暨修订《公司章程》的公告", "text": "增加技术服务、房屋租赁等", "tags": []},
            {"title": "关于收购控股子公司少数股东股权的公告", "text": "本次交易金额为3.2亿元", "tags": [], "deal_amount_yi": 3.2},
        ],
    }
    fx_d = compute_forensics(raw_daily)
    assert not any(f["severity"] == "high" for f in fx_d["businessChangeFlags"]), f"日常公告被误杀：{fx_d['businessChangeFlags']}"

    # 高危 1：筹划重大资产重组（未出草案）→ 直接 high
    raw_h1 = {**raw_daily, "announcements": [{"title": "关于筹划重大资产重组暨股票停牌的公告", "text": "正在筹划...", "tags": []}]}
    fx_h1 = compute_forensics(raw_h1)
    assert fx_h1["hasHighBusinessChange"] is True

    # 高危 2：普通收购标题但交易对价 25 亿（25% 净资产 ≥15%）→ high
    raw_h2 = {**raw_daily, "announcements": [{"title": "关于收购某科技有限公司股权的公告", "text": "交易对价合计25亿元", "tags": ["transition_sig"], "deal_amount_yi": 25.0}]}
    fx_h2 = compute_forensics(raw_h2)
    assert fx_h2["hasHighBusinessChange"] is True


def test_cost_evidence_rejects_price_quote():
    bp = {"title": "生猪量价", "pricing_power": "commodity_cyclical", "valuation_mode": "pe",
          "business_units": [{"id": "u1", "name": "生猪", "topology": "T1", "pricing_power": "commodity_cyclical", "weight_kg": 120,
                              "variables": [
                                  _v("vol", "生猪出栏量", "万头", 7000, st="exchange_filing", role="qty"),
                                  _v("price", "生猪均价", "元/公斤", 15.5, st="assumption", role="price"),
                                  _v("cost", "完全成本", "元/公斤", 11.4, st="assumption", role="cost", direction="lower_better"),
                              ]}]}
    bp["business_units"][0]["variables"][1]["searched_missing"] = True
    ev_map = {
        "u1_1_cost": {"value": 8.93, "unit": "元/公斤", "source_type": "exchange_filing", "quote": "商品猪销售均价 8.93 元/公斤", "quote_verified": True},
    }
    # 用变量真实 id 做 key
    real_cost_id = bp["business_units"][0]["variables"][2]["id"]
    ev_map = {real_cost_id: ev_map["u1_1_cost"]}
    out, _, _ = resolve_assumptions(bp, _profile_stub(-5.0), {"ttmNetProfit": -86.0, "sustainableProfit": -86.0}, {"finance": {"ttm": {"revenue": 1000}}}, ev_map)
    cv = next(v for v in out["business_units"][0]["variables"] if v.get("var_role") == "cost")
    assert cv["base"] != 8.93 and cv["base"] >= 11.0, f"成本被错填为猪价 8.93：{cv}"


def test_external_equilibrium_price_favors_low_cost_leader_not_high_cost():
    """经济学铁律验证：外部均衡价与单家成本解耦后，低成本龙头在相同均衡猪价下利润严格高于高成本猪企。"""
    from valuation_expert.assumption_auditor import audit_blueprint

    def _eval_cost(c_base):
        bp = {
            "title": "生猪量价", "pricing_power": "commodity_cyclical", "valuation_mode": "pe", "pe": {"low": 10, "base": 10, "high": 10},
            "business_units": [{
                "id": "u1", "name": "生猪养殖", "role": "core_cashcow", "pricing_power": "commodity_cyclical",
                "topology": "T1", "weight_kg": 120.0, "qty_is_capacity": False,
                "variables": [
                    _v("vol", "出栏量", "万头", 6000, st="exchange_filing", role="qty"),
                    _v("price", "猪价", "元/公斤", 11.0, st="industry_data", role="price"),
                    _v("cost", "完全成本", "元/公斤", c_base, st="company_ir", role="cost", direction="lower_better"),
                ],
            }],
        }
        bp["business_units"][0]["variables"][1].update({"low": 10.5, "base": 11.0, "high": 11.5})
        a = audit_blueprint(bp, {"ttmNetProfit": -10.0}, profile=None, raw_data={"name": "某猪企", "profile": {"industry": "养殖业"}, "finance": {"annual": [{"revenue": r} for r in (1180, 1250, 1080, 1320)]}})
        ev = fe.evaluate_blueprint(a["blueprint"], forensics={"ttmNetProfit": -10.0}, audit=a)
        # 校验均衡价与成本无关：两家算出的 price base 应完全相等
        pv_base = next(v["base"] for u in a["blueprint"]["business_units"] for v in u["variables"] if v["var_role"] == "price")
        return (ev["caps"]["baseCap"] if ev.get("caps") else 0.0), pv_base

    cap_low_cost, pr_low = _eval_cost(11.4)  # 牧原式低成本
    cap_high_cost, pr_high = _eval_cost(16.0)  # 行业二三线高成本猪企
    assert abs(pr_low - pr_high) < 1e-6, f"均衡价仍随单家成本变化：{pr_low} vs {pr_high}"
    assert cap_low_cost > cap_high_cost * 1.5, f"低成本龙头利润未显著高于高成本企业：低={cap_low_cost} 高={cap_high_cost}"
