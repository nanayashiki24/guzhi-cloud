"""2026-12-28 阶段3测试：catalyst_notes 输入 + 利润量级情景法（DS/寒武纪式）"""
from types import SimpleNamespace

from valuation_expert.anchors import format_terminal_growth_directive
from valuation_expert.batch_runner import _catalyst_notes_for
from valuation_expert.config import AppConfig, _apply_dict


def _raw():
    return {
        "quote": {"price": 22.52, "market_cap": 284.14, "total_shares": 12.62},
        "finance": {"ttm": {"net_profit": 0.5824, "revenue": 35.1457}},
    }


def test_terminal_directive_without_catalyst_keeps_case_based_text():
    txt = format_terminal_growth_directive(_raw())
    assert "数量关系表" in txt and "公开事实代理量" in txt
    assert "利润量级情景法" not in txt
    assert "信息不足，不是你的菜" in txt


def test_terminal_directive_with_catalyst_emits_scenario_method():
    txt = format_terminal_growth_directive(_raw(), "昇腾950DT 单卡算力 B200 的 1/4.5，价格为 B200 的 1/3")
    assert "利润量级情景法" in txt
    assert "昇腾950DT" in txt
    assert "悲观(bear)" in txt and "中性(base)" in txt and "乐观(bull)" in txt
    assert "不做“终局市值×概率折回”" in txt
    assert "正常化" in txt
    # 不得退回到“数量关系表 / 不参与”旧分支
    assert "信息不足，不是你的菜" not in txt


def test_catalyst_notes_for_config_dict_and_env(monkeypatch):
    cfg = SimpleNamespace(catalyst_notes={"002261": "拓维催化", "_default": "默认"})
    assert _catalyst_notes_for(cfg, "002261") == "拓维催化"
    assert _catalyst_notes_for(cfg, "600519") == "默认"

    # 无 config → 读环境变量 JSON（数字/未补零键也归一化）
    monkeypatch.setenv("GUZHI_CATALYST_NOTES", '{"2261": "环境催化"}')
    assert _catalyst_notes_for(SimpleNamespace(), "002261") == "环境催化"
    monkeypatch.setenv("GUZHI_CATALYST_NOTES", "纯文本催化")
    assert _catalyst_notes_for(None, "002261") == "纯文本催化"
    # 有 config 时优先 config
    assert _catalyst_notes_for(cfg, "002261") == "拓维催化"


def test_catalyst_notes_for_empty():
    assert _catalyst_notes_for(SimpleNamespace(), "002261") == ""
    assert _catalyst_notes_for(None, "002261") == ""


def test_config_apply_dict_accepts_catalyst_notes():
    cfg = AppConfig()
    _apply_dict(cfg, {"catalyst_notes": {"002261": "拓维催化"}})
    assert cfg.catalyst_notes == {"002261": "拓维催化"}
