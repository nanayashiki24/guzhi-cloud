# -*- coding: utf-8 -*-
"""Phase C 具名测试 2：A2 无正资产底三级危机底 + API actionableBuyZone（严禁现价兜底）。"""
from __future__ import annotations

import json
import importlib.util
from pathlib import Path

import pytest

from valuation_expert.buy_floor import resolve_insufficient_buy_reference


def _load_gen_api():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("gen_api_json_c", root / "scripts" / "gen_api_json.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _obj(code, status, actionable, price, bps=None, floor_price=None):
    snap = {"price": price, "marketCap": round(price * 10, 2), "bps": bps}
    lv = {"fairLow": price, "fairHigh": price, "buyZone": None, "watchLine": price,
          "actionable": False}
    obj = {
        "code": code, "name": "测试" + code, "market": "sh", "shares": 10.0, "snapshot": snap,
        "fairRange": {}, "midPoint": None, "levels": lv, "buyLine": {"zone": None, "watch": None},
        "zones": [], "valuationStatus": status, "actionableBuy": actionable,
        "dataTimestamp": "2027-01-01",
        "valuationRecipe": {"playbook": "DRIVER_T6", "status": status, "actionableBuy": actionable, "gaps": []},
        "downsideFloor": {"floorPrice": floor_price},
    }
    if status == "reliable":
        obj["fairRange"] = {"low": price * 0.8, "high": price * 1.3}
        obj["midPoint"] = price
        obj["levels"] = {"fairLow": price * 0.8, "fairHigh": price * 1.3, "buyZone": price * 0.9,
                         "watchLine": price, "midPoint": price, "actionable": True, "safetyDiscount": 0.9}
        obj["buyLine"] = {"zone": price * 0.9, "watch": price, "actionable": True}
        obj["zones"] = [
            {"label": "击球区", "min": 0, "max": price * 0.9},
            {"label": "偏低区", "min": price * 0.9, "max": price},
            {"label": "偏贵区", "min": price, "max": price * 1.3},
            {"label": "极端定价", "min": price * 1.3, "max": 9999},
        ]
    return obj


def test_helper_three_tiers():
    assert resolve_insufficient_buy_reference(20.0, 7.12, 13.4) == (7.12, "reference")
    assert resolve_insufficient_buy_reference(2.31, None, 7.803) == (0.58, "crisis_floor")
    assert resolve_insufficient_buy_reference(2.31, -1.0, -0.5) == (0.01, "none")


def test_api_guzhi_json_crisis_floor_and_actionable_buy_zone(tmp_path):
    ga = _load_gen_api()
    data = tmp_path / "data"; data.mkdir()
    cases = {
        # 商汤画像：正清算资产底 → reference
        "600001": _obj("600001", "insufficient_anchor", False, 20.0, bps=5.0, floor_price=7.12),
        # 万科画像：floorPrice<=0 但 bps>0 → crisis_floor=min(0.78, 0.5775)=0.58，绝不是现价 2.31
        "600002": _obj("600002", "insufficient_anchor", False, 2.31, bps=7.803, floor_price=None),
        # 资不抵债：bps<=0 → 0.01, none
        "600003": _obj("600003", "insufficient_anchor", False, 1.5, bps=-0.5, floor_price=None),
        # 正常可靠可执行：actionableBuyZone 必须等于 buyZone
        "600004": _obj("600004", "reliable", True, 10.0),
    }
    for code, o in cases.items():
        (data / f"{code}.js").write_text(
            'window.GUZHI = window.GUZHI || {};\nwindow.GUZHI["' + code + '"] = ' + json.dumps(o, ensure_ascii=False) + ";\n",
            encoding="utf-8")
    dest = ga.generate(dest=tmp_path / "api" / "v1" / "guzhi.json", out_dir=tmp_path)
    items = json.loads(Path(dest).read_text(encoding="utf-8"))["items"]
    # 1) 商汤画像 reference，actionableBuyZone null
    assert items["600001"]["buyZone"] == pytest.approx(7.12)
    assert items["600001"]["buyZoneType"] == "reference"
    assert items["600001"]["actionableBuyZone"] is None
    assert items["600001"]["buyZone"] != 20.0
    # 2) 万科画像 crisis_floor 0.58（绝不等于现价 2.31），actionableBuyZone null
    assert items["600002"]["buyZone"] == pytest.approx(0.58)
    assert items["600002"]["buyZoneType"] == "crisis_floor"
    assert items["600002"]["actionableBuyZone"] is None
    assert items["600002"]["buyZone"] != 2.31
    # 3) 资不抵债 0.01 none
    assert items["600003"]["buyZone"] == pytest.approx(0.01)
    assert items["600003"]["buyZoneType"] == "none"
    assert items["600003"]["actionableBuyZone"] is None
    # 4) 可执行可靠：actionableBuyZone = buyZone
    assert items["600004"]["actionableBuyZone"] == pytest.approx(items["600004"]["buyZone"])
    for code in ("600001", "600002", "600003", "600004"):
        z = items[code]["zones"]
        assert set(z.keys()) == {"击球区", "偏低区", "偏贵区", "极端定价"}
        for lab in z:
            assert len(z[lab]) == 2 and all(isinstance(x, (int, float)) for x in z[lab])
            assert z[lab][0] <= z[lab][1]
