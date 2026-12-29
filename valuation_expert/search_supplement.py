"""联网搜索补充（research 模型）

2026-12-28 实测：网关的 `codex/gpt-6-luna` 即使传 tools=[web_search] 也明确“无法联网”，
但 `/v1/models` 中的 `research` 模型可真实联网检索，返回带日期/来源的事实（含 2026-12-28 当日指数）。
本模块用于对个股做“作者式估值数据表”补充（经营量/单价/成本/产能/份额/TAM/分红/同业/近期催化），
搜索结果作为 “公开事实代理/非底座数据” 写入 prompt，在 gaps 中标注须核对公告。

2026-12-29 作者案例测试后的优化：
- 按估值方案（classification：C1~C8 / terminal_growth）生成不同的检索字段与推算要求，
  不再所有股票问同一套泛问题；
- 对底座缺口（无年度财务/无分红/无分部/无有息负债明细等）重点补查；
- 允许并要求 research 在官方未披露单位经济时给出“推算/代理值 + 算式/期间/口径”，
  例如 算力净利÷P数 推算单 P 利润、分部收入÷P数 推算单 P 收入。
"""
import dataclasses
import logging
import re
import uuid
from typing import Optional

logger = logging.getLogger(__name__)

SEARCH_SYSTEM = (
    "你是 A 股研究助理，负责联网检索并整理公开信息。"
    "只输出简洁中文纯文本分条列表，不要输出任何 HTML/JSX 组件标签（如 <box>、<badge>、<Link>）、"
    "不要输出 Markdown 表格或代码块。每条必须带日期与来源（媒体名或网址），"
    "并明确区分“有出处的事实”与“市场传闻/推测”。需要推算时写出算式并标“推算/代理”。"
    "内容不重复，总字数控制在 700 字以内。"
)

_TAG_RE = re.compile(r"<[^>]{1,300}>")

# 各估值方案需要 research 优先补齐的字段 + 推算要求（作者案例公式导向）
_CLASS_SPEC = {
    "C1_cycle_price": (
        "近 1-2 年产量/销量/出栏量（及同比）、产品当前价格与近 5 年价格区间/中周期均价、"
        "单位成本/完全成本、头均市值或单吨利润、行业供需/库存/产能",
        "用 (中周期均价−单位成本)×产量 或 产量×头均市值 推算中周期利润；"
        "公司未披露价格时可用行业公开现货/期货价格并注明年份来源；所有推算必须写出算式并标“推算/代理”",
    ),
    "C2_high_debt": (
        "有息负债结构/到期、货币资金与受限资金、经营现金流、归母净利与净资产、"
        "利润还清净负债所需年数、资产处置/抵押情况",
        "按 (市值+有息负债−现金)÷归母净利 或 (市值+总负债−现金−合同负债)÷净利 复核真实 PE",
    ),
    "C3_capacity_driven": (
        "现有产能/算力规模(P)/机柜/产线、在建产能及投产时点、产能利用率、"
        "产品单价/单P价格/单位毛利、在手订单/客户、扩产后产量",
        "若公司只披露分部收入、净利和 P 数/产能，请用 收入÷P数、净利÷P数 推算单P年化收入/利润"
        "（写明期间与口径，标“推算/代理”）；再按 产能/数量×单价×利用率×净利率 推演",
    ),
    "C4_dividend_stable": (
        "近 3 年年度现金分红总额、每股分红、派息率、股息率、未来分红政策/回报规划、"
        "归母净利与自由现金流",
        "用 年度分红总额÷10年期国债收益率 估算类债市值锚，同时用 正常化净利×PE 交叉验证",
    ),
    "C5_event_catalyst": (
        "重组/收购/中标/重大合同/新品获批的公告日期、金额、标的资产、业绩承诺与实施进度",
        "按事件对价/新增利润/股本摊薄估算事件后市值，并与现价比较",
    ),
    "C6_sotp_mixed": (
        "各主营分部的收入、毛利率、净利润/分部利润、资产、增速、在手订单与客户",
        "按各分部收入×可比PE/PS 或 分部利润×PE 加总，并做归母比例与总部费用调整",
    ),
    "C7_growth_endgame": (
        "近 1-2 年销量/出货量/客户数/订单、产能或算力规模、单价/ASP/单位成本、毛利率/净利率、"
        "行业总需求/TAM、渗透率、公司市场份额、供需缺口/缺货量",
        "用 销量×渗透率×份额×单价×净利率 或 出货×单价×毛利率 推算未来 1-2 年利润；"
        "行业空间/份额可用公开研究或公告口径，必须写明年份、来源并标“推算/代理/靠猜”",
    ),
    "C8_bank": (
        "净息差、不良贷款率、拨备覆盖率、关注类贷款、核心一级资本充足率、ROE、每股净资产、"
        "分红与派息率",
        "用 PB×普通股权益 与 ROE/不良率交叉；不得仅用 PE",
    ),
    "C0_general": (
        "近 1-2 年销量/产量/订单、产品均价/ASP、单位成本、毛利率/净利率、"
        "行业空间与市场份额、最近年报/季报营收/归母净利/扣非/经营现金流/净资产/分红、同业 PE/PB",
        "按公司业务选择 销量×单价×净利率、分部加总 或 正常化净利×PE；推算需写算式并标“推算/代理”",
    ),
    "terminal_growth": (
        "行业总需求/TAM、渗透率、公司份额、产能/出货量、单价/ASP、单位成本/毛利率、"
        "供需缺口/缺货量、政策/新品/订单催化（近 6 个月）",
        "用 TAM×份额×单价×净利率 或 出货×单价×毛利率 推三档利润（悲观/中性/乐观）；"
        "所有假设标“靠猜/推算/代理”，并给出可验证指标",
    ),
}


