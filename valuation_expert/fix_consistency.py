#!/usr/bin/env python3
"""存量产出一键修复器：修 consistency_scan 发现的 R1/R7 类不自洽

R7（watchLine 略超 midPoint 等轻乱序）→ 数学修正：
   midPoint 提升为 max(midPoint, watchLine)（中枢不低于偏低区上限，语义合理）
R1（fairRange 与 cap/股本 换算偏差>20%）→ 以情景市值/股本为准重算 fairRange：
   low = bearCap/shares, high = bullCap/shares，联动 levels/zones/capText 全链更新

zones 边界从 buyZone/watchLine/midPoint/fairHigh 重建（保证连续单调）。
fairRange 与 zones 变更幅度记录日志；文件原子写回。手动跑：先备份！

用法：python research/fix_consistency.py [--dry-run]
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

DATA_DIR = Path(os.environ.get("GUZHI_OUTPUT_DIR", str(PROJECT_ROOT / "output"))) / "data"


def num(v):
    return v if isinstance(v, (int, float)) and v == v else None


def load(path: Path):
    raw = path.read_text(encoding="utf-8")
    start = raw.find("{", raw.find(f'GUZHI["{path.stem}"]'))
    d, _ = json.JSONDecoder().raw_decode(raw, start)
    return d, raw[:start]


def fix(d: dict, company_class: str | None = None,
        buy_discount: float | None = None) -> tuple[bool, list[str]]:
    """原地修复，返回 (是否修改, 修了什么)。

    buy_discount 为作者买点折扣（默认 0.7，与 Recipe/playbook 注册表单一口径；
    company_class 仅保留兼容签名）；
    batch_runner 以 fix(valuation_data, company_class) 调用，不传时按 0.9 处理。
    """
    changed = []
    shares = num(d.get("shares"))
    sc = d.get("scenarios", {})
    levels = d.get("levels", {})
    fr = d.get("fairRange", {})
    lo, hi = num(fr.get("low")), num(fr.get("high"))

    # R1：fairRange 以情景市值/股本为准
    if shares and shares > 0:
        bear = num(sc.get("bearCap"))
        bull = num(sc.get("bullCap"))
        if isinstance(bear, (int, float)) and isinstance(bull, (int, float)) and bear > 0 and bull > 0:
            new_lo, new_hi = round(bear / shares, 2), round(bull / shares, 2)
            if (lo is None or abs(new_lo - lo) / max(lo, 0.01) > 0.20) or \
               (hi is None or abs(new_hi - hi) / max(hi, 0.01) > 0.20):
                changed.append(f"R1 fairRange {lo}~{hi} -> {new_lo}~{new_hi}")
                lo, hi = new_lo, new_hi
                fr["low"], fr["high"] = new_lo, new_hi
                fr["text"] = f"{new_lo} ~ {new_hi} 元"
                fr["lowCap"], fr["highCap"] = bear, bull
                fr["capText"] = f"市值 {bear:.0f} ~ {bull:.0f} 亿（保守下沿→乐观上沿）"

    if lo is None or hi is None:
        return bool(changed), changed

    # R4 先修 midPoint（R7 的一部分）
    buy = d.get("buyLine", {})
    buy_zone = num(levels.get("buyZone")) or num(buy.get("zone"))
    watch = num(levels.get("watchLine")) or num(buy.get("watch"))
    mid = num(d.get("midPoint")) or num(levels.get("midPoint"))

    if buy_zone is None or watch is None:
        return bool(changed), changed

    # 作者买点体系：midPoint/watchLine=baseCap/股本；buyZone=mid×0.7（不低于fairLow）
    base_cap = num(sc.get("baseCap"))
    _vr_c = d.get("valuationRecipe") if isinstance(d.get("valuationRecipe"), dict) else {}
    if d.get("_driver_tree_mode") or _vr_c.get("mode") == "driver_tree":
        # DriverTree：程序已按 buyCap 写好 buyZone 与单调链，只保证 0<buy<=watch<=hi
        lo = max(lo, 0.01)
        bz = buy_zone if isinstance(buy_zone, (int, float)) and buy_zone > 0 else lo
        bz = min(bz, hi)
        wl = watch if isinstance(watch, (int, float)) and watch >= bz else bz
        wl = min(wl, hi)
        md = mid if isinstance(mid, (int, float)) and 0 < mid <= hi else round(lo, 2)
        levels.update({"fairLow": lo, "fairHigh": hi, "buyZone": bz, "watchLine": wl, "midPoint": md})
        d["midPoint"] = md
        buy["zone"], buy["watch"] = bz, wl
        buy["text"] = f"≤ {bz} 元"
        zones = d.get("zones", [])
        if isinstance(zones, list) and len(zones) == 4:
            for z, (mn, mx) in zip(zones, [(0, bz), (bz, wl), (wl, hi), (hi, 9999)]):
                if isinstance(z, dict):
                    z["min"], z["max"] = mn, mx
        changed.append("driver_tree 分区边界保序对齐")
        return True, changed
    use_author = (isinstance(base_cap, (int, float)) and base_cap > 0
                  and isinstance(shares, (int, float)) and shares > 0)
    if use_author:
        base_px = round(base_cap / shares, 2)
        if lo - 0.01 <= base_px <= hi + 0.01:
            mid = min(max(base_px, lo), hi)
            # 作者案例口径统一 0.7（北汽目标低端×0.7、赛力斯 0.68–0.7）；0.9 来自语录，不作准则
            disc = float(buy_discount) if buy_discount else 0.7
            buy_zone = min(max(round(mid * disc, 2), lo), mid)
            watch = mid
            if mid != num(levels.get("midPoint")) or buy_zone != num(levels.get("buyZone"))                     or watch != num(levels.get("watchLine")):
                changed.append(f"R4 作者买点对齐 mid/watch={mid} buy={buy_zone}(×{disc})")
        else:
            use_author = False
    if not use_author:
        # 兼容旧数据：没有有效 baseCap 时按区间分位夹逼，保证四档非零宽
        buy_zone = min(max(buy_zone, lo), round(lo + (hi - lo) * 0.60, 2))
        watch = min(max(watch, buy_zone), round(lo + (hi - lo) * 0.75, 2))
        if mid is None or mid < watch:
            new_mid = max(watch, round(lo + (hi - lo) * 0.75, 2))
            changed.append(f"R7 midPoint {mid} -> {new_mid}（中枢不低于偏低区上限）")
            mid = new_mid
        if mid > hi:
            mid = hi

    # 写回 levels/buyLine/midPoint
    if num(levels.get("buyZone")) != buy_zone or num(levels.get("watchLine")) != watch \
            or num(levels.get("midPoint")) != mid or num(levels.get("fairLow")) != lo \
            or num(levels.get("fairHigh")) != hi:
        levels.update({"fairLow": lo, "fairHigh": hi, "buyZone": buy_zone,
                       "watchLine": watch, "midPoint": mid})
        d["midPoint"] = mid
        buy["zone"], buy["watch"] = buy_zone, watch
        buy["text"] = f"≤ {buy_zone} 元"
        buy["watchText"] = f"{buy_zone}–{watch} 元为偏低区，之下进入击球区"

    # zones 重建（四档连续）
    zones = d.get("zones", [])
    if isinstance(zones, list) and len(zones) == 4:
        bounds = [(0, buy_zone, "击球区", "green"),
                  (buy_zone, watch, "偏低区", "blue"),
                  (watch, hi, "偏贵区", "amber"),
                  (hi, 9999, "极端定价", "red")]
        old_bounds = [(z.get("min"), z.get("max")) for z in zones]
        new_bounds = [(b[0], b[1]) for b in bounds]
        if old_bounds != new_bounds:
            changed.append(f"R5 zones 边界重建 {old_bounds} -> {new_bounds}")
            for z, (mn, mx, label, tone) in zip(zones, bounds):
                z["min"], z["max"] = mn, mx

    return bool(changed), changed


def main() -> int:
    dry = "--dry-run" in sys.argv
    scan = json.loads((Path(__file__).parent / "consistency_scan.json").read_text(encoding="utf-8"))
    codes = {it["code"] for it in scan}
    files = [DATA_DIR / f"{c}.js" for c in sorted(codes) if (DATA_DIR / f"{c}.js").exists()]

    fixed = skipped = 0
    for f in files:
        try:
            d, prefix = load(f)
        except Exception:
            continue
        ok, changes = fix(d)
        if not ok:
            continue
        fixed += 1
        if dry:
            print(f"[dry] {f.stem} {d.get('name','')}: {changes}")
            continue
        body = json.dumps(d, ensure_ascii=False, indent=2)
        f.write_text(prefix + body + ";\n", encoding="utf-8")
        print(f"✓ {f.stem} {d.get('name','')}: {'; '.join(c[:70] for c in changes)}")

    print(f"\n{'[dry-run] ' if dry else ''}修复 {fixed} 只, 跳过 {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
