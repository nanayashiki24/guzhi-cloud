"""2026-12-28 阶段1测试：同花顺看点在底座/路由、prompt 新字段、valuationStatus、PR 诊断"""
import json

from sc_helpers import make_stock_js

import scripts.gen_api_json as ga
from valuation_expert.batch_runner import compute_valuation_status
from valuation_expert.data_sources.fetcher import DataFetcher
from valuation_expert.method_routing import classify


def _raw(industry="电子", extra=None):
    r = {
        "name": "测试股份",
        "quote": {"price": 10.0, "pe_ttm": 30.0, "pb": 1.0, "market_cap": 100, "total_shares": 10},
        "profile": {"industry": industry, "main_business": "测试"},
        "finance": {
            "ttm": {"net_profit": 5.0, "revenue": 20.0, "eps": 0.5},
            "income": [
                {"period": "2025-12-31", "net_profit": 5.0, "net_profit_yoy": 5.0,
                 "revenue": 20.0, "gross_margin": 20.0},
                {"period": "2024-12-31", "net_profit": 5.0, "net_profit_yoy": 5.0,
                 "revenue": 20.0, "gross_margin": 20.0},
            ],
            "balance": [{"debt_ratio": 30.0, "total_liabilities": 100.0}],
        },
        "segments": [], "dividend": [], "forecast": [],
    }
    if extra:
        r.update(extra)
    return r


def test_ic_foundry_routes_to_c7_capital_intensive_not_c3():
    # 中芯国际：一级行业只有"电子"，看点的申万三级"集成电路制造"不能命中 C3（C3 五因子无数据）；
    # 按 R7_6/c7 参考文档 → C7 成长终局 + capital_intensive=True（重资产 PB 锚）
    raw = _raw("电子", {"highlight": {"industry_l3": ["集成电路制造"],
                                   "concept_top": ["国家大基金持股"], "describe": "全球前二纯晶圆代工"}})
    raw["quote"]["pe_ttm"] = 110.0
    raw["finance"]["income"][0]["net_profit_yoy"] = 91.6
    raw["finance"]["income"][0]["net_profit"] = 73.1
    raw["finance"]["ttm"] = {"net_profit": 85.37, "revenue": 784.3, "eps": 1.0}
    raw["finance"]["cashflow"] = [{"period": "2026-09-30", "capex": 291.4, "fcf": -5.2}]
    c = classify(raw)
    assert c["company_class"] == "C7_growth_endgame"
    assert c["capital_intensive"] is True
    # 普通半导体行业词也已被移出 C3（没有看点的电子股也不会走 C3）
    assert classify(_raw("电子"))["company_class"] != "C3_capacity_driven"


def test_consumer_brand_high_margin_not_cycle():
    # 五粮液：毛利率 79.9%（历史区间 5.7pp 创高）不应判为 C1 周期股（品牌力≠价格周期）
    raw = _raw("食品饮料", {"highlight": {"industry_l3": ["白酒"], "concept_top": ["超级品牌"]}})
    raw["finance"]["income"] = [
        {"period": "2026-09-30", "net_profit": 5.0, "net_profit_yoy": 5.0, "revenue": 20.0, "gross_margin": 79.9},
        {"period": "2026-06-30", "net_profit": 5.0, "net_profit_yoy": 5.0, "revenue": 20.0, "gross_margin": 80.3},
        {"period": "2026-03-31", "net_profit": 5.0, "net_profit_yoy": 5.0, "revenue": 20.0, "gross_margin": 81.4},
        {"period": "2025-12-31", "net_profit": 5.0, "net_profit_yoy": 5.0, "revenue": 20.0, "gross_margin": 75.7},
    ]
    assert classify(raw)["company_class"] != "C1_cycle_price"


def test_capex_expansion_gate_for_c3():
    from valuation_expert.method_routing import capex_expansion_evidence, classify as cls
    # 在建工程/固定资产 ≥20% → 有扩张证据
    raw = _raw("电池", {"highlight": {"industry_l3": ["锂电池"]}})
    raw["finance"]["balance"] = [{"debt_ratio": 30, "total_liabilities": 100.0, "cip": 12.0, "fixed_asset": 50.0}]
    ok, ev = capex_expansion_evidence(raw)
    assert ok and "在建工程/固定资产" in ev
    assert cls(raw)["company_class"] == "C3_capacity_driven"
    # 无扩张证据（cip 很小、无同比数据）→ C3 不触发
    raw2 = _raw("电池", {"highlight": {"industry_l3": ["锂电池"]}})
    raw2["finance"]["balance"] = [{"debt_ratio": 30, "total_liabilities": 100.0, "cip": 1.0, "fixed_asset": 50.0}]
    ok2, ev2 = capex_expansion_evidence(raw2)
    assert ok2 is False and ev2 == ""
    assert cls(raw2)["company_class"] != "C3_capacity_driven"
    # 在建工程同比 ≥20%（同年同期对比）→ 有证据
    raw3 = _raw("光伏设备", {"highlight": {"industry_l3": ["光伏设备"]}})
    raw3["finance"]["balance"] = [
        {"period": "2026-09-30", "debt_ratio": 30, "total_liabilities": 100.0, "cip": 15.0, "fixed_asset": 200.0},
        {"period": "2025-09-30", "debt_ratio": 30, "total_liabilities": 100.0, "cip": 10.0, "fixed_asset": 190.0},
    ]
    ok3, ev3 = capex_expansion_evidence(raw3)
    assert ok3 and "在建工程同比" in ev3


