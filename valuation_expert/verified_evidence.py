# -*- coding: utf-8 -*-
"""V4 Stage 2：多源取证 + 原句硬核验（升级 dynamic_evidence 的新入口）。

与旧 `collect_dynamic_evidence`（变量驱动、最多 4 个、短行协议）并存；本模块只服务 V4 feature_first：
1) 先对 InvestigationPlan.evidence_hunt_list 做本地公告/定期报告三表/MD&A 直提（0 LLM）；
2) 本地未命中项合并成**一次**定向联网 research 请求（要求严格 JSON 数组）；
3) 每条返回固定字段：q_id/fact_summary/numeric_value/numeric_low/numeric_high/unit/period/
   source_type/verbatim_quote/quote_verified/structural_fact；
4) 原句硬核验：带数字条目必须能在 verbatim_quote 中匹配（独立数字 token，防年份子串/脑补）；
   不通过强制 unverified_text 并只作 unverified_text 叙事参考；结构性事实（参股比例、投产时点、
   框架协议占比等）原样保留传给 Stage 3；
5) 缓存沿用 output/cache/search_dyn，严格单次 research，不重复等待联网。
"""
from __future__ import annotations

import copy
import dataclasses
import json
import logging
import re
import time
from typing import Any, Optional

from .evidence import _detect_text_corruption
from .text_sanitize import sanitize_public_text

logger = logging.getLogger(__name__)

VERIFIED_SCHEMA_VERSION = 8

_ALLOWED_SOURCE_TYPES = {
    "exchange_filing", "company_ir", "fact_base", "industry_data",
    "competitor_proxy", "unverified_plan", "assumption", "not_found", "unverified_text",
}
_STRUCTURAL_HINTS = (
    "持股", "参股", "股权", "收购", "剥离", "出售", "转让", "投产", "在建", "扩产",
    "框架协议", "协议", "中标", "订单", "项目", "产能", "新业务", "转型", "设立",
    "终止", "减持", "增持", "分红", "回购", "并表", "出表", "少数股东",
)

VERIFIED_SYSTEM = (
    "你是 A 股公开信息取证助手。只根据公开公告/定期报告/权威媒体原文提取事实，绝不编造。"
    "只输出一个合法 JSON 数组，不要 Markdown 代码块，不要任何解释性前后缀。"
)

VERIFIED_SPEC = """## 输出 JSON 数组（每个 q_id 一条，字段名严格按此）
[
  {
    "q_id": "q1",
    "fact_summary": "一句话中文事实摘要",
    "numeric_value": 数值或 null,
    "numeric_low": 数值或 null,
    "numeric_high": 数值或 null,
    "unit": "单位（如 万吨、亿元、元/吨、%）",
    "period": "期间（如 2026H1、2026年9月）",
    "source_type": "exchange_filing | company_ir | industry_data | competitor_proxy | unverified_plan | not_found",
    "verbatim_quote": "必须原样摘录包含上述数字的原文短句（不改写数字）；若纯结构事实则摘录原句",
    "structural_fact": "纯结构性事实（参股比例/投产时点/框架协议占比/剥离等），没有则空字符串"
  }
]
硬规则：
1) 带数字的条目，verbatim_quote 必须逐字包含该数字（可含千分位/区间/百分比）；
2) 找不到可靠原文就把 numeric_value 设为 null，source_type 写 not_found，不要猜数；
3) 纯结构性事实（无数字）也要把原句放进 verbatim_quote 并把事实摘要写进 structural_fact；
4) 不要输出 URL、HTML 标签、代码块或分析报告；
5) priority=critical 的每一项都必须单独输出一条记录，不得跳过、合并或省略；只有确实找不到公开原文时才写 numeric_value=null 且 source_type=not_found。"""


def _f(v) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            x = float(v)
            if x != x or abs(x) == float("inf"):
                return None
            return x
        except Exception:  # noqa: BLE001
            return None
    s = str(v).replace(",", "").replace("，", "").replace("−", "-").strip()
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:  # noqa: BLE001
        return None


def _stop_terms():
    return (
        "最新", "当前", "目前", "公司", "核心", "业务", "主要", "具体", "相关", "关于",
        "年度", "季度", "期间", "情况", "数据", "数量", "指标", "多少", "是否", "以及",
        "或者", "其中", "最新一期", "经营数据", "需要", "核实", "分产品", "分部", "口径",
    )


def _keywords_for_item(item: dict) -> list[str]:
    raw = " ".join(str(item.get(k) or "") for k in ("target_fact", "search_query"))
    for w in _stop_terms():
        raw = raw.replace(w, " ")
    raw = re.sub(r"[^\w\u4e00-\u9fff]+", " ", raw)
    terms: list[str] = []
    for tok in raw.split():
        tok = tok.strip()
        if len(tok) < 2 or tok.isdigit():
            continue
        if tok not in terms:
            terms.append(tok[:18])
        # 为长中文片段补尾部 2~4 字词元与中间核心锚词，提高“前五名客户/销量/毛利率”命中率
        if len(tok) > 4 and re.search(r"[\u4e00-\u9fff]", tok):
            for n in (2, 3, 4):
                tail = tok[-n:]
                if len(tail) >= 2 and tail not in terms:
                    terms.append(tail)
    # 领域锚名词子串补切（覆盖前缀带年份/修饰语时无法直接子串匹配的问题）
    _ANCHOR_NOUNS = (
        "前五名客户", "前五大客户", "前五客户", "前5大客户", "前5名客户",
        "前五名供应商", "前五大供应商", "前5大供应商", "客户集中", "供应商集中",
        "在手订单", "新签订单", "新签合同", "合同额", "中标金额", "中标",
        "产能利用率", "设计产能", "在建产能", "产量", "销量", "销售量", "生产量", "库存量",
        "受限货币资金", "受限资金", "使用受限", "净利润", "归母净利润", "扣非净利润",
        "毛利率", "净资产收益率", "ROE", "资产负债率", "不良贷款率", "不良率", "拨备覆盖率",
        "账龄", "回款率", "产能", "订单", "客户", "供应商",
    )
    compact_raw = re.sub(r"\s+", "", raw)
    for noun in _ANCHOR_NOUNS:
        if noun in compact_raw and noun not in terms:
            terms.insert(0, noun)
    # 排序：长且具体的锚名词优先，去掉过于泛化且易产生误命的孤立 2 字泛词（当已有更具体锚词时）
    specific = [t for t in terms if t in _ANCHOR_NOUNS and len(t) >= 4]
    if specific:
        terms = [t for t in terms if t not in ("占比", "比例", "金额", "销售", "营业", "净利")]
    terms = sorted(set(terms), key=lambda t: (0 if t in _ANCHOR_NOUNS else 1, -len(t), t))
    return terms[:16]


