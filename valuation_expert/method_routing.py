"""估值方法路由器（雷雨季节方法论程序化）

根据 data/seed/methodology.json 的分类规则，对 raw_data 做公司分类，
生成：
  1. company_class：C0-C8 分类结果（含置信依据）
  2. method_directives：注入 user_prompt 的硬规则指令文本

2026-12 长期运行校准：
- 按 methodology.json 的 classification_priority 执行，减少硬编码漂移
- C4 从 dividend/quote 计算股息率，并按多年利润稳定性判断
- C5 在云端无新闻/事件源时只使用 stage0_events 或公司公告（forecast）关键词
- C7 优先使用年度利润增速/TTM 口径，避免单季/单期异常放大
- C3 补齐 PCB 等产能驱动关键词
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

METHODOLOGY_FILE = Path(__file__).resolve().parent.parent / "data" / "seed" / "methodology.json"

_financial_keywords = {"银行", "保险", "证券", "信托", "多元金融"}


def _load_methodology() -> dict:
    try:
        return json.loads(METHODOLOGY_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"methodology.json 加载失败: {e}")
        return {"classes": {}, "meta_rules": [], "classification_priority": []}


def _safe(v) -> float | None:
    try:
        f = float(v)
        return f if f == f and abs(f) != float("inf") else None  # NaN/Inf 过滤
    except (TypeError, ValueError):
        return None


def _dict(v):
    return v if isinstance(v, dict) else {}


def _list(v):
    return v if isinstance(v, list) else []


def _kw_from(methodology: dict, cid: str, fallback: list[str]) -> list[str]:
    """优先读取 methodology.json detect 中的行业关键词，保持配置/代码同步。"""
    try:
        d = (methodology.get("classes", {}).get(cid) or {}).get("detect") or {}
        if isinstance(d.get("industry_keywords"), list):
            return [str(x) for x in d["industry_keywords"]]
        for cond in d.get("conditions") or []:
            if isinstance(cond, dict) and cond.get("field") == "industry_keywords":
                return [str(x) for x in (cond.get("value") or [])]
    except Exception:
        pass
    return fallback


def _value_from(methodology: dict, cid: str, field: str, fallback: float) -> float:
    try:
        d = (methodology.get("classes", {}).get(cid) or {}).get("detect") or {}
        for cond in d.get("conditions") or []:
            if isinstance(cond, dict) and cond.get("field") == field:
                v = _safe(cond.get("value"))
                if v is not None:
                    return v
    except Exception:
        pass
    return fallback


def _dividend_yield(raw_data: dict, price: float | None) -> float | None:
    """估算近 12 个月股息率：优先 quote.dividend_yield，其次按分红除息日汇总。"""
    q = _dict(raw_data.get("quote"))
    y = _safe(q.get("dividend_yield"))
    if y is not None:
        return y
    if not price or price <= 0:
        return None
    divs = _list(raw_data.get("dividend"))
    if not divs:
        return None
    today = date.today()
    cutoff = today - timedelta(days=370)
    total_cash = 0.0
    used_any = False
    for d in divs:
        if not isinstance(d, dict):
            continue
        cash = _safe(d.get("cash_div_per_10"))
        if not cash or cash <= 0:
            continue
        ex = str(d.get("ex_date") or "")[:10]
        ok = False
        if ex:
            try:
                ok = date.fromisoformat(ex) >= cutoff
            except ValueError:
                ok = False
        if ok:
            total_cash += cash / 10.0
            used_any = True
    if not used_any:
        return None
    return total_cash / price * 100.0


def _annual_incomes(income: list[dict]) -> list[dict]:
    annual = []
    for i in income:
        if not isinstance(i, dict):
            continue
        p = str(i.get("period") or "")[:10]
        if p.endswith("12-31"):
            annual.append(i)
    return annual


def _growth_metrics(income: list[dict]) -> tuple[float | None, bool]:
    """返回 (增速%, 是否稳定)；优先年度增速，其次可用报告期 YoY。"""
    annual = _annual_incomes(income)
    vals: list[float] = []
    if len(annual) >= 2:
        a0 = _safe(annual[0].get("net_profit"))
        a1 = _safe(annual[1].get("net_profit"))
        if a0 is not None and a1 is not None and a1 > 0:
            latest = (a0 / a1 - 1.0) * 100.0
        else:
            latest = _safe(annual[0].get("net_profit_yoy"))
        for i in annual[:3]:
            v = _safe(i.get("net_profit_yoy"))
            if v is not None:
                vals.append(v)
    else:
        latest = None
        for i in income[:4]:
            v = _safe(i.get("net_profit_yoy"))
            if v is not None:
                vals.append(v)
        latest = vals[0] if vals else None
    if not vals:
        return latest, False
    stable = all(abs(v) < 20 for v in vals[:3])
    return latest, stable


def classify(raw_data: dict, methodology: dict | None = None) -> dict:
    """对公司分类。返回 {company_class, class_name, evidence, rules, confidence}"""
    m = methodology or _load_methodology()
    quote = _dict(raw_data.get("quote"))
    profile = _dict(raw_data.get("profile"))
    finance = _dict(raw_data.get("finance"))
    balance = [b for b in _list(finance.get("balance")) if isinstance(b, dict)]
    income = [i for i in _list(finance.get("income")) if isinstance(i, dict)]
    segments = [s for s in _list(raw_data.get("segments")) if isinstance(s, dict)]
    industry = str(profile.get("industry", ""))
    name = str(raw_data.get("name", ""))

    debt_ratio = _safe(balance[0].get("debt_ratio")) if balance else None
    price = _safe(quote.get("price"))
    div_yield = _dividend_yield(raw_data, price)
    pe_ttm = _safe(quote.get("pe_ttm"))
    np_yoy, profit_stable = _growth_metrics(income)
    gm_now = _safe(income[0].get("gross_margin")) if income else None
    gms = [_safe(i.get("gross_margin")) for i in income if _safe(i.get("gross_margin")) is not None]
    is_financial = any(k in industry for k in _financial_keywords)

    # 毛利率历史高位：需同时满足波动 >=5pp 且接近区间上沿（2026-12 校准）
    # 仅凭低毛利率（可能是成长股产品结构变化/亏损期）不能判定为周期价格型；
    # 周期价格型的主锚是价格周期，毛利率处于历史高位才是典型“周期高位”特征。
    gm_extreme = False
    if gms and gm_now is not None and len(gms) >= 4:
        gm_range = max(gms) - min(gms)
        gm_extreme = gm_range >= 5.0 and gm_now >= max(gms) * 0.98

    seg_significant = [s for s in segments
                       if isinstance(s, dict) and (_safe(s.get("revenue_pct")) or 0) >= 10]
    margins = [_safe(s.get("gross_margin")) for s in seg_significant if _safe(s.get("gross_margin")) is not None]
    margin_spread = (max(margins) - min(margins)) if len(margins) >= 2 else None

    # 事件线索：云端没有新闻/stage0 时，用公司业绩预告/公告文本中的事件词兜底
    news_text = json.dumps(raw_data.get("news", []), ensure_ascii=False)
    forecast_text = json.dumps(raw_data.get("forecast", []), ensure_ascii=False)
    # 避免用 "上市"/"发布" 这类泛词匹配到业绩预告里的“上市公司/发布公告”
    event_kw = ("重大资产重组", "重组", "收购", "借壳", "中标", "重大合同",
                "新产品", "新品发布", "获批", "投产", "量产")
    event_hint = any(k in news_text for k in event_kw) or any(k in forecast_text for k in event_kw)
    s0_events = [e for e in _list(raw_data.get("stage0_events")) if isinstance(e, dict)]
    s0_major = [e for e in s0_events if str(e.get("tag", "")) == "major_restructuring"]

    candidates: list[dict] = []

    def _hit(cid, ev):
        cls = m.get("classes", {}).get(cid)
        if cls:
            candidates.append({"id": cid, "name": cls.get("name", cid), "evidence": ev,
                               "rules": cls.get("rules", []),
                               "few_shot": cls.get("few_shot_case", "")})

    # 规则检测器（按 methodology.json 的 classification_priority 顺序执行）
    bank_kw = _kw_from(m, "C8_bank", ["银行", "城商行", "农商行"])
    cyc_kw = _kw_from(m, "C1_cycle_price", [
        "航运", "海运", "养殖", "生猪", "饲养", "有色", "煤炭", "石油", "钢铁",
        "化工", "化纤", "造纸", "玻璃", "水泥", "港口"])
    cap_kw = _kw_from(m, "C3_capacity_driven", [
        "电池", "锂电", "光伏", "半导体", "元件", "电子化学", "储能", "PCB"])
    debt_thr = _value_from(m, "C2_high_debt", "debt_ratio", 60)
    div_thr = _value_from(m, "C4_dividend_stable", "dividend_yield", 3)
    growth_thr = _value_from(m, "C7_growth_endgame", "net_profit_yoy", 30)
    pe_growth_thr = _value_from(m, "C7_growth_endgame", "pe_ttm", 40)
    seg_cnt_thr = _value_from(m, "C6_sotp_mixed", "segments_count", 3)
    seg_margin_thr = _value_from(m, "C6_sotp_mixed", "segment_margin_spread", 15)
    # 高增长 + 高 PE 的成长股特征：用于避免被“毛利率历史高位”兜底误判为周期股
    growth_like = (np_yoy is not None and np_yoy > growth_thr
                   and pe_ttm is not None and pe_ttm > pe_growth_thr)

    def _check(cid: str) -> None:
        if cid == "C8_bank":
            if any(k in industry for k in bank_kw):
                _hit("C8_bank", f'行业「{industry}」属银行金融类')
        elif cid == "C2_high_debt":
            if (debt_ratio is not None and debt_ratio > debt_thr
                    and not is_financial and not candidates):
                _hit("C2_high_debt", f"资产负债率 {debt_ratio:.0f}% > {debt_thr:.0f}%")
        elif cid == "C1_cycle_price":
            if any(k in industry for k in cyc_kw):
                _hit("C1_cycle_price", f"行业「{industry}」属周期价格型")
            elif gm_extreme and not growth_like:
                _hit("C1_cycle_price",
                     f"毛利率 {gm_now:.1f}% 处历史高位（近{len(gms)}期 min={min(gms):.1f}/max={max(gms):.1f}）")
        elif cid == "C5_event_catalyst":
            if s0_major:
                evs = "、".join(f"{e.get('date', '?')}{str(e.get('text', ''))[:14]}" for e in s0_major[:3])
                _hit("C5_event_catalyst", f"stage0 池内重大事件标记: {evs}")
            elif event_hint:
                _hit("C5_event_catalyst", "公司公告/业绩预告含事件线索（新品/重组/订单等）")
        elif cid == "C3_capacity_driven":
            if any(k in industry for k in cap_kw):
                _hit("C3_capacity_driven", f"行业「{industry}」属产能驱动型")
        elif cid == "C7_growth_endgame":
            if (np_yoy is not None and np_yoy > growth_thr
                    and pe_ttm is not None and pe_ttm > pe_growth_thr):
                _hit("C7_growth_endgame", f"利润增速 {np_yoy:.0f}% 且 PE {pe_ttm:.0f}x")
        elif cid == "C4_dividend_stable":
            if (div_yield is not None and div_yield > div_thr and profit_stable):
                _hit("C4_dividend_stable", f"股息率约 {div_yield:.1f}% 且多年利润稳定")
        elif cid == "C6_sotp_mixed":
            if (len(seg_significant) >= seg_cnt_thr and margin_spread is not None
                    and margin_spread > seg_margin_thr):
                _hit("C6_sotp_mixed",
                     f"{len(seg_significant)} 个显著分部，毛利率差 {margin_spread:.0f}pp")

    priority = m.get("classification_priority") or [
        "C8_bank", "C2_high_debt", "C1_cycle_price", "C5_event_catalyst",
        "C3_capacity_driven", "C7_growth_endgame", "C4_dividend_stable", "C6_sotp_mixed",
    ]
    for cid in priority:
        _check(str(cid))

    if not candidates:
        return {
            "company_class": "C0_general",
            "class_name": "通用型",
            "evidence": "未命中特定分类，按通用五步框架与交叉验证估值",
            "secondary_classes": [],
            "all_evidence": [],
            "rules": [],
            "few_shot_case": "",
            "meta_rules": m.get("meta_rules", []),
        }

    primary = candidates[0]
    return {
        "company_class": primary["id"],
        "class_name": primary["name"],
        "evidence": primary["evidence"],
        "secondary_classes": [c["id"] for c in candidates[1:]],
        "all_evidence": [f"{c['id']}: {c['evidence']}" for c in candidates],
        "rules": primary["rules"],
        "few_shot_case": primary["few_shot"],
        "meta_rules": m.get("meta_rules", []),
    }


def build_directives(classification: dict) -> str:
    """把分类结果转成注入 user_prompt 的指令文本"""
    lines = [f"\n## 估值方法路由（本股分类：{classification['class_name']}）"]
    lines.append(f"判定依据：{classification['evidence']}")
    if classification.get("secondary_classes"):
        lines.append(f"次要特征：{', '.join(classification['secondary_classes'])}（兼顾）")
    lines.append("\n### 本股强制估值规则（违反将无法通过校验）")
    for r in classification["rules"]:
        lines.append(f"- [{r.get('priority', '提示')}] {r['rule']}")
        lines.append(f"  （溯源：{r.get('evidence', '')[:80]}｜后验：{r.get('win_rate', '')}）")
    lines.append("\n### 元规则（对所有分类适用）")
    for r in classification.get("meta_rules", []):
        lines.append(f"- {r['rule']}（后验：{r.get('win_rate', '')}）")
    return "\n".join(lines)


def route(raw_data: dict) -> tuple[dict, str]:
    """一步到位：分类 + 生成指令。返回 (classification, directives_text)"""
    c = classify(raw_data)
    return c, build_directives(c)
