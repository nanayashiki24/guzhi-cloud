# -*- coding: utf-8 -*-
"""API 向后兼容契约与“参考买价”口径回归测试（2027-01-01 用户反馈修复）。

覆盖：
1) gen_api_json 对 reliable / reference_only / insufficient_anchor 三类报告，zones 恒有四个数值键、fairRange 恒为数值二元组、buyZone 与 zones['击球区'][1] 自洽、actionableBuy 恒为 bool、zoneOfPrice 有效；
2) 全值无 “—–” 类破折号拼接字符串；
3) reference_only / insufficient_anchor 保留参考买价（作者商汤 L8898、牧原 L1089 案例）；
4) 前端模板不再拼接 "—" + "–"；
5) revalue.yml 含每周全池定时与 scheduled 事件下默认输入。
"""
from __future__ import annotations

import json
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_gen_api():
    spec = importlib.util.spec_from_file_location("gen_api_json_mod", ROOT / "scripts" / "gen_api_json.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_stock_js(tmp_path: Path, code: str, obj: dict) -> Path:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    p = data / f"{code}.js"
    p.write_text('window.GUZHI = window.GUZHI || {};\nwindow.GUZHI["' + code + '"] = ' + json.dumps(obj, ensure_ascii=False) + ";\n", encoding="utf-8")
    return p


def _base_obj(code="600001", status="reliable", actionable=True, **overrides):
    obj = {
        "code": code, "name": "测试股", "market": "sh",
        "snapshot": {"price": 10.0, "marketCap": 100.0, "peTTM": 12.0, "pb": 1.5, "divYield": 3.0},
        "fairRange": {"low": 8.0, "high": 14.0, "lowCap": 80.0, "highCap": 140.0, "text": "8–14 元"},
        "midPoint": 11.0,
        "levels": {"fairLow": 8.0, "fairHigh": 14.0, "buyZone": 7.2, "watchLine": 11.0, "midPoint": 11.0, "actionable": actionable, "safetyDiscount": 0.9},
        "buyLine": {"zone": 7.2, "watch": 11.0, "text": "≤ 7.2 元", "actionable": actionable},
        "zones": [
            {"label": "击球区", "min": 0, "max": 7.2},
            {"label": "偏低区", "min": 7.2, "max": 11.0},
            {"label": "偏贵区", "min": 11.0, "max": 14.0},
            {"label": "极端定价", "min": 14.0, "max": 9999},
        ],
        "valuationStatus": status, "actionableBuy": actionable, "dataTimestamp": "2027-01-01",
        "valuationRecipe": {"playbook": "DRIVER_T5", "status": status, "actionableBuy": actionable, "gaps": []},
        "driverTree": {"topology": "T5", "businessUnits": [], "variables": []},
    }
    obj.update(overrides)
    return obj


def _assert_api_invariants(item: dict):
    zones = item["zones"]
    for key in ("击球区", "偏低区", "偏贵区", "极端定价"):
        assert key in zones, f"zones 缺 {key}: {zones}"
        arr = zones[key]
        assert isinstance(arr, list) and len(arr) == 2 and all(isinstance(x, (int, float)) for x in arr), (key, arr)
        assert arr[0] <= arr[1], (key, arr)
    fr = item["fairRange"]
    assert isinstance(fr, list) and len(fr) == 2 and all(isinstance(x, (int, float)) for x in fr), fr
    assert fr[0] <= fr[1], fr
    assert isinstance(item["actionableBuy"], bool), f"actionableBuy 必须 bool: {item['actionableBuy']!r}"
    assert item["zoneOfPrice"] in ("击球区", "偏低区", "偏贵区", "极端定价"), item["zoneOfPrice"]
    assert item["buyZoneType"] in ("actionable", "reference", "crisis_floor", "none", None)
    assert "actionableBuyZone" in item, "API 缺少 actionableBuyZone 零歧义字段"
    if item.get("actionableBuy") and item.get("valuationStatus") == "reliable":
        assert item["actionableBuyZone"] == pytest.approx(item["buyZone"], abs=0.011)
    else:
        assert item["actionableBuyZone"] is None
    if item["buyZone"] is not None:
        assert item["buyZone"] > 0
        assert item["buyZone"] == pytest.approx(zones["击球区"][1], abs=0.011)
    # 全字符串不得含 “—–” 破折号拼接
    blob = json.dumps(item, ensure_ascii=False)
    assert "—–" not in blob and "—-" not in blob


def test_api_invariants_for_reliable_reference_and_insufficient(tmp_path):
    ga = _load_gen_api()
    # 1) reliable
    _write_stock_js(tmp_path, "600001", _base_obj("600001", "reliable", True))
    # 2) reference_only：新口径保留参考买价 7.2
    ref = _base_obj("600002", "reference_only", False)
    _write_stock_js(tmp_path, "600002", ref)
    # 3) insufficient_anchor：旧产物 buyZone=None、zones 缺失/空 的极端兼容
    ins = _base_obj("600003", "insufficient_anchor", False)
    ins["fairRange"] = {}
    ins["midPoint"] = None
    ins["levels"] = {"fairLow": None, "fairHigh": None, "buyZone": None, "watchLine": None, "actionable": False}
    ins["buyLine"] = {"zone": None, "watch": None}
    ins["zones"] = []
    ins["snapshot"]["price"] = 5.0
    ins["snapshot"]["bps"] = 7.8   # 无正资产底但 bps>0 → 0.1PB危机底 min(0.78, 1.25)=0.78
    _write_stock_js(tmp_path, "600003", ins)

    dest = ga.generate(dest=tmp_path / "api" / "v1" / "guzhi.json", out_dir=tmp_path)
    payload = json.loads(Path(dest).read_text(encoding="utf-8"))
    assert set(payload["items"].keys()) == {"600001", "600002", "600003"}
    for code, item in payload["items"].items():
        _assert_api_invariants(item)
    assert payload["items"]["600002"]["buyZone"] == pytest.approx(7.2)
    assert payload["items"]["600002"]["buyZoneType"] == "reference"
    assert payload["items"]["600001"]["buyZoneType"] == "actionable"
    assert payload["items"]["600003"]["buyZoneType"] == "crisis_floor"  # 无正资产底：0.1PB危机底 0.78，严禁现价兜底
    assert payload["items"]["600003"]["buyZone"] == pytest.approx(0.78)
    assert payload["items"]["600003"]["buyZone"] < 5.0
    assert payload["items"]["600003"]["actionableBuyZone"] is None
    assert payload["items"]["600002"]["actionableBuyZone"] is None
    assert payload["items"]["600001"]["actionableBuyZone"] == pytest.approx(7.2)


def test_apply_caps_reference_only_has_reference_buy_and_four_zones():
    from valuation_expert.recipes import apply_caps_to_data
    data = {"shares": 10.0, "scenarios": {}}
    apply_caps_to_data(data, {"bearCap": 250.0, "baseCap": 280.0, "bullCap": 320.0, "actionable_buy": False}, buy_discount=0.8)
    lv = data["levels"]
    assert lv["actionable"] is False
    assert lv["buyZone"] == pytest.approx(20.0)
    assert data["zones"][0]["label"] == "击球区" and data["zones"][0]["max"] == pytest.approx(20.0)
    assert data["zones"][1]["min"] == pytest.approx(20.0) and data["zones"][1]["max"] == pytest.approx(28.0)
    assert data["buyLine"]["zone"] == pytest.approx(20.0)


def test_frontend_has_no_emdash_concatenation_bug():
    html = (ROOT / "assets" / "guzhi.html").read_text(encoding="utf-8")
    assert '"—" + "–"' not in html and '"—"+"–"' not in html
    assert "—–" not in html


def test_revalue_weekly_schedule_and_scheduled_defaults():
    import yaml
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "revalue.yml").read_text(encoding="utf-8"))
    # PyYAML 会把裸 on 解析为 True（YAML 1.1），兼容读
    triggers = wf.get("on") or wf.get(True)
    sched = triggers.get("schedule")
    assert isinstance(sched, list) and sched and "cron" in sched[0], "revalue.yml 缺少每周全池定时 schedule"
    # scheduled 事件没有 inputs，关键步骤必须给默认值（bash ${VAR:-default}）
    text = (ROOT / ".github" / "workflows" / "revalue.yml").read_text(encoding="utf-8")
    assert "${SHARD_SIZE:-" in text and "${LIMIT:-" in text
