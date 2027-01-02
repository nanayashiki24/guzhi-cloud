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
        pipeline=SimpleNamespace(mode="legacy"),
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
    # 2027-01-01：买点折扣按案例库统一 0.7（0.9 来自语录，不作准则）；显式传入 buy_discount 时以传入为准
    d2 = mk(); apply_author_buy_levels(d2, "C0_general")
    assert d2["levels"]["buyZone"] == 7.0
    d3 = mk(); apply_author_buy_levels(d3, "C0_general", buy_discount=0.68)
    assert d3["levels"]["buyZone"] == 6.8


def test_author_buy_levels_syncs_price_refs_in_zone_text():
    """数字对齐后，LLM 按旧 mid/buy 写的分区文本里的价格引用要同步，非价格数字不动"""
    from valuation_expert.batch_runner import apply_author_buy_levels
    d = {
        "shares": 12.617, "scenarios": {"baseCap": 14.9},
        "fairRange": {"low": 0.45, "high": 2.49},
        "levels": {"fairLow": 0.45, "fairHigh": 2.49, "buyZone": 1.13,
                   "watchLine": 1.26, "midPoint": 1.26},
        "midPoint": 1.26, "buyLine": {"zone": 1.13, "watch": 1.26},
        "zones": [
            {"min": 0, "max": 1.13, "label": "击球区",
             "conclusion": "若股价处于1.13元及以下，净利1.26亿元需验证"},
            {"min": 1.13, "max": 1.26, "label": "偏低区",
             "conclusion": "1.13至1.26元处于基准合理价下方，约1.26倍PB"},
            {"min": 1.26, "max": 2.49, "label": "偏贵区",
             "conclusion": "1.26至2.49元仍处于本次估值合理区间"},
            {"min": 2.49, "max": 9999, "label": "极端定价",
             "conclusion": "高于2.49元进入极端定价区"},
        ],
        "marketPricing": "1.26元以下属于折价区",
    }
    apply_author_buy_levels(d, "C6_sotp_mixed")
    # 统一折扣 0.7：mid 1.18 × 0.7 = 0.83（原 SOTP 分类按 0.9 得 1.06，已按案例库统一）
    assert d["midPoint"] == 1.18 and d["levels"]["buyZone"] == 0.83
    z = d["zones"]
    assert "0.83元及以下" in z[0]["conclusion"] and "净利1.26亿元" in z[0]["conclusion"]
    assert "0.83至1.18元" in z[1]["conclusion"] and "约1.26倍PB" in z[1]["conclusion"]
    assert "1.18至2.49元" in z[2]["conclusion"]
    assert "高于2.49元" in z[3]["conclusion"]
    assert "1.18元以下" in d["marketPricing"]


def test_apply_peer_fields_uses_full_real_peer_list():
    from valuation_expert.batch_runner import apply_peer_fields
    data = {"name": "宇树科技-W", "peers": {"names": ["宇树科技-W", "埃斯顿", "江苏北人"],
                                          "pe": [501.63, 130.6, -212.5],
                                          "pb": [31.56, 9.3, 4.62],
                                          "note": "保留", "bullets": ["保留"]}}
    raw = {"name": "宇树科技-W", "quote": {"pe_ttm": 501.63, "pb": 31.56}}
    peers = [
        {"name": "埃斯顿", "pe_ttm": 130.6, "pb": 9.3},
        {"name": "江苏北人", "pe_ttm": -212.5, "pb": 4.63},
        {"name": "埃夫特-U", "pe_ttm": -21.5, "pb": 6.9},
    ]
    notes = apply_peer_fields(data, peers, raw)
    assert notes
    assert data["peers"]["names"] == ["宇树科技-W", "埃斯顿", "江苏北人", "埃夫特-U"]
    assert data["peers"]["pe"] == [501.63, 130.6, -212.5, -21.5]
    assert data["peers"]["pb"] == [31.56, 9.3, 4.63, 6.9]
    assert data["peers"]["note"] == "保留"


def test_cycle_pb_anchors_deterministic_and_apply():
    from valuation_expert.anchors import compute_cycle_pb_anchors, apply_cycle_pb_anchors
    raw = {
        "valuation_history": {"period_start": "2018-01-02", "period_end": "2026-12-24",
                              "trading_days": 2179,
                              "pb_mrq": {"median": 2.59, "p90": 3.75, "min": 1.84, "p10": 2.12}},
        "finance": {
            "balance": [{"parent_equity": 365.488}],
            "ttm": {"net_profit": 73.11},
            "annual": [{"net_profit": x} for x in (67.6, 58.7, 27.0, 36.2, 43.6,
                                                   35.6, 21.7, 30.8, 17.0, 12.0)],
            "income": [{"net_profit": 58.7}],
        },
        "quote": {"total_shares": 30.7342168, "price": 26.18},
    }
    a = compute_cycle_pb_anchors(raw)
    assert a["cycle_position"] == "high"
    assert a["pb"]["base"] == 1.94
    assert a["pb"]["bear"] < a["pb"]["base"] < a["pb"]["bull"]
    # 同一底座重复计算必须完全一致
    assert a == compute_cycle_pb_anchors(raw)
    data = {
        "scenarios": {
            "main": [
                {"name": "A", "bear": 50, "base": 60, "bull": 70},
                {"name": "B", "bear": 30, "base": 40, "bull": 50},
                {"name": "加总", "bear": 80, "base": 100, "bull": 120, "total": True},
            ],
            "bearCap": 80, "baseCap": 100, "bullCap": 120, "note": "n",
        }
    }
    apply_cycle_pb_anchors(data, a)
    sc = data["scenarios"]
    assert sc["bearCap"] == a["bearCap"] and sc["baseCap"] == a["baseCap"]
    assert abs(sc["main"][-1]["base"] - a["baseCap"]) < 0.01
    assert "程序化周期PB锚" in sc["note"]


