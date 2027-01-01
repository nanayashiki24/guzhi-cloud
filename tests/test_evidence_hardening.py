"""P0-1/P0-2/P0-5：research 证据抽取加固（日期剥离 / 未查到短路 / 单位白名单 / 乱码去重 / 原文保留）。"""
from __future__ import annotations

import types
import json
from pathlib import Path

from valuation_expert import evidence as ev


def _plan(pb: str = "CAPACITY_UNIT", cls: str = "CAPACITY_UNIT"):
    return ev.build_evidence_plan(None, {"company_class": cls}, pb)


def _cfg(tmp_path: Path):
    return types.SimpleNamespace(llm=None, output=types.SimpleNamespace(dir=str(tmp_path)), search_model="research")


def test_dates_and_years_never_become_values():
    p = _plan()
    text = "\n".join([
        "[op.capacity] 2026年12月建成（来源：公告）| 事实",
        "[op.utilization] 2026",
        "[op.net_margin] 净利率约 2026 年水平",
        "[op.unit_profit] 2026年上半年",
        "[op.capacity] 2026 年产能约 3.3 万P（来源：调研）| 推算",
    ])
    items, unanswered = ev.extract_evidence(text, p)
    by = {it.field: it for it in items}
    assert by["op.capacity"].value_num == 3.3 and by["op.capacity"].unit == "万P"
    assert "op.utilization" in unanswered and "op.net_margin" in unanswered and "op.unit_profit" in unanswered
    for it in items:
        assert it.value_num is None or not (isinstance(it.value_num, int) and 1990 <= it.value_num <= 2035 and "万" not in it.unit)


def test_missing_markers_short_circuit():
    p = _plan("GROWTH_TERMINAL")
    text = "\n".join([
        "[op.catalyst] 未查到明确催化",
        "[op.profit_base] 未披露",
        "[op.tam] 暂无公开数据",
        "[op.volume] 未查到公开数据",
        "[op.shortage] 供需紧平衡，上游产能受限（来源：行业调研）| 推算",
        "[op.profit_bear] 2026年亏损 5亿（来源：一致预期）| 预测",
    ])
    items, unanswered = ev.extract_evidence(text, p)
    by = {it.field: it for it in items}
    assert set(by) == {"op.shortage", "op.profit_bear"}
    assert {"op.catalyst", "op.profit_base", "op.tam", "op.volume"} <= set(unanswered)
    # 文本字段保留原文、不填 value_num；数值字段带质量分级
    assert by["op.shortage"].value_num is None and "供需紧平衡" in str(by["op.shortage"].value)
    assert by["op.profit_bear"].value_num == -5 and by["op.profit_bear"].quality == "estimate"


def test_unit_whitelist_blocks_investment_amount_as_capacity():
    p = _plan()
    items, unanswered = ev.extract_evidence(
        "[op.capacity] 项目总投资 59.06 亿元，2026 年 12 月建成（来源：公告）| 事实", p)
    assert all(it.field != "op.capacity" for it in items)
    assert "op.capacity" in unanswered


def test_quantity_normalization_and_loss_sign():
    assert ev._parse_quantity("产能 38,000 万P", "op.capacity")["value_num"] == 38000
    assert ev._parse_quantity("单 P 净利润 16,700 元/P/年", "op.unit_profit")["unit"] == "万元/P/年"
    assert abs(ev._parse_quantity("单 P 净利润 16,700 元/P/年", "op.unit_profit")["value_num"] - 1.67) < 1e-9
    assert abs(ev._parse_quantity("单 P 净利润 1.67 万元/P/半年", "op.unit_profit")["value_num"] - 3.34) < 1e-9
    # 元/头 不能被当 P 口径除以一万
    assert ev._parse_quantity("每头利润 320 元/头", "op.unit_profit")["value_num"] == 320
    # 亏损取负
    assert ev._parse_quantity("2026 年亏损 5 亿", "op.profit_bear")["value_num"] == -5
    lo, hi = ev._parse_quantity("悲观亏损 5~8 亿元", "op.profit_bear")["values"]
    assert (lo["value"], hi["value"]) == (-8, -5)
    # 百分比字段必须带 %
    assert ev._parse_quantity("份额 35", "op.share")["value"] is None
    assert ev._parse_quantity("份额 35%", "op.share")["value_num"] == 35
    # 四位整数年份不像销量（无千分位）
    assert ev._parse_quantity("销量 2026万辆", "op.total_units")["value"] is None
    assert ev._parse_quantity("销量 2,000万辆", "op.total_units")["value_num"] == 2000


def test_desplice_and_corruption_detection():
    line = "公司2026年产能约3.3万P，主要客户为头部手机厂商与汽车电子客户"
    spliced = line[:12] + line[12:40] + line[12:40] + line[40:]
    assert ev._desplice_line(spliced) == line
    # 低熵重复不是拼接残留
    assert ev._desplice_line("a" * 200) == "a" * 200
    bad, note = ev._detect_text_corruption("\n".join([spliced] * 1 + [line] * 3))
    assert bad and "占比" in note
    ok, _ = ev._detect_text_corruption("\n".join([line, "第二条：净利率 8.5%", "第三条：订单充足", "第四条：来源年报"]))
    assert not ok


