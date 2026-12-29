"""联网搜索补充（research 模型）

2026-12-28 实测：网关的 `codex/gpt-6-luna` 即使传 tools=[web_search] 也明确“无法联网”，
但 `/v1/models` 中的 `research` 模型可真实联网检索，返回带日期/来源的事实（含 2026-12-28 当日指数）。
本模块用于对终局反推/微利股做“最近公开信息”补充（订单、业绩、行业催化、市场预期），
作为 catalyst_notes 的自动来源（显式 --catalyst-file 优先）。

注意：research 输出可能夹带 UI/JSX 标签与重复片段，clean_research_text 负责清洗；
它只作为“公开事实线索”，须在 prompt/gaps 中标注“联网搜索补充/非底座数据/靠猜”。
"""
import dataclasses
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

SEARCH_SYSTEM = (
    "你是 A 股研究助理，负责联网检索并整理公开信息。"
    "只输出简洁中文纯文本分条列表，不要输出任何 HTML/JSX 组件标签（如 <box>、<badge>、<Link>）、"
    "不要输出 Markdown 表格或代码块。每条必须带日期与来源（媒体名或网址），"
    "并明确区分“有出处的事实”与“市场传闻/推测”。内容不重复，总字数控制在 600 字以内。"
)

_TAG_RE = re.compile(r"<[^>]{1,300}>")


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


def build_search_query(raw_data: dict, catalyst_notes: str = "") -> str:
    code = str(raw_data.get("code") or "").strip()
    name = str(raw_data.get("name") or "").strip()
    profile = raw_data.get("profile") or {}
    highlight = raw_data.get("highlight") or {}
    quote = raw_data.get("quote") or {}
    industry = profile.get("industry") or ""
    biz = highlight.get("base_business") or profile.get("main_business") or ""
    desc = highlight.get("describe") or ""
    extra = f" 已知催化线索：{str(catalyst_notes)[:300]}。" if catalyst_notes else ""
    return (
        f"请联网搜索 A 股 {name}（{code}，{industry}，主营：{biz}）的公开经营数据与近 6 个月公开信息。{extra}\n"
        "请按“作者式估值数据表”尽量找可量化的数字、年份/季度和来源：\n"
        "1) 经营量：近 1-2 年销量/产量/出栏量/交付量/订单量/产能/算力规模(P)/门店数等及同比；\n"
        "2) 单位经济：均价/ASP/单P收入/单车电池价值/头均市值/吨价、单位成本、毛利率、净利率；\n"
        "3) 行业空间：行业总需求/销量/TAM、渗透率、公司市场份额、供需缺口/缺货量；\n"
        "4) 财务：最近年报/季报营收、归母净利、扣非、经营现金流、净资产、净负债、分红金额与派息率；\n"
        "5) 同业：可比公司名称/代码及其 PE/PB；\n"
        "6) 近期催化：近 6 个月公告、订单/中标、项目进展、政策/新品。\n"
        f"公司看点：{desc[:120]}。\n"
        "要求：每条按 [日期] 事实/传闻 | 来源 列出；官方披露/机构预测/媒体推算分开标注；"
        "查不到的写“未查到”，不要编造。纯文本分条，不要任何 HTML/JSX 标签。"
    )


def search_stock_context(config, raw_data: dict, catalyst_notes: str = "",
                         max_chars: int = 2000) -> str:
    """调用 research 模型联网检索个股近期公开信息（失败抛出，由调用方决定是否降级）。"""
    from .llm_client import LLMClient

    model = str(getattr(config, "search_model", "") or "research").strip()
    try:
        llm_cfg = dataclasses.replace(
            config.llm,
            model=model,
            fallback_models=[],
            model_schedule=None,
            reasoning_effort="",
            max_tokens=1800,
            timeout=min(180, int(getattr(config.llm, "timeout", 180) or 180)),
            max_retries=1,
        )
    except Exception:  # noqa: BLE001
        llm_cfg = config.llm

    llm = LLMClient(llm_cfg)
    query = build_search_query(raw_data, catalyst_notes)
    text = llm.chat(SEARCH_SYSTEM, query, temperature=0.2, max_tokens=1800)
    return clean_research_text(text, max_chars=max_chars)
