"""估值方法路由器（雷雨季节方法论程序化）

根据 research/methodology.json 的分类规则，对 raw_data 做公司分类，
生成两类输出：
  1. company_class：C1-C7 分类结果（含置信依据）
  2. method_directives：注入 user_prompt 的硬规则指令文本
     （"必须/禁止"级别的估值方法约束，few-shot 由 references 补充）

设计原则：
  - 消费 raw_data dict（data_fetcher.fetch_all 的返回），不解析文本
  - 分类按 methodology.json 的 classification_priority 顺序短路
  - 每条指令带溯源（规则ID+案例胜率），LLM 可解释"为什么"
"""
from __future__ import annotations

import json
import logging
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
        return f if f == f else None  # NaN 过滤
    except (TypeError, ValueError):
        return None


def classify(raw_data: dict, methodology: dict | None = None) -> dict:
    """对公司分类。返回 {company_class, class_name, evidence, rules, confidence}"""
    m = methodology or _load_methodology()

    def _dict(v):
        return v if isinstance(v, dict) else {}

    def _list(v):
        return v if isinstance(v, list) else []

    quote = _dict(raw_data.get("quote"))
    profile = _dict(raw_data.get("profile"))
    finance = _dict(raw_data.get("finance"))
    balance = _list(finance.get("balance"))
    income = _list(finance.get("income"))
    segments = _list(raw_data.get("segments"))
    industry = str(profile.get("industry", ""))
    name = str(raw_data.get("name", ""))

    # 数据清洗：只保留 dict 元素（接口偶发混入脏数据时防崩）
    balance = [b for b in balance if isinstance(b, dict)]
    income = [i for i in income if isinstance(i, dict)]
    segments = [s for s in segments if isinstance(s, dict)]

    # 可用特征
    debt_ratio = _safe(balance[0].get("debt_ratio")) if balance else None
    div_yield = _safe(quote.get("dividend_yield"))
    pe_ttm = _safe(quote.get("pe_ttm"))
    latest_np = _safe(income[0].get("net_profit")) if income else None
    prev_np = _safe(income[3].get("net_profit")) if len(income) > 3 else None  # 同期上年
    np_yoy = _safe(income[0].get("net_profit_yoy")) if income else None
    gm_now = _safe(income[0].get("gross_margin")) if income else None
    gms = [_safe(i.get("gross_margin")) for i in income if _safe(i.get("gross_margin"))]
    is_financial = any(k in industry for k in _financial_keywords)

    # 毛利率是否历史极值（近几期最高或最低）
    # 2026-12-22 修复：仅凭「当前接近近6期最大值」会把毛利率稳定的消费/品牌公司
    # 误判成周期价格型（如茅台毛利率 89.6% vs 91.3% 区间仅 1.7pp 也命中）。
    # 必须同时满足「毛利率波动幅度 ≥5pp 且处在区间边缘」才算周期极值。
    gm_extreme = False
    if gms and gm_now is not None and len(gms) >= 4:
        gm_range = max(gms) - min(gms)
        gm_extreme = gm_range >= 5.0 and (gm_now >= max(gms) * 0.98 or gm_now <= min(gms) * 1.02)

    seg_significant = [s for s in segments
                       if isinstance(s, dict) and (_safe(s.get("revenue_pct")) or 0) >= 10]
    margins = [_safe(s.get("gross_margin")) for s in seg_significant if _safe(s.get("gross_margin"))]
    margin_spread = (max(margins) - min(margins)) if len(margins) >= 2 else None

    # 新闻/事件线索
    news_text = json.dumps(raw_data.get("news", []), ensure_ascii=False)
    event_hint = any(k in news_text for k in ("发布", "上市", "重组", "借壳", "获批", "量产", "订单"))

    # stage0 池内事件标记（确定性事实，2026-09-25 注入）。仅催化事件（要约收购/
    # 重组——作者语料的事件驱动型）触发 C5；解禁/减持/停复牌属风险冲击，由
    # 提示词指引定性计入情景与 triggers，不改变方法分类（0.7 买点纪律归
    # C5 类规则自带，与风险事件无关）
    s0_events = [e for e in _list(raw_data.get("stage0_events")) if isinstance(e, dict)]
    s0_major = [e for e in s0_events
                if str(e.get("tag", "")) == "major_restructuring"]

    candidates = []

    def _hit(cid, ev):
        cls = m["classes"].get(cid)
        if cls:
            candidates.append({"id": cid, "name": cls["name"], "evidence": ev,
                               "rules": cls["rules"], "few_shot": cls.get("few_shot_case", "")})

    # 按优先级检测
    # C8 银行（行业词最明确，优先于一切——银行的'高负债'是经营本体而非风险）
    bank_kw = ['银行', '城商行', '农商行']
    if any(k in industry for k in bank_kw):
        _hit('C8_bank', f'行业「{industry}」属银行金融类')

    # C2 高负债（数字阈值最客观）
    if debt_ratio is not None and debt_ratio > 60 and not is_financial and not candidates:
        _hit("C2_high_debt", f"资产负债率 {debt_ratio:.0f}% > 60%")
    # C1 周期价格型（行业词或毛利率极值）
    cyc_kw = ["航运", "海运", "养殖", "生猪", "饲养", "有色", "煤炭", "石油", "钢铁",
              "化工", "化纤", "造纸", "玻璃", "水泥", "港口"]
    if any(k in industry for k in cyc_kw):
        _hit("C1_cycle_price", f"行业「{industry}」属周期价格型")
    elif gm_extreme:
        _hit("C1_cycle_price", f"毛利率 {gm_now:.1f}% 处历史极值（近{len(gms)}期 min={min(gms):.1f}/max={max(gms):.1f}）")
    # C5 事件驱动（stage0 确定性事件优先于新闻线索）
    if s0_major:
        evs = "、".join(f"{e.get('date', '?')}{e.get('text', '')[:14]}" for e in s0_major[:3])
        _hit("C5_event_catalyst", f"stage0 池内重大事件标记: {evs}")
    elif event_hint:
        _hit("C5_event_catalyst", "近期新闻含新品/重组/订单事件线索")
    # C3 产能驱动
    cap_kw = ["电池", "锂电", "光伏", "半导体", "元件", "电子化学", "储能"]
    if any(k in industry for k in cap_kw):
        _hit("C3_capacity_driven", f"行业「{industry}」属产能驱动型")
    # C7 成长终局
    if (np_yoy is not None and np_yoy > 30) and (pe_ttm is not None and pe_ttm > 40):
        _hit("C7_growth_endgame", f"净利增速 {np_yoy:.0f}% 且 PE {pe_ttm:.0f}x")
    # C4 分红稳定
    if div_yield is not None and div_yield > 3 and np_yoy is not None and abs(np_yoy) < 20:
        _hit("C4_dividend_stable", f"股息率 {div_yield:.1f}% 且利润稳定（YoY {np_yoy:.0f}%）")
    # C6 平台混合（兜底）
    if len(seg_significant) >= 3 and margin_spread is not None and margin_spread > 15:
        _hit("C6_sotp_mixed", f"{len(seg_significant)} 个显著分部，毛利率差 {margin_spread:.0f}pp")

    # 2026-12-22：不再把「未命中任何特定分类」的股票默认归入 C6 平台混合。
    # C6 规则含「成熟现金牛分部 ≤12x」，对单一业务/高毛利品牌公司（如茅台）
    # 会强行压低到 8~14x PE，造成系统性低估。未命中时走通用五步框架 + 交叉验证，
    # 不附加与业务结构不匹配的硬规则。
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
