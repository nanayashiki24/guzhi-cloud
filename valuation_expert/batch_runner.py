"""批量估值运行器

支持：
- 单只估值
- 批量估值（并行波次）
- 进度恢复（基于 run 文件）
- 失败重试
"""

import json
import os
import re
import time
import uuid
import logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

from .config import AppConfig
from .data_sources import DataFetcher
from .llm_client import LLMClient
from .prompts import build_full_system_prompt, build_analysis_user_prompt, load_reference_supplement
from .validator import Validator, ValidationResult
from .output_manager import OutputManager
from .utils import normalize_code, market_of, symbol_of, now_iso_local

logger = logging.getLogger(__name__)


def normalize_data_timestamp(data: dict, code: str = "", today=None) -> bool:
    """将 dataTimestamp 统一为实际取数日（允许传入 today 便于测试）。

    dataTimestamp 表示行情/取数日期，不是财报报告期；常规归一化不再向
    gaps 追加噪音。返回原值是否异常（未来/超过30天/无法解析）。
    """
    import datetime as _dts
    if today is None:
        real = _dts.date.today()
    elif isinstance(today, str):
        real = _dts.date.fromisoformat(today[:10])
    elif isinstance(today, _dts.datetime):
        real = today.date()
    else:
        real = today
    got = str(data.get("dataTimestamp") or "")[:10]
    bad = True
    try:
        gd = _dts.date.fromisoformat(got)
        bad = gd > real or (real - gd).days > 30
    except ValueError:
        bad = True
    data["dataTimestamp"] = real.isoformat()
    if bad:
        logger.warning(f"[{code}] dataTimestamp 非法({got}) → 已修正为 {real.isoformat()}")
    return bad


_AUTHOR_HIGH_UNCERTAINTY = {
    "C1_cycle_price", "C2_high_debt", "C3_capacity_driven",
    "C5_event_catalyst", "C7_growth_endgame",
}


def author_buy_discount(company_class: str = "") -> float:  # noqa: ARG001
    """作者买点折扣统一 0.7（2027-01-01 按案例库校准）。

    作者 worked cases 里明确给出买点的只有北汽蓝谷（目标低端×0.7）与赛力斯（0.68–0.7 折）；
    0.9 来自语录层的“稳健型”表述，不是案例。两者冲突以案例库为准，故统一 0.7。
    """
    return 0.7


_PRICE_REF_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])")


def _replace_price_refs(text, mapping: dict) -> str:
    """把自由文本里的旧价格引用（如「1.26元」「1.26至2.49元」）换成对齐后的新价格；
    只动价格语境（后接 元/至/到/~，或前接 至/到/~/≤/<），不碰「1.26亿元」「1.26倍」等其它数字"""
    if not isinstance(text, str) or not text or not mapping:
        return text

    def _sub(m):
        raw = m.group(1)
        if raw not in mapping:
            return m.group(0)
        tail = text[m.end():m.end() + 2]
        head = text[max(0, m.start() - 2):m.start()]
        if re.match(r"\s*(元|至|到|~|～|-)", tail) or re.search(r"(至|到|~|～|≤|<)\s*$", head):
            return mapping[raw]
        return m.group(0)

    return _PRICE_REF_RE.sub(_sub, text)


def apply_author_buy_levels(data: dict, company_class: str = "", buy_discount: float | None = None) -> list:
    """按作者买点体系对齐 levels/buyLine/zones。

    - midPoint = 基准情景合理价 baseCap / shares（独立基准价）
    - buyZone：若提供 buy_cap（DriverTree 口径 buyCap=保守情景×弹性折扣）则 buyZone=buyCap/shares（允许低于 fairLow）；
      否则按 legacy 口径 buyZone=midPoint×buy_discount 且不低于 fairLow。watchLine 为偏低区上沿（≥buyZone）。
    数字对齐后同步自由文本里的旧价格引用（LLM 按自己给的 mid/buy 写的分区结论，
    如「1.13元及以下」「1.26至2.49元」；不改会出现文字写 1.26、分区边界却是 1.18 的分裂）。
    """
    notes = []
    try:
        shares = data.get("shares")
        sc = data.get("scenarios") if isinstance(data.get("scenarios"), dict) else {}
        fr = data.get("fairRange") if isinstance(data.get("fairRange"), dict) else {}
        lv = data.get("levels") if isinstance(data.get("levels"), dict) else {}
        bl0 = data.get("buyLine") if isinstance(data.get("buyLine"), dict) else {}
        if lv.get("actionable") is False or bl0.get("actionable") is False:
            return ["参考买价区间（非高确定性买点，不按可执行买点处理）"]
        # DriverTree 模式（levels 或 valuationRecipe 标记 mode=driver_tree）：买价已由程序权威写入 buyCap，不做旧 mid 夹逼
        _vr0 = data.get("valuationRecipe") if isinstance(data.get("valuationRecipe"), dict) else {}
        if data.get("_driver_tree_mode") or _vr0.get("mode") == "driver_tree":
            return notes
        lo, hi = fr.get("low"), fr.get("high")
        base_cap = sc.get("baseCap")
        if not (isinstance(shares, (int, float)) and shares > 0
                and isinstance(lo, (int, float)) and isinstance(hi, (int, float))
                and isinstance(base_cap, (int, float)) and base_cap > 0
                and lo > 0 and hi >= lo):
            return notes
        old_vals = (lv.get("buyZone"), lv.get("watchLine"),
                    lv.get("midPoint") if isinstance(lv.get("midPoint"), (int, float)) else data.get("midPoint"))
        mid = round(base_cap / shares, 2)
        if mid < lo - 0.01 or mid > hi + 0.01:
            return notes
        mid = min(max(mid, lo), hi)
        disc = float(buy_discount) if buy_discount is not None else author_buy_discount(company_class)
        buy = round(mid * disc, 2)
        buy = min(max(buy, lo), mid)
        watch = mid
        lv.update({"fairLow": lo, "fairHigh": hi, "buyZone": buy,
                   "watchLine": watch, "midPoint": mid})
        data["levels"] = lv
        data["midPoint"] = mid
        bl = data.get("buyLine")
        if not isinstance(bl, dict):
            bl = {}
            data["buyLine"] = bl
        bl["zone"], bl["watch"] = buy, watch
        bl["text"] = ("≤ " + str(buy) + " 元")[:24]
        bl["watchText"] = ("≤ " + str(watch) + " 元进入偏低区")[:40]
        zones = data.get("zones")
        if isinstance(zones, list) and len(zones) == 4:
            bounds = [(0, buy), (buy, watch), (watch, hi), (hi, 9999)]
            for z, (mn, mx) in zip(zones, bounds):
                if isinstance(z, dict):
                    z["min"], z["max"] = mn, mx
        # 数字对齐后同步自由文本里的旧价格引用
        mapping = {}
        for o, n in zip(old_vals, (buy, watch, mid)):
            if isinstance(o, (int, float)) and abs(o - n) >= 0.005:
                for key in {f"{o:g}", f"{o:.2f}"}:
                    mapping[key] = f"{n:g}"
        if mapping:
            for z in zones or []:
                if isinstance(z, dict):
                    for k in ("conclusion", "weighing"):
                        z[k] = _replace_price_refs(z.get(k), mapping)
            bl["zoneNote"] = _replace_price_refs(bl.get("zoneNote"), mapping)
            for k in ("marketPricing", "conclusion", "oneLine"):
                if isinstance(data.get(k), str):
                    data[k] = _replace_price_refs(data[k], mapping)
            pd = data.get("premiumDiscount")
            if isinstance(pd, dict):
                for k, v in pd.items():
                    pd[k] = _replace_price_refs(v, mapping)
            notes.append("分区文本价格引用同步: "
                         + ", ".join(f"{a}->{b}" for a, b in list(mapping.items())[:4]))
        notes.append(f"作者买点对齐({company_class or 'C0'}): mid/watch={mid}, buy={buy}(×{disc})")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"作者买点对齐异常: {e}")
    return notes


def _catalyst_notes_for(config, code: str) -> str:
    """外部催化事实（catalyst_notes）：用户/其他项目提供的产业催化信息（如“昇腾 950DT 性价比 vs B200”）。

    来源优先级：config.catalyst_notes[code]（main.py --catalyst-file 注入）→ 环境变量 GUZHI_CATALYST_NOTES（JSON）。
    键 "_default" 表示纯文本（应用于本次请求的股票）。
    """
    notes = getattr(config, "catalyst_notes", None)
    if not isinstance(notes, dict) or not notes:
        raw = os.environ.get("GUZHI_CATALYST_NOTES", "").strip()
        notes = {}
        if raw:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    notes = {str(k).zfill(6) if str(k) != "_default" else "_default": str(v)
                             for k, v in obj.items()}
            except Exception:  # noqa: BLE001
                notes = {"_default": raw}
    if not isinstance(notes, dict):
        return ""
    return str(notes.get(code) or notes.get("_default") or "").strip()


def ensure_lens_cross_rows(data: dict, recipe, company_class: str = "") -> list:
    """Recipe 存在时，把作者主校验透镜写进 scenarios.cross（缺则补，保证首锚口径正确且可见）。

    - C1 CYCLE_PB / C8 银行：cross[0] 必须是 PB/净资产口径（利润是价格函数/会计估计）
    - C2 高负债：cross 必须含“含债/真实PE”路径（作者万科主校验）
    值取透镜 caps（亿）或诊断 KPI；补行只是把程序已算好的口径写进页面，不改 caps。
    """
    notes: list = []
    if recipe is None or not isinstance(data, dict):
        return notes
    sc = data.get("scenarios")
    if not isinstance(sc, dict):
        return notes
    cross = sc.get("cross")
    if not isinstance(cross, list):
        return notes
    pl = getattr(recipe, "primary_lens", None)
    mc = str(company_class or "")
    lenses = [pl] + list(getattr(recipe, "lenses", None) or [])

    def _row(lens, vals):
        return {"name": (getattr(lens, "label", "") or getattr(lens, "id", "透镜"))[:40],
                "bear": vals[0], "base": vals[1], "bull": vals[2],
                "formula": "；".join((getattr(lens, "steps", None) or [])[:2])[:200],
                "note": "程序按作者案例口径补入（Recipe 透镜）"}

    def _caps_vals(lens):
        c = getattr(lens, "caps", None) or {}
        if all(isinstance(c.get(k), (int, float)) for k in ("bearCap", "baseCap", "bullCap")):
            return (c["bearCap"], c["baseCap"], c["bullCap"])
        return None

    if mc == "C2_high_debt":
        lens = next((l for l in lenses if l is not None and getattr(l, "id", "") == "high_debt_ev"), None)
        has = any(isinstance(r, dict) and ("含债" in str(r.get("name", "")) or "真实PE" in str(r.get("name", "")))
                  for r in cross)
        if lens is not None and not has:
            kp = getattr(lens, "kpis", None) or {}
            eqi = kp.get("equity_if_true_pe_10_15") if isinstance(kp.get("equity_if_true_pe_10_15"), dict) else {}
            lo, hi = eqi.get("low"), eqi.get("high")
            if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
                vals = (lo, round((lo + hi) / 2.0, 2), hi)
            else:
                vals = (f"真实PE {kp.get('true_pe_total')}×", f"偿债 {kp.get('repay_years')} 年", "诊断口径")
            cross.insert(0, _row(lens, vals))
            notes.append("cross 补含债EV诊断行（作者万科主校验）")
    if mc in ("C1_cycle_price", "C8_bank") and pl is not None and getattr(pl, "id", "") in ("cycle_pb", "bank_pb"):
        first_name = str(cross[0].get("name", "")) if cross and isinstance(cross[0], dict) else ""
        if mc == "C8_bank":
            ok = ("PB" in first_name.upper() or "净资产" in first_name or "普通股" in first_name)
        else:
            ok = (getattr(recipe, "playbook_id", "") in ("CYCLE_PROFIT", "CYCLE_UNIT")
                  or not ("PE" in first_name.upper() and "PB" not in first_name.upper() and "含债" not in first_name))
        if not ok:
            cross.insert(0, _row(pl, _caps_vals(pl) or ("—", "—", "—")))
            notes.append(f"cross 首行补主透镜 {getattr(pl, 'id', '')}")
    return notes


