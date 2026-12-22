# -*- coding: utf-8 -*-
"""深度数据接口客户端（tqlex 协议，无鉴权）—— 主营构成（公司披露）

接口地址由 endpoints 配置注入，不在仓库保存地址常量。
已验证可用的接口（PC 与 GitHub Actions 均可访问）：
  CWServ.tdxf9_ag_sysinfo          [code] → zqid（f9 内部证券 id，必须查）
  CWServ.tdxf9_ag_cwfz_zygc        [start_year, end_year, code, zqid] → 主营构成
                                   ["002", code, zqid] → 机构数汇总
                                   ["004", code, zqid] → 三年一致预测
  CWServ.tdxf9_ag_tybj_zhbj        ["001", code] → 行业标签 (tdxhy_L3)
                                   ["002", code, flag, indcode, fields] → 同业比较表

参考实现：辅助决策/stage0nas/runtime/resident/sources/f9_*.py
"""
from __future__ import annotations

import json
import logging
from typing import Optional
from urllib.parse import quote
from urllib.request import Request, urlopen

from ..endpoints import require

logger = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

ZYGC_ENTRY = "CWServ.tdxf9_ag_cwfz_zygc"
TYBJ_ENTRY = "CWServ.tdxf9_ag_tybj_zhbj"
SYSINFO_ENTRY = "CWServ.tdxf9_ag_sysinfo"

_ZQID_CACHE: dict[str, str] = {}

# 主营构成分类方向：1行业 2产品 3地区 4业务
SEG_KIND = {1: "行业", 2: "产品", 3: "地区", 4: "业务"}
SEG_KIND_PRIORITY = (2, 4, 1, 3)   # 优先按产品，其次按业务/行业/地区


def _f9_base() -> str:
    return str(require("f9_host")).rstrip("/")


def tqlex_post(entry: str, params, stock: str = "", timeout: float = 20.0) -> dict:
    host = _f9_base()
    url = f"{host}/TQLEX?Entry={quote(entry)}&RI="
    body = json.dumps({"Params": params}, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    referer = (f"{host}/site/tdxf9/agf9/page_index.html?stock={stock}"
               if stock else f"{host}/site/tdxf9/agf9/page_index.html")
    req = Request(url, data=body, headers={
        "Accept": "*/*", "Content-Type": "text/plain;charset=UTF-8",
        "Origin": host, "Referer": referer, "User-Agent": UA,
    }, method="POST")
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _table(resp: dict, idx: int = 0) -> list[dict]:
    rs = (resp or {}).get("ResultSets") or []
    if idx >= len(rs):
        return []
    cols = rs[idx].get("ColName") or []
    out = []
    for row in rs[idx].get("Content") or []:
        if isinstance(row, list):
            out.append({cols[i]: row[i] for i in range(min(len(cols), len(row)))})
    return out


def _ok(resp: dict) -> bool:
    return str((resp or {}).get("ErrorCode", "")) in ("0", "")


def zqid(code: str) -> str:
    """code → f9 内部证券 id（内存缓存，进程内每只只查一次）"""
    if code in _ZQID_CACHE:
        return _ZQID_CACHE[code]
    try:
        rows = _table(tqlex_post(SYSINFO_ENTRY, [code], stock=code))
        z = str(rows[0].get("zqid") or "").strip() if rows else ""
    except Exception as e:  # noqa: BLE001
        logger.debug(f"F9 sysinfo 失败 {code}: {e}")
        z = ""
    _ZQID_CACHE[code] = z
    return z


def _num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _yi(v):
    f = _num(v)
    return round(f / 1e8, 4) if f is not None else None


# ---------------------------------------------------------------- 主营构成

def fetch_segments(code: str, years_back: int = 5) -> list[dict]:
    """F9 主营构成 → 与旧版 akshare 相同的 segments 结构

    返回: [{category, item, revenue(亿), cost(亿), gross_profit(亿),
            gross_margin(%), revenue_pct(%), period}, ...]
    """
    z = zqid(code)
    if not z:
        return []
    end_year = 2026
    try:
        import datetime as _dt
        end_year = _dt.date.today().year
    except Exception:  # noqa: BLE001
        pass
    try:
        resp = tqlex_post(ZYGC_ENTRY, [end_year - years_back, end_year, code, z], stock=code)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"F9 主营构成失败 {code}: {e}")
        return []
    if not _ok(resp):
        return []
    rows = _table(resp)
    if not rows:
        return []

    # 找报告期：最新一期可能只披露收入（成本/毛利率为空，如茅台 2026Q3），
    # 优先取「有成本/毛利率」的最新一期，找不到再退最新一期。
    periods = sorted({str(r.get("N001") or "").strip() for r in rows if r.get("N001")}, reverse=True)
    if not periods:
        return []

    def _pick(period: str):
        prs = [r for r in rows if str(r.get("N001") or "").strip() == period]
        by_kind: dict[int, list[dict]] = {}
        for r in prs:
            try:
                kind = int(r.get("N001_1") or 0)
            except (TypeError, ValueError):
                kind = 0
            by_kind.setdefault(kind, []).append(r)
        for kind in SEG_KIND_PRIORITY:
            if by_kind.get(kind):
                return kind, by_kind[kind]
        return None

    chosen = None
    fallback = None
    for period in periods:
        c = _pick(period)
        if not c:
            continue
        if fallback is None:
            fallback = (period, c[0], c[1])
        if any(_num(r.get("N009")) is not None or _num(r.get("N005")) is not None
               for r in c[1]):
            chosen = (period, c[0], c[1])
            break
    if chosen is None:
        chosen = fallback
    if chosen is None:
        return []
    latest, kind, items = chosen

    # 收入合计（用于算占比）
    rev_total = sum(abs(_num(r.get("N003")) or 0) for r in items)

    out = []
    for r in items:
        rev = _num(r.get("N003"))
        name = str(r.get("N002") or "").strip()
        if not name or rev is None:
            continue
        out.append({
            "category": SEG_KIND.get(kind, "产品"),
            "item": name,
            "revenue": round(rev / 1e8, 4),
            "cost": _yi(r.get("N005")),
            "gross_profit": _yi(r.get("N007")),
            "gross_margin": _num(r.get("N009")),
            "revenue_pct": round(rev / rev_total * 100, 4) if rev_total else None,
            "period": str(latest),
        })
        if len(out) >= 25:
            break
    return out
