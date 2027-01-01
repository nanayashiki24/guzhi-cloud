# -*- coding: utf-8 -*-
"""证据/搜索服务（Evidence Layer）

把原 search_supplement 的“自由文本搜索”升级为结构化证据：
- SearchPlan：按 Playbook 的必需输入 − 底座已有字段 − 已收集证据 → 生成定向问题（按 priority）
- EvidenceItem：field/value/unit/period/source/quality(formal/estimate/media/rumor/derived)/formula/quote
- EvidenceBundle：cleaned_text + items + unanswered + raw/elapsed/model
- ResearchCache：output/cache/search/{hash}.json（按 code+数据指纹+playbook+model+query 缓存）
- collect_evidence()：缓存 → research 调用（过短/异常重试）→ 清洗 → 抽取 → 渲染 web_context

保持与 search_supplement 旧接口兼容（见 search_supplement.py 包装）。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

SEARCH_SYSTEM = (
    "你是 A 股研究助理，负责联网检索并整理公开信息。"
    "只输出简洁中文纯文本分条列表，不要输出任何 HTML/JSX 组件标签（如 <box>、<badge>、<Link>）、"
    "不要输出 Markdown 表格或代码块。每条按固定格式："
    "[字段名] 值（单位/期间）| 来源（媒体名或网址）| 事实/推算/传闻。"
    "每条必须带日期与来源，明确区分“有出处的事实”与“市场传闻/推测”。"
    "推算必须写算式与口径并标“推算/代理”。查不到的字段单独写“[字段名] 未查到”。"
    "内容不重复，总字数控制在 800 字以内。"
)

_TAG_RE = re.compile(r"<[^>]{1,300}>")

# 各 Playbook 的定向问题（field, 问题, priority, derive_formula, unit, allow_proxy）
_PB_QUESTIONS: dict[str, list[tuple[str, str, str, str, str, bool]]] = {
    "CYCLE_UNIT": [
        ("op.volume", "近1-2年产量/销量/出栏量/运输量（生猪=万头；资源/化工=万吨；航运=万TEU）及同比", "critical", "", "万头/万吨", False),
        ("op.unit_price", "当前售价与近5年价格区间/中周期均价（生猪=元/公斤；化工/资源=元/吨）", "critical", "", "元/公斤", False),
        ("op.unit_cost", "单位成本/完全成本（生猪=元/公斤；化工/资源=元/吨）", "critical", "", "元/公斤", False),
        ("op.head_value", "头均市值/头均利润/单吨利润/单箱收入与成本（如有）", "normal", "单箱收入−单箱成本", "元/头", True),
    ],
    "CYCLE_PROFIT": [
        ("op.volume", "近1-2年产量/销量/出栏量（生猪=万头）及同比", "critical", "", "万头", False),
        ("op.unit_price", "当前售价与近5年价格区间/中周期均价（注明来源）", "critical", "", "元/公斤", True),
        ("op.unit_cost", "完全成本/单位成本（元/公斤）", "critical", "", "元/公斤", False),
        ("op.head_value", "头均市值/头均利润/单吨利润（如有）", "normal", "均价−完全成本", "元/头", True),
    ],
    "CYCLE_PB": [
        ("op.volume", "近1-2年产量/销量/出栏量/运输量", "normal", "", "万头/万TEU", False),
        ("op.unit_price", "现货/期货价格及近5年价格区间", "normal", "", "元/吨", False),
        ("op.unit_cost", "单位成本/完全成本", "normal", "", "元/吨", False),
        ("op.orders", "行业库存/供需/运价/产能利用率", "normal", "", "", True),
    ],
    "DIVIDEND_BOND": [
        ("op.dividend_total", "近3年年度现金分红总额、每股分红及同比", "critical", "", "亿元", False),
        ("op.payout_ratio", "派息率/分红政策/未来回报规划", "critical", "", "%", False),
        ("op.dividend_yield", "当前股息率及历史分红连续性", "normal", "年度每股分红÷股价", "%", True),
    ],
    "CAPACITY_UNIT": [
        ("op.capacity", "现有自有产能/算力规模（注明自有 vs 转租/合作，单位 P/万P/GW/万吨/万台）及在建产能/投产时点；不要用投资金额代替产能", "critical", "", "万P/GW", False),
        ("op.utilization", "产能利用率/算力出租率/GPU利用率（%）", "critical", "", "%", True),
        ("op.unit_price", "产品单价/单P价格/单P收入（可由分部收入÷P数推算；注明收入确认是总额法还是净额法）", "critical", "分部收入÷P数", "元/Wh或万元/P", True),
        ("op.unit_profit", "单位年化净利润（如 万元/P/年、元/Wh、元/头）；可用分部净利润÷P数推算并写算式；注明是纯租赁还是含经销", "critical", "分部净利÷P数", "万元/P/年", True),
        ("op.net_margin", "该业务/公司净利率（%）", "normal", "", "%", True),
        ("op.orders", "在手订单/客户/扩产后产量", "normal", "", "", False),
    ],
    "HIGH_DEBT": [
        ("op.debt_structure", "有息负债结构、到期分布、受限资金", "critical", "", "亿元", False),
        ("op.restricted_cash", "货币资金与受限资金", "normal", "", "亿元", False),
        ("op.contract_liab", "合同负债金额与构成", "normal", "", "亿元", False),
        ("op.ocf", "经营现金流/自由现金流", "normal", "", "亿元", False),
    ],
    "CONTRACT_MFG": [
        ("op.contract_share", "代工/组装/EMS/ODM 业务占收入比例（%）与大客户集中度", "normal", "", "%", True),
        ("op.orders", "大客户订单/产能利用率/新业务进展", "normal", "", "", False),
    ],
    "INSUFFICIENT": [
        ("op.business_description", "公司主营产品、业务构成、近2年营收与归母净利（说明亏损原因）", "normal", "", "亿元", True),
        ("op.catalyst", "近6个月公告/重组/订单/新品催化及其证伪信号", "normal", "", "", False),
    ],
    "EVENT_TARGET": [
        ("op.event_progress", "重组/中标/新品事件公告日期、金额、实施进度", "critical", "", "", False),
        ("op.event_target", "事件满兑现销量/定价/利润目标与证伪信号", "critical", "", "", True),
    ],
    "SOTP": [
        ("op.segment_profit", "各分部净利润（逐个分部列出：分部名+净利润亿元+期间），并给出分部净利润合计；没有分部净利时写各分部营业利润并注明", "critical", "", "亿元", False),
        ("op.segment_growth", "各分部增速/在手订单/客户", "normal", "", "%", False),
        ("op.segment_asset", "各分部资产、资本占用、分部间抵销", "normal", "", "亿元", False),
    ],
    "GROWTH_ANCHOR": [
        ("op.volume", "近1-2年销量/订单/产能/用户数", "normal", "", "", False),
        ("op.unit_price", "单价/ASP/单位成本/毛利率", "normal", "", "", False),
        ("op.market_share", "行业TAM/渗透率/公司市场份额", "normal", "", "%", True),
        ("op.orders", "新签订单/大客户/产能进度", "normal", "", "", False),
    ],
    "GROWTH_VOLUME": [
        ("op.total_units", "下游行业年总销量/总需求（如汽车年销量，单位万辆）及同比", "critical", "", "万辆", False),
        ("op.penetration", "目标产品渗透率（%）及未来2-3年公开预测", "critical", "", "%", True),
        ("op.share", "公司市场份额（%）", "critical", "", "%", True),
        ("op.unit_value", "单车/单机/单套价值量（元/辆 等，单车电池价值等）", "critical", "", "元/辆", True),
        ("op.net_margin", "稳态净利率（%）及依据", "critical", "", "%", True),
    ],
    "GROWTH_TERMINAL": [
        ("op.profit_bear", "悲观情景归母净利润（亿元）：基于公开研报/行业测算的未来1-2年利润下限，写明假设与来源", "critical", "", "亿元", True),
        ("op.profit_base", "中性情景归母净利润（亿元）：公开一致预期或可验证的经营推算，写明假设与来源", "critical", "", "亿元", True),
        ("op.profit_bull", "乐观情景归母净利润（亿元）：供需缺口/份额/产能满载推算，写明假设与来源", "critical", "", "亿元", True),
        ("op.tam", "行业总需求/TAM、渗透率、公司市场份额", "normal", "TAM×份额", "亿元", True),
        ("op.volume", "产能/出货量/订单及同比", "normal", "", "", False),
        ("op.unit_price", "单价/ASP/单位成本/毛利率/净利率", "normal", "", "", False),
        ("op.shortage", "供需缺口/缺货量/国产替代空间", "normal", "", "", True),
        ("op.catalyst", "近6个月公告/订单/政策/新品催化", "normal", "", "", False),
    ],
    "CAPITAL_INTENSIVE_PB": [
        ("op.capacity", "产能/产能利用率/ASP/产品结构", "critical", "", "", False),
        ("op.capex_plan", "资本开支/折旧/在建工程/投产时点/自由现金流", "critical", "", "亿元", False),
        ("op.orders", "客户/订单/产能释放进度", "normal", "", "", False),
    ],
    "BANK_PB": [
        ("op.npl_ratio", "不良贷款率、关注类贷款、逾期贷款", "critical", "", "%", False),
        ("op.provision_coverage", "拨备覆盖率与信用成本", "critical", "", "%", False),
        ("op.nim", "净息差与趋势", "critical", "", "%", False),
        ("op.capital_adequacy", "核心一级资本充足率/ROE/每股净资产", "normal", "", "%", False),
        ("op.dividend_total", "分红/派息率/股息率", "normal", "", "亿元", False),
    ],
    "REVERSE_PE": [
        ("op.peer_pe", "可比公司名称/代码及PE/PB（至少3家）", "critical", "", "倍", False),
        ("op.guidance", "公司下一年度收入/利润指引或机构一致预测区间", "normal", "", "亿元", True),
    ],
    "ASSET_FLOOR": [
        ("op.asset_quality", "净资产、受限资金、存货/应收/固定资产质量与减值", "critical", "", "亿元", False),
        ("op.orders", "资产处置/清算/重组进展", "normal", "", "", False),
        ("op.sales_trend", "近3年营收/归母净利/扣非趋势、分产品销量/ASP、渠道库存", "normal", "", "亿元", False),
        ("op.brand_recovery", "品牌/新品/渠道改革/盈利修复证据或证伪信号", "normal", "", "", True),
    ],
    "GENERAL": [
        ("op.volume", "近1-2年销量/产量/订单/产能", "normal", "", "", False),
        ("op.unit_price", "产品均价/ASP/单位成本/毛利率/净利率", "normal", "", "", False),
        ("op.market_share", "行业空间/市场份额/同业PE/PB", "normal", "", "", False),
        ("op.dividend_total", "年度分红/派息率/现金流", "normal", "", "亿元", False),
    ],
}

_GAP_QUESTIONS = {
    "近3年年度财务": ("finance.annual_history", "近3年营业收入、归母净利、扣非净利、经营现金流", "critical"),
    "分红记录": ("op.dividend_history", "近3年年度现金分红总额、每股分红、除息日", "normal"),
    "分部收入/毛利率": ("op.segment_data", "主营业务分部收入、成本、毛利率", "critical"),
    "分部毛利率": ("op.segment_data", "主营业务分部收入、成本、毛利率", "critical"),
    "业绩预告/经营指引": ("op.guidance", "最近业绩预告/公司经营指引", "normal"),
    "有息负债明细": ("op.debt_structure", "短期借款/长期借款/应付债券/租赁负债/一年内到期", "normal"),
    "同花顺看点/主营": ("op.business_description", "公司主营产品、业务构成与行业地位", "normal"),
    "历史估值分位(PB)": ("op.peer_pe", "可比公司PE/PB及公司历史估值区间", "normal"),
    "10年期国债收益率": ("op.yield_10y", "最新中国10年期国债收益率", "normal"),
    "现金流数据": ("op.ocf", "经营现金流与资本开支/自由现金流", "normal"),
}


@dataclass
class SearchQuestion:
    field: str
    question: str
    priority: str = "normal"  # critical/normal
    derive_formula: str = ""
    unit: str = ""
    allow_proxy: bool = False


@dataclass
class SearchPlan:
    playbook_id: str
    class_id: str
    terminal_growth: bool
    base_gaps: list[str]
    questions: list[SearchQuestion]
    query_text: str = ""
    max_queries: int = 2

    @property
    def critical_fields(self) -> list[str]:
        return [q.field for q in self.questions if q.priority == "critical"]


EVIDENCE_SCHEMA_VERSION = 5


@dataclass
class EvidenceItem:
    field: str
    label: str
    value: Any
    unit: str = ""
    period: str = ""
    source_title: str = ""
    source_url: str = ""
    quality: str = "unknown"  # official/estimate/media/rumor/derived/unknown
    formula: str = ""
    raw_quote: str = ""
    confidence: float = 0.5
    # v2：数值/期间/来源/质量可追溯字段
    value_num: Optional[float] = None
    unit_canonical: str = ""
    period_start: str = ""
    period_end: str = ""
    source_tier: str = ""
    evidence_id: str = ""
    quality_reason: str = ""
    values: list[dict] = field(default_factory=list)


@dataclass
class EvidenceBundle:
    plan: SearchPlan
    items: list[EvidenceItem] = field(default_factory=list)
    unanswered: list[str] = field(default_factory=list)
    cleaned_text: str = ""
    raw_text: str = ""
    model: str = ""
    elapsed_s: float = 0.0
    cached: bool = False
    query: str = ""
    corrupted: bool = False

    def has(self, field_id: str) -> bool:
        return any(it.field == field_id for it in self.items)

    def summary_items(self) -> list[dict]:
        return [dataclasses.asdict(it) for it in self.items]


_SPLICE_ARTIFACT_RE = re.compile(r"turn\d+[a-z]+\d+\\?\"\s*\}/>")
_DESPLICE_WIN = 20


def _desplice_line(line: str, max_rounds: int = 3) -> str:
    """修复单行内的“流式分片重叠”：X + B + B + Z → X + B + Z（去掉重复段）。

    上游 research 模型偶发把半句话重新从头拼接（数字/单位错位），这里只删除完全重复的
    ≥20 字符片段，不改动任何原始数字。
    """
    cur = line
    for _ in range(max_rounds):
        n = len(cur)
        found = None
        for i in range(0, max(1, n - _DESPLICE_WIN)):
            seg = cur[i:i + _DESPLICE_WIN]
            if len(set(seg)) < 8:  # 低熵重复（aaaa/。。。。）不是拼接残留，不处理
                continue
            j = cur.find(seg, i + _DESPLICE_WIN)
            if j >= 0:
                k = _DESPLICE_WIN
                while j + k < n and cur[i + k] == cur[j + k]:
                    k += 1
                found = (j, k)
                break
        if not found:
            break
        j, k = found
        cur = cur[:j] + cur[j + k:]
    return cur


_LABEL_PREFIX_RE = re.compile(r"^\s*[-*•\d.)）、]+\s*(?:[\[【]([^\]】]{1,40})[\]】]|(op\.[a-z_0-9]+)\s*[:：]?)\s*")


def _split_label(line: str) -> tuple[str, str]:
    """拆成（字段标签, 正文）：去编号后以 [xxx]/【xxx】/op.xxx: 开头的部分为标签。"""
    m = _LABEL_PREFIX_RE.match(line)
    if not m:
        return "", line.strip()
    return (m.group(1) or m.group(2) or "").strip(), line[m.end():].strip()


def _same_entry(a: str, b: str) -> bool:
    """两行是否为“同一条目的两次输出”：同标签且正文一方是另一方的前缀，或正文前 24 字相同。"""
    la, ca = _split_label(a)
    lb, cb = _split_label(b)
    if la != lb:
        return False
    if min(len(ca), len(cb)) < 12:
        return False
    return ca.startswith(cb) or cb.startswith(ca) or ca[:24] == cb[:24]


def _detect_text_corruption(raw: str) -> tuple[bool, str]:
    """检测上游返回的严重串行/重叠损坏：超过 25% 的行需要去重或反拼接，或存在明显残留标记。"""
    lines = [l.strip() for l in str(raw or "").splitlines() if l.strip()]
    if len(lines) < 4:
        return False, ""
    bad = 0
    kept: list[str] = []
    examples: list[str] = []
    for l in lines:
        kind = ""
        if _SPLICE_ARTIFACT_RE.search(l) or _desplice_line(l) != l:
            bad += 1
            kind = "拼接"
        elif any(_same_entry(l, prev) for prev in kept):
            bad += 1
            kind = "重复"
        else:
            kept.append(l)
            continue
        if len(examples) < 2:
            examples.append(f"{kind}:{l[:40]}")
    ratio = bad / len(lines)
    note = f"重复/重叠行占比 {ratio:.0%}" + (("（" + "；".join(examples) + "）") if examples and ratio > 0.25 else "")
    return (ratio > 0.25), note


def clean_research_text(text: str, max_chars: int = 1800) -> str:
    """去除 research 模型输出中的 UI 标签/重复行/拼接残留，保留带日期来源的纯文本要点。

    - 同一编号/同一前缀的多行只保留最完整的一条（上游流式分片重叠导致）
    - 单行内部的重复片段反拼接（_desplice_line）
    """
    t = _SPLICE_ARTIFACT_RE.sub("", _TAG_RE.sub("", str(text or "")))
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    seen: set[str] = set()
    for raw in t.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw).strip()
        if not line:
            continue
        line = _desplice_line(line).strip()
        if not line or line in seen:
            continue
        dup_idx = None
        for i, prev in enumerate(lines):
            if prev == line or _same_entry(prev, line):
                dup_idx = i
                break
            if len(prev) >= 16 and len(line) >= 16 and (prev[-16:] == line[:16] or line[-16:] == prev[:16]):
                dup_idx = i
                break
        if dup_idx is not None:
            # 同一条目的两次输出：保留更长（更完整）的那条
            if len(line) > len(lines[dup_idx]):
                seen.discard(lines[dup_idx])
                lines[dup_idx] = line
                seen.add(line)
            continue
        seen.add(line)
        lines.append(line)
    out = "\n".join(lines).strip()
    return out[:max_chars]


def build_evidence_plan(profile, classification: Optional[dict] = None,
                        playbook_id: Optional[str] = None) -> SearchPlan:
    """按个股底座画像 + Playbook 生成定向搜索问题。"""
    from .playbooks import get_playbook, select_playbook
    cls = str((classification or {}).get("company_class") or "C0_general")
    terminal = bool((classification or {}).get("terminal_growth"))
    if not playbook_id:
        playbook_id = select_playbook(profile, classification or {"company_class": cls, "terminal_growth": terminal})
    pb = get_playbook(playbook_id) or get_playbook("GENERAL")
    questions: list[SearchQuestion] = []
    seen = set()
    raw_qs = list(_PB_QUESTIONS.get(pb.id) or _PB_QUESTIONS["GENERAL"])
    # 统一问题源：playbook.required_inputs 是唯一必需清单；_PB_QUESTIONS 只提供问题文案。
    known_fields = {x[0] for x in raw_qs}
    for fid in (pb.required_inputs if pb else ()):
        if fid.startswith("op.") and fid not in known_fields:
            raw_qs.append((fid, f"请检索 {fid} 对应的公开数值、期间与来源", "normal", "", "", True))
    derived_fields = getattr(profile, "available_fields", set()) if profile is not None else set()

    # 底座缺口 → 追加问题
    gaps = list(getattr(profile, "gaps", []) or [])
    for gap in gaps:
        q = _GAP_QUESTIONS.get(gap)
        if q and q[0] not in seen:
            questions.append(SearchQuestion(field=q[0], question=q[1], priority=q[2]))
            seen.add(q[0])

    # 2026-12-29：高负债/地产开发股即使走 ASSET_FLOOR/C0，也要补查有息负债/合同负债/受限资金
    # （作者万科案例：EV/净负债清偿年数是高负债地产的核心 lens，不能因利润锚失效而丢失）
    d = getattr(profile, "derived", {}) if profile is not None else {}
    if isinstance(d, dict):
        debt_ratio = d.get("debt_ratio")
        ib_eff = d.get("interest_bearing_ratio_eff")
        is_dev = bool(d.get("is_developer"))
        if (isinstance(debt_ratio, (int, float)) and debt_ratio > 60
                and ((isinstance(ib_eff, (int, float)) and ib_eff >= 0.35) or is_dev)):
            for f_id, q_txt, prio in (
                ("op.debt_structure", "有息负债结构、到期分布、受限资金", "normal"),
                ("op.restricted_cash", "货币资金与受限资金", "normal"),
                ("op.contract_liab", "合同负债金额与构成", "normal"),
            ):
                if f_id not in seen:
                    questions.append(SearchQuestion(field=f_id, question=q_txt, priority=prio))
                    seen.add(f_id)

    for field_id, question, prio, derive, unit, proxy in raw_qs:
        if field_id in seen:
            continue
        # 底座已有该字段且非缺口时跳过；op.* 永远需要搜索（或由 InputResolver 的证据缓存跳过）
        if field_id in derived_fields and not field_id.startswith("op.") and field_id not in ("op.dividend_total",):
            continue
        questions.append(SearchQuestion(field=field_id, question=question, priority=prio,
                                        derive_formula=derive, unit=unit, allow_proxy=proxy))
        seen.add(field_id)
    # 至少保留 Playbook 的 search_fields 兜底问题
    if not questions:
        questions.append(SearchQuestion(field="op.general", question=pb.search_fields or "公司近期公开经营数据", priority="normal"))

    # 生成 query
    code = getattr(profile, "code", "") if profile is not None else ""
    name = getattr(profile, "name", "") if profile is not None else ""
    industry = getattr(profile, "industry", "") if profile is not None else ""
    facts = getattr(profile, "facts", {}) or {}
    hl = (facts.get("highlight") or {}) if isinstance(facts, dict) else {}
    quote = (facts.get("quote") or {}) if isinstance(facts, dict) else {}
    biz = hl.get("base_business") or ((facts.get("profile") or {}).get("main_business") if isinstance(facts, dict) else "") or ""
    desc = hl.get("describe") or ""
    l3 = "/".join(str(x) for x in (hl.get("industry_l3") or [])) if isinstance(hl, dict) else ""
    concept = "/".join(str(x) for x in (hl.get("concept_top") or [])) if isinstance(hl, dict) else ""
    ctx_bits = []
    if quote.get("price") is not None:
        ctx_bits.append(f"现价{quote.get('price')}元/市值{quote.get('market_cap')}亿/PE{quote.get('pe_ttm')}/PB{quote.get('pb')}")
    if l3:
        ctx_bits.append(f"申万三级{l3}")
    if concept:
        ctx_bits.append(f"概念{concept}")
    q_lines = [f"请联网搜索 A 股 {name}（{code}，{industry}，主营：{biz}）的公开经营数据与近 6 个月公开信息。"]
    if ctx_bits:
        q_lines.append("底座参考：" + "；".join(ctx_bits) + "。")
    q_lines.append(f"本股估值方案：{pb.id}（{pb.name}；兼容分类 {cls}）。最需要的数据：{pb.search_fields}。")
    q_lines.append("请按以下字段逐项查（有就写具体数值/期间/来源；没有写‘未查到’）：")
    for i, qq in enumerate(questions, 1):
        der = f"（可推算：{qq.derive_formula}，必须标推算/代理）" if qq.derive_formula else ""
        unit = f" 单位：{qq.unit}" if qq.unit else ""
        q_lines.append(f"{i}) [{qq.field}] {qq.question}{unit}{der}")
    if gaps:
        q_lines.append("底座缺少（重点核对）：" + "、".join(gaps) + "。")
    q_lines.append("同时补充：最近6个月公告/订单/项目/政策/新品；可比公司名称/代码及PE/PB；行业总需求/TAM/份额/供需缺口（如适用）。")
    q_lines.append(f"公司看点：{desc[:150]}。")
    q_lines.append("格式要求：每条按 [字段名] 值（单位/期间）| 来源（媒体名或网址）| 事实/推算/传闻；"
                   "官方披露/机构预测/媒体推算分开标；推算写算式/期间；查不到写‘未查到’，不要编造。"
                   "纯文本分条，不要任何 HTML/JSX 标签。")
    return SearchPlan(
        playbook_id=pb.id, class_id=cls, terminal_growth=terminal, base_gaps=gaps,
        questions=questions, query_text="\n".join(q_lines), max_queries=2,
    )


# ---------------------------------------------------------------------------
# 结构化抽取（v2：数值/范围/单位/期间/来源/质量可追溯）
# ---------------------------------------------------------------------------
_UNIT_PATTERN = (
    r"(万元/P/年|万元/P/半年|万元/P/月|万元/P|元/P/年|元/P/半年|元/P/月|元/P|"
    r"元/公斤|元/kg|元/头|元/吨|元/Wh|元/kWh|元/辆|万元/辆|万元/头|元/台|万元/台|元/套|万元/套|元/箱|元/TEU|"
    r"元/平方米|元/平米|元/平|"
    r"万平方米|万TEU|万辆|万台|万套|万吨|万头|万P|千P|"
    r"GWh|MWh|GW|亿元|万元|亿|万|P|辆|台|套|箱|吨|倍|元|%|家|个)"
)
_PERCENT_FIELDS = {"op.net_margin", "op.utilization", "op.penetration", "op.share", "op.yield_10y",
                   "op.npl_ratio", "op.provision_coverage", "op.nim", "op.capital_adequacy",
                   "op.payout_ratio", "op.dividend_yield", "op.segment_growth", "op.contract_share",
                   "op.market_share"}
_MONEY_FIELDS = {"op.debt_structure", "op.restricted_cash", "op.contract_liab", "op.ocf", "op.tam",
                 "op.event_target", "op.profit_bear", "op.profit_base", "op.profit_bull",
                 "op.dividend_total", "op.asset_quality", "op.capex_plan", "op.segment_asset",
                 "op.sales_trend", "op.segment_profit", "op.guidance", "op.profit_total"}
# 纯文本字段：不需要数值，保留原文供 LLM 参考
_TEXT_FIELDS = {"op.event_progress", "op.catalyst", "op.orders", "op.business_description",
                "op.brand_recovery", "op.shortage", "op.unit_price_note"}
_MISSING_MARKERS = ("未查到", "暂无公开", "未披露", "无公开数据", "无可比数据", "未公开", "暂未披露")


def unit_ok(field: str, unit: str) -> bool:
    """字段量纲白名单：没有合法单位的数值不得进入结构化证据。

    例：op.capacity 只接受物理产能单位（P/GW/万吨/万台…），严禁把“投资 59 亿元”当成产能；
    百分比字段必须带 %；单价/成本必须带“元/单位”；头均价值必须带“元/头(吨/箱/TEU)”。
    """
    u = str(unit or "")
    f = str(field or "")
    if f in _TEXT_FIELDS:
        return True
    if f in _PERCENT_FIELDS:
        return "%" in u
    if f == "op.capacity":
        return any(k in u for k in ("万P", "千P", "GW", "GWh", "万吨", "万台", "万套", "万平方米",
                                    "万头", "万辆", "万TEU", "吨", "台", "套")) or u == "P"
    if f == "op.unit_profit":
        return any(k in u for k in ("万元/P", "元/P", "元/头", "万元/头", "元/Wh", "元/kWh", "元/吨",
                                    "元/公斤", "元/kg", "元/辆", "元/台", "元/套"))
    if f in ("op.unit_price", "op.unit_cost", "op.unit_value"):
        return any(k in u for k in ("元/公斤", "元/kg", "元/吨", "元/Wh", "元/kWh", "元/辆", "万元/辆",
                                    "万元/P", "元/P", "元/头", "万元/头", "元/台", "万元/台", "元/套",
                                    "万元/套", "元/箱", "元/TEU", "元/平方米", "元/平米", "元/平"))
    if f == "op.head_value":
        return any(k in u for k in ("元/头", "万元/头", "元/吨", "元/箱", "元/TEU", "元/辆", "万元/辆"))
    if f == "op.volume":
        return any(k in u for k in ("万头", "万吨", "万TEU", "万辆", "万台", "万套", "万P", "万平方米", "GW", "GWh",
                                    "辆", "吨", "台", "套", "箱")) or u == "P"
    if f == "op.total_units":
        return any(k in u for k in ("万辆", "万台", "万套", "万", "亿", "GWh", "MWh"))
    if f in _MONEY_FIELDS:
        return ("亿" in u) or ("万" in u)
    if f in ("op.peer_pe",):
        return "倍" in u
    return bool(u)


def _range_ok(field: str, v) -> bool:
    """百分比字段的合理区间（避免把日期片段/其它百分数当利用率/份额）。"""
    if v is None:
        return False
    f = str(field or "")
    if f in ("op.utilization"):
        return -0.01 <= v <= 150
    if f in ("op.penetration", "op.share", "op.payout_ratio", "op.dividend_yield", "op.provision_coverage"):
        return 0 <= v <= 500 if f == "op.provision_coverage" else 0 <= v <= 100
    if f in ("op.net_margin", "op.nim", "op.npl_ratio", "op.capital_adequacy", "op.segment_growth",
             "op.contract_share"):
        return -100 <= v <= 100
    return True


_PERIOD_RES = [
    re.compile(r"(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"),      # 2026-12-31 / 2026年12月31日
    re.compile(r"(?:19|20)\d{2}\s*[-—~至到]\s*(?:19|20)\d{2}\s*年?"),                 # 2022—2023
    re.compile(r"\d{1,2}\s*[-—~至到]\s*\d{1,2}\s*[月季日周]"),                          # 1—6月 / 7-9月
    re.compile(r"(?:19|20)\d{2}\s*(?:[Hh][12]|[Qq][1-4]|年前?[一二三四]季度|年半年报|年中报|年一季报|年三季报|年报|年度|财年)"),
    re.compile(r"(?:19|20)\d{2}\s*年(?!\s*(?:亿|万|元|吨|头|P|台|辆|套|GW|MW|%|倍|公斤|kg|Wh|家|个))"),
    re.compile(r"(?<![\d.])(?:19|20)\d{2}(?!\s*(?:亿|万|元|吨|头|P|台|辆|套|GW|MW|%|倍|公斤|kg|Wh|家|个|\.\d))"),
    re.compile(r"第?[一二三四]季度|上半年|下半年|年中|年末|月初|月末|日前?"),
    re.compile(r"(?<![\d.%])\d{1,2}\s*月(?:初|末)?(?![\d.%])"),
]
_UNIT_AFTER_YEAR = ("亿", "万", "元", "吨", "头", "P", "台", "辆", "套", "GW", "MW", "%", "倍", "公斤", "kg", "Wh", "家", "个")


def _strip_periods(text: str) -> str:
    """取数前先剥离日期/报告期/年份，避免 2026、-12、1—6月 被解析成经营数值。

    剥离后替换为空格占位；年份后紧跟货币/物理单位（如“2026万辆”）时保留。
    """
    s = str(text or "")
    for i, rx in enumerate(_PERIOD_RES):
        if i in (4, 5):
            # 年份：后面紧跟单位的不剥
            def _repl(m, _i=i):
                nxt = s[m.end():m.end() + 3]
                if any(nxt.startswith(k) for k in _UNIT_AFTER_YEAR):
                    return m.group(0)
                return " "
            s = rx.sub(_repl, s)
        else:
            s = rx.sub(" ", s)
    return s


def _guess_quality(line: str) -> str:
    if any(k in line for k in ("推算", "代理", "估算", "测算")):
        return "derived"
    if any(k in line for k in ("传闻", "据传", "市场消息", "未经证实")):
        return "rumor"
    if any(k in line for k in ("机构预测", "一致预期", "预计", "预测", "研报", "机构")):
        return "estimate"
    if any(k in line for k in ("公告", "年报", "半年报", "季报", "官方", "披露", "公司表示", "官网")):
        return "official"
    return "media"


def _norm_num(text: str):
    s = str(text or "").replace(",", "").replace("−", "-").replace("，", "")
    if not s:
        return None
    try:
        f = float(s)
        return int(f) if f.is_integer() and "." not in s else f
    except ValueError:
        return None


def _canonical_unit(unit: str) -> str:
    u = str(unit or "").strip()
    return {"亿": "亿元", "万": "万", "元": "元", "%": "%", "倍": "倍", "元/kg": "元/公斤"}.get(u, u)


def _normalize_value_unit(field: str, v, unit: str) -> tuple:
    """量纲归一：P→万P、千P→万P、元/P→万元/P；/半年、/月 年化为 /年（仅 op.unit_profit）。"""
    u = str(unit or "")
    f = str(field or "")
    if v is None:
        return v, u
    if f == "op.capacity":
        if u == "P":
            return round(v / 10000.0, 6), "万P"
        if u == "千P":
            return round(v / 10.0, 6), "万P"
        return v, u
    if f == "op.unit_profit":
        per_year = 1.0
        if "/半年" in u:
            per_year = 2.0
        elif "/月" in u and "/年" not in u:
            per_year = 12.0
        if "P" in u:  # 统一为 万元/P/年
            if u.startswith("亿元"):
                v = v * 10000.0
            elif u.startswith("元"):
                v = v / 10000.0
            return round(v * per_year, 6), "万元/P/年"
        return round(v * per_year, 6), u.replace("/半年", "/年").replace("/月", "/年")
    return v, u


def _parse_quantity(rest: str, field: str = "") -> dict:
    """解析数量/区间/单位（先剥离日期/期间），并按字段量纲白名单过滤。

    - 支持 38,000万P、3.34万元/P/年、60~65亿、−1.2亿
    - 只接受 unit_ok(field) 的单位；百分比字段还要求数值在合理区间
    - 找不到合法数值时返回 value=None（调用方记 unanswered）
    """
    s = _strip_periods(str(rest or "")).replace("−", "-").replace("，", ",")
    pat = re.compile(
        rf"([-+]?\d[\d,]*(?:\.\d+)?)\s*(?:(?:~|～|—|至|到)\s*([-+]?\d[\d,]*(?:\.\d+)?))?\s*{_UNIT_PATTERN}?"
    )
    candidates = []
    for m in pat.finditer(s):
        raw = m.group(0).strip()
        low = _norm_num(m.group(1))
        if low is None:
            continue
        high = _norm_num(m.group(2)) if m.group(2) else None
        unit = str(m.group(3) or "").strip()
        # 补 /年 /半年 /月 后缀
        after = s[m.end():m.end() + 4]
        if unit and not re.search(r"/(年|半年|月|季)$", unit):
            sm = re.match(r"/(年|半年|月|季)", after)
            if sm and ("/" in unit or unit in ("万元", "元", "亿元")):
                unit += "/" + sm.group(1)
        if unit and not unit_ok(field, unit):
            continue
        if not unit and field not in _TEXT_FIELDS:
            continue
        if not _range_ok(field, low):
            continue
        # 1990–2035 的四位整数且非货币单位：几乎总是年份而非经营数量（2026万辆 ≠ 销量）
        raw_num = m.group(1)
        if ("," not in raw_num and isinstance(low, int) and 1990 <= low <= 2035
                and unit not in ("亿", "万", "万元", "亿元", "元")):
            continue
        # “亏损 5亿 / 净流出 3亿”取负值
        ctx = s[max(0, m.start(1) - 8):m.start(1)]
        if low > 0 and re.search(r"(亏损|净流出|为负|负值|减少)\s*$", ctx):
            low, high = (-low, None) if high is None else (-high, -low)
        score = 1.0 if unit else 0.0
        if high is not None:
            score += 0.5
        candidates.append((score, -m.start(), low, high, unit, raw))
    if not candidates:
        return {"value": None, "value_num": None, "unit": "", "unit_canonical": "", "values": []}
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    score, _neg, low, high, unit, raw = candidates[0]
    if high is not None:
        low2, unit2 = _normalize_value_unit(field, low, unit)
        high2, _ = _normalize_value_unit(field, high, unit)
        value_num = (float(low2) + float(high2)) / 2.0
        vals = [{"value": low2, "unit": unit2}, {"value": high2, "unit": unit2}]
        value = f"{low2}~{high2}"
    else:
        low2, unit2 = _normalize_value_unit(field, low, unit)
        value, value_num = low2, float(low2)
        vals = [{"value": low2, "unit": unit2}]
    return {
        "value": value, "value_num": value_num, "unit": unit2,
        "unit_canonical": _canonical_unit(unit2), "values": vals,
        "raw_value": raw,
    }


def _parse_period(text: str) -> tuple[str, str, str]:
    s = str(text or "")
    m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        p = f"{y:04d}-{mo:02d}-{d:02d}"
        return p, p, p
    m = re.search(r"(20\d{2})\s*年?\s*(?:Q([1-4])|第?([一二三四])季度|上半年|H1|半年报|中报)", s)
    if m:
        y = m.group(1)
        q = m.group(2)
        cn = m.group(3)
        if q:
            return f"{y}Q{q}", f"{y}-{(int(q)-1)*3+1:02d}-01", f"{y}-{int(q)*3:02d}-28"
        if cn or "上半年" in m.group(0) or "H1" in m.group(0) or "半年" in m.group(0):
            return f"{y}H1", f"{y}-01-01", f"{y}-06-30"
    m = re.search(r"(20\d{2})\s*年?(?:年度|年报|全年)?", s)
    if m:
        return m.group(1), f"{m.group(1)}-01-01", f"{m.group(1)}-12-31"
    m = re.search(r"(20\d{2})", s)
    if m:
        return m.group(1), f"{m.group(1)}-01-01", f"{m.group(1)}-12-31"
    return "", "", ""


def _clean_source_title(x: str) -> str:
    """来源标题：去掉首尾括号/标点/日期，避免把日期或“事实”当来源。"""
    t = re.sub(r"^(?:来源[:：]?|据)", "", str(x or "").strip())
    t = re.sub(r"[\s）)\]】、，。;；|]+$", "", t)
    t = re.sub(r"\s*(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?\s*$", "", t)
    t = re.sub(r"^[（(\[【\s]+", "", t)
    return t.strip()[:120]


def _parse_source_and_formula(rest: str) -> dict:
    parts = [p.strip() for p in re.split(r"[|｜]", str(rest or ""))]
    quality_tag = ""
    if len(parts) >= 2 and any(k in parts[-1] for k in ("事实", "推算", "传闻", "预测", "代理", "公告")):
        quality_tag = parts[-1]
        pipes = parts[:-1]
    else:
        pipes = parts
    source_title = ""
    source_url = ""
    formula_bits = []
    if len(pipes) >= 2:
        fallback_source = ""
        strong_source = ""
        for p in pipes[1:]:
            if not p:
                continue
            if any(k in p for k in ("推算", "代理", "算式", "测算", "估算")):
                formula_bits.append(p)
            elif not re.fullmatch(r"(事实|传闻|预测|公告)", p):
                if fallback_source == "":
                    fallback_source = _clean_source_title(p)
                if (re.search(r"https?://|www\.", p) or
                        any(k in p for k in ("公告", "年报", "半年报", "季报", "官网", "证券", "新闻", "研报",
                                             "时报", "财经", "媒体", "机构", "数据", "统计", "公司", "来源", "披露"))):
                    if strong_source == "":
                        strong_source = _clean_source_title(p)
        source_title = strong_source or fallback_source
        # 来源段里附带网址
        for p in pipes:
            um = re.search(r"https?://\S+", p)
            if um:
                source_url = um.group(0).rstrip("。，,;；")[:300]
                break
    if not source_title:
        sm = re.search(r"(?:来源[:：]?\s*)([^|,，;；]{2,100})", str(rest or ""))
        if sm:
            source_title = _clean_source_title(sm.group(1))
    if pipes:
        first = pipes[0]
        fm = re.search(r"[（(]?\s*(?:推算|测算|估算)[:：]?\s*([^）)|]+)", first)
        if fm:
            formula_bits.append(fm.group(0).strip())
        # 括号内含算式也视作推算
        pm = re.search(r"[（(]([^）)]*[×÷*/][^）)]*)[）)]", first)
        if pm and pm.group(1) not in " ".join(formula_bits):
            formula_bits.append(pm.group(1).strip())
    formula = "；".join(dict.fromkeys(b for b in formula_bits if b))[:200]
    q = _guess_quality(rest)
    if quality_tag:
        if "推算" in quality_tag or "代理" in quality_tag:
            q = "derived" if "推算" in quality_tag or "代理" in quality_tag else q
        elif "传闻" in quality_tag:
            q = "rumor"
        elif "预测" in quality_tag:
            q = "estimate"
        elif "公告" in quality_tag or "事实" in quality_tag:
            q = "official" if "公告" in quality_tag or "年报" in source_title or "半年报" in source_title else "media"
    if q == "media" and any(k in source_title for k in ("公告", "年报", "半年报", "季报", "官网", "公司", "披露")):
        q = "official"
    tier = {"official": "official", "derived": "derived", "estimate": "estimate",
            "media": "media", "rumor": "weak"}.get(q, "unknown")
    return {
        "source_title": source_title, "source_url": source_url, "formula": formula,
        "quality": q, "quality_reason": quality_tag or q, "source_tier": tier,
    }


def extract_evidence(text: str, plan: SearchPlan) -> tuple[list[EvidenceItem], list[str]]:
    """从 research 纯文本抽取 EvidenceItem；保留多期/多来源，质量分级，数值可进 Recipe。

    规则（P0-1）：
    - 先剥离日期/期间再取数；只接受字段量纲白名单内的单位，否则视为未取得
    - 行内含“未查到/未披露/暂无公开…”且没有合法数值 → 记 unanswered，绝不生成条目
    - 纯文本字段（催化/订单/事件进展）保留原文，value_num 不填
    """
    items: list[EvidenceItem] = []
    unanswered: list[str] = []
    lines = [re.sub(r"^\s*[-*•\d.)）、]+\s*", "", l).strip() for l in str(text or "").splitlines()]
    field_by_label = {q.field: q for q in plan.questions}
    for line in lines:
        if not line:
            continue
        # 兼容 [op.xxx] / 【op.xxx】/ op.xxx: 三种字段标签
        m = re.match(r"^(?:[\[【]([^\]】]+)[\]】]|(op\.[a-z_0-9]+)\s*[:：]?)\s*(.*)$", line)
        fld = None
        rest = line
        if m:
            cand = (m.group(1) or m.group(2) or "").strip()
            rest = m.group(3).strip().lstrip("*_ ")
            for q in plan.questions:
                if q.field == cand or cand in q.question or q.field.split(".")[-1] in cand:
                    fld = q.field
                    break
            if fld is None:
                for q in plan.questions:
                    key = q.question[:6]
                    if key and key in cand:
                        fld = q.field
                        break
        if not fld:
            continue
        has_missing_marker = any(k in line for k in _MISSING_MARKERS)
        q_def = field_by_label.get(fld)
        if fld in _TEXT_FIELDS:
            # 文本字段：整行就是“未查到”时记未取得，否则保留原文
            if has_missing_marker and len(re.sub(r"[\s。；;，,.、]", "", rest)) <= 14 or not rest:
                if fld not in unanswered:
                    unanswered.append(fld)
                continue
            meta = _parse_source_and_formula(rest)
            period, p_start, p_end = _parse_period(rest)
            items.append(EvidenceItem(
                field=fld, label=q_def.question[:40] if q_def else fld, value=rest[:200],
                unit="", period=period, source_title=meta["source_title"], source_url=meta["source_url"],
                quality=meta["quality"], formula=meta["formula"], raw_quote=line[:300], confidence=0.45,
                value_num=None, unit_canonical="", period_start=p_start, period_end=p_end,
                source_tier=meta["source_tier"], quality_reason=meta["quality_reason"], values=[],
            ))
            continue
        qty = _parse_quantity(rest, fld)
        if qty["value"] is None:
            # 数值字段没有合法（量纲白名单内）数值：无论是否写了“未查到”，一律记未取得
            if fld not in unanswered:
                unanswered.append(fld)
            continue
        period, p_start, p_end = _parse_period(rest)
        meta = _parse_source_and_formula(rest)
        quality = meta["quality"]
        conf = {"official": 0.85, "derived": 0.65, "estimate": 0.55, "media": 0.45, "rumor": 0.25}.get(quality, 0.4)
        unit = qty["unit"] or (q_def.unit if q_def else "")
        items.append(EvidenceItem(
            field=fld,
            label=q_def.question[:40] if q_def else fld,
            value=qty["value"], unit=unit,
            period=period, source_title=meta["source_title"], source_url=meta["source_url"],
            quality=quality, formula=meta["formula"], raw_quote=line[:300], confidence=conf,
            value_num=qty["value_num"], unit_canonical=qty["unit_canonical"] or _canonical_unit(unit),
            period_start=p_start, period_end=p_end, source_tier=meta["source_tier"],
            quality_reason=meta["quality_reason"], values=qty["values"],
        ))
    # 按 (field, period) 去重：保留质量最高者；同字段多期保留（后续 resolver 取单位匹配的最新）
    rank = {"official": 5, "derived": 4, "estimate": 3, "media": 2, "rumor": 1, "unknown": 0}
    best: dict[tuple, EvidenceItem] = {}
    for it in items:
        key = (it.field, it.period or "")
        cur = best.get(key)
        if cur is None or (rank.get(it.quality, 0), it.confidence) > (rank.get(cur.quality, 0), cur.confidence):
            best[key] = it
    ordered = sorted(best.values(), key=lambda x: (-rank.get(x.quality, 0), x.field, x.period))[:24]
    for i, it in enumerate(ordered, 1):
        it.evidence_id = f"E{i}"
    got = {it.field for it in ordered}
    unanswered = [f for f in unanswered if f not in got]
    for q in plan.questions:
        if q.priority == "critical" and q.field not in got and q.field not in unanswered:
            unanswered.append(q.field)
    return ordered, unanswered


def render_evidence_context(bundle: EvidenceBundle) -> str:
    lines = ["【联网搜索补充（research 模型联网检索，公开信息，非底座数据）】",
             "⚠️ 以下为联网检索线索：引用时须核对日期与出处，传闻/推测须标注“靠猜/公开事实代理”并写入 gaps。",
             "⚠️ 若线索含经营量/单价/成本/产能/份额/TAM/分红/同业PE等数据，必须按作者案例公式构造“作者式数量关系表”"
             "写入 scenarios.cross（逐项列数值+年份+来源+算式），缺失输入写入 gaps。",
             f"【搜索方案】{bundle.plan.playbook_id}；问题字段："
             + ", ".join(q.field for q in bundle.plan.questions)]
    if getattr(bundle, "corrupted", False):
        lines.append("⚠️ 检索文本存在重复/拼接损坏，数值引用前须逐项核对，不能核对的不要写进 cross。")
    if bundle.items:
        lines.append("【结构化证据】")
        for it in bundle.items:
            val = it.value if it.value is not None else it.raw_quote
            extra = []
            if getattr(it, "period", ""):
                extra.append(f"期间={it.period}")
            if getattr(it, "formula", ""):
                extra.append(f"算式={it.formula}")
            if getattr(it, "source_url", ""):
                extra.append(f"链接={it.source_url}")
            lines.append(
                f"- [{getattr(it, 'evidence_id', '') or 'E'}] {it.field}: {val} {it.unit or it.unit_canonical} "
                f"| 质量={it.quality} | 来源={it.source_title or '未注明'} | {'；'.join(extra) or '无算式'}"
            )
    if bundle.unanswered:
        lines.append("【未查到/待核实】" + ", ".join(bundle.unanswered))
    # 原文摘要始终保留：结构化抽取可能漏掉复杂事实（净额法/自有与转租结构/多分部口径），
    # 主估值 LLM 需要看到原文才能写进 traps / segments / cross（限长，数值以上表为准）
    if bundle.cleaned_text:
        lines.append("【检索原文摘要（供核对口径；数值以上面的结构化证据为准）】")
        lines.append(bundle.cleaned_text[:3200])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 缓存 & 调用
# ---------------------------------------------------------------------------
def _cache_dir(config) -> Optional[Path]:
    try:
        if hasattr(config, "resolve_output_dir"):
            d = Path(config.resolve_output_dir()) / "cache" / "search"
        elif hasattr(config, "output"):
            d = Path(config.output.dir) / "cache" / "search"
        else:
            return None
        return d
    except Exception:
        return None


def _cache_file(config, key: str) -> Optional[Path]:
    d = _cache_dir(config)
    if not d:
        return None
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d / (hashlib.sha1(key.encode("utf-8")).hexdigest()[:24] + ".json")
    except Exception:
        return None


def _call_research(config, query: str, max_tokens: int = 2400) -> tuple[str, str, float]:
    from .llm_client import LLMClient
    model = str(getattr(config, "search_model", "") or "research").strip()
    try:
        llm_cfg = dataclasses.replace(
            config.llm, model=model, fallback_models=[], model_schedule=None,
            reasoning_effort="", max_tokens=max_tokens,
            timeout=min(180, int(getattr(config.llm, "timeout", 180) or 180)), max_retries=1,
        )
    except Exception:
        llm_cfg = config.llm
    llm = LLMClient(llm_cfg)
    t0 = time.time()
    text = llm.chat(SEARCH_SYSTEM, query, temperature=0.2, max_tokens=max_tokens)
    return text, model, time.time() - t0


def collect_evidence(config, raw_data: dict, classification: Optional[dict] = None,
                     profile=None, playbook_id: Optional[str] = None,
                     catalyst_notes: str = "", max_chars: int = 4200) -> EvidenceBundle:
    """完整搜索流程：plan → cache → research（≤3 次）→ clean → extract → bundle。

    可用性门槛（P0-1）：清洗后文本 ≥200 字符且未检出拼接损坏才直接采用；损坏文本带
    corrupted 标记供 LLM 核对，且不写缓存（避免把坏结果缓存 24h）。
    """
    from .data_profile import build_profile
    if profile is None:
        profile = build_profile(raw_data)
    plan = build_evidence_plan(profile, classification, playbook_id)
    if catalyst_notes:
        plan.query_text += f"\n已知催化线索：{str(catalyst_notes)[:300]}"
    query = plan.query_text
    cache_key = "|".join([profile.to_cache_key() if hasattr(profile, "to_cache_key") else str(raw_data.get("code")),
                          plan.playbook_id, str(getattr(config, "search_model", "research")),
                          hashlib.sha1(query.encode("utf-8")).hexdigest()])
    cf = _cache_file(config, cache_key)
    if cf and cf.exists():
        try:
            obj = json.loads(cf.read_text(encoding="utf-8"))
            if (obj.get("_schema") == EVIDENCE_SCHEMA_VERSION
                    and time.time() - float(obj.get("_ts") or 0) < 24 * 3600):
                allowed = {f.name for f in dataclasses.fields(EvidenceItem)}
                items = [EvidenceItem(**{k: v for k, v in x.items() if k in allowed})
                         for x in obj.get("items") or [] if isinstance(x, dict)]
                return EvidenceBundle(
                    plan=plan, items=items, unanswered=list(obj.get("unanswered") or []),
                    cleaned_text=obj.get("cleaned") or "", raw_text=obj.get("raw") or "",
                    model=obj.get("model") or "", elapsed_s=0.0, cached=True, query=query,
                )
        except Exception:
            pass
    attempts: list[tuple[bool, int, int, str, str, str, float]] = []
    for attempt in range(3):
        if attempt == 0:
            q = query
        elif attempt == 1:
            q = (query + f"\n\n[搜索重试 ID: {uuid.uuid4().hex[:10]}] 上次返回内容过短或存在重复拼接，"
                 "请完整检索公开经营数据（含具体数字、年份、来源），每条要点只写一次。")
        else:
            q = (query + f"\n\n[搜索重试 ID: {uuid.uuid4().hex[:10]}] 只返回 {min(len(plan.questions), 8)} 条以内要点，"
                 "格式 [字段] 数值+单位+期间 | 年份 | 来源；查不到的字段写“未查到”。")
        try:
            raw_t, model_t, elapsed_t = _call_research(config, q)
        except Exception:
            if attempt < 2:
                logger.warning(f"[evidence] research 调用失败（第 {attempt + 1} 次），重试")
                continue
            if not attempts:
                raise
            break
        cleaned_t = clean_research_text(raw_t, max_chars=max_chars)
        bad_t, note_t = _detect_text_corruption(raw_t)
        attempts.append((not bad_t, len(cleaned_t), attempt, raw_t, cleaned_t, model_t, elapsed_t))
        if len(cleaned_t) >= 200 and not bad_t:
            break
        if bad_t and attempt >= 1 and len(cleaned_t) >= 200:
            # 连续两次都是拼接损坏：多为上游网关系统性问题，再试也只是重复消耗 research 额度；
            # 保留较长的一次并标记 corrupted 供 LLM 核对
            logger.warning(f"[evidence] research 连续 {attempt + 1} 次拼接损坏（方案 {plan.playbook_id}），停止重试")
            break
        logger.warning(
            f"[evidence] research 第 {attempt + 1} 次返回不可用（{len(cleaned_t)} 字符{'，' + note_t if bad_t else ''}，"
            f"方案 {plan.playbook_id}）{'，重试' if attempt < 2 else ''}")
    if not attempts:
        raise RuntimeError("research 未返回任何内容")
    # 优先未损坏的，其次更长的
    best = sorted(attempts, key=lambda t: (t[0], t[1]), reverse=True)[0]
    ok, _, _, raw, cleaned, model, elapsed = best
    corrupted = not ok
    items, unanswered = extract_evidence(cleaned, plan)
    # 定向补查（最多 1 次）：关键字段全部缺失时，仅针对缺失 critical 字段再查一次
    crit = list(plan.critical_fields)
    missing_crit = [f for f in crit if f not in {it.field for it in items}]
    if (crit and len(missing_crit) == len(crit)) and cleaned and not corrupted:
        try:
            prompt2 = (
                query + "\n\n上次检索没有返回以下关键字段："
                + "、".join(missing_crit)
                + "。请只补查这些字段，按 [字段名] 值（单位/期间）| 来源 | 事实/推算 的格式逐条返回；仍查不到写未查到。"
            )
            raw2, model2, elapsed2 = _call_research(config, prompt2)
            cleaned2 = clean_research_text(raw2, max_chars=max_chars)
            bad2, _ = _detect_text_corruption(raw2)
            if cleaned2 and not bad2:
                cleaned = cleaned + "\n" + cleaned2
                raw = raw + "\n" + raw2
                elapsed = max(elapsed, elapsed2)
                model = model2 or model
                items, unanswered = extract_evidence(cleaned, plan)
                logger.info(f"[evidence] 关键字段补查完成（缺 {len(missing_crit)} 个 → 证据 {len(items)} 条）")
        except Exception as _fe:  # noqa: BLE001
            logger.warning(f"[evidence] 关键字段补查失败（保留首轮结果）: {type(_fe).__name__}")
    bundle = EvidenceBundle(plan=plan, items=items, unanswered=unanswered, cleaned_text=cleaned,
                            raw_text=raw, model=model, elapsed_s=round(elapsed, 1), cached=False, query=query,
                            corrupted=corrupted)
    if cf and not corrupted:
        try:
            cf.write_text(json.dumps({
                "_schema": EVIDENCE_SCHEMA_VERSION,
                "_ts": time.time(), "model": model, "raw": raw, "cleaned": cleaned,
                "items": [dataclasses.asdict(it) for it in items], "unanswered": unanswered,
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return bundle
