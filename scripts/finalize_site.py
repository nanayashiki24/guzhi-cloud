#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合并 shard 产物 → 线上回填 → 重建站点/API → 重试清单 → 审计 → 可选部署

用法:
  python scripts/finalize_site.py [--artifacts artifacts] [--deploy]
      [--project guzhi-cloud] [--force-deploy] [--skip-audit]
      [--live-base URL] [--min-retention 0.95]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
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

_CODE_RE = re.compile(r"^\d{6}$")
_MANIFEST_RE = re.compile(r"window\.GUZHI_LIST\s*=\s*(\[[\s\S]*?\])\s*;?")


def _output_dir() -> Path:
    env = os.environ.get("GUZHI_OUTPUT_DIR", "").strip()
    return Path(env) if env else ROOT / "output"


def merge_artifacts(artifacts_dir: Path, out_dir: Path) -> int:
    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    if not artifacts_dir.exists():
        return 0
    for p in artifacts_dir.rglob("*.js"):
        if not (_CODE_RE.match(p.stem) and p.parent.name == "data"):
            continue
        shutil.copy2(p, data_dir / p.name)
        n += 1
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for p in artifacts_dir.rglob("*.json"):
        if p.parent.name == "runs":
            shutil.copy2(p, runs_dir / p.name)
    return n


def _live_session():
    import requests
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "guzhi-finalize/1.0"})
    return s


def fetch_live_manifest(live_base: str) -> list[str] | None:
    """返回线上当前 manifest 的股票代码列表；抓取失败返回 None"""
    if not live_base:
        return None
    try:
        r = _live_session().get(live_base.rstrip("/") + "/data/manifest.js", timeout=20)
        if r.status_code != 200 or not r.text.strip():
            logger.info("线上 manifest 不存在（首次部署或尚未生成），不执行回填")
            return None
        m = _MANIFEST_RE.search(r.text)
        if not m:
            return None
        items = json.loads(m.group(1))
        codes = [str(x.get("code")) for x in items if isinstance(x, dict) and x.get("code")]
        return [c for c in codes if _CODE_RE.match(c)]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取线上 manifest 失败（跳过回填）: {type(e).__name__}")
        return None


def backfill_from_live(live_base: str, out_dir: Path, live_codes: list[str]) -> tuple[int, int]:
    """把线上已有但本地缺失的 data/{code}.js 拉回本地，防止缓存丢失后站点缩水"""
    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    have = {p.stem for p in data_dir.glob("[0-9]" * 6 + ".js")}
    todo = [c for c in live_codes if c not in have]
    if not todo:
        return 0, 0
    base = live_base.rstrip("/")
    session = _live_session()

    def _get(code: str) -> bool:
        try:
            r = session.get(f"{base}/data/{code}.js", timeout=20)
            if r.status_code != 200:
                return False
            txt = r.text
            if f'GUZHI["{code}"]' not in txt or "window.GUZHI" not in txt:
                return False
            tmp = data_dir / f".{code}.js.tmp"
            tmp.write_text(txt, encoding="utf-8")
            tmp.replace(data_dir / f"{code}.js")
            return True
        except Exception:
            return False

    with cf.ThreadPoolExecutor(max_workers=12) as ex:
        res = list(ex.map(_get, todo))
    ok = sum(1 for x in res if x)
    return ok, len(todo) - ok


def rebuild_manifest(out_dir: Path) -> int:
    data_dir = out_dir / "data"
    items = []
    for f in sorted(data_dir.glob("[0-9]" * 6 + ".js")):
        try:
            raw = f.read_text(encoding="utf-8")
            start = raw.find("{", raw.find(f'GUZHI["{f.stem}"]'))
            d, _ = json.JSONDecoder().raw_decode(raw, start)
            items.append({
                "code": d.get("code", f.stem),
                "name": d.get("name", ""),
                "market": d.get("market", ""),
            })
        except Exception as e:  # noqa: BLE001
            logger.debug(f"manifest 跳过 {f.stem}: {e}")
    items.sort(key=lambda x: x["code"])
    (data_dir / "manifest.js").write_text(
        "window.GUZHI_LIST = " + json.dumps(items, ensure_ascii=False, indent=2) + ";\n",
        encoding="utf-8")
    return len(items)


def _parse_stock_js(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
        start = raw.find("{", raw.find(f'GUZHI["{path.stem}"]'))
        if start < 0:
            return None
        d, _ = json.JSONDecoder().raw_decode(raw, start)
        return d
    except Exception:
        return None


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
        "fairRange [low, high]", "midPoint", "buyZone", "watchLine", "zones", "zoneOfPrice",
        "dataTimestamp",
    ],
    "zoneOrder": ["击球区", "偏低区", "偏贵区", "极端定价"],
    "updateCadence": "每月 28 日全量；每日差异补估；API 随站点同一次部署原子更新",
    "disclaimer": "仅作估值研究，不构成投资建议；不使用卖方一致预期/评级/目标价。",
}


def write_api(out_dir: Path) -> int:
    """生成 /api/v1/guzhi.json、/api/v1/stocks/{code}.json、/api/v1/schema.json、/api/guzhi.json"""
    api_dir = out_dir / "api"
    v1_dir = api_dir / "v1"
    stocks_dir = v1_dir / "stocks"
    stocks_dir.mkdir(parents=True, exist_ok=True)

    try:
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location("gen_api_json", ROOT / "scripts" / "gen_api_json.py")
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        dest = mod.generate(v1_dir / "guzhi.json", out_dir=out_dir)
        shutil.copyfile(dest, api_dir / "guzhi.json")
        logger.info(f"api summary: {dest.stat().st_size // 1024}KB")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"生成 api summary 失败: {e}")

    n = 0
    for f in sorted((out_dir / "data").glob("[0-9]" * 6 + ".js")):
        d = _parse_stock_js(f)
        if not d:
            continue
        (stocks_dir / f"{f.stem}.json").write_text(
            json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        n += 1
    (v1_dir / "schema.json").write_text(
        json.dumps(API_SCHEMA, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(f"api per-stock json: {n} 个")
    return n


def prune_to_pool(out_dir: Path) -> int:
    """删除不在 data/seed/pool_week.json 当前固定池内的旧 data/*.js"""
    pool_file = ROOT / "data" / "seed" / "pool_week.json"
    try:
        d = json.loads(pool_file.read_text(encoding="utf-8"))
        codes = {str(x.get("code")).zfill(6) for x in (d.get("stocks") or [])
                 if isinstance(x, dict) and x.get("code")}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取固定池失败，跳过裁剪: {e}")
        return 0
    if not codes:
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
    if new:
        retry_file.write_text("\n".join(new) + "\n", encoding="utf-8")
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
    args = ap.parse_args()

    out_dir = _output_dir()
    cfg = load_config(ROOT)
    om = OutputManager(out_dir, cfg.resolve_assets_dir())

    artifacts_dir = Path(args.artifacts)
    merged = merge_artifacts(artifacts_dir, out_dir)
    logger.info(f"合入产物 {merged} 个")

    live_base = args.live_base or (f"https://{args.project}.pages.dev" if args.project else "")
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
        if args.prune_to_pool:
            try:
                pj = json.loads((ROOT / "data" / "seed" / "pool_week.json").read_text(encoding="utf-8"))
                pool_n = len({str(x.get("code")).zfill(6) for x in (pj.get("stocks") or [])
                              if isinstance(x, dict) and x.get("code")})
                if pool_n > 0:
                    expected = min(live_count, pool_n) if live_count > 0 else pool_n
            except Exception:
                pass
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
