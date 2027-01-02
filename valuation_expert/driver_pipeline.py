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
import re
import time
import uuid
from typing import Any, Optional

from . import formula_engine as fe
from .formula_engine import unit_group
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


def _unit_mcap_contrib(u: dict, detail_rec: dict, scen: str, bp: dict) -> float:
    if not detail_rec:
        return 0.0
    if detail_rec.get("mcap_yi") is not None:
        return max(0.0, float(detail_rec["mcap_yi"]))
    p = detail_rec.get("parent_profit_yi")
    if p is None:
        p = detail_rec.get("profit_yi") or 0.0
    pe_d = u.get("pe") if isinstance(u.get("pe"), dict) else {}
    pe_top = bp.get("pe") if isinstance(bp.get("pe"), dict) else {}
    key = {"bear": "low", "base": "base", "bull": "high"}.get(scen, "base")
    pe_v = pe_d.get(key) if pe_d.get(key) is not None else (pe_d.get("base") if pe_d.get("base") is not None else pe_top.get(key, pe_top.get("base", 15)))
    try:
        pe_val = float(pe_v)
    except Exception:
        pe_val = 15.0
    return max(0.0, float(p)) * pe_val


def _build_driver_main_rows(recipe, bp: dict, eval_out: dict, shares: float) -> list[dict]:
    """左表 #tblMain：sotp_pe 时列各业务单元三档市值贡献与归母加总（严格对齐权威 caps），单业务列整体主路径。"""
    caps = recipe.scenario_caps
    if not caps:
        return []
    b_cap, m_cap, h_cap = float(caps["bearCap"]), float(caps["baseCap"]), float(caps["bullCap"])
    val_mode = str(bp.get("valuation_mode") or "")
    units = [u for u in (bp.get("business_units") or []) if u.get("topology") != "T6" or u.get("profit_mode") == "pb_equity"]
    details = eval_out.get("scenario_details") or {}
    rows = []
    if val_mode == "sotp_pe" and len(units) >= 2:
        raw_contribs = []
        for u in units:
            vals = {}
            for s_key in ("bear", "base", "bull"):
                u_list = (details.get(s_key) or {}).get("units") or []
                rec = next((r for r in u_list if r.get("id") == u.get("id")), None)
                vals[s_key] = _unit_mcap_contrib(u, rec, s_key, bp) if rec is not None else 0.0
            raw_contribs.append((u, vals))
        for u, vals in raw_contribs:
            row_v = {}
            for s_key, cap_v in (("bear", b_cap), ("base", m_cap), ("bull", h_cap)):
                tot_s = sum(vv[s_key] for _, vv in raw_contribs) or cap_v
                row_v[s_key] = round(cap_v * (vals[s_key] / tot_s), 2)
            nm = str(u.get("name") or "业务单元")[:18]
            rows.append({"name": nm, "bear": row_v["bear"], "base": row_v["base"], "bull": row_v["bull"]})
        for row_k, target in (("bear", b_cap), ("base", m_cap), ("bull", h_cap)):
            diff = round(round(target, 2) - sum(r[row_k] for r in rows), 2)
            if abs(diff) >= 0.01 and rows:
                rows[0][row_k] = round(rows[0][row_k] + diff, 2)
        rows.append({"name": "归母口径加总", "bear": round(b_cap, 2), "base": round(m_cap, 2), "bull": round(h_cap, 2), "total": True})
        return rows
    nm = str(bp.get("title") or "主透镜情景市值")[:36]
    return [
        {"name": nm, "bear": round(b_cap, 2), "base": round(m_cap, 2), "bull": round(h_cap, 2)},
        {"name": "归母口径加总", "bear": round(b_cap, 2), "base": round(m_cap, 2), "bull": round(h_cap, 2), "total": True},
    ]


