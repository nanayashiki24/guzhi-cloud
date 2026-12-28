# -*- coding: utf-8 -*-
"""同花顺看点（公司特点）：公司描述 / 主营 / 公司性质 / 标签（申万三级行业、最相关概念等）。

2026-12-28 新增（替代 concept_map 的概念列表——概念很多不相关，看点是公司自身的特点）：
- describe：一句话公司特点（如 中芯国际「全球前二、中国大陆第一的纯晶圆代工企业」）
- base_business：主营
- business_nature：公司性质（私营/国企等）
- tags：申万三级行业、最相关概念、高新企业、海外业务等
主要用于：分类路由（申万三级行业）、估值文本的护城河/溢价归因依据。

端点 `ths_profile_base` 只在 Secret / 本地 config.local.yaml 的 endpoints 中配置，
仓库不出现 URL；未配置时抛错，由 fetch_all 记入 _fetch_errors。
"""
from __future__ import annotations

import logging

from .common import get_json, make_session
from ..endpoints import get

logger = logging.getLogger(__name__)


def fetch_highlight(code: str, session=None) -> dict:
    """返回 {describe, base_business, business_nature, tags, industry_l3, concept_top}"""
    base = str(get("ths_profile_base") or "").strip()
    if not base:
        raise RuntimeError("ths_profile_base 未配置")
    s = session or make_session()
    d = get_json(s, f"{base.rstrip('/')}/{code}/company_base_info.json", params={"v": 1})
    info = None
    if isinstance(d, dict):
        info = d.get("data") if isinstance(d.get("data"), dict) else d
    if not isinstance(info, dict) or not info:
        return {}
    tags: dict[str, list[str]] = {}
    for t in info.get("tags") or []:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").strip()
        vals = t.get("value")
        if not isinstance(vals, list):
            vals = [vals]
        vals = [str(v).strip() for v in vals if v not in (None, "")]
        if name and vals:
            tags[name] = vals
    out = {
        "describe": str(info.get("describe") or "").strip()[:300],
        "base_business": str(info.get("base_business") or "").strip()[:300],
        "business_nature": str(info.get("business_nature") or "").strip()[:40],
        "tags": tags,
    }
    if tags.get("申万三级行业"):
        out["industry_l3"] = tags["申万三级行业"]
    if tags.get("最相关概念"):
        out["concept_top"] = tags["最相关概念"]
    return out
