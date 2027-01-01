# -*- coding: utf-8 -*-
"""阶段 2 模块测试：三表 0-LLM 解析、Layer 0 秒级出清、CIP/CapEx 算子、蓝图缓存与行业公共标尺。"""
from __future__ import annotations

import pytest

import json
from pathlib import Path

from valuation_expert.report_tables import parse_report_tables, parse_volume_price_table
from valuation_expert.deterministic_report import should_layer0_clear, build_deterministic_report
from valuation_expert.validator import Validator


def test_volume_price_table_real_sailun_and_pileup():
    # 真实赛轮 Q3 经营数据公告表格文本格式
    t_sailun = (
        "主要产品 产量（万条） 销量（万条） 收入（万元）\n"
        "轮胎 2,528.09 2,433.79 1,048,975.37\n"
    )
    vp = parse_volume_price_table(t_sailun)
    assert len(vp) == 1 and vp[0]["item"] == "轮胎"
    assert vp[0]["sales"] == 2433.79 and vp[0]["production"] == 2528.09
    assert vp[0]["raw_unit"] == "万条"

    # 压货红旗：库存同比 60% 高于销量同比 10%（差 50pp >=35）且库存/销量 25% ≥20%
    t_pile = (
        "产销量情况分析表\n单位：万吨\n产品 生产量 销售量 库存量 生产量同比(%) 销售量同比(%) 库存量同比(%)\n"
        "螺纹钢 100 95 25 12.0 10.0 60.0\n"
    )
    vp2 = parse_volume_price_table(t_pile)
    assert len(vp2) == 1 and vp2[0]["inventory_pileup_flag"] is True


def test_subsidiary_loss_bridge_and_restricted_cash():
    t = (
        "主要控股参股公司分析\n单位：万元\n"
        "公司名称 类型 业务 注册资本 总资产 净资产 营业收入 营业利润 净利润\n"
        "重庆阿维塔科技有限公司 参股 汽车 500000 800000 200000 1500000 -450000 -380000\n"
        "所有权或使用权受到限制的资产\n单位：万元\n货币资金 185,000.00 保证金\n"
    )
    r = parse_report_tables(t)
    assert r["loss_drag_parent_yi"] < -20.0  # -38亿 × 80% = -30.4亿
    assert r["bridge_items"] and r["bridge_items"][0]["sign"] == -1
    assert r["restricted_cash_yi"] == 18.5  # 185000 万元 = 18.5 亿


def test_layer0_deep_loss_high_debt_clears_with_zero_llm_and_passes_validator():
    raw = {
        "code": "000002", "name": "万科测试", "market": "sz",
        "quote": {"price": 3.0, "market_cap": 358.0, "total_shares": 119.3, "pb": 0.35, "pe_ttm": -0.4},
        "profile": {"industry": "房地产"},
        "finance": {
            "ttm": {"net_profit": -800.0, "revenue": 2000.0, "ocf": -30.0},
            "income": [{"period": "2026-09-30", "net_profit": -600.0, "revenue": 1500.0}],
            "annual": [{"period": "2025-12-31", "net_profit": -880.0, "revenue": 3400.0, "net_profit": -880.0, "capex": 20.0}],
            "balance": [{"parent_equity": 800.0, "total_liabilities": 9000.0, "short_loan": 1800.0, "long_loan": 1600.0, "monetary_funds": 600.0}],
            "quarterly": [],
        },
        "segments": [{"item": "房地产开发", "revenue": 1800.0, "gross_margin": 8.0}],
    }
    fx = {
        "ttmNetProfit": -800.0, "sustainableProfit": -800.0, "parentEquity": 800.0, "netIbDebt": 2400.0,
        "shares": 119.3, "mcap": 358.0, "downsideFloor": {"floorCap": 400.0, "floorPrice": 3.35, "formulaText": "净资产扣应收存货"},
        "interestBearingDebt": 3400.0, "broadCash": 600.0, "fcf3ySum": -120.0,
    }
    info = should_layer0_clear(raw, fx)
    assert info is not None and info["kind"] == "deep_loss_high_debt"
    data = build_deterministic_report("000002", raw, fx, cross_reason=info)
    assert data["valuationStatus"] == "insufficient_anchor"
    assert data["actionableBuy"] is False
    # 作者商汤案例口径：insufficient_anchor 也以资产参考底给参考买入价（floorPrice 3.35），但 actionable=False
    assert data["levels"]["buyZone"] == pytest.approx(3.35)
    assert data["levels"]["actionable"] is False
    assert len(data["zones"]) == 4
    res = Validator(method_class=None).validate_json(data, "000002", raw_data=raw)
    assert res.ok, f"Layer 0 报告未通过 Validator: {res.errors}"


