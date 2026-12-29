# -*- coding: utf-8 -*-
"""作者案例驱动估值 Playbook 注册表（单一规则源）

data/seed/playbooks.json 是唯一配置源；本模块只做加载与选择：
- get_playbook(id) / all_playbooks()
- select_playbook(profile, classification)：把分类结果（C0-C8/terminal）映射为具体 Playbook
  （例如 C1 下分 CYCLE_PROFIT / CYCLE_PB / CYCLE_UNIT；C7 下分 GROWTH_ANCHOR /
  CAPITAL_INTENSIVE_PB / GROWTH_TERMINAL）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

PLAYBOOKS_FILE = Path(__file__).resolve().parent.parent / "data" / "seed" / "playbooks.json"


@dataclass(frozen=True)
class Playbook:
    id: str
    name: str
    legacy_class: str
    description: str
    required_inputs: tuple[str, ...]
    search_fields: str
    derive: str
    formula: str
    scenario_rule: str
    buy_discount: float
    status_rule: str
    validator_rules: tuple[str, ...]
    author_cases: tuple[str, ...]


_CACHE: dict[str, Playbook] | None = None


def _load() -> dict[str, Playbook]:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    out: dict[str, Playbook] = {}
    try:
        data = json.loads(PLAYBOOKS_FILE.read_text(encoding="utf-8"))
        for pid, raw in (data.get("playbooks") or {}).items():
            if not isinstance(raw, dict):
                continue
            out[pid] = Playbook(
                id=pid,
                name=str(raw.get("name") or pid),
                legacy_class=str(raw.get("legacy_class") or "C0_general"),
                description=str(raw.get("description") or ""),
                required_inputs=tuple(str(x) for x in (raw.get("required_inputs") or [])),
                search_fields=str(raw.get("search_fields") or ""),
                derive=str(raw.get("derive") or ""),
                formula=str(raw.get("formula") or ""),
                scenario_rule=str(raw.get("scenario_rule") or ""),
                buy_discount=float(raw.get("buy_discount") or 0.9),
                status_rule=str(raw.get("status_rule") or ""),
                validator_rules=tuple(str(x) for x in (raw.get("validator_rules") or [])),
                author_cases=tuple(str(x) for x in (raw.get("author_cases") or [])),
            )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"playbooks.json 加载失败: {e}")
    _CACHE = out
    return out


def all_playbooks() -> dict[str, Playbook]:
    return dict(_load())


def get_playbook(playbook_id: str) -> Optional[Playbook]:
    return _load().get(str(playbook_id or ""))


def playbook_for_class(company_class: str) -> str:
    """业务分类的默认 Playbook（无个股画像时的兼容映射）。"""
    mapping = {
        "C1_cycle_price": "CYCLE_PB",
        "C2_high_debt": "HIGH_DEBT",
        "C3_capacity_driven": "CAPACITY_UNIT",
        "C4_dividend_stable": "DIVIDEND_BOND",
        "C5_event_catalyst": "EVENT_TARGET",
        "C6_sotp_mixed": "SOTP",
        "C7_growth_endgame": "GROWTH_ANCHOR",
        "C8_bank": "BANK_PB",
        "C0_general": "GENERAL",
    }
    return mapping.get(str(company_class or ""), "GENERAL")


def select_playbook(profile, classification: Optional[dict] = None) -> str:
    """基于底座画像 + 分类结果选具体 Playbook。

    profile 可为 data_profile.StockProfile 或 None；classification 可为 method_routing/llm_router 结果。
    """
    cls = str((classification or {}).get("company_class") or "")
    terminal = bool((classification or {}).get("terminal_growth"))
    d = getattr(profile, "derived", {}) if profile is not None else {}
    cap_int = bool((classification or {}).get("capital_intensive")) or bool(d.get("capital_intensive"))

    if terminal or (cls == "C7_growth_endgame" and terminal):
        return "GROWTH_TERMINAL"
    if cls == "C1_cycle_price":
        ttm_np = d.get("ttm_net_profit")
        pos_avg = d.get("recent4_positive_avg")
        if ttm_np is not None and ttm_np <= 0 and pos_avg:
            return "CYCLE_PROFIT"
        # 有周期行业且有量价证据时由 recipe/evidence 决定是否用 CYCLE_UNIT；默认 PB 分位
        return "CYCLE_PB"
    if cls == "C7_growth_endgame":
        return "CAPITAL_INTENSIVE_PB" if cap_int else "GROWTH_ANCHOR"
    if cls == "C0_general":
        if d.get("profit_anchor_broken") and (d.get("parent_equity") or 0) > 0:
            return "ASSET_FLOOR"
        return "GENERAL"
    pid = playbook_for_class(cls)
    return pid if get_playbook(pid) else "GENERAL"