def _infer_unit_hint(hint: str) -> str:
    s = str(hint or "")
    # 复合提示（如“万头、元/公斤、亿元、%”）必须按首个单位解析，不能因末尾含 % 就误判为百分比
    m = re.findall(
        r"(万元/P/年|万元/P|元/P/年|元/P|元/公斤|元/kg|元/头|元/吨|元/Wh|元/kWh|元/辆|万元/辆|"
        r"万元/头|元/台|万元/台|元/套|万元/套|元/箱|元/TEU|元/间夜|元/店|万元/店|元/平方米|"
        r"万亿千瓦时|亿千瓦时|万千瓦时|千瓦时|万千瓦|万平方米|万TEU|万辆|万台|万套|万吨|万头|万P|千P|万间|万店|万颗|万条|万箱|亿件|亿只|亿颗|"
        r"GWh|MWh|GW|亿元|万元|亿|万|P|辆|台|套|箱|吨|倍|元|%|间夜|间|店|家|颗|个)", s)
    if m:
        return m[0]
    return "%" if "%" in s else ""


def _source_texts(raw_data: dict) -> list[dict]:
    """本地可核验原文来源：公告正文 + 定期报告三表/MD&A 直抽（0 新 HTTP）。"""
    out = []
    for a in (raw_data.get("announcements") or []):
        if not isinstance(a, dict):
            continue
        text = str(a.get("text") or "").strip()
        if not text:
            continue
        kind = str(a.get("kind") or "")
        title = str(a.get("title") or "")
        st = "exchange_filing" if any(k in kind + title for k in ("简报", "快报", "经营数据", "年度报告", "半年度报告", "季度报告", "公告")) else "company_ir"
        if any(k in title for k in ("简报", "快报", "经营数据")):
            st = "exchange_filing"
        out.append({"source_type": st, "date": str(a.get("date") or ""), "title": title, "text": text})

    rt = raw_data.get("_report_tables") if isinstance(raw_data.get("_report_tables"), dict) else {}
    if rt:
        lines = []
        for x in (rt.get("volume_price") or [])[:12]:
            if not isinstance(x, dict):
                continue
            uu = str(x.get("raw_unit") or "")
            lines.append(
                f"{x.get('item') or ''} 产量 {x.get('production')}{uu} 销量 {x.get('sales')}{uu} "
                f"库存 {x.get('inventory')}{uu} 销量同比 {x.get('sales_yoy_pct')}%"
            )
        for s in (rt.get("subsidiaries") or [])[:12]:
            if not isinstance(s, dict):
                continue
            _hp, _rv, _np = s.get("holding_pct"), s.get("revenue_yi"), s.get("net_profit_yi")
            def _yr_like(x):
                try:
                    xx = float(x)
                    return 1990 <= xx <= 2035 and xx == int(xx)
                except Exception:  # noqa: BLE001
                    return False
            if _yr_like(_rv) and _yr_like(_np) and _hp is None:
                continue
            lines.append(
                f"{s.get('name') or ''} 持股 {_hp if _hp is not None else '未披露'}% "
                f"营业收入 {_rv if _rv is not None else '未披露'}亿元 净利润 {_np if _np is not None else '未披露'}亿元"
            )
        if rt.get("loss_drag_parent_yi") is not None:
            lines.append(f"亏损子公司权益拖累合计 {rt.get('loss_drag_parent_yi')} 亿元")
        if rt.get("restricted_cash_yi") is not None:
            lines.append(f"受限货币资金金额为 {rt.get('restricted_cash_yi')} 亿元")
        if rt.get("inventory_pileup_items"):
            lines.append("库存压货：" + "、".join(str(x) for x in rt.get("inventory_pileup_items")[:8]))
        if rt.get("mda_text"):
            lines.append(str(rt.get("mda_text"))[:1600])
        # V4.2 六锚直抽转为可原句检索文本
        _cs = rt.get("customer_supplier") if isinstance(rt.get("customer_supplier"), dict) else {}
        if _cs:
            _bits = []
            if _cs.get("top5_customer_pct") is not None:
                lines.append(f"前五名客户合计销售额占年度销售总额比例 {_cs.get('top5_customer_pct')}%")
            if _cs.get("top1_customer_pct") is not None:
                lines.append(f"第一大客户销售额占年度销售总额比例 {_cs.get('top1_customer_pct')}%")
            if _cs.get("top5_supplier_pct") is not None:
                lines.append(f"前五名供应商合计采购额占年度采购总额比例 {_cs.get('top5_supplier_pct')}%")
        _bo = rt.get("backlog_orders") if isinstance(rt.get("backlog_orders"), dict) else {}
        if _bo:
            _bits = []
            if _bo.get("backlog_yi") is not None:
                _bits.append(f"在手订单金额 {_bo.get('backlog_yi')} 亿元")
            if _bo.get("new_orders_yi") is not None:
                _bits.append(f"新签订单金额 {_bo.get('new_orders_yi')} 亿元")
            if _bo.get("delivery_cycle_hint"):
                _bits.append(str(_bo.get("delivery_cycle_hint")))
            if _bits:
                lines.append("在手与新签订单：" + "，".join(_bits) + ("（" + str(_bo.get("verbatim_quote") or "")[:120] + "）" if _bo.get("verbatim_quote") else ""))
        _cm = rt.get("capacity_monthly") if isinstance(rt.get("capacity_monthly"), dict) else {}
        if _cm:
            _bits = []
            if _cm.get("design_capacity") is not None:
                _bits.append(f"设计产能 {_cm.get('design_capacity')}{_cm.get('design_capacity_unit') or ''}")
            if _cm.get("capacity_utilization_pct") is not None:
                _bits.append(f"产能利用率 {_cm.get('capacity_utilization_pct')}%")
            if _cm.get("under_construction_capacity") is not None:
                _bits.append(f"在建产能 {_cm.get('under_construction_capacity')}{_cm.get('under_construction_unit') or ''}")
            if _bits:
                lines.append("产能情况：" + "，".join(_bits))
            _mb = _cm.get("monthly_brief") if isinstance(_cm.get("monthly_brief"), dict) else {}
            if _mb:
                _mbits = []
                if _mb.get("volume") is not None:
                    _mbits.append(f"销量 {_mb.get('volume')}{_mb.get('volume_unit') or ''}")
                if _mb.get("avg_price") is not None:
                    _mbits.append(f"销售均价 {_mb.get('avg_price')}{_mb.get('price_unit') or ''}")
                if _mb.get("cumulative_volume") is not None:
                    _mbits.append(f"累计销量 {_mb.get('cumulative_volume')}{_mb.get('cumulative_volume_unit') or ''}")
                lines.append(f"月度经营简报（{_mb.get('period') or ''}）：" + "，".join(_mbits) + ("（" + str(_mb.get("verbatim_quote") or "")[:120] + "）" if _mb.get("verbatim_quote") else ""))
        text = "。".join(x for x in lines if x.strip())
        if text:
            out.append({"source_type": "exchange_filing", "date": "", "title": "定期报告/公告表格直抽", "text": text})
    # 已解析的单个公告 report_tables 六锚也作为本地原文来源（月度简报/中标/年报章节）
    for a in (raw_data.get("announcements") or []):
        if not isinstance(a, dict):
            continue
        rt = a.get("report_tables") if isinstance(a.get("report_tables"), dict) else None
        if not rt:
            continue
        _lines = []
        _cs = rt.get("customer_supplier") if isinstance(rt.get("customer_supplier"), dict) else {}
        if _cs.get("top5_customer_pct") is not None:
            _lines.append(f"前五名客户销售额占年度销售总额 {_cs.get('top5_customer_pct')}%：" + str(_cs.get("verbatim_quote") or ""))
        _bo = rt.get("backlog_orders") if isinstance(rt.get("backlog_orders"), dict) else {}
        if _bo.get("backlog_yi") is not None or _bo.get("new_orders_yi") is not None:
            _lines.append(f"在手订单 {_bo.get('backlog_yi')} 亿元 新签订单 {_bo.get('new_orders_yi')} 亿元：" + str(_bo.get("verbatim_quote") or ""))
        _cm = rt.get("capacity_monthly") if isinstance(rt.get("capacity_monthly"), dict) else {}
        _mb = _cm.get("monthly_brief") if isinstance(_cm.get("monthly_brief"), dict) else {}
        if _mb.get("volume") is not None or _mb.get("avg_price") is not None:
            _lines.append(f"月度经营简报（{_mb.get('period') or ''}）：销量 {_mb.get('volume')}{_mb.get('volume_unit') or ''} "
                          f"销售均价 {_mb.get('avg_price')}{_mb.get('price_unit') or ''}：" + str(_mb.get("verbatim_quote") or ""))
        if _lines:
            out.append({"source_type": "exchange_filing", "date": str(a.get("date") or ""),
                        "title": str(a.get("title") or "公告六锚直抽")[:60], "text": "。".join(_lines)[:1600]})
    return out


