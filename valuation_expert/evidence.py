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
        ("op.volume", "近1-2年产量/销量/出栏量/运输量（万头/万吨/万TEU等）及同比", "critical", "", "万头/万吨", False),
        ("op.unit_price", "当前售价与近5年价格区间/中周期均价", "critical", "", "元/公斤", False),
        ("op.unit_cost", "单位成本/完全成本（元/公斤等）", "critical", "", "元/公斤", False),
        ("op.head_value", "头均市值/单吨利润/单箱收入与成本（如有）", "normal", "单箱收入−单箱成本", "元/头", True),
    ],
    "CYCLE_PROFIT": [
        ("op.volume", "近1-2年产量/销量/出栏量（万头等）及同比", "critical", "", "万头", False),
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
        ("op.capacity", "现有产能/算力规模(P)/机柜/产线及在建产能/投产时点", "critical", "", "GW/万P", False),
        ("op.utilization", "产能利用率/利用率假设或实际出租率", "critical", "", "%", True),
        ("op.unit_price", "产品单价/单P价格/单P收入（可由分部收入÷P数推算）", "critical", "分部收入÷P数", "元/Wh或万元/P", True),
        ("op.unit_profit", "单P利润/单位毛利（可由分部净利÷P数推算）", "critical", "分部净利÷P数", "万元/P/年", True),
        ("op.orders", "在手订单/客户/扩产后产量", "normal", "", "", False),
    ],
    "HIGH_DEBT": [
        ("op.debt_structure", "有息负债结构、到期分布、受限资金", "critical", "", "亿元", False),
        ("op.restricted_cash", "货币资金与受限资金", "normal", "", "亿元", False),
        ("op.contract_liab", "合同负债金额与构成", "normal", "", "亿元", False),
        ("op.ocf", "经营现金流/自由现金流", "normal", "", "亿元", False),
    ],
    "EVENT_TARGET": [
        ("op.event_progress", "重组/中标/新品事件公告日期、金额、实施进度", "critical", "", "", False),
        ("op.event_target", "事件满兑现销量/定价/利润目标与证伪信号", "critical", "", "", True),
    ],
    "SOTP": [
        ("op.segment_profit", "各分部收入、毛利率、分部净利润/资产", "critical", "", "亿元", False),
        ("op.segment_growth", "各分部增速/在手订单/客户", "normal", "", "%", False),
        ("op.segment_asset", "各分部资产、资本占用、分部间抵销", "normal", "", "亿元", False),
    ],
    "GROWTH_ANCHOR": [
        ("op.volume", "近1-2年销量/订单/产能/用户数", "normal", "", "", False),
        ("op.unit_price", "单价/ASP/单位成本/毛利率", "normal", "", "", False),
        ("op.market_share", "行业TAM/渗透率/公司市场份额", "normal", "", "%", True),
        ("op.orders", "新签订单/大客户/产能进度", "normal", "", "", False),
    ],
    "GROWTH_TERMINAL": [
        ("op.tam", "行业总需求/TAM、渗透率、公司市场份额", "critical", "TAM×份额", "亿元", True),
        ("op.volume", "产能/出货量/订单及同比", "critical", "", "", False),
        ("op.unit_price", "单价/ASP/单位成本/毛利率/净利率", "critical", "", "", False),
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

    def has(self, field_id: str) -> bool:
        return any(it.field == field_id for it in self.items)

    def summary_items(self) -> list[dict]:
        return [dataclasses.asdict(it) for it in self.items]


def clean_research_text(text: str, max_chars: int = 1800) -> str:
    """去除 research 模型输出中的 UI 标签/重复行，保留带日期来源的纯文本要点。"""
    t = _TAG_RE.sub("", str(text or ""))
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    lines, seen = [], set()
    for raw in t.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw).strip()
        if not line:
            continue
        if line in seen:
            continue
        if lines and (line in lines[-1] or lines[-1] in line) and abs(len(line) - len(lines[-1])) < 8:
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
    raw_qs = _PB_QUESTIONS.get(pb.id) or _PB_QUESTIONS["GENERAL"]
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
        # 底座已有该字段且非缺口时跳过（例如 C4 有 dividend 记录则只补分红总额/政策）
        if field_id in derived_fields and field_id not in ("op.dividend_total",):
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
# 结构化抽取
# ---------------------------------------------------------------------------
def _guess_quality(line: str) -> str:
    if any(k in line for k in ("推算", "代理", "估算", "测算")):
        return "derived"
    if any(k in line for k in ("传闻", "据传", "市场消息", "未经证实")):
        return "rumor"
    if any(k in line for k in ("机构预测", "一致预期", "预计", "预测", "研报", "机构")):
        return "estimate"
    if any(k in line for k in ("公告", "年报", "半年报", "季报", "互易", "官方", "披露", "公司表示")):
        return "official"
    return "media"