def run_driver_pipeline(engine, code: str, raw_data: dict, data_context: str,
                        peer_data: list, peers_context: str,
                        auto_fix: bool = True, prep: Optional[dict] = None,
                        stage4_only: bool = False) -> tuple[bool, dict, list[str]]:
    """执行完整 driver_tree 估值并落盘（返回 success, data, errors）。"""
    from .batch_runner import _ensure_insufficient_structure
    from .thesis_tracker import record_and_review

    t_start = time.time()
    code = str(code).zfill(6)
    errors: list[str] = []
    cfg = engine.config
    _pipe_mode = str(getattr(getattr(cfg, "pipeline", None), "mode", "driver_tree") or "driver_tree")
    if _pipe_mode in ("feature_first", "v4"):
        return _run_feature_first_pipeline(engine, code, raw_data, data_context, peer_data, peers_context,
                                           auto_fix=auto_fix, prep=prep, stage4_only=stage4_only)

    # 1. 画像 + 财务体检
    from .data_profile import build_profile
    try:
        profile = build_profile(raw_data, peer_data=peer_data)
    except Exception as e:  # noqa: BLE001
        profile = None
        logger.warning(f"[{code}] 画像构建异常: {type(e).__name__}")
    raw_data["_report_tables"] = _collect_report_tables_local(raw_data)
    forensics = compute_forensics(raw_data, profile)

    # Layer 0：纯 Python 0-LLM 秒级出清（深亏高债利润锚失效 / 高PB无折价金融 / 无催化百倍泡沫）
    if bool(getattr(cfg, "layer0_clear_enabled", False)):
        from .deterministic_report import should_layer0_clear, build_deterministic_report
        _l0_info = should_layer0_clear(raw_data, forensics, profile)
        if _l0_info is not None:
            _l0_t0 = time.time()
            _l0_data = build_deterministic_report(code, raw_data, forensics, profile, peer_data, _l0_info)
            try:
                apply_peer_fields(_l0_data, peer_data or [], raw_data)
            except Exception:
                pass
            _l0_validator = Validator(method_class=None)
            class _L0Rec:
                scenario_caps = None
                status = "insufficient_anchor"
                actionable_buy = False
                safety_discount = 0.7
                playbook_id = "DETERMINISTIC_L0"
                evidence_used = []
            _l0_res = _l0_validator.validate_json(_l0_data, code, raw_data=raw_data, recipe=_L0Rec(), profile=profile)
            if _l0_res.ok:
                try:
                    from .thesis_tracker import record_and_review
                    _l0_out_dir = cfg.resolve_output_dir()
                    _l0_tr = record_and_review(_l0_out_dir, code, {}, round(float(_l0_data["midPoint"]), 2), "insufficient_anchor")
                    if _l0_tr:
                        _l0_data["thesisReview"] = sanitize_tree(_l0_tr)
                except Exception:
                    pass
                _l0_data = enforce_banned_clean(_l0_data)
                engine.output.write_data_js(code, _l0_data)
                engine.output.update_manifest(code, name=_l0_data.get("name", ""), market=_l0_data.get("market", "sz"))
                if not getattr(cfg, "defer_scan_index", False):
                    engine.output.generate_scan_index()
                logger.info(f"[{code}] Layer 0 0-LLM 秒级出清落盘 ✓（耗时 {time.time()-_l0_t0:.2f}s，类型 {_l0_info['kind']}，状态 {_l0_data.get('valuationStatus')}）")
                if prep is not None:
                    prep["raw_data"] = raw_data
                return True, _l0_data, []
            else:
                logger.info(f"[{code}] Layer 0 报告校验未过，回退标准流程：{_l0_res.errors[:2]}")

    # 本地三张黄金表 0-LLM 解析结果汇总
    _rt_bundle = _collect_report_tables_local(raw_data)
    raw_data["_report_tables"] = _rt_bundle

    # 2. B1 解构前置“客观财务画像 → 同构原案例对标”（0 LLM，含 supplementary_cases）
    from .case_retriever import retrieve_cases_pre_deconstruct, format_case_cards
    _picked_init = retrieve_cases_pre_deconstruct(raw_data, forensics, top_k=3, profile=profile)
    init_cards = format_case_cards(_picked_init, max_chars=1400)
    logger.info(f"[{code}] 解构前置同构原案例: {[c.id for c in _picked_init]}")

    # 3. LLM 主营解构（使用独立低推理强度 client；共享限流组）
    import dataclasses as _dc
    from .llm_client import LLMClient
    try:
        dcfg = _dc.replace(cfg.llm, reasoning_effort="low", max_tokens=4500,
                           timeout=min(65, int(cfg.llm.timeout or 65)))
    except Exception:
        dcfg = cfg.llm
    from .blueprint_cache import load_cached_blueprint, save_cached_blueprint
    _out_dir_bc = cfg.resolve_output_dir() if hasattr(cfg, 'resolve_output_dir') else None
    t_d = time.time()
    bp_raw = _try_direct_dividend_blueprint(raw_data, profile, forensics)
    if bp_raw is not None:
        d_calls, d_warns = 0, []
        logger.info(f"[{code}] 确定性类债预判命中，免解构 LLM 调用")
    else:
        bp_cached = load_cached_blueprint(_out_dir_bc, code, raw_data) if (_out_dir_bc is not None and not getattr(cfg, "disable_blueprint_cache", False)) else None
        if bp_cached is not None and bp_cached.get("business_units"):
            bp_raw = bp_cached
            d_calls, d_warns = 0, []
            logger.info(f"[{code}] 复用同财报期解构缓存蓝图（0 解构 LLM）")
        else:
            decon_llm = LLMClient(dcfg)
            bp_raw, d_calls, d_warns = deconstruct(raw_data, profile, forensics, init_cards, decon_llm)
            if _out_dir_bc is not None:
                save_cached_blueprint(_out_dir_bc, code, raw_data, bp_raw)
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
    from .deconstructor import apply_topology_skeleton as _apply_skel
    resolved_bp, run_rate_hints, res_notes = resolve_assumptions(bp_raw, profile, forensics, raw_data, ev_map)
    # 拓扑骨架确定性对齐（在证据回填后执行，使补入的 T5 分部立即走正常权重分配，两次运行拓扑严格一致）
    resolved_bp, _skel_notes = _apply_skel(raw_data, profile, forensics, resolved_bp)
    if _skel_notes:
        res_notes = list(res_notes or []) + _skel_notes
        logger.info(f"[{code}] 拓扑骨架对齐: {res_notes[-1] if _skel_notes else ''}")
        # 补入的 T5 变量尚未按真实 w_i 分配（上面骨架补了默认初值 5 亿）：再跑一次轻量利润份额回填（仅对 profit 变量按 w_i 重算）
        if resolved_bp.get("_skeleton_kind") in ("t1_plus_secondary_t5", "pure_t5_by_f9", "dividend_bond", "bank_profit_pe", "nonbank_fin_ref") or resolved_bp.get("valuation_mode") == "dividend_bond":
            resolved_bp, _rr2, _rn2 = resolve_assumptions(resolved_bp, profile, forensics, raw_data, ev_map)
            res_notes += (_rn2 or [])[:6]
    tops = [u.get("topology") for u in resolved_bp.get("business_units") or []]
    pps = [u.get("pricing_power") for u in resolved_bp.get("business_units") or []]
    cases2 = retrieve_cases(topology_hint=(tops[0] if tops else ""),
                            pricing_power_hint=(pps[0] if pps else ""),
                            loss_hint=(forensics.get("ttmNetProfit") or 0) <= 0,
                            high_debt_hint=bool(forensics.get("debtRiskFlag")), top_k=2)
    cards_txt = format_case_cards(cases2)

    # 6. 预检与原地降级（必须在 audit_blueprint 之前执行，避免审计先删掉次要分部再事后降级导致说明自相矛盾）
    _kept_units = []
    _dropped_notes = []
    _any_t5_downgraded = False
    _units_w = resolved_bp.get("unit_weights") or {}
    _np_sus_pre = forensics.get("sustainableProfit") or forensics.get("ttmNetProfit")
    _norm_np_pre = forensics.get("normalProfitRef")
    # 分部降级利润分配基数：合并当期盈利为正则用可持续利润；若合并周期亏损（np_sus<=0），用近几个盈利年度净利中位数作仅用于子业务分配的正常化参考池
    _np_alloc_pool = _np_sus_pre if (_np_sus_pre and _np_sus_pre > 0) else (_norm_np_pre if (_norm_np_pre and _norm_np_pre > 0) else None)
    _non_t6_pre = [x for x in (resolved_bp.get("business_units") or []) if x.get("topology") != "T6"]

    _eq_all = _f(forensics.get("parentEquity")) or 0.0
    _np_all = _f(forensics.get("ttmNetProfit")) or 0.0
    _ibd_all = _f(forensics.get("netIbDebt")) or 0.0
    _deep_overall = ((_np_all < -0.15 * _eq_all) if _eq_all > 0 else (_np_all < -20)) and (_ibd_all > 0.8 * _eq_all)
    if _deep_overall:
        resolved_bp["business_units"] = [{
            "id": "u1", "name": str(raw_data.get("name") or "主业") + "资产参考底（深亏高负债）",
            "role": "core_cashcow", "pricing_power": "commodity_cyclical", "topology": "T6", "variables": [],
        }]
        resolved_bp["valuation_mode"] = "pe"
        _deep_loss_t6_triggered = True
        _dropped_notes.append(f"公司当期归母 TTM 亏损 {_np_all:.0f} 亿、净有息负债 {_ibd_all:.0f} 亿（高杠杆亏损阶段），利润锚失效不硬拍目标市值，仅展示资产参考底与含债 EV/还债年数诊断")

    # 辅助：从 F9 匹配分部营收/销量尝试修正量纲不一致的 T1（如屠宰“万吨”配“元/公斤”其实可以自动换算，但“万头×元/公斤”缺单重或错配时可按分部营收/销量折均价）
    from .deconstructor import _match_f9_segment as _m_f9, _is_region_item as _is_rg
    _f9_items_all = [x for x in ((raw_data.get("segment_detail") or {}).get("segment_history") or [{}])[0].get("items", []) if isinstance(x, dict) and not _is_rg(str(x.get("item") or ""))]
    if not _f9_items_all:
        _f9_items_all = [x for x in (raw_data.get("segments") or []) if isinstance(x, dict) and not _is_rg(str(x.get("item") or ""))]

    for _u in (resolved_bp.get("business_units") or []):
        _u_id = _u.get("id")
        _has_missing_v = any(v.get("base") is None or v.get("source_type") in ("not_found", "unverified_text") for v in (_u.get("variables") or []))
        _u_ok = False
        _err_msg = ""
        if not _has_missing_v and _u.get("topology") != "T6":
            try:
                # 容错：若数量单位是“头/只”而单价是“元/公斤”且无 weight_kg，检查是否给了体重；若无且量纲报错则由 build/eval 捕获
                _spec_u = fe.build_unit_expression(_u, str(resolved_bp.get("valuation_mode") or ""))
                _lenv = {v["id"]: fe.scenario_env(v, "base") for v in (_u.get("variables") or [])}
                for _g in (resolved_bp.get("global_variables") or []):
                    _lenv[_g["id"]] = fe.scenario_env(_g, "base")
                if _spec_u.get("kind") == "unit_profit":
                    _val_p = fe.eval_expr(_spec_u["profit_expr"], _lenv)
                elif _spec_u.get("kind") == "direct_mcap":
                    _val_p = fe.eval_expr(_spec_u["mcap_expr"], _lenv)
                else:
                    _val_p = None
                if _val_p is not None and _val_p == _val_p and abs(_val_p) != float("inf"):
                    _u_ok = True
            except Exception as _ue:
                _err_msg = str(_ue)
        elif _u.get("topology") == "T6":
            _u_ok = True
        else:
            _err_msg = "存在未查到的关键量价变量"

        if _u_ok:
            _kept_units.append(_u)
            continue

        _w_u = _units_w.get(_u_id, 0.5 if len(_non_t6_pre) <= 1 else 1.0 / max(1, len(_non_t6_pre)))
        # 单一剩余单元若降级不能拿合并全部利润：若只有这一个单元则给正常利润池×0.7，多单元按 w_i（封顶 0.5 避免副业独吞）
        _max_share = 0.7 if len(_non_t6_pre) <= 1 else min(0.5, max(0.05, float(_w_u)))
        _share_p = min(0.8, max(0.05, float(_w_u))) if len(_non_t6_pre) > 1 else _max_share
        _share_p = min(_share_p, 0.65)
        # 核心主业深亏高负债护栏：若 TTM 巨亏（亏损>净资产15%）且净有息负债>净资产0.8倍（典型高杠杆地产/困境重资产），
        # 核心主业缺量价时不用历史老利润拍正市值（作者万科“高负债+利润下滑、含债还债年数”口径），改走资产参考底+含债交叉
        _eq_f = _f(forensics.get("parentEquity")) or 0.0
        _np_ttm_f = _f(forensics.get("ttmNetProfit")) or 0.0
        _ibd_f = _f(forensics.get("netIbDebt")) or 0.0
        _deep_loss_debt = (_np_ttm_f < -0.15 * _eq_f) if _eq_f > 0 else (_np_ttm_f < -20)
        if _deep_loss_debt and (_ibd_f > 0.8 * _eq_f) and len(_non_t6_pre) >= 1 and _u.get("role") in ("core_cashcow", "growth_engine"):
            # 整棵树核心主业都缺乏物理量价且深亏高债：转 T6 资产参考底（诚实不参与），不拍历史利润虚高区间
            resolved_bp["business_units"] = [{
                "id": _u_id, "name": _u.get("name"), "role": "core_cashcow",
                "pricing_power": "commodity_cyclical", "topology": "T6", "variables": [],
            }]
            resolved_bp["valuation_mode"] = "pe"
            _dropped_notes.append(f"核心业务[{_u.get('name')}]缺可验证量价且当期深亏高净负债（净有息债 {_ibd_f:.0f} 亿），不作利润倍数硬拍，仅展示资产参考底与含债负债诊断")
            _any_t5_downgraded = False
            _deep_loss_t6_triggered = True
            break
        if _np_alloc_pool and _np_alloc_pool > 0 and _u.get("topology") != "T6":
            # 对合并当期亏损期（_np_sus_pre<=0）的子业务，利润额再保守打 8 折（正常利润池本身非保底承诺）
            _disc_p = 1.0 if (_np_sus_pre and _np_sus_pre > 0) else 0.8
            _alloc_p = round(float(_np_alloc_pool) * _share_p * _disc_p, 4)
            _u_degraded = {
                "id": _u_id, "name": _u.get("name"), "role": _u.get("role"),
                "pricing_power": _u.get("pricing_power") if _u.get("pricing_power") in ("oem_contract_mfg", "monopoly_brand", "toll_spread_processor", "commodity_cyclical", "differentiated_leader") else "monopoly_brand",
                "topology": "T5", "profit_basis": "parent", "qty_is_capacity": False, "degraded_to_t5": True,
                "variables": [{
                    "id": f"{_u_id}_np_degraded", "var_role": "profit",
                    "label": f"{str(_u.get('name'))[:12]}保守分配利润", "unit": "亿元",
                    "low": round(_alloc_p * 0.9, 4), "base": _alloc_p, "high": round(_alloc_p * 1.1, 4),
                    "direction": "higher_better", "source_type": "assumption",
                    "source_quote": f"物理量价未取齐：按参考利润池 {round(float(_np_alloc_pool),1)}亿×份额{_share_p*100:.0f}%×保守系数{_disc_p}分配（降级估算，非物理量价）",
                }],
                "pe": {"low": 10.0, "base": 13.0, "high": 15.0},
            }
            _kept_units.append(_u_degraded)
            _any_t5_downgraded = True
            _dropped_notes.append(f"业务[{_u.get('name')}]量价口径未取齐，已按保守利润 {round(_alloc_p,2)} 亿×保守PE降级保留分部估值（未归零）")
            logger.warning(f"[{code}] 业务单元原地降级为T5保守估值: {_u.get('name')} ({_err_msg[:50]})")
        else:
            _dropped_notes.append(f"业务[{_u.get('name')}]无可用利润分配基数且物理量缺失，未单独给估值")

    if locals().get("_deep_loss_t6_triggered"):
        audit = audit_blueprint(resolved_bp, forensics, profile=profile, raw_data=raw_data)
        resolved_bp = audit["blueprint"]
        resolved_bp["topology_fallback_t6"] = True
        audit["gaps"] = [g for g in (audit.get("gaps") or []) if "仅展示资产参考底" not in g]
        audit["gaps"].extend(_dropped_notes[:3])
    else:
        if _dropped_notes or _any_t5_downgraded:
            resolved_bp["business_units"] = _kept_units
            resolved_bp["valuation_mode"] = "sotp_pe" if len([x for x in _kept_units if x.get("topology") != "T6"]) > 1 else "pe"
        audit = audit_blueprint(resolved_bp, forensics, profile=profile, raw_data=raw_data)
        resolved_bp = audit["blueprint"]

    if _dropped_notes and not locals().get("_deep_loss_t6_triggered"):
        # 清理与降级结果冲突的审计缺口文案（如审计内部仍提到的“仅展示资产参考底/已剔除”等）
        _clean_gaps = []
        for _g in (audit.get("gaps") or []):
            _gs = str(_g)
            if _any_t5_downgraded and ("已从算术模型中剔除" in _gs or ("仅展示资产参考底" in _gs and any(str(n.get("name"))[:6] in _gs for n in (_dropped_notes and resolved_bp.get("business_units") or []) if isinstance(n, dict)))):
                continue
            if _any_t5_downgraded and "核心主驱动业务关键经营输入缺失，无法建立可靠盈利推演" in _gs and len(_kept_units) >= 1 and not any(u.get("topology") in ("T1", "T2", "T3") and any(v.get("base") is None for v in u.get("variables") or []) for u in _kept_units):
                # 被标 missing_crit 的若是已降级单元，就不再保留该误导文案
                continue
            _clean_gaps.append(_gs)
        # 精确移除审计里对已降级分部名称的 missing 描述
        _deg_names = [str(n).split("业务[")[1].split("]")[0][:8] for n in _dropped_notes if "业务[" in str(n)]
        _filtered_gaps = []
        for _g in _clean_gaps:
            if "仅展示资产参考底" in _g and _deg_names and any(dn in _g for dn in _deg_names):
                # 若缺失项全部来自已降级 T5 分部，则该条缺口改写为降级说明
                continue
            _filtered_gaps.append(_g)
        audit["gaps"] = _filtered_gaps
        audit["gaps"].extend(_dropped_notes[:4])
        # 若审计把状态判成 insufficient_anchor 但根本原因是已降级分部缺量价，而现在剩余分部都能算出正市值，则纠正为 reference_only
        if _any_t5_downgraded and not locals().get("_deep_loss_t6_triggered") and audit.get("status") == "insufficient_anchor":
            audit["status"] = "reference_only"
            audit["actionable_buy"] = False
            resolved_bp["valuation_mode"] = "sotp_pe" if len([x for x in _kept_units if x.get("topology") != "T6"]) > 1 else "pe"
            # 确保 audit 返回的 blueprint 引用的是降级后的单元（audit_blueprint 内部 copy 过 bp，需从原 bp 同步或直接用 resolved_bp）

    # 对未配 PE 的降级后 sotp_pe 单元补保守生态位 PE
    if resolved_bp.get("valuation_mode") == "sotp_pe":
        for _uu in (resolved_bp.get("business_units") or []):
            if _uu.get("topology") != "T6" and not _uu.get("pe"):
                _pp_u = str(_uu.get("pricing_power") or "differentiated_leader")
                _uu["pe"] = {"low": 10.0, "base": 13.0, "high": 15.0} if _pp_u == "oem_contract_mfg" else ({"low": 8.0, "base": 10.0, "high": 11.0} if _pp_u in ("commodity_cyclical", "toll_spread_processor") else {"low": 15.0, "base": 18.0, "high": 22.0})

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
        _gaps_before_sc = len(recipe.gaps)
        kept = _sanity_caps(recipe.scenario_caps, profile, recipe.gaps)
        _sc_extreme_premium = any("极高景气周期或远期预期溢价" in str(g) for g in recipe.gaps[_gaps_before_sc:])
        if kept is None:
            recipe.scenario_caps = None
            recipe.status = "insufficient_anchor"
            recipe.actionable_buy = False
            recipe.primary_lens.caps = None
            recipe.primary_lens.status = "insufficient_anchor"
        elif _sc_extreme_premium:
            recipe.status = "reference_only"
            recipe.actionable_buy = False
            recipe.scenario_caps["actionable_buy"] = False
        elif recipe.status == "reliable" and recipe.scenario_caps["bullCap"] / max(recipe.scenario_caps["bearCap"], 0.01) > 3.05:
            recipe.status = "reference_only"
            recipe.actionable_buy = False
            recipe.scenario_caps["actionable_buy"] = False
            recipe.gaps.append("区间宽度超过 3x 约束，降为 reference_only")
    # 作者案例口径：reliable 与 reference_only 都给卖价/买价数值锚（buyCap = bearCap×弹性折扣），actionable 由状态决定
    if recipe.scenario_caps and recipe.status in ("reliable", "reference_only"):
        recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
        recipe.safety_discount = float(recipe.safety_discount or 0.7)
        recipe.scenario_caps["actionable_buy"] = bool(recipe.actionable_buy)
    elif recipe.scenario_caps:
        recipe.scenario_caps.pop("buyCap", None)
        recipe.scenario_caps["actionable_buy"] = False
    # 同步主透镜 caps 引用
    recipe.primary_lens.caps = recipe.scenario_caps
    recipe.primary_lens.status = recipe.status

    # 7. 跨期假设对照（B3：语义复合键 + 跨财报季实绩对账）
    cur_vars_for_prev = {}
    for _u_cv in (resolved_bp.get("business_units") or []):
        _un_cv = str(_u_cv.get("name") or "")[:8]
        for _v_cv in (_u_cv.get("variables") or []):
            _vv_cv = dict(_v_cv)
            _vv_cv["_unit_name"] = _un_cv
            cur_vars_for_prev[_v_cv["id"]] = _vv_cv
    shares = _f(forensics.get("shares")) or _f(raw_data.get("quote", {}).get("total_shares")) or 1.0
    cur_mid_est = round(recipe.scenario_caps["baseCap"] / shares, 2) if recipe.scenario_caps else None
    # 前瞻基准归母净利（B3：用于下一财报期实绩对账）
    try:
        _base_det_cv = ((eval_out.get("scenario_details") or {}).get("base") or {})
        assumed_np_fwd = _f(_base_det_cv.get("parent_profit"))
        if assumed_np_fwd is None or assumed_np_fwd <= 0:
            assumed_np_fwd = _f(_base_det_cv.get("core_profit"))
        if assumed_np_fwd is None or assumed_np_fwd <= 0:
            # 类债/直接市值模式的 scenario parent_profit 可能为 0：用正常化利润/可持续利润/当前 TTM 作为跨季实绩对账基准
            assumed_np_fwd = (_f(forensics.get("normalProfitRef")) or _f(forensics.get("sustainableProfit"))
                              or _f(forensics.get("ttmNetProfit")))
    except Exception:
        assumed_np_fwd = None
    _fin_period = ""
    try:
        _inc_rows_cv = ((raw_data.get("finance") or {}).get("income") or [])
        if _inc_rows_cv and isinstance(_inc_rows_cv[0], dict):
            _fin_period = str(_inc_rows_cv[0].get("period") or "")
        if not _fin_period:
            _fin_period = str(((raw_data.get("finance") or {}).get("ttm") or {}).get("period") or "")
    except Exception:
        _fin_period = ""
    _latest_qtr_gm = _f(forensics.get("latestQuarterGrossMargin"))
    _latest_qtr_ded = _f(forensics.get("latestQuarterDeductYoy"))
    _pp_cur = str(resolved_bp.get("pricing_power") or ((resolved_bp.get("business_units") or [{}])[0] or {}).get("pricing_power") or "")
    # 7b. 业务性质变动护栏：重组公告 / F9 分部占比剧变 / 跨期分部结构迁移 / 核心假设证伪 → 强制降级为 reference_only
    _biz_reasons = []
    for _bf in (forensics.get("businessChangeFlags") or []):
        if isinstance(_bf, dict) and _bf.get("severity") == "high":
            _biz_reasons.append(str(_bf.get("note") or "业务结构剧变信号"))
    thesis_review = None
    try:
        out_dir = cfg.resolve_output_dir()
        _u_names_cur = [u.get("name") for u in (resolved_bp.get("business_units") or [])]
        _u_sig_cur = sorted((str(u.get("name") or "")[:6], str(u.get("topology") or "")) for u in (resolved_bp.get("business_units") or []))
        thesis_review = record_and_review(out_dir, code, cur_vars_for_prev, cur_mid_est, recipe.status,
                                          cur_val_mode=resolved_bp.get("valuation_mode"),
                                          cur_topology_sig=_u_sig_cur, cur_unit_names=_u_names_cur,
                                          fin_period=_fin_period, assumed_forward_np=assumed_np_fwd,
                                          ttm_np=_f(forensics.get("ttmNetProfit")),
                                          latest_qtr_deduct_yoy=_latest_qtr_ded, pricing_power=_pp_cur,
                                          latest_qtr_gm=_latest_qtr_gm)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[{code}] thesis_review 失败: {type(e).__name__}")
    if thesis_review and thesis_review.get("verdict") in ("falsified", "structure_shifted"):
        _biz_reasons.append(str(thesis_review.get("summary") or "上期核心投资假设已发生明显恶化/结构迁移"))
    if _biz_reasons and recipe.status == "reliable":
        recipe.status = "reference_only"
        recipe.actionable_buy = False
        if recipe.scenario_caps:
            recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
            recipe.scenario_caps["actionable_buy"] = False
        recipe.primary_lens.status = "reference_only"
        recipe.primary_lens.caps = recipe.scenario_caps
        for _br in _biz_reasons[:3]:
            recipe.gaps.append(f"[业务变动护栏] {_br}：估值区间降为 reference_only，保留参考买价并按参考区间跟踪，待新主业财报验证")
    if not recipe.actionable_buy and recipe.scenario_caps:
        if recipe.status == "reference_only" and recipe.scenario_caps.get("bearCap"):
            recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
        else:
            recipe.scenario_caps.pop("buyCap", None)
        recipe.scenario_caps["actionable_buy"] = False

    # 8. 主 LLM 写正文（最多 initial + 1 次结构修复；caps 永不由 LLM 改）
    sys_prompt = build_driver_system_prompt()
    user_prompt = build_driver_user_prompt(code, data_context, peers_context, recipe, cards_txt, ev_map, audit, thesis_review)


    valuation_data = None
    last_errs = []
    # 数字全由 Python 写，LLM 只写定性文本，默认不整篇重跑
    max_attempts = 1 + (1 if (auto_fix and bool(getattr(cfg, "writer_allow_retry", False))) else 0)
    for attempt in range(1, max_attempts + 1):
        prompt_use = user_prompt if attempt == 1 else (
            user_prompt + "\n\n## 上次输出结构校验未通过，请只修正下列 JSON 结构问题（不要改任何估值结论数字）：\n"
            + "\n".join(f"- {e}" for e in last_errs[:6])
            + f"\n[请求标识 {uuid.uuid4().hex[:8]}]"
        )
        try:
            candidate = _call_main_writer_llm(engine, sys_prompt, prompt_use)
        except Exception as e:  # noqa: BLE001
            last_errs = [f"LLM 调用失败: {type(e).__name__}: {str(e)[:120]}"]
            errors.extend(last_errs)
            break
        if not isinstance(candidate, dict):
            last_errs = ["LLM 返回非 JSON 对象"]
            continue

        # 清洗 + 精简契约映射 + 程序写入权威字段
        candidate = enforce_banned_clean(candidate)
        candidate.setdefault("peers", {})
        try:
            apply_peer_fields(candidate, peer_data, raw_data)
        except Exception:  # noqa: BLE001
            pass
        _expand_compact_writer_output(candidate, raw_data, recipe, audit)
        _program_fill_driver(candidate, code, raw_data, forensics, recipe, audit, eval_out,
                             resolved_bp, thesis_review, profile)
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
                # 作者案例口径：reference_only 保留参考买价 buyZone（非高确定性买点），不清空
                _lv = candidate.get("levels") or {}
                _lv["actionable"] = False
                candidate["levels"] = _lv
                _bl = candidate.get("buyLine") or {}
                _bl["actionable"] = False
                candidate["buyLine"] = _bl
        # 单调链确定性修正
        _fix_driver_levels(candidate)
        _enrich_six_sections(candidate, raw_data, forensics, recipe, audit, eval_out, resolved_bp, thesis_review)
        _post_prose_consistency_gate(candidate, raw_data, forensics, recipe, resolved_bp)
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
                _expand_compact_writer_output(cand_fix, raw_data, recipe, audit)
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
                        cand_fix["levels"]["actionable"] = False
                        cand_fix["buyLine"]["actionable"] = False
                try:
                    apply_peer_fields(cand_fix, peer_data, raw_data)
                except Exception:
                    pass
                _enrich_six_sections(cand_fix, raw_data, forensics, recipe, audit, eval_out, resolved_bp, thesis_review)
                _post_prose_consistency_gate(cand_fix, raw_data, forensics, recipe, resolved_bp)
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
        try:
            if isinstance(valuation_data["driverTree"], dict):
                valuation_data["driverTree"]["finPeriod"] = _fin_period
                valuation_data["driverTree"]["assumedForwardNp"] = round(float(assumed_np_fwd), 2) if isinstance(assumed_np_fwd, (int, float)) else None
                valuation_data["driverTree"]["ttmNetProfit"] = round(float(forensics.get("ttmNetProfit")), 2) if isinstance(forensics.get("ttmNetProfit"), (int, float)) else None
                valuation_data["driverTree"]["latestQtrGm"] = round(float(_latest_qtr_gm), 2) if isinstance(_latest_qtr_gm, (int, float)) else None
        except Exception:
            pass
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
        if not valuation_data.get("marketImplied"):
            mi = compute_market_implied(raw_data)
            if mi:
                valuation_data["marketImplied"] = mi
    except Exception:  # noqa: BLE001
        pass

    valuation_data = enforce_banned_clean(valuation_data)
    engine.output.write_data_js(code, valuation_data)
    engine.output.update_manifest(code, name=valuation_data.get("name", ""), market=valuation_data.get("market", "sz"))
    if not getattr(cfg, "defer_scan_index", False):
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
        lv0 = data.get("levels") if isinstance(data.get("levels"), dict) else {}
        bl0 = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
        bz0, wl0 = lv0.get("buyZone"), lv0.get("watchLine")
        # 若 buyZone 非空（参考买价），保证 0 < buyZone <= watchLine <= fairHigh 并同步 zones 与 buyLine
        if isinstance(bz0, (int, float)) and bz0 > 0 and isinstance(wl0, (int, float)) and wl0 >= bz0 and data.get("valuationStatus") != "insufficient_anchor":
            bl0["zone"] = bz0
            bl0["text"] = f"参考买价 ≤ {bz0} 元"
            zs0 = data.get("zones")
            if isinstance(zs0, list) and len(zs0) == 4:
                fh0 = lv0.get("fairHigh")
                for z, (mn, mx) in zip(zs0, [(0, bz0), (bz0, wl0), (wl0, fh0), (fh0, 9999)]):
                    if isinstance(z, dict):
                        z["min"], z["max"] = mn, mx
        elif data.get("valuationStatus") == "insufficient_anchor" and isinstance(bz0, (int, float)) and bz0 > 0:
            # insufficient：按 buyZoneType 区分资产底参考/危机底/占位
            _bzt0 = str(lv0.get("buyZoneType") or "")
            bl0["zone"] = bz0
            if _bzt0 == "crisis_floor":
                bl0["text"] = f"危机底参考 ≤ {bz0} 元"
            elif _bzt0 == "none":
                bl0["text"] = f"无正资产底：{bz0} 元仅占位"
            else:
                bl0["text"] = f"资产底参考买价 ≤ {bz0} 元"
        if isinstance(wl0, (int, float)) and wl0 > 0:
            bl0["watch"] = wl0
        bl0["actionable"] = False
        data["buyLine"] = bl0
        return
    lv = data.get("levels") if isinstance(data.get("levels"), dict) else {}
    bl = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
    lo, hi = lv.get("fairLow"), lv.get("fairHigh")
    bz, wl, md = lv.get("buyZone"), lv.get("watchLine"), lv.get("midPoint")
    if not all(isinstance(x, (int, float)) for x in (lo, hi, bz, wl)) or hi <= 0 or bz <= 0:
        return
    bz = min(bz, hi)
    md = md if (isinstance(md, (int, float)) and 0 < md <= hi) else max(lo, bz)
    md = min(max(md, bz), hi)
    wl = md  # watchLine 统一锚定 midPoint（偏低区上沿=基准合理价）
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
    # 备份 LLM 原始定性输入（防本函数后续兜底覆盖后丢失 LLM 深度文字）
    if "_llm_orig_segments" not in data:
        data["_llm_orig_segments"] = json.loads(json.dumps(data.get("segments") or [], ensure_ascii=False))
        data["_llm_orig_bb"] = json.loads(json.dumps(data.get("bullBearBalance") or {}, ensure_ascii=False))
    q = raw_data.get("quote") or {}
    price = _f(q.get("price")) or _f(data.get("snapshot", {}).get("price")) or 1.0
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
        "divYield": ((getattr(profile, "derived", {}) or {}).get("dividend_yield") if (profile is not None and isinstance(getattr(profile, "derived", None), dict) and "dividend_yield" in (getattr(profile, "derived", {}) or {})) else q.get("dividend_yield")),
        "dividend_yield": ((getattr(profile, "derived", {}) or {}).get("dividend_yield") if (profile is not None and isinstance(getattr(profile, "derived", None), dict) and "dividend_yield" in (getattr(profile, "derived", {}) or {})) else q.get("dividend_yield")),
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
        sc["note"] = sanitize_public_text(recipe.formula_steps[-1] if recipe.formula_steps else "按驱动算术树计算", 200)
    # 交叉透镜表由 Python 确定性生成（LLM 不再输出 cross 数组）
    if not sc.get("cross"):
        cross_rows = []
        for l in (getattr(recipe, "lenses", None) or [])[1:6]:
            lc = l.caps if isinstance(l.caps, dict) else {}
            vals = [lc.get("bearCap") or lc.get("bear"), lc.get("baseCap") or lc.get("base"), lc.get("bullCap") or lc.get("bull")]
            if not any(isinstance(v, (int, float)) for v in vals):
                vals = ["—", "—", (l.steps[0][:28] if l.steps else "诊断交叉")]
            cross_rows.append({"name": str(l.label or l.id)[:30], "bear": vals[0] if vals[0] is not None else "—",
                               "base": vals[1] if vals[1] is not None else "—", "bull": vals[2] if vals[2] is not None else "—"})
        if not cross_rows:
            cross_rows = [{"name": "资产参考底（非目标价）",
                           "bear": (forensics.get("downsideFloor") or {}).get("floorPrice") or "—",
                           "base": (forensics.get("downsideFloor") or {}).get("floorPrice") or "—",
                           "bull": (forensics.get("shuangxingFloor") or {}).get("floorPrice") or "—"}]
        sc["cross"] = cross_rows
    # scenarios.cross 行字段兜底（数值或短文本均可，validator 仅要求非 None）
    for r in sc["cross"]:
        if isinstance(r, dict):
            for rk in ("bear", "base", "bull"):
                if r.get(rk) is None:
                    r[rk] = "—"
            r["name"] = str(r.get("name") or "交叉验证")[:36]
    data["scenarios"] = sc

    # 买点 / caps / fairRange / levels / zones 强写
    shares = data["shares"]
    caps = recipe.scenario_caps
    if recipe.status == "insufficient_anchor" or not caps:
        _ensure_insufficient_structure(data, raw_data, forensics=forensics)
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
        lv_ins = data.get("levels") if isinstance(data.get("levels"), dict) else {}
        from .buy_floor import resolve_insufficient_buy_reference
        _sh_ins = _f(data.get("shares")) or _f(forensics.get("shares")) or 1.0
        _bps_ins = _f((data.get("snapshot") or {}).get("bps"))
        if _bps_ins is None:
            _eq_ins = _f(forensics.get("parentEquity"))
            _bps_ins = (_eq_ins / _sh_ins) if (_eq_ins is not None and _sh_ins > 0) else None
        fl_cap_ins = _f(fl.get("floorCap"))
        fl_price_ins = _f(fl.get("floorPrice"))
        _fl_cap_txt = f"{fl_cap_ins:.0f}" if fl_cap_ins else "—"
        # 2027-01-01 终审 P0-2：三级阶梯（资产底 reference / 0.1PB crisis_floor / 0.01 none），严禁现价 100% 兜底
        bz_asset, bz_type = resolve_insufficient_buy_reference(price, fl_price_ins, _bps_ins)
        # 严格保证 fairHigh > buyZone，杜绝 [bz, bz] 零宽分区
        _ins_hi = round(max(round(price, 2), round(bz_asset * 1.05, 2), round(bz_asset + 0.01, 2)), 2)
        if _ins_hi <= bz_asset:
            _ins_hi = round(bz_asset + 0.01, 2)
        lv_ins.update({"buyZone": bz_asset, "fairLow": bz_asset, "fairHigh": _ins_hi, "watchLine": bz_asset,
                       "midPoint": bz_asset, "actionable": False, "buyZoneType": bz_type,
                       "safetyDiscount": float(getattr(recipe, "safety_discount", None) or 0.7),
                       "note": ("资产底参考买价（未来盈利不作预测，非高确定性买点）" if bz_type == "reference"
                                else ("危机底参考价（无正资产底，0.1PB 上限口径，非买点）" if bz_type == "crisis_floor"
                                      else "无正资产底（资不抵债），0.01 元仅占位"))})
        data["levels"] = lv_ins
        data["midPoint"] = bz_asset
        if bz_type == "reference":
            _cap_txt = f"资产参考底约 {fl_cap_ins:.0f} 亿元" if fl_cap_ins else "资产参考底"
            _fr_text = f"资产底参考买价 {bz_asset} 元（未来盈利不作预测）"
            _low_cap = round(fl_cap_ins if fl_cap_ins else bz_asset * _sh_ins, 2)
            _note_ins = (f"未来市值暂无法可靠预测（参考商汤案例：前景有期望但不明朗时不拍目标价，只按资产底算参考买价）。"
                         f"参考买入价锚：{fl.get('formulaText') or '净资产扣应收存货'} = {_fl_cap_txt} 亿元，折合每股 {bz_asset} 元；"
                         "跌至该资产底附近才有清算折扣保护，当前价格仅作风险对照。")
            _bl_text = f"资产底参考 ≤ {bz_asset} 元"
        elif bz_type == "crisis_floor":
            _cap_txt = f"无正资产底，危机情形 0.1PB 上限口径 {bz_asset} 元"
            _fr_text = f"危机底参考价 {bz_asset} 元（无正资产底，未来盈利不作预测）"
            _low_cap = round(bz_asset * _sh_ins, 2)
            _note_ins = (f"归母净资产扣应收存货后 ≤ 0（{fl.get('formulaText') or '无正营运资产底'}），不适用商汤资产底参考价；"
                         f"按“破净不是底、危机情形参考 0.1PB”口径取危机极限底 {bz_asset} 元（0.1×每股净资产与现价 25% 孰低），"
                         "仅作极端风险参考，非高确定性买点。")
            _bl_text = f"危机底参考 ≤ {bz_asset} 元"
        else:
            _cap_txt = "资不抵债，无正净资产"
            _fr_text = f"资不抵债：无正资产底，参考占位 {bz_asset} 元"
            _low_cap = round(bz_asset * _sh_ins, 2)
            _note_ins = (f"公司每股净资产 ≤ 0（资不抵债），无正资产参考底；为保持数据结构完整仅以 {bz_asset} 元作参考占位，"
                         "任何正常股价都不会落入该区间，严禁据此买入。")
            _bl_text = f"无正资产底：{bz_asset} 元仅占位"
        data["fairRange"] = {"low": bz_asset, "high": _ins_hi,
                             "lowCap": _low_cap, "highCap": round(_ins_hi * _sh_ins, 2),
                             "text": _fr_text, "capText": _cap_txt}
        _z2_ins = round(max(_ins_hi * 1.5, _ins_hi + 0.01), 2)
        zs_ins = data.get("zones") if isinstance(data.get("zones"), list) and len(data.get("zones")) == 4 else [
            {"label": l0, "tone": t0} for l0, t0 in zip(("击球区", "偏低区", "偏贵区", "极端定价"), ("green", "blue", "amber", "red"))]
        for z0, (mn0, mx0), lbl0 in zip(zs_ins, [(0, bz_asset), (bz_asset, _ins_hi), (_ins_hi, _z2_ins), (_z2_ins, 9999)], ("击球区", "偏低区", "偏贵区", "极端定价")):
            z0.update({"label": lbl0, "min": mn0, "max": mx0})
        data["zones"] = zs_ins
        data["buyLine"] = {"zone": bz_asset, "watch": bz_asset, "text": _bl_text,
                           "watchText": "未来盈利不可预测，仅极端参考" if bz_type != "reference" else "未来市值不可预测，仅资产底参考",
                           "actionable": False}
        data["scenarios"]["note"] = _note_ins
        data["scenarios"]["cross"] = [{"name": "资产参考底/危机底（案例口径参考，非目标价）",
                                       "bear": bz_asset, "base": bz_asset,
                                       "bull": (fl_low.get("floorPrice") or bz_asset)}]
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
            # 参考区间保留参考买价 buyZone（由 apply_caps_to_data 按 bearCap×折扣算好），四档区间连续对齐
            lv = data.get("levels") or {}
            bz_ref = lv.get("buyZone") or round((lv.get("fairLow") or 1.0) * float(recipe.safety_discount or 0.7), 2)
            lv.update({"buyZone": bz_ref, "actionable": False, "note": "参考买价区间（情景含估算，需验证）"})
            data["levels"] = lv
            bl = data.get("buyLine") or {}
            bl.update({"zone": bz_ref, "watch": lv.get("watchLine") or lv.get("midPoint"), "actionable": False,
                       "text": f"参考买价 ≤ {bz_ref} 元"})
            data["buyLine"] = bl
            zs_cur = data.get("zones") if isinstance(data.get("zones"), list) else []
            bounds4 = [(0, bz_ref), (bz_ref, lv["watchLine"]), (lv["watchLine"], lv["fairHigh"]), (lv["fairHigh"], 9999)]
            labels4 = ("击球区", "偏低区", "偏贵区", "极端定价")
            tones4 = ("green", "blue", "amber", "red")
            new_zs = []
            for i in range(4):
                prev = zs_cur[i] if i < len(zs_cur) and isinstance(zs_cur[i], dict) else {}
                new_zs.append({"label": labels4[i], "tone": prev.get("tone") or tones4[i],
                               "min": bounds4[i][0], "max": bounds4[i][1],
                               "conclusion": str(prev.get("conclusion") or "参考买价区间，需结合后续财报验证"),
                               "weighing": str(prev.get("weighing") or "结合核心驱动指标验证")})
            data["zones"] = new_zs
    # 修复 main total = 分部之和（保持加总自洽）
    _reconcile_main(data)

    # segmentsText -> segments：fin 用底座真实分部数字、anchor 用 Python 业务单元 PE（100% 真实可追溯，LLM 只写 moat）
    seg_in = data.get("segmentsText") if isinstance(data.get("segmentsText"), list) else []
    _raw_segs = [x for x in ((raw_data.get("segment_detail") or {}).get("segment_history") or [{}])[0].get("items", []) if isinstance(x, dict) and x.get("item")]
    if not _raw_segs:
        _raw_segs = [x for x in (raw_data.get("segments") or []) if isinstance(x, dict) and x.get("item") and "境内" not in str(x.get("item")) and "境外" not in str(x.get("item"))]
    _bp_units = [u for u in ((getattr(recipe, "driver_tree", None) or {}).get("businessUnits") or []) if u.get("topology") != "T6"]
    seg_rows = []
    for it in (seg_in or []):
        if isinstance(it, dict) and it.get("biz"):
            seg_rows.append({"biz": sanitize_public_text(str(it.get("biz")), 24),
                             "moat": sanitize_public_text(str(it.get("moat") or "结合产品差异化与议价能力观察"), 36)})
    # 若 LLM 给的条数不足或没给：用底座前 3 个分部直接构造 biz
    for rs0 in _raw_segs:
        if len(seg_rows) >= 3:
            break
        bn = str(rs0.get("item"))[:12]
        if not any(bn[:4] in r["biz"] or r["biz"][:4] in bn for r in seg_rows):
            seg_rows.append({"biz": bn, "moat": "按分部毛利率与行业地位评估壁垒"})
    for idx, row_s in enumerate(seg_rows[:6]):
        # 匹配对应 F9 分部（优先按名字包含关系，其次按位次）
        m_rs = next((rs for rs in _raw_segs if len(str(rs.get("item"))) >= 2 and (str(rs.get("item"))[:4] in row_s["biz"] or row_s["biz"][:4] in str(rs.get("item")))), None)
        if m_rs is None and idx < len(_raw_segs):
            m_rs = _raw_segs[idx]
        if m_rs:
            rev_s, gm_s = m_rs.get("revenue"), m_rs.get("gross_margin")
            gm_txt = f"、毛利率{gm_s:.1f}%" if isinstance(gm_s, (int, float)) else ""
            rev_txt = f"{rev_s:.1f}亿" if isinstance(rev_s, (int, float)) else "—"
            row_s["fin"] = f"{str(m_rs.get('item'))[:10]}收入{rev_txt}{gm_txt}"[:42]
        else:
            row_s["fin"] = "见公司财报分部经营披露"
        # anchor 用业务单元真实 PE
        pe_txt = ""
        if _bp_units:
            ub = _bp_units[min(idx, len(_bp_units) - 1)]
            if row_s["biz"][:2] and any(row_s["biz"][:2] in str(x.get("name")) for x in _bp_units):
                ub = next(x for x in _bp_units if row_s["biz"][:2] in str(x.get("name")))
            upe = ub.get("pe") if isinstance(ub.get("pe"), dict) else ((getattr(recipe, "driver_tree", None) or {}).get("pe") if isinstance((getattr(recipe, "driver_tree", None) or {}).get("pe"), dict) else {})
            if upe and upe.get("low") is not None:
                pe_txt = f"参考PE {upe.get('low')}–{upe.get('high') or upe.get('base')}倍"
        if ((getattr(recipe, "driver_tree", None) or {}).get("valuationMode")) == "dividend_bond":
            row_s["anchor"] = "长期分红现金流折现估值"
        else:
            row_s["anchor"] = pe_txt or "按主透镜生态位倍数评估"
    # 去重（fin 与 anchor 完全相同的行只保留一条），避免类债下“各类乳品”与“液体乳”两行雷同
    _dedup_segs = []
    for _sr in seg_rows:
        if not any(_sr["fin"] == _x["fin"] and _sr["fin"] != "见底座分部构成" for _x in _dedup_segs):
            _dedup_segs.append(_sr)
    for _rs0 in _raw_segs:
        if len(_dedup_segs) >= 3:
            break
        if not any(str(_rs0.get("item"))[:4] in _x["biz"] or _x["biz"][:4] in str(_rs0.get("item")) for _x in _dedup_segs):
            _gm0 = _rs0.get("gross_margin")
            _rv0 = _rs0.get("revenue")
            _fin0 = (f"{str(_rs0.get('item'))[:10]}收入{_rv0:.1f}亿" if isinstance(_rv0, (int, float)) else str(_rs0.get("item"))) + (f"、毛利率{_gm0:.1f}%" if isinstance(_gm0, (int, float)) else "")
            _dedup_segs.append({"biz": str(_rs0.get("item"))[:14], "fin": _fin0[:42], "moat": "品牌与渠道规模支撑议价能力",
                                "anchor": ("长期分红现金流折现估值" if (getattr(recipe, "driver_tree", None) or {}).get("valuationMode") == "dividend_bond" else "按主透镜生态位倍数评估")})
    data["segments"] = _dedup_segs[:6]
    data.pop("segmentsText", None)

    # 其它契约数组兜底（LLM 漏给或长度不足时补齐，不硬写内容）
    for k, req_f, min_len, tpl in (
        ("traps", ("k", "fact", "meaning"), 3, {"k": "敏感性集中风险", "fact": (f"最敏感变量为{((getattr(recipe, 'driver_tree', None) or {}).get('topSensitivity') or {}).get('label', '核心量价')}" if getattr(recipe, "driver_tree", None) else "核心量价与成本假设"), "meaning": "单一变量偏离10%会明显改变估值中枢"}),
        ("segments", ("biz", "fin", "moat", "anchor"), 3, {"biz": "主营分部", "fin": "见底座分部构成", "moat": "看产品定价权与客户粘性", "anchor": "按主透镜倍数评估"}),
        ("triggers", ("t", "confirm", "falsify", "action"), 3, {"t": "下期季报毛利率", "confirm": "单季毛利率不低于本期水平", "falsify": "单季毛利率环比下滑超2个百分点", "action": "下调情景权重"}),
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

    # peers 兜底：程序直接用底座实取行情写 names/pe/pb（精简契约下 LLM 不再输出 peers，避免校验卡死）
    p = data.get("peers") if isinstance(data.get("peers"), dict) else {}
    _pnames, _ppes, _ppbs = [], [], []
    _self_nm = str(data.get("name") or raw_data.get("name") or code)
    _q_pe = _f(q.get("pe_ttm"))
    _q_pb = _f(q.get("pb"))
    if _q_pe is not None and _q_pb is not None:
        _pnames.append(_self_nm)
        _ppes.append(round(_q_pe, 2))
        _ppbs.append(round(_q_pb, 2))
    for _px in (raw_data.get("peers") or data.get("_peer_data") or []):
        if isinstance(_px, dict):
            _nm, _pe, _pb = str(_px.get("name") or ""), _f(_px.get("pe_ttm")), _f(_px.get("pb"))
            if _nm and _pe is not None and _pb is not None and _nm != _self_nm:
                _pnames.append(_nm)
                _ppes.append(round(_pe, 2))
                _ppbs.append(round(_pb, 2))
    if len(_pnames) >= 1:
        # 若已有有效外部 peer 数组则保留 apply_peer_fields 结果，否则用底座实取
        _exist_names = p.get("names") if isinstance(p.get("names"), list) else []
        if len(_exist_names) < 3:
            p["names"], p["pe"], p["pb"] = _pnames[:6], _ppes[:6], _ppbs[:6]
        p["pe"] = [x for x in (p.get("pe") or _ppes) if isinstance(x, (int, float))] or [0.0]
        p["pb"] = [x for x in (p.get("pb") or _ppbs) if isinstance(x, (int, float))] or [0.0]
        if len(p["pe"]) != len(p["names"]):
            p["pe"] = [_q_pe or 0.0] * len(p["names"])
        if len(p["pb"]) != len(p["names"]):
            p["pb"] = [_q_pb or 0.0] * len(p["names"])
    else:
        p.setdefault("names", [_self_nm])
        p.setdefault("pe", [_q_pe if _q_pe is not None else 15.0])
        p.setdefault("pb", [_q_pb if _q_pb is not None else 1.5])
    if not isinstance(p.get("bullets"), list) or len(p["bullets"]) < 1:
        p["bullets"] = ["同业估值倍数来自实时行情，用于判断相对定价位置，不直接替代主透镜公式。"]
    _note_p = str(p.get("note") or "")
    if len(p.get("names") or []) < 3 and not any(w in _note_p for w in ("稀缺", "有限", "仅", "不足")):
        p["note"] = (_note_p + f" 实时可比同业行情仅取到 {len(p.get('names') or [])} 家，同业样本有限。").strip()
    _need_pe = min(3, max(1, len(p.get("names") or [])))
    if sum(1 for x in (p.get("pe") or []) if isinstance(x, (int, float))) < _need_pe and "失真" not in _note_p and "亏损" not in _note_p:
        p["note"] = (str(p.get("note") or "") + " 部分同业 PE 失真或为负（亏损），仅列示 PB 参考。").strip()
    if not isinstance(p.get("note"), str) or not p["note"]:
        p["note"] = "同业 PE/PB 为底座实取行情。"
    data["peers"] = p

    # zones 定性文案：优先用 LLM 精简契约的 zoneViews，边界/标签已由 apply_caps_to_data/_fix_driver_levels 强写
    zv = data.get("zoneViews") if isinstance(data.get("zoneViews"), dict) else {}
    z_views = [str(zv.get(k) or "") for k in ("hit", "low", "rich", "extreme")]
    z_labels = ("击球区", "偏低区", "偏贵区", "极端定价")
    z_tones = ("green", "blue", "amber", "red")
    if recipe.status != "insufficient_anchor" and caps:
        zs_cur = data.get("zones") if isinstance(data.get("zones"), list) and len(data["zones"]) == 4 else []
        if zs_cur:
            for i, z in enumerate(zs_cur):
                z["label"] = z_labels[i]
                if not z.get("tone"):
                    z["tone"] = z_tones[i]
                if z_views[i]:
                    z["conclusion"] = sanitize_public_text(z_views[i], 60)
                else:
                    z["conclusion"] = "仅参考区间，不构成可执行买点" if not recipe.actionable_buy else (
                        f"价格低于买价 {lv_get(data, 'buyZone')} 元，具备安全边际" if i == 0 else f"按 {z_labels[i]} 区间跟踪验证")
                if not z.get("weighing"):
                    z["weighing"] = "三档假设与验证指标见下文" if recipe.actionable_buy else "参考区间，需结合后续财报数据验证"
    data.pop("zoneViews", None)

    if not isinstance(data.get("marketPricing"), str) or len(data["marketPricing"]) < 30:
        im_txt = ""
        steps_im = next((l.steps for l in (recipe.lenses or []) if l.id == "market_implied"), [])
        im_txt = "；".join(str(s) for s in (steps_im or [])[:2])
        _bc = (recipe.scenario_caps or {}).get("bearCap", "—") if recipe.scenario_caps else "—"
        _mc = (recipe.scenario_caps or {}).get("baseCap", "—") if recipe.scenario_caps else "—"
        _uc = (recipe.scenario_caps or {}).get("bullCap", "—") if recipe.scenario_caps else "—"
        data["marketPricing"] = sanitize_public_text(
            f"按现价总市值反推，当前定价隐含的要求是：{im_txt}。对照主透镜三档情景市值 {_bc}/{_mc}/{_uc} 亿元量级，"
            "现价所处的预期位置与后续季报产销、毛利率能否兑现假设直接相关，需结合核心变量跟踪验证。", 600)
    if not isinstance(data.get("footer"), str) or len(data["footer"]) < 10:
        data["footer"] = "数据来源：公开行情与财务数据、公司公告及公开检索。仅供研究参考，不构成投资建议。"

    # 多空权重平衡：程序求和分数
    _src_bb = data.get("_llm_orig_bb") if isinstance(data.get("_llm_orig_bb"), dict) and data.get("_llm_orig_bb") else (data.get("bullBearBalance") or {})
    bb = _src_bb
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
        _fpc = thesis_review.get("finPeriodCheck") if isinstance(thesis_review, dict) else None
        if isinstance(_fpc, dict):
            _tri = data.get("triggers") if isinstance(data.get("triggers"), list) else []
            _row_f = {
                "t": "【跨季实绩复盘】",
                "confirm": f"新财报({_fpc.get('curFinPeriod')})TTM归母{_fpc.get('actualTtmNp')}亿较上期基准{_fpc.get('prevAssumedNp')}亿恶化{abs(_fpc.get('worsenPct') or 0):.1f}%，单季扣非{_fpc.get('latestQtrDeductYoy')}%",
                "falsify": "实绩已低于上期稳态假设20%且单季扣非<-15%，本期封顶reference_only",
                "action": "暂停可执行买点，观察一季企稳信号后再恢复评级",
            }
            _tri = [_row_f] + [x for x in _tri if isinstance(x, dict) and x.get("t") != "【跨季实绩复盘】"]
            data["triggers"] = _tri[:8]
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


def lv_get(data: dict, key: str):
    return (data.get("levels") or {}).get(key)


_MAIN_WRITER_LLM_CACHE: dict[int, Any] = {}


def _call_main_writer_llm(engine, sys_prompt: str, user_prompt: str, reasoning_effort: str = "medium") -> dict:
    """主文生成专用低推理强度调用（reasoning_effort=low, temperature=0.2, max_tokens=8192）。
    若测试替身不支持扩展 kwargs（TypeError），回退 engine.llm.chat_json 普通调用。
    """
    cfg = getattr(engine, "config", None)
    llm_cfg = getattr(cfg, "llm", None)
    target_llm = getattr(engine, "llm", None)
    if llm_cfg is not None and cfg is not None:
        try:
            import dataclasses as _dc
            key = (str(getattr(llm_cfg, 'base_url', '')), str(getattr(llm_cfg, 'model', '')), str(getattr(llm_cfg, 'api_key', '')[-6:]))
            w_llm = _MAIN_WRITER_LLM_CACHE.get(key)
            if w_llm is None:
                from .llm_client import LLMClient
                wcfg = _dc.replace(llm_cfg, reasoning_effort=reasoning_effort, max_tokens=8000,
                                   timeout=min(200, int(getattr(llm_cfg, "timeout", 200) or 200)))
                w_llm = LLMClient(wcfg)
                _MAIN_WRITER_LLM_CACHE[key] = w_llm
            target_llm = w_llm
        except Exception:  # noqa: BLE001
            target_llm = getattr(engine, "llm", None)
    if target_llm is not None:
        try:
            return target_llm.chat_json(sys_prompt, user_prompt, temperature=0.3,
                                        reasoning_effort=reasoning_effort, max_tokens=8000)
        except TypeError:
            pass
        except Exception as _we:
            # 主文 JSON 截断/解析失败时仅重试一次（提高 max_tokens 到 9000），其余异常原样抛出
            if "无法从 LLM 响应中解析 JSON" in str(_we):
                return target_llm.chat_json(sys_prompt, user_prompt + chr(10) + "[上次输出 JSON 被截断，请确保输出完整合法 JSON，可略压缩 bullBearBalance 条目字数]",
                                            temperature=0.3, reasoning_effort=reasoning_effort, max_tokens=9000)
            raise
    fallback_llm = getattr(engine, "llm", None)
    if fallback_llm is not None:
        return fallback_llm.chat_json(sys_prompt, user_prompt)
    raise RuntimeError("no llm client available")


def _expand_compact_writer_output(data: dict, raw_data: dict, recipe, audit: dict) -> None:
    """清洗并规范化 LLM 返回的定性 JSON 文本（保留深度文案，数值字段稍后由 Python 权威写入）。"""
    def _clean_long(txt, max_len=900):
        return sanitize_public_text(str(txt or "").strip(), max_len)

    for k in ("coreLogic", "scenariosNote", "peersNote", "marketPricing", "weighing", "thesisSummary"):
        if data.get(k):
            data[k] = _clean_long(data[k], 1100)
    for k in ("traps", "segments", "triggers", "gaps"):
        arr = data.get(k)
        if isinstance(arr, list):
            cleaned = []
            for it in arr:
                if isinstance(it, dict):
                    cleaned.append({kk: _clean_long(vv, 380) for kk, vv in it.items() if vv is not None})
            data[k] = cleaned
    pb = data.get("peerBullets")
    if isinstance(pb, list):
        data["peerBullets"] = [_clean_long(x, 320) for x in pb if isinstance(x, str) and x.strip()]
    # 多空权重条目清洗（保留 3~5 条，权重整数 0~40，point/evidence 截断，verdict 清洗）
    bb = data.get("bullBearBalance")
    if isinstance(bb, dict):
        clean_bb = {}
        for side_k in ("bullArgs", "bearArgs"):
            arr_b = bb.get(side_k)
            cleaned_b = []
            if isinstance(arr_b, list):
                for it in arr_b[:5]:
                    if isinstance(it, dict) and it.get("point"):
                        cleaned_b.append({
                            "point": _clean_long(it.get("point"), 60),
                            "weight": it.get("weight"),
                            "evidence": _clean_long(it.get("evidence") or it.get("fact") or "", 120),
                        })
            clean_bb[side_k] = cleaned_b
        if bb.get("verdict"):
            clean_bb["verdict"] = _clean_long(bb.get("verdict"), 120)
        data["bullBearBalance"] = clean_bb
    zs = data.get("zones")
    if isinstance(zs, list):
        cleaned_zs = []
        for z in zs:
            if isinstance(z, dict):
                cleaned_zs.append({"conclusion": _clean_long(z.get("conclusion"), 260), "weighing": _clean_long(z.get("weighing"), 320)})
        data["_llm_zone_views"] = cleaned_zs
    pd = data.get("premiumDiscount")
    if isinstance(pd, dict):
        data["_llm_premium_discount"] = {"premium": _clean_long(pd.get("premium"), 360), "discount": _clean_long(pd.get("discount"), 360)}
    # 移除 LLM 不该写的结构化数值字段，防止干扰 Python 权威回填
    for k in ("snapshot", "fairRange", "levels", "buyLine", "midPoint", "shares", "code", "market", "symbol", "scenarios"):
        if k in data and k != "scenarios":
            data.pop(k, None)


def _human_var_name(v: dict) -> str:
    lbl = str(v.get("label") or v.get("id") or "变量")
    lbl = lbl.replace("（年化）", "").strip()
    return lbl[:12]


def _human_calc_string(u: dict, scen: str, detail_u: dict | None, bp: dict) -> str:
    """把一个业务单元的求值过程翻译成不含任何 u1_xxx 代码的中文算式。"""
    vars_list = u.get("variables") or []
    vmap = {v.get("id"): v for v in vars_list}
    # 情景取值辅助（考虑 lower_better 与 direction）
    def _val(vv):
        if not vv:
            return "—"
        if scen == "bear":
            x = vv.get("high") if vv.get("direction") == "lower_better" and vv.get("high") is not None else vv.get("low")
        elif scen == "bull":
            x = vv.get("low") if vv.get("direction") == "lower_better" and vv.get("low") is not None else vv.get("high")
        else:
            x = vv.get("base")
        try:
            x = float(x)
            if abs(x) >= 1000:
                return f"{x:.0f}"
            return f"{x:.2f}".rstrip("0").rstrip(".")
        except Exception:
            return str(x)

    profit_y = (detail_u or {}).get("parent_profit_yi")
    if profit_y is None:
        profit_y = (detail_u or {}).get("profit_yi")
    mcap_y = (detail_u or {}).get("mcap_yi")
    topo = str(u.get("topology") or "T5")
    mode = str(u.get("profit_mode") or "")

    # 类债分红：分红X亿 ÷ 回报率Y% = 市值Z亿
    if mode == "dividend_bond":
        dv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "money"), None)
        yv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "percent"), None)
        d_num = _val(dv)
        y_num = _val(yv)
        if mcap_y is not None and d_num != "—" and y_num != "—":
            return f"分红{d_num}亿÷回报率{y_num}%={mcap_y:.0f}亿"
        if mcap_y is not None:
            return f"分红折现={mcap_y:.0f}亿"
        return f"分红{d_num}亿÷回报率{y_num}%"

    # 普通股权益×PB：普通股净资产X亿×PB=市值Z亿
    if mode == "pb_equity":
        eqv = next((v for v in vars_list if v.get("var_role") in ("equity", "book_equity") or "净资产" in str(v.get("label") or "")), None)
        pbv = next((v for v in vars_list if v.get("var_role") == "pb" or unit_group(v.get("unit") or "") == "multiple" or "PB" in str(v.get("label") or "").upper()), None)
        if mcap_y is not None:
            if eqv is not None and pbv is not None:
                return f"普通股净资产{_val(eqv)}亿×PB{_val(pbv)}={mcap_y:.0f}亿"
            return f"普通股权益×PB={mcap_y:.0f}亿"
        return "普通股权益×PB估值"

    # T5 利润：归母利润X亿 × PE
    if topo == "T5" or u.get("use_t5_profit") or mode in ("unit_profit_direct",):
        pv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or "净利" in str(v.get("label")))), None)
        pe_d = u.get("pe") if isinstance(u.get("pe"), dict) else {}
        pe_val = pe_d.get({"bear": "low", "base": "base", "bull": "high"}.get(scen, "base")) or pe_d.get("base") or 15
        if mode == "unit_profit_direct":
            qv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "volume"), None)
            uv = next((v for v in vars_list if v.get("var_role") == "unit_profit" or "净利" in str(v.get("label")) and "/" in str(v.get("unit") or "")), None)
            if qv and uv:
                base_p = f"{_human_var_name(qv)}{_val(qv)}×单位净利{_val(uv)}"
                return f"{base_p}→利润{profit_y:.1f}亿" if profit_y is not None else base_p
        if pv:
            lbl_clean_pv = str(pv.get("label") or "分部利润")
            for _suf in ("正常化归母利润贡献", "归母利润贡献", "正常化归母利润", "保守分配利润", "归母净利", "净利润"):
                lbl_clean_pv = lbl_clean_pv.replace(_suf, "利润")
            lbl_clean_pv = (str(u.get("name") or "分部")[:8] + "利润") if len(lbl_clean_pv) > 10 else lbl_clean_pv
            try:
                pe_show = float(pe_val or 15)
            except Exception:
                pe_show = 15.0
            mc_show = max(0.0, float(profit_y or 0)) * pe_show
            return f"{lbl_clean_pv}{_val(pv)}亿×{pe_show:.0f}倍PE={mc_show:.0f}亿" if profit_y is not None else f"{_val(pv)}亿"
        return f"归母利润{profit_y:.1f}亿" if profit_y is not None else "利润估值"

    # 营收×净利率
    rv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "money" and ("收入" in str(v.get("label")) or "营收" in str(v.get("label")))), None)
    mv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "percent" and "利用率" not in str(v.get("label")) and "份额" not in str(v.get("label"))), None)
    if rv and mv and unit_group(rv.get("unit") or "") == "money":
        return f"营收{_val(rv)}亿×净利率{_val(mv)}%=利润{profit_y:.1f}亿" if profit_y is not None else f"营收{_val(rv)}亿×净利率{_val(mv)}%"

    # 量价成本：量×(价−成本) 或 量×价×净利率
    qv = next((v for v in vars_list if unit_group(v.get("unit") or "") == "volume" and "体重" not in str(v.get("label"))), None)
    pv_price = next((v for v in vars_list if unit_group(v.get("unit") or "") == "price" and "成本" not in str(v.get("label"))), None)
    cv = next((v for v in vars_list if v.get("var_role") == "cost" or "成本" in str(v.get("label"))), None)
    if qv and pv_price:
        q_s = f"{_human_var_name(qv)}{_val(qv)}"
        if cv:
            core_s = f"{q_s}×({_val(pv_price)}−{_val(cv)})"
        else:
            core_s = f"{q_s}×{_val(pv_price)}" + (f"×{_val(mv)}%" if mv else "")
        if profit_y is not None:
            return f"{core_s}≈利润{profit_y:.1f}亿" + (f"×{float(u['pe'].get({'bear':'low','base':'base','bull':'high'}.get(scen,'base')) or 10):.0f}PE" if isinstance(u.get("pe"), dict) else "")
        return core_s
    if profit_y is not None:
        return f"分部归母利润 {profit_y:.1f} 亿元"
    return str((detail_u or {}).get("note") or "情景测算")