def _structured_anchor_extract(item: dict, raw_data: dict) -> Optional[dict]:
    """六锚结构化直提：对集中/订单/产销/产能/受限类取证目标，优先取已解析的表格原句与数值，避免泛词误命中。"""
    from .dynamic_evidence import _quote_has_number
    target = str(item.get("target_fact") or "") + " " + str(item.get("search_query") or "")
    qid = str(item.get("q_id") or "")
    hint_u = _infer_unit_hint(item.get("expected_unit_hint") or "")

    # 汇总候选 report_tables（带公告标题与日期）
    rts: list[tuple[dict, str, str, str]] = []
    rt_root = raw_data.get("_report_tables") if isinstance(raw_data.get("_report_tables"), dict) else {}
    _root_full_mda = ""
    for a in (raw_data.get("announcements") or []):
        if isinstance(a, dict) and isinstance(a.get("report_tables"), dict):
            _rt_a = a["report_tables"]
            _fm = str(_rt_a.get("_full_mda_text") or "")
            if _fm and not _root_full_mda:
                _root_full_mda = _fm
            rts.append((_rt_a, str(a.get("title") or "定期报告"), str(a.get("date") or "")[:7], _fm))
    if rt_root:
        rts.append((rt_root, "定期报告表格汇总直抽", "", str(rt_root.get("_full_mda_text") or _root_full_mda or "")))

    def _mk(val, unit, quote, period, title, summary=None):
        if val is None or not quote:
            return None
        # 优先用原句；若原句中数字书写格式不同（如 82.7 vs 82.70 无问题，千分位无问题）则严格校验
        ok = bool(_quote_has_number(quote, float(val)))
        if not ok:
            return None
        return {
            "q_id": qid, "target_fact": str(item.get("target_fact") or "")[:60],
            "fact_summary": (summary or f"{item.get('target_fact')}：{val}{unit}")[:200],
            "numeric_value": float(val), "numeric_low": None, "numeric_high": None,
            "unit": unit or hint_u, "period": period,
            "source_type": "exchange_filing",
            "verbatim_quote": sanitize_public_text(quote, 160),
            "quote_verified": True, "structural_fact": "",
            "is_structural": False,
            "source_label": sanitize_public_text(f"{title}（六锚直抽）", 60),
            "unverified_text": "", "origin_tier": "local_structured_anchor",
        }

    # 1) 客户 / 供应商集中度
    if any(w in target for w in ("前五", "前5")) and "客户" in target:
        for rt, title, period, _fm_text in rts:
            cs = rt.get("customer_supplier") if isinstance(rt.get("customer_supplier"), dict) else {}
            v = _f(cs.get("top5_customer_pct"))
            q = str(cs.get("verbatim_quote") or "")
            r = _mk(v, "%", q, period, title) if (v is not None and q and "%" in q) else None
            if r:
                return r
    if "供应商" in target and (any(w in target for w in ("前五", "前5", "采购")) or "集中" in target):
        for rt, title, period, _fm_text in rts:
            cs = rt.get("customer_supplier") if isinstance(rt.get("customer_supplier"), dict) else {}
            v = _f(cs.get("top5_supplier_pct"))
            q = str(cs.get("verbatim_quote") or "")
            if v is not None:
                # 若 verbatim_quote 是客户那句，重新从公告 text 中定位供应商原句
                q_use = q if ("供应商" in q and str(v) in q.replace(".00", "")) else ""
                if not q_use:
                    for a in (raw_data.get("announcements") or []):
                        txt = str(a.get("text") or "") if isinstance(a, dict) else ""
                        m = re.search(r"前五名供应商[^\n。]{0,90}%", txt)
                        if m and _quote_has_number(m.group(0), v):
                            q_use = m.group(0)
                            break
                r = _mk(v, "%", q_use or q, period, title)
                if r:
                    return r
    # 2) 在手订单 / 新签订单 / 中标金额
    if any(w in target for w in ("在手订单", "在手合同", "履约义务")):
        for rt, title, period, _fm_text in rts:
            bo = rt.get("backlog_orders") if isinstance(rt.get("backlog_orders"), dict) else {}
            r = _mk(_f(bo.get("backlog_yi")), "亿元", str(bo.get("verbatim_quote") or ""), period, title)
            if r:
                return r
    if any(w in target for w in ("新签订单", "新签合同", "新签合同额", "新增订单", "中标金额", "订单金额")):
        for rt, title, period, _fm_text in rts:
            bo = rt.get("backlog_orders") if isinstance(rt.get("backlog_orders"), dict) else {}
            q = str(bo.get("verbatim_quote") or "")
            # 新签类原句不能含“美元”等非人民币单位
            if q and ("美元" in q or "港元" in q):
                q = ""
            r = _mk(_f(bo.get("new_orders_yi")), "亿元", q, period, title) if q else None
            if r:
                return r
        # 回退到公告正文中精确搜索“新签合同额/中标金额 ... 亿元/万元”人民币句
        for a in (raw_data.get("announcements") or []):
            if not isinstance(a, dict):
                continue
            if not any(w in str(a.get("kind") or "") + str(a.get("title") or "") for w in ("经营数据", "中标", "重大合同", "销售简报", "年度报告")):
                continue
            txt = str(a.get("text") or "")
            for m in re.finditer(r"(?:新签合同额|新签订单(?:金额)?|中标金额|合计中标)[^。；\n]{0,30}?([0-9][0-9,.]*)\s*(亿元|万元)", txt):
                _val = _f(m.group(1).replace(",", ""))
                if _val is None:
                    continue
                _yi = _val if m.group(2) == "亿元" else round(_val / 10000.0, 4)
                r = _mk(_yi, "亿元", m.group(0), str(a.get("date") or "")[:7], str(a.get("title") or "经营公告"))
                if r:
                    return r
    # 3) 产销量（优先明确带物理产量/销量标签的表格行或原文，拒绝把股本万股当销量）
    if any(w in target for w in ("产销量", "销量", "生产量", "产量")) and not ("净" in target and "利润" in target):
        for rt, title, period, _fm_text in rts:
            vp = rt.get("volume_price") or []
            if not vp or not isinstance(vp[0], dict):
                continue
            # 取第一主产品行，优先从公告 text 中找该行对应原文行
            row = vp[0]
            sales_v = _f(row.get("sales"))
            uu = str(row.get("raw_unit") or hint_u)
            # 若 hint 是明确物理单位（如万吨/万头/万千瓦时）则过滤匹配单位行
            if hint_u and hint_u not in ("亿元", "万元", "%"):
                cand_rows = [x for x in vp if isinstance(x, dict) and hint_u in str(x.get("raw_unit") or "")]
                if cand_rows:
                    row = cand_rows[0]
                    sales_v = _f(row.get("sales"))
                    uu = str(row.get("raw_unit") or hint_u)
            if sales_v is None:
                continue
            # 从公告 text 中找含 item 或“销量”的原句行，找不到则不硬造原文（跳过，交给联网/通用源）
            for a in (raw_data.get("announcements") or []):
                if not isinstance(a, dict):
                    continue
                txt = str(a.get("text") or "")
                item_kw = str(row.get("item") or "")[:4]
                for line in txt.splitlines():
                    if sales_v is not None and str(row.get("sales")) in line.replace(",", "") and ("销量" in line or item_kw in line):
                        q = line.strip()
                        if _quote_has_number(q, sales_v) and "股本" not in q and "派发现金" not in q:
                            return _mk(sales_v, uu, q, str(a.get("date") or "")[:7], str(a.get("title") or ""), f"{row.get('item')} 销售量 {sales_v}{uu}")
    # 4) 产能利用率
    if "产能利用率" in target:
        for rt, title, period, _fm_text in rts:
            cm = rt.get("capacity_monthly") if isinstance(rt.get("capacity_monthly"), dict) else {}
            v = _f(cm.get("capacity_utilization_pct"))
            q = str(cm.get("verbatim_quote") or "")
            r = _mk(v, "%", q, period, title) if (v is not None and "%" in q) else None
            if r:
                return r
    # 5) 受限货币资金
    if "受限" in target and "资金" in target:
        for rt, title, period, _fm_text in rts:
            v = _f(rt.get("restricted_cash_yi"))
            if v is not None:
                for a in (raw_data.get("announcements") or []):
                    if not isinstance(a, dict):
                        continue
                    txt = str(a.get("text") or "")
                    m = re.search(r"货币资金[^\n]{0,60}(?:受限|保证金)[^\n]{0,40}", txt)
                    if m and _quote_has_number(m.group(0), v):
                        return _mk(v, "亿元", m.group(0), str(a.get("date") or "")[:7], str(a.get("title") or ""))
                return None  # 无原文原句匹配则不伪造核验通过
    return None