def _ensure_insufficient_structure(data: dict, raw_data: dict, forensics: dict = None) -> None:
    """信息不足/不参与（无确定性 caps）时，补全页面/契约要求的占位结构。

    作者商汤案例（L8898）：未来市值无法预测时仍以资产清算底给“参考买入价”（折扣买入价），
    若连资产底也没有则以现价作参考占位；actionableBuy=False（非高确定性买点）。
    """
    if not isinstance(data, dict):
        return
    q = (raw_data or {}).get("quote") or {}
    snap = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
    price = q.get("price") if isinstance(q.get("price"), (int, float)) and q.get("price") > 0 else snap.get("price")
    mcap = q.get("market_cap") if isinstance(q.get("market_cap"), (int, float)) and q.get("market_cap") > 0 else snap.get("marketCap")
    shares = q.get("total_shares") or data.get("shares")
    if not shares and isinstance(price, (int, float)) and price > 0 and isinstance(mcap, (int, float)):
        shares = round(mcap / price, 4)
    if isinstance(mcap, (int, float)) and mcap > 0:
        data["shares"] = data.get("shares") or shares
        sc = data.get("scenarios") if isinstance(data.get("scenarios"), dict) else {}
        # 信息不足/不参与：统一占位表，不保留 LLM 自造情景（避免 0/非数字被预校正放大）
        sc["main"] = [{"name": "信息不足/不参与（仅列现价，不作估值）", "bear": round(mcap, 2),
                       "base": round(mcap, 2), "bull": round(mcap, 2), "total": True}]
        sc["cross"] = [{"name": "信息不足/不参与：缺可验证锚，不硬拍目标价",
                        "bear": round(mcap, 2), "base": round(mcap, 2), "bull": round(mcap, 2)}]
        sc["bearCap"], sc["baseCap"], sc["bullCap"] = round(mcap, 2), round(mcap, 2), round(mcap, 2)
        sc["anchor_note"] = "信息不足/不参与：caps 为现价市值占位，不构成估值"
        data["scenarios"] = sc
    if isinstance(price, (int, float)) and price > 0:
        def _n(v):
            try:
                x = float(v)
                return x if x == x else None
            except (TypeError, ValueError):
                return None
        fl = {}
        if isinstance(forensics, dict):
            fl = forensics.get("downsideFloor") or {}
        if not fl and isinstance(data.get("downsideFloor"), dict):
            fl = data["downsideFloor"]
        bps = _n(snap.get("bps"))
        if bps is None:
            fin_b = (raw_data or {}).get("finance") or {}
            bal_b = (fin_b.get("balance") or [{}])[0] if isinstance(fin_b.get("balance"), list) and fin_b.get("balance") else {}
            eq_b = _n(bal_b.get("parent_equity"))
            if eq_b is not None and isinstance(shares, (int, float)) and shares > 0:
                bps = eq_b / float(shares)
        from .buy_floor import resolve_insufficient_buy_reference
        bz, bz_type = resolve_insufficient_buy_reference(price, fl.get("floorPrice"), bps)
        sh = float(shares) if isinstance(shares, (int, float)) and shares > 0 else 1.0
        hi = round(max(round(price, 2), round(bz * 1.05, 2), round(bz + 0.01, 2)), 2)
        if hi <= bz:
            hi = round(bz + 0.01, 2)
        z2 = round(max(hi * 1.5, hi + 0.01), 2)
        if bz_type == "reference":
            fr_text = f"资产底参考买价 {bz} 元（未来盈利不作预测）"
            cap_txt = f"资产参考底约 {fl.get('floorCap'):.0f} 亿元" if fl.get("floorCap") else "资产参考底"
            low_cap = round(fl.get("floorCap") or bz * sh, 2)
            note_lv = "资产底参考买价（未来盈利不作预测，非高确定性买点）"
            bl_text = f"资产底参考买价 ≤ {bz} 元"
            watch_txt = "未来盈利暂不预测，按资产底参考"
            z_concl0 = "现价跌至资产参考底以下才具清算折扣保护，非高确定性买点"
        elif bz_type == "crisis_floor":
            fr_text = f"危机底参考价 {bz} 元（无正资产底，未来盈利不作预测）"
            cap_txt = "无正资产底，按危机情形 0.1PB 上限口径"
            low_cap = round(bz * sh, 2)
            note_lv = "危机底参考价（无正资产底，0.1PB 上限口径，非买点）"
            bl_text = f"危机底参考 ≤ {bz} 元"
            watch_txt = "无正资产底，仅危机情形极端参考"
            z_concl0 = "危机情形极限参考区（0.1PB 上限），非高确定性买点"
        else:
            fr_text = f"资不抵债：无正资产底，参考占位 {bz} 元"
            cap_txt = "资不抵债，无正净资产"
            low_cap = round(bz * sh, 2)
            note_lv = "无正资产底（资不抵债），0.01 元仅占位"
            bl_text = f"无正资产底：{bz} 元仅占位"
            watch_txt = "资不抵债，仅占位防除零"
            z_concl0 = "无正资产底，仅占位不参与"
        data["midPoint"] = bz
        data["fairRange"] = {"low": bz, "high": hi, "lowCap": low_cap, "highCap": round(hi * sh, 2),
                             "text": fr_text, "capText": cap_txt}
        data["levels"] = {"fairLow": bz, "fairHigh": hi, "buyZone": bz, "watchLine": bz,
                          "midPoint": bz, "actionable": False, "safetyDiscount": 0.7,
                          "buyZoneType": bz_type, "note": note_lv}
        data["buyLine"] = {"zone": bz, "watch": bz, "text": bl_text, "watchText": watch_txt, "actionable": False}
        data["zones"] = [
            {"label": "击球区", "tone": "green", "min": 0, "max": bz, "conclusion": z_concl0,
             "weighing": "需先核实资产质量与减值风险"},
            {"label": "偏低区", "tone": "blue", "min": bz, "max": hi,
             "conclusion": "参考区间，按资产质量与现金流跟踪", "weighing": "未来盈利暂不预测"},
            {"label": "偏贵区", "tone": "amber", "min": hi, "max": z2,
             "conclusion": "高于参考底区间，须以防减值与经营恢复验证", "weighing": "谨防资产减值继续侵蚀净资产"},
            {"label": "极端定价", "tone": "red", "min": z2, "max": 9999,
             "conclusion": "若继续上行将由预期与流动性驱动，缺乏资产底支撑", "weighing": "高波动阶段严控下行风险"},
        ]
        data["actionableBuy"] = False

def compute_valuation_status(data: dict, classification: dict | None = None,
                             raw_data: dict | None = None) -> dict:
    """估值可信度状态（2026-12-28 阶段1，对应作者“看不清不碰/全部靠猜”的工程化）。

    - insufficient_anchor：无可靠锚（归母净资产≤0）→ 区间不可用，仅观察
    - reference_only：有锚但不可靠（利润锚失效；高负债 C2 且 ROE(TTM)<25%（作者口径不碰）；
      成长终局依赖型 C7 且 PE(TTM)>80 或自由现金流为负）→ 区间仅参考
    - reliable：其他
    """
    cls = (classification or {}).get("company_class") or ""
    snap = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
    mi = data.get("marketImplied") if isinstance(data.get("marketImplied"), dict) else {}

    def num(v):
        return v if isinstance(v, (int, float)) and v == v else None

    eps, pe, np_ttm = num(snap.get("epsTTM")), num(snap.get("peTTM")), num(snap.get("netProfitTTM"))
    eq = num(snap.get("equityParent"))
    if eq is None:
        bps, shares = num(snap.get("bps")), num(data.get("shares"))
        if bps is not None and shares is not None:
            eq = bps * shares
    rev = num(mi.get("ttmRevenue"))
    reasons_broken = list((classification or {}).get("profit_anchor_reasons") or [])
    broken = bool((classification or {}).get("profit_anchor_broken"))
    if not broken:
        if np_ttm is not None and np_ttm <= 0:
            broken = True; reasons_broken.append("TTM归母净利≤0")
        elif eps is not None and 0 < eps < 0.02:
            broken = True; reasons_broken.append("EPS(TTM)<0.02元")
        elif pe is not None and pe > 200 and np_ttm is not None and 0 < np_ttm < 1.0:
            broken = True; reasons_broken.append("PE>200 且净利<1亿")
        elif np_ttm and rev and 0 < np_ttm / rev < 0.01:
            broken = True; reasons_broken.append("TTM净利率<1%")
    level = "reliable"
    reasons: list[str] = []

    def _lower(lv: str):
        nonlocal level
        rank = {"reliable": 0, "reference_only": 1, "insufficient_anchor": 2}
        if rank[lv] > rank[level]:
            level = lv

    if data.get("valuationMode") == "terminal_growth":
        _lower("reference_only")
        reasons.append("赛道成长型微利/终局依赖（寒武纪式终局反推，靠猜）：区间为概率情景，仅参考")
    if broken:
        _lower("reference_only")
        reasons.append("利润锚失效（" + "；".join(reasons_broken) + "）：估值按资产/收入锚，仅参考")
    if eq is not None and eq <= 0:
        _lower("insufficient_anchor")
        reasons.append("归母净资产≤0：缺乏资产锚，区间不可用（仅观察）")
    roe = None
    if np_ttm is not None and eq is not None and eq > 0:
        roe = np_ttm / eq * 100
    if cls == "C2_high_debt" and roe is not None and roe < 25:
        _lower("reference_only")
        reasons.append(f"高负债（C2）且 ROE(TTM) {roe:.1f}% < 25%（作者口径：原则上不碰），仅参考")
    if cls in ("C7_growth_endgame", "C3_capacity_driven"):
        fcf = None
        if isinstance(raw_data, dict):
            cf = (raw_data.get("finance") or {}).get("cashflow") or []
            if cf and isinstance(cf[0], dict):
                fcf = cf[0].get("fcf")
        if (pe is not None and pe > 80) or (isinstance(fcf, (int, float)) and fcf < 0):
            _lower("reference_only")
            reasons.append("成长/产能终局依赖（PE(TTM)>80 或自由现金流为负）：区间为情景推演（靠猜），仅参考")
    return {"level": level, "reasons": reasons}