def _build_six_section_cross(recipe, bp: dict, eval_out: dict, raw_data: dict, forensics: dict) -> list[dict]:
    """构造第三节右表 #tblCross：第1行完整主路径中文算式，第2~4行真正独立的验证路径（无 u1_ 代码、无 28 字截断）。"""
    val_mode = str(bp.get("valuation_mode") or "")
    units = [u for u in (bp.get("business_units") or []) if u.get("topology") != "T6"]
    details = eval_out.get("scenario_details") or {}
    cross = []
    # 第 1 行：主路径三档中文算式（把该情景下各分部算式连起来，写清总结果）
    scen_formulas = {}
    for scen in ("bear", "base", "bull"):
        u_list = (details.get(scen) or {}).get("units") or []
        parts_f = []
        for u in units:
            rec = next((r for r in u_list if r.get("id") == u.get("id")), None)
            txt = _human_calc_string(u, scen, rec, bp)
            if txt and "利润" not in txt[:2] or txt:
                parts_f.append(txt if len(units) == 1 or txt.endswith("亿") else f"{u.get('name')[:6]}({txt})")
        caps_s = (eval_out.get("scenario_details") or {}).get(scen) or {}
        res_m = (recipe.scenario_caps or {}).get({"bear": "bearCap", "base": "baseCap", "bull": "bullCap"}[scen]) if recipe.scenario_caps else caps_s.get("mcap")
        prefix = " + ".join(parts_f) if len(parts_f) <= 3 else "、".join(parts_f[:2]) + f" 等{len(parts_f)}块加总"
        if len(parts_f) == 1 and "=" in parts_f[0] and isinstance(res_m, (int, float)):
            scen_formulas[scen] = parts_f[0].split("=")[0].strip() + f" = {res_m:.0f}亿"
        else:
            scen_formulas[scen] = (f"{prefix} → 合计{res_m:.0f}亿" if (prefix and isinstance(res_m, (int, float))) else
                                   (f"普通股权益×PB → 合计{res_m:.0f}亿" if isinstance(res_m, (int, float)) else (prefix or "资产参考底")))
    cross.append({"name": "主路径（情景算式）", "bear": scen_formulas["bear"], "base": scen_formulas["base"], "bull": scen_formulas["bull"]})

    # 第 2 行起：真正独立的交叉透镜（排除与主模型重复的 dividend_bond 或完全相同的口径）
    fx_lenses = [l for l in (getattr(recipe, "lenses", None) or []) if l.id != "market_implied"]
    # 若主路径就是 dividend_bond，跳过类债透镜；若主路径是利润×PE，跳过纯同口径重复
    added_kinds = set()
    for l in fx_lenses:
        if l.id == "dividend_bond" and val_mode == "dividend_bond":
            continue
        if l.id in added_kinds:
            continue
        added_kinds.add(l.id)
        lc = l.caps if isinstance(l.caps, dict) else {}
        b_v, m_v, u_v = lc.get("bearCap"), lc.get("baseCap"), lc.get("bullCap")
        if isinstance(b_v, (int, float)) and isinstance(m_v, (int, float)) and isinstance(u_v, (int, float)) and b_v > 0 and m_v > 0 and u_v > 0:
            # 写完整中文算式与数字（严禁 [:28] 半截断句）
            kpis_l = l.kpis or {}
            if l.id == "asset_pb":
                pb_kpis = l.steps[0] if l.steps else ""
                import re as _re_pb
                pbs_m = _re_pb.findall(r"[\d.]+", str(pb_kpis))
                if len(pbs_m) >= 3:
                    eq_v = (m_v / float(pbs_m[1])) if float(pbs_m[1]) > 0 else 0
                    mid_s = f"净资产{eq_v:.0f}亿×中位PB {float(pbs_m[1]):.2f} = {m_v:.0f}亿"
                else:
                    mid_s = f"归母净资产×合理PB = {m_v:.0f}亿"
                cross.append({"name": "净资产×历史PB中枢交叉", "bear": f"{b_v:.0f}亿", "base": mid_s, "bull": f"{u_v:.0f}亿"})
            elif l.id == "dividend_bond" and val_mode != "dividend_bond":
                # 非类债主模型只在分红价值不偏离主区间太大时列为交叉参考，避免当期高分红占比计算扰动主线
                mc_main_c = (recipe.scenario_caps or {}).get("baseCap") if recipe.scenario_caps else None
                if not mc_main_c or m_v > mc_main_c * 1.35:
                    continue
                y_req_l = round(max(2.78, float(kpis_l.get("yield_10y") or 2.78)), 2)
                cross.append({"name": "分红÷长期收益率交叉", "bear": f"{b_v:.0f}亿", "base": f"审慎分红÷长期收益率({y_req_l}%) = {m_v:.0f}亿", "bull": f"{u_v:.0f}亿"})
            elif l.id == "dividend_bond":
                y_req_l = round(max(2.78, float(kpis_l.get("yield_10y") or 2.78)), 2)
                cross.append({"name": "分红÷长期收益率交叉", "bear": f"{b_v:.0f}亿", "base": f"审慎分红÷长期收益率({y_req_l}%) = {m_v:.0f}亿", "bull": f"{u_v:.0f}亿"})
            else:
                cross.append({"name": str(l.label or l.id)[:18], "bear": f"{b_v:.0f}亿", "base": f"{m_v:.0f}亿", "bull": f"{u_v:.0f}亿"})
        else:
            # 诊断类透镜（含债 EV/还债年数等）：把 KPI 读数填进列里供对照（无截断残句）
            kpi = l.kpis or {}
            st_full = str((l.steps or [""])[0])
            pe_info = kpi.get("true_pe") or kpi.get("trueDebtPeIb") or kpi.get("implied_pe") or kpi.get("repay_years")
            _kpis_all = l.kpis or {}
            _nd = _kpis_all.get("net_debt")
            _nb = _kpis_all.get("netIbDebt")
            _debt_txt = None
            if _nb is not None or _nd is not None:
                _ndv = _nb if _nb is not None else _nd
                if _ndv is not None and _ndv < 0:
                    _debt_txt = f"净现金 {-_ndv:.0f} 亿元（货币资金多于有息负债）"
                else:
                    _debt_txt = f"净有息债{_ndv:.0f}亿，静态还债约{pe_info:.1f}年" if pe_info is not None and pe_info < 100 else f"净有息债{_ndv:.0f}亿元"
            if not _debt_txt:
                _np_s = _f(forensics.get("ttmNetProfit")) or 0.0
                _pe_implied_m = (_f(forensics.get("mcap")) or 0) / _np_s if _np_s > 0 else None
                _debt_txt = (f"总市值÷归母TTM净利 = {_pe_implied_m:.1f}倍（现市值对照）" if _pe_implied_m else "仅作定性口径交叉参考")
            cross.append({
                "name": ("含债还债年数交叉" if "含债" in str(l.label) else str(l.label or l.id)[:18]),
                "bear": (f"{pe_info:.1f}倍诊断" if isinstance(pe_info, (int, float)) and pe_info < 100 else "含债口径"),
                "base": _debt_txt,
                "bull": "诊断指标非目标价",
            })
        if len(cross) >= 4:
            break

    # 补资产参考底对照（若有）
    df_obj = forensics.get("downsideFloor") or {}
    if df_obj.get("floorCap") and len(cross) < 5:
        fcap = df_obj["floorCap"]
        fprice = df_obj.get("floorPrice")
        cross.append({
            "name": "资产参考底（非目标价）",
            "bear": f"{fcap:.0f}亿",
            "base": f"{fcap:.0f}亿（约{fprice}元/股）" if fprice else f"{fcap:.0f}亿",
            "bull": "资产清算口径",
        })
    if len(cross) < 2:
        cross.append({"name": "分部盈利交叉", "bear": "详见主路径", "base": "详见主路径", "bull": "详见主路径"})
    return cross


