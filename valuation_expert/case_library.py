# -*- coding: utf-8 -*-
"""作者案例库加载器与 golden 校验器。

数据源：data/seed/author_cases.json
- 作者案例是估值方法准则；原则/语录只作参考
- 每个案例含可执行公式与原文冲突说明；不静默修改原文
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .case_formulas import FORMULA_REGISTRY

logger = logging.getLogger(__name__)

AUTHOR_CASES_FILE = Path(__file__).resolve().parent.parent / "data" / "seed" / "author_cases.json"

_CACHE: Optional[dict] = None


@dataclass(frozen=True)
class AuthorCase:
    id: str
    name: str
    code: str
    year: int
    method_families: tuple[str, ...] = ()
    expected_playbooks: tuple[str, ...] = ()
    formula_keywords: tuple[str, ...] = ()
    required_inputs: tuple[str, ...] = ()
    author_case: str = ""
    author_stated_result: str = ""
    buy_rule: Optional[dict] = None
    status_rule: str = ""
    discrepancy_notes: tuple[str, ...] = ()
    golden: tuple[dict, ...] = ()
    topology: str = ""
    pricing_power: str = ""
    expected_status: str = ""
    expected_actionable_buy: Optional[bool] = None
    expected_safety_discount: Optional[float] = None
    source_ref: str = ""
    target_type: str = "stock"
    # V4 逆向假设思维链（教“怎么找锚/怎么去水分/何时否决”，不是死模板）
    anomaly_trigger: str = ""
    evidence_hunted: str = ""
    assumption_rule: str = ""
    veto_or_exit: str = ""
    feature_vector: tuple = ()
    feature_tags: tuple = ()


def _load_doc() -> dict:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    try:
        _CACHE = json.loads(AUTHOR_CASES_FILE.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"author_cases.json 加载失败: {e}")
        _CACHE = {"cases": [], "supplementary_cases": []}
    return _CACHE


def _to_case(raw: dict) -> AuthorCase:
    return AuthorCase(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        code=str(raw.get("code") or ""),
        year=int(raw.get("year") or 0),
        method_families=tuple(str(x) for x in (raw.get("method_families") or [])),
        expected_playbooks=tuple(str(x) for x in (raw.get("expected_playbooks") or [])),
        formula_keywords=tuple(str(x) for x in (raw.get("formula_keywords") or [])),
        required_inputs=tuple(str(x) for x in (raw.get("required_inputs") or [])),
        author_case=str(raw.get("author_case") or ""),
        author_stated_result=str(raw.get("author_stated_result") or ""),
        buy_rule=raw.get("buy_rule"),
        status_rule=str(raw.get("status_rule") or ""),
        discrepancy_notes=tuple(str(x) for x in (raw.get("discrepancy_notes") or [])),
        golden=tuple(raw.get("golden") or []),
        topology=str(raw.get("topology") or ""),
        pricing_power=str(raw.get("pricing_power") or ""),
        expected_status=str(raw.get("expected_status") or ""),
        expected_actionable_buy=raw.get("expected_actionable_buy"),
        expected_safety_discount=raw.get("expected_safety_discount"),
        source_ref=str(raw.get("source_ref") or ""),
        target_type=str(raw.get("target_type") or "stock"),
        anomaly_trigger=str(raw.get("anomaly_trigger") or ""),
        evidence_hunted=str(raw.get("evidence_hunted") or ""),
        assumption_rule=str(raw.get("assumption_rule") or ""),
        veto_or_exit=str(raw.get("veto_or_exit") or ""),
        feature_vector=tuple(float(x) for x in (raw.get("feature_vector") or []) if isinstance(x, (int, float))) if isinstance(raw.get("feature_vector"), list) else (),
        feature_tags=tuple(str(x) for x in (raw.get("feature_tags") or [])),
    )


def load_cases(include_supplementary: bool = False) -> list[AuthorCase]:
    doc = _load_doc()
    out = [_to_case(x) for x in (doc.get("cases") or []) if isinstance(x, dict)]
    if include_supplementary:
        out += [_to_case(x) for x in (doc.get("supplementary_cases") or []) if isinstance(x, dict)]
    return out


def case_by_code(code: str) -> Optional[AuthorCase]:
    code = str(code)
    for c in load_cases(include_supplementary=True):
        if c.code == code:
            return c
    return None


def case_by_id(case_id: str) -> Optional[AuthorCase]:
    for c in load_cases(include_supplementary=True):
        if c.id == case_id:
            return c
    return None


def _close(actual: Any, expected: Any, tol: float = 0.02) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(_close(actual.get(k), v, tol) for k, v in expected.items())
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(actual) - float(expected)) <= max(tol, abs(float(expected)) * 1e-3)
    return actual == expected


def run_case_golden(case: AuthorCase) -> dict:
    """执行一个案例的全部 golden 算式，返回是否通过/差异明细。"""
    results = []
    ok = True
    for item in case.golden:
        fid = item.get("formula")
        fn = FORMULA_REGISTRY.get(str(fid))
        if fn is None:
            results.append({"formula": fid, "ok": False, "error": "unknown formula"})
            ok = False
            continue
        try:
            out = fn(**(item.get("inputs") or {}))
            actual = out.get("outputs") if isinstance(out, dict) else None
            expected = item.get("expected") or {}
            passed = _close(actual, expected)
            results.append({"formula": fid, "ok": passed, "actual": actual, "expected": expected})
            ok = ok and passed
        except Exception as e:  # noqa: BLE001
            results.append({"formula": fid, "ok": False, "error": f"{type(e).__name__}: {e}"})
            ok = False
    return {"case_id": case.id, "ok": ok and bool(case.golden), "checks": results}