def test_growth_anchors_deterministic_and_apply():
    from valuation_expert.anchors import compute_growth_anchors, apply_growth_anchors
    raw = {
        "valuation_history": {"period_start": "2026-08-19", "period_end": "2026-12-24",
                              "trading_days": 86, "short_history": True},
        "finance": {
            "ttm": {"net_profit": 5.6054, "revenue": 23.4947},
            "income": [{"period": "2026-09-30", "revenue": 18.1729, "revenue_yoy": 55.71}],
            "annual": [
                {"period": "2025-12-31", "revenue": 16.9927, "net_profit": 2.7821},
                {"period": "2024-12-31", "revenue": 3.9277, "net_profit": 0.9547},
            ],
            "cashflow": [{"fcf": 0.924}],
        },
        "quote": {"total_shares": 4.0446434, "price": 696.42, "market_cap": 2816.7},
        "forecast": [{"notice_date": "2026-08-14", "report_date": "2026-06-30",
                      "finance": "营业收入", "yoy_lower": 35.62, "yoy_upper": 45.41}],
    }
    a = compute_growth_anchors(raw)
    assert a["revenue_growth_capped"] == 55.71
    assert len(a["growth_evidence"]) == 3
    assert a["market_implied"]["cases"][1]["pe"] == 50
    assert abs(a["market_implied"]["cases"][1]["requiredNetProfit"] - 2816.7 / 50) < 0.02
    assert a["market_implied"]["available"] is True
    assert a["anchor_multiples"]["base_ttm_pe"] > 0
    from valuation_expert.anchors import format_growth_anchor_directive
    directive = format_growth_anchor_directive(a)
    assert "现价反向推导" in directive and "推演/靠猜" in directive
    assert "锚对应估值" in directive
    assert abs(a["scenario"]["base"]["profit_growth"] - 32.28) < 0.03
    # 2026-12-28 上限护栏：base PE ≤30、bull PE ≤40、bullCap ≤ 1.5×baseCap
    assert a["scenario"]["base"]["pe"] == 30.0 and a["scenario"]["bull"]["pe"] == 40.0
    assert a["bearCap"] < a["baseCap"] < a["bullCap"] <= round(a["baseCap"] * 1.5, 2) + 0.01
    assert a["scenario"]["bull"]["net_profit"] <= a["scenario"]["base"]["net_profit"] * 1.5 + 1e-6
    assert a["bearCap"] < a["baseCap"] < a["bullCap"]
    assert a == compute_growth_anchors(raw)
    assert abs(a["fairMid"] - a["baseCap"] / 4.0446434) < 0.02
    data = {
        "scenarios": {
            "main": [
                {"name": "A", "bear": 50, "base": 60, "bull": 70},
                {"name": "B", "bear": 30, "base": 40, "bull": 50},
                {"name": "加总", "bear": 80, "base": 100, "bull": 120, "total": True},
            ],
            "bearCap": 80, "baseCap": 100, "bullCap": 120, "note": "n",
            "cross": [{"name": "已有交叉验证", "bear": "a", "base": "b", "bull": "c"}],
        }
    }
    apply_growth_anchors(data, a)
    sc = data["scenarios"]
    assert sc["bearCap"] == a["bearCap"] and sc["baseCap"] == a["baseCap"]
    assert sc["bullCap"] == a["bullCap"]
    assert abs(sc["main"][-1]["base"] - a["baseCap"]) < 0.01
    assert "程序化成长情景锚" in sc["note"]
    assert any("反向推导" in c["name"] for c in sc["cross"])
    assert "50x PE" in sc["cross"][-1]["base"]


def test_prevalidate_syncs_fairrange_low_high_caps():
    eng = object.__new__(ValuationEngine)
    data = {
        "shares": 10.0,
        "fairRange": {"low": 0.98, "high": 3.03, "lowCap": 16.16, "highCap": 50.0,
                      "text": "0.98 ~ 3.03 元", "capText": "对应市值 16.16 ~ 50.00 亿元"},
        "scenarios": {
            "main": [
                {"name": "A", "bear": 4, "base": 16, "bull": 37},
                {"name": "B", "bear": 2, "base": 7.08, "bull": 13},
                {"name": "加总", "bear": 6, "base": 23.08, "bull": 50, "total": True},
            ],
            "bearCap": 6, "baseCap": 23.08, "bullCap": 50,
        },
    }
    notes = eng._prevalidate_fix(data, "002307")
    fr = data["fairRange"]
    assert fr["low"] == 0.6 and fr["high"] == 5.0
    assert fr["lowCap"] == 6 and fr["highCap"] == 50
    assert "6" in fr["capText"] and "50" in fr["capText"]
    assert any("caps 对齐" in n for n in notes)
