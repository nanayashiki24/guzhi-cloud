#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Layer 2 候选击球区红队证伪与横向赔率 PK 执行脚本（在全池 Layer 1 初筛完成后运行）。

用法：
  # 单股深研红队（手动指定代码，强制跑红队）
  python scripts/run_layer2_redteam.py --deep 600887,002475 --out-dir output --data-from-live

  # 全池初筛后自动挑出 reliable（有买点）候选中 Top 60 只（按机会成本得分）跑空头红队，并重算全市场横向排名
  python scripts/run_layer2_redteam.py --top-n 60 --out-dir output --data-from-live
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from valuation_expert.config import load_config  # noqa: E402
from valuation_expert.cross_ranker import score_candidate_opp, compute_cross_rankings  # noqa: E402
from valuation_expert.deep_research import run_red_team_on_report, apply_red_team_verdict  # noqa: E402
from valuation_expert.text_sanitize import enforce_banned_clean  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("layer2_redteam")


def _read_local_or_live(out_dir: Path, code: str, from_live: bool) -> tuple[dict | None, Path]:
    local_f = out_dir / "data" / f"{code}.js"
    if local_f.exists():
        try:
            txt = local_f.read_text(encoding="utf-8")
            m = re.search(r'window\.GUZHI\s*\[\s*"' + code + r'"\s*\]\s*=\s*', txt)
            if m:
                return json.loads(txt[m.end():txt.rfind("}") + 1]), local_f
        except Exception:
            pass
    if from_live:
        try:
            import os
            base = os.environ.get("GUZHI_LIVE_BASE", "").strip().rstrip("/")
            if base:
                req = urllib.request.Request(f"{base}/data/{code}.js", headers={"User-Agent": "Mozilla/5.0"})
                txt = urllib.request.urlopen(req, timeout=10).read().decode("utf-8")
                m = re.search(r'window\.GUZHI\s*\[\s*"' + code + r'"\s*\]\s*=\s*', txt)
                if m:
                    return json.loads(txt[m.end():txt.rfind("}") + 1]), local_f
        except Exception:
            pass
    return None, local_f


def _save_js(out_dir: Path, code: str, obj: dict, target_path: Path):
    obj = enforce_banned_clean(obj)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    content = f'window.GUZHI = window.GUZHI || {{}};\nwindow.GUZHI["{code}"] = ' + json.dumps(obj, ensure_ascii=False, indent=2) + ";\n"
    tmp = target_path.with_suffix(".js.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(target_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deep", default="", help="逗号分隔的股票代码，强制跑红队")
    ap.add_argument("--top-n", type=int, default=0, help="自动挑评分最高的 N 只 reliable 股跑红队")
    ap.add_argument("--out-dir", default="output")
    ap.add_argument("--data-from-live", action="store_true", help="本地缺文件时从 GUZHI_LIVE_BASE 读取线上报告")
    args = ap.parse_args()

    out_dir = (ROOT / args.out_dir) if not Path(args.out_dir).is_absolute() else Path(args.out_dir)
    cfg = load_config(ROOT)
    # 读取横向排名
    ranks_cache = out_dir / "cache" / "cross_rankings.json"
    ranks = json.loads(ranks_cache.read_text(encoding="utf-8")) if ranks_cache.exists() else {}

    targets: list[str] = []
    if args.deep:
        targets = [c.strip().zfill(6) for c in args.deep.split(",") if c.strip()]
    elif args.top_n > 0:
        # 从扫描索引挑 reliable 标的并按机会得分排序
        idx_f = out_dir / "data" / "scan-index.js"
        cand = []
        if idx_f.exists():
            txt = idx_f.read_text(encoding="utf-8")
            m = re.search(r"=\s*(\{.*\})", txt, re.S)
            if m:
                try:
                    items = (json.loads(m.group(1)) or {}).get("items") or []
                    for it in items:
                        if isinstance(it, dict) and (it.get("valuationStatus") == "reliable" or it.get("actionableBuy")):
                            cand.append(str(it.get("code") or "").zfill(6))
                except Exception:
                    pass
        if not cand:
            # 直接扫本地 data/*.js
            for fp in (out_dir / "data").glob("[0-9]" * 6 + ".js"):
                c0 = fp.stem
                obj, _ = _read_local_or_live(out_dir, c0, False)
                if obj and obj.get("valuationStatus") == "reliable" and obj.get("actionableBuy"):
                    cand.append(c0)
        scored = []
        for c0 in dict.fromkeys(cand):
            obj, _ = _read_local_or_live(out_dir, c0, args.data_from_live)
            if obj and obj.get("valuationStatus") == "reliable" and obj.get("actionableBuy"):
                scored.append((score_candidate_opp(obj)["oppScore"], c0))
        scored.sort(key=lambda x: -x[0])
        targets = [c0 for _, c0 in scored[:max(1, args.top_n)]]

    if not targets:
        logger.info("Layer 2 无需处理的候选标的，退出。")
        return

    passed, downgraded, skipped = 0, 0, 0
    for c0 in targets:
        obj, f_path = _read_local_or_live(out_dir, c0, args.data_from_live)
        if not obj:
            skipped += 1
            continue
        # 默认只对 reliable 标的跑证伪；--deep 单股显式指定时也跑
        if not args.deep and (obj.get("valuationStatus") != "reliable" or not obj.get("actionableBuy")):
            skipped += 1
            continue
        # 若该标的已做过红队且财报指纹未变则跳过（避免重复烧调用）
        prev_rt = obj.get("redTeamReview")
        cur_fp = obj.get("dataFingerprint")
        if prev_rt and prev_rt.get("fp") and prev_rt["fp"] == cur_fp:
            skipped += 1
            continue

        # 取底座（尽量轻量：只用财务底座给红队看，不需完整 fetch_all；这里用 fetcher 缓存）
        from valuation_expert.data_sources.fetcher import DataFetcher
        # 通过 ValuationEngine.fetcher 获取带配置的底座
        from valuation_expert.batch_runner import ValuationEngine
        eng = ValuationEngine(cfg)
        try:
            raw_data = eng.fetcher.fetch_all(c0)
        except Exception as e:
            logger.warning(f"{c0} 底座获取失败，跳过红队：{type(e).__name__}")
            skipped += 1
            continue

        rt = run_red_team_on_report(cfg, raw_data, obj)
        if not rt.get("executed"):
            skipped += 1
            continue
        rank_txt = (ranks.get(c0) or {}).get("text")
        updated = apply_red_team_verdict(obj, rt, cross_rank_txt=rank_txt)
        updated.setdefault("redTeamReview", {})["fp"] = updated.get("dataFingerprint")
        _save_js(out_dir, c0, updated, f_path)
        # 同步更新线上发布的 site 目录？由后续 finalize/publish 步骤统一发布即可
        if updated.get("valuationStatus") == "reference_only" and obj.get("valuationStatus") == "reliable":
            downgraded += 1
            logger.info(f"[{c0}] 红队证伪降级 reliable → reference_only：{rt.get('counterSummary')[:80]}")
        else:
            passed += 1
            logger.info(f"[{c0}] 红队核验通过（bearWeight={rt.get('bearWeight')}）")

    logger.info(f"Layer 2 红队完成：保留买点 {passed}，证伪降级 {downgraded}，跳过 {skipped}")


if __name__ == "__main__":
    main()