def _extract_value_unit(rest: str) -> tuple[Any, str]:
    m = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?\s*(?:%|亿元|亿|万元|万|元/公斤|元/头|元/吨|元/Wh|万元/P|万P|P|GW|GWh|万头|万TEU|倍|元)?", rest)
    if not m:
        return None, ""
    raw = m.group(0).strip()
    num = re.sub(r"[^\d.\-+]", "", raw.replace(",", ""))
    try:
        val = float(num) if "." in num else int(num)
    except ValueError:
        val = raw
    unit = raw[len(num):].strip() if isinstance(val, (int, float)) else ""
    return val, unit


def extract_evidence(text: str, plan: SearchPlan) -> tuple[list[EvidenceItem], list[str]]:
    """从 research 纯文本抽取 EvidenceItem；按字段标签/关键词映射，保留 raw_quote。"""
    items: list[EvidenceItem] = []
    unanswered: list[str] = []
    lines = [re.sub(r"^\s*[-*•\d.)]+\s*", "", l).strip() for l in str(text or "").splitlines()]
    field_by_label = {q.field: q for q in plan.questions}
    for line in lines:
        if not line:
            continue
        m = re.match(r"^\[([^\]]+)\]\s*(.*)$", line)
        fld = None
        rest = line
        if m:
            cand = m.group(1).strip()
            rest = m.group(2).strip()
            for q in plan.questions:
                if q.field == cand or cand in q.question or q.field.split(".")[-1] in cand:
                    fld = q.field
                    break
            if fld is None:
                # 允许 research 使用中文标签；模糊匹配
                for q in plan.questions:
                    key = q.question[:6]
                    if key and key in cand:
                        fld = q.field
                        break
        if "未查到" in line:
            # 对应字段若存在则记 unanswered
            if fld and fld not in unanswered:
                unanswered.append(fld)
            continue
        if not fld:
            continue
        val, unit = _extract_value_unit(rest)
        src = ""
        sm = re.search(r"(?:来源[:：]?\s*|\|\s*)([^|]{2,80})", rest)
        if sm:
            src = sm.group(1).strip()[:80]
        formula = ""
        if any(k in rest for k in ("推算", "代理", "÷", "/")):
            formula = rest[:160]
        items.append(EvidenceItem(
            field=fld, label=field_by_label[fld].question[:40] if fld in field_by_label else fld,
            value=val if val is not None else rest[:160], unit=unit or (field_by_label[fld].unit if fld in field_by_label else ""),
            period="", source_title=src, quality=_guess_quality(rest), formula=formula,
            raw_quote=line[:300], confidence=0.8 if _guess_quality(rest) == "official" else 0.55,
        ))
    # 2026-12-29：按字段去重（official>derived=estimate>media>rumor；同质量取首条），上限 14 条，
    # 防止 research 同一大段重复行被匹配成同一字段 20+ 条噪声。
    rank = {"official": 5, "derived": 4, "estimate": 3, "media": 2, "rumor": 1, "unknown": 0}
    best: dict[str, EvidenceItem] = {}
    for it in items:
        cur = best.get(it.field)
        if cur is None or (rank.get(it.quality, 0), it.confidence) > (rank.get(cur.quality, 0), cur.confidence):
            best[it.field] = it
    items = list(best.values())[:14]
    # 对 critical 字段未出现的记录 unanswered
    got = {it.field for it in items}
    for q in plan.questions:
        if q.priority == "critical" and q.field not in got and q.field not in unanswered:
            unanswered.append(q.field)
    return items, unanswered


