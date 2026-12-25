from types import SimpleNamespace

from valuation_expert.batch_runner import ValuationEngine, normalize_data_timestamp
from valuation_expert.validator import Validator


def test_normalize_data_timestamp_no_gap_noise():
    d = {"dataTimestamp": "2026-09-30", "gaps": []}
    bad = normalize_data_timestamp(d, "000001", today="2026-12-24")
    assert bad is True
    assert d["dataTimestamp"] == "2026-12-24"
    assert d["gaps"] == []


def test_normalize_data_timestamp_current_no_warning():
    d = {"dataTimestamp": "2026-12-24", "gaps": []}
    assert normalize_data_timestamp(d, "000001", today="2026-12-24") is False


def test_value_single_transport_failure_skips_repair_round():
    eng = object.__new__(ValuationEngine)
    eng.config = SimpleNamespace(
        method_routing=SimpleNamespace(enabled=False),
        output=SimpleNamespace(copy_templates=False, deploy_cf_pages=False),
        data=SimpleNamespace(timeout=1),
    )

    class Fetcher:
        def fetch_all(self, code):
            return {
                "code": code, "name": "测试股份", "market": "sz", "symbol": "sz000001",
                "quote": {"price": 10.0, "pe_ttm": 10.0, "pb": 1.0, "market_cap": 100.0,
                          "total_shares": 10.0},
                "finance": {
                    "income": [
                        {"period": "2025-12-31", "net_profit": 1.0, "net_profit_yoy": 5.0,
                         "revenue": 10.0, "gross_margin": 20.0},
                        {"period": "2024-12-31", "net_profit": 1.0, "net_profit_yoy": 4.0,
                         "revenue": 9.5, "gross_margin": 19.0},
                    ],
                    "balance": [],
                },
                "profile": {"industry": "测试行业", "main_business": "测试"},
                "segments": [], "dividend": [], "forecast": [],
            }

        def format_data_context(self, data):
            return "ctx"

        def get_peer_codes(self, code):
            return []

        def validate_core_data(self, data):
            return []

    class FakeLLM:
        def __init__(self):
            self.calls = 0

        def chat_json(self, sys_prompt, user_prompt):
            self.calls += 1
            raise RuntimeError("HTTP 502")

    eng.fetcher = Fetcher()
    eng.llm = FakeLLM()
    eng.validator = Validator()
    eng.system_prompt = "sys"
    eng.output = None

    ok, data, errors = eng.value_single("000001", auto_fix=True)
    assert not ok
    assert eng.llm.calls == 1
    assert any("LLM 分析失败" in e for e in errors)


class _FakeOutput:
    def __init__(self, total):
        self.total = total
        self.runs = []

    def create_run(self, codes, label=""):
        return {"runId": "r1", "targetCodes": list(codes), "completedCodes": [],
                "failedCodes": [], "status": "running", "notes": [], "waveAgents": []}

    def get_missing_codes(self, run):
        done = set(run.get("completedCodes") or [])
        return [c for c in run["targetCodes"] if c not in done]

    def save_run(self, run):
        self.runs.append(dict(run))

    def generate_scan_index(self):
        pass

    def copy_templates(self):
        pass


def _make_batch_runner(total, engine_ok=True):
    from valuation_expert.batch_runner import BatchRunner
    from types import SimpleNamespace
    r = object.__new__(BatchRunner)
    r.config = SimpleNamespace(
        batch=SimpleNamespace(wave_size=2, max_retries=0, wave_interval=0),
        output=SimpleNamespace(copy_templates=False, deploy_cf_pages=False),
        project_root=None,
    )
    r.output = _FakeOutput(total)
    class E:
        def value_single(self, code, auto_fix=True, prep=None):
            return engine_ok, {"name": "测试"}, []
    r.engine = E()
    r._refresh_api_json = lambda: None
    r._deploy_if_enabled = lambda: None
    return r


def test_run_batch_single_code_creates_run_record():
    r = _make_batch_runner(1)
    assert r.run_batch(["000001"], label="daily")
    assert r.output.runs
    assert r.output.runs[-1]["completedCodes"] == ["000001"]


def test_run_batch_time_budget_stops_and_marks_remaining(monkeypatch):
    monkeypatch.setenv("GUZHI_SHARD_BUDGET_MIN", "1")
    monkeypatch.setenv("GUZHI_SHARD_BUDGET_RESERVE_MIN", "0")
    import valuation_expert.batch_runner as br
    seq = iter([0.0, 1000.0, 1000.0, 1000.0])
    monkeypatch.setattr(br.time, "monotonic", lambda: next(seq))
    r = _make_batch_runner(2)
    assert r.run_batch(["000001", "600519"], label="budget") is False
    assert set(r.output.runs[-1]["failedCodes"]) == {"000001", "600519"}


def test_author_buy_levels_discount():
    from valuation_expert.batch_runner import apply_author_buy_levels

    def mk():
        return {
            "shares": 10.0,
            "scenarios": {"baseCap": 100.0},
            "fairRange": {"low": 5.0, "high": 20.0},
            "levels": {"fairLow": 5.0, "fairHigh": 20.0, "buyZone": 8.0,
                       "watchLine": 10.0, "midPoint": 10.0},
            "midPoint": 10.0, "buyLine": {"zone": 8.0, "watch": 10.0},
            "zones": [{"min": 0, "max": 8, "label": "击球区"},
                      {"min": 8, "max": 10, "label": "偏低区"},
                      {"min": 10, "max": 20, "label": "偏贵区"},
                      {"min": 20, "max": 9999, "label": "极端定价"}],
        }
    d = mk(); apply_author_buy_levels(d, "C1_cycle_price")
    assert d["midPoint"] == 10.0 and d["levels"]["watchLine"] == 10.0
    assert d["levels"]["buyZone"] == 7.0 and d["zones"][0]["max"] == 7.0
    d2 = mk(); apply_author_buy_levels(d2, "C0_general")
    assert d2["levels"]["buyZone"] == 9.0