def _local_extract_item(item: dict, source_texts: list[dict], company_name: str = "") -> Optional[dict]:
    """按取证项的 target_fact 关键字在本地公告/三表原文中直接提取数值或结构性事实。"""
    qid = str(item.get("q_id") or "")
    target = str(item.get("target_fact") or "")
    terms = _keywords_for_item(item)
    # 去掉公司简称本身词元：否则公告里每句都含公司名，5 个取证项会全部误命中同一句
    comp = re.sub(r"\s+", "", str(company_name or "")).upper()
    if comp:
        terms = [t for t in terms if t.upper() not in comp and not (len(t) <= 4 and t.upper() in comp)]
    if not terms:
        return None
    hint_u = _infer_unit_hint(item.get("expected_unit_hint") or "")
    hint_g = ""
    if hint_u:
        try:
            from .dynamic_evidence import coarse_group_of
            hint_g = coarse_group_of(hint_u)
        except Exception:  # noqa: BLE001
            hint_g = ""

    from .dynamic_evidence import _DYN_UNIT_RE, _num, _quote_has_number, coarse_group_of

    best = None  # (score, rec)
    for src in source_texts:
        clean = re.sub(r"[ \t]+", " ", src["text"])
        segs = re.split(r"[。；;\n]", clean)
        for si, seg in enumerate(segs):
            if not seg.strip():
                continue
            # 六锚主题强约束：防止“客户”泛词命中“装机占比”或“销量”尾部词命中股本万股
            _blob_q = target + " " + str(item.get("search_query") or "")
            if ("客户" in _blob_q and any(w in _blob_q for w in ("前五", "前5", "集中", "占比"))):
                if not (("前五" in seg or "前5" in seg or "前 五" in seg) and "客户" in seg):
                    continue
            if "供应商" in _blob_q and ("前五" in _blob_q or "占比" in _blob_q or "集中" in _blob_q):
                if not (("前五" in seg or "前5" in seg) and "供应商" in seg):
                    continue
            if any(w in _blob_q for w in ("在手订单", "新签订单", "订单金额", "新签合同", "在手合同")):
                if not ("订单" in seg or "合同" in seg or "履约义务" in seg):
                    continue
            if "受限" in _blob_q and "资金" in _blob_q:
                if not ("受限" in seg and ("货币资金" in seg or "资金" in seg)):
                    continue
            hits = [t for t in terms if t in seg]
            # 长锚词命中时抑制其短泛化子词（如命中“前五名客户”时不再把“客户”单列为加分项）
            hits_long = [h for h in hits if not any(h != h2 and h in h2 for h2 in hits)]
            hits = hits_long or hits
            if not hits:
                continue
            # 关键词位置集合：对每个关键词出现位置独立评估候选数字，取最优匹配（避免长锚词落在后半句外币处抢错数字）
            _kw_positions = []
            for _h in hits:
                _pos0 = seg.find(_h)
                while _pos0 >= 0:
                    _kw_positions.append((_pos0, len(_h)))
                    _pos0 = seg.find(_h, _pos0 + len(_h))
            cands = list(_DYN_UNIT_RE.finditer(seg))
            best_pair = None  # (score_here, val, hi, u, span)
            for mm in cands:
                val = _num(mm.group(1))
                hi = _num(mm.group(2)) if mm.group(2) else None
                u = str(mm.group(3) or "")
                if val is None:
                    continue
                # 跳过外币金额（后面紧跟 美元/港元/欧元）
                _after_u = seg[mm.end():mm.end() + 4]
                if any(cur in _after_u for cur in ("美元", "港元", "欧元", "日元")):
                    continue
                # 排除 4 位年份数值
                if 1990 <= val <= 2035 and abs(val - round(val)) < 1e-9 and coarse_group_of(u) != "price":
                    continue
                if hint_g and hint_g not in ("empty", "count") and coarse_group_of(u) != hint_g:
                    continue
                # 若期望 %（占比/集中度），只接受 % 单位候选，避免把万元金额当成百分比
                if hint_u == "%" and "%" not in u:
                    continue
                # 成本/售价语义防串台：元/公斤、元/吨同单位下，不能把“销售均价8.93元/公斤”当“完全成本”
                _pre_ctx = seg[max(0, mm.start() - 16):mm.start()]
                if any(w in target + " " + str(item.get("search_query") or "") for w in ("完全成本", "单位成本", "养殖成本", "成本多少", "成本水平", "每公斤成本", "吨成本")):
                    if "成本" not in _pre_ctx or "均价" in _pre_ctx[-10:] and "成本" not in _pre_ctx[-6:]:
                        continue
                if any(w in target + " " + str(item.get("search_query") or "") for w in ("销售均价", "售价", "猪价", "吨价", "单价")) and "成本" not in target:
                    if "成本" in _pre_ctx[-6:] and not any(pw in _pre_ctx for pw in ("均价", "售价", "价格", "猪价", "单价")):
                        continue
                for _kp, _klen in _kw_positions:
                    dist = abs(mm.start() - _kp)
                    after_kw = mm.start() >= _kp
                    sc = (8.0 if after_kw else 0.0) - min(dist, 220) / 22.0 + (4.0 if u and u == hint_u else 0.0) + min(_klen, 6) * 1.2
                    if best_pair is None or sc > best_pair[0]:
                        best_pair = (sc, val, hi, u, mm.group(0))
            if best_pair is not None:
                _, val, hi, u, span = best_pair[1], best_pair[1], best_pair[2], best_pair[3], best_pair[4]
                val = best_pair[1]
                hi = best_pair[2]
                u = best_pair[3]
                span = best_pair[4]
                chosen = (val, hi, u, span)
            else:
                chosen = None
            if chosen is not None:
                val, hi, u, span = chosen
                quote = seg.strip()
                if len(quote) > 150:
                    # 以选中数字为中心截取窗口
                    m_idx = quote.find(span)
                    a = max(0, (m_idx if m_idx >= 0 else 0) - 45)
                    quote = quote[a:a + 150]
                quote = sanitize_public_text(quote, 160)
                if _quote_has_number(quote, val, hi):
                    rec = {
                        "q_id": qid, "target_fact": target,
                        "fact_summary": f"{target}：{span}",
                        "numeric_value": val,
                        "numeric_low": val if hi is not None and hi != val else None,
                        "numeric_high": hi if hi is not None and hi != val else None,
                        "unit": u, "period": src.get("date", "")[:7],
                        "source_type": src["source_type"],
                        "verbatim_quote": quote,
                        "quote_verified": True,
                        "structural_fact": "",
                        "is_structural": False,
                        "source_label": f"{src.get('title') or '公司公告'}（本地直提）"[:60],
                        "origin_tier": "local_verified",
                    }
                    _spec_bonus = sum(3.0 for h in hits if len(h) >= 4)
                    score = _spec_bonus + len(hits) * 2.0 + (3.0 if src["source_type"] == "exchange_filing" else 0.0) + best_pair[0] * 0.3
                    if ("客户" in target or "供应商" in target) and ("%" in seg or "比例" in seg or "占比" in seg):
                        score += 6.0
                    if best is None or score > best[0]:
                        best = (score, rec)
                continue
            # 无数字：若含结构性关键词且命中目标词，保留原句结构事实（仍须原文直抽）
            if any(k in seg for k in _STRUCTURAL_HINTS):
                quote = sanitize_public_text(seg.strip()[:160], 160)
                rec = {
                    "q_id": qid, "target_fact": target,
                    "fact_summary": f"{target}：{quote}",
                    "numeric_value": None, "numeric_low": None, "numeric_high": None,
                    "unit": "", "period": src.get("date", "")[:7],
                    "source_type": src["source_type"],
                    "verbatim_quote": quote,
                    "quote_verified": True,
                    "structural_fact": quote,
                    "is_structural": True,
                    "source_label": f"{src.get('title') or '公司公告'}（本地直提）"[:60],
                    "origin_tier": "local_structural",
                }
                score = len(hits) * 2.0
                if best is None or score > best[0]:
                    best = (score, rec)
    return best[1] if best else None


