#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合并 shard 产物 → 线上回填 → 重建站点/API → 重试清单 → 审计 → 可选部署

用法:
  python scripts/finalize_site.py [--artifacts artifacts] [--deploy]
      [--project guzhi-cloud] [--force-deploy] [--skip-audit]
      [--live-base URL] [--min-retention 0.95] [--prune-to-pool]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("finalize")

from valuation_expert.config import load_config  # noqa: E402
from valuation_expert.output_manager import OutputManager  # noqa: E402
from valuation_expert.utils import atomic_write_text  # noqa: E402
from scripts.site_state import (fetch_live_manifest, backfill_from_live,  # noqa: E402
                                parse_stock_js, valid_stock_js,
                                probe_live_manifest)

_CODE_RE = re.compile(r"^\d{6}$")


def _output_dir() -> Path:
    env = os.environ.get("GUZHI_OUTPUT_DIR", "").strip()
    return Path(env) if env else ROOT / "output"


def merge_artifacts(artifacts_dir: Path, out_dir: Path) -> int:
    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    if not artifacts_dir.exists():
        return 0
    # 排序保证 Layer 2 红队证伪后的最终产物在普通 shard 产物之后覆盖合入（避免被旧分片文件回写）
    _all_js = list(artifacts_dir.rglob("*.js"))
    _all_js.sort(key=lambda x: (1 if "layer2-redteam" in str(x) else 0, str(x)))
    for p in _all_js:
        if not (_CODE_RE.match(p.stem) and p.parent.name == "data"):
            continue
        if not valid_stock_js(p):
            logger.warning(f"合入跳过损坏/不完整产物: {p.name}")
            continue
        dst = data_dir / p.name
        tmp = data_dir / ("." + p.name + ".merge.tmp")
        shutil.copy2(p, tmp)
        tmp.replace(dst)
        n += 1
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for p in artifacts_dir.rglob("*.json"):
        if p.parent.name == "runs":
            try:
                shutil.copy2(p, runs_dir / p.name)
            except Exception:
                pass
    return n


def _artifact_codes(artifacts_dir: Path) -> set[str]:
    """分片产物里有效的标的代码集合（data/NNNNNN.js）"""
    if not artifacts_dir.exists():
        return set()
    return {p.stem for p in artifacts_dir.rglob("*.js")
            if _CODE_RE.match(p.stem) and p.parent.name == "data" and valid_stock_js(p)}


def rebuild_manifest(out_dir: Path) -> int:
    data_dir = out_dir / "data"
    items = []
    for f in sorted(data_dir.glob("[0-9]" * 6 + ".js")):
        d = parse_stock_js(f)
        if not d:
            logger.warning(f"manifest 跳过损坏文件: {f.name}")
            continue
        items.append({
            "code": d.get("code", f.stem),
            "name": d.get("name", ""),
            "market": d.get("market", ""),
        })
    items.sort(key=lambda x: x["code"])
    atomic_write_text(
        data_dir / "manifest.js",
        "window.GUZHI_LIST = " + json.dumps(items, ensure_ascii=False, indent=2) + ";\n")
    return len(items)


def _parse_stock_js(path: Path) -> dict | None:
    return parse_stock_js(path)


API_SCHEMA = {
    "schemaVersion": "1.0",
    "description": "估值专家静态 JSON API（只读、CORS 开放）",
    "endpoints": {
        "/api/v1/guzhi.json": "全部标的最新估值摘要（items 按代码索引）",
        "/api/v1/stocks/{code}.json": "单只标的完整估值详情（与站点 guzhi.html 同源）",
        "/api/v1/schema.json": "本 schema 说明",
    },
    "summaryFields": [
        "code", "name", "market", "price", "marketCap", "peTTM", "pb", "divYield",
        "fairRange [low, high]", "midPoint", "buyZone", "actionableBuyZone", "buyZoneType", "watchLine", "zones", "zoneOfPrice",
        "dataTimestamp", "valuationStatus", "valuationStatusReasons", "prRatio",
        "playbook", "methodFamily", "actionableBuy", "valuationRecipe", "evidenceUsed",
        "downsideFloor", "oddsProfile", "safetyDiscount", "driverTree",
    ],
    "zoneOrder": ["击球区", "偏低区", "偏贵区", "极端定价"],
    "zoneBoundary": "[min, max)，最后一档 [max, 9999]；zones 恒为 击球区/偏低区/偏贵区/极端定价 四键数值数组",
    "buyZoneType": "actionable=高确定性可执行买点；reference=参考买价（作者折扣价或正资产参考底，需跟踪验证）；crisis_floor=无正资产底时0.1PB上限危机底；none=资不抵债0.01占位；null=旧数据缺类型",
    "actionableBuyZone": "仅 valuationStatus=reliable 且 actionableBuy=true 时为可执行买价数值，其余情况恒为 null（下游判断可执行买点应使用此字段或 actionableBuy + buyZoneType）",
    "summaryMeta": ["generatedAt", "dataAsOf", "oldestDataTimestamp", "count"],
    "updateCadence": "每周日 06:00（北京时间）全池重估；每日差异/重试/过期（默认 35 天）补估；API 随站点同一次部署原子更新",
    "disclaimer": "仅作估值研究，不构成投资建议；不使用卖方一致预期/评级/目标价。",
}


