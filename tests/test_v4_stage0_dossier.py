# -*- coding: utf-8 -*-
"""V4 Stage 0：全景原始数据底座（0 LLM）具名测试。"""
from __future__ import annotations

from valuation_expert.data_sources import finance as finmod
from valuation_expert.data_sources import f9
from valuation_expert.forensics import compute_forensics
from valuation_expert.raw_dossier import build_full_spectrum_dossier


def _Resp(rows):
    return {"result": {"data": rows}}


def test_finance_fetch_income_extra_parses_v4_columns(monkeypatch):
    seen = []
    rows = [{
        "REPORT_DATE": "2026-09-30 00:00:00",
        "INVEST_INCOME": 1.2e8, "INVEST_JOINT_INCOME": 0.8e8, "MINORITY_INTEREST": 0.5e8,
        "OPERATE_PROFIT": 20e8, "SALE_EXPENSE": 4e8, "MANAGE_EXPENSE": 2e8,
        "RESEARCH_EXPENSE": 3e8, "FINANCE_EXPENSE": -0.5e8,
        "ASSET_IMPAIRMENT_LOSS": 0.3e8, "CREDIT_IMPAIRMENT_LOSS": 0.2e8,
        "FAIRVALUECHANGE_INCOME": 0.4e8, "ASSET_DISPOSAL_INCOME": 0.1e8, "OTHER_INCOME": 0.6e8,
    }]

    def fake_get_json(session, url, params=None, **kw):
        seen.append(params.get("columns"))
        assert "SALE_EXPENSE" in params.get("columns")
        return _Resp(rows)

    monkeypatch.setattr(finmod, "get_json", fake_get_json)
    monkeypatch.setattr(finmod, "make_session", lambda: object())
    monkeypatch.setattr(finmod, "require", lambda k: "http://example.invalid/fin")
    out = finmod.fetch_income_extra("600519", "sh", num_periods=2)
    assert out and out[0]["operate_profit"] == 20.0
    assert out[0]["sale_expense"] == 4.0 and out[0]["research_expense"] == 3.0
    assert out[0]["asset_impairment_loss"] == 0.3 and out[0]["credit_impairment_loss"] == 0.2
    assert out[0]["invest_joint_income"] == 0.8 and out[0]["minority_profit"] == 0.5
    assert "SALE_EXPENSE" in seen[0]


def test_finance_fetch_income_extra_falls_back_to_old_columns(monkeypatch):
    calls = []
    rows = [{"REPORT_DATE": "2026-09-30 00:00:00", "INVEST_INCOME": 1e8,
             "INVEST_JOINT_INCOME": 0.5e8, "MINORITY_INTEREST": 0.2e8}]

    def fake_get_json(session, url, params=None, **kw):
        calls.append(params.get("columns"))
        if "SALE_EXPENSE" in params.get("columns"):
            return _Resp([])
        return _Resp(rows)

    monkeypatch.setattr(finmod, "get_json", fake_get_json)
    monkeypatch.setattr(finmod, "make_session", lambda: object())
    monkeypatch.setattr(finmod, "require", lambda k: "http://example.invalid/fin")
    out = finmod.fetch_income_extra("600519", "sh", num_periods=2)
    assert out and out[0]["invest_joint_income"] == 0.5
    assert len(calls) >= 2 and "SALE_EXPENSE" in calls[0] and "SALE_EXPENSE" not in calls[1]


