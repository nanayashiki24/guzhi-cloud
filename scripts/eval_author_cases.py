#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""作者案例评估器（Phase 0/5 回归门禁）

用法：
  python scripts/eval_author_cases.py --fixture-only     # 只校验 fixtures（不联网，CI 用）
  python scripts/eval_author_cases.py --all              # 联网拉底座 → profile/playbook/recipe 结构评估
  python scripts/eval_author_cases.py --case 002714      # 单案
  python scripts/eval_author_cases.py --all --search     # 额外跑 research 搜索（慢，需 LLM 配置）

输出现状 scorecard：playbook 命中、required input 覆盖率、recipe 公式/状态/gaps、search 命中（可选）。
只存结构化断言/公开数据，不含语料原文与私人路径。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURES = ROOT / "data" / "seed" / "author_case_fixtures.json"


def load_fixtures() -> list[dict]:
    data = json.loads(FIXTURES.read_text(encoding="utf-8"))
    return list(data.get("cases") or [])


def evaluate_case(case: dict, do_search: bool = False) -> dict:
    from valuation_expert.data_profile import build_profile
    from valuation_expert.playbooks import get_playbook
    from valuation_expert.method_routing import classify
    from valuation_expert.recipes import build_recipe
    from valuation_expert.data_sources import DataFetcher

    code = str(case["code"])
    result = {"id": case.get("id"), "code": code, "name": case.get("name"),
              "expected_playbooks": list(case.get("expected_playbooks") or []), "ok": False}
    try:
        fetcher = DataFetcher(timeout=15)
        raw = fetcher.fetch_all(code)
        profile = build_profile(raw)
        cls = classify(raw)
        playbook = cls.get("playbook") or ""
        if not playbook:
            from valuation_expert.playbooks import select_playbook
            playbook = select_playbook(profile, cls)
        pb = get_playbook(playbook)
        evidence = None
        if do_search:
            try:
                from valuation_expert.evidence import collect_evidence
                from valuation_expert.config import load_config
                cfg = load_config()
                if getattr(cfg, "search_supplement", False) or True:
                    evidence = collect_evidence(cfg, raw, classification=cls, profile=profile, playbook_id=playbook)
            except Exception as e:  # noqa: BLE001
                result["search_error"] = f"{type(e).__name__}: {str(e)[:120]}"
        recipe = build_recipe(profile, playbook, raw_data=raw, evidence=evidence, classification=cls)

        # required input 覆盖率：底座 profile.has / 搜索证据已取到 / 搜索计划可补（op.* 或 plan.fields）
        req = list(case.get("required_inputs") or (pb.required_inputs if pb else ()))
        plan_fields = set()
        if evidence is not None and getattr(evidence, "plan", None):
            plan_fields = {q.field for q in evidence.plan.questions}
        elif pb is not None and any(f.startswith("op.") for f in req):
            # 无搜索时用证据规划器生成字段覆盖判断（不假称已取得）
            try:
                from valuation_expert.evidence import build_evidence_plan
                plan_fields = {q.field for q in build_evidence_plan(profile, cls, playbook).questions}
            except Exception:
                plan_fields = set()
        covered, planned, missing = [], [], []
        for f in req:
            if profile.has(f):
                covered.append(f)
            elif evidence is not None and getattr(evidence, "has", lambda _x: False)(f):
                covered.append(f)
            elif f in plan_fields or (f.startswith("op.") and f in plan_fields):
                planned.append(f)
            else:
                missing.append(f)
        coverage_base = round(len(covered) / len(req), 2) if req else 1.0
        coverage_plan = round((len(covered) + len(planned)) / len(req), 2) if req else 1.0
        formula_blob = " ".join(recipe.formula_steps or []) + " " + (pb.formula if pb else "") + " " + " ".join(q.question for q in (evidence.plan.questions if evidence and evidence.plan else []))
        kw_hits = [k for k in case.get("formula_keywords") or [] if k in formula_blob]
        result.update({
            "playbook": playbook, "class": cls.get("company_class"),
            "terminal": bool(cls.get("terminal_growth")),
            "playbook_hit": playbook in result["expected_playbooks"],
            "required_coverage": coverage_plan, "base_coverage": coverage_base,
            "covered_inputs": covered, "planned_inputs": planned, "missing_inputs": missing,
            "formula_hits": kw_hits, "formula_ratio": round(len(kw_hits) / max(1, len(case.get("formula_keywords") or [])), 2),
            "recipe_status": recipe.status, "caps": recipe.scenario_caps,
            "kpis": recipe.kpis, "gaps_count": len(recipe.gaps),
            "evidence_count": len(recipe.evidence_items),
        })
        result["ok"] = bool(result["playbook_hit"] and coverage_plan >= 0.5 and len(kw_hits) >= 1)
    except Exception as e:  # noqa: BLE001
        result["error"] = f"{type(e).__name__}: {str(e)[:160]}"
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--case", help="只评估指定代码")
    ap.add_argument("--fixture-only", action="store_true")
    ap.add_argument("--search", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    cases = load_fixtures()
    if args.case:
        cases = [c for c in cases if str(c.get("code")) == str(args.case) or c.get("id") == args.case]
    if args.fixture_only:
        required = {"id", "code", "expected_playbooks", "formula_keywords", "required_inputs"}
        bad = [c.get("id") for c in cases if not required.issubset(c.keys())]
        print(json.dumps({"fixtures": len(cases), "bad": bad}, ensure_ascii=False))
        return 0 if not bad else 1

    results = [evaluate_case(c, do_search=args.search) for c in cases]
    score = {
        "total": len(results),
        "ok": sum(1 for r in results if r.get("ok")),
        "playbook_hit": sum(1 for r in results if r.get("playbook_hit")),
        "avg_required_coverage": round(sum(r.get("required_coverage", 0) for r in results) / max(1, len(results)), 2),
        "errors": [r.get("id") for r in results if r.get("error")],
    }
    if args.json:
        print(json.dumps({"score": score, "results": results}, ensure_ascii=False, indent=2))
    else:
        print(f"作者案例评估：{score['ok']}/{score['total']} ok；playbook命中 {score['playbook_hit']}/{score['total']}；"
              f"required覆盖率均值 {score['avg_required_coverage']}")
        for r in results:
            print(f"- {r.get('name')}({r.get('code')}): playbook={r.get('playbook')} "
                  f"{'✓' if r.get('playbook_hit') else '✗'} cov={r.get('required_coverage')} "
                  f"formula={r.get('formula_hits')}/{len(r.get('formula_keywords') or [])} "
                  f"status={r.get('recipe_status')} gaps={r.get('gaps_count')}"
                  + (f" error={r.get('error')}" if r.get("error") else ""))
    return 0 if not score["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