def apply_peer_fields(data: dict, peer_data: list[dict], raw_data: dict) -> list:
    """用底座实取行情确定性对齐 peers.names/pe/pb，避免 LLM 漏列同业或改写数值。

    只覆盖结构化数组（names/pe/pb），保留模型写的 note/bullets 分析。
    当底座有效样本不足（本股+至少 2 家同业）时保持 LLM 原值。
    """
    notes = []
    try:
        p = data.get("peers")
        if not isinstance(p, dict):
            return notes
        q = (raw_data or {}).get("quote") or {}
        self_name = str((raw_data or {}).get("name") or data.get("name") or "").strip()
        names: list[str] = []
        pes: list[float] = []
        pbs: list[float] = []

        def _num(v):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            f = float(v)
            return f if f == f and abs(f) != float("inf") else None

        pe0, pb0 = _num(q.get("pe_ttm")), _num(q.get("pb"))
        if self_name and pe0 is not None and pb0 is not None:
            names.append(self_name)
            pes.append(round(pe0, 2))
            pbs.append(round(pb0, 2))
        for x in peer_data or []:
            if not isinstance(x, dict):
                continue
            nm = str(x.get("name") or "").strip()
            pe, pb = _num(x.get("pe_ttm")), _num(x.get("pb"))
            if nm and pe is not None and pb is not None and nm != self_name:
                names.append(nm)
                pes.append(round(pe, 2))
                pbs.append(round(pb, 2))
        if len(names) < 3:
            return notes
        old = (p.get("names"), p.get("pe"), p.get("pb"))
        if old != (names, pes, pbs):
            p["names"], p["pe"], p["pb"] = names, pes, pbs
            notes.append(f"peers 实取对齐: {len(names)} 家（本股+{len(names)-1}同业）")
        # 2027-01-01：同业 PE/PB 中位数写成数值字段（单一口径 compute_peer_medians），LLM 文本里的中位数不再作数据源
        try:
            from .data_profile import compute_peer_medians
            pm = compute_peer_medians(peer_data or [], exclude_name=self_name)
            if pm.get("pe") is not None:
                p["peMedian"] = pm["pe"]
                p["pbMedian"] = pm.get("pb")
                p["peerCount"] = pm.get("n")
        except Exception as _pme:  # noqa: BLE001
            logger.debug(f"同业中位数计算失败: {_pme}")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"同业字段对齐异常: {e}")
    return notes


