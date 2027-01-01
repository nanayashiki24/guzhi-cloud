# -*- coding: utf-8 -*-
"""同构实战案例检索（纯 Python，0 LLM）：按商业拓扑与定价权而非申万行业匹配案例卡。"""
from __future__ import annotations

from typing import Optional

from .case_library import load_cases

# topology / pricing_power → 典型案例 ID（仅作精排先验权重，最终以打分排序）
_TOPO_CASE_BOOST = {
    "T1": ["muyuan_2023", "litong_2026", "penghui_2025", "tianqi_2022", "xinwufeng_2023", "luxshare_2021"],
    "T2": [],
    "T3": [],
    "T4": ["cambricon_2025", "baic_2024"],
    "T5": ["yili_2023", "luxshare_2021", "tianqi_2022"],
    "T6": ["shuangxing_2024", "sensetime_2024", "guosheng_2024"],
    "BRIDGE": ["nanji_2022", "changan_2024", "vanke_2024", "gree"],
}

_PP_CASE_BOOST = {
    "monopoly_brand": ["yili_2023"],
    "differentiated_leader": ["luxshare_2021", "penghui_2025", "litong_2026", "shenghong_2025"],
    "toll_spread_processor": ["cosco_special_2024", "tianqi_2022"],
    "oem_contract_mfg": ["luxshare_2021"],
    "commodity_cyclical": ["muyuan_2023", "tianqi_2022", "xinwufeng_2023", "cosco_2021"],
    "scarce_frontier": ["cambricon_2025"],
}


def retrieve_cases(topology_hint: str = "", pricing_power_hint: str = "",
                   loss_hint: bool = False, high_debt_hint: bool = False, top_k: int = 2) -> list:
    cases = load_cases()
    scores: dict[str, int] = {}
    for t, ids in _TOPO_CASE_BOOST.items():
        for rank, cid in enumerate(ids):
            scores[cid] = scores.get(cid, 0) + (18 - rank * 2 if t == topology_hint else 0)
    for pp, ids in _PP_CASE_BOOST.items():
        for rank, cid in enumerate(ids):
            if pp == pricing_power_hint:
                scores[cid] = scores.get(cid, 0) + (12 - rank)
    if loss_hint:
        for c in cases:
            if c.topology in ("T6", "T4"):
                scores[c.id] = scores.get(c.id, 0) + 8
            if c.id in ("sensetime_2024", "shuangxing_2024", "cambricon_2025"):
                scores[c.id] = scores.get(c.id, 0) + 6
    if high_debt_hint:
        scores["vanke_2024"] = scores.get("vanke_2024", 0) + 8
        scores["gree"] = scores.get("gree", 0) + 6
    ranked = sorted(cases, key=lambda c: (-scores.get(c.id, 0), c.id))
    # 同结构优先：保证最高分的两个不同案例
    picked = []
    for c in ranked:
        if scores.get(c.id, 0) <= 0 and len(picked) >= 1:
            break
        if c.target_type != "stock":
            continue
        picked.append(c)
        if len(picked) >= top_k:
            break
    return picked[:top_k]


def format_case_cards(cases: list, max_chars: int = 1500) -> str:
    lines = ["【最同构实战案例（拓扑/定价权匹配，作建模参照；与本案底座事实冲突时以本案事实为准）】"]
    for c in cases:
        kw = "、".join(c.formula_keywords[:5])
        br = c.buy_rule or {}
        buy_txt = f"买点规则：{br.get('type')} 折扣/区间 {br.get('discount') or br.get('buy_mcap_range_yi') or br.get('buy_price_yuan_low')}" if br else "原文未给机械买点"
        disc = "；".join(c.discrepancy_notes[:1])[:80]
        lines.append(f"- {c.name}（{c.topology}/{c.pricing_power}）：{c.author_case[:160]} | 结果：{c.author_stated_result[:110]} | {buy_txt}")
        if disc:
            lines.append(f"  口径注意：{disc} | 关键词：{kw}")
    out = "\n".join(lines)
    return out[:max_chars]
