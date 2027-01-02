# -*- coding: utf-8 -*-
"""公告直连与定期报告六锚本地直抽。

隐私约束：
- 所有接口地址只从 endpoints（环境变量 GUZHI_ENDPOINTS_JSON / 本地 gitignore 的 config.local.yaml）读取，
  仓库内零硬编码域名/URL；
- 不在公开产物或缓存中保存公告 URL；PDF 只在内存解析、不落公开目录。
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
from .common import make_session

logger = logging.getLogger(__name__)
_ANN_CACHE_VER = 4  # v4(V4.2 签收微调 3): 180天常规 + 420天最新1份正式年报 + 六锚直抽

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
    t = t.replace("　", " ")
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
    r"门店变动|新开门店|RevPAR|平均房价|入住率|间夜|算力规模|出栏|主要产品产量|产销量|"
    r"前五名客户|前五大客户|主要销售客户|前五名供应商|主要供应商|在手订单|新签订单|新签合同|尚未履行的履约义务|"
    r"平均售价|销售均价|月度经营|主要经营数据|销售简报|产销快报)"
)
_TOC_LINE_RE = __import__("re").compile(r"(?:\.\.\.|…\s*…|第[一二三四五六七八九十]+节\s*[一-龥]{2,20}\s+\d{1,4}(?:\s|$))")


def _extract_mda_windows(text: str, max_chars: int = 4200) -> str:
    """定期报告 MD&A 经营数据锚点窗口抽取：优先含数字密度的段落，跳过目录。"""
    s = str(text or "")
    head_part = s[:900]
    candidates = []
    for m in _MDA_ANCHOR_RE.finditer(s, 2200):
        a0 = max(0, m.start() - 180)
        b0 = min(len(s), m.start() + 1050)
        around = s[a0:b0]
        line_s = max(0, s.rfind("\n", 0, m.start()) + 1)
        line_e = s.find("\n", m.end())
        line_e = len(s) if line_e < 0 else line_e
        cur_line = s[line_s:line_e]
        if _TOC_LINE_RE.search(cur_line) or cur_line.count("...") >= 1 or len(cur_line) < 24 and "第" in cur_line and "节" in cur_line:
            continue
        nums = [n for n in re.findall(r"\d[\d,]*\.?\d*", around) if not (1900 <= int(n.replace(",", "").split(".")[0] or 0) <= 2099 and len(n) == 4)]
        digit_score = len(nums)
        bonus = 0
        if re.search(r"第[三四五六七八九十]+节[^\n]{0,20}(?:管理层讨论与分析|经营情况讨论与分析)", around[:500]):
            bonus = 15
        candidates.append((m.start(), a0, b0, digit_score + bonus))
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


_TRANSITION_DIRECT_KWS = (
    "控制权拟发生变更", "控股股东拟发生变更", "实际控制人变更", "主营业务变更", "战略转型",
    "筹划重大资产重组", "筹划发行股份购买资产", "签署股权收购意向", "重大资产出售", "资产剥离",
)

# 进程内正文分页熔断开关（防止单股或整批并发拉取触发公告接口 WAF 封 IP）
_BODY_CIRCUIT_OPEN = {"open": False}


def _extract_deal_amount_yi(text: str):
    """从公告正文前 1500 字提取交易金额（亿元）：支持 亿元 / 万元 / 元 表述。"""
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


def _is_official_annual_title(title: str) -> bool:
    """是否为最新正式年度报告全文（排除半年度、摘要、英文、补充、提示、督导、说明会等）。"""
    t = str(title or "").strip()
    if "年度报告" not in t or "半年度" in t:
        return False
    _bad = ("摘要", "英文", "已取消", "补充", "提示", "进展", "持续督导", "说明会", "问询", "意见",
            "审计报告", "内部控制", "社会责任", "ESG", "预约", "工作方案", "募集资金", "法律", "保荐", "核查", "公告书")
    if any(k in t for k in _bad):
        return False
    core = t.split(":")[-1].strip() if ":" in t else t
    return bool(re.search(r"\d{4}\s*年年度报告(?:[（(](?:修订版?|更正版?|更新后?)[）)])?$", core) or core.endswith("年度报告"))


def _estimate_mda_page_indices(toc_text: str, total_pages: int) -> list[int]:
    """根据目录估算管理层讨论与分析对应分页索引（最多返回 3 个索引，间隔推算 3.4 页/片）。

    - est_mda_start = int(pg_mda / 3.4) + 1（第三节/第四节管理层讨论与分析起始页附近）；
    - est_mda_later = int((pg_mda + pg_next) * 0.65 / 3.4) + 1（本节中后段 65% 位置，覆盖产销量/产能/客户供应商表）；
    - 若 pg_mda 与 pg_next 均命中，取 [est_mda_start, est_mda_later - 1（或 est_mda_start+1）, est_mda_later] 最多 3 个去重索引；
      无 pg_next 时第三项回退财务报告页码估算 est_fin。
    """
    s = str(toc_text or "")
    total_pages = max(1, int(total_pages or 1))
    m_mda = re.search(r"第[一二三四五六七八九十]+节\s*[^\n\.]{0,24}?(?:管理层讨论与分析|经营情况讨论与分析)[^\d]{0,20}(\d{1,3})(?=\s|$|\n)", s, flags=re.M)
    m_next = re.search(r"第[一二三四五六七八九十]+节\s*[^\n\.]{0,24}?(?:公司治理|环境和社会|重要事项)[^\d]{0,20}(\d{1,3})(?=\s|$|\n)", s, flags=re.M)
    m_fin = re.search(r"(?:财务报告|财务会计报告|财务报表)[^\d]{0,15}(\d{1,3})", s)
    pages: list[int] = []
    if m_mda:
        pg_mda = int(m_mda.group(1))
        est_mda_start = max(2, min(total_pages, int(pg_mda / 3.4) + 1))
        if m_next and int(m_next.group(1)) > pg_mda:
            pg_next = int(m_next.group(1))
            est_mda_later = max(est_mda_start + 1, min(total_pages, int((pg_mda + pg_next) * 0.65 / 3.4) + 1))
            mid_idx = max(est_mda_start, est_mda_later - 1)
            pages = [est_mda_start, mid_idx, est_mda_later]
        elif m_fin:
            est_fin = max(2, min(total_pages, int(int(m_fin.group(1)) / 3.4)))
            pages = [est_mda_start, est_mda_start + 1, est_fin]
        else:
            pages = [est_mda_start, est_mda_start + 1, est_mda_start + 2]
    elif m_fin:
        est_fin = max(2, min(total_pages, int(int(m_fin.group(1)) / 3.4)))
        pages = [est_fin, min(total_pages, est_fin + 1)]
    if not pages:
        pages = [4, 5]
    out: list[int] = []
    for x in pages:
        x = max(1, min(total_pages, int(x)))
        if x not in out:
            out.append(x)
    return out[:3]


def _pdf_page_text_lines(page) -> str:
    """PDF 页面按行坐标聚行提取，避免表格单元格逐词竖排破坏产销量/客户表结构。"""
    try:
        words = page.get_text("words")
    except Exception:
        return str(page.get_text("text") or "")
    if not words:
        return str(page.get_text("text") or "")
    words = sorted(words, key=lambda w: (float(w[1]), float(w[0])))
    rows: list[list] = []
    for w in words:
        y = float(w[1])
        if rows and abs(rows[-1][0] - y) <= 2.8:
            rows[-1][1].append((float(w[0]), str(w[4])))
        else:
            rows.append([y, [(float(w[0]), str(w[4]))]])
    out_lines = []
    for _, cells in rows:
        cells.sort(key=lambda c: c[0])
        line_parts = []
        prev_end = None
        for x0, txt in cells:
            if prev_end is not None and x0 - prev_end > 4.0 and line_parts and not line_parts[-1].endswith(" "):
                line_parts.append(" ")
            line_parts.append(txt)
            prev_end = x0 + max(6.0, len(txt) * 5.5)
        out_lines.append("".join(line_parts))
    return "\n".join(out_lines)


def _extract_annual_pdf_sections(pdf_bytes: bytes, max_chars: int = 9500) -> tuple[str, dict, dict]:
    """从正式年报 PDF bytes 本地提取 MD&A 整章 + 受限资产页，返回 (可读正文text, report_tables, meta)。"""
    from ..report_tables import parse_report_tables, merge_report_tables
    meta: dict = {"pages_total": 0, "mda_pages": None, "pdf_ok": False}
    try:
        doc = None
        _use_fitz = False
        try:
            import fitz  # type: ignore
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            _use_fitz = True
        except ImportError:
            from pypdf import PdfReader
            import io as _io
            doc = PdfReader(_io.BytesIO(pdf_bytes))
        _n_total = len(doc) if _use_fitz else len(doc.pages)
        meta["pages_total"] = _n_total
        scan_n = min(_n_total, 150)
        def _ptxt(i):
            if _use_fitz:
                return _pdf_page_text_lines(doc[i])
            return (doc.pages[i].extract_text(extraction_mode="layout") or doc.pages[i].extract_text() or "")
        def _praw(i):
            if _use_fitz:
                return str(doc[i].get_text("text") or "")
            return str(doc.pages[i].extract_text() or "")
        texts = [_ptxt(i) for i in range(scan_n)]
        mda_start = mda_end = None
        for i in range(2, scan_n):
            t = texts[i]
            if t.count("....") >= 2 or t.count("…") >= 6:
                continue
            if mda_start is None and re.search(r"第[一二三四五六七八九十]+节\s*(?:管理层讨论与分析|经营情况讨论与分析)", t):
                mda_start = i
                continue
            if mda_start is not None and i > mda_start and re.search(r"第[一二三四五六七八九十]+节\s*(?:公司治理|环境和社会|重要事项)", t):
                mda_end = i
                break
        if mda_start is None:
            mda_start, mda_end = 2, min(_n_total, 65)
        else:
            mda_end = mda_end or min(_n_total, mda_start + 60)
        mda_text = "\n".join(texts[mda_start:min(mda_end, mda_start + 95)])
        rc_text = ""
        for i in range(scan_n, _n_total):
            raw_pt = _praw(i)
            if "所有权或使用权受到限制的资产" in raw_pt or ("受限" in raw_pt and "货币资金" in raw_pt):
                rc_text = _ptxt(i) + "\n" + _ptxt(min(_n_total - 1, i + 1))
                break
        meta["mda_pages"] = [mda_start + 1, mda_end]
        meta["pdf_ok"] = True
        head_text = "\n".join(texts[:3])[:1000]
        rt_mda = parse_report_tables(mda_text)
        rt_rc = parse_report_tables(rc_text) if rc_text else {}
        merged = merge_report_tables(rt_mda, rt_rc) if rt_rc else rt_mda
        merged["_full_mda_text"] = mda_text[:48000]
        anchor_quotes = []
        for k_rt in ("customer_supplier", "backlog_orders"):
            _d = merged.get(k_rt) if isinstance(merged.get(k_rt), dict) else {}
            _q = str(_d.get("verbatim_quote") or "").strip()
            if _q and _q not in anchor_quotes:
                anchor_quotes.append(_q)
        _cm = merged.get("capacity_monthly") if isinstance(merged.get("capacity_monthly"), dict) else {}
        _mb = _cm.get("monthly_brief") if isinstance(_cm.get("monthly_brief"), dict) else {}
        if str(_mb.get("verbatim_quote") or "").strip():
            anchor_quotes.append(str(_mb["verbatim_quote"]).strip())
        for x in (merged.get("volume_price") or [])[:8]:
            if isinstance(x, dict) and x.get("sales") is not None:
                anchor_quotes.append(
                    f"{x.get('item')} 生产量 {x.get('production')} {x.get('raw_unit')} 销售量 {x.get('sales')} {x.get('raw_unit')}"
                )
        mda_excerpt = _extract_mda_windows(mda_text, max_chars=5200)
        body_text = (head_text + "\n\n" + "\n".join(anchor_quotes) + "\n\n" + mda_excerpt)[:max_chars]
        return body_text, merged, meta
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ann] 年报 PDF 本地解析失败: {type(e).__name__}: {str(e)[:120]}")
        return "", {}, meta


def _cninfo_pdf_annual(code: str, timeout: float = 20.0) -> Optional[tuple[str, str, str, str, dict]]:
    """从公开法定披露平台（URL 仅从 endpoints 配置读取）拉最新正式年报 PDF 并本地解析全文。

    返回 (title, date_iso, art_id, body_text, report_tables)；未配置或失败返回 None。
    """
    top_url = _ep_get("cninfo_top_search_url")
    query_url = _ep_get("cninfo_query_url")
    static_base = _ep_get("cninfo_static_url")
    if not (query_url and static_base):
        return None
    try:
        s = make_session(timeout=timeout)
        s.headers.update({"X-Requested-With": "XMLHttpRequest"})
        org_id = ""
        if top_url:
            time.sleep(0.4)
            rt = s.post(str(top_url), data={"keyWord": code, "maxNum": 10}, timeout=timeout)
            for row in (rt.json() or []):
                if isinstance(row, dict) and str(row.get("code") or "") == code and row.get("orgId"):
                    org_id = str(row["orgId"])
                    break
        today = dt.date.today()
        se_date = f"{(today - dt.timedelta(days=430)).isoformat()}~{today.isoformat()}"
        col = "sse" if code.startswith("6") else "szse"
        plate = "sh" if col == "sse" else "sz"
        stock_param = f"{code},{org_id}" if org_id else ""
        time.sleep(0.4)
        r = s.post(str(query_url), data={
            "pageNum": 1, "pageSize": 30, "column": col, "tabName": "fulltext", "plate": plate,
            "stock": stock_param, "searchkey": "" if org_id else code,
            "secid": "", "category": "category_ndbg_szsh", "trade": "",
            "seDate": se_date, "sortName": "time", "sortType": "desc", "isHLtitle": "true",
        }, timeout=timeout)
        anns = (r.json() or {}).get("announcements") or []
        chosen = None
        for a in anns:
            t_clean = re.sub(r"<[^>]+>", "", str(a.get("announcementTitle") or ""))
            t_clean = re.sub(r"^[^:：]{1,12}[:：]", "", t_clean).strip()
            if _is_official_annual_title(t_clean) and a.get("adjunctUrl"):
                chosen = (t_clean, a.get("adjunctUrl"), a.get("announcementTime"))
                break
        if not chosen:
            return None
        title, adjunct_url, ts_ms = chosen
        try:
            date_iso = dt.datetime.fromtimestamp(int(ts_ms) / 1000, tz=dt.timezone.utc).date().isoformat() if ts_ms else ""
        except Exception:
            date_iso = (today - dt.timedelta(days=120)).isoformat()
        pdf_url = str(static_base).rstrip("/") + "/" + str(adjunct_url).lstrip("/")
        time.sleep(0.5)
        rp = s.get(pdf_url, timeout=max(timeout, 30.0))
        content = rp.content or b""
        if rp.status_code != 200 or len(content) < 20000 or not content.startswith(b"%PDF"):
            logger.info(f"[ann] {code} 年报 PDF 下载非有效文件（{len(content)}B），回退正文接口")
            return None
        body_text, rt, meta = _extract_annual_pdf_sections(content)
        if not meta.get("pdf_ok"):
            return None
        art_id = "pdf_" + str(adjunct_url).rsplit("/", 1)[-1].split(".")[0]
        return title, date_iso, art_id, body_text, rt
    except Exception as e:  # noqa: BLE001
        logger.info(f"[ann] {code} 年报 PDF 获取异常 {type(e).__name__}，回退正文接口")
        return None


def _cninfo_recent_index(code: str, days: int = 200, timeout: float = 15.0) -> tuple[list[dict], str]:
    """查询巨潮近 N 天公告元数据索引（标题、日期、PDF 相对路径），返回 (rows, org_id)；0 正文请求。"""
    top_url = _ep_get("cninfo_top_search_url")
    query_url = _ep_get("cninfo_query_url")
    static_base = _ep_get("cninfo_static_url")
    if not (query_url and static_base):
        return [], ""
    org_id = ""
    try:
        s = make_session(timeout=timeout)
        s.headers.update({"X-Requested-With": "XMLHttpRequest"})
        if top_url:
            time.sleep(0.3)
            rt = s.post(str(top_url), data={"keyWord": code, "maxNum": 10}, timeout=timeout)
            for row in (rt.json() or []):
                if isinstance(row, dict) and str(row.get("code") or "") == code and row.get("orgId"):
                    org_id = str(row["orgId"])
                    break
        today = dt.date.today()
        se_date = f"{(today - dt.timedelta(days=days)).isoformat()}~{today.isoformat()}"
        col = "sse" if code.startswith("6") else "szse"
        plate = "sh" if col == "sse" else "sz"
        rows: list[dict] = []
        if org_id:
            time.sleep(0.3)
            r = s.post(str(query_url), data={
                "pageNum": 1, "pageSize": 100, "column": col, "tabName": "fulltext", "plate": plate,
                "stock": f"{code},{org_id}", "searchkey": "", "secid": "", "category": "", "trade": "",
                "seDate": se_date, "sortName": "time", "sortType": "desc", "isHLtitle": "true",
            }, timeout=timeout)
            for a in (r.json() or {}).get("announcements") or []:
                t_clean = re.sub(r"<[^>]+>", "", str(a.get("announcementTitle") or ""))
                t_clean = re.sub(r"^[^:：]{1,12}[:：]", "", t_clean).strip()
                try:
                    d_iso = dt.datetime.fromtimestamp(int(a.get("announcementTime")) / 1000, tz=dt.timezone.utc).date().isoformat() if a.get("announcementTime") else ""
                except Exception:
                    d_iso = ""
                if t_clean and a.get("adjunctUrl"):
                    rows.append({"title": t_clean, "date": d_iso, "adjunctUrl": str(a.get("adjunctUrl"))})
        return rows, org_id
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[ann] {code} 巨潮索引查询失败 {type(e).__name__}")
        return [], ""


def _cninfo_pdf_text_for(code: str, adjunct_url: str, is_annual: bool = False, timeout: float = 25.0) -> tuple[str, dict]:
    """按相对路径下载单份 PDF 并本地提取文本（内存处理，不落盘）。返回 (text, report_tables_or_None)。"""
    static_base = _ep_get("cninfo_static_url")
    if not static_base or not adjunct_url:
        return "", {}
    try:
        pdf_url = str(static_base).rstrip("/") + "/" + str(adjunct_url).lstrip("/")
        time.sleep(0.35)
        s = make_session(timeout=max(timeout, 25.0))
        rp = s.get(pdf_url, timeout=max(timeout, 30.0))
        content = rp.content or b""
        if rp.status_code != 200 or len(content) < 5000 or not content.startswith(b"%PDF"):
            return "", {}
        if is_annual:
            body_text, rt, meta = _extract_annual_pdf_sections(content)
            return (body_text if meta.get("pdf_ok") else ""), rt
        from ..report_tables import parse_report_tables
        try:
            import fitz  # type: ignore
            doc = fitz.open(stream=content, filetype='pdf')
            txt = '\n'.join(doc[k].get_text('text') for k in range(min(len(doc), 12)))
        except ImportError:
            from pypdf import PdfReader
            import io as _io
            _rd = PdfReader(_io.BytesIO(content))
            txt = '\n'.join((_rd.pages[k].extract_text() or '') for k in range(min(len(_rd.pages), 12)))
        txt = re.sub(r"[ \t]+", " ", txt).strip()
        txt = txt[:3200]
        rt = parse_report_tables(txt) if txt else {}
        return txt, rt
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[ann] {code} PDF 单篇解析失败 {type(e).__name__}")
        return "", {}


def _pull_list_page(s, list_url: str, code: str, page_size: int, page_index: int, timeout: float) -> list[dict]:
    try:
        r = s.get(str(list_url), params={
            "sr": -1, "page_size": int(page_size), "page_index": int(page_index), "ann_type": "A",
            "client_source": "web", "stock_list": code,
        }, timeout=timeout)
        if r.status_code != 200:
            return []
        return ((r.json() or {}).get("data") or {}).get("list") or []
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[ann] {code} 公告列表请求失败 {type(e).__name__}")
        return []


def fetch_announcements(code: str, days: int = 180, max_docs: int = 4,
                        timeout: float = 12.0, use_cache: bool = True) -> list[dict]:
    """拉近 180 天常规公告 + 最新 1 份正式年报全文（420 天窗口）并做六锚本地直抽。

    防封纪律：
    - 常规公告只拉 page_index=1（截 2600 字）；
    - 正式年报优先走公开披露 PDF 全文本地解析（0 分页请求）；回退正文接口时最多额外拉 2 个相邻切片，
      串行间隔 >=1.6s，任何 ConnectionError/连接重置立即熔断本次全部后续正文请求保护 IP；
    - 缓存内不保存任何 URL。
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
    s = make_session(timeout=timeout)
    cn_rows, _cn_org = _cninfo_recent_index(code, days=max(200, int(days) + 20), timeout=max(timeout, 15.0))
    cn_by_title: dict[str, list[dict]] = {}
    for _cr in cn_rows:
        _t_core = _cr["title"].split(":")[-1].strip()
        cn_by_title.setdefault(_t_core, []).append(_cr)
    rows: list[dict] = []
    if list_url:
        rows = _pull_list_page(s, list_url, code, 50, 1, timeout)
        cutoff_180_tmp = (dt.date.today() - dt.timedelta(days=days)).isoformat()
        if rows and min(str(x.get("notice_date") or "")[:10] for x in rows) > cutoff_180_tmp:
            time.sleep(0.3)
            more = _pull_list_page(s, list_url, code, 100, 2, timeout)
            _seen_art = {str(x.get("art_code") or "") for x in rows}
            for it in more:
                if str(it.get("art_code") or "") not in _seen_art:
                    rows.append(it)
                    _seen_art.add(str(it.get("art_code") or ""))
    else:
        logger.info(f"[ann] {code} 未配置 announcement_list_url，尝试年报 PDF 直抽")

    cutoff_180 = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    cutoff_annual = (dt.date.today() - dt.timedelta(days=420)).isoformat()
    candidates: list[dict] = []
    for it in rows:
        title = str(it.get("title") or "").strip()
        date_s = str(it.get("notice_date") or "")[:10]
        if not title:
            continue
        is_annual_full = _is_official_annual_title(title)
        if is_annual_full:
            if date_s and date_s < cutoff_annual:
                continue
        elif date_s and date_s < cutoff_180:
            continue
        art = str(it.get("art_code") or "").strip()
        rtags = [tag for kw, tag in _RISK_KW if kw in title]
        score = 0
        kind = "other"
        for kw, sc in _HIGH_VALUE_KW:
            if kw in title and sc > score:
                score, kind = sc, kw
        if "摘要" in title and any(k in title for k in ("年度报告", "半年度报告", "季度报告")):
            score -= 12
        if "董事会" in title and score < 90:
            score -= 30
        _is_trans_sig = any(k in title for k in _TRANSITION_DIRECT_KWS) or bool(re.search(r"收购|购买.{0,6}股权|增资参股", title))
        if is_annual_full:
            score = max(score, 120)
            kind = "年度报告"
        if score <= 0 and not _is_trans_sig:
            continue
        age_days = (dt.date.today() - dt.date.fromisoformat(date_s)).days if date_s else 999
        rec_bonus = 25 if age_days <= 35 else (12 if age_days <= 90 else 0)
        candidates.append({"title": title, "date": date_s, "kind": kind, "score": score + rec_bonus,
                           "kind_base": score, "art": art, "tags": rtags,
                           "transition_signal": bool(_is_trans_sig), "is_annual_full": bool(is_annual_full)})

    # 补充巨潮索引中的高价值经营公告（若东财列表未列出），并为已有候选匹配巨潮 PDF 路径
    _exist_titles = {c["title"].split(":")[-1].strip()[:24] for c in candidates}
    for _cr in cn_rows:
        _tt = _cr["title"]
        _tc = _tt.split(":")[-1].strip()
        if _tc[:24] in _exist_titles:
            continue
        _ds = str(_cr.get("date") or "")
        if _ds and _ds < cutoff_180:
            continue
        if _is_official_annual_title(_tt):
            continue
        _sc = 0
        _kd = "other"
        for kw, sc in _HIGH_VALUE_KW:
            if kw in _tt and sc > _sc:
                _sc, _kd = sc, kw
        if "摘要" in _tt or "说明会" in _tt or "提示性公告" in _tt:
            continue
        _tr_sig = any(k in _tt for k in _TRANSITION_DIRECT_KWS) or bool(re.search(r"收购|购买.{0,6}股权|增资参股", _tt))
        if _sc <= 0 and not _tr_sig:
            continue
        _rtags = [tag for kw, tag in _RISK_KW if kw in _tt]
        candidates.append({"title": _tt, "date": _ds, "kind": _kd, "score": _sc + 5, "kind_base": _sc,
                           "art": "", "tags": _rtags, "transition_signal": bool(_tr_sig),
                           "is_annual_full": False, "_cn_adjunct": _cr["adjunctUrl"]})
    for c in candidates:
        if not c.get("_cn_adjunct"):
            _tc = c["title"].split(":")[-1].strip()
            _m_list = cn_by_title.get(_tc) or []
            _best = None
            for _itm in _m_list:
                if not c["date"] or not _itm.get("date"):
                    _best = _itm
                    break
                try:
                    if abs((dt.date.fromisoformat(_itm["date"]) - dt.date.fromisoformat(c["date"])).days) <= 5:
                        _best = _itm
                        break
                except Exception:
                    pass
            if _best:
                c["_cn_adjunct"] = _best["adjunctUrl"]

    # 若列表前两页仍未覆盖 420 天内最新年报，从公开披露 PDF 源直接定位最新 1 份正式年报
    annual_cands = sorted([c for c in candidates if c.get("is_annual_full")], key=lambda x: x["date"], reverse=True)
    if not annual_cands:
        for _cr in cn_rows:
            if _is_official_annual_title(_cr["title"]) and _cr.get("date") and _cr["date"] >= cutoff_annual:
                _tt_clean = re.sub(r"^[^:：]{1,12}[:：]", "", _cr["title"]).strip()
                annual_cands = [{"title": _tt_clean, "date": _cr["date"], "kind": "年度报告", "score": 120,
                                 "kind_base": 120, "art": "", "tags": [], "transition_signal": False,
                                 "is_annual_full": True, "_cn_adjunct": _cr["adjunctUrl"]}]
                break
    if annual_cands:
        annual_cands = annual_cands[:1]
    else:
        pdf_pre = _cninfo_pdf_annual(code, timeout=max(timeout, 18.0))
        if pdf_pre is not None:
            annual_cands = [{"title": pdf_pre[0], "date": pdf_pre[1], "kind": "年度报告", "score": 120,
                             "kind_base": 120, "art": pdf_pre[2], "tags": [],
                             "transition_signal": False, "is_annual_full": True, "_preloaded_pdf": pdf_pre}]

    normal_cands = [c for c in candidates if not c.get("is_annual_full")]
    normal_cands.sort(key=lambda x: (x["score"], x["date"]), reverse=True)
    dedup_cands = []
    seen_kind: dict[str, int] = {}
    for c in normal_cands:
        n = seen_kind.get(c["kind"], 0)
        limit = 2 if c["kind"] in ("销售简报", "产销快报", "产销数据") else 1
        if n >= limit:
            continue
        seen_kind[c["kind"]] = n + 1
        dedup_cands.append(c)
    trans_cands = [c for c in candidates if c.get("transition_signal") and not c.get("is_annual_full")
                   and c not in dedup_cands[:max(max_docs * 2, 8)]]
    _to_fetch = annual_cands + dedup_cands[:max(max_docs * 2, 8)] + trans_cands[:2]

    out: list[dict] = []
    _normal_cnt = 0
    for c in _to_fetch:
        is_ann_full = bool(c.get("is_annual_full"))
        if not is_ann_full and not c.get("transition_signal"):
            if _normal_cnt >= max_docs:
                continue
            _normal_cnt += 1

        text = ""
        _report_tables_info = None
        if not is_ann_full and c.get("_cn_adjunct"):
            _pt_txt, _pt_rt = _cninfo_pdf_text_for(code, c["_cn_adjunct"], is_annual=False, timeout=max(timeout, 20.0))
            if len(_pt_txt or "") >= 40:
                text = _pt_txt
                _report_tables_info = _pt_rt or None
        if is_ann_full:
            if c.get("_cn_adjunct"):
                _at, _art = _cninfo_pdf_text_for(code, c["_cn_adjunct"], is_annual=True, timeout=max(timeout, 25.0))
                pdf_res = (c["title"], c["date"], "", _at, _art) if _at else None
            else:
                pdf_res = c.get("_preloaded_pdf") or _cninfo_pdf_annual(code, timeout=max(timeout, 18.0))
            if pdf_res is not None:
                _t_pdf, _d_pdf, _art_pdf, _body_pdf, _rt_pdf = pdf_res
                if len(_body_pdf or "") >= 300:
                    text = _body_pdf
                    _report_tables_info = _rt_pdf
                    if _d_pdf:
                        c["date"] = _d_pdf

        if not text and content_url and c["art"] and not str(c["art"]).startswith("pdf_") and not _BODY_CIRCUIT_OPEN["open"]:
            try:
                time.sleep(1.2)
                r2 = s.get(str(content_url), params={
                    "art_code": c["art"], "client_source": "web", "page_index": 1,
                }, timeout=timeout)
                if r2.status_code == 200:
                    d2 = (r2.json() or {}).get("data") or {}
                    raw_t = d2.get("notice_content") or ""
                    text = _clean_html_text(raw_t)
                    if is_ann_full:
                        _total_pages = int(d2.get("page_size") or 0)
                        if _total_pages > 8 and raw_t:
                            _tp_list = [p for p in _estimate_mda_page_indices(text, _total_pages) if p >= 2]
                            # 实盘防封：取与首个估算页相邻的连续最多 2 个切片（包含 _tp_list 中位页相邻段）
                            if _tp_list:
                                _anchor_pi = _tp_list[min(1, len(_tp_list) - 1)]
                                _adj_pis = sorted({max(2, _anchor_pi - 1), _anchor_pi})
                            else:
                                _adj_pis = [2, 3]
                            _raw_parts = [raw_t]
                            _extra_cnt = 0
                            for _pi in _adj_pis:
                                if _extra_cnt >= 2 or _BODY_CIRCUIT_OPEN["open"]:
                                    break
                                try:
                                    time.sleep(1.6)
                                    r3 = s.get(str(content_url), params={
                                        "art_code": c["art"], "client_source": "web", "page_index": _pi,
                                    }, timeout=timeout)
                                    if r3.status_code == 200:
                                        _raw_p = ((r3.json() or {}).get("data") or {}).get("notice_content") or ""
                                        _raw_parts.append(_raw_p)
                                        _extra_cnt += 1
                                except ConnectionError:
                                    _BODY_CIRCUIT_OPEN["open"] = True
                                    logger.warning(f"[ann] {code} 年报分页 ConnectionError，立即熔断全部后续正文请求保护 IP")
                                    break
                                except Exception as _pe:  # noqa: BLE001
                                    _BODY_CIRCUIT_OPEN["open"] = True
                                    logger.warning(f"[ann] {code} 年报分页失败（{type(_pe).__name__}），立即熔断本次正文抓取保护 IP")
                                    break
                            if _extra_cnt > 0:
                                _combined_clean = _clean_html_text("".join(_raw_parts))
                                try:
                                    from ..report_tables import parse_report_tables
                                    _report_tables_info = parse_report_tables(_combined_clean)
                                except Exception:
                                    _report_tables_info = None
                                _win_txt = _extract_mda_windows(_combined_clean, max_chars=5200)
                                _extra_q = ""
                                if _report_tables_info:
                                    _extra_q = "\n".join(
                                        str((_report_tables_info.get(k) or {}).get("verbatim_quote") or "")
                                        for k in ("customer_supplier", "backlog_orders")
                                        if isinstance(_report_tables_info.get(k), dict)
                                    )
                                text = (text[:600] + "\n\n" + _extra_q + "\n\n" + _win_txt)[:7800]
                    if text:
                        m_end = re.search(r"\n(?:[一二三四五六七八九十]+、)?(?:风险提示|备查文件)", text)
                        if m_end and m_end.start() > 200 and not is_ann_full:
                            text = text[: m_end.start()]
                        if not is_ann_full:
                            text = text[:2600]
            except ConnectionError:
                _BODY_CIRCUIT_OPEN["open"] = True
                logger.warning(f"[ann] {code} 正文接口 ConnectionError，熔断本次正文抓取（保留已抓内容，后续不拉正文页）")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[ann] {code} 正文获取失败 {type(e).__name__}")

        if text:
            try:
                from ..report_tables import parse_report_tables, merge_report_tables
                _rt_text = parse_report_tables(text)
                _report_tables_info = merge_report_tables(_report_tables_info, _rt_text) if _report_tables_info else _rt_text
            except Exception:
                pass
        if not text and len(out) >= max_docs and not is_ann_full:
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
                _cust = _report_tables_info.get("customer_supplier") or {}
                _ord = _report_tables_info.get("backlog_orders") or {}
                _capm = _report_tables_info.get("capacity_monthly") or {}
                logger.info(f"[ann] {code} 定期报告三表直抽：产销量表 {_vp_n} 行 / 子公司 {_sub_n} 家 / 受限现金 {_rc_y}"
                            f" / 客户集中 {_cust.get('top5_customer_pct')}% / 在手订单 {_ord.get('backlog_yi')}亿"
                            f" / 产能利用率 {_capm.get('capacity_utilization_pct')}% ({c['title'][:24]})")
            except Exception:
                pass
        out.append({
            "title": c["title"][:80], "date": c["date"], "kind": c["kind"],
            "text": text, "tags": _tags_out, "transition_signal": bool(c.get("transition_signal")),
            "deal_amount_yi": _deal_yi, "report_tables": _report_tables_info,
        })

    if cf:
        try:
            cf.write_text(json.dumps({"_ts": time.time(), "v": _ANN_CACHE_VER, "items": out}, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if out:
        logger.info(f"[ann] {code} 公告直连命中 {len(out)} 篇: " + "、".join(x["title"][:18] for x in out))
    return out
