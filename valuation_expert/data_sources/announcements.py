# -*- coding: utf-8 -*-
"""交易所/上市公司公告直连（近 180 天产销简报、调研纪要、重大合同等）。

隐私约束：
- 接口地址只从 endpoints（config.local.yaml / GUZHI_ENDPOINTS_JSON）读取，公开仓库零 URL 常量；
- 附件/PDF 链接只保留在运行时 raw_data 中供本地解析使用，公开报告不落链接，日志脱敏；
- 网络或反爬失败静默降级为空列表，不阻塞主估值流程。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

from ..endpoints import get as _ep_get
from .common import make_session, safe_float

logger = logging.getLogger(__name__)
_ANN_CACHE_VER = 2  # v2: 定期报告分页三表直抽（旧缓存无 report_tables 自动失效一次）

# 优先抓取的官方一手经营类公告（按重要性排序命中）
_HIGH_VALUE_KW = (
    ("销售简报", 100), ("产销快报", 100), ("产销数据", 100), ("销售情况", 96),
    ("经营数据", 95), ("月度经营", 95), ("投资者关系活动记录", 92), ("调研活动记录", 92),
    ("季度报告", 88), ("半年度报告", 94), ("年度报告", 93), ("业绩说明会", 78),
    ("业绩快报", 90), ("主要经营数据", 95), ("重大合同", 80), ("中标公告", 82), ("预中标", 78),
)
_RISK_KW = (
    ("质押", "pledge"), ("冻结", "pledge"), ("减持", "sell_down"), ("监管问询", "inquiry"),
    ("警示函", "inquiry"), ("资产重组", "reorg"), ("重大资产重组", "reorg"),
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean_html_text(t: str) -> str:
    t = re.sub(r"<br\s*/?>", "\n", str(t or ""), flags=re.I)
    t = re.sub(r"</p>|</div>|</tr>", "\n", t, flags=re.I)
    t = _TAG_RE.sub("", t)
    # 全角空格与普通空格归一，连续空白压缩
    t = t.replace("\u3000", " ")
    lines = [_WS_RE.sub(" ", ln).strip() for ln in t.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _cache_file(code: str) -> Optional[Path]:
    try:
        out = Path(__file__).resolve().parent.parent.parent / "output" / "cache" / "ann"
        out.mkdir(parents=True, exist_ok=True)
        return out / f"{code}.json"
    except Exception:  # noqa: BLE001
        return None


_MDA_ANCHOR_RE = __import__("re").compile(
    r"(?:管理层讨论与分析|经营情况讨论与分析|主营业务分析概述|主营业务分析|产销量情况分析表|产能情况|产能利用率|"
    r"门店变动|新开门店|RevPAR|平均房价|入住率|间夜|算力规模|出栏|主要产品产量|产销量)"
)
_TOC_LINE_RE = __import__("re").compile(r"(?:\.\.\.|…\s*…|第[一二三四五六七八九十]+节\s*[\u4e00-\u9fa5]{2,20}\s+\d{1,4}(?:\s|$))")


def _extract_mda_windows(text: str, max_chars: int = 4200) -> str:
    """定期报告 MD&A 经营数据锚点窗口抽取：
    - 跳过封面、重要提示与目录（从 2200 字符之后找锚点，且过滤含页码连点/目录行的伪命中）；
    - 优先选择周围 600 字内阿拉伯数字出现 ≥3 次（真正含经营数据表格/量价段）的命中；
    - 取最多 3 个不重叠窗口，每处 [m.start()-180, m.start()+1050]，总长受 max_chars 约束。
    """
    s = str(text or "")
    head_part = s[:900]
    candidates = []
    for m in _MDA_ANCHOR_RE.finditer(s, 2200):
        a0 = max(0, m.start() - 180)
        b0 = min(len(s), m.start() + 1050)
        around = s[a0:b0]
        # 目录行过滤：锚点所在行含大量连续点号或“第X节 … 数字页码”结构
        line_s = max(0, s.rfind("\n", 0, m.start()) + 1)
        line_e = s.find("\n", m.end())
        line_e = len(s) if line_e < 0 else line_e
        cur_line = s[line_s:line_e]
        if _TOC_LINE_RE.search(cur_line) or cur_line.count("...") >= 1 or len(cur_line) < 24 and "第" in cur_line and "节" in cur_line:
            continue
        # 附近数字密度（排除年份 202x/19xx）
        nums = [n for n in re.findall(r"\d[\d,]*\.?\d*", around) if not (1900 <= int(n.replace(",", "").split(".")[0] or 0) <= 2099 and len(n) == 4)]
        digit_score = len(nums)
        # 越靠前且含“第X节/章 ... 讨论与分析”正文章节标题的越优先
        bonus = 0
        if re.search(r"第[三四五六七八九十]+节[^\n]{0,20}(?:管理层讨论与分析|经营情况讨论与分析)", around[:500]):
            bonus = 15
        candidates.append((m.start(), a0, b0, digit_score + bonus))
    # 先按位置顺序遍历，但若前 2 个命中几乎无数字（目录残留），跳过它选后面的正文命中
    rich_hits = [c for c in candidates if c[3] >= 6] or candidates
    hits = []
    last_end = -1
    for _, a, b, _ in rich_hits:
        if a < last_end:
            continue
        hits.append(s[a:b])
        last_end = b
        if len(hits) >= 3:
            break
    if not hits:
        return s[:2600]
    sep = (chr(10) * 2) + "……" + (chr(10) * 2)
    out = head_part + (chr(10) * 2) + "（以下为管理层讨论与分析经营数据段落摘录）" + (chr(10) * 2) + sep.join(hits)
    return out[:max_chars]


def fetch_announcements(code: str, days: int = 180, max_docs: int = 4,
                        timeout: float = 12.0, use_cache: bool = True) -> list[dict]:
    """拉近 N 天公告并提取关键经营类公告正文（每条截 2600 字纯文本）。

    返回列表元素：
      {title, date, kind, score, text, tags:[...], url(仅运行时内部)}
    """
    code = str(code or "").strip()[:6]
    if not (len(code) == 6 and code.isdigit()):
        return []
    cf = _cache_file(code) if use_cache else None
    if cf and cf.exists():
        try:
            obj = json.loads(cf.read_text(encoding="utf-8"))
            if obj.get("v") == _ANN_CACHE_VER and time.time() - float(obj.get("_ts") or 0) < 12 * 3600:
                return list(obj.get("items") or [])
        except Exception:  # noqa: BLE001
            pass

    list_url = _ep_get("announcement_list_url")
    content_url = _ep_get("announcement_content_url")
    if not list_url:
        logger.info(f"[ann] {code} 未配置 announcement_list_url，跳过公告直连")
        return []

    s = make_session(timeout=timeout)
    try:
        r = s.get(str(list_url), params={
            "sr": -1, "page_size": 50, "page_index": 1, "ann_type": "A",
            "client_source": "web", "stock_list": code,
        }, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = ((r.json() or {}).get("data") or {}).get("list") or []
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[ann] {code} 公告列表请求失败 {type(e).__name__}")
        return []

    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    candidates = []
    risk_tags_all = set()
    for it in rows:
        title = str(it.get("title") or "").strip()
        date_s = str(it.get("notice_date") or "")[:10]
        if not title or (date_s and date_s < cutoff):
            continue
        art = str(it.get("art_code") or "").strip()
        rtags = [tag for kw, tag in _RISK_KW if kw in title]
        for t in rtags:
            if t in ("pledge", "sell_down", "inquiry"):
                risk_tags_all.add(t)
        score = 0
        kind = "other"
        for kw, sc in _HIGH_VALUE_KW:
            if kw in title and sc > score:
                score, kind = sc, kw
        # 定期报告摘要降权（优先抓正式全文以解析附注三表）
        if "摘要" in title and any(k in title for k in ("年度报告", "半年度报告", "季度报告")):
            score -= 12
        # 董事会/监事会决议里重复出现的“关于XX公告”降权
        if "董事会" in title and score < 90:
            score -= 30
        # 业务转型高信号公告（裁定 4）：单独标记 is_transition_signal，即使不在高价值经营词前列也保留供风控判断
        _is_trans_sig = any(k in title for k in _TRANSITION_DIRECT_KWS) or bool(re.search(r"收购|购买.{0,6}股权|增资参股", title))
        if score <= 0 and not _is_trans_sig:
            continue
        # 优先近期（同分按日期新者优先）
        age_days = (dt.date.today() - dt.date.fromisoformat(date_s)).days if date_s else 999
        rec_bonus = 25 if age_days <= 35 else (12 if age_days <= 90 else 0)
        candidates.append({"title": title, "date": date_s, "kind": kind or "业务转型提示",
                           "score": score + rec_bonus, "kind_base": score,
                           "art": art, "tags": rtags, "transition_signal": bool(_is_trans_sig)})

    # 同类简报（如月度销售简报）只取最近 2 篇，避免挤占调研/重大合同位置
    candidates.sort(key=lambda x: (x["score"], x["date"]), reverse=True)
    dedup_cands = []
    seen_kind: dict[str, int] = {}
    for c in candidates:
        n = seen_kind.get(c["kind"], 0)
        limit = 2 if c["kind"] in ("销售简报", "产销快报", "产销数据") else 1
        if n >= limit:
            continue
        seen_kind[c["kind"]] = n + 1
        dedup_cands.append(c)
    # 高信号转型公告单独保留最多 2 篇（附在常规经营公告之后，不挤占产销/调研名额）
    trans_cands = [c for c in candidates if c.get("transition_signal") and c not in dedup_cands[:max(max_docs * 2, 8)]]
    _to_fetch = list(dedup_cands[:max(max_docs * 2, 8)]) + trans_cands[:2]
    out: list[dict] = []
    _normal_cnt = 0
    for c in _to_fetch:
        if not c.get("transition_signal"):
            if _normal_cnt >= max_docs:
                continue
            _normal_cnt += 1
        text = ""
        _report_tables_info = None
        if content_url and c["art"] and not _BODY_CIRCUIT_OPEN["open"]:
            try:
                time.sleep(0.6)
                r2 = s.get(str(content_url), params={
                    "art_code": c["art"], "client_source": "web", "page_index": 1,
                }, timeout=timeout)
                if r2.status_code == 200:
                    d2 = (r2.json() or {}).get("data") or {}
                    raw_t = d2.get("notice_content") or ""
                    text = _clean_html_text(raw_t)
                    # 定期报告：接口按每页 5000 字分页（page_index=1 只有封面目录），按目录页码估算最多额外拉 2 个定向正文页
                    # 安全纪律：串行、间隔 >=1.5s，一旦遇 ConnectionError/连接重置立即熔断本次全部后续正文请求，绝不触发 WAF 封 IP
                    if c["kind"] in ("半年度报告", "年度报告") and len(text) > 3500:
                        _total_pages = int(d2.get("page_size") or 0)
                        if _total_pages and _total_pages > 8:
                            _target_pages = _estimate_mda_page_indices(text, _total_pages)
                            _extra_texts = []
                            for _pi in _target_pages[:2]:
                                if _BODY_CIRCUIT_OPEN["open"]:
                                    break
                                try:
                                    time.sleep(1.6)
                                    r3 = s.get(str(content_url), params={
                                        "art_code": c["art"], "client_source": "web", "page_index": _pi,
                                    }, timeout=timeout)
                                    if r3.status_code == 200:
                                        _pt = ((r3.json() or {}).get("data") or {}).get("notice_content") or ""
                                        _extra_texts.append(_clean_html_text(_pt))
                                except Exception as _pe:  # noqa: BLE001
                                    # 连接重置/超时：立刻熔断正文分页，避免触发风控封禁
                                    _BODY_CIRCUIT_OPEN["open"] = True
                                    logger.warning(f"[ann] {code} 正文分页请求被重置/失败（{_pe.__class__.__name__}），立即熔断本次正文抓取保护 IP")
                                    break
                            if _extra_texts:
                                _combined_extra = "\n\n".join(_extra_texts)
                                try:
                                    from ..report_tables import parse_report_tables
                                    _report_tables_info = parse_report_tables(_combined_extra)
                                except Exception:
                                    _report_tables_info = None
                                text = (_extract_mda_windows(_combined_extra, max_chars=4200) + "\n\n" + text[:600])[:6800]
                    elif any(k in c["kind"] for k in ("季度报告",)):
                        m_end = re.search(r"\n(?:[一二三四五六七八九十]+、)?(?:风险提示|备查文件)", text)
                        if m_end and m_end.start() > 200:
                            text = text[: m_end.start()]
                        text = text[:2600]
                    else:
                        m_end = re.search(r"\n(?:[一二三四五六七八九十]+、)?(?:风险提示|备查文件)", text)
                        if m_end and m_end.start() > 200:
                            text = text[: m_end.start()]
                        text = text[:2600]
            except ConnectionError:
                _BODY_CIRCUIT_OPEN["open"] = True
                logger.warning(f"[ann] {code} 正文接口 ConnectionError，熔断本次正文抓取（保留已抓内容，后续不拉正文页）")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[ann] {code} 正文获取失败 {type(e).__name__}")
        # 对经营数据公告也本地 0-LLM 解析产销量表
        if _report_tables_info is None and text and c["kind"] in ("经营数据", "产销快报", "产销数据", "销售简报", "主要经营数据"):
            try:
                from ..report_tables import parse_volume_price_table
                _vp_rows = parse_volume_price_table(text)
                if _vp_rows:
                    _report_tables_info = {"volume_price": _vp_rows}
            except Exception:
                pass
        # 跳过没有任何正文的（除非是很新的标题，供红队识别规划口径）
        if not text and len(out) >= max_docs:
            continue
        _deal_yi = _extract_deal_amount_yi(text) if c.get("transition_signal") else None
        _tags_out = list(c["tags"])
        if c.get("transition_signal"):
            _tags_out.append("transition_sig")
        if _report_tables_info:
            try:
                _vp_n = len(_report_tables_info.get("volume_price") or [])
                _sub_n = len(_report_tables_info.get("subsidiaries") or [])
                _rc_y = _report_tables_info.get("restricted_cash_yi")
                logger.info(f"[ann] {code} 定期报告三表直抽：产销量表 {_vp_n} 行 / 子公司 {_sub_n} 家 / 受限现金 {_rc_y}")
            except Exception:
                pass
        out.append({
            "title": c["title"][:80], "date": c["date"], "kind": c["kind"],
            "text": text, "tags": _tags_out, "transition_signal": bool(c.get("transition_signal")), "deal_amount_yi": _deal_yi,
            "report_tables": _report_tables_info,
            # url 仅供本地运行内部核对（不落公开报告）；域从配置接口地址推导，仓库不硬编码
            "url": (str(r.url).split("/api/")[0] + f"/notices/{c['art']}" if c["art"] and r is not None else ""),
        })

    if cf:
        try:
            cf.write_text(json.dumps({"_ts": time.time(), "v": _ANN_CACHE_VER, "items": out}, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if out:
        logger.info(f"[ann] {code} 公告直连命中 {len(out)} 篇: " + "、".join(x["title"][:18] for x in out))
    return out


_TRANSITION_DIRECT_KWS = (
    "控制权拟发生变更", "控股股东拟发生变更", "实际控制人变更", "主营业务变更", "战略转型",
    "筹划重大资产重组", "筹划发行股份购买资产", "签署股权收购意向", "重大资产出售", "资产剥离",
)


def _extract_deal_amount_yi(text: str):
    """从公告正文前 1500 字提取交易金额（亿元）：支持 亿元 / 万元 / 元 表述，取合理匹配到的最大交易标的金额。"""
    if not text:
        return None
    s = str(text)[:1500]
    cands = []
    for m in re.finditer(r"([-+]?\d[\d,]*(?:\.\d+)?)\s*(亿元|万元|亿|万)(?:元)?", s):
        ctx = s[max(0, m.start() - 12):m.end() + 8]
        if not any(k in ctx for k in ("交易", "金额", "价款", "对价", "作价", "出资", "增资", "收购", "购买", "估值", "投资", "受让", "转让")):
            continue
        val = float(m.group(1).replace(",", ""))
        unit = m.group(2)
        yi = val if unit in ("亿元", "亿") else (val / 10000.0 if unit in ("万元", "万") else val)
        if 0.001 <= yi <= 100000:
            cands.append(yi)
    return round(max(cands), 3) if cands else None


# 进程内正文分页熔断开关（防止单股或整批并发拉取触发公告接口 WAF 封 IP）
_BODY_CIRCUIT_OPEN = {"open": False}


def _estimate_mda_page_indices(toc_text: str, total_pages: int) -> list[int]:
    """根据目录中的“第X节 管理层讨论与分析 / 财务报表”页码估算对应的 5000 字分页 page_index（每 5000 字约对应 3~4 页 PDF）。"""
    s = str(toc_text or "")
    m_mda = re.search(r"第[三四五]节\s*[\u4e00-\u9fa5]*(?:管理层讨论与分析|经营情况讨论与分析)[^\d]{0,15}(\d{1,3})", s)
    m_fin = re.search(r"(?:财务报告|财务会计报告|财务报表)[^\d]{0,15}(\d{1,3})", s)
    pages = []
    if m_mda:
        pg = int(m_mda.group(1))
        # 目录页码是 PDF 页码，接口 page_index 是按 5000 字切片（PDF 页均约 1100~1500 字 → 5000字 ≈ 3.5 PDF页）
        est_idx = max(2, min(total_pages, int(pg / 3.4) + 1))
        pages.extend([max(2, est_idx - 1), est_idx])
    if m_fin and len(pages) < 2:
        pg_f = int(m_fin.group(1))
        est_fin = max(2, min(total_pages, int(pg_f / 3.4)))
        if est_fin not in pages:
            pages.append(est_fin)
    if not pages:
        pages = [4, 5]
    # 去重保序
    out = []
    for p in pages:
        if p not in out and p <= total_pages:
            out.append(p)
    return out[:2]
