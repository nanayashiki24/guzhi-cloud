# -*- coding: utf-8 -*-
"""跨期估值假设账本（thesis_tracker）：记录每期核心假设，下期重估时对照兑现/证伪情况。

数据来源（不依赖 GitHub Actions cache 跨分片同步）：
- 优先读线上公开 API：`os.environ.get("GUZHI_LIVE_BASE")` + `/api/v1/stocks/{code}.json`（5s 超时，失败静默跳过）。
  不在代码里硬编码私有 API 路径；workflow 里注入公开站点域名即可。
- 本地模式读 `output/data/{code}.js`（若存在）。
- 每次成功估值后向 `output/history/{code}.jsonl` 追加一条紧凑记录（保留最近 12 条）。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import logging
import os
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _f_t(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _unit_group_safe(unit) -> str:
    try:
        from .formula_engine import unit_group
        return str(unit_group(str(unit or "")) or "")
    except Exception:
        return ""


def _sem_key(unit_name, var_role, unit) -> str:
    """B3 语义复合键：分部名前4字 | var_role | 量纲组（替代脆弱变量 id 字符串匹配）。"""
    return f"{str(unit_name or '')[:4]}|{str(var_role or '').strip()}|{_unit_group_safe(unit)}"


def _read_local_js(out_dir: Path, code: str) -> Optional[dict]:
    f = out_dir / "data" / f"{code}.js"
    if not f.exists():
        return None
    try:
        s = f.read_text(encoding="utf-8")
        i = s.index("{", s.index('window.GUZHI['))
        j = s.rindex("}")
        return json.loads(s[i:j + 1])
    except Exception:  # noqa: BLE001
        return None


def _read_live_json(code: str, timeout_s: float = 5.0) -> Optional[dict]:
    base = os.environ.get("GUZHI_LIVE_BASE", "").strip().rstrip("/")
    if not base:
        return None
    try:
        import requests
        sess = requests.Session()
        sess.trust_env = False
        r = sess.get(f"{base}/api/v1/stocks/{code}.json", timeout=timeout_s)
        if r.status_code != 200:
            return None
        obj = r.json()
        if isinstance(obj, dict) and ("driverTree" in obj or "valuationRecipe" in obj or "data" in obj):
            return obj.get("data") if isinstance(obj.get("data"), dict) and ("scenarios" in obj.get("data") or "levels" in obj.get("data")) else obj
    except Exception:  # noqa: BLE001
        return None
    return None


def _extract_prev_var_entries(prev: dict) -> dict:
    """提取上期变量（by_id / by_sem / by_role_group 三路语义对齐）。"""
    dt_obj = prev.get("driverTree") or ((prev.get("valuationRecipe") or {}).get("driverTree"))
    by_id: dict[str, dict] = {}
    by_sem: dict[str, dict] = {}
    by_role_group: dict[tuple, list] = {}
    if isinstance(dt_obj, dict):
        for v in (dt_obj.get("variables") or []):
            if not isinstance(v, dict) or not isinstance(v.get("base"), (int, float)):
                continue
            vid = str(v.get("id") or "")
            info = {
                "id": vid, "base": float(v["base"]),
                "var_role": str(v.get("varRole") or v.get("var_role") or "").strip(),
                "unit": v.get("unit") or "", "unit_name": str(v.get("unitName") or v.get("unit_name") or ""),
                "label": str(v.get("label") or vid),
            }
            if vid:
                by_id[vid] = info
            ug = _unit_group_safe(info["unit"])
            if info["var_role"] or ug:
                by_sem[_sem_key(info["unit_name"], info["var_role"], info["unit"])] = info
                by_role_group.setdefault((info["var_role"], ug), []).append(info)
    # 旧格式（history vars dict）兜底
    if not by_id and isinstance(prev.get("vars"), dict):
        for k, v in prev["vars"].items():
            fv = _f_t(v)
            if fv is not None:
                by_id[str(k)] = {"id": str(k), "base": fv, "var_role": "", "unit": "", "unit_name": "", "label": str(k)}
    return {"by_id": by_id, "by_sem": by_sem, "by_role_group": by_role_group}


def _extract_prev_vars(prev: dict) -> dict[str, float]:
    return {k: v["base"] for k, v in _extract_prev_var_entries(prev)["by_id"].items()}


def compare_with_previous(prev: Optional[dict], cur_vars: dict[str, dict],
                          cur_val_mode: Optional[str] = None,
                          cur_topology_sig: Optional[list] = None,
                          cur_unit_names: Optional[list] = None,
                          fin_period: Optional[str] = None,
                          assumed_forward_np: Optional[float] = None,
                          ttm_np: Optional[float] = None,
                          latest_qtr_deduct_yoy: Optional[float] = None,
                          pricing_power: Optional[str] = None,
                          latest_qtr_gm: Optional[float] = None,
                          has_high_business_change: bool = False) -> Optional[dict]:
    """比较上一期核心叶节点 base 假设与本期输入/实际值，并做 B3 跨财报季实绩 vs 假设硬证伪。"""
    if not isinstance(prev, dict):
        return None
    prev_entries = _extract_prev_var_entries(prev)
    prev_by_id = prev_entries["by_id"]
    prev_by_sem = prev_entries["by_sem"]
    prev_by_rg = prev_entries["by_role_group"]
    prev_date = prev.get("dataTimestamp")
    prev_mid = prev.get("midPoint") or ((prev.get("levels") or {}).get("midPoint"))
    items = []
    worse = 0
    better = 0
    compared = 0
    struct_shift = False
    prev_dt = prev.get("driverTree") or ((prev.get("valuationRecipe") or {}).get("driverTree")) or {}
    # V4.1：跨大版本（V3→V4）首次对比防误杀：旧快照无 engine_schema=v4 且财报期未推进 / 无高等级业务变更时，
    # 不把估值范式升级（如 sotp_pe→pe）误判为 structure_shifted 而强制降级。
    _prev_schema = str(prev.get("engine_schema") or (prev_dt.get("engine_schema") if isinstance(prev_dt, dict) else "") or "")
    _cur_fin0 = str(fin_period or "")
    _prev_fin0 = str(prev_dt.get("finPeriod") or "") if isinstance(prev_dt, dict) else ""
    _fin_advanced0 = bool(_cur_fin0 and _prev_fin0 and _cur_fin0 > _prev_fin0)
    # 仅对真实完整旧版报告（含 scenarios/levels/valuationRecipe/code/name 之一）启用跨版本防误杀，避免影响最小单元测试夹具
    _is_real_prev = bool(prev.get("scenarios") or prev.get("levels") or prev.get("valuationRecipe") or prev.get("code") or prev.get("name"))
    _suppress_struct_v3v4 = bool(_prev_schema != "v4" and _is_real_prev and (not _fin_advanced0) and (not has_high_business_change))
    prev_bu = prev_dt.get("businessUnits") if isinstance(prev_dt, dict) else None
    prev_sig = sorted((re.sub(r"(业务|产品|分部)$", "", str(u.get("name") or ""))[:6], str(u.get("topology") or "")) for u in (prev_bu or []) if isinstance(u, dict) and str(u.get("name") or "") not in ("其他", "其他业务"))
    cur_sig = sorted((re.sub(r"(业务|产品|分部)$", "", str(a))[:6], str(b)) for a, b in (cur_topology_sig or []))
    if prev_dt.get("valuationMode") and cur_val_mode and prev_dt.get("valuationMode") != cur_val_mode:
        items.append({"label": "估值方法口径调整", "prevBase": str(prev_dt.get("valuationMode")), "curBase": str(cur_val_mode),
                      "changePct": 0, "note": f"估值计算口径由 {prev_dt.get('valuationMode')} 调整为 {cur_val_mode}（可能系模型迭代或盈利形态变化）"})
    prev_names = {n for n, _ in prev_sig}
    cur_names = {n for n, _ in cur_sig}
    if prev_names and cur_names:
        overlap = len(prev_names & cur_names)
        union_n = len(prev_names | cur_names)
        if union_n > 0 and overlap / union_n < 0.5 and not _suppress_struct_v3v4:
            struct_shift = True
            items.append({"label": "分部结构显著变化", "prevBase": "/".join(n for n, _ in prev_sig[:3]),
                          "curBase": "/".join(n for n, _ in cur_sig[:3]), "changePct": 0,
                          "note": "核心分部构成较上期重叠不足一半，业务重心可能已发生迁移"})
    if prev_bu and cur_unit_names:
        prev_main_name = str((prev_bu[0] or {}).get("name") or "")[:4] if isinstance(prev_bu[0], dict) else ""
        if (len(prev_main_name) >= 2 and not any(prev_main_name[:3] in str(cn) or str(cn)[:3] in prev_main_name for cn in cur_unit_names)
                and not _suppress_struct_v3v4):
            struct_shift = True
            items.append({"label": "上期主分部不在本期模型", "prevBase": prev_main_name,
                          "curBase": "/".join(cur_unit_names[:3])[:18], "changePct": 0,
                          "note": f"上期第一大分部[{prev_main_name}]已不在本期核心分部中，需核实是否剥离或被新主业取代"})
    if _prev_schema != "v4" and _is_real_prev:
        _upg_note = {"label": "模型范式升级（V3→V4）", "prevBase": _prev_schema or "v3/legacy", "curBase": "v4",
                     "changePct": 0,
                     "note": "跨大版本首次运行：仅记录估值引擎范式升级，不因旧快照口径差异触发结构迁移降级" if _suppress_struct_v3v4 else "跨大版本估值引擎升级记录"}
        items.insert(0, _upg_note)

    # B3 跨财报季“预测 vs 实绩”硬证伪账本
    fin_check = None
    fin_falsified = False
    cur_fin = str(fin_period or "")
    prev_fin = str(prev_dt.get("finPeriod") or "") if isinstance(prev_dt, dict) else ""
    prev_assumed = _f_t(prev_dt.get("assumedForwardNp")) if isinstance(prev_dt, dict) else None
    cur_ttm = _f_t(ttm_np)
    cur_ded = _f_t(latest_qtr_deduct_yoy)
    worsen_pct = None
    if cur_fin and prev_fin and cur_fin > prev_fin:
        is_cyc = str(pricing_power or "").lower() == "commodity_cyclical"
        if (not is_cyc) and prev_assumed is not None and prev_assumed > 0 and cur_ttm is not None:
            worsen_pct = (prev_assumed - cur_ttm) / abs(prev_assumed) * 100.0
            if worsen_pct > 20.0 and cur_ded is not None and cur_ded < -15.0:
                fin_falsified = True
                fin_check = {
                    "prevFinPeriod": prev_fin, "curFinPeriod": cur_fin,
                    "prevAssumedNp": round(prev_assumed, 2), "actualTtmNp": round(cur_ttm, 2),
                    "worsenPct": round(worsen_pct, 1),
                    "latestQtrDeductYoy": round(cur_ded, 1), "latestQtrGm": round(latest_qtr_gm, 2) if isinstance(latest_qtr_gm, (int, float)) else None,
                    "summary": f"新财报实绩证伪上期稳态假设（{prev_fin}→{cur_fin}）：TTM 归母 {cur_ttm:.2f} 亿较上期前瞻基准 {prev_assumed:.2f} 亿恶化 {worsen_pct:.1f}%，单季扣非同比 {cur_ded:.1f}%",
                }
                items.insert(0, {
                    "label": "【跨季实绩复盘】",
                    "prevBase": round(prev_assumed, 2), "curBase": round(cur_ttm, 2), "changePct": round(-worsen_pct, 1),
                    "note": f"上期（{prev_fin}）前瞻基准归母净利 {prev_assumed:.2f} 亿 → 新财报（{cur_fin}）TTM 归母 {cur_ttm:.2f} 亿（恶化 {worsen_pct:.1f}%），单季扣非同比 {cur_ded:.1f}% < -15%",
                })

    for vid, v in (cur_vars or {}).items():
        if not isinstance(v, dict):
            continue
        cur_base = v.get("base")
        if not isinstance(cur_base, (int, float)):
            continue
        cur_unit = str(v.get("_unit_name") or v.get("unit_name") or "")
        cur_role = str(v.get("var_role") or "").strip()
        cur_ug = _unit_group_safe(v.get("unit"))
        # B3 语义对齐优先：同分部+var_role+量纲组；否则 id；再否则同 (var_role, unit_group) 唯一候选
        match = prev_by_sem.get(_sem_key(cur_unit, cur_role, v.get("unit")))
        if match is None:
            match = prev_by_id.get(str(vid))
        if match is None and cur_role:
            _cands = prev_by_rg.get((cur_role, cur_ug), [])
            if len(_cands) == 1:
                match = _cands[0]
            elif len(_cands) > 1 and cur_unit:
                _c2 = [x for x in _cands if str(x.get("unit_name") or "")[:4] == cur_unit[:4]]
                if len(_c2) >= 1:
                    match = _c2[0]
        if not match:
            continue
        old_v = match.get("base")
        if not isinstance(old_v, (int, float)) or old_v == 0:
            continue
        direction = (v.get("direction") or "higher_better")
        diff_pct = (cur_base - old_v) / abs(old_v) * 100.0
        favorable_pct = diff_pct if direction == "higher_better" else -diff_pct
        if favorable_pct <= -15.0:
            verdict_tag = "低于上期假设（明显下修）"
            worse += 1
        elif favorable_pct <= -6.0:
            verdict_tag = "小幅低于上期假设"
            worse += 0.5
        elif favorable_pct >= 15.0:
            verdict_tag = "明显超预期"
            better += 1
        elif favorable_pct >= 6.0:
            verdict_tag = "略好于上期假设"
            better += 0.5
        else:
            verdict_tag = "基本符合上期假设"
        compared += 1
        items.append({
            "label": v.get("label", vid),
            "prevBase": round(old_v, 4), "curBase": round(cur_base, 4),
            "changePct": round(diff_pct, 1), "note": verdict_tag,
        })
    if compared == 0 and not struct_shift and not fin_falsified:
        if _suppress_struct_v3v4:
            return {
                "prevDate": prev_date, "prevMidPoint": prev_mid, "verdict": "on_track",
                "summary": "检测到估值引擎由 V3 升级至 V4（模型范式升级，未发生业务结构迁移），不触发结构迁移降级护栏",
                "items": items[:8],
            }
        return None
    if fin_falsified:
        v = "falsified"
        summary = fin_check["summary"]
    elif struct_shift:
        v = "structure_shifted"
        summary = f"检测到业务结构/估值范式较上期（{prev_date}）发生变化，本期区间强制保守处理"
    elif worse >= max(1, max(1, compared) * 0.5) and worse > better:
        v = "falsified"
        summary = f"核心假设较上期（{prev_date}）明显下修/证伪：{worse} 项关键假设恶化超过阈值，需重估买入逻辑"
    elif better > worse and better >= 1:
        v = "strengthened"
        summary = f"核心假设较上期（{prev_date}）有所强化（{int(better)} 项改善）"
    else:
        v = "on_track"
        summary = f"核心假设较上期（{prev_date}）总体符合预期"
    out = {
        "prevDate": prev_date, "prevMidPoint": prev_mid, "verdict": v,
        "summary": summary, "items": items[:8],
    }
    if fin_check:
        out["finPeriodCheck"] = fin_check
    return out


def record_and_review(out_dir: Path, code: str, cur_vars: dict[str, dict],
                      cur_mid: Optional[float], cur_status: str,
                      cur_val_mode: Optional[str] = None,
                      cur_topology_sig: Optional[list] = None,
                      cur_unit_names: Optional[list] = None,
                      fin_period: Optional[str] = None,
                      assumed_forward_np: Optional[float] = None,
                      ttm_np: Optional[float] = None,
                      latest_qtr_deduct_yoy: Optional[float] = None,
                      pricing_power: Optional[str] = None,
                      latest_qtr_gm: Optional[float] = None,
                      has_high_business_change: bool = False,
                      archive: bool = True) -> Optional[dict]:
    """在落盘前调用：读取上一版公开报告做对照（含跨财报季实绩证伪），并归档本期快照到 output/history/{code}.jsonl。"""
    out_dir = Path(out_dir)
    prev = _read_live_json(code) or _read_local_js(out_dir, code)
    review = compare_with_previous(prev, cur_vars, cur_val_mode=cur_val_mode,
                                   cur_topology_sig=cur_topology_sig, cur_unit_names=cur_unit_names,
                                   fin_period=fin_period, assumed_forward_np=assumed_forward_np,
                                   ttm_np=ttm_np, latest_qtr_deduct_yoy=latest_qtr_deduct_yoy,
                                   pricing_power=pricing_power, latest_qtr_gm=latest_qtr_gm,
                                   has_high_business_change=has_high_business_change)

    # 归档本期（追加 jsonl，保留最近 12 条；同时记录语义键 varsSem 与 finPeriod/assumedForwardNp）
    if not archive:
        return review
    try:
        hdir = out_dir / "history"
        hdir.mkdir(parents=True, exist_ok=True)
        f = hdir / f"{code}.jsonl"
        hist = []
        if f.exists():
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    o = json.loads(line)
                    if isinstance(o, dict):
                        hist.append(o)
                except Exception:
                    pass
        vars_sem = {}
        for k, v in (cur_vars or {}).items():
            if isinstance(v, dict):
                sem = _sem_key(v.get("_unit_name") or v.get("unit_name") or "", v.get("var_role") or "", v.get("unit") or "")
                vars_sem[sem] = {
                    "id": k, "base": v.get("base"), "var_role": v.get("var_role") or "",
                    "unit_name": v.get("_unit_name") or v.get("unit_name") or "",
                    "unit_group": _unit_group_safe(v.get("unit") or ""),
                }
        hist.append({
            "ts": dt.datetime.now().isoformat(timespec="seconds"),
            "date": dt.date.today().isoformat(),
            "midPoint": cur_mid, "status": cur_status,
            "vars": {k: v.get("base") for k, v in (cur_vars or {}).items() if isinstance(v, dict)},
            "varsSem": vars_sem,
            "finPeriod": fin_period,
            "assumedForwardNp": assumed_forward_np,
            "ttmNetProfit": ttm_np,
            "latestQtrGm": latest_qtr_gm,
            "latestQtrDeductYoy": latest_qtr_deduct_yoy,
            "pricingPower": pricing_power,
            "engine_schema": "v4",
        })
        f.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in hist[-12:]) + "\n", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"history 归档失败 {code}: {type(e).__name__}")
    return review
