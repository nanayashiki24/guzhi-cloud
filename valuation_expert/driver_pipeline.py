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

    # 2. 预检索参考案例卡：不再传空 hint（空 hint 会让打分全为 0 退化为按 id 字母表选案例！），
    #    按公司底座粗先验（亏损/高负债/高分红现金牛/成长制造）给案例池初筛，再拼 4 张跨范式代表卡供解构选型参考。
    from .case_library import load_cases as _load_all_cases
    _all_c = _load_all_cases()
    _by_id_c = {c.id: c for c in _all_c}
    _div_y0 = float(getattr(profile, "derived", {}).get("dividend_yield") or 0) if profile is not None else 0.0
    _is_cyc0 = any(k in str((raw_data.get("profile") or {}).get("industry") or "") for k in ("养殖", "畜牧", "有色", "煤炭", "钢铁", "化工", "航运", "石油", "采矿", "农"))
    _is_high_div0 = (_div_y0 >= 2.5 and (forensics.get("ttmNetProfit") or 0) > 0)
    if (forensics.get("ttmNetProfit") or 0) <= 0 and (forensics.get("parentEquity") or 0) > 0 and bool(forensics.get("debtRiskFlag")):
        _pick_ids = ["vanke_2024", "shuangxing_2024", "muyuan_2023", "sensetime_2024"]
    elif _is_cyc0:
        _pick_ids = ["muyuan_2023", "tianqi_2022", "xinwufeng_2023", "yili_2023"]
    elif _is_high_div0:
        _pick_ids = ["yili_2023", "muyuan_2023", "luxshare_2021", "gree"]
    else:
        _pick_ids = ["luxshare_2021", "litong_2026", "muyuan_2023", "yili_2023"]
    _picked_init = [_by_id_c[i] for i in _pick_ids if i in _by_id_c]
    init_cards = format_case_cards(_picked_init, max_chars=1400)

    # 3. LLM 主营解构（使用独立低推理强度 client；共享限流组）
    import dataclasses as _dc
    from .llm_client import LLMClient
    try:
        dcfg = _dc.replace(cfg.llm, reasoning_effort="low", max_tokens=4500,
                           timeout=min(65, int(cfg.llm.timeout or 65)))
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
                                          cur_topology_sig=_u_sig_cur, cur_unit_names=_u_names_cur)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[{code}] thesis_review 失败: {type(e).__name__}")
    if thesis_review and thesis_review.get("verdict") in ("falsified", "structure_shifted"):
        _biz_reasons.append(str(thesis_review.get("summary") or "上期核心投资假设已发生明显恶化/结构迁移"))
    if _biz_reasons and recipe.status == "reliable":
        recipe.status = "reference_only"
        recipe.actionable_buy = False
        if recipe.scenario_caps:
            recipe.scenario_caps.pop("buyCap", None)
            recipe.scenario_caps["actionable_buy"] = False
        recipe.primary_lens.status = "reference_only"
        recipe.primary_lens.caps = recipe.scenario_caps
        for _br in _biz_reasons[:3]:
            recipe.gaps.append(f"[业务变动护栏] {_br}：估值区间降为 reference_only，不提供机械买点，待新主业财报验证")
    if not recipe.actionable_buy and recipe.scenario_caps:
        recipe.scenario_caps.pop("buyCap", None)
        recipe.scenario_caps["actionable_buy"] = False

    # 8. 主 LLM 写正文（最多 initial + 1 次结构修复；caps 永不由 LLM 改）
    sys_prompt = build_driver_system_prompt()
    user_prompt = build_driver_user_prompt(code, data_context, peers_context, recipe, cards_txt, ev_map, audit, thesis_review)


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
        _expand_compact_writer_output(candidate, raw_data, recipe, audit)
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
        # 非可执行参考区间：对齐 levels 与 buyLine.watch / fairRange，确保 validator 一致性通过
        lv0 = data.get("levels") if isinstance(data.get("levels"), dict) else {}
        bl0 = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
        wl0 = lv0.get("watchLine")
        if isinstance(wl0, (int, float)) and wl0 > 0:
            bl0["watch"] = wl0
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
        "divYield": q.get("dividend_yield") if q.get("dividend_yield") is not None else ((getattr(profile, "derived", {}) or {}).get("dividend_yield") if profile is not None else None),
        "dividend_yield": q.get("dividend_yield") if q.get("dividend_yield") is not None else ((getattr(profile, "derived", {}) or {}).get("dividend_yield") if profile is not None else None),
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
        lv_ins = data.get("levels") if isinstance(data.get("levels"), dict) else {}
        lv_ins["safetyDiscount"] = float(getattr(recipe, "safety_discount", None) or 0.7)
        data["levels"] = lv_ins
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


