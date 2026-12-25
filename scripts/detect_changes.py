#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日基本面数据变化检测（不调用 LLM，不抓行情/估值历史）

对池内已有产出的股票拉取轻量底座数据（主要财务指标 + 业绩预告 + 分红 + 公司简况），
计算 dataFingerprint 并与 data/{code}.js 中保存的指纹比对；有变化的写入 changed_codes.txt，
供 daily_diff.py 合并进当日重估队列。

用法: python scripts/detect_changes.py [--out output/changed_codes.txt]
        [--concurrency 6] [--limit 0] [--max-change-ratio 0.35] [--allow-mass]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from valuation_expert.data_sources.common import make_session  # noqa: E402
from valuation_expert.data_sources.dividend import fetch_dividend  # noqa: E402
from valuation_expert.data_sources.finance import fetch_forecast, fetch_main_income  # noqa: E402
from valuation_expert.data_sources.profile import fetch_profile  # noqa: E402
from valuation_expert.fingerprint import compute_data_fingerprint  # noqa: E402
from valuation_expert.utils import market_of, normalize_code  # noqa: E402

logger = logging.getLogger("detect_changes")
_FP_RE = re.compile(r'"dataFingerprint"\s*:\s*"([0-9a-fA-F]{8,32})"')


def stored_fingerprint(path: Path) -> str:
    """从落盘 data/{code}.js 读取 dataFingerprint；文件不存在/损坏返回 None。"""
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        if "window.GUZHI[" not in raw:
            return None
        m = _FP_RE.search(raw)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return None


def fetch_light_data(code: str, timeout: int = 15) -> dict:
    """只抓会影响估值结论的慢变量；每任务独立 session 避免线程共享。"""
    code = normalize_code(code)
    market = market_of(code)

    def _sess():
        return make_session(timeout)

    with ThreadPoolExecutor(max_workers=4) as ex:
        f_inc = ex.submit(fetch_main_income, code, market, 6, _sess())
        f_fc = ex.submit(fetch_forecast, code, market, 6, _sess())
        f_div = ex.submit(fetch_dividend, code, 10, _sess())
        f_pro = ex.submit(fetch_profile, code, market, _sess())
        income = f_inc.result(timeout=timeout * 3)
        forecast = f_fc.result(timeout=timeout)
        dividend = f_div.result(timeout=timeout)
        profile = f_pro.result(timeout=timeout)
    return {
        "finance": {"income": income or []},
        "forecast": forecast or [],
        "dividend": dividend or [],
        "profile": profile or {},
    }


def check_one(code: str, data_dir: Path, timeout: int = 15) -> tuple[str, str]:
    """返回 (status, detail)；status: unchanged/changed/error/skip。"""
    fp_path = data_dir / f"{code}.js"
    old = stored_fingerprint(fp_path)
    if old is None:
        return "skip", "无产出/损坏"
    if not old:
        return "changed", "旧产出缺少指纹"
    try:
        raw = fetch_light_data(code, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return "error", f"抓取失败:{type(e).__name__}"
    income = ((raw.get("finance") or {}).get("income")) or []
    profile = raw.get("profile") or {}
    if not income or not str(profile.get("industry") or "").strip():
        return "error", "核心数据缺失"
    new = compute_data_fingerprint(raw)
    if not new:
        return "error", "指纹为空"
    return ("unchanged", "") if new == old else ("changed", "数据指纹变化")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="output/changed_codes.txt")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--codes", default="", help="调试用：逗号分隔代码（仍会与固定池取交集）")
    ap.add_argument("--max-change-ratio", type=float, default=0.35,
                    help="变化比例超过该阈值时视为数据源异常，不输出（防误触发全池重估）")
    ap.add_argument("--allow-mass", action="store_true", help="允许高比例变化直接输出")
    ap.add_argument("--timeout", type=int, default=15)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    from scripts.make_shards import load_pool
    pool = load_pool()
    pool_set = set(pool)
    codes = list(pool)
    if args.codes:
        req = [normalize_code(x) for x in args.codes.split(",") if x.strip()]
        codes = [c for c in req if c in pool_set]
    if args.limit > 0:
        codes = codes[:args.limit]

    out_dir = Path(os.environ.get("GUZHI_OUTPUT_DIR", "").strip() or ROOT / "output")
    data_dir = out_dir / "data"
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = out_dir / out_path.name
    out_path.parent.mkdir(parents=True, exist_ok=True)

    results = {"changed": [], "unchanged": 0, "skip": 0, "error": 0}
    errors: list[str] = []
    t0 = time.time()
    concurrency = max(1, min(int(args.concurrency), 16))
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futs = {ex.submit(check_one, c, data_dir, args.timeout): c for c in codes}
        for fut in as_completed(futs):
            c = futs[fut]
            try:
                st, detail = fut.result()
            except Exception as e:  # noqa: BLE001
                st, detail = "error", type(e).__name__
            if st == "changed":
                results["changed"].append(c)
            elif st == "unchanged":
                results["unchanged"] += 1
            elif st == "skip":
                results["skip"] += 1
            else:
                results["error"] += 1
                if len(errors) < 20:
                    errors.append(f"{c}:{detail}")

    changed = [c for c in codes if c in set(results["changed"])]  # 保持固定池顺序
    checked = len(changed) + results["unchanged"] + results["error"]
    ratio = (len(changed) / checked) if checked else 0.0
    blocked = bool(changed) and ratio > args.max_change_ratio and not args.allow_mass
    if blocked:
        logger.warning("数据变化比例 %.1f%% > %.1f%%，疑似数据源异常/版本升级；"
                       "本次不输出变更（可用 --allow-mass 强制）", ratio * 100,
                       args.max_change_ratio * 100)
        changed = []
    out_path.write_text("\n".join(changed) + ("\n" if changed else ""), encoding="utf-8")
    logger.info("数据变化检测完成: 检查 %d 只，新增/变化 %d，未变 %d，跳过 %d，失败 %d，"
                "变化率 %.1f%%，耗时 %.1fs → %s",
                len(codes), len(changed), results["unchanged"], results["skip"],
                results["error"], ratio * 100, time.time() - t0, out_path)
    if errors:
        logger.warning("检测失败样例: " + "; ".join(errors[:5]))
    print(json.dumps({
        "checked": len(codes), "changed": len(changed), "unchanged": results["unchanged"],
        "skip": results["skip"], "error": results["error"],
        "change_ratio": round(ratio, 3), "blocked": blocked,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