class ValuationEngine:
    """单股估值引擎"""

    def __init__(self, config: AppConfig):
        self.config = config

        self.fetcher = DataFetcher(timeout=config.data.timeout)
        self.llm = LLMClient(config.llm)
        self.validator = Validator()  # 分类专属校验在 value_single 内按股重建
        self.output = OutputManager(
            config.resolve_output_dir(),
            config.resolve_assets_dir()
        )
        self.system_prompt = build_full_system_prompt()

    def _driver_mode(self) -> bool:
        return getattr(getattr(self.config, "pipeline", None), "mode", "legacy") in ("driver_tree", "feature_first", "v4")

    def _value_driver_tree(self, code: str, auto_fix: bool = True, prep: dict | None = None, stage4_only: bool = False):
        from .driver_pipeline import run_driver_pipeline
        _use_prep = bool(prep and prep.get("raw_data"))
        peer_data = (prep.get("peer_data") or []) if _use_prep else []
        peers_context = (prep.get("peers_context") or "") if _use_prep else ""
        if _use_prep:
            raw_data = prep["raw_data"]
            data_context = prep.get("data_context") or self.fetcher.format_data_context(raw_data)
        else:
            try:
                raw_data = self.fetcher.fetch_all(code)
            except Exception as e:  # noqa: BLE001
                msg = f"数据获取失败: {type(e).__name__}"
                logger.error(f"[{code}] {msg}")
                return False, {}, [msg]
            data_context = self.fetcher.format_data_context(raw_data)
            try:
                peer_codes = self.fetcher.get_peer_codes(
                    code, industry_hint=(raw_data.get("profile") or {}).get("industry", ""),
                    market_cap=(raw_data.get("quote") or {}).get("market_cap"))
                peer_codes = [c for c in (peer_codes or []) if normalize_code(c) != code][:5]
                if peer_codes:
                    peer_data = self.fetcher.fetch_peers(peer_codes)
                    if peer_data:
                        peers_context = self.fetcher.format_peers_context(peer_data, code=code)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{code}] 同业获取失败: {type(e).__name__}")
        try:
            core_errors = self.fetcher.validate_core_data(raw_data)
        except Exception:  # noqa: BLE001
            core_errors = []
        if core_errors:
            return False, {}, ["核心数据不完整: " + "; ".join(core_errors)]
        raw_data["peer_data"] = peer_data  # 传递完整同业财务指标供第四节逐家对比与 peers 数组对齐
        return run_driver_pipeline(self, code, raw_data, data_context, peer_data, peers_context,
                                   auto_fix=auto_fix, prep=prep, stage4_only=stage4_only)

    def _prevalidate_fix(self, data: dict, code: str, preserve_caps: bool = False) -> list:
        """写盘前的确定性校正（不改分析结论，只修算术自洽）。

        2026-11-07 新增：把「LLM 必须自己算对」的结构约束改为程序保证——
          1. scenarios.main 的 total 行 = 各分部之和（原规则要 LLM 心算 ±10%，
             gpt-6-luna 频繁算错并触发无意义修复轮）；
          2. scenarios.bearCap/baseCap/bullCap 与 total 行对齐（同一数据两套值）。
        返回修改说明列表（空=无修改）。
        """
        notes = []
        try:
            # 2026-11-07 追加：levels 单调链预校正（最高频返工源，实测占比 >40%）。
            # 报错形态总是「buyZone 略低于 fairLow」这类 0.1~0.2 元的轻微越界，
            # 但每触发一次就要 LLM 重生成整份 9000 字报告（~90s），3 轮即 4.5 分钟，
            # 且最终仍由确定性矫正兜底——纯浪费。这里提前按单调链夹逼修正，
            # 语义保持（buyZone 不得低于 fairLow，midPoint 不得低于 watchLine）。
            lv0 = data.get("levels")
            if isinstance(lv0, dict) and lv0.get("actionable") is not False:
                try:
                    lo0 = float(lv0.get("fairLow") or 0)
                    hi0 = float(lv0.get("fairHigh") or 0)
                    bz0 = float(lv0.get("buyZone") or 0)
                    wl0 = float(lv0.get("watchLine") or 0)
                    mp0 = float(lv0.get("midPoint") or 0)
                    if lo0 > 0 and hi0 > lo0:
                        _allow_below = bool(data.get("_driver_tree_mode")
                                            or (isinstance(data.get("valuationRecipe"), dict) and data["valuationRecipe"].get("mode") == "driver_tree"))
                        nb = min(max(bz0, 0.01 if _allow_below else lo0), hi0)
                        nw = min(max(wl0, nb), hi0)
                        nm = min(max(mp0, wl0 if _allow_below else nw), hi0)
                        if _allow_below and wl0 < nb:
                            nw = nb
                        if (abs(nb - bz0) > 1e-9 or abs(nw - wl0) > 1e-9
                                or abs(nm - mp0) > 1e-9):
                            lv0["buyZone"], lv0["watchLine"], lv0["midPoint"] = nb, nw, nm
                            data["midPoint"] = nm
                            bl0 = data.get("buyLine")
                            if isinstance(bl0, dict):
                                bl0["zone"], bl0["watch"] = nb, nw
                                bl0["text"] = "≤ " + str(nb) + " 元"
                            zones0 = data.get("zones")
                            if isinstance(zones0, list) and len(zones0) == 4:
                                for z, (mn, mx) in zip(zones0,
                                                       [(0, nb), (nb, nw), (nw, hi0), (hi0, 9999)]):
                                    if isinstance(z, dict):
                                        z["min"], z["max"] = mn, mx
                            notes.append("levels 单调链夹逼 buyZone " + str(bz0) + "->" + str(nb)
                                         + " / watch " + str(wl0) + "->" + str(nw)
                                         + " / mid " + str(mp0) + "->" + str(nm))
                except (TypeError, ValueError):
                    pass

            sc = data.get("scenarios")
            if not isinstance(sc, dict):
                return notes
            rows = sc.get("main")
            if not isinstance(rows, list):
                return notes
            total_row = None
            segs = []
            for r in rows:
                if not isinstance(r, dict):
                    continue
                if r.get("total") is True:
                    total_row = r
                else:
                    segs.append(r)
            if total_row is None or not segs:
                return notes
            for key in ("bear", "base", "bull"):
                vals = [r.get(key) for r in segs if isinstance(r.get(key), (int, float))]
                if not vals:
                    continue
                ssum = round(sum(vals), 2)
                cur = total_row.get(key)
                if not isinstance(cur, (int, float)) or abs(ssum - cur) > max(abs(ssum) * 0.02, 0.5):
                    total_row[key] = ssum
                    notes.append("total." + key + " " + str(cur) + "->" + str(ssum) + "(=分部之和)")
            for cap_key, row_key in (("bearCap", "bear"), ("baseCap", "base"), ("bullCap", "bull")):
                if preserve_caps:
                    # Recipe/锚 caps 是唯一权威；preserve_caps 时不得用 total 行反推覆盖 caps
                    continue
                tv = total_row.get(row_key)
                if isinstance(tv, (int, float)):
                    cv = sc.get(cap_key)
                    if not isinstance(cv, (int, float)) or abs(cv - tv) > 0.01:
                        sc[cap_key] = tv
                        notes.append(cap_key + " " + str(cv) + "->" + str(tv) + "(对齐 total)")

            # 2026-11-07 追加：用 fairRange.lowCap/highCap 作市值权威锚。
            # 实测 000936/000952：LLM 的分部与 caps 同源出错（480 亿 vs 应 31 亿），
            # 但 fairRange.lowCap/highCap 往往是对的（它由模型从股价×股本反推）。
            # 若 caps 与 lowCap/highCap 差 >3 倍，判定市值量级错误 → 整表按比例缩放。
            fr_anchor0 = None if preserve_caps else data.get("fairRange")
            if isinstance(fr_anchor0, dict):
                a_lo, a_hi = fr_anchor0.get("lowCap"), fr_anchor0.get("highCap")
                cur_lo, cur_hi = sc.get("bearCap"), sc.get("bullCap")
                if (isinstance(a_lo, (int, float)) and a_lo > 0
                        and isinstance(cur_lo, (int, float)) and cur_lo > 0):
                    r_lo = cur_lo / a_lo
                    if r_lo > 3 or r_lo < 1 / 3:
                        scale0 = a_lo / cur_lo
                        for r0 in [total_row] + segs:
                            for k0 in ("bear", "base", "bull"):
                                v0 = r0.get(k0)
                                if isinstance(v0, (int, float)) and v0 != 0:
                                    r0[k0] = round(v0 * scale0, 2)
                        for ck0 in ("bearCap", "baseCap", "bullCap"):
                            v0 = sc.get(ck0)
                            if isinstance(v0, (int, float)):
                                sc[ck0] = round(v0 * scale0, 2)
                        notes.append("caps 按 lowCap 缩放 x" + ("%.4f" % scale0)
                                     + "(bearCap " + str(cur_lo) + "->" + str(sc.get("bearCap")) + ")")
                        # 对齐到锚点（消除四舍五入残差）
                        if isinstance(a_hi, (int, float)) and a_hi > 0:
                            sc["bearCap"], sc["bullCap"] = a_lo, a_hi
                            mid_cap = round((a_lo + a_hi) / 2, 1)
                            sc["baseCap"] = mid_cap
                            # total 行同步（保持 = 分部之和的同时贴近锚点）
                            for k0, target in (("bear", a_lo), ("base", mid_cap), ("bull", a_hi)):
                                vals0 = [r0.get(k0) for r0 in segs if isinstance(r0.get(k0), (int, float))]
                                if vals0:
                                    need0 = target / sum(vals0) if sum(vals0) else 1
                                    for r0 in segs:
                                        v0 = r0.get(k0)
                                        if isinstance(v0, (int, float)) and v0 != 0:
                                            r0[k0] = round(v0 * need0, 2)
                                    total_row[k0] = round(sum(r0.get(k0, 0) for r0 in segs
                                                              if isinstance(r0.get(k0), (int, float))), 2)
                            notes.append("caps 锚定 lowCap/highCap 并对齐分部")

            # 2026-11-07 单位一致性校验（000881 事故）：LLM 偶发把整个 scenarios.main
            # 按「千万元」而非「亿元」出数（分部 3000 而 fairRange.lowCap 只有 37.8）。
            # 用 fairRange.lowCap/highCap 做锚（这两值来自模型自己的股价区间换算，
            # 与 snapshot 现价同量级，可信度最高）；若 total 与它们差 >10 倍，判定
            # 单位错误，整表按比例缩放后重算。
            fr_anchor = {} if preserve_caps else (data.get("fairRange") if isinstance(data.get("fairRange"), dict) else {})
            cap_lo, cap_hi = fr_anchor.get("lowCap"), fr_anchor.get("highCap")
            t_bear = total_row.get("bear")
            if (isinstance(cap_lo, (int, float)) and cap_lo > 0
                    and isinstance(t_bear, (int, float)) and t_bear > 0):
                ratio = t_bear / cap_lo
                if ratio > 10 or ratio < 0.1:
                    scale = cap_lo / t_bear
                    scaled = []
                    for r in [total_row] + segs:
                        for k in ("bear", "base", "bull"):
                            v = r.get(k)
                            if isinstance(v, (int, float)) and v != 0:
                                r[k] = round(v * scale, 2)
                        scaled.append(r)
                    notes.append("scenarios 整体缩放 x" + ("%.4f" % scale)
                                 + "(单位不一致：total.bear=" + str(t_bear)
                                 + " vs fairRange.lowCap=" + str(cap_lo) + ")")
                    # 缩放后按 cap_hi/cap_lo 微调，使 bull 与 highCap 对齐
                    if isinstance(cap_hi, (int, float)) and cap_hi > 0:
                        ssum_bull = round(sum(r.get("bull", 0) for r in segs
                                              if isinstance(r.get("bull"), (int, float))), 2)
                        if ssum_bull > 0 and abs(ssum_bull - cap_hi) / cap_hi > 0.15:
                            f2 = cap_hi / ssum_bull
                            for r in [total_row] + segs:
                                v = r.get("bull")
                                if isinstance(v, (int, float)) and v != 0:
                                    r["bull"] = round(v * f2, 2)
                            notes.append("bull 再对齐 highCap x%.4f" % f2)
                    # 重算 total = 分部之和，caps 跟随
                    for k in ("bear", "base", "bull"):
                        vals = [r.get(k) for r in segs if isinstance(r.get(k), (int, float))]
                        if vals:
                            total_row[k] = round(sum(vals), 2)
                            sc[k + "Cap"] = total_row[k]

            # 2026-11-07 追加：fairRange（股价）与 cap/总股本 换算自洽。
            # 同样是「让 LLM 做算术」的返工源：模型给的股价区间常与自己给的
            # 情景市值对不上（实测 000881：low=4.02 元 vs 28亿/9.45亿股=3元）。
            # 股本与市值都是确定的，直接由程序重算股价区间，并联动 levels/zones。
            shares = data.get("shares")
            fr = data.get("fairRange")
            bear, bull = sc.get("bearCap"), sc.get("bullCap")
            if (isinstance(shares, (int, float)) and shares > 0
                    and isinstance(fr, dict)
                    and isinstance(bear, (int, float)) and isinstance(bull, (int, float))
                    and bear > 0 and bull > 0):
                new_low = round(bear / shares, 2)
                new_high = round(bull / shares, 2)
                old_low, old_high = fr.get("low"), fr.get("high")
                # 2026-11-07 安全护栏（血泪教训）：必须先验证「cap/股本」算出的股价
                # 落在合理量级，才允许覆盖。实测 000881 曾把 4.0~9.5 元覆盖成
                # 317~1047 元 —— 原因是该股 LLM 给的 shares 单位不是「亿股」而是
                # 「股」（或市值单位不是亿元），除出来放大 100 倍。宁可保留 LLM 的
                # 数字交给校验器报错（会触发修复轮），也绝不能写入量级错误的数据。
                plausible = False
                # 分支 A：LLM 压根没给（None/0）→ 程序的 cap/股本 就是唯一正确答案，
                # 直接采用。原实现把这种情况也判为「量级不符」放弃，导致 000581/
                # 002690/301031 白白浪费修复轮（2026-11-08 夜间统计 15 次拦截中
                # 有 3 次是这类误判）。
                if not isinstance(old_low, (int, float)) or old_low <= 0 \
                        or not isinstance(old_high, (int, float)) or old_high <= 0:
                    plausible = True
                elif 0.2 <= new_low / old_low <= 5.0 and 0.2 <= new_high / old_high <= 5.0:
                    plausible = True
                elif (1.0 / 15) <= (new_low / old_low) <= 15 or (1.0 / 15) <= (new_high / old_high) <= 15:
                    # 分支 B：量级差在 15 倍以内（常见 10 倍，LLM 把「元」当「角」或
                    # 股本按百万股算）——这是可判定的单位漂移，按最接近的 10 的幂
                    # 归一后采用，而不是放弃（放弃要浪费 1~3 轮修复，每轮 ~90s）。
                    for pow10 in (10, 100):
                        lo_r = (new_low / pow10) / old_low if old_low else 0
                        hi_r = (new_high / pow10) / old_high if old_high else 0
                        if 0.5 <= lo_r <= 2.0 and 0.5 <= hi_r <= 2.0:
                            new_low = round(new_low / pow10, 2)
                            new_high = round(new_high / pow10, 2)
                            plausible = True
                            notes.append("fairRange 按 1/" + str(pow10) + " 归一（检测到单位漂移）")
                            break
                if not plausible:
                    logger.warning(
                        f"[{code}] 预校正跳过 fairRange 重算：cap/股本="
                        f"{new_low}~{new_high} 与 LLM 给的 {old_low}~{old_high} 量级不符"
                        f"（疑似 shares/cap 单位不一致），保留原值交校验器判断")
                drift = False
                for old_v, new_v in ((old_low, new_low), (old_high, new_high)):
                    if not isinstance(old_v, (int, float)) or old_v <= 0:
                        drift = True
                    elif abs(old_v - new_v) / old_v > 0.05:
                        drift = True
                if plausible:
                    # caps 是市值口径权威锚；fairRange 的 lowCap/highCap/capText 必须同步，
                    # 避免出现 low=0.36 元但 lowCap 仍写着旧值 16.16 亿的口径分裂。
                    new_lowcap, new_highcap = round(bear, 2), round(bull, 2)
                    if (fr.get("lowCap") != new_lowcap or fr.get("highCap") != new_highcap):
                        fr["lowCap"], fr["highCap"] = new_lowcap, new_highcap
                        fr["capText"] = f"对应市值 {new_lowcap} ~ {new_highcap} 亿元"
                        notes.append(f"fairRange caps 对齐 {new_lowcap}~{new_highcap}")
                    elif not str(fr.get("capText") or "").strip():
                        fr["capText"] = f"对应市值 {new_lowcap} ~ {new_highcap} 亿元"
                if plausible and (fr.get("low") != new_low or fr.get("high") != new_high):
                    # 2026-12-28 全量体检：端点一律以 caps/股本 为准。原实现只在偏差>5% 时
                    # 才改 low/high，留下 10 只 2~5% 的 high≠highCap/股本 漂移（中粮科技/中国中车等）。
                    fr["low"], fr["high"] = new_low, new_high
                    fr["text"] = str(new_low) + " ~ " + str(new_high) + " 元"
                    notes.append("fairRange 端点对齐 " + str(old_low) + "~" + str(old_high)
                                 + " -> " + str(new_low) + "~" + str(new_high) + "(=cap/股本)")
                if drift and plausible:
                    # 原区间偏差>5%：重排 levels/zones（随后 apply_author_buy_levels 按作者买点再对齐）
                    lv = data.get("levels")
                    if isinstance(lv, dict) and lv.get("actionable") is not False:
                        span = new_high - new_low
                        lv["fairLow"], lv["fairHigh"] = new_low, new_high
                        buy_z = round(new_low + span * 0.30, 2)
                        watch = round(new_low + span * 0.55, 2)
                        mid = round(new_low + span * 0.60, 2)
                        lv["buyZone"], lv["watchLine"], lv["midPoint"] = buy_z, watch, mid
                        data["midPoint"] = mid
                        bl = data.get("buyLine")
                        if isinstance(bl, dict):
                            bl["zone"], bl["watch"] = buy_z, watch
                            bl["text"] = "≤ " + str(buy_z) + " 元"
                        zones = data.get("zones")
                        if isinstance(zones, list) and len(zones) == 4:
                            bounds = [(0, buy_z), (buy_z, watch), (watch, new_high), (new_high, 9999)]
                            for z, (mn, mx) in zip(zones, bounds):
                                if isinstance(z, dict):
                                    z["min"], z["max"] = mn, mx
                        notes.append("levels/zones 已按新区间重排")
        except Exception as e:
            logger.debug(f"[{code}] 预校正异常（跳过）: {e}")
        return notes

    def value_single(self, code: str, auto_fix: bool = True, prep: dict | None = None,
                     cache_bust: bool = False, stage4_only: bool = False) -> tuple[bool, dict, list[str]]:
        """对单只股票执行完整估值

        流程:
        1. 获取底座数据（行情/财务/分红/研报）
        2. 网络搜索补充信息（年报分部/同业/事件）
        3. 获取同业可比公司行情
        4. LLM 深度估值分析 → JSON
        5. 四重校验
        6. 写入文件

        Returns:
            (success, data_dict, error_list)
        """
        code = normalize_code(code)
        if self._driver_mode():
            return self._value_driver_tree(code, auto_fix=auto_fix, prep=prep, stage4_only=stage4_only)
        errors = []
        _search_ctx = ""
        _evidence_bundle = None
        _evidence_context = ""
        profile = None
        _recipe = None

        # 2026-11-09 优化：本轮重试时复用底座数据，跳过 Step 1~3。
        # 实测 LLM 网关抖动导致的重试若从 Step 1 重跑，每只要多花 20-60s
        # 重新拉行情/深度数据/同业（603858 曾因此单只耗时 63 分钟）。
        _use_prep = bool(prep and prep.get("raw_data"))
        if _use_prep:
            raw_data = prep["raw_data"]
            data_context = prep.get("data_context", "")
            web_context = prep.get("web_context", "")
            peers_context = prep.get("peers_context", "")
            peer_data = prep.get("peer_data") or []
            name = prep.get("name", "")
            logger.info(f"[{code}] 复用底座缓存（跳过 Step 1~3），直接重跑 LLM")
        else:
            # Step 1: 获取底座数据
            logger.info(f"[{code}] Step 1: 获取底座数据...")
            try:
                raw_data = self.fetcher.fetch_all(code)
            except Exception as e:
                msg = f"数据获取失败: {e}"
                logger.error(f"[{code}] {msg}")
                return False, {}, [msg]

            data_context = self.fetcher.format_data_context(raw_data)
            web_context = ""
            name = raw_data.get("name", "")

            # Step 2: 同业可比公司（F9 前瞻 + 行情）
            peers_context = ""
            peer_data = []
            try:
                peer_codes = self.fetcher.get_peer_codes(
                    code, industry_hint=(raw_data.get("profile") or {}).get("industry", ""),
                    market_cap=(raw_data.get("quote") or {}).get("market_cap"))
                if peer_codes:
                    peer_codes = [c for c in peer_codes if normalize_code(c) != code]
                    logger.info(f"[{code}] Step 2: 获取 {len(peer_codes)} 家同业行情...")
                    peer_data = self.fetcher.fetch_peers(peer_codes)
                    if peer_data:
                        peers_context = self.fetcher.format_peers_context(peer_data, code=code)
                        logger.info(f"[{code}] 获取到 {len(peer_data)} 家同业数据")
            except Exception as e:
                logger.warning(f"[{code}] 同业行情获取失败: {e}")

        # 核心数据完整性门禁：行情/财务/行业缺失时不浪费 LLM 调用，
        # 直接返回失败进入重试队列（长期运行下防止数据源故障产出低质量结果）。
        try:
            core_errors = self.fetcher.validate_core_data(raw_data)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 核心数据校验异常: {e}")
            core_errors = []
        if core_errors:
            msg = "核心数据不完整: " + "; ".join(core_errors)
            logger.error(f"[{code}] {msg}")
            if prep is not None:
                prep.update({
                    "raw_data": raw_data,
                    "data_context": data_context,
                    "web_context": web_context,
                    "search_context": _search_ctx,
                    "evidence_context": _evidence_context,
                    "peers_context": peers_context,
                    "peer_data": peer_data,
                    "name": name,
                })
            return False, {}, [msg]

        # 2026-12-29 重构：底座画像（一次计算事实/派生指标/缺口，供路由/搜索/Recipe/校验共用）
        try:
            from .data_profile import build_profile
            profile = build_profile(raw_data, peer_data=peer_data)
            logger.info(f"[{code}] 底座画像: gaps={profile.gaps or '无'}；playbook候选见路由")
        except Exception as _pe:  # noqa: BLE001
            logger.debug(f"[{code}] 底座画像构建失败（降级旧流程）: {_pe}")
            profile = None

        # Step 4: LLM 深度估值分析
        logger.info(f"[{code}] Step 4: LLM 深度估值分析...")

        # 方法路由：公司分类 + 硬规则指令 + few-shot（作者公开语料方法论，可配置关闭）
        method_directives = ""
        company_class = ""
        classification: dict = {}
        if getattr(self.config, "method_routing", None) and self.config.method_routing.enabled:
            try:
                from .method_routing import route, build_directives
                classification, method_directives = route(raw_data)
                logger.info(f"[{code}] 方法路由(规则): {classification['class_name']}"
                            f"（{classification['evidence'][:40]}）")
                # 2026-12-28 阶段2：LLM 定性路由（行业+同花顺看点+数据底座+规则候选），护栏不符/失败回退规则结果
                if getattr(self.config.method_routing, "llm_route", True):
                    try:
                        from . import llm_router as _lr
                        _rllm = getattr(self, "_router_llm_client", None)
                        if _rllm is None:
                            import dataclasses as _dc
                            from .llm_client import LLMClient as _LLMClient
                            try:
                                _rcfg = _dc.replace(
                                    self.config.llm, reasoning_effort="low", max_tokens=1500,
                                    timeout=min(90, int(self.config.llm.timeout or 90)))
                            except Exception:  # noqa: BLE001
                                _rcfg = self.config.llm
                            _rllm = _LLMClient(_rcfg)
                            self._router_llm_client = _rllm
                        _llm_cls = _lr.route_by_llm(_rllm, raw_data, classification, profile=profile)
                        if _llm_cls:
                            if (_llm_cls.get("company_class") != classification.get("company_class")
                                    or _llm_cls.get("terminal_growth") != classification.get("terminal_growth")):
                                logger.info(f"[{code}] LLM路由改判: {classification.get('company_class')} → "
                                            f"{_llm_cls.get('company_class')}"
                                            f"{'(终局反推)' if _llm_cls.get('terminal_growth') else ''}"
                                            f"（{_llm_cls.get('evidence', '')[:60]}）")
                            classification = _llm_cls
                            method_directives = build_directives(classification)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"[{code}] LLM 路由失败（回退规则分类）: {e}")
                company_class = classification["company_class"]
                try:
                    from .playbooks import select_playbook
                    if not classification.get("playbook"):
                        classification["playbook"] = select_playbook(profile, classification)
                    logger.info(f"[{code}] Playbook: {classification.get('playbook')}（{classification.get('class_name')}）")
                except Exception as _pbe:  # noqa: BLE001
                    logger.debug(f"[{code}] Playbook 选择失败: {_pbe}")
            except Exception as e:
                logger.warning(f"[{code}] 方法路由失败（退回通用框架）: {e}")

        # 联网搜索补充（2026-12-29）：search_supplement 开启时对所有个股生效（不再仅终局股）；
        # 显式 catalyst_notes 优先（有则不再搜索，省额度）；结果注入 web_context（非终局）或
        # 作为终局反推·利润量级情景法的催化输入（终局）。
        if getattr(self.config, "search_supplement", False):
            if not _catalyst_notes_for(self.config, code):
                _cached_search = str(prep.get("search_context") or "").strip() if _use_prep else ""
                if _cached_search:
                    _search_ctx = _cached_search
                    _evidence_context = str(prep.get("evidence_context") or "")
                else:
                    try:
                        from .evidence import collect_evidence, render_evidence_context
                        _playbook_id = (classification or {}).get("playbook")
                        _evidence_bundle = collect_evidence(
                            self.config, raw_data, classification=classification or None,
                            profile=profile, playbook_id=_playbook_id)
                        _search_ctx = _evidence_bundle.cleaned_text or ""
                        _evidence_context = render_evidence_context(_evidence_bundle) if _search_ctx else ""
                        if _search_ctx:
                            logger.info(
                                f"[{code}] 联网搜索补充完成（{getattr(self.config, 'search_model', 'research')}；"
                                f"方案 {_evidence_bundle.plan.playbook_id}；"
                                f"问题 {len(_evidence_bundle.plan.questions)}；"
                                f"证据 {len(_evidence_bundle.items)}；未答 {len(_evidence_bundle.unanswered)}；"
                                f"{_evidence_bundle.elapsed_s}s；cached={_evidence_bundle.cached}；"
                                f"{len(_search_ctx)} 字符）")
                    except Exception as _se:  # noqa: BLE001
                        try:
                            from .redact import redact_text as _redact_text
                            _semsg = _redact_text(
                                str(_se),
                                extra_secrets=(self.config.llm.base_url, self.config.llm.api_key))[:240]
                        except Exception:  # noqa: BLE001
                            _semsg = "search supplement failed"
                        logger.warning(f"[{code}] 联网搜索补充失败（跳过，按无搜索继续）: {_semsg}")

        # 搜索证据回来后的有限升级：例 CYCLE_PROFIT/CYCLE_PB + 可验证量价 → CYCLE_UNIT
        if _evidence_bundle is not None and classification.get("playbook"):
            try:
                from .playbooks import reselect_after_evidence
                _new_pb = reselect_after_evidence(profile, classification.get("playbook"), _evidence_bundle)
                if _new_pb and _new_pb != classification.get("playbook"):
                    logger.info(f"[{code}] 证据后 Playbook 升级: {classification.get('playbook')} → {_new_pb}")
                    classification["playbook"] = _new_pb
            except Exception as _rse:  # noqa: BLE001
                logger.debug(f"[{code}] 证据后 Playbook 重选失败: {_rse}")

        # C1 周期价格型：程序化 PB 锚（历史估值分位 + 10年利润中枢），减少 LLM 情景漂移
        # 2027-01-01：旧锚只在 Recipe 构建失败时才写指令/写 caps（Recipe caps 是唯一权威，
        # 双写会覆盖 Recipe 口径或破坏 insufficient 占位结构）
        cycle_anchors = {}
        if company_class == "C1_cycle_price":
            try:
                from .anchors import compute_cycle_pb_anchors
                cycle_anchors = compute_cycle_pb_anchors(raw_data)
                if cycle_anchors:
                    logger.info(f"[{code}] 程序化周期PB锚: PB {cycle_anchors['pb']['bear']}/"
                                f"{cycle_anchors['pb']['base']}/{cycle_anchors['pb']['bull']} "
                                f"(周期位置 {cycle_anchors['cycle_position']})")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[{code}] 周期PB锚计算失败: {e}")

        # C7 成长/终局：分两条——
        #   普通成长：程序化 PE 成长情景锚（TTM 利润 + 封顶收入增速）；
        #   资本密集型（R7_6：晶圆制造/半导体/面板/重资产，capex/营收≥25% 或 固定+在建/总资产≥35%）：
        #   PE 在高投入期失真（中芯 PE 110、FCF<0），改用 PB 历史分位锚（P10/中位/P90），并要求交叉验证。
        growth_anchors = {}
        heavy_asset_anchors = {}
        if company_class == "C7_growth_endgame":
            try:
                if classification.get("terminal_growth"):
                    # 终局反推（寒武纪式，靠猜）：赛道成长型微利，不按 PB 清算、不设成长锚 PE 上限
                    from .anchors import format_terminal_growth_directive
                    _catalyst_note = _catalyst_notes_for(self.config, code)
                    _catalyst = _catalyst_note or _search_ctx
                    if _catalyst and not _catalyst_note:
                        _catalyst = "【来源：联网检索补充（research 模型），非用户直接提供；引用须标“联网检索/非底座数据/靠猜”】\n" + _catalyst
                    method_directives = (method_directives or "") + format_terminal_growth_directive(raw_data, _catalyst)
                    if _catalyst:
                        _src = "catalyst_notes" if _catalyst_note else "联网搜索补充"
                        logger.info(f"[{code}] 终局反推（寒武纪式）：已注入 {_src}（利润量级情景法）")
                    else:
                        logger.info(f"[{code}] 终局反推（寒武纪式）：不设 PE 上限，bull=空间×份额×净利率×PE 概率折回（靠猜）")
                elif classification.get("capital_intensive"):
                    from .anchors import compute_heavy_asset_pb_anchors
                    heavy_asset_anchors = compute_heavy_asset_pb_anchors(raw_data)
                    if heavy_asset_anchors:
                        logger.info(f"[{code}] 资本密集型重资产PB锚: PB {heavy_asset_anchors['pb']['bear']}/"
                                    f"{heavy_asset_anchors['pb']['base']}/{heavy_asset_anchors['pb']['bull']} "
                                    f"caps {heavy_asset_anchors['bearCap']}/{heavy_asset_anchors['baseCap']}/{heavy_asset_anchors['bullCap']}")
                else:
                    from .anchors import compute_growth_anchors
                    growth_anchors = compute_growth_anchors(raw_data, peer_data=peer_data)
                    if growth_anchors:
                        logger.info(f"[{code}] 程序化成长锚: cap {growth_anchors['bearCap']}/"
                                    f"{growth_anchors['baseCap']}/{growth_anchors['bullCap']} "
                                    f"(收入增速封顶 {growth_anchors['revenue_growth_capped']}%)")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[{code}] 成长锚计算失败: {e}")

        # 动态加载分析方法论文档
        reference_supplement = load_reference_supplement(data_context)
        if reference_supplement:
            logger.info(f"[{code}] 已加载方法论补充指引 ({len(reference_supplement)} 字符)")

        # 2026-12-29 重构 Phase3：确定性 Recipe（作者案例方法 → 可复现 caps/公式步骤）
        try:
            from .recipes import build_recipe
            _pb_id = classification.get("playbook") or "GENERAL"
            _recipe = build_recipe(profile, _pb_id, raw_data=raw_data,
                                   evidence=_evidence_bundle, classification=classification or None)
            if _recipe:
                logger.info(f"[{code}] Recipe: {_recipe.playbook_id} status={_recipe.status} "
                            f"caps={( _recipe.scenario_caps or {}).get('bearCap')}/"
                            f"{( _recipe.scenario_caps or {}).get('baseCap')}/"
                            f"{( _recipe.scenario_caps or {}).get('bullCap')} "
                            f"lenses={[x.id for x in _recipe.lenses]}")
        except Exception as _re:  # noqa: BLE001
            logger.debug(f"[{code}] Recipe 构建失败（降级旧流程）: {_re}")
            _recipe = None
        if _recipe is None:
            # 旧流程兜底：Recipe 不可用时才把旧锚指令交给 LLM
            try:
                if cycle_anchors:
                    from .anchors import format_cycle_anchor_directive
                    method_directives = (method_directives or "") + format_cycle_anchor_directive(cycle_anchors)
                if heavy_asset_anchors:
                    from .anchors import format_heavy_asset_pb_directive
                    method_directives = (method_directives or "") + format_heavy_asset_pb_directive(heavy_asset_anchors)
                if growth_anchors:
                    from .anchors import format_growth_anchor_directive
                    method_directives = (method_directives or "") + format_growth_anchor_directive(growth_anchors)
            except Exception as _de:  # noqa: BLE001
                logger.debug(f"[{code}] 旧锚指令拼接失败: {_de}")

        # 非终局股：把联网搜索补充放进 web_context（终局股已由情景法指令携带，避免重复）
        _is_terminal = (company_class == "C7_growth_endgame" and bool(classification.get("terminal_growth")))
        if _search_ctx and not _is_terminal:
            _sname = getattr(self.config, "search_model", "research")
            web_context = _evidence_context or (
                f"【联网搜索补充（{_sname} 模型联网检索，公开信息，非底座数据）】\n"
                f"⚠️ 以下为联网检索线索：引用时须核对日期与出处，传闻/推测须标注“靠猜/公开事实代理”并写入 gaps。\n"
                f"⚠️ 若线索含经营量/单价/成本/产能/份额/TAM/分红/同业PE等数据，必须按作者案例公式构造“作者式数量关系表”"
                f"写入 scenarios.cross（逐项列数值+年份+来源+算式），缺失输入写入 gaps。\n"
                f"{_search_ctx}"
            )

        user_prompt = build_analysis_user_prompt(
            code, data_context, web_context, peers_context, reference_supplement,
            method_directives=method_directives, company_class=company_class,
            playbook_id=(classification.get("playbook") or ""), recipe=_recipe,
        )
        if cache_bust:
            # cg2api 有 60s 文本响应缓存；JSON 解析失败后的串行重试必须带唯一标识，
            # 否则相同 prompt 会立即命中缓存、原样返回坏响应（002845/002916 实测 0.4s 重试失败）。
            user_prompt += (
                f"\n\n[重新生成请求 ID: {uuid.uuid4().hex[:12]}；"
                "请重新独立生成完整、合法、可被 json.loads 直接解析的 JSON，不要截断。]"
            )

        # 2026-11-09 优化：修复轮 2→1。实测返工率仅 5.6%，且失败的多是算术类
        # （已由预校正+确定性矫正接管），第 2 轮 LLM 修复的边际收益很低却要
        # 多花 ~140s。改为 1 轮修复 → 不行就进确定性矫正兜底。
        max_attempts = 1 + (1 if auto_fix else 0)  # 初始 + 最多1次修复
        valuation_data = None

        for attempt in range(1, max_attempts + 1):
            try:
                if attempt > 1:
                    logger.info(f"[{code}] 估值修复第 {attempt - 1} 次...")
                    # 把上次错误加入提示词
                    fix_prompt = user_prompt + "\n\n## 上次校验错误（必须修正）\n" + "\n".join(f"- {e}" for e in errors)
                    valuation_data = self.llm.chat_json(self.system_prompt, fix_prompt)
                else:
                    valuation_data = self.llm.chat_json(self.system_prompt, user_prompt)
            except Exception as e:
                msg = f"LLM 分析失败: {e}"
                logger.error(f"[{code}] {msg}")
                errors.append(msg)
                # LLM 传输/解析失败不进入“估值修复”轮：修复轮只处理校验错误，
                # 否则一次超时会被重复放大成多轮（账号失效时曾空耗数小时）。
                break

            # 2026-11-07 流程优化：LLM 输出后立即做可确定性修复的算术校正
            # （分部加总 total、cap 对齐），再进校验。根因：要求 LLM 手算
            # 分部加总与 total 精确一致本质是要求模型做算术，必然出错；
            # 修复轮只是让它再算一遍，属纯返工。程序算准则一次通过。
            if valuation_data is not None:
                # 2027-01-01 身份字段程序保证：name/shares/market/symbol 以底座为准（LLM 抄错股本会让全部股价换算失真）
                try:
                    _q0 = (raw_data or {}).get("quote") or {}
                    _sh0 = _q0.get("total_shares")
                    if isinstance(_sh0, (int, float)) and _sh0 > 0:
                        valuation_data["shares"] = _sh0
                    if raw_data.get("name"):
                        valuation_data["name"] = raw_data["name"]
                    valuation_data["market"] = market_of(code)
                    valuation_data["symbol"] = valuation_data["market"] + code
                except Exception as _ie:  # noqa: BLE001
                    logger.debug(f"[{code}] 身份字段回填失败: {_ie}")
                if _recipe is not None and not _recipe.actionable_buy and not _recipe.scenario_caps:
                    try:
                        _ensure_insufficient_structure(valuation_data, raw_data, forensics=valuation_data.get("forensics") if isinstance(valuation_data.get("forensics"), dict) else None)
                    except Exception as _ise:  # noqa: BLE001
                        logger.debug(f"[{code}] 信息不足占位结构补全失败: {_ise}")
                if classification.get("terminal_growth"):
                    # 标记终局反推模式：validator 豁免成长锚 PE 上限与利润锚失效的 PB 下沿，状态固定 reference_only
                    valuation_data["valuationMode"] = "terminal_growth"
                if _recipe is not None:
                    # 状态单一源：LLM 自写的 valuationStatus/playbook/actionableBuy 一律以 Recipe 为准
                    valuation_data["valuationStatus"] = _recipe.status
                    valuation_data["actionableBuy"] = bool(_recipe.actionable_buy)
                    valuation_data["playbook"] = _recipe.playbook_id
                    lv_r = valuation_data.get("levels") if isinstance(valuation_data.get("levels"), dict) else None
                    if lv_r is not None and _recipe.actionable_buy and isinstance(lv_r.get("actionable"), bool):
                        lv_r.pop("actionable", None)
                if _recipe is None and (cycle_anchors or growth_anchors or heavy_asset_anchors):
                    # 旧锚写入：仅 Recipe 不可用时（Recipe caps 是唯一权威，避免双写/破坏占位结构）
                    if cycle_anchors:
                        try:
                            from .anchors import apply_cycle_pb_anchors
                            _anotes = apply_cycle_pb_anchors(valuation_data, cycle_anchors)
                            if _anotes:
                                logger.info(f"[{code}] 周期锚校准: {_anotes[0]}")
                        except Exception as e:  # noqa: BLE001
                            logger.debug(f"[{code}] 周期锚写入失败: {e}")
                    if growth_anchors:
                        try:
                            from .anchors import apply_growth_anchors
                            _gnotes = apply_growth_anchors(valuation_data, growth_anchors)
                            if _gnotes:
                                logger.info(f"[{code}] 成长锚校准: {_gnotes[0]}")
                        except Exception as e:  # noqa: BLE001
                            logger.debug(f"[{code}] 成长锚写入失败: {e}")
                    if heavy_asset_anchors:
                        try:
                            from .anchors import apply_cycle_pb_anchors
                            _hnotes = apply_cycle_pb_anchors(valuation_data, heavy_asset_anchors, label="重资产")
                            if _hnotes:
                                logger.info(f"[{code}] 重资产PB锚校准: {_hnotes[0]}")
                        except Exception as e:  # noqa: BLE001
                            logger.debug(f"[{code}] 重资产PB锚写入失败: {e}")
                _recipe_caps_applied = False
                if _recipe is not None and _recipe.scenario_caps:
                    try:
                        from .recipes import apply_caps_to_data
                        _rnotes = apply_caps_to_data(valuation_data, _recipe.scenario_caps, _recipe.buy_discount)
                        if _rnotes:
                            _recipe_caps_applied = True
                            logger.info(f"[{code}] Recipe caps 校准: {_rnotes[0]}")
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"[{code}] Recipe caps 写入失败: {e}")
                # 2026-12-31：GENERAL 盈利地板保护（仅抬升，不压低 LLM 更高区间）
                _pf_applied = False
                if _recipe is not None and isinstance((_recipe.kpis or {}).get("profit_floor_caps"), dict):
                    try:
                        _pf = _recipe.kpis["profit_floor_caps"]
                        _sc = valuation_data.get("scenarios") if isinstance(valuation_data.get("scenarios"), dict) else {}
                        _cur = {k: _sc.get(k) for k in ("bearCap", "baseCap", "bullCap")}
                        if all(isinstance(_cur.get(k), (int, float)) and _cur[k] > 0 for k in _cur):
                            _new = {k: max(float(_cur[k]), float(_pf[k])) for k in ("bearCap", "baseCap", "bullCap")}
                            if any(_new[k] > float(_cur[k]) * 1.01 for k in _new):
                                from .recipes import apply_caps_to_data
                                _an = apply_caps_to_data(valuation_data, {
                                    "bearCap": round(_new["bearCap"], 2),
                                    "baseCap": round(_new["baseCap"], 2),
                                    "bullCap": round(_new["bullCap"], 2),
                                    "anchor_note": "GENERAL 盈利地板保护：≥8/12/16×TTM归母净利",
                                }, _recipe.buy_discount)
                                if _an:
                                    _pf_applied = True
                                    logger.info(f"[{code}] GENERAL盈利地板: " + "; ".join(_an[:1]))
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"[{code}] GENERAL盈利地板应用失败: {e}")
                if _recipe is not None and not _recipe.actionable_buy:
                    # 作者案例口径：reference_only 保留参考买价（不清空 buyZone）；仅标记 actionable=False
                    lv_na = valuation_data.get("levels") if isinstance(valuation_data.get("levels"), dict) else {}
                    bl_na = valuation_data.get("buyLine") if isinstance(valuation_data.get("buyLine"), dict) else {}
                    lv_na["actionable"] = False
                    if _recipe.status == "reference_only" and isinstance(_recipe.scenario_caps, dict) and _recipe.scenario_caps.get("bearCap"):
                        _sh_na = float(valuation_data.get("shares") or 1.0)
                        _bz_na = round(float(_recipe.scenario_caps["bearCap"]) * float(getattr(_recipe, "safety_discount", 0.7) or 0.7) / max(_sh_na, 0.01), 2)
                        if lv_na.get("buyZone") is None:
                            lv_na["buyZone"] = _bz_na
                        bl_na["zone"] = lv_na.get("buyZone")
                        bl_na["text"] = f"参考买价 ≤ {lv_na.get('buyZone')} 元（非高确定性买点）"
                    bl_na["actionable"] = False
                    valuation_data["levels"] = lv_na
                    valuation_data["buyLine"] = bl_na
                    valuation_data["actionableBuy"] = False
                if _recipe is not None and _recipe.scenario_caps:
                    try:
                        _lx = ensure_lens_cross_rows(valuation_data, _recipe, company_class)
                        if _lx:
                            logger.info(f"[{code}] 透镜行补全: {'; '.join(_lx[:2])}")
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"[{code}] 透镜行补全失败: {e}")
                _preserve_caps = bool(_recipe_caps_applied or _pf_applied
                                      or (_recipe is not None and not _recipe.actionable_buy)
                                      or (_recipe is None and bool(cycle_anchors or growth_anchors or heavy_asset_anchors)))
                _autofix = self._prevalidate_fix(valuation_data, code, preserve_caps=_preserve_caps)
                if _autofix:
                    logger.info(f"[{code}] 预校正: " + "; ".join(_autofix[:3]))
                _author_fix = apply_author_buy_levels(
                    valuation_data, company_class,
                    buy_discount=(_recipe.buy_discount if _recipe is not None else None))
                if _author_fix:
                    logger.info(f"[{code}] 买点纪律: " + "; ".join(_author_fix[:2]))
                _peer_fix = apply_peer_fields(valuation_data, peer_data, raw_data)
                if _peer_fix:
                    logger.info(f"[{code}] 同业字段: " + "; ".join(_peer_fix[:2]))

            # Step 5: 校验
            logger.info(f"[{code}] Step 5: 质量校验...")
            # 带分类重建校验器（触发 C1/C2 等专属数值规则）
            validator = Validator(method_class=company_class or None)
            result = validator.validate_json(valuation_data, code, raw_data=raw_data, recipe=_recipe)

            if result.ok:
                logger.info(f"[{code}] 校验通过 ✓")
                break
            else:
                errors = result.errors
                logger.warning(f"[{code}] 校验失败 (attempt {attempt}): {len(errors)} 个错误")
                for e in errors[:5]:
                    logger.warning(f"  - {e}")
                if attempt >= max_attempts:
                    logger.error(f"[{code}] 校验在 {max_attempts} 次尝试后仍未通过")
                    break

        # 2026-11-01 兜底：修复循环耗尽后，用 research/fix_consistency 的确定性
        # 矫正（R1 fairRange 换算 / R7 乱序链修正 / R5 zones 重建——9/2 大扫除
        # 536 只验证的既定模式）做最后一次数学修复；仍不过才真正失败。
        # 背景：gpt-6-luna 对个别股票反复输出 midPoint<watchLine 的排序违规，
        # LLM 修复轮纠不动，但数学矫正可无损 salvage。
        if valuation_data is not None and not result.ok:
            try:
                from .fix_consistency import fix as _fix_consistency
                changed, fixlog = _fix_consistency(
                    valuation_data, company_class,
                    buy_discount=(_recipe.buy_discount if _recipe is not None else None))
                if changed:
                    logger.info(f"[{code}] 确定性矫正: {'; '.join(fixlog[:4])}")
                    validator = Validator(method_class=company_class or None)
                    result = validator.validate_json(valuation_data, code, raw_data=raw_data, recipe=_recipe)
                    if result.ok:
                        logger.info(f"[{code}] 确定性矫正后校验通过 ✓（LLM 排序违规已数学修正）")
                        errors = []
            except Exception as e:
                logger.warning(f"[{code}] 确定性矫正失败（维持原判定）: {e}")

        if valuation_data is None or not result.ok:
            if prep is not None:
                prep.update({
                    "raw_data": raw_data,
                    "data_context": data_context,
                    "web_context": web_context,
                    "search_context": _search_ctx,
                    "evidence_context": _evidence_context,
                    "peers_context": peers_context,
                    "peer_data": peer_data,
                    "name": name,
                })
            return False, valuation_data or {}, errors

        normalize_data_timestamp(valuation_data, code)
        # 基本面数据指纹：供每日 detect_changes 判断是否需要重估（不纳入行情/估值历史）
        try:
            from .fingerprint import compute_data_fingerprint
            _fp = compute_data_fingerprint(raw_data)
            if _fp:
                valuation_data["dataFingerprint"] = _fp
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 数据指纹计算失败: {e}")
        # 现价隐含要求（作者寒武纪式反向推导）：程序确定性写入，供网页表格与API使用
        try:
            from .anchors import compute_market_implied
            _mi = compute_market_implied(raw_data)
            if _mi:
                valuation_data["marketImplied"] = _mi
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 现价隐含要求计算失败: {e}")
        # 市赚率诊断 + 估值可信度状态（2026-12-28 阶段1，程序写入，不依赖模型）
        try:
            _snap0 = valuation_data.get("snapshot") or {}
            _np0 = _snap0.get("netProfitTTM")
            _eq0 = _snap0.get("equityParent")
            if _eq0 is None and isinstance(_snap0.get("bps"), (int, float)) \
                    and isinstance(valuation_data.get("shares"), (int, float)):
                _eq0 = _snap0.get("bps") * valuation_data.get("shares")
            _pe0 = _snap0.get("peTTM")
            if isinstance(_np0, (int, float)) and isinstance(_eq0, (int, float)) and _eq0 > 0:
                _roe0 = round(_np0 / _eq0 * 100, 2)
                _pr0 = (round(_pe0 / _roe0, 2)
                        if isinstance(_pe0, (int, float)) and _pe0 > 0 and _roe0 > 0 else None)
                valuation_data["earningsPower"] = {
                    "roeTTM": _roe0, "prRatio": _pr0,
                    "note": "市赚率 PR=PE(TTM)/ROE(TTM)（语料收录口径：PR≈1 为合理；仅作交叉诊断，不单独作为结论）",
                }
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 市赚率诊断计算失败: {e}")
        try:
            if _recipe is not None and getattr(_recipe, "status", None):
                # Case-First：状态直接取 Recipe 的唯一判定，避免两套 status 分裂
                valuation_data["valuationStatus"] = _recipe.status
                _reasons = list(_recipe.gaps or [])[:6]
                if _reasons:
                    valuation_data["valuationStatusReasons"] = _reasons
                if not getattr(_recipe, "actionable_buy", True):
                    valuation_data["actionableBuy"] = False
            else:
                _st = compute_valuation_status(valuation_data, classification, raw_data)
                valuation_data["valuationStatus"] = _st["level"]
                if _st["reasons"]:
                    valuation_data["valuationStatusReasons"] = _st["reasons"]
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 估值可信度状态计算失败: {e}")
        # 2026-11-08 产出层数据缺失保护：行情拿不到时，快照价/市值/PB 会是 0
        # 或空，但模型和前端都不会提示（实测 301392/000061 落盘出现"现价 0"）。
        # 这里不依赖模型是否听话，直接补一条 gaps 记录，并在 snapshot.note 打标，
        # 保证读者一眼能看出「这不是真实行情，是数据缺失」。
        try:
            q = (raw_data or {}).get("quote") or {}
            _p = q.get("price")
            # 2026-11-08 加严：price 为 None 或 0 都算缺失（原只判 falsy，
            # 但 0 在 JSON 里是合法数字，模型可能把 0 当真实价继续算）。
            _missing = _p is None or (isinstance(_p, (int, float)) and _p <= 0) or _p == ""
            if _missing:
                snap = valuation_data.get("snapshot")
                if isinstance(snap, dict):
                    snap["note"] = ("⚠️ 实时行情缺失：现价/市值/PB 均未经行情源确认，"
                                    "仅供结构性参考 | " + str(snap.get("note") or ""))[:200]
                    # 把 0 改成 None：0 会被读者当真实值，None 才是"无数据"的语义
                    for _k in ("price", "marketCap", "pb", "peTTM", "divYield", "bps",
                               "epsTTM", "epsFwd", "high52", "low52"):
                        if snap.get(_k) == 0:
                            snap[_k] = None
                gaps = valuation_data.get("gaps")
                if not isinstance(gaps, list):
                    gaps = []
                    valuation_data["gaps"] = gaps
                tag = "实时行情缺失"
                if not any(isinstance(g, dict) and tag in str(g.get("item", "")) for g in gaps):
                    gaps.append({
                        "item": "实时行情缺失（数据源未返回价格）",
                        "impact": "现价、市值、PB、股息率均不可用，"
                                  "四档分区判断与安全边际测算缺少价格锚点",
                        "verify": "行情源恢复后重跑；或人工以交易所收盘价核验后修正 snapshot",
                    })
                logger.warning(f"[{code}] 行情缺失：gaps 已补标，snapshot 0 值已改 null")
        except Exception as e:
            logger.debug(f"[{code}] 行情缺失标注失败: {e}")

        # Step 6: 写入文件
        logger.info(f"[{code}] Step 6: 写入数据文件...")
        # 2026-12-29：持久化分类/Playbook，供 --validate/审计复跑分类规则与追溯作者方法
        if company_class:
            valuation_data["companyClass"] = company_class
        if classification.get("playbook"):
            valuation_data["playbook"] = (_recipe.playbook_id if _recipe is not None else classification.get("playbook"))
        if classification.get("terminal_growth"):
            valuation_data["terminalGrowth"] = True
        if _recipe is not None:
            try:
                valuation_data["valuationRecipe"] = _recipe.summary()
                valuation_data["evidenceUsed"] = _recipe.evidence_used
                if _recipe.gaps:
                    valuation_data["dataGaps"] = _recipe.gaps[:20]
                valuation_data["actionableBuy"] = bool(_recipe.actionable_buy)
                try:
                    from .playbooks import get_playbook
                    _pb_obj = get_playbook(_recipe.playbook_id)
                    if _pb_obj:
                        valuation_data["methodFamily"] = _pb_obj.method_family or _pb_obj.id
                except Exception:
                    pass
            except Exception:
                pass
        self.output.write_data_js(code, valuation_data)
        self.output.update_manifest(
            code,
            name=valuation_data.get("name", raw_data.get("name", "")),
            market=valuation_data.get("market", market_of(code))
        )

        # 把本次的底座产物写进 prep（供本轮重试复用，省去 Step 1~3）
        if prep is not None:
            prep.update({
                "raw_data": raw_data,
                "data_context": data_context,
                "web_context": web_context,
                "search_context": _search_ctx,
                "evidence_context": _evidence_context,
                "peers_context": peers_context,
                "peer_data": peer_data,
                "name": name,
            })
        return True, valuation_data, []