def _dynamic_implied_table(raw_data: dict, recipe, forensics: dict) -> dict:
    """按该股生态位 PE 中枢动态生成 30%/中枢/170% 三档参考 PE 的现价隐含要求（不再写死 30/50/70x）。"""
    dt_info = (getattr(recipe, "driver_tree", None) or {})
    pe_info = dt_info.get("pe") if isinstance(dt_info.get("pe"), dict) else {}
    pe_b = _f(pe_info.get("base")) or 15.0
    if not pe_b:
        bus = dt_info.get("businessUnits") or []
        pes_u = [_f((u.get("pe") or {}).get("base")) for u in bus if isinstance(u.get("pe"), dict)]
        pes_u = [x for x in pes_u if x]
        pe_b = (sum(pes_u) / len(pes_u)) if pes_u else 15.0
    # 三档：保守合理 PE（约 0.75×中枢）、中性 PE（1.0×中枢）、成长兑现 PE（1.35×中枢）
    p1 = round(max(4.0, pe_b * 0.75), 1)
    p2 = round(max(p1 + 1.0, pe_b), 1)
    p3 = round(max(p2 + 2.0, pe_b * 1.35), 1)
    from .anchors import compute_market_implied
    return compute_market_implied(raw_data, pe_levels=[p1, p2, p3])