def lv_get(data: dict, key: str):
    return (data.get("levels") or {}).get(key)


_MAIN_WRITER_LLM_CACHE: dict[int, Any] = {}


def _call_main_writer_llm(engine, sys_prompt: str, user_prompt: str) -> dict:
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
                wcfg = _dc.replace(llm_cfg, reasoning_effort="low", max_tokens=4096,
                                   timeout=min(90, int(getattr(llm_cfg, "timeout", 90) or 90)))
                w_llm = LLMClient(wcfg)
                _MAIN_WRITER_LLM_CACHE[key] = w_llm
            target_llm = w_llm
        except Exception:  # noqa: BLE001
            target_llm = getattr(engine, "llm", None)
    if target_llm is not None:
        try:
            return target_llm.chat_json(sys_prompt, user_prompt, temperature=0.2,
                                        reasoning_effort="low", max_tokens=4096)
        except TypeError:
            pass
    fallback_llm = getattr(engine, "llm", None)
    if fallback_llm is not None:
        return fallback_llm.chat_json(sys_prompt, user_prompt)
    raise RuntimeError("no llm client available")


def _expand_compact_writer_output(data: dict, raw_data: dict, recipe, audit: dict) -> None:
    """把 DRIVER_WRITER_CONTRACT 的精简定性字段映射为完整契约字段（Python 生成一切数字）。"""
    caps = recipe.scenario_caps or {}
    b_cap = caps.get("bearCap") or (data.get("scenarios") or {}).get("bearCap") or 0
    m_cap = caps.get("baseCap") or (data.get("scenarios") or {}).get("baseCap") or 0
    h_cap = caps.get("bullCap") or (data.get("scenarios") or {}).get("bullCap") or 0
    q = raw_data.get("quote") or {}
    price = q.get("price") or 0
    mcap_now = q.get("market_cap") or 0

    core = sanitize_public_text(str(data.get("coreLogic") or "").strip(), 260)
    im_txt = ""
    steps_im = next((l.steps for l in (recipe.lenses or []) if l.id == "market_implied"), [])
    im_txt = "；".join(str(x) for x in steps_im[:2])
    mp_auto = (f"当前总市值约 {mcap_now:.0f} 亿元（股价 {price} 元）。主透镜三档情景市值为 "
               f"{b_cap:.0f}/{m_cap:.0f}/{h_cap:.0f} 亿元。现价反向隐含要求：{im_txt}。" if m_cap else "")
    if core:
        data["marketPricing"] = f"{core} {mp_auto}"[:600]
    else:
        data["marketPricing"] = (mp_auto + "核心业务量价需结合后续季报验证，当前按给定情景权衡风险与空间。")[:600]

    sc_note = sanitize_public_text(str(data.get("scenariosNote") or "").strip(), 260)
    steps_s = "；".join(str(x) for x in (recipe.formula_steps or [])[:3])[:180]
    data.setdefault("scenarios", {})
    if isinstance(data["scenarios"], dict):
        base_note = f"三档情景（市值 {b_cap:.0f}/{m_cap:.0f}/{h_cap:.0f} 亿元）：{steps_s}。" if m_cap else "信息不足/不参与：主业盈利前景缺乏可验证锚。"
        data["scenarios"]["note"] = (base_note + sc_note)[:360] if sc_note else (base_note + " 保守至乐观差异由关键量价与利润率假设区间驱动，需跟踪下期财报验证。")[:360]
    # gaps 补入审计硬缺口（保证 honesty）
    gaps = data.get("gaps") if isinstance(data.get("gaps"), list) else []
    have_items = {str(g.get("item")) for g in gaps if isinstance(g, dict)}
    for gtxt in (audit.get("gaps") or [])[:2]:
        short_g = sanitize_public_text(str(gtxt), 30)
        if short_g and short_g not in have_items:
            gaps.append({"item": short_g[:16], "impact": "关键假设未获一手验证，仅作参考", "verify": "跟踪定期报告/经营公告披露"})
    data["gaps"] = gaps[:8]
    # thesisReview 文本
    if data.get("coreLogic") and not data.get("thesisSummary"):
        data["thesisSummary"] = core[:80]
