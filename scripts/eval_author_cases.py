#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""作者案例评估器（Case-First 回归门禁）

用法：
  python scripts/eval_author_cases.py --golden         # 离线：案例公式 golden（不联网，CI 用）
  python scripts/eval_author_cases.py --all            # 联网：底座 → 路由/playbook/Recipe 结构评估
  python scripts/eval_author_cases.py --case 002714    # 单案（默认联网，--golden 则离线）
  python scripts/eval_author_cases.py --all --search   # 额外跑 research 搜索（慢）

口径：
- 公式/买点/口径冲突以 author_cases.json 为准
- 覆盖率拆分为 base / evidence_numeric / planned，不把“计划要搜”算已取得
- 关键词只在结构化 Recipe/formula 中匹配，不在“搜索问题文本”里自证
- 历史案例 year 与当前快照区分，只做方法一致性评估，不拿历史目标价对当前股价
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from valuation_expert.case_library import load_cases, run_case_golden  # noqa: E402


def evaluate_case(case, do_search: bool = False) -> dict:
    from valuation_expert.data_profile import build_profile
    from valuation_expert.playbooks import get_playbook, select_playbook
    from valuation_expert.method_routing import classify
    from valuation_expert.recipes import build_recipe
    from valuation_expert.data_sources import DataFetcher

    code = str(case.code)
    result = {"id": case.id, "code": code, "name": case.name, "year": case.year,
              "expected_playbooks": list(case.expected_playbooks),
              "method_families": list(case.method_families),
              "snapshot_mismatch": case.year and case.year < 2025,
              "ok": False}
    try:
        fetcher = DataFetcher(timeout=15)
        raw = fetcher.fetch_all(code)
        profile = build_profile(raw)
        cls = classify(raw)
        playbook = cls.get("playbook") or ""
        if not playbook:
            playbook = select_playbook(profile, cls)
        pb = get_playbook(playbook)
        evidence = None
        if do_search:
            try:
                from valuation_expert.evidence import collect_evidence
                from valuation_expert.config import load_config
                cfg = load_config()
                evidence = collect_evidence(cfg, raw, classification=cls, profile=profile, playbook_id=playbook)
            except Exception as e:  # noqa: BLE001
                result["search_error"] = f"{type(e).__name__}: {str(e)[:120]}"
        recipe = build_recipe(profile, playbook, raw_data=raw, evidence=evidence, classification=cls)

        # 覆盖率：底座已有 / 证据数值已取得 / 仅计划可补
        req = list(case.required_inputs) or list(pb.required_inputs if pb else ())
        plan_fields = set()
        if pb is not None:
            try:
                from valuation_expert.evidence import build_evidence_plan
                plan_fields = {q.field for q in build_evidence_plan(profile, cls, playbook).questions}
            except Exception:
                pass
        covered_base, covered_ev, planned, missing = [], [], [], []
        for f in req:
            if profile.has(f):
                covered_base.append(f)
            elif evidence is not None and any(
                    getattr(it, "field", None) == f and getattr(it, "value_num", None) is not None
                    for it in getattr(evidence, "items", []) or []):
                covered_ev.append(f)
            elif f in plan_fields:
                planned.append(f)
            else:
                missing.append(f)
        total = len(req) or 1
        formula_blob = " ".join(recipe.formula_steps or []) + " " + (pb.formula if pb else "")
        # 主透镜/辅助透镜 steps 也算公式结构
        for lens in ([recipe.primary_lens] if recipe.primary_lens else []) + list(recipe.lenses or []):
            formula_blob += " " + " ".join(lens.steps or [])
        kw_hits = [k for k in case.formula_keywords if k in formula_blob]
        golden = [run_case_golden(case)] if case.golden else []
        result.update({
            "playbook": playbook, "class": cls.get("company_class"),
            "terminal": bool(cls.get("terminal_growth")),
            "playbook_hit": playbook in result["expected_playbooks"] or playbook in case.method_families,
            "base_coverage": round(len(covered_base) / total, 2),
            "evidence_numeric_coverage": round(len(covered_ev) / total, 2),
            "planned_coverage": round(len(planned) / total, 2),
            "required_coverage": round((len(covered_base) + len(covered_ev)) / total, 2),
            "covered_base": covered_base, "covered_evidence": covered_ev,
            "planned_inputs": planned, "missing_inputs": missing,
            "formula_hits": kw_hits, "formula_ratio": round(len(kw_hits) / max(1, len(case.formula_keywords)), 2),
            "recipe_status": recipe.status, "caps": recipe.scenario_caps,
            "actionable_buy": recipe.actionable_buy,
            "primary_lens": recipe.primary_lens.id if recipe.primary_lens else None,
            "lenses": [x.id for x in recipe.lenses],
            "gaps_count": len(recipe.gaps), "evidence_count": len(recipe.evidence_items),
            "golden_ok": all(g.get("ok") for g in golden) if golden else True,
        })
        result["ok"] = bool(result["playbook_hit"] and result["formula_ratio"] >= 0.5
                           and result["golden_ok"] and result["recipe_status"] in
                           ("reliable", "reference_only", "insufficient_anchor"))
    except Exception as e:  # noqa: BLE001
        result["error"] = f"{type(e).__name__}: {str(e)[:160]}"
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--case", help="代码或 case id")
    ap.add_argument("--golden", action="store_true")
    ap.add_argument("--e2e", action="store_true", help="离线端到端回放（跑 tests/test_driver_case_e2e.py 与 golden）")
    ap.add_argument("--fixture-only", action="store_true")
    ap.add_argument("--search", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    cases = load_cases()
    if args.case:
        cases = [c for c in cases if c.code == str(args.case) or c.id == str(args.case)]
        if not cases:
            print(f"未找到案例: {args.case}")
            return 1

    if args.e2e:
        import subprocess, sys as _sys
        rc1 = subprocess.call([_sys.executable, "-m", "pytest", "-q", "tests/test_driver_case_e2e.py"],
                              cwd=str(Path(__file__).resolve().parent.parent))
        if rc1 != 0:
            print("作者案例 e2e 回放未通过")
            return 1
        args.golden = True
    if args.golden or args.fixture_only:
        checks = [run_case_golden(c) for c in cases]
        bad = [x for x in checks if not x["ok"]]
        out = {"total": len(checks), "pass": len(checks) - len(bad), "bad": bad}
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else
              f"作者案例 golden：{out['pass']}/{out['total']} 通过；bad={[x['case_id'] for x in bad]}")
        return 0 if not bad else 1

    # --all / 默认：联网评估（--case 时只跑单案；无 --all 且无 --case 时提示并跑全量）
    results = [evaluate_case(c, do_search=args.search) for c in cases]
    score = {
        "total": len(results),
        "ok": sum(1 for r in results if r.get("ok")),
        "playbook_hit": sum(1 for r in results if r.get("playbook_hit")),
        "golden_ok": sum(1 for r in results if r.get("golden_ok")),
        "avg_required_coverage": round(sum(r.get("required_coverage", 0) for r in results) / max(1, len(results)), 2),
        "avg_evidence_numeric_coverage": round(sum(r.get("evidence_numeric_coverage", 0) for r in results) / max(1, len(results)), 2),
        "errors": [r.get("id") for r in results if r.get("error")],
    }
    if args.json:
        print(json.dumps({"score": score, "results": results}, ensure_ascii=False, indent=2))
    else:
        print(f"作者案例评估：{score['ok']}/{score['total']} ok；playbook命中 {score['playbook_hit']}/{score['total']}；"
              f"golden {score['golden_ok']}/{score['total']}；base+evidence数值覆盖率均值 {score['avg_required_coverage']}")
        for r in results:
            print(f"- {r.get('name')}({r.get('code')}): playbook={r.get('playbook')} "
                  f"{'✓' if r.get('playbook_hit') else '✗'} cov={r.get('required_coverage')} "
                  f"formula={r.get('formula_hits')}/{len(next((c.formula_keywords for c in cases if c.code == r.get('code')), ()))} "
                  f"status={r.get('recipe_status')} buy={r.get('actionable_buy')} "
                  f"lenses={r.get('lenses')} gaps={r.get('gaps_count')}"
                  + (f" error={r.get('error')}" if r.get("error") else ""))
    return 0 if not score["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
