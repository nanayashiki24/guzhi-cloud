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
import re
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
        # 公司名变更可能影响业务特征词；清掉派生缓存（首次加载时这些全局尚未定义）
        try:
            _DOC_CACHE.clear()
            _IDF_CACHE["idf"] = {}
            _IDF_CACHE["n"] = 0
        except NameError:
            pass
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
_DOC_CACHE: dict[str, set] = {}
_IDF_CACHE: dict = {"idf": {}, "n": 0}

# 主营/公司名中的通用词，不能区分产品差异；不参与相似度计算
_TOKEN_STOP = {
    "业务", "工程", "施工", "程施", "有限", "公司", "股份", "集团", "项目", "产品",
    "销售", "服务", "其他", "国内", "海外", "境内", "境外", "收入", "地区", "区域",
    "经营", "行业", "市场", "客户", "生产", "研发", "贸易", "投资", "运营", "租赁",
    "赁业", "制造", "建设", "建造", "设计", "咨询", "测试", "检测", "管理", "开发",
    "提供", "解决", "方案", "相关", "主要", "核心", "综合", "整体", "分部", "材料",
    "设备", "系统", "技术", "产品", "销售", "业务", "以及其他", "补充",
}

# 交易/指数/资金面标签，不是产品特征；过滤后概念信号才不会被“融资融券/深股通”污染
_GENERIC_CONCEPT_RE = re.compile(
    r"融资融券|沪股通|深股通|国企改革|央企|中特估|漂亮100|MSCI|标普|富时|重仓|持股|"
    r"预增|预盈|涨停|连板|低价股|破净|微盘|次新|新股|沪深300|中证500|上证50|"
    r"深成500|创业成份|科创50|百元股|高送转|股权激励|回购|员工持股|参股|创投|"
    r"转债标的|融资标的|AH股|B股|GDR|QFI|社保|养老金|同花顺|注册制|昨日|DeepSeek"
)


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
        _DOC_CACHE.clear()
        _IDF_CACHE["idf"] = {}
        _IDF_CACHE["n"] = 0
        return d
    except Exception:
        return _BIZ_CACHE or {}


def _clean_biz_items(items: list[str]) -> list[str]:
    """去掉非经营项（其他/净现金/IPO募资/地区交叉等）与括号注释。"""
    out = []
    for it in items or []:
        t = str(it).strip()
        if not t or any(x in t for x in ("其他", "净现金", "IPO", "募资", "合并",
                                          "抵销", "总部", "公司层面", "地域交叉")):
            continue
        t = t.split("（")[0].split("(")[0].strip()
        if not t or t in ("合计", "业务"):
            continue
        out.append(t)
    return out


def _tokenize_text(text: str) -> set:
    toks = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", str(text or "")):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _TOKEN_STOP:
                toks.add(bg)
    for a in re.findall(r"[A-Za-z0-9]{2,}", str(text or "")):
        toks.add(a.lower())
    return toks


def _doc_tokens(code: str) -> set:
    """主营构成 + 公司名的业务特征词（含公司名可捕捉“路桥/交建”等行业短语）。"""
    if code in _DOC_CACHE:
        return _DOC_CACHE[code]
    texts = _clean_biz_items(load_biz().get(code) or [])
    nm = str((load_map().get(code) or {}).get("name") or "").replace(" ", "").replace("-", "")
    nm = re.sub(r"[WU]$", "", nm).replace(" ", "")
    if nm:
        texts.append(nm)
    toks: set = set()
    for t in texts:
        toks |= _tokenize_text(t)
    _DOC_CACHE[code] = toks
    return toks


def _idf_map() -> dict:
    """按全市场主营文档频次计算 IDF；越少见的词（路桥/硅片/晶圆）权重越高。"""
    if _IDF_CACHE.get("idf"):
        return _IDF_CACHE["idf"]
    codes = set(load_biz().keys()) | set(load_map().keys())
    df: dict[str, int] = {}
    n = 0
    for c in codes:
        ts = _doc_tokens(c)
        if not ts:
            continue
        n += 1
        for t in ts:
            df[t] = df.get(t, 0) + 1
    idf = {t: math.log((n + 1) / (v + 1)) + 1.0 for t, v in df.items()}
    _IDF_CACHE["idf"] = idf
    _IDF_CACHE["n"] = n
    return idf


