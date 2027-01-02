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
_SEG_ROWS_CACHE: dict[str, list[dict]] = {}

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
    rows = _SEG_ROWS_CACHE.get(f"{code}:{years_back}")
    if rows is None:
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
        _SEG_ROWS_CACHE[f"{code}:{years_back}"] = rows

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


def _fmt_period(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def fetch_segment_detail(code: str, years_back: int = 4, max_items: int = 15) -> dict:
    """主营构成演进（近 3 个年报 + 最新一期）与境内外地区分部（复用进程内 F9 原始行，0 额外 HTTP）。

    输出：
      {
        "segment_history": [{"period","kind","items":[{item, revenue, revenue_pct, cost, gross_profit, gross_margin, revenue_yoy, gross_profit_pct, gm_yoy_pp}]}...],
        "region_segments": [{"item","period","revenue","revenue_pct","gross_margin","revenue_yoy","gm_yoy_pp"}...],
      }
    """
    code = str(code or "").strip()
    # 确保原 fetch_segments 触发过缓存（如未触发则直接拉一次并缓存）
    _ = fetch_segments(code, years_back=5)
    rows = _SEG_ROWS_CACHE.get(f"{code}:5")
    if not rows:
        for k, v in _SEG_ROWS_CACHE.items():
            if k.startswith(f"{code}:"):
                rows = v
                break
    if not rows:
        return {"segment_history": [], "region_segments": []}

    def _parse_period_rows(prs):
        by_kind: dict[int, list[dict]] = {}
        for r in prs:
            try:
                kd = int(r.get("N001_1") or 0)
            except (TypeError, ValueError):
                kd = 0
            by_kind.setdefault(kd, []).append(r)
        return by_kind

    periods = sorted({str(r.get("N001") or "").strip() for r in rows if r.get("N001")}, reverse=True)
    # 选主维度 kind：与 fetch_segments 优先级一致 (2 产品 → 4 业务 → 1 行业 → 3 地区)
    chosen_kind = None
    for p in periods:
        bk = _parse_period_rows([r for r in rows if str(r.get("N001") or "").strip() == p])
        for k in SEG_KIND_PRIORITY:
            if k == 3:
                continue
            if bk.get(k):
                chosen_kind = k
                break
        if chosen_kind:
            break

    # 目标报告期：近 3 个年报(12-31) + 最新一期（保持时间正序或倒序？返回倒序最新在前便于阅读，history 同口径对比用按同期查找）
    annual_ps = [p for p in periods if p.endswith("1231") or p.endswith("12-31")][:3]
    latest_p = periods[0]
    target_ps = list(dict.fromkeys(([latest_p] if latest_p else []) + annual_ps))

    def _digits(x: str) -> str:
        return "".join(ch for ch in str(x) if ch.isdigit())[:8]

    def _find_base(ps_map, p, item_name, key="rev"):
        """同比/毛利对比基期：找上一年同月日（8 位数字统一比较，不受横线影响）。"""
        sd = _digits(p)
        if len(sd) < 8:
            return None
        prev_p = f"{int(sd[:4]) - 1}{sd[4:]}"
        cands = [x for x in ps_map if _digits(x).startswith(prev_p)]
        if not cands:
            tail = sd[4:]
            cands = [x for x in ps_map if _digits(x).startswith(str(int(sd[:4]) - 1))
                     and _digits(x)[4:6] == tail[:2]]
        if not cands:
            return None
        items = ps_map[cands[0]].get("items") or []
        for it in items:
            if it["item"] == item_name:
                return it
        return None

    # 建立全部报告期解析缓存以便同比查基期
    all_by_p = {}
    for p in periods:
        prs = [r for r in rows if str(r.get("N001") or "").strip() == p]
        if chosen_kind:
            items_raw = _parse_period_rows(prs).get(chosen_kind) or []
            rev_tot = sum(abs(_num(r.get("N003")) or 0) for r in items_raw)
            def _gp_yi(rr):
                _g = _yi(rr.get("N007"))
                if _g is not None:
                    return abs(_g)
                _rv, _gm = _yi(rr.get("N003")), _num(rr.get("N009"))
                return abs(_rv * _gm / 100.0) if (_rv is not None and _gm is not None) else 0.0
            gp_tot = sum(_gp_yi(r) for r in items_raw)
            lst = []
            for r in items_raw:
                name = str(r.get("N002") or "").strip()
                rev = _num(r.get("N003"))
                if not name or rev is None:
                    continue
                gp = _yi(r.get("N007"))
                gm = _num(r.get("N009"))
                # 部分报告期 N007 毛利额为空但 N009 毛利率有值：按 收入×毛利率 推算毛利贡献（口径注明为推算）
                if gp is None and gm is not None:
                    gp = round(rev / 1e8 * gm / 100.0, 4)
                lst.append({
                    "item": name, "revenue": round(rev / 1e8, 4),
                    "revenue_pct": round(rev / rev_tot * 100.0, 2) if rev_tot else None,
                    "cost": _yi(r.get("N005")), "gross_profit": gp,
                    "gross_margin": round(gm, 2) if gm is not None else None,
                    "gross_profit_pct": round(abs(float(gp or 0)) / gp_tot * 100.0, 2) if gp_tot and gp is not None else None,
                })
                if len(lst) >= max_items:
                    break
            all_by_p[p] = {"items": lst}
            continue
        all_by_p[p] = {"items": []}

    hist = []
    for p in target_ps:
        lst = all_by_p.get(p, {}).get("items") or []
        for it in lst:
            base = _find_base(all_by_p, p, it["item"])
            it["revenue_yoy"] = (round((it["revenue"] / base["revenue"] - 1.0) * 100.0, 2)
                                 if base and base.get("revenue") and base["revenue"] > 0 and it.get("revenue") is not None
                                 else None)
            it["gm_yoy_pp"] = (round(it["gross_margin"] - base["gross_margin"], 2)
                               if base and it.get("gross_margin") is not None and base.get("gross_margin") is not None
                               else None)
        if lst:
            hist.append({"period": _fmt_period(p), "kind": SEG_KIND.get(chosen_kind or 2, "产品"), "items": lst})

    # 地区维度 kind==3（V4：近 3 年年报+最新期 + 同比/毛利率变动 + 境内/境外聚合）
    region_ps = [p for p in periods if _parse_period_rows([r for r in rows if str(r.get("N001") or "").strip() == p]).get(3)]
    region_annual = [p for p in region_ps if p.endswith("1231") or p.endswith("12-31")][:3]
    region_target_ps = list(dict.fromkeys(([region_ps[0]] if region_ps else []) + region_annual))
    reg_by_p = {}
    for p in region_ps:
        prs = _parse_period_rows([r for r in rows if str(r.get("N001") or "").strip() == p]).get(3) or []
        rev_tot = sum(abs(_num(r.get("N003")) or 0) for r in prs)
        lst = []
        for r in prs:
            name = str(r.get("N002") or "").strip()
            rev = _num(r.get("N003"))
            if not name or rev is None:
                continue
            gm = _num(r.get("N009"))
            gp = _yi(r.get("N007"))
            if gp is None and gm is not None:
                gp = round(rev / 1e8 * gm / 100.0, 4)
            lst.append({"item": name, "revenue": round(rev / 1e8, 4),
                        "revenue_pct": round(rev / rev_tot * 100.0, 2) if rev_tot else None,
                        "gross_margin": gm, "gross_profit": gp})

        reg_by_p[p] = lst

    def _reg_base(p, item_name):
        s_p = _fmt_period(p)
        for pp, items in reg_by_p.items():
            ps = _fmt_period(pp)
            if ps[:4] == str(int(s_p[:4]) - 1) and ps[4:7] == s_p[4:7]:
                for x in items:
                    if x["item"] == item_name:
                        return x
        return None

    reg_out: list[dict] = []
    region_history: list[dict] = []
    for p in region_target_ps:
        items_out = []
        for it in (reg_by_p.get(p) or [])[:12]:
            it2 = dict(it)
            it2["period"] = _fmt_period(p)
            base_it = _reg_base(p, it["item"])
            it2["revenue_yoy"] = (round((it["revenue"] / base_it["revenue"] - 1.0) * 100.0, 2)
                                  if base_it and base_it.get("revenue") and it.get("revenue") is not None else None)
            it2["gm_yoy_pp"] = (round(it["gross_margin"] - base_it["gross_margin"], 2)
                                if base_it and it.get("gross_margin") is not None and base_it.get("gross_margin") is not None else None)
            items_out.append(it2)
        if items_out:
            region_history.append({"period": _fmt_period(p), "items": items_out})
            if p == (region_ps[0] if region_ps else None):
                reg_out = items_out[:8]

    def _split_dom_oversea(items):
        dom_kw = ("境内", "国内", "内销", "大陆", "中国", "华东", "华南", "华北", "华中", "西南", "西北", "东北")
        ovs_kw = ("境外", "海外", "国外", "外销", "国际", "出口", "亚洲", "欧洲", "美洲", "非洲", "大洋洲", "东南亚", "欧美")
        dom = [x for x in items if any(k in x["item"] for k in dom_kw) and not any(k in x["item"] for k in ovs_kw)]
        ovs = [x for x in items if any(k in x["item"] for k in ovs_kw)]
        def _agg(arr):
            revs = [x.get("revenue") for x in arr if isinstance(x.get("revenue"), (int, float))]
            if not revs:
                return None
            tot = sum(revs)
            gps = [x.get("gross_profit") for x in arr if isinstance(x.get("gross_profit"), (int, float))]
            gm = (sum(gps) / tot * 100.0) if gps and tot else None
            yoy_v = [x.get("revenue_yoy") for x in arr if isinstance(x.get("revenue_yoy"), (int, float))]
            w = [x.get("revenue") for x in arr if isinstance(x.get("revenue"), (int, float)) and isinstance(x.get("revenue_yoy"), (int, float))]
            yoy = None
            if w:
                yv = [x.get("revenue_yoy") for x in arr if isinstance(x.get("revenue"), (int, float)) and isinstance(x.get("revenue_yoy"), (int, float))]
                yoy = round(sum(a * b for a, b in zip(w, yv)) / sum(w), 2) if sum(w) else None
            return {"revenue": round(tot, 4), "gross_margin": round(gm, 2) if gm is not None else None, "revenue_yoy": yoy}
        return dom, ovs, _agg(dom), _agg(ovs)

    latest_reg_items = reg_by_p.get(region_ps[0]) if region_ps else []
    # 用最新期带 yoy/gm 的 items 更完整
    latest_items_full = []
    if region_history:
        latest_items_full = region_history[0].get("items") or []
    dom, ovs, dom_agg, ovs_agg = _split_dom_oversea(latest_items_full or latest_reg_items or [])
    region_split = None
    if (dom_agg or ovs_agg) and latest_items_full:
        tot_rev = sum((x.get("revenue") or 0) for x in latest_items_full) or 0
        region_split = {
            "period": region_history[0]["period"] if region_history else _fmt_period(region_ps[0]),
            "domestic": dom_agg, "overseas": ovs_agg,
            "domestic_pct": round((dom_agg or {}).get("revenue", 0) / tot_rev * 100.0, 2) if tot_rev and dom_agg else None,
            "overseas_pct": round((ovs_agg or {}).get("revenue", 0) / tot_rev * 100.0, 2) if tot_rev and ovs_agg else None,
            "gm_gap_pp": (round((ovs_agg or {}).get("gross_margin") - (dom_agg or {}).get("gross_margin"), 2)
                          if (dom_agg and ovs_agg and dom_agg.get("gross_margin") is not None and ovs_agg.get("gross_margin") is not None) else None),
            "overseas_yoy_minus_domestic_yoy": (round((ovs_agg or {}).get("revenue_yoy") - (dom_agg or {}).get("revenue_yoy"), 2)
                                                if (dom_agg and ovs_agg and dom_agg.get("revenue_yoy") is not None and ovs_agg.get("revenue_yoy") is not None) else None),
        }
    return {"segment_history": hist, "region_segments": reg_out,
            "region_history": region_history, "region_split": region_split}