def build_verified_prompt(raw_data: dict, plan: dict, items: list[dict]) -> str:
    lines = [
        f"请联网检索 A 股 {raw_data.get('name') or ''}（{raw_data.get('code') or ''}）以下待取证事实。",
        "待取证清单（q_id 原样照抄；每项只输出一条 JSON 对象）：",
    ]
    for it in items:
        lines.append(
            f"- q_id=\"{it.get('q_id')}\"（priority={it.get('priority') or 'critical'}）：{it.get('target_fact')}；"
            f"期望单位：{it.get('expected_unit_hint')}；建议查询：{it.get('search_query')}；用途：{it.get('why_needed')}"
        )
    lines.append(VERIFIED_SPEC)
    return "\n".join(lines)


def _call_verified_research_once(config, prompt: str, timeout_s: int = 55) -> str:
    from .llm_client import LLMClient
    t0 = time.time()
    model = str(getattr(config, "search_model", "research") or "research")
    try:
        llm_cfg = dataclasses.replace(
            config.llm, model=model, fallback_models=[], model_schedule=None,
            reasoning_effort="", max_tokens=2600,
            timeout=min(timeout_s, int(getattr(config.llm, "timeout", 180) or 180)), max_retries=0,
        )
    except Exception:  # noqa: BLE001
        llm_cfg = config.llm
    llm = LLMClient(llm_cfg)
    txt = llm.chat(VERIFIED_SYSTEM, prompt, temperature=0.1, max_tokens=2600)
    logger.debug(f"[v4_evidence] research 返回 {len(str(txt))} 字，耗时 {time.time() - t0:.1f}s")
    return txt