def test_capacity_expanding_battery_not_hijacked_to_c1_by_margin_high():
    """鹏辉能源（作者 C3 案例）：毛利率从 12.5% 回升到 19.7% 创近6期新高 + 在建工程/固定资产 20%+ → C3 而非 C1"""
    raw = _raw("电力设备", {"highlight": {"industry_l3": ["锂电池"]}})
    raw["finance"]["income"] = [
        {"period": "2026-09-30", "net_profit": 5.0, "net_profit_yoy": 100.0, "revenue": 20.0, "gross_margin": 19.7},
        {"period": "2026-06-30", "net_profit": 4.0, "net_profit_yoy": 80.0, "revenue": 18.0, "gross_margin": 19.6},
        {"period": "2026-03-31", "net_profit": 3.0, "net_profit_yoy": 60.0, "revenue": 16.0, "gross_margin": 19.6},
        {"period": "2025-12-31", "net_profit": 2.0, "net_profit_yoy": 20.0, "revenue": 14.0, "gross_margin": 12.5},
    ]
    raw["quote"]["pe_ttm"] = 13.0
    raw["finance"]["balance"] = [{"debt_ratio": 40, "total_liabilities": 100.0, "cip": 13.0, "fixed_asset": 64.0}]
    c = classify(raw)
    assert c["company_class"] == "C3_capacity_driven", c
    # 同样的毛利率高位但没有产能扩张证据 → 仍可按毛利极值判 C1
    raw2 = _raw("电力设备", {"highlight": {"industry_l3": ["锂电池"]}})
    raw2["finance"]["income"] = raw["finance"]["income"]
    raw2["quote"]["pe_ttm"] = 13.0
    raw2["finance"]["balance"] = [{"debt_ratio": 40, "total_liabilities": 100.0, "cip": 1.0, "fixed_asset": 64.0}]
    assert classify(raw2)["company_class"] == "C1_cycle_price"


def test_heavy_asset_pb_anchor_for_smic():
    from valuation_expert.anchors import compute_heavy_asset_pb_anchors, format_heavy_asset_pb_directive
    raw = {"valuation_history": {"period_start": "2018", "period_end": "2026", "trading_days": 2181,
                                 "pb_mrq": {"p10": 2.51, "median": 4.32, "p90": 6.52, "min": 2.2}},
           "finance": {"balance": [{"parent_equity": 1728.7883}]},
           "quote": {"total_shares": 85.62518537}}
    a = compute_heavy_asset_pb_anchors(raw)
    assert a["pb"] == {"bear": 2.51, "base": 4.32, "bull": 6.52,
                       "history_median": 4.32, "history_p90": 6.52, "history_p10": 2.51}
    assert abs(a["fairLow"] - 50.7) < 0.1 and abs(a["fairMid"] - 87.2) < 0.1 and abs(a["fairHigh"] - 131.7) < 0.2
    txt = format_heavy_asset_pb_directive(a)
    assert "重资产 PB 锚" in txt and "R7_6" in txt and "不得编造" in txt


def test_highlight_industry_l3_routes_hog_farming_to_c1():
    # 牧原：一级行业"农林牧渔"，看点的申万三级"生猪养殖"命中 C1 周期（养殖）
    raw = _raw("农林牧渔", {"highlight": {"industry_l3": ["生猪养殖"], "describe": "生猪出栏量全球第一"}})
    assert classify(raw)["company_class"] == "C1_cycle_price"