def test_layer0_bubble_and_rich_financial_rules():
    # 百倍泡沫无催化（PE 120 倍、扣非增速 10%、FCF 转化 0.3）
    raw_b = {
        "name": "某题材股", "profile": {"industry": "软件"},
        "quote": {"price": 50.0, "market_cap": 1000.0, "total_shares": 20.0, "pe_ttm": 120.0, "pb": 8.0},
        "finance": {"annual": [{"net_profit": 8.3}, {"net_profit": 7.0}, {"net_profit": 6.0}]},
    }
    fx_b = {"ttmNetProfit": 8.3, "latestQuarterDeductYoy": 10.0, "fcfConversion": 0.3, "parentEquity": 125.0, "netIbDebt": -30.0}
    info_b = should_layer0_clear(raw_b, fx_b)
    assert info_b is not None and info_b["kind"] == "bubble_pe"

    # 高 PB 无折价金融（银行 PB 1.8 vs 历史中位 0.8）
    raw_f = {"name": "某银行", "profile": {"industry": "银行"},
             "quote": {"pb": 1.8, "pe_ttm": 12.0}, "valuation_history": {"pb_mrq": {"median": 0.8}}, "finance": {}}
    fx_f = {"ttmNetProfit": 100.0, "parentEquity": 500.0, "netIbDebt": 0.0}
    info_f = should_layer0_clear(raw_f, fx_f)
    assert info_f is not None and info_f["kind"] == "rich_pb_financial"


def test_blueprint_cache_roundtrip(tmp_path: Path):
    from valuation_expert.blueprint_cache import load_cached_blueprint, save_cached_blueprint
    raw = {"finance": {"ttm": {"period": "2026-09-30"}}}
    bp = {"title": "测试蓝图", "business_units": [{"id": "u1", "topology": "T1", "variables": [{"id": "u1_v", "base": 10}]}]}
    save_cached_blueprint(tmp_path, "600001", raw, bp)
    loaded = load_cached_blueprint(tmp_path, "600001", raw)
    assert loaded is not None and loaded["business_units"][0]["id"] == "u1"
    # 财报期变化后不复用旧报告期缓存
    raw2 = {"finance": {"ttm": {"period": "2026-12-31"}}}
    assert load_cached_blueprint(tmp_path, "600001", raw2) is None


def test_sector_benchmarks_and_cip_forensics_operators():
    from valuation_expert.sector_benchmarks import aggregate_sector_benchmarks
    entries = [
        {"l3": "生猪养殖", "gross_margin_ttm": 12.0, "pb": 2.5, "debt_pe": 12.0, "gross_margin_5y_median": 15.0},
        {"l3": "生猪养殖", "gross_margin_ttm": 8.0, "pb": 2.0, "debt_pe": 10.0, "gross_margin_5y_median": 14.0},
        {"l3": "生猪养殖", "gross_margin_ttm": 10.0, "pb": 2.2, "debt_pe": 11.0, "gross_margin_5y_median": 16.0},
    ]
    agg = aggregate_sector_benchmarks(entries)
    assert agg["生猪养殖"]["gross_margin_median"] == 10.0 and agg["生猪养殖"]["pb_median"] == 2.2

    from valuation_expert.forensics import compute_forensics
    raw = {
        "quote": {"price": 10, "market_cap": 100, "total_shares": 10},
        "finance": {
            "ttm": {"net_profit": 10, "revenue": 100, "ocf": 30},
            "income": [{"period": "2026-09-30", "net_profit": 8, "revenue": 80}],
            "balance": [
                {"parent_equity": 50, "cip": 24.0, "fixed_asset": 40.0},
                {"parent_equity": 48, "cip": 20.0, "fixed_asset": 38.0},
                {"parent_equity": 46, "cip": 18.0, "fixed_asset": 36.0},
                {"parent_equity": 45, "cip": 15.0, "fixed_asset": 35.0},  # 同比 +60%，占固定资产 60% → 触发折旧悬崖
            ],
            "annual": [{"net_profit": 9, "capex": 10}, {"net_profit": 8, "capex": 10}, {"net_profit": 7, "capex": 10}],
        },
    }
    fx = compute_forensics(raw)
    assert fx["cipDepreciationCliff"] is True
