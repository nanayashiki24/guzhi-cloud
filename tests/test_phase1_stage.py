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


def test_highlight_industry_l3_routes_ic_foundry_to_c3():
    # 中芯国际：一级行业只有"电子"，靠看点的申万三级"集成电路制造"命中 C3 产能驱动
    raw = _raw("电子", {"highlight": {"industry_l3": ["集成电路制造"],
                                   "concept_top": ["国家大基金持股"], "describe": "全球前二纯晶圆代工"}})
    c = classify(raw)
    assert c["company_class"] == "C3_capacity_driven"
    # 没有看点时只靠"电子"匹配不到（保持原行为）
    assert classify(_raw("电子"))["company_class"] != "C3_capacity_driven"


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