def test_data_context_includes_highlight_and_new_fields():
    data = {
        "code": "688981", "name": "中芯国际",
        "quote": {"price": 109.55, "market_cap": 9380.0, "total_shares": 85.6, "pe_ttm": 109.9, "pb": 5.43},
        "profile": {"industry": "电子", "main_business": "晶圆代工"},
        "highlight": {"describe": "全球前二纯晶圆代工企业", "base_business": "集成电路晶圆代工",
                      "industry_l3": ["集成电路制造"], "concept_top": ["国家大基金持股"],
                      "business_nature": "其他"},
        "finance": {
            "ttm": {"period": "2026-09-30", "net_profit": 85.37, "revenue": 784.3, "eps": 0.997, "ocf": 364.2},
            "balance": [{"period": "2026-09-30", "total_assets": 3000.0, "parent_equity": 1728.8,
                         "minority_equity": 10.0, "debt_ratio": 34.5,
                         "short_loan": 156.0, "long_loan": 690.0, "current_liab_1y": 158.0,
                         "bond_payable": 5.0, "lease_liab": 0.1, "accounts_payable": 61.0}],
            "income": [], "cashflow": [], "annual": [], "quarterly": [],
        },
        "dividend": [], "segments": [{"category": "产品", "item": "集成电路晶圆代工", "revenue": 358.6,
                                      "revenue_pct": 92.8, "gross_margin": 22.8,
                                      "cost": 276.8, "gross_profit": 81.8, "period": "20260630"}],
        "forecast": [], "valuation_history": {}, "macro": {},
        "_fetch_errors": {"segments": "Timeout"},
    }
    ctx = DataFetcher(timeout=5).format_data_context(data)
    assert "同花顺看点" in ctx and "全球前二纯晶圆代工企业" in ctx
    assert "申万三级行业: 集成电路制造" in ctx
    assert "一年内到期非流动负债 158.0" in ctx and "应付债券 5.0" in ctx and "应付账款 61.0" in ctx
    assert "毛利额 81.8 亿" in ctx and "成本 276.8 亿" in ctx
    assert "市赚率 PR = PE/ROE = 22.2" in ctx
    assert "数据源缺口" in ctx and "segments(Timeout)" in ctx


def _vobj(**kw):
    d = {"shares": 10.0,
         "snapshot": {"epsTTM": 0.5, "peTTM": 30.0, "netProfitTTM": 5.0, "equityParent": 50.0, "bps": 5.0},
         "marketImplied": {"ttmRevenue": 20.0},
         "scenarios": {}}
    for k, v in kw.items():
        if k in ("epsTTM", "peTTM", "netProfitTTM", "equityParent", "bps"):
            d["snapshot"][k] = v
        else:
            d[k] = v
    return d


def test_valuation_status_levels():
    # 正常成长/价值 → reliable
    assert compute_valuation_status(_vobj(), {"company_class": "C0_general"})["level"] == "reliable"
    # 利润锚失效（微利）→ reference_only
    st = compute_valuation_status(_vobj(epsTTM=0.001, peTTM=6000, netProfitTTM=0.0058),
                                  {"company_class": "C0_general", "profit_anchor_broken": True,
                                   "profit_anchor_reasons": ["EPS(TTM)<0.02"]})
    assert st["level"] == "reference_only" and any("利润锚失效" in r for r in st["reasons"])
    # 净资产≤0 → insufficient_anchor
    st2 = compute_valuation_status(_vobj(netProfitTTM=-5.0, equityParent=-1.0, epsTTM=-0.5, peTTM=-10),
                                   {"company_class": "C0_general", "profit_anchor_broken": True})
    assert st2["level"] == "insufficient_anchor"
    # C2 高负债且 ROE<25 → reference_only
    st3 = compute_valuation_status(_vobj(netProfitTTM=5.0, equityParent=50.0),
                                   {"company_class": "C2_high_debt"})
    assert st3["level"] == "reference_only" and any("高负债" in r for r in st3["reasons"])
    # C7 且 PE(TTM)>80 → reference_only
    st4 = compute_valuation_status(_vobj(peTTM=110.0), {"company_class": "C7_growth_endgame"})
    assert st4["level"] == "reference_only" and any("终局依赖" in r for r in st4["reasons"])
    # C3 产能驱动且 PE>80（中芯国际 PE 110）→ reference_only；正常 PE 的 C3 → reliable
    st5 = compute_valuation_status(_vobj(peTTM=110.0), {"company_class": "C3_capacity_driven"})
    assert st5["level"] == "reference_only"
    assert compute_valuation_status(_vobj(peTTM=25.0), {"company_class": "C3_capacity_driven"})["level"] == "reliable"


def test_api_summary_carries_status_and_pr(tmp_path):
    raw = make_stock_js("000001", "甲")
    d = json.loads(raw.split("=", 2)[2].strip().rstrip(";"))
    d["valuationStatus"] = "reference_only"
    d["earningsPower"] = {"roeTTM": 5.0, "prRatio": 6.0}
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "000001.js").write_text(
        'window.GUZHI = window.GUZHI || {};\nwindow.GUZHI["000001"] = '
        + json.dumps(d, ensure_ascii=False) + ";\n", encoding="utf-8")
    out = ga.generate(tmp_path / "api" / "guzhi.json", out_dir=tmp_path)
    summ = json.loads(out.read_text(encoding="utf-8"))
    it = summ["items"]["000001"]
    assert it["valuationStatus"] == "reference_only" and it["prRatio"] == 6.0