class BatchRunner:
    """批量估值运行器"""

    def __init__(self, config: AppConfig):
        self.config = config
        self.engine = ValuationEngine(config)
        self.output = self.engine.output

    def _refresh_api_json(self) -> None:
        """刷新对外 API JSON（guzhi.json），失败不影响估值"""
        try:
            import importlib.util as _ilu
            _p = self.config.project_root / "scripts" / "gen_api_json.py"
            _spec = _ilu.spec_from_file_location("gen_api_json", _p)
            _mod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            dest = _mod.generate()
            logger.info(f"[api] guzhi.json 已更新 -> {dest.parent.name}/{dest.name}")
        except Exception as e:
            logger.debug(f"[api] guzhi.json 刷新失败: {e}")

    def _deploy_if_enabled(self, force: bool = False) -> None:
        """估值完成后按配置自动部署到 Cloudflare Pages（失败不阻断）

        脚本优先级：nas/cf_upload.py（纯 Python，NAS/ARM）> deploy_cf_pages.py（wrangler，PC）
        """
        if not self.config.output.deploy_cf_pages:
            return
        try:
            import subprocess
            import sys as _sys
            deploy_script = None
            for cand in ("scripts/cf_upload.py",):
                p = self.config.project_root / cand
                if p.exists():
                    deploy_script = p
                    break
            if not deploy_script:
                logger.warning("[deploy] 未找到部署脚本（nas/cf_upload.py 或 deploy_cf_pages.py），跳过")
                return
            cmd = [_sys.executable, "-X", "utf8", str(deploy_script)]
            if deploy_script.name == "cf_upload.py":
                cmd += ["--force", "--branch", "main"]
                import os as _os
                proj = _os.environ.get("CF_PAGES_PROJECT", "").strip()
                if proj:
                    cmd += ["--project", proj]
            elif force:
                cmd.append("--force")
            logger.info(f"[deploy] 推送 CF Pages（{deploy_script.name}）...")
            result = subprocess.run(cmd, cwd=str(self.config.project_root), timeout=600)
            if result.returncode == 0:
                logger.info("[deploy] ✅ 已推送到 Cloudflare Pages")
            else:
                logger.warning(f"[deploy] 部署退出码 {result.returncode}（不影响本地产出）")
        except Exception as e:
            logger.warning(f"[deploy] 自动部署失败（不影响本地产出）: {e}")

    def run_single(self, code: str) -> bool:
        """运行单只估值"""
        code = normalize_code(code)

        # 复制模板
        if self.config.output.copy_templates:
            self.output.copy_templates()

        # 执行估值
        success, data, errors = self.engine.value_single(code)

        if success:
            # 单股模式：落盘即刷扫描索引（批量模式在波次收尾统一刷，见 run_batch）
            try:
                self.output.generate_scan_index()
                self._refresh_api_json()
            except Exception as e:
                logger.debug(f"scan-index/api 刷新失败（不影响）: {e}")
            print(f"\n{'='*60}")
            print(f"✓ 估值完成: {data.get('name', '')}({code})")
            print(f"  合理区间: {data.get('fairRange', {}).get('text', 'N/A')}")
            levels = data.get('levels', {})
            print(f"  击球区上限: {levels.get('buyZone', 'N/A')} 元")
            print(f"  偏低区上限: {levels.get('watchLine', 'N/A')} 元")
            print(f"  中枢: {data.get('midPoint', 'N/A')} 元")
            print(f"  输出: {self.output.data_dir / f'{code}.js'}")
            print(f"  查看: guzhi.html?stock={code}")
            print(f"{'='*60}")
            self._deploy_if_enabled()
            return True
        else:
            print(f"\n✗ 估值失败: {code}")
            for e in errors[:10]:
                print(f"  - {e}")
            return False

    def run_batch(
        self,
        codes: list[str],
        label: str = "",
        resume_run_id: Optional[str] = None,
    ) -> bool:
        """运行批量估值

        Args:
            codes: 股票代码列表
            label: 批量标识
            resume_run_id: 恢复已有 run（传入 runId）
        """
        codes = [normalize_code(c) for c in codes]
        codes = list(dict.fromkeys(codes))  # 去重保序

        # 单只代码也走批量 run 流程（创建 run JSON），否则 finalize 无法从
        # completedCodes 中移除已成功的重试码，会每天重复执行/部署。
        if not codes:
            return False

        # 复制模板
        if self.config.output.copy_templates:
            self.output.copy_templates()

        # 创建或恢复 run
        if resume_run_id:
            run = self.output.load_run(resume_run_id)
            if run is None:
                logger.error(f"找不到 run 文件: {resume_run_id}")
                return False
            logger.info(f"恢复 run: {run['runId']}")
        else:
            run = self.output.create_run(codes, label)

        wave_size = self.config.batch.wave_size
        # driver_tree 模式主循环已内置 1 次结构修复与确定性矫正，批次级不再整批串行重跑（防失败股翻倍耗时）
        max_retries = (self.config.batch.max_retries
                       if getattr(getattr(self.config, "pipeline", None), "mode", "driver_tree") == "legacy" else 0)
        # 性能优化（审查项）：单股落盘时不再重复全量扫描 data/ 生成 scan-index，每波收尾统一生成一次即可
        if getattr(getattr(self.config, "pipeline", None), "mode", "driver_tree") != "legacy":
            try:
                self.config.defer_scan_index = True
            except Exception:
                pass
        try:
            _budget_min = float(os.environ.get("GUZHI_SHARD_BUDGET_MIN", "0") or 0)
            _reserve_s = float(os.environ.get("GUZHI_SHARD_BUDGET_RESERVE_MIN", "10") or 10) * 60
        except Exception:  # noqa: BLE001
            _budget_min, _reserve_s = 0.0, 600.0
        _started_at = time.monotonic()

        def _budget_exceeded() -> bool:
            if _budget_min <= 0:
                return False
            return (time.monotonic() - _started_at) >= max(0.0, _budget_min * 60 - _reserve_s)

        # 计算未完成
        missing = self.output.get_missing_codes(run)
        total = len(run["targetCodes"])
        completed = total - len(missing)

        print(f"\n批量估值: {total} 只, 已完成 {completed}, 待处理 {len(missing)}")
        print(f"Run ID: {run['runId']}")
        print(f"并行波次: 每波 {wave_size} 只")
        print(f"{'='*60}")

        wave_num = 0
        while missing:
            # 2026-11-17 熔断：上一波若触发熔断（网关整站故障），立刻停止整批，
            # 不再继续处理剩余几百只，把进度留在 run 文件等人工处理后续跑。
            try:
                from .llm_breaker import is_tripped, stats as _bstats
                if is_tripped():
                    print(f"\n⛔ LLM 熔断已触发（{_bstats()}），停止本批。"
                          f"剩余 {len(missing)} 只留待恢复后续跑。")
                    logger.error(f"LLM 熔断触发，提前结束批次；剩余 {len(missing)} 只")
                    self.output.save_run(run)
                    return False
            except Exception:
                pass

            if _budget_exceeded():
                if missing:
                    for _c in missing:
                        if _c not in run.get("failedCodes", []):
                            run["failedCodes"].append(_c)
                note = (f"{now_iso_local()}: shard 时间预算耗尽"
                        f"（{_budget_min:.0f} 分钟），剩余 {len(missing)} 只转入重试队列")
                logger.warning(note)
                run.setdefault("notes", []).append(note)
                run["status"] = "partial"
                self.output.save_run(run)
                print(f"\n⏱ {note}")
                return False

            wave_num += 1
            wave_codes = missing[:wave_size]
            missing = missing[wave_size:]

            print(f"\n--- 波次 {wave_num}: {', '.join(wave_codes)} ---")

            # 并行执行波次
            wave_results = self._run_wave(wave_codes, run, wave_num)

            # 处理失败：串行重试
            for code, success, data, errors in wave_results:
                if success:
                    run["completedCodes"].append(code)
                    if code in run.get("failedCodes", []):
                        run["failedCodes"].remove(code)
                    print(f"  ✓ {code} {data.get('name', '')} 完成")
                else:
                    # 串行重试（2026-11-09：复用底座缓存，不从 Step 1 重跑）
                    retried = False
                    _prep = {}
                    for retry in range(max_retries):
                        try:
                            from .llm_breaker import is_tripped as _is_tripped
                            if _is_tripped():
                                logger.error(f"[{code}] LLM 熔断已触发，跳过串行重试")
                                break
                        except Exception:
                            pass
                        if _budget_exceeded():
                            logger.error(f"[{code}] shard 时间预算耗尽，跳过串行重试")
                            break
                        logger.info(f"[{code}] 串行重试 {retry + 1}/{max_retries}"
                                    f"{'（复用底座数据）' if retry else ''}...")
                        success2, data2, errors2 = self.engine.value_single(
                            code, prep=_prep, cache_bust=True)
                        if success2:
                            run["completedCodes"].append(code)
                            if code in run.get("failedCodes", []):
                                run["failedCodes"].remove(code)
                            print(f"  ✓ {code} {data2.get('name', '')} 完成 (重试 {retry + 1})")
                            retried = True
                            break

                    if not retried:
                        if code not in run.get("failedCodes", []):
                            run["failedCodes"].append(code)
                        print(f"  ✗ {code} 失败: {'; '.join(errors[:3])}")

            # 更新 run
            self.output.save_run(run)

            # 波次收尾：刷新 scan-index + 周期性推 CF
            # （scan-index 每波都刷保持流式可看；CF 推送每 10 波一次——
            #   全量 500 波×1次/波会撞 CF Pages 500部署/月限频，10波一推=50次/月安全）
            try:
                self.output.generate_scan_index()
            except Exception as e:
                logger.debug(f"scan-index 波次刷新失败: {e}")
            run.setdefault("_wave_count", 0)
            run["_wave_count"] += 1
            if run["_wave_count"] % 10 == 0:
                self._refresh_api_json()
                self._deploy_if_enabled()

            # 进度
            done = len(run["completedCodes"])
            print(f"\n  进度: {done}/{total} ({done*100//total}%)")

            # 波次间隔
            if missing:
                time.sleep(self.config.batch.wave_interval)

        # 收尾
        self.output.generate_scan_index()
        self._refresh_api_json()
        # 批量结束（含部分失败）统一推送一次，避免每波重复部署
        self._deploy_if_enabled()

        failed = run.get("failedCodes", [])
        if failed:
            run["status"] = "partial"
            self.output.save_run(run)
            print(f"\n{'='*60}")
            print(f"批量部分完成: {len(run['completedCodes'])}/{total} 成功, {len(failed)} 失败")
            print(f"失败代码: {', '.join(failed)}")
            print(f"{'='*60}")
            return False
        else:
            run["status"] = "completed"
            run["notes"].append(f"{now_iso_local()}: 批量全部完成")
            self.output.save_run(run)
            print(f"\n{'='*60}")
            print(f"✓ 本批已完成: {len(run['completedCodes'])}/{total} 全部成功")
            print(f"{'='*60}")
            return True

    def _run_wave(self, wave_codes: list[str], run: dict, wave_num: int) -> list:
        """执行一个并行波次

        Returns:
            [(code, success, data, errors), ...]
        """
        results = []
        wave_name = f"wave-{wave_num}"

        with ThreadPoolExecutor(max_workers=len(wave_codes)) as executor:
            futures = {
                executor.submit(self.engine.value_single, code): code
                for code in wave_codes
            }
            for future in as_completed(futures):
                code = futures[future]
                try:
                    success, data, errors = future.result()
                except Exception as e:
                    success, data, errors = False, {}, [str(e)]
                results.append((code, success, data, errors))

        # 记录波次信息到 run
        run.setdefault("waveAgents", []).append({
            "wave": wave_name,
            "codes": wave_codes,
            "completed": [r[0] for r in results if r[1]],
            "failed": [r[0] for r in results if not r[1]],
            "timestamp": now_iso_local(),
        })

        return results
