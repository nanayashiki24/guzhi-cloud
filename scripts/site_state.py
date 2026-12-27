#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""站点状态共享工具：线上 manifest 读取与缺失 data/*.js 回填。

被 finalize_site.py 与 daily.yml 的 diff 准备步骤共用，避免 Actions cache
丢失/分叉时把线上已有产出误判为缺失。
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import re
from pathlib import Path

logger = logging.getLogger("site_state")

_CODE_RE = re.compile(r"^\d{6}$")
_MANIFEST_RE = re.compile(r"window\.GUZHI_LIST\s*=\s*(\[[\s\S]*?\])\s*;?")


def _live_session():
    import requests
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "guzhi-finalize/1.0"})
    # 回填用 12 线程并发；requests 默认连接池只有 10，不加大就会反复丢弃连接、重做 TLS 握手
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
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


def probe_live_manifest(live_base: str) -> tuple[bool, list[str]]:
    """读取线上 manifest 代码表，返回 (ok, codes)。

    ok=False 表示无法确认线上状态（网络/服务异常/manifest 损坏），调用方不得据此部署；
    codes 为空表示线上尚无数据。fetch_live_manifest 把"线上为空"和"读取失败"都返回 None，
    增量发布需要区分这两种情况，所以单独提供。
    """
    if not live_base:
        return False, []
    try:
        r = _live_session().get(live_base.rstrip("/") + "/data/manifest.js", timeout=20)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取线上 manifest 失败: {type(e).__name__}")
        return False, []
    if r.status_code == 404:
        return True, []
    if r.status_code != 200:
        logger.warning(f"读取线上 manifest 失败: HTTP {r.status_code}")
        return False, []
    m = _MANIFEST_RE.search(r.text)
    if not m:
        # Pages 没有 404.html 时会用 index.html 兜底（HTTP 200），等同于线上没有 manifest
        return True, []
    try:
        items = json.loads(m.group(1))
    except json.JSONDecodeError:
        logger.warning("线上 manifest 解析失败")
        return False, []
    codes = [str(x.get("code")) for x in items if isinstance(x, dict) and x.get("code")]
    return True, [c for c in codes if _CODE_RE.match(c)]


def backfill_from_live(live_base: str, out_dir: Path, live_codes: list[str]) -> tuple[int, int]:
    """把线上已有但本地缺失的 data/{code}.js 拉回本地，防止缓存丢失后站点缩水"""
    data_dir = Path(out_dir) / "data"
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


def parse_stock_js(path: Path) -> dict | None:
    """解析 data/{code}.js 中的 window.GUZHI[code] 对象；格式异常返回 None。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        start = raw.find("{", raw.find(f'GUZHI["{Path(path).stem}"]'))
        if start < 0:
            return None
        d, _ = json.JSONDecoder().raw_decode(raw, start)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def valid_stock_js(path: Path) -> bool:
    """判断 data/{code}.js 是否可解析且含关键估值字段（用于 daily diff 和合并过滤）。"""
    d = parse_stock_js(path)
    if not d:
        return False
    req = ("code", "name", "snapshot", "fairRange", "levels", "zones", "dataTimestamp")
    return all(k in d for k in req)