def _call_web(config, prompt: str, llm=None) -> tuple[Any, float]:
    t0 = time.time()
    if llm is not None:
        if hasattr(llm, "chat_json"):
            try:
                return llm.chat_json(VERIFIED_SYSTEM, prompt, temperature=0.1, max_tokens=2600), time.time() - t0
            except TypeError:
                return llm.chat_json(VERIFIED_SYSTEM, prompt), time.time() - t0
        if hasattr(llm, "chat"):
            try:
                return llm.chat(VERIFIED_SYSTEM, prompt, temperature=0.1, max_tokens=2600), time.time() - t0
            except TypeError:
                return llm.chat(VERIFIED_SYSTEM, prompt), time.time() - t0
    return _call_verified_research_once(config, prompt), time.time() - t0


def _parse_raw_entries(raw: Any) -> list[dict]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for k in ("results", "entries", "evidence", "items"):
            if isinstance(raw.get(k), list):
                return [x for x in raw[k] if isinstance(x, dict)]
        if raw.get("q_id"):
            return [raw]
        return []
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    st, en = text.find("["), text.rfind("]")
    if st >= 0 and en > st:
        try:
            arr = json.loads(text[st:en + 1])
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except Exception:  # noqa: BLE001
            pass
    st, en = text.find("{"), text.rfind("}")
    if st >= 0 and en > st:
        try:
            obj = json.loads(text[st:en + 1])
            for k in ("results", "entries", "evidence", "items"):
                if isinstance(obj.get(k), list):
                    return [x for x in obj[k] if isinstance(x, dict)]
            if obj.get("q_id"):
                return [obj]
        except Exception:  # noqa: BLE001
            pass
    return []


def _normalize_entry(item: dict, raw: dict, *, web: bool = True) -> dict:
    from .dynamic_evidence import _quote_has_number, _num
    qid = str(item.get("q_id") or "")
    target = str(item.get("target_fact") or "")
    val = _f(raw.get("numeric_value"))
    lo = _f(raw.get("numeric_low"))
    hi = _f(raw.get("numeric_high"))
    if val is None and lo is None and hi is not None:
        lo, hi = hi, None
    u = str(raw.get("unit") or "").strip()[:24]
    period = str(raw.get("period") or "").strip()[:24]
    st = str(raw.get("source_type") or "industry_data").strip().lower()
    if st not in _ALLOWED_SOURCE_TYPES:
        st = "industry_data"
    quote_raw = str(raw.get("verbatim_quote") or raw.get("quote") or "").strip()
    if val is None and lo is None and hi is None and quote_raw:
        # 模型漏填 numeric_value 但原句已含明确数值+单位时，从原句自动抽取（仍需后续原句核验）
        try:
            from .dynamic_evidence import parse_qty_candidates, coarse_group_of
            _hint_u = _infer_unit_hint(item.get("expected_unit_hint") or "") or u
            _grp = coarse_group_of(_hint_u) if _hint_u else ""
            if _grp and _grp != "empty":
                _cands = parse_qty_candidates(quote_raw, _grp, _hint_u)
                if _cands:
                    val, hi_c, u2, _ = _cands[0]
                    if hi_c is not None and hi_c != val:
                        hi = hi_c
                    if u2:
                        u = u2
        except Exception:  # noqa: BLE001
            pass
    quote = sanitize_public_text(quote_raw, 220)
    structural = str(raw.get("structural_fact") or "").strip()
    fact_summary = str(raw.get("fact_summary") or "").strip()[:260]
    source_label = str(raw.get("source_label") or raw.get("source") or raw.get("source_title") or ("联网检索" if web else "本地直提"))[:60]

    num_vals = [x for x in (val, lo, hi) if x is not None]
    if num_vals:
        if val is not None:
            _primary_ok = _quote_has_number(quote_raw, val)
        else:
            _primary_ok = any(_quote_has_number(quote_raw, x) for x in (lo, hi) if x is not None)
        ok = bool(quote_raw) and bool(_primary_ok)
        # 4 位年份防呆：数字本身像年份且原句紧邻“年”的，不得当作金额/数量事实
        _year_like = (val is not None and 1990 <= val <= 2035 and abs(val - round(val)) < 1e-9
                      and re.search(r"(?<!\d)" + str(int(val)) + r"\s*年", quote_raw))
        if _year_like:
            ok = False
        if not ok:
            st = "unverified_text"
        entry = {
            "q_id": qid, "target_fact": target,
            "fact_summary": fact_summary or (f"{target}：{quote}" if quote else target),
            "numeric_value": val if val is not None else lo,
            "numeric_low": lo if (lo is not None and hi is not None and lo != hi) else None,
            "numeric_high": hi if (hi is not None and val is not None and hi != val) or (lo is not None and hi is not None and hi != lo) else None,
            "unit": u, "period": period,
            "source_type": st,
            "verbatim_quote": quote,
            "quote_verified": bool(ok),
            "structural_fact": structural,
            "is_structural": False,
            "source_label": sanitize_public_text(source_label, 60),
            "unverified_text": "" if ok else (fact_summary or quote)[:220],
            "origin_tier": "web_json" if web else "local_verified",
        }
        return entry

    # 无数字：结构性事实原样保留；纯 not_found 也显式落一条
    is_structural = bool(structural or (quote and fact_summary and st != "not_found"))
    if st == "not_found" and not structural:
        return {
            "q_id": qid, "target_fact": target,
            "fact_summary": fact_summary or "未查到可核验事实",
            "numeric_value": None, "numeric_low": None, "numeric_high": None,
            "unit": u, "period": period, "source_type": "not_found",
            "verbatim_quote": quote,
            "quote_verified": False,
            "structural_fact": "", "is_structural": False,
            "source_label": sanitize_public_text(source_label, 60),
            "unverified_text": fact_summary or "未查到可核验事实",
            "origin_tier": "web_json" if web else "local_structural",
        }
    return {
        "q_id": qid, "target_fact": target,
        "fact_summary": fact_summary or structural or quote or target,
        "numeric_value": None, "numeric_low": None, "numeric_high": None,
        "unit": u, "period": period,
        "source_type": st if st != "not_found" else "company_ir",
        "verbatim_quote": quote,
        "quote_verified": False,
        "structural_fact": structural or quote,
        "is_structural": True,
        "source_label": sanitize_public_text(source_label, 60),
        "unverified_text": "",
        "origin_tier": "web_json" if web else "local_structural",
    }