def test_f9_segment_detail_region_history_and_split(monkeypatch):
    code = "000157"
    rows = []
    for p, rev, gm in (("20231231", 50e8, 20.0), ("20241231", 60e8, 21.0), ("20251231", 70e8, 22.0)):
        rows.append({"N001": p, "N001_1": 2, "N002": "工程机械", "N003": rev, "N007": rev * gm / 100, "N009": gm})
    rows += [
        {"N001": "20241231", "N001_1": 3, "N002": "境内", "N003": 40e8, "N007": 7.2e8, "N009": 18.0},
        {"N001": "20241231", "N001_1": 3, "N002": "境外", "N003": 20e8, "N007": 5.4e8, "N009": 27.0},
        {"N001": "20251231", "N001_1": 3, "N002": "境内", "N003": 40e8, "N007": 7.2e8, "N009": 18.0},
        {"N001": "20251231", "N001_1": 3, "N002": "境外", "N003": 30e8, "N007": 8.7e8, "N009": 29.0},
    ]
    monkeypatch.setattr(f9, "fetch_segments", lambda c, years_back=5: (f9._SEG_ROWS_CACHE.__setitem__(f"{c}:5", rows), [])[1])
    out = f9.fetch_segment_detail(code)
    assert len(out["region_history"]) >= 2
    split = out["region_split"]
    assert split and split["domestic_pct"] and split["overseas_pct"]
    assert split["overseas"]["revenue"] == 30.0 and split["domestic"]["revenue"] == 40.0
    assert split["overseas_yoy_minus_domestic_yoy"] == 50.0
    assert split["gm_gap_pp"] == 11.0
    hist0 = out["region_history"][0]["items"]
    ovs = [x for x in hist0 if x["item"] == "境外"][0]
    assert ovs["revenue_yoy"] == 50.0 and ovs["gm_yoy_pp"] == 2.0


def _raw_v4():
    return {
        "name": "测试制造",
        "quote": {"price": 10.0, "market_cap": 500.0, "pb": 1.5, "total_shares": 50.0, "pe_ttm": 12.0},
        "profile": {"industry": "专用设备"},
        "valuation_history": {"pb_mrq": {"median": 2.0, "p10": 1.2, "p90": 3.2}},
        "finance": {
            "ttm": {"net_profit": 40.0, "revenue": 300.0, "ocf": 60.0, "eps": 0.8},
            "income": [{"period": "2026-09-30", "revenue": 220.0, "net_profit": 30.0, "deduct_profit": 26.0,
                        "gross_margin": 25.0, "revenue_yoy": 10.0, "net_profit_yoy": 8.0}],
            "balance": [
                {"period": "2026-09-30", "total_assets": 1000.0, "total_liabilities": 550.0,
                 "contract_liab": 100.0, "parent_equity": 400.0, "other_equity_tool": 50.0,
                 "short_loan": 80.0, "long_loan": 90.0, "bond_payable": 30.0,
                 "monetary_funds": 120.0, "trading_fin_assets": 20.0,
                 "accounts_receivable": 120.0, "inventory": 110.0},
                {"period": "2025-09-30", "total_assets": 900.0, "total_liabilities": 500.0,
                 "contract_liab": 90.0, "parent_equity": 360.0, "other_equity_tool": 50.0,
                 "accounts_receivable": 100.0, "inventory": 90.0},
            ],
            "cashflow": [{"period": "2026-09-30", "ocf": 60.0, "capex": 20.0, "fcf": 40.0}],
            "annual": [
                {"period": "2025-12-31", "revenue": 280.0, "net_profit": 38.0, "gross_margin": 26.0, "capex": 25.0, "ocf": 65.0, "fcf": 40.0, "roic": 9.0},
                {"period": "2024-12-31", "revenue": 260.0, "net_profit": 35.0, "gross_margin": 24.0, "capex": 30.0, "ocf": 55.0, "fcf": 25.0, "roic": 8.0},
                {"period": "2023-12-31", "revenue": 250.0, "net_profit": 33.0, "gross_margin": 22.0, "capex": 35.0, "ocf": 45.0, "fcf": 10.0, "roic": 7.0},
                {"period": "2022-12-31", "revenue": 240.0, "net_profit": 30.0, "gross_margin": 28.0, "capex": 20.0, "ocf": 40.0, "fcf": 20.0, "roic": 6.0},
            ],
            "quarterly": [
                {"quarter": "2026Q3", "revenue": 80.0, "revenue_yoy_q": 12.0, "net_profit": 11.0, "deduct_yoy_q": 9.0, "gross_margin": 25.0},
                {"quarter": "2026Q2", "revenue": 75.0, "revenue_yoy_q": 8.0, "net_profit": 10.0, "deduct_yoy_q": 6.0, "gross_margin": 24.5},
            ],
            "profit_extra": [{
                "period": "2026-09-30", "invest_income": 4.0, "invest_joint_income": 3.0, "minority_profit": 2.0,
                "operate_profit": 36.0, "sale_expense": 10.0, "manage_expense": 12.0, "research_expense": 8.0,
                "finance_expense": 2.0, "asset_impairment_loss": 1.5, "credit_impairment_loss": 1.0,
                "fairvalue_change_income": 0.5, "asset_disposal_income": 0.2, "other_income": 1.0,
            }],
        },
        "segment_detail": {
            "segment_history": [{"period": "2025-12-31", "kind": "产品", "items": [
                {"item": "A", "revenue": 200.0, "revenue_pct": 71.0, "gross_margin": 30.0, "revenue_yoy": 12.0},
                {"item": "B", "revenue": 80.0, "revenue_pct": 29.0, "gross_margin": 12.0, "revenue_yoy": -5.0},
            ]}],
            "region_history": [{"period": "2025-12-31", "items": [
                {"item": "境内", "revenue": 180.0, "revenue_pct": 64.0, "gross_margin": 22.0, "revenue_yoy": 5.0},
                {"item": "境外", "revenue": 100.0, "revenue_pct": 36.0, "gross_margin": 30.0, "revenue_yoy": 25.0},
            ]}],
            "region_split": {"period": "2025-12-31", "domestic_pct": 64.0, "overseas_pct": 36.0,
                             "domestic": {"revenue": 180.0, "gross_margin": 22.0, "revenue_yoy": 5.0},
                             "overseas": {"revenue": 100.0, "gross_margin": 30.0, "revenue_yoy": 25.0},
                             "gm_gap_pp": 8.0, "overseas_yoy_minus_domestic_yoy": 20.0},
        },
        "announcements": [{"date": "2026-10-15", "title": "关于签署框架协议的公告", "text": "公司拟在东南亚建设新产线，预计2027年投产，框架协议金额不超过30亿元。"}],
    }