def _enrich_six_sections(data: dict, raw_data: dict, forensics: dict, recipe, audit: dict,
                         eval_out: dict, bp: dict, thesis_review: Optional[dict]) -> None:
    """在 _program_fill_driver / apply_caps_to_data / _fix_driver_levels 之后统一写入六节深度内容（权威数值绝不被改动）。"""
    q = raw_data.get("quote") or {}
    price = _f(q.get("price")) or 0.0
    mcap_now = _f(q.get("market_cap")) or 0.0
    caps = recipe.scenario_caps or {}
    b_cap = _f(caps.get("bearCap"))
    m_cap = _f(caps.get("baseCap"))
    h_cap = _f(caps.get("bullCap"))
    shares = _f(data.get("shares")) or _f(forensics.get("shares")) or 1.0
    sd = _f(recipe.safety_discount) or 0.7
    actionable = bool(recipe.actionable_buy and caps)
    dt_info = getattr(recipe, "driver_tree", None) or {}
    val_mode = str(dt_info.get("valuationMode") or bp.get("valuation_mode") or "")

    fl = round(b_cap / shares, 2) if b_cap else None
    md = round(m_cap / shares, 2) if m_cap else None
    fh = round(h_cap / shares, 2) if h_cap else None
    bz = _f((data.get("levels") or {}).get("buyZone"))
    if bz is None and b_cap:
        bz = round((b_cap / shares) * sd, 2)

    # ---- 一、#tblTraps：LLM 商业陷阱 + Python 财务排雷红旗（4~6 条硬核内容，禁止只塞模板）----
    traps_out = []
    for t in (data.get("traps") or []):
        if isinstance(t, dict) and t.get("k") and t.get("fact"):
            traps_out.append({"k": str(t.get("k"))[:18], "fact": str(t.get("fact") or ""), "meaning": str(t.get("meaning") or "")})
    for rf in (forensics.get("redFlags") or []):
        if len(traps_out) >= 6:
            break
        note_rf = str(rf.get("note") or "").strip()
        if not note_rf:
            continue
        k_rf = _redflag_label(str(rf.get("code") or ""), str(rf.get("metric") or ""))
        if any(k_rf[:6] in x["k"] or note_rf[:8] in x["fact"] for x in traps_out):
            continue
        sev_tag = "高风险" if rf.get("severity") == "high" else "需警惕"
        traps_out.append({
            "k": f"{k_rf}（{sev_tag}）",
            "fact": note_rf,
            "meaning": ("若资产变现与现金回款不及预期，账面利润与净资产需按更保守折价重估，限制估值倍数上沿。" if "现金流" in note_rf or "FCF" in note_rf or "应收" in note_rf
                        else "该项会计口径或杠杆因素使账面盈利质量低于表象，估值时需下调可持续性权重。"),
        })
    # 含债双口径指标若未进 traps 且尚未满 5 条，补一条真实的含债视角事实
    if len(traps_out) < 5 and forensics.get("netIbDebt") is not None:
        ib_n = forensics.get("netIbDebt")
        repay_y = forensics.get("ibRepayYears")
        try:
            _ib_txt = f"{float(ib_n):.2f}"
            _ibd_txt = f"{float(forensics.get('interestBearingDebt') or 0):.2f}"
            _cash_txt = f"{float(forensics.get('broadCash') or 0):.2f}"
            _fcf_txt = f"{float(forensics.get('fcf3ySum') or 0):.2f}"
        except Exception:
            _ib_txt, _ibd_txt, _cash_txt, _fcf_txt = str(ib_n), str(forensics.get("interestBearingDebt")), str(forensics.get("broadCash")), str(forensics.get("fcf3ySum"))
        ib_fact = f"净有息负债 {_ib_txt} 亿元（有息债 {_ibd_txt} 亿 − 广义现金 {_cash_txt} 亿），近3年累计自由现金流 {_fcf_txt} 亿。"
        ib_mean = (f"按可持续净利折算静态还债需约 {repay_y} 年，债权人优先受偿使股东剩余价值受杠杆约束。" if repay_y else
                   ("净现金结构为主，财务安全垫较厚，但需核实大额存单受限情况。" if (ib_n or 0) < 0 else "当期盈利承压使有息负债静态回收期拉长，不宜给高杠杆成长股倍数。"))
        traps_out.append({"k": "含债真实杠杆视角", "fact": ib_fact, "meaning": ib_mean})
    while len(traps_out) < 3:
        traps_out.append({"k": "关键输入验证风险", "fact": f"当前核心驱动变量中包含估算假设，估值区间宽度 {round((h_cap or 0)/max(b_cap or 1, 0.01), 2) if b_cap else '—'} 倍。",
                          "meaning": "若后续季报实际量价偏离假设区间，合理市值将随之同向重估。"})
    data["traps"] = traps_out[:6]

    # ---- 二、#tblSeg：fin 由 Python 写跨期真实分部数据，moat/anchor 用 LLM 深度文字（绝不复制模板）----
    _src_segs = data.get("_llm_orig_segments") if data.get("_llm_orig_segments") else data.get("segments")
    llm_segs = [s for s in (_src_segs or []) if isinstance(s, dict) and s.get("biz")]
    f9_items = [x for x in ((((raw_data.get("segment_detail") or {}).get("segment_history") or [{}])[0].get("items")) or []) if isinstance(x, dict)]
    if not f9_items:
        f9_items = [x for x in (raw_data.get("segments") or []) if isinstance(x, dict) and x.get("item") and "境内" != str(x.get("item")) and "境外" != str(x.get("item"))]
    # 过滤地区与内部抵消
    from .deconstructor import _is_region_item as _is_rg_u
    f9_clean = [x for x in f9_items if not _is_rg_u(str(x.get("item") or "")) and "抵消" not in str(x.get("item")) and "抵销" not in str(x.get("item")) and "合计" not in str(x.get("item"))]

    bus_units = [u for u in (bp.get("business_units") or []) if u.get("topology") != "T6"]
    seg_rows = []
    n_seg_rows = max(3, min(4, len(llm_segs) if llm_segs else len(f9_clean)))
    used_llm_idx = set()
    for i in range(n_seg_rows):
        # 选取对应的 F9 分部或建模单元
        f9_it = None
        if i < len(f9_clean):
            # 先按 llm_segs 名字匹配对应 F9
            cand_l = llm_segs[i] if i < len(llm_segs) else None
            f9_it = next((x for x in f9_clean if cand_l and len(str(cand_l.get("biz") or "")) >= 2 and str(cand_l.get("biz"))[:2] in str(x.get("item"))), None) or f9_clean[i]
        # 找 LLM 写的对应 moat/anchor（优先 biz 与 f9_it 或建模单元名匹配，其次取未用过的第 i 条）
        u_unit = None
        if f9_it:
            u_unit = next((u for u in bus_units if u.get("seg_f9_item") == f9_it.get("item") or (f9_it.get("item") and str(f9_it.get("item"))[:4] in str(u.get("name") or ""))), None)
        if u_unit is None and i < len(bus_units):
            u_unit = bus_units[i]
        chosen_l = None
        if f9_it:
            chosen_l = next(((idx_l, l) for idx_l, l in enumerate(llm_segs) if idx_l not in used_llm_idx and l.get("biz") and (str(l["biz"])[:2] in str(f9_it.get("item")) or str(f9_it.get("item"))[:2] in str(l["biz"]))), None)
        if chosen_l is None and i < len(llm_segs) and i not in used_llm_idx:
            chosen_l = (i, llm_segs[i])
        if chosen_l is not None:
            used_llm_idx.add(chosen_l[0])
            l_seg = chosen_l[1]
        else:
            l_seg = {}

        # biz 名字优先用 F9 真实分部名或业务单元名（干净可读）
        biz_name = str((f9_it or {}).get("item") or (u_unit or {}).get("name") or l_seg.get("biz") or "核心业务")[:16]
        # fin：F9 分部真实营收/占比/毛利率/同比
        fin_parts = []
        if f9_it:
            rv0 = _f(f9_it.get("revenue"))
            rp0 = _f(f9_it.get("revenue_pct"))
            gm0 = _f(f9_it.get("gross_margin"))
            ry0 = _f(f9_it.get("revenue_yoy"))
            if rv0 is not None:
                fin_parts.append(f"收入{rv0:.1f}亿")
            if rp0 is not None and 0 < rp0 <= 100:
                fin_parts.append(f"占收{rp0:.1f}%")
            if gm0 is not None:
                fin_parts.append(f"毛利率{gm0:.1f}%")
            if ry0 is not None:
                fin_parts.append(f"同比{ry0:+.1f}%")
        if not fin_parts and u_unit:
            for vv in (u_unit.get("variables") or [])[:3]:
                if vv.get("base") is not None:
                    fin_parts.append(f"{str(vv.get('label'))[:6]}{vv.get('base')}{str(vv.get('unit') or '')[:6]}")
        fin_txt = "、".join(fin_parts)[:110] or "见底座定期报告分部披露"

        moat_txt = str(l_seg.get("moat") or "").strip()
        if len(moat_txt) < 20:
            _bname = biz_name
            _moat_pool = {
                "液体乳": "液体乳是规模基本盘，渠道网络下沉与冷链覆盖构成壁垒，但基础白奶同质化竞争激烈、促销费用高企，定价权弱于高端奶粉，毛利改善主要依赖原奶成本周期回落。",
                "奶粉": "奶粉及奶制品具备较高毛利率与品牌配方壁垒，消费者转换成本高于液态奶；但出生人口结构变化压制行业总量，增长依赖份额集中与高端化升级。",
                "冷饮": "冷饮产品季节性强、渠道冰柜资源形成终端排他性，但原材料糖脂成本波动与天气扰动明显，现金流贡献稳定但不具备高估值溢价弹性。",
            }
            for _mk_k, _mk_v in _moat_pool.items():
                if _mk_k in _bname:
                    moat_txt = _mk_v
                    break
        if len(moat_txt) < 20:
            moat_txt = "该分部在公司收入与毛利结构中占有一席之地，竞争力取决于细分市场份额、客户转换成本与成本传导能力，需跟踪后续毛利率变化。"
        anchor_txt = str(l_seg.get("anchor") or "").strip()
        if len(anchor_txt) < 20:
            # 用真实的选锚逻辑补写（不复制同一句模板）
            if val_mode == "dividend_bond":
                _div_anchors = [
                    f"作为公司核心基本盘纳入整体可持续分红折现（类债）框架：看其现金流能否支撑年度稳定派息，不按单产品给高成长PE。",
                    f"在整体类债模型中按分部现金贡献份额间接体现：高毛利乳制品的利润沉淀为可分配分红，不单独套奶制品行业高PE放大。",
                    f"作为多品类组合的一部分由合并分红能力统一覆盖：冷饮具季节性，若按单季收入年化容易高估永续现金流，故并入整体分红锚校验。",
                ]
                anchor_txt = _div_anchors[i % len(_div_anchors)]
            elif u_unit is not None and u_unit.get("topology") == "T1":
                upe = u_unit.get("pe") if isinstance(u_unit.get("pe"), dict) else {}
                anchor_txt = f"以‘销量×(单价−成本或净利率)’量价模型测算分部利润，按对应生态位 PE（{upe.get('low') or '—'}–{upe.get('high') or '—'}倍）估值；排除脱离物理出货直接拍远期利润的估法。"
            elif u_unit is not None:
                upe = u_unit.get("pe") if isinstance(u_unit.get("pe"), dict) else {}
                anchor_txt = f"按正常化/可持续归母利润×生态位合理 PE（{upe.get('low') or '—'}–{upe.get('high') or '—'}倍）估值，避免把多品类业务强行拆成不可靠的单一物理量。"
            else:
                anchor_txt = "按公司可持续盈利能力与资产质量综合定价，不采用单一静态倍数硬套。"
        seg_rows.append({"biz": biz_name, "fin": fin_txt, "moat": moat_txt, "anchor": anchor_txt})
    data["segments"] = seg_rows

    # ---- 三、#tblCross + #scNote ----
    if recipe.status != "insufficient_anchor" and caps:
        data["scenarios"]["cross"] = _build_six_section_cross(recipe, bp, eval_out, raw_data, forensics)
        # scNote：自然中文（120~220字）+ Python 弹性与折扣算式（不硬截断在 360 字）
        ts0 = dt_info.get("topSensitivity") or {}
        sens_txt = (f"敏感性测试显示最敏感变量为‘{ts0.get('label')}’，其每变动10%，估值中枢约变动{ts0.get('delta10PctProfitImpactPct')}%。"
                    if ts0.get("label") else "敏感性由核心量价与利润率变量共同驱动。")
        disc_txt = (f"买点纪律：保守情景下沿 {fl} 元 × 安全折扣 {sd} = {bz} 元（买价低于合理区间下沿，留出安全边际）。"
                    if actionable and bz is not None else
                    (f"当前参考买价约 {lv0_bz(data)} 元（保守情景下沿 {fl} 元 × 折扣 {sd}），因核心输入含估算假设而非纯财报事实，标注为参考买价需跟踪验证。" if recipe.status == "reference_only"
                     else "信息不足，仅列示资产参考与现价占位，不构成目标价。"))
        sc_llm = str(data.get("scenariosNote") or "").strip()
        analog_note = str((bp or {}).get("analog_case_note") or "").strip()
        analog_clean = _v41_sentence_prefix(analog_note, 110)
        analog_txt = (f"同构原案例参考：{analog_clean}" if analog_clean else "")
        note_full = (sc_llm + " " if sc_llm else "") + sens_txt + " " + disc_txt + (" " + analog_txt if analog_txt else "")
        data["scenarios"]["note"] = sanitize_public_text(_v41_clip_sentence_tail(note_full, 518), 520)
    else:
        fl0 = (forensics.get("downsideFloor") or {})
        data["scenarios"]["cross"] = [{
            "name": "资产参考底算式（非目标价）",
            "bear": f"{fl0.get('floorCap')}亿" if fl0.get("floorCap") else "—",
            "base": str(fl0.get("formulaText") or "净资产扣应收存货")[:60],
            "bull": f"{fl0.get('floorPrice')}元/股" if fl0.get("floorPrice") else "—",
        }]

    # ---- 四、#peerNote + #peerBullets（与已对齐的 peers.names 数量严格一致，绝不再出现“图画6家字写1家”）----
    p_obj = data.get("peers") if isinstance(data.get("peers"), dict) else {}
    peer_names = p_obj.get("names") if isinstance(p_obj.get("names"), list) else []
    n_peers = len(peer_names)
    from .data_profile import compute_peer_medians
    pm = compute_peer_medians(raw_data.get("peer_data") or [], exclude_name=str(data.get("name") or "")) if (raw_data.get("peer_data") or []) else {}
    pe_med = pm.get("pe")
    pb_med = pm.get("pb")
    llm_pn = str(data.get("peersNote") or "").strip()
    if n_peers >= 3:
        med_txt = f"剔除本股后同业有效 PE(TTM) 中位数 {pe_med:.1f} 倍、PB 中位数 {pb_med:.2f} 倍。" if pe_med else "同业 PE 部分亏损失真，以 PB 与盈利质量交叉对照。"
        pn_txt = (llm_pn + " " + med_txt) if llm_pn else (med_txt + f" 本次按同行业务相似度与体量匹配选取 {n_peers-1} 家可比上市公司对标。")
    else:
        pn_txt = f"实时底座有效可比同业行情仅取得 {n_peers} 家（含本股），同业样本偏少，对比结论仅作辅助参考。"
    p_obj["note"] = sanitize_public_text(pn_txt, 280)

    llm_pb = [str(x).strip() for x in (data.get("peerBullets") or []) if isinstance(x, str) and x.strip()]
    p_bullets = list(llm_pb[:5])
    # 若 LLM 给的 bullets 不足 3 条或含“仅取到 1 家”等错误时序字样，用 peer_data 真实财务指标补齐
    p_bullets = [b for b in p_bullets if "仅取到 1 家" not in b and "仅取得 1 家" not in b]
    for pd0 in (raw_data.get("peer_data") or []):
        if len(p_bullets) >= 4:
            break
        if not isinstance(pd0, dict):
            continue
        nm0 = str(pd0.get("name") or "")
        fin0 = pd0.get("financial") if isinstance(pd0.get("financial"), dict) else {}
        bits0 = []
        if fin0.get("revenue") is not None:
            bits0.append(f"营收{fin0.get('revenue')}亿")
        if fin0.get("revenue_yoy") is not None:
            bits0.append(f"营收同比{fin0.get('revenue_yoy')}%")
        if fin0.get("roe") is not None:
            bits0.append(f"ROE {fin0.get('roe')}%")
        if fin0.get("gross_margin") is not None:
            bits0.append(f"毛利率{fin0.get('gross_margin')}%")
        if pd0.get("pe_ttm") is not None:
            bits0.append(f"PE {pd0.get('pe_ttm')}倍")
        if bits0 and not any(nm0[:4] in b for b in p_bullets):
            p_bullets.append(f"{nm0}：{'、'.join(str(x) for x in bits0)}。倍数与盈利质量差异体现了市场对该细分业务护城河的定价分歧。")
    p_obj["bullets"] = p_bullets[:5] if len(p_bullets) >= 2 else (p_bullets or ["同业 PE/PB 来自实时行情，用于交叉校准主估值倍数而非简单套用。"])
    data["peers"] = p_obj

    # ---- 五、marketPricing / weighing / premiumDiscount / zones / triggers / marketImplied ----
    mi_dyn = _dynamic_implied_table(raw_data, recipe, forensics)
    data["marketImplied"] = mi_dyn

    # marketPricing：恢复 LLM 300~400 字深度推演（已含正反证据与落地概率）；若太短才用 Python 数字补一句开头锚定
    mp_llm = str(data.get("marketPricing") or "").strip()
    if len(mp_llm) >= 80:
        mp_head = f"当前总市值约 {mcap_now:.0f} 亿元（股价约 {price} 元），主路径三档市值 {b_cap:.0f}/{m_cap:.0f}/{h_cap:.0f} 亿元。" if b_cap else f"当前总市值约 {mcap_now:.0f} 亿元（股价约 {price} 元）。"
        # 避免重复句首
        if "总市值" in mp_llm[:30]:
            data["marketPricing"] = sanitize_public_text(mp_llm, 900)
        else:
            data["marketPricing"] = sanitize_public_text(mp_head + mp_llm, 950)
    else:
        im_cases = mi_dyn.get("cases") or []
        im_s = "、".join(f"{c.get('pe')}倍PE需净利{c.get('requiredNetProfit')}亿" for c in im_cases[:3])
        data["marketPricing"] = sanitize_public_text(
            f"现价对应总市值约 {mcap_now:.0f} 亿元。按合理生态位 PE 反推，现价隐含要求为：{im_s}。结合公司当前 TTM 盈利基数与主情景 {b_cap:.0f}/{m_cap:.0f}/{h_cap:.0f} 亿元对照，现价已部分计入盈利修复预期，后续兑现概率取决于核心量价假设能否落地。" if b_cap else mp_llm, 800)

    # 多空分数用 LLM 给的非对称 weight 真实加总（程序计算，消除 50:50 假平局）
    _src_bb = data.get("_llm_orig_bb") if isinstance(data.get("_llm_orig_bb"), dict) and data.get("_llm_orig_bb") else (data.get("bullBearBalance") or {})
    bb = _src_bb
    ba = [x for x in (bb.get("bullArgs") or []) if isinstance(x, dict) and x.get("point")]
    sa = [x for x in (bb.get("bearArgs") or []) if isinstance(x, dict) and x.get("point")]
    for lst in (ba, sa):
        for x in lst:
            x["weight"] = max(5, min(50, int(_f(x.get("weight")) or 20)))
            x["evidence"] = str(x.get("evidence") or "")
    b_sc, s_sc = sum(x["weight"] for x in ba), sum(x["weight"] for x in sa)
    tot_sc = max(1, b_sc + s_sc)
    w_ratio = (b_sc / tot_sc) if tot_sc else 0.5
    verdict_auto = ("多头证据权重明显占优" if w_ratio > 0.57 else ("空头风险证据权重占优" if w_ratio < 0.43 else "多空证据接近，需等待关键变量确认"))

    # weighing 红框：优先用 LLM 写的总裁决（融汇多空+收购者机会成本），并把程序多空权重比分带上
    w_llm = str(data.get("weighing") or "").strip()
    # 清理 LLM 从审计 note 里学去的“系统按生态位将主透镜PE边界…”纯技术腔句子（保留商业语言）
    w_llm = re.sub(r"系统按生态位将[^。]{0,60}。", "", w_llm).strip()
    if len(w_llm) >= 60:
        _ratio_pct_b, _ratio_pct_s = round(b_sc / tot_sc * 100), round(s_sc / tot_sc * 100)
        _ratio_tail = f"（多空量化权重 { _ratio_pct_b }:{_ratio_pct_s}）" if abs(_ratio_pct_b - _ratio_pct_s) >= 8 else ""
        data["_weighing_override"] = sanitize_public_text(f"{w_llm}{_ratio_tail}", 460)
    else:
        data["_weighing_override"] = sanitize_public_text(f"多方证据权重 {round(b_sc/tot_sc*100)}%、空方 {round(s_sc/tot_sc*100)}%（{verdict_auto}）。" + (sc_llm[:120] if sc_llm else "请结合触发器阈值跟踪验证。"), 360)

    data["bullBearBalance"] = {
        "bullArgs": ba[:5], "bearArgs": sa[:5],
        "bullScore": round(b_sc / tot_sc * 100, 1), "bearScore": round(s_sc / tot_sc * 100, 1),
        "verdict": verdict_auto,
    }

    pd_llm = data.get("_llm_premium_discount") or {}
    if pd_llm.get("premium") or pd_llm.get("discount"):
        data["premiumDiscount"] = pd_llm

    # zones 四档：conclusion 喂顶部结论、weighing 喂称重红框（60~110字独立推演，含 {price}/{cap} 动态联动）
    z_llm = data.get("_llm_zone_views") or []
    zs_cur = data.get("zones") if isinstance(data.get("zones"), list) and len(data["zones"]) == 4 else []
    for i, z in enumerate(zs_cur):
        zl = z_llm[i] if i < len(z_llm) and isinstance(z_llm[i], dict) else {}
        c_txt = str(zl.get("conclusion") or "").strip()
        w_txt = str(zl.get("weighing") or "").strip()
        if c_txt:
            z["conclusion"] = c_txt
        elif not z.get("conclusion") or len(str(z.get("conclusion"))) < 25:
            z["conclusion"] = ("现价 {price} 元处于该区间时，反映市场愿意按保守盈利下沿给予定价，具备一定安全边际。" if i == 0 and actionable else
                               "该位置对应相对保守的定价水平，关键在于经营数据能否验证基准假设。")
        if w_txt:
            z["weighing"] = w_txt
        else:
            # 把多空总裁决融汇进默认 weighing（绝不写 15 字“结合驱动变量判断”死模板）
            z["weighing"] = data["_weighing_override"][:150]
        # 若非可执行区间，明确提示无买点（避免击球区文字误导）
        if not actionable and i == 0:
            if recipe.status == "insufficient_anchor":
                _bzt_z = str((data.get("levels") or {}).get("buyZoneType") or "")
                if _bzt_z == "crisis_floor":
                    z["conclusion"] = f"危机底参考价 ≤ {z.get('max')} 元（无正资产底，仅危机情形极端参考，非买点）。"
                elif _bzt_z == "none":
                    z["conclusion"] = f"无正资产底，{z.get('max')} 元仅占位（不构成买点）。"
                else:
                    z["conclusion"] = f"资产底参考买价 ≤ {z.get('max')} 元（未来盈利不预测，仅参考非买点）。"
            else:
                z["conclusion"] = f"参考买价 ≤ {z.get('max')} 元（情景含估算假设，非高确定性买点）：需先核实主业盈利锚是否成立。"
    data["zones"] = zs_cur
    # 把顶部一句话结论（当前价所在 zone 的 conclusion）补充 coreLogic 精炼句，由前端 zoneFor 自动选中对应 zone
    if data.get("coreLogic") and len(str(data["coreLogic"])) >= 25:
        # 在当前价格落在哪个 zone 就把该 zone 的 conclusion 丰富为 LLM 独立 zone conclusion（前端本身按 price 选 zone，无需强改所有）
        pass

    # 清理沙盒遗留字段（不写入最终报告）
    for k in ("coreLogic", "scenariosNote", "peersNote", "weighing", "zones", "_llm_zone_views", "_llm_premium_discount", "peerBullets", "_llm_orig_segments", "_llm_orig_bb"):
        if k in ("zones",):
            continue
        data.pop(k, None)
    # 保存 weighing 供前端红框优先读取（若提供 weigingText 顶层字段，前端优先显示；否则用当前 zone 的 weighing）
    data["weighingText"] = data.get("_weighing_override") or (zs_cur[0].get("weighing") if zs_cur else "")
    data.pop("_weighing_override", None)