def write_api(out_dir: Path) -> int:
    """生成 /api/v1/guzhi.json、/api/v1/stocks/{code}.json、/api/v1/schema.json、/api/guzhi.json"""
    api_dir = out_dir / "api"
    v1_dir = api_dir / "v1"
    stocks_dir = v1_dir / "stocks"
    stocks_dir.mkdir(parents=True, exist_ok=True)

    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("gen_api_json", ROOT / "scripts" / "gen_api_json.py")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    dest = mod.generate(v1_dir / "guzhi.json", out_dir=out_dir)
    shutil.copyfile(dest, api_dir / "guzhi.json")
    logger.info(f"api summary: {dest.stat().st_size // 1024}KB")

    n = 0
    for f in sorted((out_dir / "data").glob("[0-9]" * 6 + ".js")):
        d = _parse_stock_js(f)
        if not d:
            continue
        atomic_write_text(
            stocks_dir / f"{f.stem}.json",
            json.dumps(d, ensure_ascii=False, separators=(",", ":")))
        n += 1
    atomic_write_text(
        v1_dir / "schema.json",
        json.dumps(API_SCHEMA, ensure_ascii=False, indent=2))
    logger.info(f"api per-stock json: {n} 个")
    return n


def load_pool_codes() -> set[str]:
    """读取 data/seed/pool_week.json 当前固定池代码集合；失败返回空集。"""
    pool_file = ROOT / "data" / "seed" / "pool_week.json"
    try:
        d = json.loads(pool_file.read_text(encoding="utf-8"))
        return {str(x.get("code")).zfill(6) for x in (d.get("stocks") or [])
                if isinstance(x, dict) and x.get("code")}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取固定池失败: {type(e).__name__}")
        return set()


def prune_to_pool(out_dir: Path) -> int:
    """删除不在 data/seed/pool_week.json 当前固定池内的旧 data/*.js"""
    codes = load_pool_codes()
    if not codes:
        logger.warning("固定池为空，跳过裁剪")
        return 0
    removed = 0
    for f in (out_dir / "data").glob("[0-9]" * 6 + ".js"):
        if f.stem not in codes:
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    if (out_dir / "api" / "v1" / "stocks").exists():
        for f in (out_dir / "api" / "v1" / "stocks").glob("*.json"):
            if f.stem not in codes:
                try:
                    f.unlink()
                except Exception:
                    pass
    logger.info(f"固定池裁剪: 移除 {removed} 个池外旧数据")
    return removed


