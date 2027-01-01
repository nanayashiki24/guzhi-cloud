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


def _extract_prev_vars(prev: dict) -> dict[str, float]:
    dt_obj = prev.get("driverTree") or ((prev.get("valuationRecipe") or {}).get("driverTree"))
    out: dict[str, float] = {}
    if isinstance(dt_obj, dict):
        for v in (dt_obj.get("variables") or []):
            if isinstance(v, dict) and isinstance(v.get("base"), (int, float)):
                out[str(v.get("id"))] = float(v["base"])
    return out


def compare_with_previous(prev: Optional[dict], cur_vars: dict[str, dict],
                          cur_val_mode: Optional[str] = None,
                          cur_topology_sig: Optional[list] = None,
                          cur_unit_names: Optional[list] = None) -> Optional[dict]:
    """比较上一期核心叶节点 base 假设与本期输入/实际值，给 verdict 与 items。"""
    if not isinstance(prev, dict):
        return None
    prev_vars = _extract_prev_vars(prev)
    prev_date = prev.get("dataTimestamp")
    prev_mid = prev.get("midPoint") or ((prev.get("levels") or {}).get("midPoint"))
    items = []
    worse = 0
    better = 0
    compared = 0
    struct_shift = False
    prev_dt = prev.get("driverTree") or ((prev.get("valuationRecipe") or {}).get("driverTree")) or {}
    prev_bu = prev_dt.get("businessUnits") if isinstance(prev_dt, dict) else None
    prev_sig = sorted((re.sub(r"(业务|产品|分部)$", "", str(u.get("name") or ""))[:6], str(u.get("topology") or "")) for u in (prev_bu or []) if isinstance(u, dict) and str(u.get("name") or "") not in ("其他", "其他业务"))
    cur_sig = sorted((re.sub(r"(业务|产品|分部)$", "", str(a))[:6], str(b)) for a, b in (cur_topology_sig or []))
    # 估值范式字符串本身的变化（如引擎方法论升级从 sotp_pe 改为 dividend_bond）只作提示记录，不直接判定公司业务突变
    if prev_dt.get("valuationMode") and cur_val_mode and prev_dt.get("valuationMode") != cur_val_mode:
        items.append({"label": "估值方法口径调整", "prevBase": str(prev_dt.get("valuationMode")), "curBase": str(cur_val_mode),
                      "changePct": 0, "note": f"估值计算口径由 {prev_dt.get('valuationMode')} 调整为 {cur_val_mode}（可能系模型迭代或盈利形态变化）"})
    prev_names = {n for n, _ in prev_sig}
    cur_names = {n for n, _ in cur_sig}
    if prev_names and cur_names:
        overlap = len(prev_names & cur_names)
        union_n = len(prev_names | cur_names)
        if union_n > 0 and overlap / union_n < 0.5:
            struct_shift = True
            items.append({"label": "分部结构显著变化", "prevBase": "/".join(n for n, _ in prev_sig[:3]),
                          "curBase": "/".join(n for n, _ in cur_sig[:3]), "changePct": 0,
                          "note": "核心分部构成较上期重叠不足一半，业务重心可能已发生迁移"})
    if prev_bu and cur_unit_names:
        prev_main_name = str((prev_bu[0] or {}).get("name") or "")[:4] if isinstance(prev_bu[0], dict) else ""
        if len(prev_main_name) >= 2 and not any(prev_main_name[:3] in str(cn) or str(cn)[:3] in prev_main_name for cn in cur_unit_names):
            struct_shift = True
            items.append({"label": "上期主分部不在本期模型", "prevBase": prev_main_name,
                          "curBase": "/".join(cur_unit_names[:3])[:18], "changePct": 0,
                          "note": f"上期第一大分部[{prev_main_name}]已不在本期核心分部中，需核实是否剥离或被新主业取代"})
    for vid, v in (cur_vars or {}).items():
        old_v = prev_vars.get(vid)
        cur_base = v.get("base") if isinstance(v, dict) else None
        if not isinstance(old_v, (int, float)) or not isinstance(cur_base, (int, float)) or old_v == 0:
            continue
        direction = (v.get("direction") or "higher_better") if isinstance(v, dict) else "higher_better"
        diff_pct = (cur_base - old_v) / abs(old_v) * 100.0
        # 按对利润有利方向判断改善/恶化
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
            "label": v.get("label", vid) if isinstance(v, dict) else vid,
            "prevBase": round(old_v, 4), "curBase": round(cur_base, 4),
            "changePct": round(diff_pct, 1), "note": verdict_tag,
        })
    if compared == 0 and not struct_shift:
        return None
    if struct_shift:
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
    return {
        "prevDate": prev_date, "prevMidPoint": prev_mid, "verdict": v,
        "summary": summary, "items": items[:8],
    }


def record_and_review(out_dir: Path, code: str, cur_vars: dict[str, dict],
                      cur_mid: Optional[float], cur_status: str,
                      cur_val_mode: Optional[str] = None,
                      cur_topology_sig: Optional[list] = None,
                      cur_unit_names: Optional[list] = None) -> Optional[dict]:
    """在落盘前调用：读取上一版公开报告做对照，并归档本期快照到 output/history/{code}.jsonl。"""
    out_dir = Path(out_dir)
    prev = _read_live_json(code) or _read_local_js(out_dir, code)
    review = compare_with_previous(prev, cur_vars, cur_val_mode=cur_val_mode,
                                   cur_topology_sig=cur_topology_sig, cur_unit_names=cur_unit_names)

    # 归档本期（追加 jsonl，保留最近 12 条）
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
        hist.append({
            "ts": dt.datetime.now().isoformat(timespec="seconds"),
            "date": dt.date.today().isoformat(),
            "midPoint": cur_mid, "status": cur_status,
            "vars": {k: v.get("base") for k, v in (cur_vars or {}).items() if isinstance(v, dict)},
        })
        f.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in hist[-12:]) + "\n", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"history 归档失败 {code}: {type(e).__name__}")
    return review
