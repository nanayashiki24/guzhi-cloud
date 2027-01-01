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
    method_family: str = ""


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
                method_family=str(raw.get("method_family") or pid),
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
    """Case-First Playbook 选择（规则画像 + 分类结果 + 案例护栏）。

    优先级不是行业关键词堆叠，而是作者案例覆盖关系：
    银行 → 地产含债 → 代工 → 事件 → 周期（按是否有正盈利/行业分）
    → 产能/需求空间 → 成长/终局 → 分红 → SOTP → 高负债 → 兜底。
    没有可验证锚（轻资产高 PB 亏损、无利润/硬资产）→ INSUFFICIENT，不再塞 ASSET_FLOOR。
    """
    cls = str((classification or {}).get("company_class") or "")
    terminal = bool((classification or {}).get("terminal_growth"))
    d = getattr(profile, "derived", {}) if profile is not None else {}
    text = getattr(profile, "industry_text", "") if profile is not None else ""
    cap_int = bool((classification or {}).get("capital_intensive")) or bool(d.get("capital_intensive"))
    mcap = d.get("market_cap") or 0
    ttm_np = d.get("ttm_net_profit")
    pos_avg = d.get("recent4_positive_avg")
    kw = d.get("industry_keywords_hit") or {}
    is_bank = bool(kw.get("bank")) or cls == "C8_bank" or ("银行" in text and "非银" not in text and "非银行" not in text)
    shipping = any(k in text for k in ("航运", "海运", "集运", "港口", "运价"))
    farming = any(k in text for k in ("养殖", "生猪", "饲养", "农林牧渔", "禽", "饲料"))
    battery_ev = any(k in text for k in ("电池", "锂电", "新能源车", "动力电池", "储能"))

    if is_bank or cls == "C8_bank":
        return "BANK_PB"
    if d.get("is_developer") or d.get("developer_flag"):
        return "HIGH_DEBT"
    if terminal:
        return "GROWTH_TERMINAL"
    if d.get("contract_mfg") and cls not in ("C5_event_catalyst",):
        # 立讯案例：代工 10-15PE，先于 C2/C7 高负债与成长叙事
        return "CONTRACT_MFG"
    if cls == "C5_event_catalyst":
        return "EVENT_TARGET"
    if cls == "C1_cycle_price":
        if shipping:
            return "CYCLE_PB"
        if farming:
            # 无单位经济证据前先给正常化盈利骨架；搜索到量价后由 reselect_after_evidence 升 CYCLE_UNIT
            return "CYCLE_PROFIT"
        if ttm_np is not None and ttm_np > 0:
            return "CYCLE_PROFIT"
        if ttm_np is not None and ttm_np <= 0 and pos_avg:
            return "CYCLE_PROFIT"
        return "CYCLE_PB"
    if cls == "C3_capacity_driven" or (
            d.get("capacity_driven") and (d.get("capex_expansion") or cap_int)):
        if battery_ev and mcap >= 1000:
            return "GROWTH_VOLUME"
        return "CAPACITY_UNIT"
    if cls == "C7_growth_endgame":
        if cap_int:
            return "CAPITAL_INTENSIVE_PB"
        if battery_ev and mcap >= 1000:
            return "GROWTH_VOLUME"
        return "GROWTH_ANCHOR"
    if cls == "C4_dividend_stable":
        return "DIVIDEND_BOND"
    if cls == "C6_sotp_mixed":
        # 分部加总必须有正利润口径可对照（Recipe 层还会做分部利润/TTM 净利量级门禁）
        return "SOTP" if ((d.get("segment_count") or 0) >= 2 and ttm_np is not None and ttm_np > 0) else "GENERAL"
    if cls == "C2_high_debt":
        return "HIGH_DEBT"
    # C0 / 未分类：按作者案例的“有数据才算，没有就不参与”
    if d.get("consumer_brand") and (d.get("dividend_yield") or 0) >= 3:
        return "DIVIDEND_BOND"
    if d.get("liquidation_eligible") and d.get("profit_anchor_broken"):
        return "ASSET_FLOOR"
    if ttm_np is not None and ttm_np <= 0:
        auto_growth = any(k in text for k in ("汽车", "新能源车", "智能驾驶", "华为汽车", "机器人"))
        if mcap >= 500 and (d.get("strategic_growth") or auto_growth):
            return "REVERSE_PE"
        # 高 PB 轻资产亏损股：不套资产底，也不硬拍 PE/SOTP
        if not d.get("liquidation_eligible"):
            return "INSUFFICIENT"
        return "ASSET_FLOOR"
    if (ttm_np is not None and ttm_np > 0 and (d.get("segment_count") or 0) >= 2
            and (d.get("segment_gross_margin_spread") or 0) >= 15):
        return "SOTP"
    if ttm_np is not None and ttm_np > 0:
        return "GENERAL"
    return "INSUFFICIENT"


def reselect_after_evidence(profile, playbook_id: str, evidence) -> str:
    """搜索证据回来后的有限升级：只做有案例依据的升级，不随意改主方法。"""
    pid = str(playbook_id or "")
    if evidence is None:
        return pid
    fields = set()
    for it in getattr(evidence, "items", []) or []:
        if getattr(it, "value", None) is not None and getattr(it, "quality", "") in ("official", "formal", "derived"):
            fields.add(str(getattr(it, "field", "")))
    has_unit = bool({"op.volume", "op.unit_price", "op.unit_cost"} & fields)
    if pid in ("CYCLE_PROFIT", "CYCLE_PB") and has_unit:
        return "CYCLE_UNIT"
    if pid == "GENERAL" and {"op.capacity", "op.unit_price"} <= fields:
        return "CAPACITY_UNIT"
    if pid == "GENERAL" and {"op.profit_base"} & fields:
        return "GROWTH_TERMINAL" if (getattr(profile, "derived", {}) or {}).get("strategic_growth") else "GENERAL"
    return pid
