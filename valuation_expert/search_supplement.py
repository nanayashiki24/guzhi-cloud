# -*- coding: utf-8 -*-
"""联网搜索补充（兼容包装层）

2026-12-29 重构：核心实现已迁移到 valuation_expert/evidence.py（结构化 SearchPlan/EvidenceItem/EvidenceBundle/缓存）；
本模块保留旧 API（build_search_plan/build_search_query/search_stock_context/clean_research_text/detect_base_gaps），
供现有调用方与测试平滑迁移。
"""
from __future__ import annotations

import logging
from typing import Optional

from .evidence import (  # noqa: F401
    EvidenceBundle, EvidenceItem, SearchPlan, SearchQuestion,
    build_evidence_plan, clean_research_text, collect_evidence, extract_evidence,
    render_evidence_context,
)
from .playbooks import get_playbook, playbook_for_class

logger = logging.getLogger(__name__)


def detect_base_gaps(raw_data: dict) -> list[str]:
    from .data_profile import build_profile
    return build_profile(raw_data).gaps


def build_search_plan(raw_data: dict, classification: Optional[dict] = None,
                      profile=None) -> dict:
    """旧接口：返回与 2026-12-29 前兼容的 dict（spec_key/fields/derive/base_gaps）。"""
    from .data_profile import build_profile
    if profile is None:
        profile = build_profile(raw_data)
    cls = str((classification or {}).get("company_class") or "C0_general")
    terminal = bool((classification or {}).get("terminal_growth"))
    pb_id = (classification or {}).get("playbook") or (
        "GROWTH_TERMINAL" if terminal else playbook_for_class(cls))
    if terminal:
        pb_id = "GROWTH_TERMINAL"
    pb = get_playbook(pb_id) or get_playbook("GENERAL")
    return {
        "class_id": cls,
        "terminal_growth": terminal,
        "spec_key": "terminal_growth" if terminal else cls,
        "playbook": pb.id,
        "fields": pb.search_fields,
        "derive": pb.derive,
        "base_gaps": list(profile.gaps),
    }


def build_search_query(raw_data: dict, catalyst_notes: str = "",
                       classification: Optional[dict] = None) -> str:
    from .data_profile import build_profile
    profile = build_profile(raw_data)
    plan = build_evidence_plan(profile, classification=classification)
    q = plan.query_text
    if catalyst_notes:
        q = q.replace("请联网搜索", f"已知催化线索：{str(catalyst_notes)[:300]}。\n请联网搜索", 1)
    return q


def search_stock_context(config, raw_data: dict, catalyst_notes: str = "",
                         classification: Optional[dict] = None,
                         max_chars: int = 4200) -> str:
    """旧接口：返回清洗后的检索文本（新代码应使用 evidence.collect_evidence 获取结构化 bundle）。"""
    bundle = collect_evidence(config, raw_data, classification=classification,
                              catalyst_notes=catalyst_notes, max_chars=max_chars)
    return bundle.cleaned_text
