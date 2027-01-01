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

        # zones 四档固定键：任何情况下都保留四键与数值边界，保证其它项目 zones["击球区"][1] 永不 KeyError/NoneType
        raw_z = {}
        for z in d.get("zones", []):
            if isinstance(z, dict) and z.get("label") in ZONE_ORDER:
                raw_z[z.get("label")] = (z.get("min"), z.get("max"))

        levels = d.get("levels") or {}
        snap = d.get("snapshot") or {}
        price = snap.get("price") if isinstance(snap.get("price"), (int, float)) and snap.get("price") > 0 else None
        fr = d.get("fairRange") or {}
        vr = d.get("valuationRecipe") if isinstance(d.get("valuationRecipe"), dict) else {}
        status = d.get("valuationStatus") or vr.get("status") or "reliable"
        actionable_flag = bool(d.get("actionableBuy") if d.get("actionableBuy") is not None else vr.get("actionableBuy", status == "reliable"))

        # 取有效价格锚（全部为 float 数值）
        def _num(v, fallback):
            return float(v) if isinstance(v, (int, float)) and v == v and v > 0 else fallback

        base_lo = _num(fr.get("low"), _num(levels.get("fairLow"), price or 1.0))
        base_hi = _num(fr.get("high"), _num(levels.get("fairHigh"), base_lo))
        if base_hi < base_lo:
            base_lo, base_hi = base_hi, base_lo
        mid_v = _num(d.get("midPoint"), _num(levels.get("watchLine"), (base_lo + base_hi) / 2.0))

        buy_raw = levels.get("buyZone")
        if not isinstance(buy_raw, (int, float)) and isinstance((d.get("buyLine") or {}).get("zone"), (int, float)):
            buy_raw = (d.get("buyLine") or {}).get("zone")
        buy_v = round(float(buy_raw), 2) if isinstance(buy_raw, (int, float)) and buy_raw > 0 else None
        if buy_v is None:
            # 向后兼容兜底：旧报告无 buyZone 时也给数值参考（现价或合理下沿，标记 buyZoneType=reference），绝不返回 0/空
            _fb = price if isinstance(price, (int, float)) and price > 0 else base_lo
            if isinstance(_fb, (int, float)) and _fb > 0:
                buy_v = round(float(_fb), 2)

        # 四档区间连续对齐：击球区 [0, buyZone 或 fairLow]、偏低区 [z0, z1]、偏贵区 [z1, z2]、极端定价 [z2, 9999]
        if buy_v is not None:
            z1_min, z1_max = buy_v, max(buy_v, mid_v) if status != "insufficient_anchor" else base_hi
            z0_max = buy_v
        else:
            z0_max = base_lo
            z1_min, z1_max = base_lo, mid_v
        z1_max = max(z1_min, z1_max)
        z2_min = max(z1_max, base_hi if status != "insufficient_anchor" else z1_max)
        z2_max = max(z2_min, round(z2_min * 1.0, 2)) if status == "insufficient_anchor" else max(z2_min, max(base_hi, mid_v))
        # 保证严格单调连续：z0=[0,z0_max], z1=[z0_max,z1_max], z2=[z1_max,z2_max], z3=[z2_max,9999]
        z0_max = round(max(0.01, z0_max), 2)
        z1_max = round(max(z0_max, z1_max), 2)
        z2_max = round(max(z1_max, z2_max), 2)
        zones = {
            "击球区": [0, z0_max],
            "偏低区": [z0_max, z1_max],
            "偏贵区": [z1_max, z2_max],
            "极端定价": [z2_max, 9999],
        }

        # 快照价落区（对所有 status 都给出有效 zoneOfPrice，不让接入方拿到 null）
        zone_of = None
        if isinstance(price, (int, float)):
            for label in ZONE_ORDER:
                rng = zones[label]
                if rng[0] <= price < rng[1] or (label == "极端定价" and price >= rng[0]):
                    zone_of = label
                    break
        if zone_of is None:
            zone_of = "极端定价" if price else None

        fair_range_out = [round(base_lo, 2), round(base_hi, 2)]
        mid_out = round(mid_v, 2) if isinstance(mid_v, (int, float)) else None
        watch_out = _num(levels.get("watchLine"), z1_max)
        buy_type = ("actionable" if actionable_flag else "reference") if buy_v is not None else None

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
            "fairRange": fair_range_out,
            "midPoint": mid_out,
            "buyZone": buy_v,
            "watchLine": round(watch_out, 2) if isinstance(watch_out, (int, float)) else z1_max,
            "zones": zones,
            "zoneOfPrice": zone_of,
            "dataTimestamp": d.get("dataTimestamp", ""),
            "valuationStatus": status,
            "valuationStatusReasons": d.get("valuationStatusReasons") or (vr.get("gaps") or [])[:4],
            "prRatio": (d.get("earningsPower") or {}).get("prRatio")
            if isinstance(d.get("earningsPower"), dict) else None,
            "playbook": d.get("playbook") or vr.get("playbook"),
            "methodFamily": d.get("methodFamily"),
            "actionableBuy": actionable_flag,
            "buyZoneType": buy_type,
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
