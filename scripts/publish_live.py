#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""增量发布：分片跑估值的同时，把已跑成功的标的实时合并进线上站点并发布 JSON API

用法:
  后台循环（分片任务内与估值并行）:
    python scripts/publish_live.py --watch output --site "$RUNNER_TEMP/site" \\
        --until-file "$RUNNER_TEMP/shard_finished" --done-file "$RUNNER_TEMP/publish_done"
  单次（分片结束兜底）:
    python scripts/publish_live.py --once --watch output --site "$RUNNER_TEMP/site"

每次发布:
  1. 读取线上 manifest，把线上已有、发布目录缺失的 data/*.js 回填进来（只补缺，不覆盖新结果）；
  2. 把 --watch/data 下新出现或内容更新、且校验通过的 NNNNNN.js 合入发布目录；
  3. 重建 manifest.js / scan-index.js / JSON API（单股 JSON 只写有变化的，摘要整体重生成）；
  4. 调 scripts/cf_upload.py 部署。

安全:
  - 线上状态读不到、回填有失败、或发布目录标的数少于线上 → 本轮不发布（站点只增不减）；
  - 任何失败都不影响估值进程：后台失败退避重试，分片末尾由 --once 兜底，
    整个运行结束仍有 finalize 全量合并部署；
  - 发布目录与估值输出目录分离，分片产物里只有本分片自己的标的。
环境: CF_PAGES_PROJECT / CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID / GUZHI_API_PREFIX /
      GUZHI_ENDPOINTS_JSON / GUZHI_LIVE_BASE
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logger = logging.getLogger("publish")

from valuation_expert.config import load_config  # noqa: E402
from valuation_expert.output_manager import OutputManager  # noqa: E402
from valuation_expert.utils import atomic_write_text  # noqa: E402
from scripts.site_state import probe_live_manifest  # noqa: E402
import scripts.finalize_site as fs  # noqa: E402
import scripts.gen_api_json as ga  # noqa: E402

_REQUIRED = ("code", "name", "snapshot", "fairRange", "levels", "zones", "dataTimestamp")


def _parse_stock_text(txt: str, code: str) -> dict | None:
    try:
        start = txt.find("{", txt.find(f'GUZHI["{code}"]'))
        if start < 0:
            return None
        d, _ = json.JSONDecoder().raw_decode(txt, start)
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _session():
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "guzhi-publish/1.0"})
    # 回填用 12 线程并发；requests 默认连接池只有 10，不加大就会反复丢弃连接、重做 TLS 握手
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def backfill_live(base: str, site_dir: Path, live_codes: list[str],
                  budget_s: float = 180.0) -> tuple[int, int]:
    """把线上已有、发布目录缺失的 data/{code}.js 拉回来；总时长超预算时未完成的按失败计"""
    data_dir = site_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    todo = [c for c in live_codes if not (data_dir / f"{c}.js").exists()]
    if not todo:
        return 0, 0
    session = _session()
    base = base.rstrip("/")

    def _get(code: str) -> bool:
        try:
            r = session.get(f"{base}/data/{code}.js", timeout=20)
            txt = r.text
            if r.status_code != 200 or f'GUZHI["{code}"]' not in txt or "window.GUZHI" not in txt:
                return False
            d = _parse_stock_text(txt, code)
            if not d or not all(k in d for k in _REQUIRED):
                return False
            tmp = data_dir / f".{code}.js.tmp"
            tmp.write_text(txt, encoding="utf-8")
            tmp.replace(data_dir / f"{code}.js")
            return True
        except Exception:  # noqa: BLE001
            return False

    ex = cf.ThreadPoolExecutor(max_workers=12)
    futs = {ex.submit(_get, c): c for c in todo}
    ok = 0
    try:
        for f in cf.as_completed(futs, timeout=budget_s):
            if f.result():
                ok += 1
    except cf.TimeoutError:
        logger.warning(f"线上回填超过 {int(budget_s)}s 预算，未完成的按失败计")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return ok, len(todo) - ok


class LivePublisher:
    """把 --watch/data 下新完成的标的增量合并进 --site 发布目录并部署"""

    def __init__(self, watch_dir: Path, site_dir: Path, project: str, live_base: str,
                 poll: int = 20, min_gap: int = 45, backfill_budget: float = 180.0):
        self.watch_data = Path(watch_dir) / "data"
        self.site_dir = Path(site_dir)
        self.project = project
        self.live_base = live_base.rstrip("/")
        self.poll = poll
        self.min_gap = min_gap
        self.backfill_budget = backfill_budget
        self.live_codes: list[str] = []
        self._child: subprocess.Popen | None = None   # 进行中的部署子进程
        self._state_file = self.site_dir / ".publish_state.json"
        self._staged: dict[str, str] = self._load_state()   # 已成功发布的 code -> 内容哈希
        self._om: OutputManager | None = None
        self._templates_ready = False
        self._last_deploy = 0.0
        self.deploys = 0

    def _load_state(self) -> dict[str, str]:
        """读取同一发布目录里已发布的记录：分片末尾的 --once 兜底据此判断是否还有新增"""
        try:
            obj = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): str(v) for k, v in obj.items()} if isinstance(obj, dict) else {}

    def _save_state(self) -> None:
        tmp = self._state_file.with_name(".publish_state.tmp")
        tmp.write_text(json.dumps(self._staged), encoding="utf-8")
        tmp.replace(self._state_file)

    def terminate(self) -> None:
        """结束进行中的部署子进程（收尾被终止时不留下孤儿部署进程）"""
        child = self._child
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()

    def scan_watch(self) -> dict[str, str]:
        """--watch/data 下校验通过的 NNNNNN.js → 内容哈希（产出是原子写入，出现即完整）"""
        out: dict[str, str] = {}
        if not self.watch_data.is_dir():
            return out
        for p in self.watch_data.glob("[0-9]" * 6 + ".js"):
            try:
                txt = p.read_text(encoding="utf-8")
            except OSError:
                continue
            d = _parse_stock_text(txt, p.stem)
            if d and all(k in d for k in _REQUIRED):
                out[p.stem] = hashlib.sha256(txt.encode("utf-8")).hexdigest()
        return out

    def pending(self) -> dict[str, str]:
        return {c: h for c, h in self.scan_watch().items() if self._staged.get(c) != h}

    def _prepare(self) -> bool:
        """确认线上状态并回填缺失标的；任何一步不完整都返回 False（本轮不发布）"""
        ok, live = probe_live_manifest(self.live_base)
        if not ok:
            logger.warning("无法确认线上状态，本轮不发布")
            return False
        self.live_codes = live
        if self._om is None:
            cfg = load_config(ROOT)
            self._om = OutputManager(self.site_dir, cfg.resolve_assets_dir())
            self.site_dir.mkdir(parents=True, exist_ok=True)
        filled, failed = backfill_live(self.live_base, self.site_dir, live, self.backfill_budget)
        if failed:
            logger.warning(f"线上回填未完成（缺 {failed} 只），本轮不发布")
            return False
        if filled:
            logger.info(f"线上回填 {filled} 只")
        if not self._templates_ready:
            self._om.copy_templates()
            self._templates_ready = True
        return True

    def _stage(self, pend: dict[str, str]) -> None:
        for code in pend:
            tmp = self.site_dir / "data" / f".{code}.js.tmp"
            shutil.copy2(self.watch_data / f"{code}.js", tmp)
            tmp.replace(self.site_dir / "data" / f"{code}.js")

    def _rebuild(self, changed: list[str]) -> int:
        n = fs.rebuild_manifest(self.site_dir)
        self._om.generate_scan_index()
        v1 = self.site_dir / "api" / "v1"
        stocks_dir = v1 / "stocks"
        stocks_dir.mkdir(parents=True, exist_ok=True)
        # 摘要整体重生成（线上回填的标的也要进摘要）
        dest = ga.generate(v1 / "guzhi.json", out_dir=self.site_dir)
        shutil.copyfile(dest, self.site_dir / "api" / "guzhi.json")
        # 单股 JSON 只写有变化的 + 回填后还没有 JSON 的
        todo = set(changed) | {
            p.stem for p in self.site_dir.glob("data/" + "[0-9]" * 6 + ".js")
            if not (stocks_dir / f"{p.stem}.json").exists()
        }
        for code in sorted(todo):
            d = fs.parse_stock_js(self.site_dir / "data" / f"{code}.js")
            if d:
                atomic_write_text(stocks_dir / f"{code}.json",
                                  json.dumps(d, ensure_ascii=False, separators=(",", ":")))
        if not (v1 / "schema.json").exists():
            atomic_write_text(v1 / "schema.json",
                              json.dumps(fs.API_SCHEMA, ensure_ascii=False, indent=2))
        return n

    def _deploy(self) -> bool:
        n = sum(1 for _ in (self.site_dir / "data").glob("[0-9]" * 6 + ".js"))
        if n < len(self.live_codes):
            logger.warning(f"发布目录 {n} 只 < 线上 {len(self.live_codes)} 只，本轮不发布")
            return False
        if not os.environ.get("CLOUDFLARE_API_TOKEN"):
            logger.error("缺 CLOUDFLARE_API_TOKEN，无法发布")
            return False
        env = dict(os.environ, GUZHI_OUTPUT_DIR=str(self.site_dir))
        cmd = [sys.executable, str(ROOT / "scripts" / "cf_upload.py"),
               "--project", self.project]
        child = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self._child = child
        try:
            out, _ = child.communicate(timeout=900)
            rc = child.returncode
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            logger.error("部署超时")
            return False
        finally:
            self._child = None
        for line in (out or "").splitlines():
            if line.startswith("[deploy]") and "个 OK" not in line:
                logger.info("  " + line)
        if rc != 0:
            logger.error(f"部署失败 rc={rc}")
            return False
        self.deploys += 1
        self._last_deploy = time.monotonic()
        return True

    def publish_once(self) -> bool:
        """扫描 → 回填线上 → 合入新产出 → 重建 → 部署。无新产出视为成功。"""
        pend = self.pending()
        if not pend:
            return True
        if not self._prepare():
            return False
        pend = self.pending()   # 回填期间可能又有标的跑完
        self._stage(pend)
        n = self._rebuild(sorted(pend))
        if not self._deploy():
            return False
        self._staged.update(pend)
        self._save_state()
        shown = ", ".join(sorted(pend)[:5]) + ("…" if len(pend) > 5 else "")
        logger.info(f"已发布 {len(pend)} 只（{shown}），线上共 {n} 只，第 {self.deploys} 次发布")
        return True

    def run(self, until_file: Path | None, done_file: Path | None, max_minutes: float) -> int:
        deadline = time.monotonic() + max_minutes * 60
        fails = 0
        try:
            while True:
                pend = self.pending()
                if not pend:
                    if until_file is None or until_file.exists():
                        return 0
                    time.sleep(self.poll)
                else:
                    # 刚发布过就先攒一攒，避免同一只标的的连续改写触发密集部署
                    if until_file is not None and until_file.exists():
                        pass   # 收尾阶段立即发布
                    elif time.monotonic() - self._last_deploy < self.min_gap:
                        time.sleep(self.poll)
                        continue
                    if self.publish_once():
                        fails = 0
                    else:
                        fails += 1
                        if until_file is not None and until_file.exists() and fails >= 5:
                            logger.error("收尾发布连续失败，交给分片末尾的兜底发布")
                            return 1
                        time.sleep(min(60 * fails, 300))
                if time.monotonic() > deadline:
                    logger.warning(f"到达最长运行时间（{int(max_minutes)} 分钟），退出")
                    return 0
        finally:
            if done_file is not None:
                Path(done_file).parent.mkdir(parents=True, exist_ok=True)
                Path(done_file).write_text("done", encoding="utf-8")


def main() -> int:
    # finalize_site 导入时已配置过根 logger，这里强制换成带 publish 标记的格式，便于在分片日志里辨认
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [publish][%(levelname)s] %(message)s",
                        force=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", required=True, help="估值输出目录（其 data/ 下新出现的 NNNNNN.js 即待发布）")
    ap.add_argument("--site", required=True, help="发布目录（与估值输出分离，避免污染分片产物）")
    ap.add_argument("--once", action="store_true", help="只发布一轮后退出")
    ap.add_argument("--until-file", default="", help="该文件出现后做完当前发布即退出")
    ap.add_argument("--done-file", default="", help="退出时写入该文件，供调用方等待")
    ap.add_argument("--project", default=os.environ.get("CF_PAGES_PROJECT", "").strip())
    ap.add_argument("--live-base", default=os.environ.get("GUZHI_LIVE_BASE", "").strip())
    ap.add_argument("--poll", type=int, default=20, help="扫描新产出的间隔（秒）")
    ap.add_argument("--min-gap", type=int, default=45, help="两次部署的最小间隔（秒）")
    ap.add_argument("--max-minutes", type=float, default=325, help="后台循环的最长运行时间")
    args = ap.parse_args()

    if not args.project or not os.environ.get("CLOUDFLARE_API_TOKEN"):
        logger.warning("未配置 CF_PAGES_PROJECT / CLOUDFLARE_API_TOKEN，跳过发布")
        return 0
    live_base = args.live_base or f"https://{args.project}.pages.dev"
    pub = LivePublisher(Path(args.watch), Path(args.site), args.project, live_base,
                        poll=args.poll, min_gap=args.min_gap)
    if args.once:
        ok = pub.publish_once()
        if not ok:
            print("::warning title=增量发布失败::分片产出未能实时上线（不影响估值；"
                  "运行结束的 finalize 仍会全量部署）")
        return 0 if ok else 1

    def _on_terminate(*_args):
        pub.terminate()
        sys.exit(1)   # run() 的 finally 会写 done-file

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_terminate)
    return pub.run(Path(args.until_file) if args.until_file else None,
                   Path(args.done_file) if args.done_file else None, args.max_minutes)


if __name__ == "__main__":
    sys.exit(main())
