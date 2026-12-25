import json
from pathlib import Path

import scripts.detect_changes as dc
from valuation_expert.fingerprint import compute_data_fingerprint


def _sample():
    return {
        "quote": {"price": 10.0, "market_cap": 100.0},
        "valuation_history": {"period_end": "2026-12-24", "pe_ttm": {"current": 20}},
        "macro": {"yield_10y": 1.5},
        "finance": {
            "income": [
                {"period": "2026-09-30", "revenue": 18.0, "net_profit": 3.8,
                 "deduct_profit": 3.5, "gross_margin": 54.0, "eps": 0.95,
                 "roe": 11.2, "net_profit_yoy": 270.5, "revenue_yoy": 55.7},
                {"period": "2026-06-30", "revenue": 11.5, "net_profit": 2.7,
                 "deduct_profit": 2.5, "gross_margin": 56.0, "eps": 0.68,
                 "roe": 10.0, "net_profit_yoy": 955.6, "revenue_yoy": 48.5},
            ],
        },
        "forecast": [
            {"notice_date": "2026-08-14", "report_date": "2026-06-30", "type": "略增",
             "finance": "营业收入", "amount_lower": 10.5, "amount_upper": 11.3,
             "yoy_lower": 35.6, "yoy_upper": 45.4, "content": "预计营收增长"},
        ],
        "dividend": [
            {"date": "2026-04-01", "cash_div_per_10": 3.0, "stock_div_per_10": 0,
             "progress": "实施", "ex_date": "2026-05-10", "plan": "每10股派3元"},
        ],
        "profile": {
            "industry": "机械设备", "listing_date": "2026-08-19",
            "sectors": ["机械设备", "机器人"], "main_business": "机器人研发与销售",
        },
    }


def test_fingerprint_deterministic_and_ignores_market_noise():
    d = _sample()
    fp = compute_data_fingerprint(d)
    assert len(fp) == 16
    assert compute_data_fingerprint(d) == fp
    d2 = _sample()
    d2["quote"]["price"] = 99.0
    d2["valuation_history"]["period_end"] = "2026-12-25"
    d2["macro"]["yield_10y"] = 2.0
    assert compute_data_fingerprint(d2) == fp


def test_fingerprint_changes_on_fundamental_updates():
    fp = compute_data_fingerprint(_sample())

    d = _sample()
    d["finance"]["income"][0]["period"] = "2026-12-31"
    d["finance"]["income"][0]["revenue"] = 25.0
    assert compute_data_fingerprint(d) != fp

    d = _sample()
    d["forecast"].append({"notice_date": "2026-10-20", "report_date": "2026-09-30",
                          "type": "预增", "finance": "净利润", "content": "新增预告"})
    assert compute_data_fingerprint(d) != fp

    d = _sample()
    d["dividend"][0]["ex_date"] = "2026-06-01"
    assert compute_data_fingerprint(d) != fp

    d = _sample()
    d["profile"]["industry"] = "电子"
    assert compute_data_fingerprint(d) != fp

    # 核心财务缺失时返回空指纹（避免把空数据当成正常指纹）
    d = _sample()
    d["finance"]["income"] = []
    assert compute_data_fingerprint(d) == ""


def test_check_one_unchanged_and_changed(tmp_path, monkeypatch):
    d = _sample()
    fp = compute_data_fingerprint(d)
    code = "688836"
    (tmp_path / "data").mkdir()
    js = 'window.GUZHI = window.GUZHI || {};\nwindow.GUZHI["688836"] = ' + json.dumps(
        {"dataFingerprint": fp, "price": 1}, ensure_ascii=False) + ";\n"
    (tmp_path / "data" / "688836.js").write_text(js, encoding="utf-8")
    monkeypatch.setattr(dc, "fetch_light_data", lambda code, timeout=15: d)
    st, _ = dc.check_one(code, tmp_path / "data")
    assert st == "unchanged"
    d2 = _sample()
    d2["profile"]["industry"] = "电子"
    monkeypatch.setattr(dc, "fetch_light_data", lambda code, timeout=15: d2)
    st, detail = dc.check_one(code, tmp_path / "data")
    assert st == "changed" and "变化" in detail
    # 旧产出缺少指纹 -> 标记 changed；无产出 -> skip
    nofp = tmp_path / "data" / "000001.js"
    nofp.write_text('window.GUZHI["000001"] = {"name":"x"};', encoding="utf-8")
    assert dc.check_one("000001", tmp_path / "data")[0] == "changed"
    assert dc.check_one("000002", tmp_path / "data")[0] == "skip"