def update_retry_codes(out_dir: Path, artifacts_dir: Path) -> int:
    """把本轮失败/未完成的代码写进 retry_codes.txt，并移除本轮已成功的代码"""
    retry_file = out_dir / "retry_codes.txt"
    existing = set()
    if retry_file.exists():
        existing = {x.strip() for x in retry_file.read_text(encoding="utf-8").splitlines()
                    if _CODE_RE.match(x.strip())}
    run_files: list[Path] = []
    if artifacts_dir.exists():
        run_files += [p for p in artifacts_dir.rglob("*.json") if p.parent.name == "runs"]
    local_runs = out_dir / "runs"
    if local_runs.exists():
        run_files += [p for p in local_runs.glob("*.json")]
    successes, fails = set(), set()
    for rf in run_files:
        try:
            r = json.loads(rf.read_text(encoding="utf-8"))
        except Exception:
            continue
        comp = {str(c) for c in (r.get("completedCodes") or []) if _CODE_RE.match(str(c))}
        successes |= comp
        for c in r.get("failedCodes") or []:
            if _CODE_RE.match(str(c)):
                fails.add(str(c))
        if r.get("status") != "completed":
            for c in r.get("targetCodes") or []:
                c = str(c)
                if _CODE_RE.match(c) and c not in comp:
                    fails.add(c)
    new = sorted((existing - successes) | (fails - successes))
    pool_codes = load_pool_codes()
    if pool_codes:
        new = [c for c in new if c in pool_codes]
    if new:
        atomic_write_text(retry_file, "\n".join(new) + "\n")
    elif retry_file.exists():
        retry_file.unlink()
    logger.info(f"retry_codes: {len(new)} 个（本轮成功 {len(successes)}，失败 {len(fails)}）")
    return len(new)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--artifacts", default=str(ROOT / "artifacts"))
    ap.add_argument("--deploy", action="store_true")
    ap.add_argument("--project", default=os.environ.get("CF_PAGES_PROJECT", "").strip())
    ap.add_argument("--force-deploy", action="store_true")
    ap.add_argument("--skip-audit", action="store_true")
    ap.add_argument("--live-base", default=os.environ.get("GUZHI_LIVE_BASE", "").strip())
    ap.add_argument("--min-retention", type=float, default=0.95)
    ap.add_argument("--prune-to-pool", action="store_true")
    ap.add_argument("--only-if-new", action="store_true",
                    help="仅当分片产物含有线上还没有的标的时才重建部署（定时同步用）")
    args = ap.parse_args()

    out_dir = _output_dir()
    cfg = load_config(ROOT)
    om = OutputManager(out_dir, cfg.resolve_assets_dir())

    artifacts_dir = Path(args.artifacts)
    merged = merge_artifacts(artifacts_dir, out_dir)
    logger.info(f"合入产物 {merged} 个")

    live_base = args.live_base or (f"https://{args.project}.pages.dev" if args.project else "")
    live_ok: bool | None = None   # --only-if-new 时表示线上状态已确认
    if args.only_if_new:
        # 定时同步只负责把分片产物里线上还没有的标的补上线；线上已是最新就什么都不做
        live_ok, live_codes = probe_live_manifest(live_base) if live_base else (False, None)
        if not live_ok:
            logger.info("无法确认线上状态，跳过本次同步（不部署）")
            return 0
        art = _artifact_codes(artifacts_dir)
        new = art - set(live_codes)
        if not new:
            logger.info("线上已包含全部分片产物，无需发布")
            return 0
        logger.info(f"分片产物中 {len(new)} 只线上还没有，继续同步")
        # 同步模式以"分片产物 + 线上"为准：缓存里不属于分片产物的旧数据先清掉，再从线上回填，
        # 避免缓存比线上旧时把线上较新的结果盖回去
        for f in (out_dir / "data").glob("[0-9]" * 6 + ".js"):
            if f.stem not in art:
                f.unlink()
                json_f = out_dir / "api" / "v1" / "stocks" / f"{f.stem}.json"
                if json_f.exists():
                    json_f.unlink()
    else:
        live_codes = fetch_live_manifest(live_base) if live_base else None
    live_count = len(live_codes) if live_codes is not None else 0
    if live_codes:
        filled, failed = backfill_from_live(live_base, out_dir, live_codes)
        logger.info(f"线上回填: 线上 {live_count} 只，补回 {filled} 个，失败 {failed} 个")

    if args.prune_to_pool:
        prune_to_pool(out_dir)

    om.copy_templates()
    n_manifest = rebuild_manifest(out_dir)
    om.generate_scan_index()
    write_api(out_dir)
    update_retry_codes(out_dir, artifacts_dir)

    if not args.skip_audit:
        try:
            import importlib.util as _ilu
            p = ROOT / "scripts" / "audit_data.py"
            spec = _ilu.spec_from_file_location("audit_data", p)
            mod = _ilu.module_from_spec(spec)
            spec.loader.exec_module(mod)
            r = mod.run_audit(out_dir / "audit_report.json")
            hard_total = sum(len(v) for v in r["hard"].values())
            logger.info(f"audit: total={r['total']} hard={hard_total} "
                        + ", ".join(f"{k}={len(v)}" for k, v in sorted(r["hard"].items())))
            quality = r.get("quality") or {}
            if quality:
                logger.info("quality: " + json.dumps(quality, ensure_ascii=False)[:500])
        except Exception as e:  # noqa: BLE001
            logger.warning(f"audit 失败: {e}")

    logger.info(f"站点就绪: {out_dir}（manifest {n_manifest} 只）")

    if args.deploy:
        if not args.project:
            logger.error("--deploy 需要 --project 或 CF_PAGES_PROJECT")
            return 1
        if not os.environ.get("CLOUDFLARE_API_TOKEN"):
            logger.error("--deploy 需要 CLOUDFLARE_API_TOKEN")
            return 1
        expected = live_count
        confirmed = bool(args.only_if_new and live_ok)
        if args.prune_to_pool:
            pool_codes = load_pool_codes()
            pool_n = len(pool_codes)
            if pool_n > 0:
                if confirmed:
                    # 同步模式只要求不比线上少；线上确认为空时本次是纯增量
                    expected = min(live_count, pool_n)
                else:
                    expected = min(live_count, pool_n) if live_count > 0 else pool_n
            elif live_count <= 0 and not confirmed and not args.force_deploy:
                logger.error("部署保护触发：无法读取线上 manifest 和固定池，已中止部署")
                return 1
        if live_count <= 0 and expected <= 0 and not confirmed and not args.force_deploy:
            logger.error("部署保护触发：无法确认线上数量/固定池数量，已中止部署")
            return 1
        if expected > 0 and n_manifest < int(expected * args.min_retention):
            if not args.force_deploy:
                logger.error(
                    f"部署保护触发：本次 {n_manifest} 只 < 预期 {expected} 只 × {args.min_retention:.2f}，"
                    "已中止部署（确认无误可加 --force-deploy）")
                return 1
            logger.warning("部署保护被 --force-deploy 绕过")
        cmd = [sys.executable, str(ROOT / "scripts" / "cf_upload.py"),
               "--project", args.project, "--branch", "main"]
        if args.force_deploy:
            cmd.append("--force")
        rc = subprocess.run(cmd).returncode
        if rc != 0:
            logger.error(f"部署失败 rc={rc}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