def _text_sims(a: str, b: str) -> tuple[float, float]:
    """返回 (目标侧加权覆盖率, 对称 Dice)，避免大公司业务项多被 Jaccard 误罚。"""
    A, B = _doc_tokens(a), _doc_tokens(b)
    if not A or not B:
        return 0.0, 0.0
    inter = A & B
    if not inter:
        return 0.0, 0.0
    idf = _idf_map()
    num = sum(idf.get(t, 1.0) for t in inter)
    sa = sum(idf.get(t, 1.0) for t in A)
    sb = sum(idf.get(t, 1.0) for t in B)
    cov = num / sa if sa > 0 else 0.0
    dice = 2.0 * num / (sa + sb) if (sa + sb) > 0 else 0.0
    return cov, dice


def biz_sim(a: str, b: str) -> float:
    """主营构成的对称相似度（IDF 加权 Dice，0~1）。"""
    return _text_sims(a, b)[1]


def _clean_concepts(code: str) -> set:
    return {str(x) for x in (load_concepts().get(code) or [])
            if not _GENERIC_CONCEPT_RE.search(str(x))}


def industry_of(code: str) -> str:
    return str((load_map().get(code) or {}).get("industry") or "")


def peers_for(code: str, industry_hint: str = "", limit: int = 5,
              market_cap: float | None = None) -> list[str]:
    """返回同业代码列表（不含自身）

    选样逻辑（2026-12-25 优化）：
      1) 候选池：三级行业（T 码）+ 同二级行业内业务高度匹配的公司（覆盖度≥0.12）；
         解决「立昂微→只选半导体材料、漏掉功率器件」这类三级行业过窄的错位；
      2) 打分：主营/公司名 IDF 加权相似度（覆盖度 + Dice，区分“路桥/公路/硅片/功率”
         等行业特征词，弱化“工程/施工/业务”等通用词）+ 概念 Jaccard（过滤融资融券/
         指数/资金面等噪声标签）+ 市值距离（轻惩罚，避免大市值可比公司被挤掉）；
      3) 三级行业候选加少量优先级，市值下限按 10%→5%→2%→0 自适应放宽。
    """
    m = load_map()
    if not m:
        return []
    me = m.get(code) or {}
    my_ind = str(me.get("industry") or industry_hint or "").strip()
    my_t3 = str(me.get("tdx_l3") or "").strip()
    my_l2 = str(me.get("tdx_l2") or "").strip()
    my_mcap = market_cap if isinstance(market_cap, (int, float)) and market_cap > 0 else me.get("mcap")
    my_concepts = _clean_concepts(code)

    candidates = []
    for c, v in m.items():
        if c == code:
            continue
        v_t3 = str(v.get("tdx_l3") or "").strip()
        v_l2 = str(v.get("tdx_l2") or "").strip()
        v_ind = str(v.get("industry") or "").strip()
        same3 = bool(my_t3) and v_t3 == my_t3
        same2 = bool(my_l2) and v_l2 == my_l2
        if my_t3 or my_l2:
            if not (same3 or same2):
                continue
        elif not (my_ind and v_ind == my_ind):
            continue

        mc = v.get("mcap")
        has_mc = isinstance(mc, (int, float)) and mc > 0
        if has_mc:
            dist = (abs(math.log(mc / my_mcap))
                    if isinstance(my_mcap, (int, float)) and my_mcap > 0 else 0.0)
        else:
            # 行业映射里部分 688/新股缺 mcap/name；先给较保守的距离，等 fetch_peers 补实时行情。
            # 若连 biz 也缺失，再加缺失信息惩罚，避免“无名小票”凭概念标签挤掉五粮液这类真同业。
            mc = None
            dist = 2.5

        cov, dice = _text_sims(code, c)
        has_biz = bool(_doc_tokens(c))
        # 同二级行业但非三级同组：必须业务覆盖度够高才纳入，避免“同属建筑/半导体”泛化
        if my_t3 and not same3 and cov < 0.15:
            continue

        ccon = _clean_concepts(c)
        inter = len(my_concepts & ccon) if my_concepts and ccon else 0
        union = len(my_concepts | ccon) if (my_concepts or ccon) else 0
        cj = inter / union if union else 0.0
        unknown_penalty = 0.0 if (has_mc or has_biz) else 0.4
        score = (4.0 * cov + 1.5 * dice + 0.15 * cj - 0.15 * dist
                 + (0.25 if same3 else 0.0) - unknown_penalty)
        candidates.append((score, dist, mc, c, has_biz))

    if not candidates:
        return []
    # 龙头优先选头部同行（避免 2000 亿伊利被文本相似度带去几十亿微盘牧场）：
    # 当本股市值 ≥300 亿时，过滤掉市值不足本股 8% 的微型标的，并对市值 ≥本股 25% 的头部同行给显著加权，再按综合分排序
    if isinstance(my_mcap, (int, float)) and my_mcap >= 300.0:
        big_cands = [x for x in candidates if isinstance(x[2], (int, float)) and x[2] >= my_mcap * 0.08]
        if len(big_cands) >= 3:
            candidates = big_cands
        def _leader_key(x):
            mc_x = x[2] if isinstance(x[2], (int, float)) else 0.0
            head_bonus = 0.6 if mc_x >= my_mcap * 0.25 else 0.0
            # 在业务覆盖度相近的前提下，头部市值同业优先（市值分上限 2.2）
            mc_score = min(2.2, math.log(max(mc_x, 1.0) / max(my_mcap, 1.0) + 1.0) * 2.5)
            return -(x[0] + head_bonus + mc_score)
        candidates.sort(key=_leader_key)
        picked_codes = [x[3] for x in candidates[:max(limit * 2, 8)]]
        # 保证同行业头部前 5 名（按真实市值）至少进入候选前 5，优先挑业务匹配度最高的 5 家头部
        top_by_mc = sorted(big_cands, key=lambda x: -(x[2] or 0))[:5]
        merged_codes = []
        for x in top_by_mc + candidates:
            if x[3] not in merged_codes:
                merged_codes.append(x[3])
            if len(merged_codes) >= limit:
                break
        return merged_codes[:limit]
    candidates.sort(key=lambda x: (-x[0], x[1]))

    if not isinstance(my_mcap, (int, float)) or my_mcap <= 0:
        return [x[3] for x in candidates[:limit]]

    known = [x for x in candidates if x[2] is not None]
    missing_biz = [x for x in candidates if x[2] is None and x[4]]
    missing_unknown = [x for x in candidates if x[2] is None and not x[4]]

    for floor in (0.10, 0.05, 0.02):
        el = [x for x in known if x[2] >= my_mcap * floor]
        if len(el) >= limit:
            picked = el[:limit]
            # 名称/市值缺失但业务高度匹配的同业（如安迪苏对新华和成）允许替换末位
            cutoff = picked[-1][0] + 0.25
            extras = [x for x in missing_biz if x[0] > cutoff]
            if extras:
                picked = sorted(picked + extras, key=lambda x: (-x[0], x[1]))[:limit]
            return [x[3] for x in picked]

    # 最后兜底：已知样本 + 有业务证据的缺失样本；仍不足才补纯概念/无信息样本
    pool = sorted(known + missing_biz, key=lambda x: (-x[0], x[1]))
    if len(pool) < limit:
        pool += sorted(missing_unknown, key=lambda x: (-x[0], x[1]))
    return [x[3] for x in pool[:limit]]


def peer_industry_label(code: str, industry_hint: str = "") -> str:
    me = load_map().get(code) or {}
    return str(me.get("industry") or industry_hint or "")
