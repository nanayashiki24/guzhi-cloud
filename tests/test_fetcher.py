from valuation_expert.data_sources.fetcher import DataFetcher


def _ff():
    return object.__new__(DataFetcher)


def test_peer_median_standard_and_excludes_self():
    peers = [
        {"code": "600519", "name": "本股", "price": 100, "pe_ttm": 999, "pb": 99, "market_cap": 1},
        {"code": "000001", "name": "甲", "price": 10, "pe_ttm": 10, "pb": 1, "market_cap": 1},
        {"code": "000002", "name": "乙", "price": 10, "pe_ttm": 20, "pb": 2, "market_cap": 1},
        {"code": "000003", "name": "丙", "price": 10, "pe_ttm": 30, "pb": 3, "market_cap": 1},
        {"code": "000004", "name": "丁", "price": 10, "pe_ttm": 40, "pb": 4, "market_cap": 1},
    ]
    txt = _ff().format_peers_context(peers, code="600519")
    assert "PE(TTM) 中位数 25.00" in txt
    assert "PB 中位数 2.50" in txt
    assert "本股(600519)" not in txt


def test_peer_pb_median_when_no_positive_pe():
    peers = [
        {"code": "000001", "name": "甲", "price": 10, "pe_ttm": -5, "pb": 1, "market_cap": 1},
        {"code": "000002", "name": "乙", "price": 10, "pe_ttm": None, "pb": 3, "market_cap": 1},
    ]
    txt = _ff().format_peers_context(peers)
    assert "PB 中位数 2.00" in txt
    assert "PE(TTM) 中位数" not in txt


def test_validate_core_data_gate():
    ff = _ff()
    assert ff.validate_core_data({"quote": {}, "finance": {}, "profile": {}}) 
    valid = {
        "quote": {"price": 10},
        "finance": {"income": [{"period": "2025-12-31"}, {"period": "2025-09-30"}]},
        "profile": {"industry": "电子"},
    }
    assert ff.validate_core_data(valid) == []
    bad = {"quote": {"price": 0}, "finance": {"income": [{}]}, "profile": {"industry": ""}}
    errs = ff.validate_core_data(bad)
    assert len(errs) == 3


def test_valuation_history_stats():
    from valuation_expert.data_sources.valuation_history import _stats
    s = _stats([1, 2, 3, 4, 5], 3)
    assert s["current"] == 3.0 and s["median"] == 3.0
    assert s["min"] == 1.0 and s["max"] == 5.0
    assert s["percentile"] == 60.0
    assert _stats([-1, 0, None], -1) == {}


def test_format_context_includes_history_and_macro():
    ff = _ff()
    data = {
        "code": "000001", "name": "测试", "quote": {}, "profile": {},
        "finance": {}, "dividend": [], "segments": [], "forecast": [],
        "valuation_history": {
            "period_start": "2018-01-02", "period_end": "2026-12-24",
            "trading_days": 2179,
            "pe_ttm": {"current": 10.95, "median": 16.97, "p10": 10.41, "p90": 23.84,
                       "min": 8.88, "max": 44.96, "percentile": 14.9},
        },
        "macro": {"yield_10y": 1.5367, "date": "2026-12-24"},
    }
    txt = ff.format_data_context(data)
    assert "【历史估值分位】" in txt
    assert "当前分位 14.9%" in txt
    assert "中国10年期国债收益率: 1.5367%" in txt


def test_format_context_includes_market_implied():
    ff = _ff()
    data = {
        "code": "000001", "name": "测试",
        "quote": {"price": 100.0, "market_cap": 1000.0, "total_shares": 10.0},
        "profile": {}, "finance": {"ttm": {"net_profit": 10.0, "revenue": 100.0}},
        "dividend": [], "segments": [], "forecast": [],
    }
    txt = ff.format_data_context(data)
    assert "【现价隐含要求" in txt
    assert "30x PE → 需要归母净利 33.33 亿" in txt
    assert "需要营收 333.33 亿" in txt
    assert "仅作概率推演" in txt
