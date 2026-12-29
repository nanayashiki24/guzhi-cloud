"""2026-12-28 阶段3测试：联网搜索补充（research 模型）清洗与查询构建"""
from types import SimpleNamespace

from valuation_expert.search_supplement import build_search_query, clean_research_text


def test_clean_research_text_strips_ui_tags_and_duplicates():
    raw = (
        "结论：三季度营收增长。\n"
        "<box border radius='lg' padding={3}>  <text color='secondary' size='sm'>上证指数</text>\n"
        "<badge color='success'>有公开报道出处</badge>\n"
        "结论：三季度营收增长。\n"
        "[2026-10-06] 华为披露 950DT 规模供货预期 | 新浪财经 https://example.com/a\n"
        "【2026-10-15】公司否认百亿算力订单 | 深交所互动易\n"
    )
    out = clean_research_text(raw)
    assert "<box" not in out and "<badge" not in out and "<text" not in out
    assert out.count("三季度营收增长") == 1
    assert "2026-10-06" in out and "新浪财经" in out
    assert "深交所互动易" in out


def test_clean_research_text_honors_max_chars():
    assert len(clean_research_text("a" * 5000, max_chars=100)) == 100


def test_build_search_query_contains_company_and_catalyst():
    raw = {
        "code": "002261", "name": "拓维信息",
        "quote": {"price": 22.52},
        "profile": {"industry": "计算机", "main_business": "软件及服务、智能计算产品"},
        "highlight": {"describe": "华为昇腾生态", "base_business": "智能计算产品"},
    }
    q = build_search_query(raw, catalyst_notes="昇腾 950DT 性价比")
    assert "002261" in q and "拓维信息" in q and "计算机" in q
    assert "昇腾 950DT" in q
    assert "近 6 个月" in q or "最近 6 个月" in q
    assert "标签" in q


def test_config_env_enables_search_supplement(tmp_path, monkeypatch):
    from valuation_expert.config import load_config
    monkeypatch.setenv("GUZHI_SEARCH_SUPPLEMENT", "1")
    cfg = load_config(project_root=tmp_path)
    assert cfg.search_supplement is True and cfg.search_model == "research"
    monkeypatch.setenv("GUZHI_SEARCH_SUPPLEMENT", "0")
    assert load_config(project_root=tmp_path).search_supplement is False


def test_search_plan_is_class_specific():
    from valuation_expert.search_supplement import build_search_plan
    raw = {"code": "603629", "name": "利通电子", "profile": {"industry": "电子"},
           "highlight": {"base_business": "算力及相关服务"}, "finance": {"annual": [], "balance": [{}]}}
    plan = build_search_plan(raw, {"company_class": "C3_capacity_driven"})
    assert plan["spec_key"] == "C3_capacity_driven"
    assert "单P" in plan["fields"] and "P数" in plan["derive"]
    assert "近3年年度财务" in plan["base_gaps"]
    plan_t = build_search_plan(raw, {"company_class": "C7_growth_endgame", "terminal_growth": True})
    assert plan_t["spec_key"] == "terminal_growth" and "TAM" in plan_t["fields"]
    q = build_search_query(raw, classification={"company_class": "C3_capacity_driven"})
    assert "C3_capacity_driven" in q and "推算/代理" in q and "算力规模" in q
