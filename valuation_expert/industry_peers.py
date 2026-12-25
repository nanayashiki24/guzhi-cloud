# -*- coding: utf-8 -*-
"""同行业同业公司推导（替代脆弱的 Web 搜索兜底）

背景（2026-11-12 体检）：
  PEER_MAPPING 只覆盖 43 只股票（占池 1.7%），其余走 Web 搜索兜底：
  regex 从搜索结果抓公司名 → 搜「XXX 股票代码」→ 取第一个 6 位数字。
  实测产出「瑞芯微（半导体）→ 伊利股份（乳制品）」「光启技术 → 科技50指数」
  这类无效同业，导致 260 只股票 peers 只剩 1 个无意义样本。

本模块使用本地行业分类映射（data/seed/industry_map.json）
按「同行业 + 市值相近」推导同业，可靠性远高于正则抓取。

选样策略：同行业内按 |log(市值比)| 升序（市值越接近越优先），
并要求至少 2 家市值不低于自身 0.3 倍的样本，避免只取到微盘股。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

_MAP_CACHE: dict | None = None
_MAP_MTIME: float = 0.0


def _map_candidates() -> list[Path]:
    """行业映射候选路径（按「最新修改时间」择优）。

    容器只挂载 nas/ valuation_expert/ research/(ro) 和几个根文件，
    /app/data 不在挂载列表，所以：
      - nas/industry_map.json     容器内自动刷新产物（rw，优先）
      - research/industry_map.json 发布版（容器只读；PC 可写）
      - data/industry_map.json     本地开发副本
    环境变量 GUZHI_INDUSTRY_MAP 若设置则只认它。
    """
    import os
    root = Path(__file__).resolve().parent.parent
    env = os.environ.get("GUZHI_INDUSTRY_MAP", "").strip()
    if env:
        return [Path(env)]
    return [
        root / "data" / "seed" / "industry_map.json",
        root / "data" / "industry_map.json",
    ]


def _map_path() -> Path:
    """选一个「存在且最新」的映射文件；都不存在时返回首选路径。"""
    cands = [p for p in _map_candidates() if p.exists()]
    if not cands:
        return _map_candidates()[0]
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0]


def load_map() -> dict:
    """加载行业映射（带 mtime 缓存，文件更新后自动重载）

    防御：文件写坏/半截（RaiDrive 偶发）或条目数过少时，不覆盖已有缓存。
    """
    global _MAP_CACHE, _MAP_MTIME
    p = _map_path()
    if not p.exists():
        return {}
    try:
        mt = p.stat().st_mtime
        if _MAP_CACHE is not None and mt == _MAP_MTIME:
            return _MAP_CACHE
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or len(data) < 500:
            return _MAP_CACHE or {}
        _MAP_CACHE = data
        _MAP_MTIME = mt
        return _MAP_CACHE
    except Exception:
        return _MAP_CACHE or {}


_CONCEPT_CACHE: dict | None = None
_CONCEPT_MTIME: float = 0.0


def load_concepts() -> dict[str, list[str]]:
    """加载「代码 → 同花顺概念列表」（research/concept_map.json）

    用于在同三级行业内做产品级细分：北新路桥(路桥施工)与新疆交建重叠 8 个概念，
    与志特新材(铝模板)只重叠 5 个；立昂微与捷捷微电(功率器件)重叠 9 个。
    文件缺失时返回空字典，退化为纯市值相近排序。
    """
    global _CONCEPT_CACHE, _CONCEPT_MTIME
    import os
    root = Path(__file__).resolve().parent.parent
    cands = []
    env = os.environ.get("GUZHI_CONCEPT_MAP", "").strip()
    if env:
        cands.append(Path(env))
    cands += [root / "data" / "seed" / "concept_map.json"]
    p = next((x for x in cands if x.exists()), None)
    if p is None:
        return {}
    try:
        mt = p.stat().st_mtime
        if _CONCEPT_CACHE is not None and mt == _CONCEPT_MTIME:
            return _CONCEPT_CACHE
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or len(d) < 500:
            return _CONCEPT_CACHE or {}
        _CONCEPT_CACHE = d
        _CONCEPT_MTIME = mt
        return d
    except Exception:
        return _CONCEPT_CACHE or {}


_BIZ_CACHE: dict | None = None
_BIZ_MTIME: float = 0.0
_BIGRAM_CACHE: dict[str, set] = {}


def load_biz() -> dict[str, list[str]]:
    """加载「代码 → 主营构成名称列表」（research/biz_map.json）

    来源是 output/data/*.js 的 segments[].biz（估值产出，2911 只 100% 覆盖），
    是产品级可比性最强的信号。文件缺失时返回 {}，退化为概念/市值排序。
    """
    global _BIZ_CACHE, _BIZ_MTIME
    import os
    root = Path(__file__).resolve().parent.parent
    cands = []
    env = os.environ.get("GUZHI_BIZ_MAP", "").strip()
    if env:
        cands.append(Path(env))
    cands += [root / "data" / "seed" / "biz_map.json"]
    cands = [x for x in cands if x.exists()]
    p = max(cands, key=lambda x: x.stat().st_mtime) if cands else None
    if p is None:
        return {}
    try:
        mt = p.stat().st_mtime
        if _BIZ_CACHE is not None and mt == _BIZ_MTIME:
            return _BIZ_CACHE
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or len(d) < 200:
            return _BIZ_CACHE or {}
        _BIZ_CACHE = d
        _BIZ_MTIME = mt
        _BIGRAM_CACHE.clear()
        return d
    except Exception:
        return _BIZ_CACHE or {}


def _bigrams(items: list[str]) -> set:
    """中文近似分词：字符二元组集合（跳过「其他业务」这类无信息项）"""
    out = set()
    for it in items or []:
        t = str(it).strip()
        if not t or t.startswith("其他") or t in ("合计", "合并抵销"):
            continue
        # 去掉括号注释与常见后缀噪声
        t = t.split("（")[0].split("(")[0]
        for i in range(len(t) - 1):
            out.add(t[i:i + 2])
    return out


def biz_sim(a: str, b: str) -> float:
    """主营构成 Jaccard 相似度（0~1）"""
    m = load_biz()
    if a not in _BIGRAM_CACHE:
        _BIGRAM_CACHE[a] = _bigrams(m.get(a) or [])
    if b not in _BIGRAM_CACHE:
        _BIGRAM_CACHE[b] = _bigrams(m.get(b) or [])
    A, B = _BIGRAM_CACHE[a], _BIGRAM_CACHE[b]
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


def industry_of(code: str) -> str:
    return str((load_map().get(code) or {}).get("industry") or "")


def peers_for(code: str, industry_hint: str = "", limit: int = 5,
              market_cap: float | None = None) -> list[str]:
    """返回同业代码列表（不含自身）

    选样顺序（2026-11-15 起）：
      1) 通达信**三级行业**（T 码）同组 + 市值相近 —— 产品级可比
      2) 不足 2 家时退回**一级行业**同组 + 市值相近
    市值相近度用 |log(市值比)| 排序；过小的（< 目标 10%）不进主样本。

    Args:
        code: 目标股票代码
        industry_hint: 映射里没有该股时，用这个一级行业名兜底（raw_data.profile.industry）
        limit: 返回数量上限
    """
    m = load_map()
    if not m:
        return []
    me = m.get(code) or {}
    my_ind = str(me.get("industry") or industry_hint or "").strip()
    my_t3 = me.get("tdx_l3")
    my_mcap = market_cap if isinstance(market_cap, (int, float)) and market_cap > 0 else me.get("mcap")
    _cmap = load_concepts()
    _my_concepts = set(_cmap.get(code) or [])
    _cset = {c: set(v) for c, v in _cmap.items()} if _my_concepts else {}

    def _pick(key_field: str, key_val: str) -> list[str]:
        """同组内按「概念重叠 - 0.8×市值距离」排序

        市值下限自适应（2026-11-15）：原来死卡「≥目标市值 10%」，导致超大市值股
        凑不出同业——贵州茅台（1.8 万亿）只剩五粮液一家、宁德时代只剩 2 家。
        改为 10% → 5% → 2% → 0 逐级放宽，凑到 limit 家为止。
        """
        if not key_val:
            return []
        base = []
        for c, v in m.items():
            if c == code:
                continue
            if str(v.get(key_field) or "").strip() != key_val:
                continue
            mc = v.get("mcap")
            # 行业映射里部分 688/新股没有 mcap/name；不要直接跳过三级行业同组样本，
            # 用较大距离惩罚放进候选，等 fetch_peers 取实时行情再补齐市值。
            if not isinstance(mc, (int, float)) or mc <= 0:
                mc = None
                dist = 2.5
            else:
                dist = (abs(math.log(mc / my_mcap))
                        if isinstance(my_mcap, (int, float)) and my_mcap > 0 else 0.0)
            ov = len(_my_concepts & _cset.get(c, set())) if _my_concepts else 0
            bs = biz_sim(code, c)
            # 产品级权重最高；概念次之；市值只做微调
            score = 3.0 * bs + 0.15 * ov - 0.5 * dist
            base.append((score, dist, mc, c))
        base.sort(key=lambda x: (-x[0], x[1]))

        if not isinstance(my_mcap, (int, float)) or my_mcap <= 0:
            return [c for _, _, _, c in base[:limit]]

        for floor in (0.10, 0.05, 0.02, 0.0):
            picked = [c for _, _, mc, c in base
                      if mc is None or mc >= my_mcap * floor]
            if len(picked) >= limit:
                return picked[:limit]
        return [c for _, _, _, c in base[:limit]]

    # 1) 通达信**三级行业**（产品级，如 X520201 基建工程）
    picked = _pick("tdx_l3", my_t3) if my_t3 else []
    if len(picked) >= 2:
        return picked

    # 2) 二级行业（如 X5202 基础建设）——三级同组池内不足时放宽
    my_l2 = me.get("tdx_l2")
    mid = _pick("tdx_l2", my_l2) if my_l2 else []
    merged = picked + [c for c in mid if c not in picked]
    if len(merged) >= 2:
        return merged[:limit]

    # 3) 一级行业（如 X52 建筑）兜底
    fallback = _pick("industry", my_ind)
    merged = merged + [c for c in fallback if c not in merged]
    return merged[:limit]


def peer_industry_label(code: str, industry_hint: str = "") -> str:
    me = load_map().get(code) or {}
    return str(me.get("industry") or industry_hint or "")
