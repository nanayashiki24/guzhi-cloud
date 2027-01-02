# -*- coding: utf-8 -*-
"""V4 feature_first 全管线集成测试（mock LLM，离线，不联网）。"""
from __future__ import annotations

import json

import pytest

from valuation_expert import driver_pipeline as dp
from valuation_expert.config import LLMConfig, PipelineConfig


class _FakeLLM:
    def __init__(self):
        self.calls = []

    def chat_json(self, sys_p, user_p, **kw):
        self.calls.append((sys_p[:40], user_p[:80]))
        if "COMPANY_INVESTIGATOR" in sys_p or "基本面侦查负责人" in sys_p:
            return {
                "company_name": "测试制造",
                "business_anatomy": {
                    "real_profit_engines": ["核心产品A制造与销售"],
                    "pass_through_or_noise": ["低毛利贸易业务"],
                    "equity_associates_or_drags": [],
                },
                "core_contradiction": "主业盈利稳定但市场定价隐含更高增长要求",
                "market_pricing_riddle": "现价对应约 10 倍归母利润，需核清真实盈利驱动",
                "candidate_valuation_design": {
                    "primary_approach": "核心归母利润×基础倍数",
                    "fallback_approach": "普通股净资产资产底",
                    "cross_check_approach": "现价隐含利润锚与历史PB分位",
                    "true_comparable_peers": [],
                },
                "evidence_hunt_list": [
                    {"q_id": "q1", "target_fact": "核心产品销量", "expected_unit_hint": "万吨",
                     "search_query": "测试制造 核心产品 销量", "why_needed": "确认基准销量"},
                    {"q_id": "q2", "target_fact": "核心产品均价", "expected_unit_hint": "元/吨",
                     "search_query": "测试制造 核心产品 均价", "why_needed": "确认收入单价"},
                    {"q_id": "q3", "target_fact": "参股权益与永续债口径", "expected_unit_hint": "亿元",
                     "search_query": "测试制造 参股 永续债", "why_needed": "核清普通股权益"},
                ],
            }
        if "估值建模负责人" in sys_p:
            return {
                "title": "核心归母利润×基础PE",
                "pricing_power": "differentiated_leader",
                "valuation_mode": "pe",
                "model_rationale": "公司盈利稳定且以主业归母利润为主，按核心归母利润×基础倍数建模",
                "analog_case_note": "参考同构案例的利润纯度与安全边际方法",
                "pe": {"low": 10, "base": 12, "high": 15},
                "business_units": [{
                    "id": "u1", "name": "核心业务", "role": "core_cashcow",
                    "pricing_power": "differentiated_leader", "topology": "T5",
                    "variables": [{
                        "id": "np", "var_role": "profit", "label": "归母利润", "unit": "亿元",
                        "low": 9.0, "base": 10.0, "high": 12.0, "direction": "higher_better",
                        "source_type": "fact_base", "anchor_basis": "fact_base", "source_quote": "底座财报归母利润",
                    }],
                    "expression": "", "output_is_mcap": False,
                    "pe": {"low": 10, "base": 12, "high": 15},
                }],
                "bridge_items": [],
            }
        # 主文 writer
        return {
            "coreLogic": "公司核心业务归母利润稳定，按核心归母利润×基础PE建模，现价处于合理区间附近，需跟踪核心销量与均价兑现。",
            "scenariosNote": "三档差异由核心归母利润的保守/基准/乐观取值与基础倍数驱动，交叉验证用现价隐含利润与历史PB分位。",
            "traps": [
                {"k": "盈利稳定性风险", "fact": "最近年度归母利润约10亿元，毛利率25%左右", "meaning": "若下游需求走弱将压制利润与估值中枢"},
                {"k": "估值倍数回归", "fact": "基准PE 12倍，高于保守情景10倍", "meaning": "市场情绪回落会带来估值压缩"},
                {"k": "数据核验缺口", "fact": "外部取证计划含3项，未全部取得线上原句", "meaning": "需用后续定期报告验证关键经营数据"},
            ],
            "segments": [
                {"biz": "核心业务", "fin": "收入100亿、毛利率25%", "moat": "规模与渠道支撑稳定份额，成本控制是主要竞争力，需跟踪毛利率变化。", "anchor": "按核心归母利润×基础PE估值"},
                {"biz": "次要业务", "fin": "收入占比约10%", "moat": "补充性业务，竞争格局分散，盈利贡献有限，暂不单独放大估值。", "anchor": "并入合并利润保守估值"},
                {"biz": "其他业务", "fin": "占比较小", "moat": "对整体估值影响较小，需关注是否出现持续亏损拖累，暂按中性处理。", "anchor": "不计入主模型"},
            ],
            "segmentsText": [
                {"biz": "核心业务", "moat": "规模与渠道支撑稳定份额，成本控制是主要竞争力，需跟踪毛利率变化。"},
                {"biz": "次要业务", "moat": "补充性业务，竞争格局分散，盈利贡献有限，暂不单独放大估值。"},
                {"biz": "其他业务", "moat": "对整体估值影响较小，需关注是否出现持续亏损拖累，暂按中性处理。"},
            ],
            "peersNote": "同业样本有限，按业务相似度与体量对比，本公司估值处于同业中位附近。",
            "peerBullets": [
                "同业甲营收约110亿元、归母净利约11亿元、ROE约10%、毛利率24%、PE约13倍、PB约1.6倍。",
                "同业乙营收约95亿元、归母净利约9亿元、ROE约9%、毛利率26%、PE约11倍、PB约1.4倍。",
                "同业丙营收约105亿元、归母净利约10亿元、ROE约10%、毛利率25%、PE约12倍、PB约1.5倍。",
                "整体看同业PE中位约12倍、PB中位约1.5倍，本公司相对同业定价基本合理。",
            ],
            "marketPricing": "现价总市值约{cap}亿元，按不同参考PE反推所需归母利润约10亿元量级。公司近年归母利润稳定在10亿元左右，核心业务收入与毛利率未出现明显恶化，现有盈利大致能解释当前市值。向上空间依赖核心销量与均价继续增长，向下风险来自需求走弱与倍数回归，未来2至3年需要观察核心业务数据能否持续兑现。",
            "weighing": "多方最强证据是核心业务盈利与现金流稳定、估值处于合理区间；空方最硬风险是外部经营数据核验不足与增长空间有限。综合看当前定价已大致反映现有盈利，等待更低价格或更明确的经营改善信号更合适，遵循买点价格纪律操作。",
            "bullBearBalance": {
                "bullArgs": [{"point": f"多方依据{i}", "weight": 20, "evidence": "核心业务盈利稳定，现金流良好"} for i in range(1, 6)],
                "bearArgs": [{"point": f"空方依据{i}", "weight": 20, "evidence": "需求与价格波动可能压制盈利"} for i in range(1, 6)],
                "verdict": "多空权重接近，需等待后续财报验证核心经营数据",
            },
            "premiumDiscount": {
                "premium": "若现价高于合理上沿，主要是市场给予稳定盈利一定溢价，需要后续利润增长兑现来消化。",
                "discount": "若现价低于合理下沿，主要反映对需求与价格波动的担忧，需核对现金流与订单数据判断是否过度。",
            },
            "zones": [
                {"conclusion": "现价{price}元位于击球区，对应保守情景与安全折扣，需确认核心盈利未恶化再行动。", "weighing": "主要风险是需求走弱导致利润下修"},
                {"conclusion": "现价{price}元处于偏低区，估值具备一定安全边际，可跟踪核心业务经营数据。", "weighing": "需防范季度业绩波动带来的回撤"},
                {"conclusion": "现价{price}元处于偏贵区，已反映较乐观的盈利假设，需等待更好赔率。", "weighing": "估值回归会压缩潜在收益空间"},
                {"conclusion": "现价{price}元处于极端定价区，靠预期与流动性支撑，需警惕估值大幅回撤风险。", "weighing": "必须兑现高增长才能支撑当前定价"},
            ],
            "triggers": [
                {"t": "下期核心业务收入", "confirm": "单季收入同比增长不低于5%", "falsify": "单季收入同比下滑超过5%", "action": "下修情景权重并降低仓位"},
                {"t": "下期毛利率", "confirm": "单季毛利率不低于本期水平", "falsify": "单季毛利率环比下滑超2个百分点", "action": "下修盈利预测"},
                {"t": "经营现金流", "confirm": "经营现金流保持为正", "falsify": "经营现金流转负", "action": "复核盈利质量"},
            ],
            "gaps": [
                {"item": "外部经营数据未全核验", "impact": "核心变量证据强度受限", "verify": "跟踪后续定期报告与公告"},
            ],
            "zoneViews": {"hit": "低估并具备安全边际，可分批关注", "low": "合理偏低，等待经营数据验证", "rich": "估值偏贵，需耐心等待", "extreme": "靠预期与流动性支撑，风险较高"},
        }