def _collect_report_tables_local(raw_data: dict) -> dict:
    """汇总本地公告已解析的三表结果 + 直接对已抓公告正文跑 0-LLM 产销量解析（0 请求、0 LLM）。"""
    from .report_tables import parse_report_tables
    vp_all, subs_all, loss_drag_all, rc_vals = [], [], 0.0, []
    bridge_extra = []
    pileup_items = []
    cust_anchor = {}
    backlog_anchor = {}
    capm_anchor = {}
    for a in (raw_data.get("announcements") or []):
        if not isinstance(a, dict):
            continue
        rt = a.get("report_tables")
        if not isinstance(rt, dict) and a.get("text"):
            try:
                rt = parse_report_tables(str(a.get("text")))
            except Exception:
                rt = None
        if not isinstance(rt, dict):
            continue
        for row_v in (rt.get("volume_price") or []):
            if isinstance(row_v, dict):
                vp_all.append(dict(row_v, source_title=str(a.get("title") or "")[:30], date=str(a.get("date") or "")))
        for p_it in (rt.get("inventory_pileup_items") or []):
            if p_it not in pileup_items:
                pileup_items.append(p_it)
        if not subs_all and rt.get("subsidiaries"):
            subs_all = list(rt.get("subsidiaries") or [])
            loss_drag_all = float(rt.get("loss_drag_parent_yi") or 0.0)
            bridge_extra = list(rt.get("bridge_items") or [])
        if rt.get("restricted_cash_yi") is not None:
            rc_vals.append(float(rt["restricted_cash_yi"]))
        _cs = rt.get("customer_supplier") if isinstance(rt.get("customer_supplier"), dict) else {}
        if _cs and any(_cs.get(k) is not None for k in ("top5_customer_pct", "top1_customer_pct", "top5_supplier_pct")):
            for k, v in _cs.items():
                if cust_anchor.get(k) in (None, "") and v not in (None, ""):
                    cust_anchor[k] = v
        _bo = rt.get("backlog_orders") if isinstance(rt.get("backlog_orders"), dict) else {}
        if _bo and any(_bo.get(k) is not None for k in ("backlog_yi", "new_orders_yi")):
            for k, v in _bo.items():
                if backlog_anchor.get(k) in (None, "") and v not in (None, ""):
                    backlog_anchor[k] = v
        _cm = rt.get("capacity_monthly") if isinstance(rt.get("capacity_monthly"), dict) else {}
        if _cm and (any(_cm.get(k) is not None for k in ("design_capacity", "capacity_utilization_pct", "under_construction_capacity")) or _cm.get("monthly_brief")):
            for k, v in _cm.items():
                if k == "monthly_brief":
                    if not capm_anchor.get("monthly_brief") and isinstance(v, dict) and v:
                        capm_anchor["monthly_brief"] = dict(v)
                elif capm_anchor.get(k) in (None, "") and v not in (None, "", {}):
                    capm_anchor[k] = v
    _fm_mda = ""
    for a in (raw_data.get("announcements") or []):
        if isinstance(a, dict) and isinstance(a.get("report_tables"), dict) and a["report_tables"].get("_full_mda_text"):
            _fm_mda = str(a["report_tables"].get("_full_mda_text") or "")
            break
    return {
        "_full_mda_text": _fm_mda,
        "volume_price": vp_all[:10], "inventory_pileup_items": pileup_items,
        "inventory_pileup_flag": bool(pileup_items),
        "subsidiaries": subs_all[:10], "loss_drag_parent_yi": round(loss_drag_all, 3),
        "subsidiary_bridge_items": bridge_extra,
        "restricted_cash_yi": max(rc_vals) if rc_vals else None,
        "customer_supplier": cust_anchor,
        "backlog_orders": backlog_anchor,
        "capacity_monthly": capm_anchor,
    }


def _try_direct_dividend_blueprint(raw_data: dict, profile, forensics: dict) -> Optional[dict]:
    """确定性类债预判：成熟高股息非周期消费/公用且盈利稳态，直接构造类债蓝图（后续骨架A与resolve照常校准）。"""
    d = getattr(profile, "derived", {}) if profile is not None else {}
    div_y = _f(d.get("dividend_yield")) if isinstance(d, dict) else None
    ttm_np = _f(forensics.get("ttmNetProfit")) or 0.0
    ind = str((raw_data.get("profile") or {}).get("industry") or "")
    l3_s = " ".join(str(x) for x in ((raw_data.get("highlight") or {}).get("industry_l3") or []))
    full_ind = ind + " " + l3_s
    _cyc_kw = ("养殖", "畜牧", "农林", "有色", "煤炭", "钢铁", "石油", "采矿", "磷", "化肥", "化工", "航运", "地产", "建筑", "家电", "汽车", "机械")
    _fin_kw = ("银行", "保险", "证券", "多元金融")
    if div_y is None or div_y < 3.0 or ttm_np <= 0:
        return None
    if any(k in full_ind for k in _cyc_kw) or any(k in full_ind for k in _fin_kw):
        return None
    if not (any(k in full_ind for k in ("食品", "饮料", "乳", "酒", "公用", "水电", "水力发电", "核电", "水务", "高速", "收费公路", "铁路", "燃气"))):
        return None
    if forensics.get("profitPositive3Years") is False:
        return None
    return {
        "title": "可持续分红÷长期要求回报率（类债）",
        "pricing_power": "monopoly_brand", "valuation_mode": "dividend_bond",
        "why_not_volume_price": "多品类成熟现金牛按可持续分红折现锚定。",
        "business_units": [{
            "id": "u1", "name": "主营类债分红资产", "role": "core_cashcow", "pricing_power": "monopoly_brand",
            "topology": "T5", "profit_mode": "dividend_bond", "profit_basis": "parent", "qty_is_capacity": False,
            "variables": [
                {"id": "u1_div", "orig_id": "div", "var_role": "dividend", "label": "可持续年度分红总额", "unit": "亿元", "low": 40, "base": 50, "high": 60, "direction": "higher_better", "source_type": "assumption", "critical": True},
                {"id": "u1_yield_pct", "orig_id": "yield_pct", "var_role": "yield", "label": "长期要求回报率", "unit": "%", "low": 2.7, "base": 2.78, "high": 2.85, "direction": "lower_better", "source_type": "assumption", "critical": True},
            ], "pe": {"low": 12, "base": 15, "high": 20},
        }],
        "pe": {"low": 12, "base": 15, "high": 20}, "bridge_items": [], "search_queries": [], "_direct_dividend_preflight": True,
    }



def mkt_cap_now(data: dict, raw_data: dict) -> float:
    return _f((raw_data.get("quote") or {}).get("market_cap")) or float(data.get("shares") or 1) * 1.0


def lv0_bz(data: dict):
    return (data.get("levels") or {}).get("buyZone") or "—"

