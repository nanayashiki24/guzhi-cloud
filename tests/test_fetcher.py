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