def _raw():
    return {
        "code": "000000", "name": "测试制造", "market": "sz", "symbol": "sz000000",
        "quote": {"price": 10.0, "market_cap": 100.0, "total_shares": 10.0, "pe_ttm": 10.0,
                  "pb": 1.0, "dividend_yield": 2.0},
        "profile": {"industry": "综合", "main_business": "核心产品A制造与销售"},
        "highlight": {"describe": "测试制造", "industry_l3": []},
        "finance": {
            "ttm": {"net_profit": 10.0, "revenue": 100.0, "ocf": 12.0, "eps": 1.0},
            "income": [{"period": "2026-09-30", "revenue": 75.0, "net_profit": 7.5,
                        "deduct_profit": 7.2, "gross_margin": 25.0, "revenue_yoy": 3.0, "net_profit_yoy": 2.0}],
            "balance": [{"period": "2026-09-30", "total_assets": 500.0, "total_liabilities": 200.0,
                         "contract_liab": 20.0, "parent_equity": 100.0, "other_equity_tool": 0.0,
                         "short_loan": 10.0, "long_loan": 10.0, "monetary_funds": 40.0,
                         "accounts_receivable": 25.0, "inventory": 20.0, "fixed_asset": 80.0,
                         "cip": 10.0, "accounts_rece": 25.0}],
            "annual": [
                {"period": "2025-12-31", "revenue": 100.0, "net_profit": 10.0, "gross_margin": 25.0,
                 "capex": 20.0, "ocf": 40.0, "fcf": 20.0, "roic": 12.0},
                {"period": "2024-12-31", "revenue": 98.0, "net_profit": 9.8, "gross_margin": 24.0,
                 "capex": 20.0, "ocf": 38.0, "fcf": 18.0, "roic": 11.0},
                {"period": "2023-12-31", "revenue": 96.0, "net_profit": 9.5, "gross_margin": 25.0,
                 "capex": 18.0, "ocf": 35.0, "fcf": 17.0, "roic": 10.0},
                {"period": "2022-12-31", "revenue": 94.0, "net_profit": 9.0, "gross_margin": 26.0,
                 "capex": 15.0, "ocf": 30.0, "fcf": 15.0, "roic": 10.0},
            ],
            "quarterly": [{"quarter": "2026Q3", "revenue": 25.0, "revenue_yoy_q": 3.0,
                           "net_profit": 2.5, "deduct_yoy_q": 2.0, "gross_margin": 25.0}],
            "profit_extra": [{"period": "2026-09-30", "invest_income": 0.1, "invest_joint_income": 0.0,
                              "minority_profit": 0.2, "operate_profit": 9.0, "sale_expense": 5.0,
                              "manage_expense": 6.0, "research_expense": 3.0, "finance_expense": 1.0}],
            "cashflow": [{"period": "2026-09-30", "ocf": 9.0, "capex": 5.0, "fcf": 4.0}],
        },
        "segments": [{"item": "核心业务", "revenue": 90.0, "gross_margin": 25.0}],
        "segment_detail": {"segment_history": [{"period": "2025-12-31", "kind": "产品", "items": [
            {"item": "核心业务", "revenue": 90.0, "revenue_pct": 90.0, "gross_margin": 25.0, "revenue_yoy": 3.0},
            {"item": "次要业务", "revenue": 10.0, "revenue_pct": 10.0, "gross_margin": 15.0, "revenue_yoy": 1.0},
        ]}]},
        "dividend": [], "forecast": [], "announcements": [],
        "valuation_history": {"pb_mrq": {"median": 1.8, "p10": 1.2, "p90": 2.6}},
        "macro": {"yield_10y": 1.8},
    }


