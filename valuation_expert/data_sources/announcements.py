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

# 优先抓取的官方一手经营类公告（按重要性排序命中）
_HIGH_VALUE_KW = (
    ("销售简报", 100), ("产销快报", 100), ("产销数据", 100), ("销售情况", 96),
    ("经营数据", 95), ("月度经营", 95), ("投资者关系活动记录", 92), ("调研活动记录", 92),
    ("季度报告", 88), ("半年度报告", 84), ("年度报告", 80), ("业绩说明会", 78),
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
            if time.time() - float(obj.get("_ts") or 0) < 12 * 3600:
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
        # 董事会/监事会决议里重复出现的“关于XX公告”降权
        if "董事会" in title and score < 90:
            score -= 30
        if score <= 0:
            continue
        # 优先近期（同分按日期新者优先）
        age_days = (dt.date.today() - dt.date.fromisoformat(date_s)).days if date_s else 999
        rec_bonus = 25 if age_days <= 35 else (12 if age_days <= 90 else 0)
        candidates.append({"title": title, "date": date_s, "kind": kind,
                           "score": score + rec_bonus, "kind_base": score,
                           "art": art, "tags": rtags})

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
    out: list[dict] = []
    for c in dedup_cands[:max(max_docs * 2, 8)]:
        if len(out) >= max_docs:
            break
        text = ""
        if content_url and c["art"]:
            try:
                time.sleep(0.35)
                r2 = s.get(str(content_url), params={
                    "art_code": c["art"], "client_source": "web", "page_index": 1,
                }, timeout=timeout)
                if r2.status_code == 200:
                    raw_t = ((r2.json() or {}).get("data") or {}).get("notice_content") or ""
                    text = _clean_html_text(raw_t)
                    # 聚焦经营数据段落：截掉尾部“风险提示/指定媒体”等模板套话
                    m_end = re.search(r"\n(?:[一二三四五六七八九十]+、)?(?:风险提示|备查文件)", text)
                    if m_end and m_end.start() > 200:
                        text = text[: m_end.start()]
                    text = text[:2600]
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[ann] {code} 正文获取失败 {type(e).__name__}")
        # 跳过没有任何正文的（除非是很新的标题，供红队识别规划口径）
        if not text and len(out) >= max_docs:
            continue
        out.append({
            "title": c["title"][:80], "date": c["date"], "kind": c["kind"],
            "text": text, "tags": c["tags"],
            # url 仅供本地运行内部核对（不落公开报告）；域从配置接口地址推导，仓库不硬编码
            "url": (str(r.url).split("/api/")[0] + f"/notices/{c['art']}" if c["art"] and r is not None else ""),
        })

    if cf:
        try:
            cf.write_text(json.dumps({"_ts": time.time(), "items": out}, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if out:
        logger.info(f"[ann] {code} 公告直连命中 {len(out)} 篇: " + "、".join(x["title"][:18] for x in out))
    return out