def _deterministic_no_profit_anchor(raw_data: dict, forensics: Optional[dict] = None) -> bool:
    """确定性无盈利锚短路：TTM<=0 且近3年非持续盈利、无CapEx过峰、无已披露产销简报。"""
    raw = raw_data or {}
    fx = forensics if isinstance(forensics, dict) else {}
    fin = raw.get("finance") if isinstance(raw.get("finance"), dict) else {}
    ttm = fin.get("ttm") if isinstance(fin.get("ttm"), dict) else {}
    np_ttm = _f(fx.get("ttmNetProfit"))
    if np_ttm is None:
        np_ttm = _f(ttm.get("net_profit"))
    if np_ttm is None:
        inc = fin.get("income") if isinstance(fin.get("income"), list) else []
        if inc and isinstance(inc[0], dict):
            np_ttm = _f(inc[0].get("net_profit"))
    if np_ttm is None or np_ttm > 0:
        return False
    p3 = fx.get("profitPositive3Years")
    if p3 is None:
        annual = fin.get("annual") if isinstance(fin.get("annual"), list) else []
        nps = [_f(a.get("net_profit")) for a in annual[:3] if isinstance(a, dict)]
        nps = [x for x in nps if x is not None]
        if len(nps) >= 3:
            p3 = all(x > 0 for x in nps)
    if p3 is not False:
        return False
    if fx.get("capexHarvestInflection") is True:
        return False
    rt = raw.get("_report_tables") if isinstance(raw.get("_report_tables"), dict) else {}
    if rt.get("volume_price"):
        return False
    for a in (raw.get("announcements") or []):
        if isinstance(a, dict):
            txt = str(a.get("title") or "") + " " + str(a.get("kind") or "")
            if any(w in txt for w in ("产销", "经营数据", "简报", "快报", "销售简报")):
                return False
    return True