def render_evidence_context(bundle: EvidenceBundle) -> str:
    lines = ["【联网搜索补充（research 模型联网检索，公开信息，非底座数据）】",
             "⚠️ 以下为联网检索线索：引用时须核对日期与出处，传闻/推测须标注“靠猜/公开事实代理”并写入 gaps。",
             "⚠️ 若线索含经营量/单价/成本/产能/份额/TAM/分红/同业PE等数据，必须按作者案例公式构造“作者式数量关系表”"
             "写入 scenarios.cross（逐项列数值+年份+来源+算式），缺失输入写入 gaps。",
             f"【搜索方案】{bundle.plan.playbook_id}；问题字段："
             + ", ".join(q.field for q in bundle.plan.questions)]
    if bundle.items:
        lines.append("【结构化证据】")
        for it in bundle.items:
            val = it.value if it.value is not None else it.raw_quote
            lines.append(f"- [{it.field}] {val} {it.unit} | {it.quality} | {it.source_title} | {it.raw_quote[:160]}")
    if bundle.unanswered:
        lines.append("【未查到/待核实】" + ", ".join(bundle.unanswered))
    if bundle.cleaned_text:
        lines.append("【检索原文摘要】")
        lines.append(bundle.cleaned_text)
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
    """完整搜索流程：plan → cache → research（重试）→ clean → extract → bundle。"""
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
            if time.time() - float(obj.get("_ts") or 0) < 24 * 3600:
                items = [EvidenceItem(**x) for x in obj.get("items") or []]
                return EvidenceBundle(
                    plan=plan, items=items, unanswered=list(obj.get("unanswered") or []),
                    cleaned_text=obj.get("cleaned") or "", raw_text=obj.get("raw") or "",
                    model=obj.get("model") or "", elapsed_s=0.0, cached=True, query=query,
                )
        except Exception:
            pass
    cleaned, raw, model, elapsed = "", "", "", 0.0
    items: list[EvidenceItem] = []
    unanswered = list(plan.critical_fields)
    for attempt in range(2):
        try:
            q = query if attempt == 0 else (
                query + f"\n\n[搜索重试 ID: {uuid.uuid4().hex[:10]}] 上次返回内容过短，请完整检索公开经营数据（含具体数字、年份、来源）。")
            raw, model, elapsed = _call_research(config, q)
        except Exception:
            if attempt == 0:
                logger.warning("[evidence] research 调用失败，重试一次")
                continue
            raise
        cleaned = clean_research_text(raw, max_chars=max_chars)
        if len(cleaned) >= 200:
            break
        logger.warning(f"[evidence] research 返回过短（{len(cleaned)} 字符，方案 {plan.playbook_id}），重试一次")
    items, unanswered = extract_evidence(cleaned, plan)
    bundle = EvidenceBundle(plan=plan, items=items, unanswered=unanswered, cleaned_text=cleaned,
                            raw_text=raw, model=model, elapsed_s=round(elapsed, 1), cached=False, query=query)
    if cf:
        try:
            cf.write_text(json.dumps({
                "_ts": time.time(), "model": model, "raw": raw, "cleaned": cleaned,
                "items": [dataclasses.asdict(it) for it in items], "unanswered": unanswered,
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return bundle