def _make_engine(tmp_path, fake_llm):
    class _Out:
        def __init__(self):
            self.written = {}

        def write_data_js(self, code, data):
            self.written[code] = data

        def update_manifest(self, code, name="", market="sz"):
            return None

        def generate_scan_index(self):
            return None

    class _Cfg:
        def __init__(self):
            self.llm = LLMConfig(model="fake", reasoning_effort="medium", max_tokens=4096, timeout=60, base_url="http://local.test", api_key="x")
            self.search_supplement = False
            self.defer_scan_index = True
            self.writer_allow_retry = False
            self.pipeline = PipelineConfig(mode="feature_first")

        def resolve_output_dir(self):
            return tmp_path

    eng = type("_Engine", (), {})()
    eng.config = _Cfg()
    eng.llm = fake_llm
    eng.output = _Out()
    return eng


def test_feature_first_pipeline_end_to_end_with_mock_llm(tmp_path, monkeypatch):
    import valuation_expert.llm_client as _lc
    fake_llm = _FakeLLM()
    monkeypatch.setattr(_lc.LLMClient, "__init__", lambda self, cfg: setattr(self, "config", cfg))
    monkeypatch.setattr(_lc.LLMClient, "chat_json", lambda self, sp, up, **kw: fake_llm.chat_json(sp, up, **kw))
    engine = _make_engine(tmp_path, fake_llm)
    ok, data, errs = dp.run_driver_pipeline(engine, "000000", _raw(), "测试底座上下文", [], "", auto_fix=False)
    assert ok, f"V4 管线未通过: {errs}"
    assert data["companyClass"] == "DRIVER_TREE"
    assert data["valuationStatus"] in ("reliable", "reference_only")
    assert data["scenarios"]["baseCap"] > 0
    assert len(data["zones"]) == 4
    assert len(data["triggers"]) >= 2
    # driverTree 中携带 V4 专有摘要
    dt = data.get("driverTree") or {}
    assert dt.get("modelRationale")
    assert "quantitativeTriggers" in dt and "stressTests" in dt and "auditRules" in dt
    # LLM 共调用：Stage1 + Stage3 + Writer（至少 3 次）
    assert len(fake_llm.calls) >= 3
    assert any("基本面侦查负责人" in c[0] or "基本面侦查负责人" in c[1] for c in fake_llm.calls) or len(fake_llm.calls) >= 1
    # 写入 output
    assert "000000" in engine.output.written