def collect_verified_evidence(config, raw_data: dict, plan: dict, llm=None,
                              search_enabled: bool = True,
                              dossier_ctx: str = "",
                              forensics: Optional[dict] = None) -> tuple[dict, dict]:
    """Stage 2 主入口。返回 (VerifiedEvidencePack, meta)。"""
    from .dynamic_evidence import _dyn_cache_file
    t_start = time.time()
    raw_data = raw_data if isinstance(raw_data, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    hunt = [x for x in (plan.get("evidence_hunt_list") or []) if isinstance(x, dict) and x.get("q_id")]
    meta = {"llm_calls": 0, "elapsed_s": 0.0, "cached": False, "local_hits": 0,
            "web_used": False, "verified_count": 0, "unverified_count": 0,
            "structural_count": 0, "missing_qids": []}
    entries_by_q: dict[str, dict] = {}

    # 1) 本地公告/定期报告直提
    sources = _source_texts(raw_data)
    local_hits = 0
    _company_name = str(raw_data.get("name") or "")
    for it in hunt:
        rec = _structured_anchor_extract(it, raw_data) or _local_extract_item(it, sources, _company_name)
        if rec:
            entries_by_q[rec["q_id"]] = rec
            local_hits += 1
    meta["local_hits"] = local_hits
    remaining = [it for it in hunt if it["q_id"] not in entries_by_q]

    # V4.1：确定性免联网短路（本地已覆盖全部 critical 项，或连续亏损无盈利锚确定走资产底）
    _skip_web_reason = ""
    if remaining and search_enabled:
        _critical = [it for it in hunt if str(it.get("priority") or "critical").lower() == "critical"]
        _missing_critical = [it for it in remaining if str(it.get("priority") or "critical").lower() == "critical"]
        if _critical and not _missing_critical:
            _skip_web_reason = "all_critical_local_hit"
        elif _deterministic_no_profit_anchor(raw_data, forensics):
            _skip_web_reason = "deterministic_no_profit_anchor"
        if _skip_web_reason:
            meta["web_short_circuit"] = _skip_web_reason
            remaining = []

    # 2) 剩余项合并成一次联网请求（缓存沿用 search_dyn）
    web_error = ""
    if remaining and search_enabled:
        cache_key = "v4_verified|" + "|".join([
            str(raw_data.get("code") or ""), str(raw_data.get("name") or ""),
            ",".join(sorted(str(it.get("q_id")) + ":" + str(it.get("search_query") or "") for it in remaining)),
        ])
        cf = _dyn_cache_file(config, cache_key) if config is not None else None
        cached = None
        if cf and cf.exists():
            try:
                obj = json.loads(cf.read_text(encoding="utf-8"))
                if obj.get("_schema") == VERIFIED_SCHEMA_VERSION and time.time() - float(obj.get("_ts") or 0) < 24 * 3600:
                    cached = obj.get("pack")
            except Exception:  # noqa: BLE001
                cached = None
        if isinstance(cached, dict) and cached.get("entries"):
            meta["cached"] = True
            pack = copy.deepcopy(cached)
            # V4.1：本地直提结果优先覆盖旧联网缓存，避免缓存旧值压过新命中
            _merged_by_q = dict(pack.get("by_qid") or {q.get("q_id"): q for q in (pack.get("entries") or []) if isinstance(q, dict)})
            for _qid, _rec in entries_by_q.items():
                _merged_by_q[_qid] = _rec
            pack = _build_pack(hunt, _merged_by_q)
            meta["elapsed_s"] = round(time.time() - t_start, 1)
            meta.update({k: pack.get(k, meta[k]) for k in ("verified_count", "unverified_count", "structural_count", "missing_qids")})
            return pack, meta

        prompt = build_verified_prompt(raw_data, plan, remaining)
        raw_obj = None
        try:
            meta["llm_calls"] += 1
            meta["web_used"] = True
            raw_obj, _dt = _call_web(config, prompt, llm=llm)
        except Exception as e:  # noqa: BLE001
            web_error = f"{type(e).__name__}: {str(e)[:120]}"
            logger.warning(f"[v4_evidence] 联网取证异常: {web_error}")
        if raw_obj is not None:
            try:
                bad, note = _detect_text_corruption(str(raw_obj) if not isinstance(raw_obj, (list, dict)) else json.dumps(raw_obj, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                bad, note = False, ""
            raw_list = _parse_raw_entries(raw_obj)
            by_q = {str(x.get("q_id") or "").strip(): x for x in raw_list if isinstance(x, dict)}
            for it in remaining:
                qid = it["q_id"]
                raw = by_q.get(qid) or next((v for k, v in by_q.items() if k and (k in qid or qid in k)), None)
                if raw is None:
                    continue
                entries_by_q[qid] = _normalize_entry(it, raw, web=True)
            # 非损坏且拿到至少一条时写缓存（24h）
            if cf and not bad and any(x in entries_by_q for x in [it["q_id"] for it in remaining]):
                try:
                    pack_tmp = _build_pack(hunt, entries_by_q)
                    cf.write_text(json.dumps({"_schema": VERIFIED_SCHEMA_VERSION, "_ts": time.time(),
                                              "pack": pack_tmp}, ensure_ascii=False), encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass
        elif web_error:
            meta["web_error"] = web_error

    # 3) 仍未命中的项显式 not_found（不得静默丢失）
    for it in hunt:
        qid = it["q_id"]
        if qid not in entries_by_q:
            entries_by_q[qid] = {
                "q_id": qid, "target_fact": str(it.get("target_fact") or ""),
                "fact_summary": "未获取到可核验事实",
                "numeric_value": None, "numeric_low": None, "numeric_high": None,
                "unit": "", "period": "", "source_type": "not_found",
                "verbatim_quote": "", "quote_verified": False, "structural_fact": "",
                "is_structural": False, "source_label": "",
                "unverified_text": "未获取到可核验事实", "origin_tier": "missing",
            }

    pack = _build_pack(hunt, entries_by_q)
    meta.update({k: pack[k] for k in ("verified_count", "unverified_count", "structural_count", "missing_qids")})
    meta["elapsed_s"] = round(time.time() - t_start, 1)
    logger.info(
        f"[v4_evidence] 取证完成：计划{len(hunt)}项，本地命中{local_hits}，"
        f"核验数值{pack['verified_count']}，结构事实{pack['structural_count']}，未核验{pack['unverified_count']}，"
        f"缺失{len(pack['missing_qids'])}，时间{meta['elapsed_s']}s"
    )
    return pack, meta


def _build_pack(hunt: list[dict], entries_by_q: dict[str, dict]) -> dict:
    entries = [entries_by_q[it["q_id"]] for it in hunt if it["q_id"] in entries_by_q]
    # 保留 plan 顺序
    verified = sum(1 for e in entries if e.get("source_type") != "unverified_text" and e.get("numeric_value") is not None and e.get("quote_verified"))
    structural = sum(1 for e in entries if e.get("is_structural") and e.get("structural_fact"))
    unverified = sum(1 for e in entries if (e.get("source_type") == "unverified_text") or (e.get("numeric_value") is None and not e.get("is_structural")))
    missing = [e["q_id"] for e in entries if e.get("source_type") == "not_found"]
    # 无数字且非 not_found 的未核验数值条目计入 unverified（结构事实单独计）
    return {
        "schema": "verified_evidence.v4",
        "entries": entries,
        "by_qid": {e["q_id"]: e for e in entries},
        "verified_count": verified,
        "structural_count": structural,
        "unverified_count": unverified,
        "missing_qids": missing,
    }


def evidence_brief(pack: dict, max_chars: int = 1600) -> str:
    """供 Stage 3/5 prompt 注入的已核验证据摘要。"""
    if not isinstance(pack, dict):
        return ""
    lines = ["【Stage2 已核验取证包】"]
    for e in (pack.get("entries") or [])[:8]:
        qid = e.get("q_id")
        if e.get("numeric_value") is not None and e.get("quote_verified"):
            lo, hi = e.get("numeric_low"), e.get("numeric_high")
            rng = f"（区间{lo}~{hi}）" if (lo is not None and hi is not None and lo != hi) else ""
            lines.append(
                f"- [{qid}] {e.get('fact_summary')} | 数值={e.get('numeric_value')}{rng} {e.get('unit') or ''} "
                f"期间={e.get('period') or '—'} | {e.get('source_type')} | 已核验原句：{e.get('verbatim_quote')[:100]}"
            )
        elif e.get("is_structural"):
            lines.append(
                f"- [{qid}] 结构事实：{str(e.get('structural_fact') or e.get('fact_summary'))[:160]} "
                f"| {e.get('source_type')} | 原句：{str(e.get('verbatim_quote') or '')[:80]}"
            )
        elif e.get("source_type") == "unverified_text":
            lines.append(
                f"- [{qid}] 未通过原句核验（不得作可靠事实，仅叙事参考）：{str(e.get('unverified_text') or e.get('fact_summary'))[:130]}"
            )
        else:
            lines.append(f"- [{qid}] 未查到可核验事实：{e.get('fact_summary')}")
    return "\n".join(lines)[:max_chars]