def test_profit_purity_rolling_ttm_from_profit_extra():
    raw = _raw_v4()
    pe = raw["finance"]["profit_extra"][0]
    raw["finance"]["profit_extra"] = [
        dict(pe, period="2026-09-30", invest_joint_income=9.8, invest_income=10.5,
             fairvalue_change_income=0.5, asset_disposal_income=0.2, other_income=1.0),
        dict(pe, period="2025-12-31", invest_joint_income=12.0, invest_income=13.0,
             fairvalue_change_income=0.6, asset_disposal_income=0.3, other_income=1.2),
        dict(pe, period="2025-09-30", invest_joint_income=7.0, invest_income=8.0,
             fairvalue_change_income=0.4, asset_disposal_income=0.1, other_income=0.8),
    ]
    raw["finance"]["ttm"]["net_profit"] = 50.0
    fx = compute_forensics(raw, None)
    pp = fx["profitPurity"]
    # TTM = 本期YTD + 上年全年 - 上年同期YTD
    assert abs(pp["associateJointIncome"] - (9.8 + 12.0 - 7.0)) < 1e-6
    _raw_noise = ((0.5 + 0.2 + 1.0) + (0.6 + 0.3 + 1.2) - (0.4 + 0.1 + 0.8))
    assert abs(pp["nonRecurringNoise"] - round(_raw_noise * 0.85, 4)) < 1e-3
    assert pp["baseProfitTTM"] == 50.0 and pp["periodMonths"] == 9
    assert pp["ttmBasis"] == "rolling_4q"
    assert pp["identityBasis"] == "pretax_estimate_0.85"
    assert abs(pp["coreAdjustedParentProfitTTM"] - (50.0 - pp["associateJointIncome"] - pp["nonRecurringNoise"])) < 1e-3


def test_profit_purity_strict_deduct_profit_ttm_identity():
    raw = _raw_v4()
    raw["finance"]["ttm"]["net_profit"] = 40.0
    raw["finance"]["ttm"]["deduct_profit"] = 28.0
    pe = raw["finance"]["profit_extra"][0]
    raw["finance"]["profit_extra"] = [
        dict(pe, period="2026-09-30", invest_joint_income=9.8, other_income=1.0, fairvalue_change_income=0.5, asset_disposal_income=0.2),
        dict(pe, period="2025-12-31", invest_joint_income=12.0, other_income=1.2, fairvalue_change_income=0.6, asset_disposal_income=0.3),
        dict(pe, period="2025-09-30", invest_joint_income=7.0, other_income=0.8, fairvalue_change_income=0.4, asset_disposal_income=0.1),
    ]
    pp = compute_forensics(raw, None)["profitPurity"]
    assert pp["identityBasis"] == "deduct_profit_ttm"
    assert pp["deductParentProfitTTM"] == 28.0
    assert pp["associateJointIncomeTTM"] == 14.8
    assert pp["nonRecurringNoiseTTM"] == 12.0
    assert pp["coreAdjustedParentProfitTTM"] == 13.2
    assert abs((pp["coreAdjustedParentProfitTTM"] + pp["associateJointIncomeTTM"] + pp["nonRecurringNoiseTTM"]) - 40.0) < 1e-6