def clean_research_text(text: str, max_chars: int = 1800) -> str:
    """去除 research 模型输出中的 UI 标签/重复行，保留带日期来源的纯文本要点。"""
    t = _TAG_RE.sub("", str(text or ""))
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    lines, seen = [], set()
    for raw in t.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw).strip()
        if not line:
            continue
        # 跳过长段完全重复的行（research 渲染常见整行重复）
        if line in seen:
            continue
        # 跳过与上一行高度重叠的重复残片
        if lines and (line in lines[-1] or lines[-1] in line) and abs(len(line) - len(lines[-1])) < 8:
            continue
        seen.add(line)
        lines.append(line)
    out = "\n".join(lines).strip()
    return out[:max_chars]


def detect_base_gaps(raw_data: dict) -> list[str]:
    """从底座数据判断缺失的关键估值输入（用于让 research 重点补查）。"""
    gaps: list[str] = []
    fin = raw_data.get("finance") or {}
    hl = raw_data.get("highlight") or {}
    if len(fin.get("annual") or []) < 3:
        gaps.append("近3年年度财务")
    if not raw_data.get("dividend"):
        gaps.append("分红记录")
    segs = raw_data.get("segments") or []
    if not segs:
        gaps.append("分部收入/毛利率")
    elif not any(isinstance(s, dict) and s.get("gross_margin") is not None for s in segs):
        gaps.append("分部毛利率")
    if not raw_data.get("forecast"):
        gaps.append("业绩预告/经营指引")
    bal = fin.get("balance") or []
    b0 = bal[0] if bal and isinstance(bal[0], dict) else {}
    if not any(b0.get(k) is not None for k in
               ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y")):
        gaps.append("有息负债明细")
    if not hl.get("describe") and not hl.get("industry_l3"):
        gaps.append("同花顺看点/主营")
    return gaps


def build_search_plan(raw_data: dict, classification: Optional[dict] = None) -> dict:
    """按个股估值方案 + 底座缺口决定搜索字段与推算要求（数据驱动的搜索方案）。"""
    cls = str((classification or {}).get("company_class") or "C0_general")
    terminal = bool((classification or {}).get("terminal_growth"))
    spec_key = "terminal_growth" if terminal else cls
    fields, derive = _CLASS_SPEC.get(spec_key) or _CLASS_SPEC["C0_general"]
    return {
        "class_id": cls,
        "terminal_growth": terminal,
        "spec_key": spec_key,
        "fields": fields,
        "derive": derive,
        "base_gaps": detect_base_gaps(raw_data),
    }


def build_search_query(raw_data: dict, catalyst_notes: str = "",
                       classification: Optional[dict] = None) -> str:
    code = str(raw_data.get("code") or "").strip()
    name = str(raw_data.get("name") or "").strip()
    profile = raw_data.get("profile") or {}
    highlight = raw_data.get("highlight") or {}
    quote = raw_data.get("quote") or {}
    industry = profile.get("industry") or ""
    biz = highlight.get("base_business") or profile.get("main_business") or ""
    desc = highlight.get("describe") or ""
    extra = f" 已知催化线索：{str(catalyst_notes)[:300]}。" if catalyst_notes else ""
    plan = build_search_plan(raw_data, classification)
    gaps_txt = f"\n底座缺少（重点查）：{'、'.join(plan['base_gaps'])}。" if plan["base_gaps"] else ""
    mode_txt = "终局/微利情景法" if plan["terminal_growth"] else plan["class_id"]
    return (
        f"请联网搜索 A 股 {name}（{code}，{industry}，主营：{biz}）的公开经营数据与近 6 个月公开信息。{extra}\n"
        f"本股估值方案：{mode_txt}。该方案最需要的数据：{plan['fields']}。{gaps_txt}\n"
        f"推算要求：{plan['derive']}。\n"
        "同时补充：1) 最近 6 个月公告/订单/中标/项目进展/政策/新品；2) 可比公司名称/代码及 PE/PB；"
        "3) 行业总需求/TAM、渗透率、公司份额、供需缺口（如适用）。\n"
        f"公司看点：{desc[:120]}。\n"
        "要求：按 [日期] 事实/传闻 | 来源（媒体名或网址）列出；官方披露/机构预测/媒体推算分开标注；"
        "推算值必须写算式、期间与口径并标“推算/代理”；查不到的写“未查到”，不要编造。"
        "纯文本分条，不要任何 HTML/JSX 标签。"
    )


def search_stock_context(config, raw_data: dict, catalyst_notes: str = "",
                         classification: Optional[dict] = None,
                         max_chars: int = 4200) -> str:
    """调用 research 模型联网检索个股公开经营数据（失败抛出，由调用方决定是否降级）。"""
    from .llm_client import LLMClient

    model = str(getattr(config, "search_model", "") or "research").strip()
    try:
        llm_cfg = dataclasses.replace(
            config.llm,
            model=model,
            fallback_models=[],
            model_schedule=None,
            reasoning_effort="",
            max_tokens=2400,
            timeout=min(180, int(getattr(config.llm, "timeout", 180) or 180)),
            max_retries=1,
        )
    except Exception:  # noqa: BLE001
        llm_cfg = config.llm

    llm = LLMClient(llm_cfg)
    plan = build_search_plan(raw_data, classification)
    query = build_search_query(raw_data, catalyst_notes, classification)
    cleaned = ""
    for attempt in range(2):
        try:
            q = query if attempt == 0 else (
                query + f"\n\n[搜索重试 ID: {uuid.uuid4().hex[:10]}] 上次返回内容过短，请完整检索公开经营数据（含具体数字、年份、来源）。")
            text = llm.chat(SEARCH_SYSTEM, q, temperature=0.2, max_tokens=2400)
        except Exception:
            if attempt == 0:
                logger.warning("[search] research 调用失败，准备重试一次")
                continue
            raise
        cleaned = clean_research_text(text, max_chars=max_chars)
        if len(cleaned) >= 200:
            return cleaned
        # research 偶发返回过短/拒答（实测 002714 曾只回 136 字符导致搜索数据丢失）：重试一次
        logger.warning(f"[search] research 返回过短（{len(cleaned)} 字符，方案 {plan['spec_key']}），重试一次")
    return cleaned