def test_clean_text_keeps_longest_and_honors_max_chars():
    dup = "\n".join([
        "[op.capacity] 产能约 3.3 万P（来源：调研纪要）",
        "[op.capacity] 产能约 3.3 万P（来源：调研纪要 2026-03-12）| 推算",
        "<box>turn0search0\"}/>[op.orders] 订单充足",
    ])
    out = ev.clean_research_text(dup)
    assert out.count("[op.capacity]") == 1 and "2026-03-12" in out
    assert "<box>" not in out and "turn0search0" not in out
    assert len(ev.clean_research_text("a" * 5000, max_chars=100)) == 100


def test_render_context_always_includes_cleaned_text():
    p = _plan()
    bundle = ev.EvidenceBundle(plan=p, items=[], unanswered=["op.capacity"],
                               cleaned_text="净额法口径下自有产能与转租结构不同，详见年报。")
    ctx = ev.render_evidence_context(bundle)
    assert "净额法口径" in ctx
    bundle.items = [ev.EvidenceItem(field="op.capacity", label="产能", value=3.3, unit="万P", evidence_id="E1")]
    ctx = ev.render_evidence_context(bundle)
    assert "[E1] op.capacity" in ctx and "净额法口径" in ctx
    bundle.corrupted = True
    assert "拼接损坏" in ev.render_evidence_context(bundle)


def test_collect_evidence_retries_corruption_and_skips_cache(tmp_path: Path, monkeypatch):
    p = _plan()
    good = "\n".join(f"[op.orders] 第{i}条订单充足，主要客户为头部厂商（来源：年报{i}）" for i in range(6))
    corrupted_line = "[op.capacity] 公司产能约三万P每年，主要下游为消费电子与汽车电子客户，订单能见度较高"
    bad_text = "\n".join([corrupted_line[:10] + corrupted_line[10:40] + corrupted_line[10:40] + corrupted_line[40:]] * 6)
    calls = {"n": 0}

    def fake_call(config, query, max_tokens=2400):
        calls["n"] += 1
        return (bad_text if calls["n"] == 1 else good), "research", 1.0

    monkeypatch.setattr(ev, "_call_research", fake_call)
    cfg = _cfg(tmp_path)
    bundle = ev.collect_evidence(cfg, {"code": "000026", "name": "飞亚达"}, {"company_class": "C0_general"},
                                 playbook_id="GENERAL")
    # 第 1 次损坏 → 第 2 次可用；底座缺口产生的 critical 字段全缺 → 再 1 次定向补查
    assert calls["n"] == 3 and not bundle.corrupted
    assert len(bundle.cleaned_text) >= 200 and bundle.items == [] and "finance.annual_history" in bundle.unanswered
    # 第二次走缓存（未损坏才缓存）
    bundle2 = ev.collect_evidence(cfg, {"code": "000026", "name": "飞亚达"}, {"company_class": "C0_general"},
                                  playbook_id="GENERAL")
    assert calls["n"] == 3 and bundle2.cached
    cache_files = list((tmp_path / "cache" / "search").glob("*.json"))
    assert cache_files and json.loads(cache_files[0].read_text(encoding="utf-8"))["_schema"] == ev.EVIDENCE_SCHEMA_VERSION

    # 全部损坏：保留但标记 corrupted，且不写缓存
    calls["n"] = 0
    def fake_bad(config, query, max_tokens=2400):
        calls["n"] += 1
        return bad_text, "research", 1.0

    monkeypatch.setattr(ev, "_call_research", fake_bad)
    for f in (tmp_path / "cache" / "search").glob("*.json"):
        f.unlink()
    b3 = ev.collect_evidence(cfg, {"code": "000027", "name": "深圳能源"}, {"company_class": "CYCLE_UNIT"},
                             playbook_id="CYCLE_UNIT")
    assert calls["n"] == 3 and b3.corrupted
    assert not list((tmp_path / "cache" / "search").glob("*.json"))


def test_collect_evidence_survives_first_call_exception(tmp_path: Path, monkeypatch):
    good = "\n".join(f"[op.orders] 第{i}条订单充足，主要客户为头部厂商（来源：年报{i}）" for i in range(6))
    calls = {"n": 0}

    def fake_call(config, query, max_tokens=2400):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("gateway timeout")
        return good, "research", 1.0

    monkeypatch.setattr(ev, "_call_research", fake_call)
    cfg = _cfg(tmp_path)
    b = ev.collect_evidence(cfg, {"code": "000028", "name": "国药一致"}, {"company_class": "GENERAL"},
                            playbook_id="GENERAL")
    assert calls["n"] == 3 and not b.corrupted  # 失败 1 次 + 成功 1 次 + 定向补查 1 次