def test_financial_balance_sheet_no_working_capital_floor():
    raw = _raw_v4()
    raw["quote"]["total_shares"] = 100.0
    b = raw["finance"]["balance"][0]
    b.update({"total_assets": 10000.0, "total_liabilities": 9000.0, "contract_liab": 0.0,
              "parent_equity": 900.0, "other_equity_tool": 100.0,
              "accounts_receivable": 20.0, "inventory": 30.0})
    fx = compute_forensics(raw, None)
    assert fx["exContractDebtRatio"] >= 0.85
    fl = fx["downsideFloor"]
    assert fl["positive"] is False and fl["floorPrice"] is None and fl["floorCap"] is None
    assert "金融" in fl["method"] or "financial" in fl["method"]
    assert fl["rawFloorCap"] is None


def test_forensics_v4_keys_computed():
    fx = compute_forensics(_raw_v4(), None)
    assert fx["otherEquityTool"] == 50.0
    assert fx["ordinaryParentEquity"] == 350.0
    assert abs(fx["exContractDebtRatio"] - 0.5) < 1e-3
    assert fx["capexToOcf5y"] is not None and fx["capexToOcf5y"] > 0
    gm = fx["gm3yTrajectory"]
    assert gm["periods"] == ["2022", "2023", "2024", "2025"]
    assert gm["values"] == [28.0, 22.0, 24.0, 26.0]
    assert gm["range_pp"] == 6.0
    assert gm["monotonic_decline_3y"] is False
    ar = fx["arInvVsRevDivergence"]
    assert ar["ar_inv_yoy"] == 21.05 and ar["rev_yoy"] == 10.0
    anchors = fx["marketImpliedAnchors"]
    assert anchors["implied_net_profit_10x"] == 50.0 and anchors["implied_net_profit_20x"] == 25.0
    assert anchors["pb"]["median"] == 2.0 and anchors["pb"]["percentile_in_p10_p90"] == 15.0
    pp = fx["profitPurity"]
    # 单期 YTD (30亿, 9个月) 按 TTM 归母 40亿 同号映射：联营 3*40/30=4.0；噪音 1.7*40/30*0.85 税盾
    assert abs(pp["associateJointIncome"] - 4.0) < 1e-3 and pp["associateShareOfProfit"] == 10.0
    _noise_ttm = round(1.7 * 40.0 / 30.0 * 0.85, 4)
    assert abs(pp["coreAdjustedProfit"] - (40.0 - 4.0 - _noise_ttm)) < 1e-3
    assert pp["periodMonths"] == 9 and pp["baseProfitTTM"] == 40.0
    ytd = fx["profitPurityYtd"]
    assert ytd["baseProfitYtd"] == 30.0 and abs(ytd["coreAdjustedProfitYtd"] - (30.0 - 3.0 - 1.7)) < 1e-3
    ex = fx["expenseBreakdown"]
    assert ex["sale_expense"] == 10.0 and ex["research_expense"] == 8.0
    assert ex["sale_expense_ratio"] and ex["credit_impairment_loss"] == 1.0


def test_full_spectrum_dossier_contains_all_sections():
    raw = _raw_v4()
    fx = compute_forensics(raw, None)
    dossier = build_full_spectrum_dossier(
        raw, None, fx,
        peer_data=[{"name": "同业A", "pe_ttm": 15.0, "pb": 2.1, "financial": {"roe": 10.0, "gross_margin": 24.0}}],
        max_chars=5000)
    assert isinstance(dossier, str) and len(dossier) > 500
    for needle in ("V4会计事实", "普通股归母权益", "扣合同负债真实负债率", "毛利率轨迹", "利润纯度三拆",
                   "分部轨迹", "境内外分化", "公告/附注直抽", "同业实时估值", "框架协议"):
        assert needle in dossier, needle
    assert len(dossier) <= 5000