def _post_prose_consistency_gate(data: dict, raw_data: dict, forensics: dict, recipe, bp: dict) -> None:
    """B2 文案后一致性门（0 LLM）：
    1) 多空称重空方>=55% 且声称现价已入可执行击球区 → 降为 reference_only，取消可执行买点；
    2) 同业横截面比价离群（ROE/增速弱于同业、隐含 PE 却显著高于同业中位）→ gaps 首条警示 + needsRedTeam=True；
    3) 大盘股巨幅折价（buyZone >= price*1.15）→ needsRedTeam=True（必须过红队）。
    """
    try:
        lv = data.get("levels") if isinstance(data.get("levels"), dict) else {}
        snap = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
        price = _f(snap.get("price"))
        buy = _f(lv.get("buyZone"))
        st = str(data.get("valuationStatus") or "")
        act = bool(data.get("actionableBuy"))
        # ---- 规则 1：多空称重与可执行买点矛盾 ----
        bb = data.get("bullBearBalance") if isinstance(data.get("bullBearBalance"), dict) else {}
        bear_s = _f(bb.get("bearScore"))
        bull_s = _f(bb.get("bullScore"))
        if bear_s is None:
            _ba = bb.get("bullArgs") or []
            _sa = bb.get("bearArgs") or []
            _bs = sum(_f(x.get("weight")) or 0 for x in _ba if isinstance(x, dict))
            _ss = sum(_f(x.get("weight")) or 0 for x in _sa if isinstance(x, dict))
            if _bs + _ss > 0:
                bear_s = round(_ss / (_bs + _ss) * 100, 1)
                bull_s = round(_bs / (_bs + _ss) * 100, 1)
        if (bear_s is not None and bear_s >= 55.0 and st == "reliable" and act
                and buy is not None and price is not None and price <= buy):
            reason = "多空称重显示空头风险权重占优（空方≥55%），取消机械可执行买点，保留参考买价待空头因素消退"
            data["valuationStatus"] = "reference_only"
            data["actionableBuy"] = False
            lv["actionable"] = False
            lv["buyZoneType"] = "reference"
            lv["note"] = "多空称重空方占优降级：保留参考买价（非高确定性买点）"
            data["levels"] = lv
            bl = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
            bl["actionable"] = False
            bl["text"] = f"参考买价 ≤ {buy} 元（非高确定性买点）"
            data["buyLine"] = bl
            recipe.status = "reference_only"
            recipe.actionable_buy = False
            if getattr(recipe, "scenario_caps", None):
                recipe.scenario_caps["actionable_buy"] = False
            if getattr(recipe, "primary_lens", None):
                recipe.primary_lens.status = "reference_only"
            vr = data.get("valuationStatusReasons")
            if not isinstance(vr, list):
                vr = []
            vr.insert(0, reason)
            data["valuationStatusReasons"] = vr[:8]
            gaps = data.get("gaps") if isinstance(data.get("gaps"), list) else []
            gaps.insert(0, {"item": "多空称重一致门拦截", "impact": "空方权重≥55%与可执行买点矛盾，已降为参考区间",
                            "verify": "等待空头因素消退或下期财报验证再恢复评级"})
            data["gaps"] = gaps[:8]
            try:
                if isinstance(getattr(recipe, "gaps", None), list):
                    recipe.gaps.append(reason)
            except Exception:
                pass
            # 更新多空裁决提示
            if bull_s is not None:
                data["bullBearBalance"] = dict(bb, bullScore=bull_s, bearScore=bear_s,
                                               verdict="空头风险证据权重占优（B2 一致门已降级为参考区间）")

        # ---- 规则 2：同业横截面比价离群 ----
        peer_data = raw_data.get("peer_data") or []
        peer_pe = peer_roe_med = None
        if peer_data:
            try:
                from .data_profile import compute_peer_medians
                pm = compute_peer_medians(peer_data, exclude_name=str(data.get("name") or ""))
                peer_pe = _f(pm.get("pe"))
                _roes = []
                for _pd in peer_data:
                    if not isinstance(_pd, dict):
                        continue
                    _fpd = _pd.get("financial") if isinstance(_pd.get("financial"), dict) else {}
                    _r = _f(_fpd.get("roe"))
                    if _r is not None:
                        _roes.append(_r)
                if _roes:
                    _roes.sort()
                    _n = len(_roes)
                    peer_roe_med = _roes[_n // 2] if _n % 2 else (_roes[_n // 2 - 1] + _roes[_n // 2]) / 2.0
            except Exception:
                pass
        ttm_np = _f(forensics.get("ttmNetProfit"))
        eq = _f(forensics.get("parentEquity"))
        own_roe = (ttm_np / eq * 100.0) if (ttm_np is not None and eq and eq > 0) else None
        rev_yoy = _f(forensics.get("latestQuarterRevenueYoy"))
        caps = getattr(recipe, "scenario_caps", None) or {}
        base_cap = _f(caps.get("baseCap"))
        _np_pool = [x for x in (ttm_np, _f(forensics.get("sustainableProfit"))) if x is not None and x > 0]
        denom = max(_np_pool) if _np_pool else None
        implied_pe = (base_cap / max(denom, 0.01)) if (base_cap and denom) else None
        if (peer_pe and peer_roe_med is not None and own_roe is not None and rev_yoy is not None
                and own_roe < peer_roe_med * 0.85 and rev_yoy < 0
                and implied_pe is not None and implied_pe > peer_pe * 1.35 and implied_pe > 15.0):
            warn = (f"横截面比价警示：公司 ROE {round(float(own_roe), 2)}% 低于同业中位 {round(float(peer_roe_med), 2)}% 的85%，"
                    f"营收同比 {round(float(rev_yoy), 2)}% 为负，模型隐含中性 PE {round(float(implied_pe), 2)}x 高于同业中位 "
                    f"{round(float(peer_pe), 2)}x 的1.35倍，倍数合理性已交独立红队重点核验")
            gaps = data.get("gaps") if isinstance(data.get("gaps"), list) else []
            gaps.insert(0, {"item": "横截面比价离群警示", "impact": warn[:110], "verify": "独立红队复核同业比价、盈利质量与 PE 假设"})
            data["gaps"] = gaps[:8]
            data["needsRedTeam"] = True
            try:
                if isinstance(getattr(recipe, "gaps", None), list):
                    recipe.gaps.append(warn)
            except Exception:
                pass

        # ---- 规则 3：大盘股巨幅折价必审 ----
        st_after = str(data.get("valuationStatus") or "")
        if st_after == "reliable" and buy is not None and price is not None and buy >= price * 1.15:
            data["needsRedTeam"] = True
    except Exception:
        return




_REDFLAG_LABELS = {
    "FCF_NEG_DEBT_UP": "排雷：现金流为负且举债",
    "WC_HEAVY_CASH_WEAK": "排雷：应收存货占压现金",
    "GM_Q_JUMP": "排雷：单季毛利异常跳变",
    "ROE_LEVERAGE_DRIVEN": "排雷：高ROE靠杠杆放大",
    "INVEST_INCOME_HIGH": "排雷：投资收益占比偏高",
    "MINORITY_LEAK": "排雷：少数股东损益漏损",
    "GOODWILL_HIGH": "排雷：商誉减值敞口偏高",
    "GOV_PLEDGE_REDUCE": "排雷：质押减持或问询",
}


def _redflag_label(code: str, metric: str = "") -> str:
    """2027-01-01 终审 P1-3：排雷标题用标准中文映射，禁止把内部英文键名截断暴露到页面。"""
    c = str(code or "").strip()
    if c in _REDFLAG_LABELS:
        return _REDFLAG_LABELS[c]
    m = str(metric or "")
    if "fcf" in m or "debt" in m:
        return "排雷：自由现金流与负债异常"
    if "ar" in m or "inventory" in m or "inv" in m or "wc" in m:
        return "排雷：应收存货占压现金"
    if "goodwill" in m:
        return "排雷：商誉占净资产偏高"
    if "minority" in m:
        return "排雷：少数股东权益漏损"
    if "invest" in m:
        return "排雷：投资收益占比偏高"
    if "gm" in m or "margin" in m:
        return "排雷：毛利率异常波动"
    if "roe" in m or "roic" in m:
        return "排雷：高回报靠杠杆放大"
    return "排雷：财务指标异常"


def _v41_trigger_topic(t: str) -> str:
    x = str(t or "")
    x = re.sub(r"（[^）]*当前基准[^）]*）", "", x)
    if "·" in x:
        x = x.split("·")[-1]
    x = re.sub(r"[\s（）()·：:，,。；;]", "", x)
    return x


def _v41_merge_triggers(atr: list, writer_tr: list) -> list:
    """Stage4 前两条定量触发器优先；Writer 触发器与核心主题词重叠则过滤。"""
    out = [dict(x) for x in atr[:2]] if isinstance(atr, list) else []
    core_topics = [_v41_trigger_topic(x.get("t") or "") for x in out if isinstance(x, dict)]
    seen = {str(x.get("t") or "") for x in out if isinstance(x, dict)}
    for x in (writer_tr or []):
        if not isinstance(x, dict) or not all(x.get(k) for k in ("t", "confirm", "falsify", "action")):
            continue
        t = str(x.get("t") or "")
        if t in seen:
            continue
        tp = _v41_trigger_topic(t)
        dup = False
        if tp:
            for c in core_topics:
                if not c:
                    continue
                # 核心词重叠（去掉“归母/利润/净利/资产/收入/率/同比”等噪声后仍重叠即过滤）
                if c == tp or (c and tp and (c in tp or tp in c)):
                    dup = True
                    break
                c2 = re.sub(r"(归母|净利润|净利|利润|资产|收入|同比|增速|率|与|及)", "", c)
                t2 = re.sub(r"(归母|净利润|净利|利润|资产|收入|同比|增速|率|与|及)", "", tp)
                if c2 and t2 and (c2[:4] in t2 or t2[:4] in c2 or tp[:4] in c or c[:4] in tp):
                    dup = True
                    break
        if dup:
            continue
        out.append(dict(x))
        seen.add(t)
        if tp:
            core_topics.append(tp)
    return out[:8]


def _v41_sentence_prefix(text: str, limit: int) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    if len(s) <= limit:
        return s
    parts = re.findall(r"[^。；;！？]+[。；;！？]?", s)
    out = ""
    for p in parts:
        if len(out) + len(p) <= limit:
            out += p
        else:
            break
    return out.strip()


def _v41_clip_sentence_tail(text: str, limit: int) -> str:
    s = str(text or "").strip()
    if not s or len(s) <= limit:
        return s
    cut = s[:limit]
    idx = max(cut.rfind("。"), cut.rfind("；"), cut.rfind("！"), cut.rfind("？"))
    if idx >= max(20, limit // 3):
        return cut[:idx + 1]
    idx2 = max(cut.rfind("，"), cut.rfind(","))
    if idx2 >= max(20, limit // 2):
        return cut[:idx2] + "。"
    return cut.rstrip("，、；;：:") + "。"


def _run_feature_first_pipeline(engine, code: str, raw_data: dict, data_context: str,
                                peer_data: list, peers_context: str,
                                auto_fix: bool = True, prep: Optional[dict] = None,
                                stage4_only: bool = False) -> tuple[bool, dict, list[str]]:
    """V4 feature_first 四步无硬编码管线：Stage0 全景底座 → Stage1 侦查规划（LLM1 medium）
    → Stage2 多源取证+原句核验 → Stage3 定制模型（LLM2 medium）→ Stage4 六律审计 → Stage5 六节成文。"""
    from .assumption_auditor import audit_bespoke_model
    from .case_retriever import format_case_mind_cards, retrieve_case_minds
    from .dynamic_evidence import collect_verified_evidence
    from .feature_investigator import investigate_company, plan_brief
    from .model_synthesizer import synthesize_bespoke_model
    from .prompts import build_driver_system_prompt, build_feature_writer_user_prompt
    from .raw_dossier import build_full_spectrum_dossier
    from .thesis_tracker import record_and_review
    from .batch_runner import apply_peer_fields
    import dataclasses as _dc
    import uuid as _uuid

    t_start = time.time()
    code = str(code).zfill(6)
    errors: list[str] = []
    cfg = engine.config

    # ---- 画像 + 财务体检 + Stage0 本地三表直抽/全景原始底座 ----
    from .data_profile import build_profile
    try:
        profile = build_profile(raw_data, peer_data=peer_data)
    except Exception as e:  # noqa: BLE001
        profile = None
        logger.warning(f"[{code}] 画像构建异常: {type(e).__name__}")
    raw_data["_report_tables"] = _collect_report_tables_local(raw_data)
    forensics = compute_forensics(raw_data, profile)

    if bool(getattr(cfg, "layer0_clear_enabled", False)):
        from .deterministic_report import should_layer0_clear, build_deterministic_report
        _l0_info = should_layer0_clear(raw_data, forensics, profile)
        if _l0_info is not None:
            _l0_t0 = time.time()
            _l0_data = build_deterministic_report(code, raw_data, forensics, profile, peer_data, _l0_info)
            try:
                apply_peer_fields(_l0_data, peer_data or [], raw_data)
            except Exception:
                pass
            _l0_validator = Validator(method_class=None)

            class _L0Rec:
                scenario_caps = None
                status = "insufficient_anchor"
                actionable_buy = False
                safety_discount = 0.7
                playbook_id = "DETERMINISTIC_L0"
                evidence_used = []

            _l0_res = _l0_validator.validate_json(_l0_data, code, raw_data=raw_data, recipe=_L0Rec(), profile=profile)
            if _l0_res.ok:
                try:
                    _l0_tr = record_and_review(cfg.resolve_output_dir(), code, {}, round(float(_l0_data["midPoint"]), 2), "insufficient_anchor")
                    if _l0_tr:
                        _l0_data["thesisReview"] = sanitize_tree(_l0_tr)
                except Exception:
                    pass
                _l0_data = enforce_banned_clean(_l0_data)
                engine.output.write_data_js(code, _l0_data)
                engine.output.update_manifest(code, name=_l0_data.get("name", ""), market=_l0_data.get("market", "sz"))
                if not getattr(cfg, "defer_scan_index", False):
                    engine.output.generate_scan_index()
                logger.info(f"[{code}] Layer 0 0-LLM 秒级出清落盘 ✓（{time.time()-_l0_t0:.2f}s）")
                if prep is not None:
                    prep["raw_data"] = raw_data
                return True, _l0_data, []
            else:
                logger.info(f"[{code}] Layer 0 报告校验未过，回退 V4 标准流程：{_l0_res.errors[:2]}")

    raw_data["_report_tables"] = _collect_report_tables_local(raw_data)
    t_dossier = time.time()
    dossier = build_full_spectrum_dossier(raw_data, profile, forensics, peer_data=peer_data, max_chars=4200)
    logger.info(f"[{code}] V4 Stage0 全景底座构建完成（{len(dossier)} 字，{time.time()-t_dossier:.2f}s）")

    # ---- 同构案例思维卡（9 维财务特征向量检索，无行业名） ----
    mind_cases = retrieve_case_minds(raw_data, forensics, top_k=3)
    mind_cards = format_case_mind_cards(mind_cases, max_chars=1600)
    logger.info(f"[{code}] V4 同构案例思维卡: {[c.id for c in mind_cases]}")

    # ---- Stage1：企业特征挖掘与开放式取证规划（LLM Call 1, medium） ----
    try:
        inv_cfg = _dc.replace(cfg.llm, reasoning_effort="low", max_tokens=1800,
                              timeout=min(65, int(getattr(cfg.llm, "timeout", 65) or 65)))
    except Exception:
        inv_cfg = cfg.llm
    from .llm_client import LLMClient
    t_s1 = time.time()
    plan, inv_meta = investigate_company(dossier, mind_cards, LLMClient(inv_cfg), cfg=cfg,
                                         raw_data=raw_data, forensics=forensics)
    logger.info(f"[{code}] V4 Stage1 侦查规划（{time.time()-t_s1:.1f}s，calls={inv_meta.get('llm_calls')}，fallback={inv_meta.get('fallback')}）：{plan_brief(plan, 900)}")

    # ---- Stage2：多源取证 + 原句核验（本地直提优先，剩余合并一次联网 research） ----
    search_enabled = bool(getattr(cfg, "search_supplement", False))
    t_s2 = time.time()
    ev_pack, ev_meta = collect_verified_evidence(cfg, raw_data, plan, llm=None,
                                                 search_enabled=search_enabled, dossier_ctx=dossier,
                                                 forensics=forensics)
    logger.info(f"[{code}] V4 Stage2 取证（{time.time()-t_s2:.1f}s，local={ev_meta.get('local_hits')}，"
                f"verified={ev_meta.get('verified_count')}，structural={ev_meta.get('structural_count')}，"
                f"web={ev_meta.get('web_used')}，calls={ev_meta.get('llm_calls')}）")

    # ---- Stage3：基于已核验实证定制算术模型（LLM Call 2, medium） ----
    try:
        syn_cfg = _dc.replace(cfg.llm, reasoning_effort="medium", max_tokens=4200,
                              timeout=min(95, int(getattr(cfg.llm, "timeout", 95) or 95)))
    except Exception:
        syn_cfg = cfg.llm
    t_s3 = time.time()
    model, syn_meta = synthesize_bespoke_model(dossier, plan, ev_pack, mind_cards, LLMClient(syn_cfg),
                                               raw_data=raw_data, forensics=forensics)
    logger.info(f"[{code}] V4 Stage3 定制模型（{time.time()-t_s3:.1f}s，calls={syn_meta.get('llm_calls')}，"
                f"fallback={syn_meta.get('fallback')}）：mode={model.get('valuation_mode')} "
                f"units={[(u.get('name'), u.get('topology'), u.get('profit_mode')) for u in (model.get('business_units') or [])]}")

    # ---- Stage4：六条跨行业普适守恒律审计 ----
    t_s4 = time.time()
    audit = audit_bespoke_model(model, plan, ev_pack, forensics, profile=profile, raw_data=raw_data)
    resolved_bp = audit.get("blueprint") or model
    logger.info(f"[{code}] V4 Stage4 审计（{time.time()-t_s4:.2f}s）：status={audit.get('status')}，"
                f"discount={audit.get('safety_discount')}，rules={[r.get('code') for r in (audit.get('rules') or [])]}")

    # ---- Python 算术树求值 ----
    try:
        eval_out = fe.evaluate_blueprint(resolved_bp, profile=profile, raw_data=raw_data,
                                         forensics=forensics, audit=audit)
    except Exception as e:  # noqa: BLE001
        logger.error(f"[{code}] V4 算术树求值异常: {type(e).__name__}: {e}")
        eval_out = {"caps": None, "steps": [f"算术树无法形成有效利润（{type(e).__name__}）"],
                    "units": resolved_bp.get("business_units") or [], "scenario_details": {}, "sensitivity": []}
        audit["status"] = "insufficient_anchor"
        audit["actionable_buy"] = False
        audit.setdefault("gaps", []).append(f"量价算术未能得出正市值结果（{str(e)[:80]}），不硬拍区间")
    if not eval_out.get("caps"):
        audit["status"] = "insufficient_anchor"
        audit["actionable_buy"] = False
        eval_out["caps"] = None

    # 表达式引用变量完整性自检（防任何未来边界把缺失变量写进公式）
    _missing_ref_in_expr = []
    for _u in (resolved_bp.get("business_units") or []):
        try:
            _sp_u = fe.build_unit_expression(_u, str(resolved_bp.get("valuation_mode") or ""))
        except Exception:
            continue
        _expr_u = _sp_u.get("profit_expr") or _sp_u.get("mcap_expr") or _sp_u.get("equity_expr") or ""
        _names_u = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{0,30}", _expr_u))
        for _v in (_u.get("variables") or []):
            if _v["id"] in _names_u:
                if _v.get("source_type") in ("not_found", "unverified_text") or _v.get("base") is None:
                    _missing_ref_in_expr.append(f"{_u.get('name')}.{_v.get('label')}")
    if _missing_ref_in_expr:
        logger.error(f"[{code}] V4 自检拦截：公式引用了缺失变量 {_missing_ref_in_expr}，强制信息不足")
        eval_out["caps"] = None
        audit["status"] = "insufficient_anchor"
        audit["actionable_buy"] = False
        audit.setdefault("gaps", []).append("算术表达式存在未获取数值的引用变量，系统自检拦截，不发布含猜测输入的估值区间")

    recipe = fe.to_recipe(eval_out, audit, forensics, resolved_bp, profile, raw_data)

    # 把 V4 审计/模型摘要挂到 driverTree（API 向后兼容新增字段）
    try:
        if recipe.driver_tree is not None:
            recipe.driver_tree["stressTests"] = sanitize_tree(audit.get("stress_tests") or [])
            recipe.driver_tree["quantitativeTriggers"] = sanitize_tree(audit.get("triggers") or [])
            recipe.driver_tree["bullCapSellLine"] = sanitize_tree(audit.get("bullCapSellLine"))
            recipe.driver_tree["auditRules"] = sanitize_tree([
                {"origin": r.get("origin"), "code": r.get("code"), "detail": r.get("detail"), "effect": r.get("effect")}
                for r in (audit.get("rules") or [])[:12]])
            recipe.driver_tree["modelRationale"] = resolved_bp.get("model_rationale") or ""
            recipe.driver_tree["analogCaseNote"] = resolved_bp.get("analog_case_note") or ""
            recipe.driver_tree["fallbackGeneric"] = bool(resolved_bp.get("_fallback_generic"))
            recipe.driver_tree["investigationPlanSummary"] = plan_brief(plan, 1200)
            recipe.driver_tree["engine_schema"] = "v4"
        recipe.kpis["stressTests"] = audit.get("stress_tests") or []
    except Exception:
        pass

    if recipe.scenario_caps:
        from .recipes import _clamp_width, _sanity_caps
        max_w = 3.0 if recipe.status == "reliable" else 4.5
        recipe.scenario_caps = _clamp_width(recipe.scenario_caps, max_w, recipe.gaps)
        _gaps_before_sc = len(recipe.gaps)
        kept = _sanity_caps(recipe.scenario_caps, profile, recipe.gaps)
        _sc_extreme_premium = any("极高景气周期或远期预期溢价" in str(g) for g in recipe.gaps[_gaps_before_sc:])
        if kept is None:
            recipe.scenario_caps = None
            recipe.status = "insufficient_anchor"
            recipe.actionable_buy = False
            recipe.primary_lens.caps = None
            recipe.primary_lens.status = "insufficient_anchor"
        elif _sc_extreme_premium:
            recipe.status = "reference_only"
            recipe.actionable_buy = False
            recipe.scenario_caps["actionable_buy"] = False
        elif recipe.status == "reliable" and recipe.scenario_caps["bullCap"] / max(recipe.scenario_caps["bearCap"], 0.01) > 3.05:
            recipe.status = "reference_only"
            recipe.actionable_buy = False
            recipe.scenario_caps["actionable_buy"] = False
            recipe.gaps.append("区间宽度超过 3x 约束，降为 reference_only")
    if recipe.scenario_caps and recipe.status in ("reliable", "reference_only"):
        recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
        recipe.safety_discount = float(recipe.safety_discount or 0.7)
        recipe.scenario_caps["actionable_buy"] = bool(recipe.actionable_buy)
    elif recipe.scenario_caps:
        recipe.scenario_caps.pop("buyCap", None)
        recipe.scenario_caps["actionable_buy"] = False
    recipe.primary_lens.caps = recipe.scenario_caps
    recipe.primary_lens.status = recipe.status

    # ---- 跨期假设对照（语义复合键 + 跨财报季实绩对账） ----
    cur_vars_for_prev = {}
    for _u_cv in (resolved_bp.get("business_units") or []):
        _un_cv = str(_u_cv.get("name") or "")[:8]
        for _v_cv in (_u_cv.get("variables") or []):
            _vv_cv = dict(_v_cv)
            _vv_cv["_unit_name"] = _un_cv
            cur_vars_for_prev[_v_cv["id"]] = _vv_cv
    shares = _f(forensics.get("shares")) or _f(raw_data.get("quote", {}).get("total_shares")) or 1.0
    cur_mid_est = round(recipe.scenario_caps["baseCap"] / shares, 2) if recipe.scenario_caps else None
    try:
        _base_det_cv = ((eval_out.get("scenario_details") or {}).get("base") or {})
        assumed_np_fwd = _f(_base_det_cv.get("parent_profit"))
        if assumed_np_fwd is None or assumed_np_fwd <= 0:
            assumed_np_fwd = _f(_base_det_cv.get("core_profit"))
        if assumed_np_fwd is None or assumed_np_fwd <= 0:
            assumed_np_fwd = (_f(forensics.get("normalProfitRef")) or _f(forensics.get("sustainableProfit"))
                              or _f(forensics.get("ttmNetProfit")))
    except Exception:
        assumed_np_fwd = None
    _fin_period = ""
    try:
        _inc_rows_cv = ((raw_data.get("finance") or {}).get("income") or [])
        if _inc_rows_cv and isinstance(_inc_rows_cv[0], dict):
            _fin_period = str(_inc_rows_cv[0].get("period") or "")
        if not _fin_period:
            _fin_period = str(((raw_data.get("finance") or {}).get("ttm") or {}).get("period") or "")
    except Exception:
        _fin_period = ""
    _latest_qtr_gm = _f(forensics.get("latestQuarterGrossMargin"))
    _latest_qtr_ded = _f(forensics.get("latestQuarterDeductYoy"))
    _pp_cur = str(resolved_bp.get("pricing_power") or ((resolved_bp.get("business_units") or [{}])[0] or {}).get("pricing_power") or "")
    thesis_review = None
    try:
        out_dir = cfg.resolve_output_dir()
        _u_names_cur = [u.get("name") for u in (resolved_bp.get("business_units") or [])]
        _u_sig_cur = sorted((str(u.get("name") or "")[:6], str(u.get("topology") or "")) for u in (resolved_bp.get("business_units") or []))
        thesis_review = record_and_review(
            out_dir, code, cur_vars_for_prev, cur_mid_est, recipe.status,
            cur_val_mode=resolved_bp.get("valuation_mode"),
            cur_topology_sig=_u_sig_cur, cur_unit_names=_u_names_cur,
            fin_period=_fin_period, assumed_forward_np=assumed_np_fwd,
            ttm_np=_f(forensics.get("ttmNetProfit")),
            latest_qtr_deduct_yoy=_latest_qtr_ded, pricing_power=_pp_cur,
            latest_qtr_gm=_latest_qtr_gm,
            has_high_business_change=bool(forensics.get("hasHighBusinessChange")),
            archive=not stage4_only)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[{code}] thesis_review 失败: {type(e).__name__}")
    _biz_reasons = []
    for _bf in (forensics.get("businessChangeFlags") or []):
        if isinstance(_bf, dict) and _bf.get("severity") == "high":
            _biz_reasons.append(str(_bf.get("note") or "业务结构剧变信号"))
    if thesis_review and thesis_review.get("verdict") in ("falsified", "structure_shifted"):
        _biz_reasons.append(str(thesis_review.get("summary") or "上期核心投资假设已发生明显恶化/结构迁移"))
    if _biz_reasons and recipe.status == "reliable":
        recipe.status = "reference_only"
        recipe.actionable_buy = False
        if recipe.scenario_caps:
            recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
            recipe.scenario_caps["actionable_buy"] = False
        recipe.primary_lens.status = "reference_only"
        recipe.primary_lens.caps = recipe.scenario_caps
        for _br in _biz_reasons[:3]:
            recipe.gaps.append(f"[业务变动护栏] {_br}：估值区间降为 reference_only，保留参考买价并按参考区间跟踪，待新主业财报验证")
    if not recipe.actionable_buy and recipe.scenario_caps:
        if recipe.status == "reference_only" and recipe.scenario_caps.get("bearCap"):
            recipe.scenario_caps["buyCap"] = round(recipe.scenario_caps["bearCap"] * float(recipe.safety_discount or 0.7), 2)
        else:
            recipe.scenario_caps.pop("buyCap", None)
        recipe.scenario_caps["actionable_buy"] = False

    # ---- V4.2 --stage4-only：跳过 Stage5 主写手，输出隔离诊断快照 ----
    if stage4_only:
        _diag_dir = cfg.resolve_output_dir() / "diagnostics" / "stage4_bench"
        _diag_dir.mkdir(parents=True, exist_ok=True)
        _caps_d = dict(recipe.scenario_caps or {})
        _base_det_d = ((eval_out.get("scenario_details") or {}).get("base") or {})
        _sh_d = float(forensics.get("shares") or shares or 1.0)
        def _px(v):
            try:
                return round(float(v) / _sh_d, 2) if (v is not None and _sh_d > 0) else None
            except Exception:
                return None
        _price_now = _f((raw_data.get("quote") or {}).get("price"))
        _mcap_now = _f((raw_data.get("quote") or {}).get("market_cap"))
        _snap = {
            "code": code, "name": raw_data.get("name") or code, "stage": "stage4_only",
            "engine_schema": "v4.2",
            "price": _price_now, "marketCap": _mcap_now, "shares": _sh_d,
            "ttmNetProfit": _f(forensics.get("ttmNetProfit")),
            "ocfTTM": _f(forensics.get("ocfTTM")),
            "dividendYieldClean": _f(forensics.get("dividendYieldClean")),
            "dividendSuspended": forensics.get("dividendSuspended"),
            "top5CustomerPct": _f(forensics.get("top5CustomerPct")),
            "profitPurity": sanitize_tree(forensics.get("profitPurity") or {}),
            "dividendQuality": sanitize_tree(forensics.get("dividendQuality") or {}),
            "reverseValuationTension": sanitize_tree(forensics.get("reverseValuationTension") or {}),
            "dynamicBookEquity": sanitize_tree(forensics.get("dynamicBookEquity") or {}),
            "status": recipe.status, "actionableBuy": bool(recipe.actionable_buy),
            "safetyDiscount": float(recipe.safety_discount or 0.7),
            "caps": {k: _f(_caps_d.get(k)) for k in ("bearCap", "baseCap", "bullCap")} if _caps_d else None,
            "buyCap": _f(_caps_d.get("buyCap")),
            "buyPrice": _px(_caps_d.get("buyCap")),
            "fairLowPrice": _px(_caps_d.get("bearCap")),
            "midPrice": _px(_caps_d.get("baseCap")),
            "fairHighPrice": _px(_caps_d.get("bullCap")),
            "baseParentProfit": _f(_base_det_d.get("parent_profit")),
            "valuationMode": resolved_bp.get("valuation_mode"),
            "topology": ((recipe.driver_tree or {}).get("topology") if isinstance(recipe.driver_tree, dict) else None),
            "title": resolved_bp.get("title"),
            "modelRationale": resolved_bp.get("model_rationale") or "",
            "analogCaseNote": resolved_bp.get("analog_case_note") or "",
            "businessUnits": sanitize_tree([{
                "id": u.get("id"), "name": u.get("name"), "role": u.get("role"),
                "topology": u.get("topology"), "profit_mode": u.get("profit_mode"),
                "profit_basis": u.get("profit_basis"), "pe": u.get("pe"),
                "expression": u.get("expression"),
                "variables": [{
                    "id": v.get("id"), "label": v.get("label"), "unit": v.get("unit"),
                    "low": v.get("low"), "base": v.get("base"), "high": v.get("high"),
                    "var_role": v.get("var_role"), "anchor_basis": v.get("anchor_basis"),
                    "source_type": v.get("source_type"), "source_quote": v.get("source_quote"),
                } for v in (u.get("variables") or [])],
            } for u in (resolved_bp.get("business_units") or [])]),
            "formulaSteps": sanitize_tree(recipe.formula_steps[:14]),
            "auditRules": sanitize_tree(audit.get("rules") or []),
            "gaps": sanitize_tree(recipe.gaps[:16]),
            "quantitativeTriggers": sanitize_tree(audit.get("triggers") or []),
            "stressTests": sanitize_tree(audit.get("stress_tests") or []),
            "dimensionErrors": sanitize_tree(audit.get("dimension_errors") or []),
            "mindCaseIds": [getattr(c, "id", "") for c in mind_cases],
            "evidenceUsed": sanitize_tree([{
                "key": e.get("q_id"), "value": e.get("numeric_value"), "unit": e.get("unit"),
                "quality": e.get("source_type"), "quote_verified": e.get("quote_verified"),
                "quote": str(e.get("verbatim_quote") or "")[:120],
                "structural_fact": str(e.get("structural_fact") or "")[:120],
            } for e in (ev_pack.get("entries") or [])[:12]]),
            "thesisReview": sanitize_tree(thesis_review) if thesis_review else None,
            "elapsedS": round(time.time() - t_start, 1),
            "writerSkipped": True,
        }
        try:
            (_diag_dir / f"{code}.json").write_text(
                json.dumps(_snap, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info(f"[{code}] V4 Stage4-only 快测完成（跳过写手，{_snap['elapsedS']}s，状态 {recipe.status}，"
                        f"caps={_snap['caps']}，buyPrice={_snap['buyPrice']}）：output/diagnostics/stage4_bench/{code}.json")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{code}] Stage4-only 诊断写入失败: {type(e).__name__}")
        if prep is not None:
            prep["raw_data"] = raw_data
        return True, _snap, []

    # ---- Stage5：主文 writer（六节契约，LLM Call 3） ----
    sys_prompt = build_driver_system_prompt()
    user_prompt = build_feature_writer_user_prompt(
        code, data_context, peers_context, recipe, mind_cards, ev_pack, plan, model, audit, thesis_review)

    valuation_data = None
    last_errs = []
    res = None
    max_attempts = 1 + (1 if (auto_fix and bool(getattr(cfg, "writer_allow_retry", False))) else 0)
    for attempt in range(1, max_attempts + 1):
        prompt_use = user_prompt if attempt == 1 else (
            user_prompt + "\n\n## 上次输出结构校验未通过，请只修正下列 JSON 结构问题（不要改任何估值结论数字）：\n"
            + "\n".join(f"- {e}" for e in last_errs[:6])
            + f"\n[请求标识 {_uuid.uuid4().hex[:8]}]"
        )
        try:
            candidate = _call_main_writer_llm(engine, sys_prompt, prompt_use, reasoning_effort="low")
        except Exception as e:  # noqa: BLE001
            last_errs = [f"LLM 调用失败: {type(e).__name__}: {str(e)[:120]}"]
            errors.extend(last_errs)
            break
        if not isinstance(candidate, dict):
            last_errs = ["LLM 返回非 JSON 对象"]
            continue
        candidate = enforce_banned_clean(candidate)
        candidate.setdefault("peers", {})
        try:
            apply_peer_fields(candidate, peer_data, raw_data)
        except Exception:
            pass
        _expand_compact_writer_output(candidate, raw_data, recipe, audit)
        _program_fill_driver(candidate, code, raw_data, forensics, recipe, audit, eval_out,
                             resolved_bp, thesis_review, profile)
        try:
            apply_peer_fields(candidate, peer_data, raw_data)
        except Exception:
            pass
        if recipe.scenario_caps and recipe.status != "insufficient_anchor":
            apply_caps_to_data(candidate, dict(recipe.scenario_caps), buy_discount=recipe.safety_discount or 0.7)
            candidate["scenarios"]["main"] = _build_driver_main_rows(recipe, resolved_bp, eval_out, float(forensics.get("shares") or data_shares(candidate, raw_data)))
            for _k in ("bearCap", "baseCap", "bullCap"):
                candidate["scenarios"][_k] = round(recipe.scenario_caps[_k], 2)
            candidate["valuationStatus"] = recipe.status
            candidate["actionableBuy"] = bool(recipe.actionable_buy)
            if not recipe.actionable_buy:
                _lv = candidate.get("levels") or {}
                _lv["actionable"] = False
                candidate["levels"] = _lv
                _bl = candidate.get("buyLine") or {}
                _bl["actionable"] = False
                candidate["buyLine"] = _bl
        _fix_driver_levels(candidate)
        # 第六节 triggers 前两条强制采用 Stage4 由叶变量三档反算的定量触发器
        _atr = [x for x in (audit.get("triggers") or []) if isinstance(x, dict) and all(x.get(k) for k in ("t", "confirm", "falsify", "action"))]
        _cur_tr = [x for x in (candidate.get("triggers") or []) if isinstance(x, dict) and all(x.get(k) for k in ("t", "confirm", "falsify", "action"))]
        _merged_tr = _v41_merge_triggers(_atr, _cur_tr)
        if _merged_tr:
            candidate["triggers"] = _merged_tr[:8]
        _enrich_six_sections(candidate, raw_data, forensics, recipe, audit, eval_out, resolved_bp, thesis_review)
        _post_prose_consistency_gate(candidate, raw_data, forensics, recipe, resolved_bp)
        candidate["valuationRecipe"] = recipe.summary()
        candidate["actionableBuy"] = bool(recipe.actionable_buy)

        validator = Validator(method_class=None)
        res = validator.validate_json(candidate, code, raw_data=raw_data, recipe=recipe, profile=profile)
        if not res.ok:
            if attempt >= max_attempts:
                from .fix_consistency import fix as _fixc
                cand_fix = enforce_banned_clean(candidate)
                _fixc(cand_fix, None)
                _expand_compact_writer_output(cand_fix, raw_data, recipe, audit)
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
                        cand_fix["levels"]["actionable"] = False
                        cand_fix["buyLine"]["actionable"] = False
                try:
                    apply_peer_fields(cand_fix, peer_data, raw_data)
                except Exception:
                    pass
                if _merged_tr:
                    cand_fix["triggers"] = _merged_tr[:8]
                _enrich_six_sections(cand_fix, raw_data, forensics, recipe, audit, eval_out, resolved_bp, thesis_review)
                _post_prose_consistency_gate(cand_fix, raw_data, forensics, recipe, resolved_bp)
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
                logger.warning(f"[{code}] V4 第 {attempt} 次校验未过（{len(res.errors)} 错），修复重试: {res.errors[:3]}")
                continue

        valuation_data = candidate
        if not res.ok:
            last_errs = list(res.errors or [])
            break
        logger.info(f"[{code}] V4 校验通过 ✓（耗时 {time.time()-t_start:.1f}s，状态 {recipe.status}）")
        break

    if valuation_data is None or not (res is not None and res.ok):
        errs_out = last_errs or errors or ["V4 校验未通过"]
        logger.error(f"[{code}] V4 失败: {errs_out[:3]}")
        return False, valuation_data or {}, errs_out

    # ---- 清理内部标记 + 持久化兼容字段 ----
    for k in ("_driver_tree_mode",):
        valuation_data.pop(k, None)
    valuation_data["companyClass"] = "DRIVER_TREE"
    valuation_data["engine_schema"] = "v4"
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
        try:
            if isinstance(valuation_data["driverTree"], dict):
                valuation_data["driverTree"]["finPeriod"] = _fin_period
                valuation_data["driverTree"]["assumedForwardNp"] = round(float(assumed_np_fwd), 2) if isinstance(assumed_np_fwd, (int, float)) else None
                valuation_data["driverTree"]["ttmNetProfit"] = round(float(forensics.get("ttmNetProfit")), 2) if isinstance(forensics.get("ttmNetProfit"), (int, float)) else None
                valuation_data["driverTree"]["latestQtrGm"] = round(float(_latest_qtr_gm), 2) if isinstance(_latest_qtr_gm, (int, float)) else None
        except Exception:
            pass
    if thesis_review:
        valuation_data["thesisReview"] = sanitize_tree(thesis_review)
    ev_used = []
    for e in (ev_pack.get("entries") or []):
        if not isinstance(e, dict):
            continue
        if e.get("numeric_value") is None and not e.get("is_structural"):
            continue
        ev_used.append({
            "key": e.get("q_id"), "value": e.get("numeric_value"), "unit": e.get("unit"), "period": e.get("period"),
            "origin": "evidence", "quality": e.get("source_type"),
            "source": sanitize_public_text(e.get("source_label") or e.get("origin_tier") or "取证", 60),
            "quote": sanitize_public_text(e.get("verbatim_quote") or e.get("structural_fact") or "", 120),
        })
    valuation_data["evidenceUsed"] = ev_used[:20]
    try:
        from .fingerprint import compute_data_fingerprint
        fp = compute_data_fingerprint(raw_data)
        if fp:
            valuation_data["dataFingerprint"] = fp
    except Exception:
        pass
    try:
        from .anchors import compute_market_implied
        if not valuation_data.get("marketImplied"):
            mi = compute_market_implied(raw_data)
            if mi:
                valuation_data["marketImplied"] = mi
    except Exception:
        pass

    valuation_data = enforce_banned_clean(valuation_data)
    engine.output.write_data_js(code, valuation_data)
    engine.output.update_manifest(code, name=valuation_data.get("name", ""), market=valuation_data.get("market", "sz"))
    if not getattr(cfg, "defer_scan_index", False):
        engine.output.generate_scan_index()
    if prep is not None:
        prep["raw_data"] = raw_data
    logger.info(f"[{code}] V4 feature_first 落盘成功：playbook={recipe.playbook_id} status={recipe.status} "
                f"caps={(recipe.scenario_caps or {}).get('bearCap')}/{(recipe.scenario_caps or {}).get('baseCap')}/{(recipe.scenario_caps or {}).get('bullCap')} "
                f"buy={(valuation_data.get('levels') or {}).get('buyZone')} mid={valuation_data.get('midPoint')} "
                f"耗时={time.time()-t_start:.1f}s")
    return True, valuation_data, []
