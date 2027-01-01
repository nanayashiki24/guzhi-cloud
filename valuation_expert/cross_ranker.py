# -*- coding: utf-8 -*-
"""全市场机会成本与同赛道横向赔率排名（cross_ranker.py，纯 Python 0 LLM）。

核心理念（物归原位：融入第四节同业比较与扫描榜，不新增页面卡片）：
- 用全市场可靠（reliable）现金牛中隐含回报率较高的一组（P75）作为机会成本参照；
- 对同一三级行业内的标的按“可执行买点相对现价的安全边际/参考中枢空间、盈利质量、负债约束”排序，给出“同赛道性价比第 k/N 名”；
- 结果写入第四节 peers.note / 扫描索引，供红队精选击球榜筛选。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Optional


def _f(v) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def score_candidate_opp(obj: dict) -> dict:
    """从单份估值报告 JSON 计算可执行买点吸引力与参考中枢空间得分（0~100）。"""
    status = str(obj.get("valuationStatus") or "")
    lv = obj.get("levels") or {}
    q = obj.get("snapshot") or {}
    price = _f(q.get("price"))
    buy = _f(lv.get("buyZone"))
    mid = _f(lv.get("midPoint"))
    fl = _f(lv.get("fairLow"))
    fx = obj.get("forensics") or {}
    fcf_conv = _f(fx.get("fcfConversion"))
    roic_proxy = _f(fx.get("truePeIbMarketCapAfterNetCash"))

    score = 0.0
    if status == "reliable" and obj.get("actionableBuy") and buy and buy > 0 and price and price > 0:
        # 现价距买价的安全距离：在 +25% 折价处封顶，不无限奖励异常高折价（把区分度留给质量分）
        disc_vs_buy = (buy / price - 1.0) * 100.0  # >0 表示现价已在买点下方
        disc_cap = min(disc_vs_buy, 25.0)
        score += max(0.0, min(35.0, 15.0 + disc_cap * 0.8))
    elif status == "reference_only" and fl and price and price > 0:
        disc_vs_fl = (fl / price - 1.0) * 100.0
        score += max(0.0, min(25.0, 10.0 + min(disc_vs_fl, 25.0) * 0.8))
    else:
        score += 5.0

    # 中枢上行空间（非可执行区间不放大）
    if mid and price and price > 0 and status == "reliable":
        up_mid = (mid / price - 1.0) * 100.0
        score += max(0.0, min(25.0, 10.0 + up_mid * 0.5))

    # 质量分：FCF 转化、ROIC 与红旗扣减
    if fcf_conv is not None and fcf_conv >= 0.8:
        score += 12.0
    elif fcf_conv is not None and fcf_conv < 0.4:
        score -= 8.0
    roic = _f(fx.get("roic")) if _f(fx.get("roic")) is not None else _f(fx.get("roicTTM"))
    if roic is not None:
        if roic >= 12.0:
            score += 6.0
        elif roic < 6.0:
            score -= 4.0
    rf_n = int(_f(fx.get("redFlagCount")) or 0)
    score -= min(12.0, rf_n * 3.0)
    score = round(max(0.0, min(100.0, score)), 2)
    return {"oppScore": score, "status": status}


def compute_cross_rankings(entries: list[dict]) -> dict:
    """entries: [{"code", "name", "l3", "oppScore", "status", "price", "buy", "fairLow", "mid"}] → 横向排名 dict。"""
    # 全市场可靠标的的机会成本底线（用可靠标的参考中枢空间分布 P50/P75 参照）
    reliable_scores = sorted([e["oppScore"] for e in entries if isinstance(e, dict) and e.get("status") == "reliable"])
    p75_score = reliable_scores[int(len(reliable_scores) * 0.75)] if reliable_scores else 55.0
    by_l3: dict[str, list[dict]] = {}
    for e in entries:
        if isinstance(e, dict) and e.get("l3"):
            by_l3.setdefault(str(e["l3"]), []).append(e)
    out = {}
    for l3, rows in by_l3.items():
        s_rows = sorted(rows, key=lambda x: (-float(x.get("oppScore") or 0), str(x.get("code") or "")))
        n = len(s_rows)
        for rank, r in enumerate(s_rows, 1):
            out[str(r["code"])] = {
                "sectorL3": l3, "rank": rank, "totalInSector": n,
                "oppScore": r.get("oppScore"), "sectorMedianOppScore": s_rows[n // 2].get("oppScore") if n else None,
                "origin": "system",
                "text": f"同三级行业（{l3}）性价比排序第 {rank}/{n} 名（系统综合买点距离、中枢空间与现金流质量计算）",
            }
    return out


def load_or_build_cross_rankings(out_dir: Path) -> dict:
    """扫描本地 output/data/*.js 实时计算全池横向排名并写缓存。"""
    import re
    data_dir = Path(out_dir) / "data"
    entries = []
    if data_dir.exists():
        for fp in sorted(data_dir.glob("[0-9]" * 6 + ".js")):
            try:
                txt = fp.read_text(encoding="utf-8")
                m = re.search(r'window\.GUZHI\s*\[\s*"\d{6}"\s*\]\s*=\s*', txt)
                if not m:
                    continue
                obj = json.loads(txt[m.end():txt.rfind("}") + 1])
                fx = obj.get("forensics") or {}
                hl_ind = str((obj.get("valuationRecipe") or {}).get("className") or "")
                l3 = str(fx.get("industryL3") or hl_ind or "") or "全部"
                sc = score_candidate_opp(obj)
                lv = obj.get("levels") or {}
                entries.append({"code": fp.stem, "name": obj.get("name"), "l3": l3 or "全部",
                                "oppScore": sc["oppScore"], "status": sc["status"]})
            except Exception:
                continue
    ranks = compute_cross_rankings(entries)
    try:
        cf = Path(out_dir) / "cache" / "cross_rankings.json"
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text(json.dumps(ranks, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return ranks