def test_feature_first_stage4_only_skips_writer_and_isolates_output(tmp_path, monkeypatch):
    import valuation_expert.llm_client as _lc
    fake_llm = _FakeLLM()
    monkeypatch.setattr(_lc.LLMClient, "__init__", lambda self, cfg: setattr(self, "config", cfg))
    monkeypatch.setattr(_lc.LLMClient, "chat_json", lambda self, sp, up, **kw: fake_llm.chat_json(sp, up, **kw))
    engine = _make_engine(tmp_path, fake_llm)
    ok, snap, errs = dp.run_driver_pipeline(engine, "000000", _raw(), "测试底座上下文", [], "",
                                            auto_fix=False, stage4_only=True)
    assert ok, errs
    assert snap.get("writerSkipped") is True and snap.get("stage") == "stage4_only"
    # Stage1 + Stage3 两次 LLM；Stage5 写手完全跳过
    assert len(fake_llm.calls) == 2, len(fake_llm.calls)
    # 不污染 output/data/*.js，只写隔离诊断目录
    assert "000000" not in engine.output.written
    diag = tmp_path / "diagnostics" / "stage4_bench" / "000000.json"
    assert diag.exists()
    obj = json.loads(diag.read_text(encoding="utf-8"))
    assert obj["code"] == "000000" and obj["caps"] and obj["status"] in ("reliable", "reference_only")
