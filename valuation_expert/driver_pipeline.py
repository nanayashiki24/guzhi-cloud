# -*- coding: utf-8 -*-
"""DriverTree 估值主流程（Phase 6）。

串起：公告/底座直提 → 同构案例检索 → LLM 主营解构 → 动态定向证据（公告优先/按需联网+引文核验）→
底座与证据回填 → 隐含假设审计 → Python 算术树求值与 5 透镜 → 主 LLM 写正文 → 程序强写 caps/levels/zones/新字段 → 审计落盘。

所有算术 100% Python 完成；LLM 只提议解构草图与撰写解释文本。
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import time
import uuid
from typing import Any, Optional

from . import formula_engine as fe
from .assumption_auditor import audit_blueprint
from .case_retriever import format_case_cards, retrieve_cases
from .deconstructor import deconstruct, resolve_assumptions
from .dynamic_evidence import collect_dynamic_evidence
from .forensics import compute_forensics
from .prompts import build_driver_system_prompt, build_driver_user_prompt
from .recipes import apply_caps_to_data
from .text_sanitize import enforce_banned_clean, sanitize_public_text, sanitize_tree
from .validator import Validator
from .batch_runner import apply_author_buy_levels, apply_peer_fields, normalize_data_timestamp

logger = logging.getLogger(__name__)


def _f(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except Exception:  # noqa: BLE001
        return None


def _build_driver_main_rows(recipe, bp: dict, eval_out: dict, shares: float) -> list[dict]:
    """构造符合 main 契约的数字行（单位亿元，total=sum 非 total 行）。"""
    units = bp.get("business_units") or []
    details = eval_out.get("scenario_details") or {}
    rows = []
    # 用三档口径：由于 scenario_details[s]["units"] 已按情景保存了各单元值，直接用算好的单元值
    unit_ids = [u.get("id") for u in units if u.get("topology") != "T6"]
    for idx, uid in enumerate(unit_ids[:4]):
        u = next((x for x in units if x.get("id") == uid), {})
        vals = {}
        for s, key in (("bear", "bear"), ("base", "base"), ("bull", "bull")):
            u_list = (details.get(s) or {}).get("units") or []
            rec = next((r for r in u_list if r.get("id") == uid), None)
            v = None
            if rec:
                v = rec.get("profit_yi") if rec.get("profit_yi") is not None else rec.get("mcap_yi")
            vals[key] = v
        if all(isinstance(vals[k], (int, float)) for k in ("bear", "base", "bull")) and (vals["bear"] != 0 or vals["base"] != 0):
            # 若为 profit 口径而非 mcap 口径，总数值会远小于 caps（总市值）。Validator 只要求分部加总与 total 一致，caps 与 total 在 legacy 检查里要求一致——
            # 为避免 main 行语义混淆，主表第一行直接写“主透镜市值口径”与 caps 对齐，辅助分部利润信息放 cross。
            pass
    # 清晰且与 caps 严格对齐：第一行给主透镜三档市值，若存在负向桥接/少数股东调整可写第二行调整额，再 total 对齐
    caps = recipe.scenario_caps
    if not caps:
        # 无 caps（insufficient）：用现价占位 1 行数字（由 _ensure_insufficient_structure 处理）
        return []
    base_cap, low_cap, high_cap = float(caps["baseCap"]), float(caps["bearCap"]), float(caps["bullCap"])
    # 调整项桥（非利润口径时不强行拆分部避免加总不一致，直接整体主行）
    row_main = {
        "name": str(bp.get("title") or "主透镜情景市值")[:36],
        "bear": round(low_cap, 2), "base": round(base_cap, 2), "bull": round(high_cap, 2),
    }
    row_total = {
        "name": "归母口径加总", "bear": round(low_cap, 2), "base": round(base_cap, 2), "bull": round(high_cap, 2), "total": True,
    }
    return [row_main, row_total]


def run_driver_pipeline(engine, code: str, raw_data: dict, data_context: str,
                        peer_data: list, peers_context: str,
                        auto_fix: bool = True, prep: Optional[dict] = None) -> tuple[bool, dict, list[str]]:
    """执行完整 driver_tree 估值并落盘（返回 success, data, errors）。"""
    from .batch_runner import _ensure_insufficient_structure
    from .thesis_tracker import record_and_review

    t_start = time.time()
    code = str(code).zfill(6)
    errors: list[str] = []
    cfg = engine.config

    # 1. 画像 + 财务体检
    from .data_profile import build_profile
    try:
        profile = build_profile(raw_data, peer_data=peer_data)
    except Exception as e:  # noqa: BLE001
        profile = None
        logger.warning(f"[{code}] 画像构建异常: {type(e).__name__}")
    forensics = compute_forensics(raw_data, profile)

    # 2. 预检索 Top2 同构案例（先用宽先验，解构后再精排一次卡片）
    init_cases = retrieve_cases(topology_hint="", pricing_power_hint="",
                                loss_hint=(forensics.get("ttmNetProfit") or 0) <= 0,
                                high_debt_hint=bool(forensics.get("debtRiskFlag")), top_k=2)
    init_cards = format_case_cards(init_cases)

    # 3. LLM 主营解构（使用独立低推理强度 client；共享限流组）
    import dataclasses as _dc
    from .llm_client import LLMClient
    try:
        dcfg = _dc.replace(cfg.llm, reasoning_effort="low", max_tokens=3200,
                           timeout=min(90, int(cfg.llm.timeout or 90)))
    except Exception:
        dcfg = cfg.llm
    decon_llm = LLMClient(dcfg)
    t_d = time.time()
    bp_raw, d_calls, d_warns = deconstruct(raw_data, profile, forensics, init_cards, decon_llm)
    logger.info(f"[{code}] 解构完成（{time.time()-t_d:.1f}s，调用 {d_calls} 次）：title={bp_raw.get('title')} "
                f"units={[(u.get('name'), u.get('topology'), u.get('pricing_power')) for u in bp_raw.get('business_units', [])]}")

    # 4. 动态定向证据（本地公告直提优先，缺才联网；联网受 config.search_supplement 控制）
    search_enabled = bool(getattr(cfg, "search_supplement", False))
    ev_map, ev_meta = collect_dynamic_evidence(cfg, raw_data, bp_raw, search_enabled=search_enabled)
    # 把 missing_ids 标记到变量上
    for u in bp_raw.get("business_units") or []:
        for v in u.get("variables") or []:
            if v["id"] in set(ev_meta.get("missing_ids") or []):
                v["searched_missing"] = True

    # 5. 回填解析 + 二次精排案例（若解构拓扑明确）
    resolved_bp, run_rate_hints, res_notes = resolve_assumptions(bp_raw, profile, forensics, raw_data, ev_map)
    tops = [u.get("topology") for u in resolved_bp.get("business_units") or []]
    pps = [u.get("pricing_power") for u in resolved_bp.get("business_units") or []]
    cases2 = retrieve_cases(topology_hint=(tops[0] if tops else ""),
                            pricing_power_hint=(pps[0] if pps else ""),
                            loss_hint=(forensics.get("ttmNetProfit") or 0) <= 0,
                            high_debt_hint=bool(forensics.get("debtRiskFlag")), top_k=2)
    cards_txt = format_case_cards(cases2)

    # 6. 审计 + Python 求值
    audit = audit_blueprint(resolved_bp, forensics, profile=profile, raw_data=raw_data)
    resolved_bp = audit["blueprint"]
    if resolved_bp.get("pe") and audit.get("status") == "reliable" and audit.get("safety_discount"):
        pass

    # 分单元预检（管线韧性核心）：某个业务单元公式建不起来或算不出数时，剔除该单元（记 gaps），不让它拖死其它能算的单元！
    _kept_units = []
    _dropped_notes = []
    for _u in resolved_bp.get("business_units") or []:
        try:
            _spec_u = fe.build_unit_expression(_u, str(resolved_bp.get("valuation_mode") or ""))
            if _spec_u.get("kind") == "unit_profit":
                _lenv = {v["id"]: fe.scenario_env(v, "base") for v in (_u.get("variables") or [])}
                _val_p = fe.eval_expr(_spec_u["profit_expr"], _lenv)
            elif _spec_u.get("kind") == "direct_mcap":
                _lenv = {v["id"]: fe.scenario_env(v, "base") for v in (_u.get("variables") or [])}
                _val_p = fe.eval_expr(_spec_u["mcap_expr"], _lenv)
            _kept_units.append(_u)
        except Exception as _ue:
            _dropped_notes.append(f"剔除无法建立有效公式的业务单元[{_u.get('name')}]（{str(_ue)[:60]}）")
            logger.warning(f"[{code}] 单元求值预检失败已剔除: {_u.get('name')} - {_ue}")
    if _dropped_notes:
        _dropped_names = [str(u.get("name") or "")[:10] for u in resolved_bp.get("business_units") or [] if u not in _kept_units]
        _dropped_units_objs = [u for u in resolved_bp.get("business_units") or [] if u not in _kept_units]
        _kept_ids_d = {u["id"] for u in _kept_units}
        # 计算被剔除分部收入占比（用于覆盖度提示与状态门控）
        _dropped_rev_share = _estimate_dropped_rev_share(raw_data, _dropped_units_objs)
        resolved_bp["business_units"] = _kept_units
        # 清理仅针对被剔除业务单元的“核心主驱动缺少关键数值”缺口说明，改为统一、准确的范围说明
        audit["gaps"] = [g for g in audit.get("gaps", []) if "核心主驱动业务缺少关键经营数值" not in g]
        audit["gaps"].append(f"估值口径说明：以下业务单元因公开量价数据未获取完整而未纳入本次算术加总：{'、'.join(_dropped_names[:3])}（本结果仅反映已建模业务的估值参考）")
        audit["notes"].append(f"未纳入加总的业务单元：{'、'.join(_dropped_names[:3])}（区间仅为已建模分部估值，非全公司完整口径）")
        if _kept_units and audit.get("status") == "insufficient_anchor":
            audit["status"] = "reference_only"
        # 剔除单元后若主估值模式为 sotp_pe 且还有单元，保持 sotp_pe；若只剩 1 个单元改回 pe 或按 pe 一致处理
        if _kept_units and len(_kept_units) == 1 and resolved_bp.get("valuation_mode") == "sotp_pe":
            pass  # sotp_pe 单单元结果一样
        if _dropped_rev_share and _dropped_rev_share >= 0.25:
            # 被剔除部分收入占比 ≥25%：结果只代表部分业务，强制 reference_only 且显著提示未覆盖业务！
            if audit.get("status") == "reliable":
                audit["status"] = "reference_only"
                audit["actionable_buy"] = False
            audit["gaps"].append(f"覆盖范围提示：未纳入加总的业务约占总收入 {round(_dropped_rev_share*100)}%，本次区间仅反映已建模核心业务的价值，不代表完整公司目标市值，仅作参考")
            audit["_partial_coverage_note"] = True
        # 若剔除后无单元或剩余全是 T6，走正常 insufficient/T6
    if not resolved_bp.get("business_units"):
        # 量价单元全部未能成立时：若公司存在可持续归母利润（或历史正利润），回退到正常化利润参考模型（reference_only），
        # 而不是直接跳到裸资产底；只有利润锚也不存在时才走纯资产参考底（T6/insufficient）
        np_sus_fb = forensics.get("sustainableProfit")
        if np_sus_fb and np_sus_fb > 0:
            from .deconstructor import fallback_blueprint
            _fb_bp = fallback_blueprint(raw_data, profile, forensics, reason="物理量价输入未齐，回退正常化利润参考模型")
            resolved_bp = _fb_bp
            resolved_bp["pricing_power"] = _fb_bp.get("pricing_power") or "differentiated_leader"
            audit["status"] = "reference_only"
            audit["actionable_buy"] = False
            audit["safety_discount"] = 0.7
            audit["gaps"] = [g for g in audit.get("gaps", []) if "核心主驱动业务缺少关键经营数值" not in g]
            audit["gaps"].append("主业务具体物理量价数据未完整获取，已回退为‘可持续归母净利×生态位PE’参考模型（非物理量价驱动，仅参考）")
            audit["notes"].append("[回退说明] 量价算术未成立，已切换为正常化利润×生态位PE 参考模型（reference_only）")
        else:
            resolved_bp["business_units"] = [{"id": "u1", "name": "主业", "role": "core_cashcow", "pricing_power": "differentiated_leader",
                                              "topology": "T6", "variables": []}]
            audit["status"] = "insufficient_anchor"
            audit["actionable_buy"] = False

    try:
        eval_out = fe.evaluate_blueprint(resolved_bp, profile=profile, raw_data=raw_data, forensics=forensics, audit=audit)
    except Exception as e:  # noqa: BLE001
        logger.error(f"[{code}] 算术树求值异常: {type(e).__name__}: {e}")
        eval_out = {"caps": None, "steps": [f"算术树无法形成有效利润（{type(e).__name__}）"], "units": resolved_bp.get("business_units") or [],
                    "scenario_details": {}}
        audit["status"] = "insufficient_anchor"
        audit["actionable_buy"] = False
        audit["gaps"].append(f"量价算术未能得出正市值结果（{str(e)[:80]}），不硬拍区间")

    # 事件型 case_buy_reference 如果给了显式折扣锚（如北汽保守下沿×0.7），即使 reference_only 也记录参考买价供 cross 引用
    if not eval_out.get("caps"):
        # 算术未能给出正市值：统一强制 insufficient_anchor 且 caps=None（保持 recipe.status 与落盘 valuationStatus 100% 一致）
        audit["status"] = "insufficient_anchor"
        audit["actionable_buy"] = False
        eval_out["caps"] = None

    # 终极诚实自检：凡公式表达式用到的变量，必须全部有合法数值且 source_type 非 not_found/unverified_text！
    # 若发现表达式引用了缺失变量（防御任何未来边界 bug），自动将该股状态降为 reference_only 或 insufficient，不发布含脑补数的估值。
    import re as _re_ref
    _missing_ref_in_expr = []
    for _u in (resolved_bp.get("business_units") or []):
        try:
            _sp_u = fe.build_unit_expression(_u, str(resolved_bp.get("valuation_mode") or ""))
        except Exception:
            continue
        _expr_u = _sp_u.get("profit_expr") or _sp_u.get("mcap_expr") or ""
        _names_u = set(_re_ref.findall(r"[A-Za-z_][A-Za-z0-9_]{0,30}", _expr_u))
        for _v in (_u.get("variables") or []):
            if _v["id"] in _names_u:
                if _v.get("source_type") in ("not_found", "unverified_text") or _v.get("base") is None:
                    _missing_ref_in_expr.append(f"{_u.get('name')}.{_v.get('label')}")
    if _missing_ref_in_expr:
        logger.error(f"[{code}] 自检拦截：公式引用了缺失变量 {_missing_ref_in_expr}，强制信息不足不硬拍")
        eval_out["caps"] = None
        audit["status"] = "insufficient_anchor"
        audit["actionable_buy"] = False
        audit["gaps"].append("算术表达式存在未获取数值的引用变量，系统自检拦截，不发布含猜测输入的估值区间")
    recipe = fe.to_recipe(eval_out, audit, forensics, resolved_bp, profile, raw_data)
    if recipe.scenario_caps:
        from .recipes import _clamp_width, _sanity_caps
        # 几何宽度约束（reliable ≤3x，reference ≤6x）
        # 区间宽度统一收在 ≤3.2x 内（周期股更收至 ≤2.6x，避免现价虚高下沿或过宽区间）：
        # 注意：牧原作者区间 53~87 宽度为 1.64x，正常化周期盈利带本身不该有 5~8 倍宽度
        _is_cyc = bool(resolved_bp.get("business_units")) and all(u.get("pricing_power") == "commodity_cyclical" for u in resolved_bp.get("business_units") if u.get("role") != "pass_through_trade")
        max_w = (2.6 if _is_cyc else 3.0) if recipe.status == "reliable" else (3.0 if _is_cyc else 4.5)
        recipe.scenario_caps = _clamp_width(recipe.scenario_caps, max_w, recipe.gaps)
        kept = _sanity_caps(recipe.scenario_caps, profile, recipe.gaps)
        if kept is None:
            recipe.scenario_caps = None
            recipe.status = "insufficient_anchor"
            recipe.actionable_buy = False
            recipe.primary_lens.caps = None
            recipe.primary_lens.status = "insufficient_anchor"
        elif recipe.status == "reliable" and recipe.scenario_caps["bullCap"] / max(recipe.scenario_caps["bearCap"], 0.01) > 3.05:
            recipe.status = "reference_only"
            recipe.actionable_buy = False
            recipe.scenario_caps["actionable_buy"] = False
            recipe.gaps.append("区间宽度超过 3x 约束，降为 reference_only")
    if recipe.actionable_buy and recipe.scenario_caps:
        recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
        recipe.safety_discount = float(recipe.safety_discount or 0.7)
        recipe.scenario_caps["actionable_buy"] = True
    # 对 reference_only 用算术 caps 时同步 buyCap 移除（无买点）
    if not recipe.actionable_buy and recipe.scenario_caps:
        recipe.scenario_caps.pop("buyCap", None)
        recipe.scenario_caps["actionable_buy"] = False
    # 同步主透镜 caps 引用
    recipe.primary_lens.caps = recipe.scenario_caps
    recipe.primary_lens.status = recipe.status

    # 7. 跨期假设对照
    cur_vars_for_prev = {v["id"]: v for u in (resolved_bp.get("business_units") or []) for v in (u.get("variables") or [])}
    shares = _f(forensics.get("shares")) or _f(raw_data.get("quote", {}).get("total_shares")) or 1.0
    cur_mid_est = round(recipe.scenario_caps["baseCap"] / shares, 2) if recipe.scenario_caps else None
    thesis_review = None
    try:
        out_dir = cfg.resolve_output_dir()
        thesis_review = record_and_review(out_dir, code, cur_vars_for_prev, cur_mid_est, recipe.status)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[{code}] thesis_review 失败: {type(e).__name__}")

    # 8. 主 LLM 写正文（最多 initial + 1 次结构修复；caps 永不由 LLM 改）
    sys_prompt = build_driver_system_prompt()
    user_prompt = build_driver_user_prompt(code, data_context, peers_context, recipe, cards_txt, ev_map, audit, thesis_review)
    if not recipe.actionable_buy:
        user_prompt += ("\n\n【强制提醒】本股当前不生成可执行买点（status=" + recipe.status + "），"
                        "levels.buyZone 与 buyLine.zone 必须为 null，zones[0] 仅作参考下沿区间描述。")

    valuation_data = None
    last_errs = []
    max_attempts = 1 + (1 if auto_fix else 0)
    for attempt in range(1, max_attempts + 1):
        prompt_use = user_prompt if attempt == 1 else (
            user_prompt + "\n\n## 上次输出结构校验未通过，请只修正下列 JSON 结构问题（不要改任何估值结论数字）：\n"
            + "\n".join(f"- {e}" for e in last_errs[:6])
            + f"\n[请求标识 {uuid.uuid4().hex[:8]}]"
        )
        try:
            candidate = engine.llm.chat_json(sys_prompt, prompt_use)
        except Exception as e:  # noqa: BLE001
            last_errs = [f"LLM 调用失败: {type(e).__name__}: {str(e)[:120]}"]
            errors.extend(last_errs)
            break
        if not isinstance(candidate, dict):
            last_errs = ["LLM 返回非 JSON 对象"]
            continue

        # 清洗 + 程序写入权威字段
        candidate = enforce_banned_clean(candidate)
        _program_fill_driver(candidate, code, raw_data, forensics, recipe, audit, eval_out,
                             resolved_bp, thesis_review, profile)
        # peers 实取对齐
        try:
            apply_peer_fields(candidate, peer_data, raw_data)
        except Exception:  # noqa: BLE001
            pass
        # 权威 caps 最终防线：进入 Validator 前保证 candidate.scenarios 的 caps 与 Recipe 100% 一致
        #（任何中间环节/异常分支把 caps 写成现价占位时，在这里直接修正，绝不让 caps 不一致触发 LLM 重算整篇报告）
        if recipe.scenario_caps and recipe.status != "insufficient_anchor":
            _c_sc = candidate.get("scenarios") if isinstance(candidate.get("scenarios"), dict) else {}
            if any(abs((_c_sc.get(k) or 0) - recipe.scenario_caps[k]) > 0.01 for k in ("bearCap", "baseCap", "bullCap")):
                logger.debug(f"[{code}] 检测到中间环节改写了 caps（{_c_sc.get('bearCap')}→{recipe.scenario_caps['bearCap']}），已程序恢复")
            apply_caps_to_data(candidate, dict(recipe.scenario_caps), buy_discount=recipe.safety_discount or 0.7)
            candidate["scenarios"]["main"] = _build_driver_main_rows(recipe, resolved_bp, eval_out, float(forensics.get("shares") or data_shares(candidate, raw_data)))
            for _k in ("bearCap", "baseCap", "bullCap"):
                candidate["scenarios"][_k] = round(recipe.scenario_caps[_k], 2)
            candidate["valuationStatus"] = recipe.status
            candidate["actionableBuy"] = bool(recipe.actionable_buy)
            if not recipe.actionable_buy:
                _lv = candidate.get("levels") or {}
                _lv.update({"buyZone": None, "actionable": False})
                candidate["levels"] = _lv
                _bl = candidate.get("buyLine") or {}
                _bl.update({"zone": None, "actionable": False})
                candidate["buyLine"] = _bl
        # 单调链确定性修正
        _fix_driver_levels(candidate)
        # 写 valuationRecipe 快照
        candidate["valuationRecipe"] = recipe.summary()
        candidate["actionableBuy"] = bool(recipe.actionable_buy)

        # 校验
        mc = str(getattr(profile, "legacy_class", "") or "") if profile is not None else ""
        validator = Validator(method_class=None)  # driver_tree 不走旧 C1/C2/C8 分类硬规则
        res = validator.validate_json(candidate, code, raw_data=raw_data, recipe=recipe, profile=profile)
        if not res.ok:
            # 终轮做 fix_consistency 再试一次
            if attempt >= max_attempts:
                from .fix_consistency import fix as _fixc
                cand_fix = enforce_banned_clean(candidate)
                _fixc(cand_fix, None)
                _program_fill_driver(cand_fix, code, raw_data, forensics, recipe, audit, eval_out,
                                     resolved_bp, thesis_review, profile)
                _fix_driver_levels(cand_fix)
                if recipe.scenario_caps and recipe.status != "insufficient_anchor":
                    apply_caps_to_data(cand_fix, dict(recipe.scenario_caps), buy_discount=recipe.safety_discount or 0.7)
                    cand_fix["scenarios"]["main"] = _build_driver_main_rows(recipe, resolved_bp, eval_out, float(forensics.get("shares") or data_shares(cand_fix, raw_data)))
                    for _k in ("bearCap", "baseCap", "bullCap"):
                        cand_fix["scenarios"][_k] = round(recipe.scenario_caps[_k], 2)
                    cand_fix["valuationStatus"] = recipe.status
                    cand_fix["actionableBuy"] = bool(recipe.actionable_buy)
                    if not recipe.actionable_buy:
                        cand_fix["levels"]["buyZone"] = None
                        cand_fix["levels"]["actionable"] = False
                        cand_fix["buyLine"]["zone"] = None
                cand_fix["valuationRecipe"] = recipe.summary()
                res2 = validator.validate_json(cand_fix, code, raw_data=raw_data, recipe=recipe, profile=profile)
                if res2.ok:
                    candidate, res = cand_fix, res2
                else:
                    candidate = cand_fix
                    res = res2
            else:
                last_errs = list(res.errors or [])
                valuation_data = candidate
                logger.warning(f"[{code}] DriverTree 第 {attempt} 次校验未过（{len(res.errors)} 错），修复重试: {res.errors[:3]}")
                continue

        valuation_data = candidate
        if not res.ok:
            last_errs = list(res.errors or [])
            break
        logger.info(f"[{code}] DriverTree 校验通过 ✓（耗时 {time.time()-t_start:.1f}s，状态 {recipe.status}）")
        break

    if valuation_data is None or not (res.ok if "res" in locals() else False):
        errs_out = last_errs or errors or ["DriverTree 校验未通过"]
        logger.error(f"[{code}] DriverTree 失败: {errs_out[:3]}")
        return False, valuation_data or {}, errs_out

    # 9. 清理内部标记并持久化兼容字段
    for k in ("_driver_tree_mode",):
        valuation_data.pop(k, None)
    valuation_data["companyClass"] = "DRIVER_TREE"
    valuation_data["playbook"] = recipe.playbook_id
    valuation_data["methodFamily"] = str(recipe.driver_tree.get("pricingPower") or "DRIVER") if recipe.driver_tree else "DRIVER"
    valuation_data["valuationStatus"] = recipe.status
    valuation_data["actionableBuy"] = bool(recipe.actionable_buy)
    valuation_data["valuationRecipe"] = recipe.summary()
    valuation_data["dataGaps"] = recipe.gaps[:16]
    valuation_data["forensics"] = sanitize_tree(forensics)
    valuation_data["downsideFloor"] = sanitize_tree(recipe.downside_floor)
    valuation_data["oddsProfile"] = sanitize_tree(recipe.odds_profile)
    if recipe.driver_tree:
        valuation_data["driverTree"] = sanitize_tree(recipe.driver_tree)
    if thesis_review:
        valuation_data["thesisReview"] = sanitize_tree(thesis_review)
    # evidenceUsed：动态证据映射列表（清洗后的引文与来源说明，不含 URL）
    ev_used = []
    for vid, ev in (ev_map or {}).items():
        if not isinstance(ev, dict):
            continue
        ev_used.append({
            "key": vid, "value": ev.get("value"), "unit": ev.get("unit"), "period": ev.get("period"),
            "origin": "evidence", "quality": ev.get("source_type"), "source": sanitize_public_text(ev.get("source_label") or ev.get("origin_tier") or "联网检索", 60),
            "quote": sanitize_public_text(ev.get("quote") or "", 120),
        })
    valuation_data["evidenceUsed"] = ev_used[:20]
    try:
        from .fingerprint import compute_data_fingerprint
        fp = compute_data_fingerprint(raw_data)
        if fp:
            valuation_data["dataFingerprint"] = fp
    except Exception:  # noqa: BLE001
        pass
    try:
        from .anchors import compute_market_implied
        mi = compute_market_implied(raw_data)
        if mi:
            valuation_data["marketImplied"] = mi
    except Exception:  # noqa: BLE001
        pass

    valuation_data = enforce_banned_clean(valuation_data)
    engine.output.write_data_js(code, valuation_data)
    engine.output.update_manifest(code, name=valuation_data.get("name", ""), market=valuation_data.get("market", "sz"))
    engine.output.generate_scan_index()
    if prep is not None:
        prep["raw_data"] = raw_data
    logger.info(f"[{code}] DriverTree 落盘成功：playbook={recipe.playbook_id} status={recipe.status} "
                f"caps={(recipe.scenario_caps or {}).get('bearCap')}/{(recipe.scenario_caps or {}).get('baseCap')}/{(recipe.scenario_caps or {}).get('bullCap')} "
                f"buy={(valuation_data.get('levels') or {}).get('buyZone')} mid={valuation_data.get('midPoint')}")
    return True, valuation_data, []


def _fix_driver_levels(data: dict):
    """保证 driver_tree 模式下 levels/zones/buyLine 单调自洽（0<buy<=watch<=hi）。"""
    if not data.get("actionableBuy"):
        return
    lv = data.get("levels") if isinstance(data.get("levels"), dict) else {}
    bl = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
    lo, hi = lv.get("fairLow"), lv.get("fairHigh")
    bz, wl, md = lv.get("buyZone"), lv.get("watchLine"), lv.get("midPoint")
    if not all(isinstance(x, (int, float)) for x in (lo, hi, bz, wl)) or hi <= 0 or bz <= 0:
        return
    bz = min(bz, hi)
    wl = min(max(wl, bz), hi)
    md = md if (isinstance(md, (int, float)) and 0 < md <= hi) else wl
    lv["buyZone"], lv["watchLine"], lv["midPoint"] = bz, wl, md
    lv["fairLow"] = min(max(lo, 0.01), hi)
    data["levels"] = lv
    data["midPoint"] = md
    bl["zone"], bl["watch"] = bz, wl
    bl["text"] = f"≤ {bz} 元"
    data["buyLine"] = bl
    zs = data.get("zones")
    if isinstance(zs, list) and len(zs) == 4:
        for z, (mn, mx) in zip(zs, [(0, bz), (bz, wl), (wl, hi), (hi, 9999)]):
            if isinstance(z, dict):
                z["min"], z["max"] = mn, mx


def _program_fill_driver(data: dict, code: str, raw_data: dict, forensics: dict, recipe,
                         audit: dict, eval_out: dict, bp: dict, thesis_review: Optional[dict], profile) -> None:
    """程序无条件写入权威字段，消除 LLM 算术/结构风险。"""
    from .batch_runner import _ensure_insufficient_structure
    q = raw_data.get("quote") or {}
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    b0 = (fin.get("balance") or [{}])[0] if fin.get("balance") else {}
    mkt = "sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8")) else "sz")
    data["code"] = code
    data["market"] = mkt
    data["symbol"] = mkt + code
    data["name"] = raw_data.get("name") or q.get("name") or data.get("name") or code
    data["shares"] = forensics.get("shares") or q.get("total_shares") or data.get("shares") or 1.0
    normalize_data_timestamp(data, code)
    # snapshot 数字底座程序回填（若 LLM 写了非数字则修正；保留 note）
    snap = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
    shares = float(data["shares"])
    snap.update({
        "price": q.get("price"),
        "marketCap": q.get("market_cap"),
        "epsTTM": ttm.get("eps"),
        "bps": round((b0.get("parent_equity") or 0) / shares, 3) if b0.get("parent_equity") else None,
        "netProfitTTM": ttm.get("net_profit"),
        "equityParent": b0.get("parent_equity"),
        "peTTM": q.get("pe_ttm"),
        "pb": q.get("pb"),
        "divYield": q.get("dividend_yield"),
        "high52": q.get("high52"),
        "low52": q.get("low52"),
    })
    if forensics.get("sustainableProfit") and shares > 0:
        snap["forwardNetProfit"] = forensics.get("sustainableProfit")
        snap["epsFwd"] = round(float(forensics["sustainableProfit"]) / shares, 4)
    if not isinstance(snap.get("note"), str):
        snap["note"] = ""
    data["snapshot"] = snap

    # scenarios 结构
    sc = data.get("scenarios") if isinstance(data.get("scenarios"), dict) else {}
    sc.setdefault("main", [])
    sc.setdefault("cross", [])
    if not isinstance(sc.get("cross"), list):
        sc["cross"] = []
    if not isinstance(sc.get("note"), str) or len(sc["note"]) < 20:
        sc["note"] = sanitize_public_text(recipe.formula_steps[-1] if recipe.formula_steps else "按 Python 驱动算术树计算", 200)
    data["scenarios"] = sc

    # 买点 / caps / fairRange / levels / zones 强写
    shares = data["shares"]
    caps = recipe.scenario_caps
    if recipe.status == "insufficient_anchor" or not caps:
        _ensure_insufficient_structure(data, raw_data)
        # 但 info 不足时若有资产参考底，在 scenarios.note 写明
        fl = (forensics.get("downsideFloor") or {})
        note_add = f"资产参考底参考：{fl.get('formulaText', '')}。" if fl.get("formulaText") else ""
        fl_low = (forensics.get("shuangxingFloor") or {})
        floor_txt = (f"资产参考底参考：{fl.get('formulaText')}（约 {fl.get('floorPrice')} 元/股）。" if fl.get("formulaText") and fl.get("floorPrice") else "")
        if not floor_txt and fl_low.get("formulaText"):
            floor_txt = f"扣库存口径资产参考：{fl_low.get('formulaText')}（约 {fl_low.get('floorPrice')} 元/股）。"
        note_txt = "信息不足/不参与：主业盈利前景缺乏可验证锚，不硬拍目标价（上方市值与价格为现价占位，不构成估值）。" + floor_txt
        # 移除 LLM 正文里可能误导的“程序主透镜三档均为0亿元”等不准确表述，统一前缀权威口径说明
        data["scenarios"]["note"] = note_txt
        data["scenarios"]["cross"] = [{"name": "资产参考底（案例口径参考，非目标价）", "bear": fl.get("floorPrice") or "—",
                                       "base": fl.get("floorPrice") or "—", "bull": (fl_low.get("floorPrice") or "—")}]
        data["valuationStatus"] = "insufficient_anchor"
        data["actionableBuy"] = False
    else:
        apply_caps_to_data(data, dict(caps), buy_discount=recipe.safety_discount or 0.7)
        # 注意 apply_caps_to_data 对 main 的缩放：整体口径 playbook != SOTP 时会规范化为整体行，这里直接写干净两行
        data["scenarios"]["main"] = _build_driver_main_rows(recipe, bp, eval_out, shares)
        data["scenarios"]["bearCap"] = round(caps["bearCap"], 2)
        data["scenarios"]["baseCap"] = round(caps["baseCap"], 2)
        data["scenarios"]["bullCap"] = round(caps["bullCap"], 2)
        data["valuationStatus"] = recipe.status
        data["actionableBuy"] = bool(recipe.actionable_buy)
        if not recipe.actionable_buy:
            lv = data.get("levels") or {}
            lv.update({"buyZone": None, "actionable": False, "note": "参考区间，不生成可执行击球区"})
            data["levels"] = lv
            bl = data.get("buyLine") or {}
            bl.update({"zone": None, "actionable": False, "text": "不生成可执行击球区（仅参考区间）"})
            data["buyLine"] = bl
            # non-actionable zones 标准化：标签固定 4 档，边界按参考区间 (0,low)/(low,mid)/(mid,high)/(high,9999)
            zs0 = data.get("zones") if isinstance(data.get("zones"), list) else []
            labels4 = ("击球区", "偏低区", "偏贵区", "极端定价")
            tones4 = ("grey", "blue", "amber", "red")
            new_zs = []
            bounds4 = [(0, lv["fairLow"]), (lv["fairLow"], lv["watchLine"]), (lv["watchLine"], lv["fairHigh"]), (lv["fairHigh"], 9999)]
            for i in range(4):
                prev = zs0[i] if i < len(zs0) and isinstance(zs0[i], dict) else {}
                concl = str(prev.get("conclusion") or "仅参考区间，不构成可执行买点")
                weigh = str(prev.get("weighing") or "参考区间，需结合后续数据验证")
                new_zs.append({"label": labels4[i], "tone": tones4[i], "min": bounds4[i][0], "max": bounds4[i][1],
                               "conclusion": concl, "weighing": weigh})
            data["zones"] = new_zs
    # 修复 main total = 分部之和（保持加总自洽）
    _reconcile_main(data)

    # 其它契约数组兜底（LLM 漏给或长度不足时补齐，不硬写内容）
    for k, req_f, min_len, tpl in (
        ("traps", ("k", "fact", "meaning"), 3, {"k": "关键变量核验", "fact": "见 Python 驱动算术树与审计步骤", "meaning": "关键假设偏差将直接影响估值区间"}),
        ("segments", ("biz", "fin", "moat", "anchor"), 3, {"biz": "主营分部", "fin": "见底座分部构成", "moat": "看产品定价权与客户粘性", "anchor": "见主透镜驱动变量"}),
        ("triggers", ("t", "confirm", "falsify", "action"), 3, {"t": "下期季报经营数据", "confirm": "实际出货/单价达到中性假设区间", "falsify": "实际值跌破保守假设", "action": "按证伪条件调整权重"}),
        ("gaps", ("item", "impact", "verify"), 1, {"item": "假设不确定性", "impact": "区间仅作参考", "verify": "跟踪下期公告披露"}),
    ):
        arr = data.get(k)
        if not isinstance(arr, list):
            arr = []
        clean_arr = []
        for it in arr:
            if isinstance(it, dict) and all(isinstance(it.get(f), str) and it.get(f) for f in req_f):
                clean_arr.append({f: str(it[f]) for f in req_f})
        while len(clean_arr) < min_len:
            clean_arr.append(dict(tpl))
        data[k] = clean_arr[:8]

    # peers 兜底（后续 apply_peer_fields 会覆盖 names/pe/pb）
    p = data.get("peers") if isinstance(data.get("peers"), dict) else {}
    if not isinstance(p.get("bullets"), list) or len(p["bullets"]) < 1:
        p["bullets"] = ["同业估值倍数来自实时行情，用于判断相对定价位置，不直接替代主透镜公式。"]
    if not isinstance(p.get("note"), str):
        p["note"] = "同业 PE/PB 为底座实取行情。"
    data["peers"] = p

    if not isinstance(data.get("marketPricing"), str) or len(data["marketPricing"]) < 30:
        im_txt = ""
        steps_im = next((l.steps for l in recipe.lenses if l.id == "market_implied"), [])
        im_txt = "；".join(steps_im[:2])
        data["marketPricing"] = sanitize_public_text(
            f"按现价总市值反推，当前定价隐含的要求是：{im_txt}。对照公司当前经营运行率与主透镜三档情景（{recipe.scenario_caps.get('bearCap') if recipe.scenario_caps else '—'}/"
            f"{recipe.scenario_caps.get('baseCap') if recipe.scenario_caps else '—'}/"
            f"{recipe.scenario_caps.get('baseCap') if recipe.scenario_caps else '—'}亿元量级），"
            "需要结合后续季报产销与毛利率数据验证预期能否落地。" * 3, 600)
    if not isinstance(data.get("footer"), str) or len(data["footer"]) < 10:
        data["footer"] = "数据来源：公开行情与财务数据、公司公告及公开检索。仅供研究参考，不构成投资建议。"

    # 多空权重平衡：程序求和分数
    bb = data.get("bullBearBalance") if isinstance(data.get("bullBearBalance"), dict) else {}
    b_args = [x for x in (bb.get("bullArgs") or []) if isinstance(x, dict) and x.get("point")]
    s_args = [x for x in (bb.get("bearArgs") or []) if isinstance(x, dict) and x.get("point")]
    for lst in (b_args, s_args):
        for x in lst:
            x["weight"] = max(1, min(100, int(_f(x.get("weight")) or 20)))
            if not isinstance(x.get("evidence"), str):
                x["evidence"] = ""
    b_score = sum(x["weight"] for x in b_args)
    s_score = sum(x["weight"] for x in s_args)
    tot_score = max(1, b_score + s_score)
    data["bullBearBalance"] = {
        "bullArgs": b_args[:6], "bearArgs": s_args[:6],
        "bullScore": round(b_score / tot_score * 100, 1),
        "bearScore": round(s_score / tot_score * 100, 1),
        "verdict": (sanitize_public_text(str(bb.get("verdict") or ""), 120) if bb.get("verdict") else
                    ("多头依据权重更大" if b_score > s_score * 1.15 else ("空头依据权重更大" if s_score > b_score * 1.15 else "多空权重接近，需等待验证指标"))),
    }

    if thesis_review:
        data["thesisReview"] = thesis_review
        data["thesisReview"]["llmSummary"] = sanitize_public_text(str(data.get("thesisSummary") or ""), 160)
    data.pop("thesisSummary", None)
    data["playbook"] = recipe.playbook_id
    data["downsideFloor"] = recipe.downside_floor or (forensics.get("downsideFloor") or {})
    data["oddsProfile"] = recipe.odds_profile or {}
    data["forensics"] = forensics or {}


def _reconcile_main(data: dict):
    sc = data.get("scenarios") or {}
    main = sc.get("main") if isinstance(sc.get("main"), list) else []
    non_t = [r for r in main if isinstance(r, dict) and not r.get("total")]
    t_row = next((r for r in main if isinstance(r, dict) and r.get("total")), None)
    if non_t and t_row:
        for k in ("bear", "base", "bull"):
            vals = [r.get(k) for r in non_t if isinstance(r.get(k), (int, float))]
            t_row[k] = round(sum(vals), 2) if vals else t_row.get(k)
    # 保证 caps 与 main total 一致（validator 校验项）：以 t_row 为基准对齐 caps
    # 但 Recipe caps 是权威，因此反过来让 main total 与 caps 严格相等：调整非 total 行合计 = caps
    if t_row and recipe_caps_present(sc):
        non_t_ok = all(isinstance(r.get(k), (int, float)) for r in non_t for k in ("bear", "base", "bull"))
        if non_t_ok and non_t:
            for cap_k, row_k in (("bearCap", "bear"), ("baseCap", "base"), ("bullCap", "bull")):
                target = sc[cap_k]
                ssum = sum(r[row_k] for r in non_t)
                if ssum and abs(ssum - target) > 0.01:
                    factor = target / ssum
                    for r in non_t:
                        r[row_k] = round(r[row_k] * factor, 4)
                    t_row[row_k] = round(sum(r[row_k] for r in non_t), 2)
                t_row[row_k] = target
    data["scenarios"] = sc


def recipe_caps_present(sc: dict) -> bool:
    return all(isinstance(sc.get(k), (int, float)) and sc[k] > 0 for k in ("bearCap", "baseCap", "bullCap"))


def data_shares(candidate: dict, raw_data: dict) -> float:
    sh = candidate.get("shares") or (raw_data.get("quote") or {}).get("total_shares") or 1.0
    try:
        f = float(sh)
        return f if f > 0 else 1.0
    except Exception:
        return 1.0


def _estimate_dropped_rev_share(raw_data: dict, dropped_units: list) -> float:
    """估算被剔除业务单元合计收入占公司 TTM/分部总收入的比例（用于覆盖度门控）。"""
    if not dropped_units:
        return 0.0
    segs = raw_data.get("segments") or []
    rev_total = sum(float(s.get("revenue") or 0) for s in segs if isinstance(s, dict) and isinstance(s.get("revenue"), (int, float))) or None
    if not rev_total:
        fin_rev = ((raw_data.get("finance") or {}).get("ttm") or {}).get("revenue")
        rev_total = float(fin_rev) if isinstance(fin_rev, (int, float)) and fin_rev > 0 else None
    if not rev_total:
        return 0.5  # 无分部数据但有剔除单元时保守按 50% 视为部分覆盖
    total_drop_rev = 0.0
    matched_any = False
    for u in dropped_units:
        uname = str(u.get("name") or "")
        for s in segs:
            if not isinstance(s, dict):
                continue
            iname = str(s.get("item") or "")
            if iname and (iname in uname or uname in iname or (len(iname) >= 2 and iname[:2] in uname)):
                total_drop_rev += float(s.get("revenue") or 0)
                matched_any = True
                break
    if matched_any and rev_total > 0:
        return min(0.95, max(0.05, total_drop_rev / rev_total))
    # 未匹配到具体分部收入（如算力占比小或名字不一致）：按非主营常规比例 20% 估计（不触发 >=25% 强降，除非匹配到明确大块）
    return 0.15
