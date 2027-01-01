#!/usr/bin/env python3
"""生成对外 API JSON（guzhi.json）— 全标的估值区间速查表

数据源：output/data/*.js（每只股票的估值产出，与 CF 线上同源）
输出：output/api/guzhi.json，结构：
{
  "generatedAt": "2026-09-01 12:31:13",
  "count": 2485,
  "source": "guzhi-expert",
  "items": {
    "601600": {
      "code": "601600", "name": "中国铝业", "market": "sh",
      "price": 9.42,            // 估值时点快照价（非实时）
      "marketCap": 1619,        // 亿
      "peTTM": 11.0, "pb": 2.0,
      "fairRange": [5.8, 13.0], // 合理区间
      "midPoint": 10.0,
      "zones": {                // 四档价格区（区间判断用）
        "击球区": [0, 7.5],
        "偏低区": [7.5, 10.0],
        "偏贵区": [10.0, 13.0],
        "极端定价": [13.0, 9999]
      },
      "zoneOfPrice": "偏低区",   // 快照价落入的区（实时判断请自行计算）
      "dataTimestamp": "2026-08-31"
    }, ...
  }
}

更新时机：由 output_manager.write_data_js / generate_scan_index 后自动触发
（挂进 batch_runner 已有的波次收尾链），也可手动：python nas/gen_api_json.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from valuation_expert.utils import atomic_write_text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

OUTPUT_DIR = Path(os.environ.get("GUZHI_OUTPUT_DIR", str(PROJECT_ROOT / "output")))

ZONE_ORDER = ["击球区", "偏低区", "偏贵区", "极端定价"]


def _parse_stock_js(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
        start = raw.find("{", raw.find(f'GUZHI["{path.stem}"]'))
        if start < 0:
            return None
        d, _ = json.JSONDecoder().raw_decode(raw, start)

        zones = {}
        for z in d.get("zones", []):
            label = z.get("label", "")
            if label in ZONE_ORDER:
                zones[label] = [z.get("min", 0), z.get("max", 9999)]

        levels = d.get("levels", {})
        snap = d.get("snapshot", {})
        price = snap.get("price")

        # 快照价落区
        zone_of = None
        if isinstance(price, (int, float)):
            for label in ZONE_ORDER:
                rng = zones.get(label)
                if rng and rng[0] <= price < rng[1]:
                    zone_of = label
                    break

        fr = d.get("fairRange", {})
        vr = d.get("valuationRecipe") if isinstance(d.get("valuationRecipe"), dict) else {}
        status = d.get("valuationStatus") or vr.get("status") or "reliable"
        if status == "insufficient_anchor":
            # 信息不足/不参与：页面里的 price~price 只是占位结构，API 不输出为估值区间/分区
            zones, zone_of = {}, None
            fr, mid, buy = {}, None, None
        else:
            mid, buy = d.get("midPoint"), levels.get("buyZone")
        recipe_compact = None
        if vr:
            recipe_compact = {
                "playbook": vr.get("playbook") or d.get("playbook"),
                "status": vr.get("status") or d.get("valuationStatus"),
                "caps": vr.get("caps"),
                "actionableBuy": vr.get("actionableBuy", d.get("actionableBuy")),
                "primaryLens": (vr.get("primaryLens") or {}).get("id"),
                "lenses": [{"id": x.get("id"), "label": x.get("label"), "caps": x.get("caps")}
                           for x in (vr.get("lenses") or [])[:5]],
                "formulaSteps": (vr.get("formulaSteps") or [])[:6],
                "gaps": (vr.get("gaps") or [])[:8],
            }
        return {
            "code": d.get("code", path.stem),
            "name": d.get("name", ""),
            "market": d.get("market", ""),
            "price": price,
            "marketCap": snap.get("marketCap"),
            "peTTM": snap.get("peTTM"),
            "pb": snap.get("pb"),
            "divYield": snap.get("divYield"),
            "fairRange": [fr.get("low"), fr.get("high")],
            "midPoint": mid,
            "buyZone": buy,
            "watchLine": levels.get("watchLine"),
            "zones": zones,
            "zoneOfPrice": zone_of,
            "dataTimestamp": d.get("dataTimestamp", ""),
            "valuationStatus": status,
            "valuationStatusReasons": d.get("valuationStatusReasons") or (vr.get("gaps") or [])[:4],
            "prRatio": (d.get("earningsPower") or {}).get("prRatio")
            if isinstance(d.get("earningsPower"), dict) else None,
            "playbook": d.get("playbook") or vr.get("playbook"),
            "methodFamily": d.get("methodFamily"),
            "actionableBuy": d.get("actionableBuy", True),
            "downsideFloor": d.get("downsideFloor"),
            "oddsProfile": ({"upsideBasePct": (d.get("oddsProfile") or {}).get("upsideBasePct"),
                             "downsideFloorPct": (d.get("oddsProfile") or {}).get("downsideFloorPct"),
                             "oddsRatio": (d.get("oddsProfile") or {}).get("oddsRatio")} if isinstance(d.get("oddsProfile"), dict) else None),
            "safetyDiscount": (d.get("levels") or {}).get("safetyDiscount") if isinstance(d.get("levels"), dict) else None,
            "driverTree": _driver_summary(d.get("driverTree")),
            "valuationRecipe": recipe_compact,
            "evidenceUsed": (d.get("evidenceUsed") or [])[:10],
        }
    except Exception:
        return None


def _driver_summary(dt_obj):
    if not isinstance(dt_obj, dict):
        return None
    return {
        "topology": dt_obj.get("topology"), "pricingPower": dt_obj.get("pricingPower"),
        "valuationMode": dt_obj.get("valuationMode"),
        "businessUnits": [{"name": u.get("name"), "topology": u.get("topology"), "role": u.get("role"),
                           "pricingPower": u.get("pricingPower"), "profitBasis": u.get("profitBasis")}
                          for u in (dt_obj.get("businessUnits") or [])[:5] if isinstance(u, dict)],
        "variables": [{"id": v.get("id"), "label": v.get("label"), "unit": v.get("unit"),
                       "low": v.get("low"), "base": v.get("base"), "high": v.get("high"),
                       "direction": v.get("direction")} for v in (dt_obj.get("variables") or [])[:10] if isinstance(v, dict)],
    }


def generate(dest: Path | None = None, out_dir: Path | None = None) -> Path:
    base = Path(out_dir) if out_dir is not None else OUTPUT_DIR
    dest = dest or (base / "api" / "guzhi.json")
    dest.parent.mkdir(parents=True, exist_ok=True)

    items = {}
    for f in sorted(base.glob("data/" + "[0-9]" * 6 + ".js")):
        parsed = _parse_stock_js(f)
        if parsed:
            items[parsed["code"]] = parsed

    dates = [str(x.get("dataTimestamp") or "") for x in items.values()]
    dates = [d for d in dates if len(d) == 10]
    payload = {
        "schemaVersion": "1.0",
        # 统一用北京时间（GitHub runner 默认 UTC，Worker 看门狗按 +08:00 解析）
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600)),
        "dataAsOf": max(dates) if dates else "",
        "oldestDataTimestamp": min(dates) if dates else "",
        "count": len(items),
        "source": "guzhi-expert",
        "zoneOrder": ZONE_ORDER,
        "items": items,
    }
    atomic_write_text(dest, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return dest


if __name__ == "__main__":
    out = generate()
    import os as _os
    print(f"✅ {out} ({_os.path.getsize(out) // 1024}KB, "
          f"{json.loads(out.read_text(encoding='utf-8'))['count']} 只)")
