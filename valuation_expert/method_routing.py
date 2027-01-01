"""估值方法路由器（作者公开语料方法论程序化）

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
_NON_CYCLE_GM_KW = ("医药", "医疗", "生物", "电子", "军工", "计算机", "通信", "传媒", "软件", "游戏", "教育")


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


def is_bank_stock(raw_data: dict) -> bool:
    """C8 只匹配银行：一级行业含银行（排除非银金融/非银行金融），或申万三级行业为银行。
    2026-12-30 修复：弘业期货(001236) 因 sectors 含“非银行金融”被误判 C8/BANK_PB。
    """
    profile = _dict(raw_data.get("profile"))
    ind = str(profile.get("industry") or "")
    if "银行" in ind and "非银" not in ind and "非银行" not in ind:
        return True
    hl = _dict(raw_data.get("highlight"))
    for l3 in _list(hl.get("industry_l3")):
        t = str(l3 or "")
        if "银行" in t and "非银" not in t and "非银行" not in t:
            return True
    return False


# 2027-01-01：去掉“消费电子”（立讯/歌尔等品牌或零部件公司也常被这样描述，误把消费电子公司当代工）；
# 立讯仍可由“精密制造/组装”命中。补 OEM/电子制造服务/整机装配。
_CONTRACT_MFG_KW = ("代工", "组装", "精密制造", "EMS", "ODM", "OEM", "电子制造", "电子制造服务", "整机装配", "客户集中")


def is_developer_industry(industry: str, l3_list=()) -> bool:
    """地产开发判定收紧：只看一级行业与申万三级行业，不看概念/板块文本（避免“持有地产物业”等误判）。"""
    ind = str(industry or "")
    l3 = " ".join(str(x) for x in (l3_list or []))
    if any(k in ind for k in ("房地产", "地产")):
        return True
    return any(k in l3 for k in ("房地产开发", "地产开发", "园区开发", "商业地产", "产业地产"))


def _contract_mfg_flag(raw_data: dict, industry_text: str) -> bool:
    """代工制造判定（立讯案例）：强代工/组装关键词 + 低毛利（≤22%）。"""
    hl = _dict(raw_data.get("highlight"))
    desc = str(hl.get("describe") or "") + " " + " ".join(str(x) for x in _list(hl.get("industry_l3")))
    inc = [i for i in _list(_dict(raw_data.get("finance")).get("income")) if isinstance(i, dict)]
    gm = _safe(inc[0].get("gross_margin")) if inc else None
    return any(k in (industry_text + " " + desc) for k in _CONTRACT_MFG_KW) and gm is not None and gm <= 22.0


def _has_event_hint(raw_data: dict) -> bool:
    blob = (
        json.dumps(raw_data.get("news", []), ensure_ascii=False)
        + json.dumps(raw_data.get("forecast", []), ensure_ascii=False)
        + json.dumps(raw_data.get("stage0_events", []), ensure_ascii=False)
    )
    return any(k in blob for k in (
        "重大资产重组", "重组", "收购", "借壳", "中标", "重大合同",
        "新产品", "新品发布", "获批", "投产", "量产"))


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


def _growth_metrics(income: list[dict], annual: list[dict] | None = None) -> tuple[float | None, bool]:
    """返回 (增速%, 是否稳定)；优先 finance.annual 的 10 年年度口径，其次 6 期 income。

    2026-12-29 修正：原实现只从 income（仅取最近 6 期）找年报，通常不足 2 个年度，
    导致 C4/C7 退化成季度累计同比；现在优先使用底座已提供的 finance.annual 近 10 年。
    """
    rows = [a for a in (annual or []) if isinstance(a, dict)]
    rows.sort(key=lambda a: str(a.get("period") or "")[:10], reverse=True)
    if len(rows) < 2:
        rows = _annual_incomes(income)
        rows.sort(key=lambda a: str(a.get("period") or "")[:10], reverse=True)
    vals: list[float] = []
    latest = None
    if rows:
        a0 = _safe(rows[0].get("net_profit"))
        a1 = _safe(rows[1].get("net_profit")) if len(rows) > 1 else None
        if a0 is not None and a1 is not None and a1 > 0:
            latest = (a0 / a1 - 1.0) * 100.0
        else:
            latest = _safe(rows[0].get("net_profit_yoy"))
        for i in rows[:4]:
            v = _safe(i.get("net_profit_yoy"))
            if v is None:
                # 年度数据常缺少 yoy 字段：由相邻年度净利计算
                idx = rows.index(i)
                if idx + 1 < len(rows):
                    cur, prev = _safe(i.get("net_profit")), _safe(rows[idx + 1].get("net_profit"))
                    if cur is not None and prev is not None and prev > 0:
                        v = (cur / prev - 1.0) * 100.0
            if v is not None:
                vals.append(v)
    if not vals:
        for i in income[:4]:
            v = _safe(i.get("net_profit_yoy"))
            if v is not None:
                vals.append(v)
        latest = vals[0] if vals else latest
    if not vals:
        return latest, False
    stable = all(abs(v) < 20 for v in vals[:3])
    return latest, stable


def profit_anchor_status(raw_data: dict) -> dict:
    """利润锚是否失效（微利/亏损/极端PE）——2026-12-28 全量体检后新增（拓维信息/北纬科技案例）。

    失效条件（任一）：TTM 归母净利 ≤ 0；PE(TTM) < 0 或 > 200；EPS(TTM) < 0.02 元；TTM 净利率 < 1%。
    失效时盈利锚（C2 含债PE / C6 SOTP / C7 成长锚）不得作主区间——否则微利股会被乘出 0.03~1 元
    （002148 北纬科技 TTM 净利 0.0058 亿 → 0.03~0.16 元）。改按 PB / PS / 清算价值交叉。
    """
    quote = _dict(raw_data.get("quote"))
    fin = _dict(raw_data.get("finance"))
    ttm = _dict(fin.get("ttm"))
    np_ttm = _safe(ttm.get("net_profit"))
    rev_ttm = _safe(ttm.get("revenue"))
    shares = _safe(quote.get("total_shares"))
    eps = _safe(ttm.get("eps"))
    if eps is None and np_ttm is not None and shares and shares > 0:
        eps = np_ttm / shares
    pe = _safe(quote.get("pe_ttm"))
    reasons = []
    if np_ttm is not None and np_ttm <= 0:
        reasons.append(f"TTM归母净利 {np_ttm} 亿≤0")
    if eps is not None and 0 < eps < 0.02:
        reasons.append(f"EPS(TTM) {eps:.3f} 元<0.02")
    if (np_ttm is not None and np_ttm > 0 and rev_ttm and rev_ttm > 0
            and np_ttm / rev_ttm * 100 < 1.0):
        reasons.append(f"TTM净利率 {np_ttm / rev_ttm * 100:.1f}%<1%")
    # 高 PE 只在利润体量也很小时才判失效（净利<1 亿）；宇树科技/寒武纪类高增长公司
    # （利润已上亿、PE 数百倍）仍走 C7 终局反推，不在此列
    if (pe is not None and pe > 200 and np_ttm is not None and 0 < np_ttm < 1.0):
        reasons.append(f"PE(TTM) {pe:.0f} 倍且 TTM 归母净利仅 {np_ttm} 亿")
    return {"broken": bool(reasons), "reasons": reasons, "ttm_net_profit": np_ttm,
            "ttm_revenue": rev_ttm, "pe_ttm": pe, "eps_ttm": eps}


def capex_expansion_evidence(raw_data: dict) -> tuple[bool, str]:
    """C3 产能扩张期证据（capex_growth_hint，2026-12-28 补：文档要求且处于产能扩张期，原代码未校验）。

    任一成立 → 产能扩张期：在建工程同比 ≥ 20%；资本开支同比（最新累计同期） ≥ 20%；
    在建工程/固定资产 ≥ 20%。数据缺失 → 无证据（C3 不触发，交给后续分类）。
    """
    fin = _dict(raw_data.get("finance"))
    balance = [b for b in _list(fin.get("balance")) if isinstance(b, dict)]
    cf = [c for c in _list(fin.get("cashflow")) if isinstance(c, dict)]

    def _yoy(rows: list, field: str):
        if not rows:
            return None
        p = str(rows[0].get("period") or "")[:10]
        v0 = _safe(rows[0].get(field))
        if not p or v0 is None or v0 <= 0:
            return None
        py = str(int(p[:4]) - 1) + p[4:]
        prev = next((r for r in rows if str(r.get("period") or "")[:10] == py), None)
        v1 = _safe(prev.get(field)) if prev else None
        if v1 is None or v1 <= 0:
            return None
        return (v0 / v1 - 1) * 100

    ev = []
    cip_yoy = _yoy(balance, "cip")
    if cip_yoy is not None and cip_yoy >= 20:
        ev.append(f"在建工程同比 {cip_yoy:.0f}%")
    capex_yoy = _yoy(cf, "capex")
    if capex_yoy is not None and capex_yoy >= 20:
        ev.append(f"资本开支同比 {capex_yoy:.0f}%")
    if balance:
        b0 = balance[0]
        cip, fa = _safe(b0.get("cip")), _safe(b0.get("fixed_asset"))
        if cip and fa and fa > 0 and cip / fa >= 0.20:
            ev.append(f"在建工程/固定资产 {cip / fa:.0%}")
    return (True, "；".join(ev)) if ev else (False, "")


def is_capital_intensive(raw_data: dict) -> bool:
    """资本密集型硬科技/重资产判定（R7_6：晶圆制造、半导体、面板、重资产制造）。

    重资产高投入期 PE 会失真（如中芯国际 PE 110、FCF<0、ROE 4.9%），R7_6 要求 PE 不得作唯一主锚，
    改用 PB 历史分位 / 正常化盈利 / PS / 重置成本交叉。判定：capex/营收 ≥ 25%，或 (固定资产+在建)/总资产 ≥ 35%。
    """
    fin = _dict(raw_data.get("finance"))
    ttm = _dict(fin.get("ttm"))
    cf = _list(fin.get("cashflow"))
    rev = _safe(ttm.get("revenue"))
    capex = _safe(cf[0].get("capex")) if cf and isinstance(cf[0], dict) else None
    if rev and rev > 0 and capex is not None and capex / rev >= 0.25:
        return True
    balance = _list(fin.get("balance"))
    if balance and isinstance(balance[0], dict):
        b = balance[0]
        ta = _safe(b.get("total_assets"))
        fa = (_safe(b.get("fixed_asset")) or 0) + (_safe(b.get("cip")) or 0)
        if ta and ta > 0 and fa / ta >= 0.35:
            return True
    return False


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
    # 2026-12-28 阶段1：分类行业文本 = 一级行业 + 同花顺看点（申万三级行业、最相关概念）+ 板块。
    # 一级行业太粗（"电子"匹配不到"半导体"、"农林牧渔"匹配不到"生猪养殖"），
    # 看点的申万三级行业正是所需（中芯=集成电路制造、牧原=生猪养殖、茅台=白酒）。
    _hl = _dict(raw_data.get("highlight"))
    _extra = []
    for _k in ("industry_l3", "concept_top"):
        for _v in (_hl.get(_k) or []):
            if _v:
                _extra.append(str(_v))
    for _v in (profile.get("sectors") or []):
        if _v:
            _extra.append(str(_v))
    industry_text = industry + (" " + " ".join(_extra) if _extra else "")
    name = str(raw_data.get("name", ""))

    debt_ratio = _safe(balance[0].get("debt_ratio")) if balance else None
    annual = [a for a in _list(finance.get("annual")) if isinstance(a, dict)]
    annual.sort(key=lambda a: str(a.get("period") or "")[:10], reverse=True)
    # 2026-12-28 全量体检：C2 含债PE 只适用于有息负债为主的公司。贸易/供应链/建筑等
    # 经营负债（应付账款、合同负债）为主的"高负债"不是偿债风险，把总负债扣进 EV 会把
    # 盈利公司压到 0.2×PB（厦门国贸 上沿 75 亿 vs 归母净资产 337 亿）。
    # 2026-12-29：有息占比分母改为（总负债−合同负债）；万科等地产开发类合同负债大，
    # 合同负债本身不是要偿还的债务，扣除后才是真实负债压力（作者万科案例口径）。
    op_liab_dominant = False
    ib_ratio = None
    _b0 = balance[0] if balance else {}
    total_liab = _safe(_b0.get("total_liabilities"))
    contract_liab = _safe(_b0.get("contract_liab")) or 0.0
    ib = sum(_safe(_b0.get(k)) or 0.0 for k in
             ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y"))
    effective_liab = (total_liab - contract_liab) if (total_liab and total_liab > contract_liab) else total_liab
    if total_liab and total_liab > 0:
        ib_ratio = ib / total_liab
        ib_ratio_eff = (ib / effective_liab) if (effective_liab and effective_liab > 0) else ib_ratio
        op_liab_dominant = ib_ratio_eff < 0.35
    _developer = is_developer_industry(industry, _hl.get("industry_l3"))
    _contract_mfg = _contract_mfg_flag(raw_data, industry_text)
    # 2027-01-01 净现金护栏：账面货币资金已知且有息负债扣除货币资金后≤0（或理财计入后净有息债≤0）时，
    # 资产负债率高只是应付/预收等经营性负债，非金融非地产不判 C2 高负债偿债困境。
    _net_ib_for_c2 = None
    if balance:
        _b0 = balance[0]
        _cash0 = _safe(_b0.get("monetary_funds"))
        _ib0 = sum(_safe(_b0.get(k)) or 0.0 for k in ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y"))
        if _cash0 is not None and ib_ratio is not None:
            _net_ib_for_c2 = _ib0 - (_cash0 + (_safe(_b0.get("trading_fin_assets")) or 0.0) * 0.85)
    _event_signal = _has_event_hint(raw_data)
    pa = profit_anchor_status(raw_data)
    price = _safe(quote.get("price"))
    div_yield = _dividend_yield(raw_data, price)
    pe_ttm = _safe(quote.get("pe_ttm"))
    np_yoy, profit_stable = _growth_metrics(income, annual)
    gm_now = _safe(income[0].get("gross_margin")) if income else None
    gms = [_safe(i.get("gross_margin")) for i in income if _safe(i.get("gross_margin")) is not None]
    is_financial = any(k in industry_text for k in _financial_keywords)

    # 毛利率历史高位：需同时满足波动 >=5pp 且接近区间上沿（2026-12 校准）
    # 仅凭低毛利率（可能是成长股产品结构变化/亏损期）不能判定为周期价格型；
    # 周期价格型的主锚是价格周期，毛利率处于历史高位才是典型“周期高位”特征。
    # 2026-12-28：消费/品牌（白酒、食品饮料、超级品牌）毛利率长期高位是品牌力不是价格周期
    # ——实测五粮液毛利率 79.9%（range 5.7pp 创高）被误判为 C1 周期股。
    _consumer_brand = any(k in industry_text for k in (
        "白酒", "食品", "饮料", "调味", "乳品", "啤酒", "保健", "化妆品", "超级品牌"))
    gm_extreme = False
    if gms and gm_now is not None and len(gms) >= 4 and not _consumer_brand:
        gm_range = max(gms) - min(gms)
        gm_extreme = gm_range >= 5.0 and gm_now >= max(gms) * 0.98

    seg_significant = [s for s in segments
                       if isinstance(s, dict) and (_safe(s.get("revenue_pct")) or 0) >= 10]
    margins = [_safe(s.get("gross_margin")) for s in seg_significant if _safe(s.get("gross_margin")) is not None]
    margin_spread = (max(margins) - min(margins)) if len(margins) >= 2 else None

    # 事件线索统一走 _has_event_hint（news/forecast/stage0 同一口径，规则与 LLM 护栏共用）
    event_hint = _event_signal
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
    # 2026-12-28：半导体/集成电路/晶圆制造 不属于 C3 产能驱动（C3 五因子需要产能×单价×利用率数据，
    # 底座没有只能编 "收入等价产能指数"）；按作者 R7_6/c7 参考文档归 C7 资本密集型（重资产 PB 锚）。
    cap_kw = _kw_from(m, "C3_capacity_driven", [
        "电池", "锂电", "光伏", "元件", "电子化学", "储能", "PCB", "印制电路板", "算力", "IT服务"])
    cap_kw = list(dict.fromkeys(cap_kw + ["PCB", "印制电路板", "算力", "IT服务"]))
    debt_thr = _value_from(m, "C2_high_debt", "debt_ratio", 60)
    div_thr = _value_from(m, "C4_dividend_stable", "dividend_yield", 3)
    growth_thr = _value_from(m, "C7_growth_endgame", "net_profit_yoy", 30)
    pe_growth_thr = _value_from(m, "C7_growth_endgame", "pe_ttm", 40)
    seg_cnt_thr = _value_from(m, "C6_sotp_mixed", "segments_count", 3)
    seg_margin_thr = _value_from(m, "C6_sotp_mixed", "segment_margin_spread", 15)
    # 高增长 + 高 PE 的成长股特征：用于避免被“毛利率历史高位”兜底误判为周期股
    growth_like = (np_yoy is not None and np_yoy > growth_thr
                   and pe_ttm is not None and pe_ttm > pe_growth_thr)

    # 2026-12-28：产能驱动候选（行业命中 C3 且确有产能扩张证据）不应被“毛利率历史高位”劫持为 C1 周期股
    # ——作者 C3 案例（鹏辉能源）正是毛利率从 12.5% 回升到 19.7% 的产能驱动/价格弹性标的。
    _c3_expanding = (any(k in industry_text for k in cap_kw)
                     and capex_expansion_evidence(raw_data)[0])

    _strategic_kw = ("AI芯片", "AI 芯片", "智能芯片", "算力", "半导体", "先进封装", "晶圆", "创新药", "国产替代", "芯片")
    _is_strategic = any(k in industry_text for k in _strategic_kw)

    def _check(cid: str) -> None:
        if pa["broken"] and cid in ("C2_high_debt", "C6_sotp_mixed", "C7_growth_endgame"):
            # 地产开发（万科/保利）的含债EV是主方法，不因利润锚失效被跳过；
            # 战略稀缺成长（寒武纪/拓维式）允许在利润锚失效时进入 C7 终局。
            if cid == "C2_high_debt" and _developer:
                pass
            elif cid == "C7_growth_endgame" and _is_strategic and pe_ttm is not None and pe_ttm > 80:
                pass
            else:
                return
        if cid == "C8_bank":
            if is_bank_stock(raw_data):
                _hit("C8_bank", f'行业「{industry}」属银行金融类')
        elif cid == "C2_high_debt":
            if (debt_ratio is not None and debt_ratio > debt_thr
                    and not is_financial and not candidates and (not op_liab_dominant or _developer)
                    # 2026-12-29 作者案例测试修正：
                    # 消费品牌（伊利）高负债/短期借款不等于偿债困境，作者按分红/稳定盈利估值；
                    # 净利爆发式增长（利通电子 +349%）的成长公司不应用含债PE压成价值股。
                    and not _consumer_brand
                    and not _contract_mfg
                    and not (_net_ib_for_c2 is not None and _net_ib_for_c2 <= 0 and not _developer)
                    and not (np_yoy is not None and np_yoy > 100)):
                ev = f"资产负债率 {debt_ratio:.0f}% > {debt_thr:.0f}%"
                if ib_ratio is not None:
                    ev += f"（有息负债占总负债 {ib_ratio:.0%}）"
                if _developer:
                    ev += "（地产开发类：按扣除合同负债后的负债口径）"
                _hit("C2_high_debt", ev)
        elif cid == "C1_cycle_price":
            # 2026-12-30：周期行业关键词只用 一级行业 + 申万三级行业（不用概念/板块），
            # 避免南华生物(000504)因板块含“基础化工”被误判周期股；毛利极值兜底要求
            # 当前毛利率≥25% 且波动≥8pp（中光学 7.7% 从 -0.7% 回升不算周期高位）。
            _l3_text = " ".join(str(x) for x in (_hl.get("industry_l3") or []))
            if any(k in (industry + " " + _l3_text) for k in cyc_kw):
                _hit("C1_cycle_price", f"行业「{industry}」属周期价格型")
            elif (gm_extreme and gm_now is not None and gm_now >= 15.0
                  and not any(k in industry for k in _NON_CYCLE_GM_KW)
                  and not growth_like and not _c3_expanding):
                _hit("C1_cycle_price",
                     f"毛利率 {gm_now:.1f}% 处历史高位（近{len(gms)}期 min={min(gms):.1f}/max={max(gms):.1f}）")
        elif cid == "C5_event_catalyst":
            if s0_major:
                evs = "、".join(f"{e.get('date', '?')}{str(e.get('text', ''))[:14]}" for e in s0_major[:3])
                _hit("C5_event_catalyst", f"stage0 池内重大事件标记: {evs}")
            elif event_hint:
                _hit("C5_event_catalyst", "公司公告/业绩预告/新闻含事件线索（新品/重组/订单等）")
        elif cid == "C3_capacity_driven":
            if any(k in industry_text for k in cap_kw):
                _exp_ok, _exp_ev = capex_expansion_evidence(raw_data)
                if _exp_ok:
                    _hit("C3_capacity_driven", f"行业「{industry}」属产能驱动型；{_exp_ev}")
        elif cid == "C7_growth_endgame":
            if (np_yoy is not None and np_yoy > growth_thr
                    and pe_ttm is not None and pe_ttm > pe_growth_thr):
                _hit("C7_growth_endgame", f"利润增速 {np_yoy:.0f}% 且 PE {pe_ttm:.0f}x")
            elif _is_strategic and pa["broken"] and pe_ttm is not None and pe_ttm > 80:
                _hit("C7_growth_endgame", f"战略稀缺赛道且利润锚失效、PE {pe_ttm:.0f}x（终局反推候选）")
        elif cid == "C4_dividend_stable":
            # 2026-12-29 作者案例（伊利）：消费品牌股息率达标、利润小幅下滑（>-25%）仍属分红稳定型，
            # 作者用 分红额÷国债收益率 估值，不因单期利润波动被排除。
            _stable_ok = profit_stable or (_consumer_brand and (np_yoy is None or np_yoy > -25))
            if (div_yield is not None and div_yield > div_thr and _stable_ok):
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

    def _select_pb(comp_cls: str, term: bool) -> str:
        try:
            from .data_profile import build_profile
            from .playbooks import select_playbook
            prof = build_profile(raw_data)
            return select_playbook(prof, {
                "company_class": comp_cls, "terminal_growth": term,
                "capital_intensive": is_capital_intensive(raw_data),
            })
        except Exception:
            from .playbooks import playbook_for_class
            return playbook_for_class(comp_cls)

    if not candidates:
        pa_rules = list((m.get("profit_anchor_broken") or {}).get("rules") or []) if pa["broken"] else []
        pb = _select_pb("C0_general", False)
        return {
            "company_class": "C0_general",
            "class_name": "利润锚失效（资产/收入锚）" if pa["broken"] else "通用型",
            "evidence": (f"利润锚失效（{'；'.join(pa['reasons'])}）：禁用含债PE/SOTP/成长锚，改按 PB/PS/清算价值交叉"
                         if pa["broken"] else "未命中特定分类，按通用五步框架与交叉验证估值"),
            "secondary_classes": [],
            "all_evidence": [],
            "rules": pa_rules,
            "few_shot_case": "",
            "meta_rules": m.get("meta_rules", []),
            "profit_anchor_broken": pa["broken"],
            "profit_anchor_reasons": pa["reasons"],
            "capital_intensive": is_capital_intensive(raw_data),
            "terminal_growth": False,
            "playbook": pb,
        }

    primary = candidates[0]
    rules = list(primary["rules"])
    if pa["broken"]:
        rules = list((m.get("profit_anchor_broken") or {}).get("rules") or []) + rules

    # Playbook 选择统一走 select_playbook（单一规则源；不再在此维护第二套分支）
    terminal_growth = bool(
        primary["id"] == "C7_growth_endgame"
        and pe_ttm is not None and pe_ttm > 80
        and ((np_yoy is not None and np_yoy > 50) or pa["broken"])
        and _is_strategic
    )
    if terminal_growth:
        rules = list((m.get("terminal_growth") or {}).get("rules") or []) + rules
        primary_name = "终局反推型（战略稀缺成长，寒武纪式）"
    else:
        primary_name = primary["name"]

    playbook = _select_pb(primary["id"], terminal_growth)

    return {
        "company_class": primary["id"],
        "class_name": primary_name,
        "evidence": primary["evidence"] + (
            f"；利润锚失效（{'；'.join(pa['reasons'])}），禁用含债PE/SOTP/成长锚" if pa["broken"] else "")
            + ("；终局情景：高PE+高增长+战略稀缺赛道" if terminal_growth else ""),
        "secondary_classes": [c["id"] for c in candidates[1:]],
        "all_evidence": [f"{c['id']}: {c['evidence']}" for c in candidates],
        "rules": rules,
        "few_shot_case": primary["few_shot"],
        "meta_rules": m.get("meta_rules", []),
        "profit_anchor_broken": pa["broken"],
        "profit_anchor_reasons": pa["reasons"],
        "capital_intensive": is_capital_intensive(raw_data),
        "terminal_growth": terminal_growth,
        "playbook": playbook,
    }


def guard_class(choice: str, raw_data: dict) -> tuple[bool, str]:
    """统一分类护栏（规则引擎与 llm_router 共用，避免两套条件漂移）。

    只做客观数据条件校验，不依赖规则引擎的优先级结果。
    """
    m = _load_methodology()
    quote = _dict(raw_data.get("quote"))
    profile = _dict(raw_data.get("profile"))
    finance = _dict(raw_data.get("finance"))
    balance = [b for b in _list(finance.get("balance")) if isinstance(b, dict)]
    income = [i for i in _list(finance.get("income")) if isinstance(i, dict)]
    annual = [a for a in _list(finance.get("annual")) if isinstance(a, dict)]
    annual.sort(key=lambda a: str(a.get("period") or "")[:10], reverse=True)
    segments = [s for s in _list(raw_data.get("segments")) if isinstance(s, dict)]
    hl = _dict(raw_data.get("highlight"))
    extra = []
    for k in ("industry_l3", "concept_top"):
        for v in _list(hl.get(k)):
            if v:
                extra.append(str(v))
    for v in _list(profile.get("sectors")):
        if v:
            extra.append(str(v))
    industry_text = str(profile.get("industry") or "") + (" " + " ".join(extra) if extra else "")
    is_fin = any(k in industry_text for k in _financial_keywords)
    b0 = balance[0] if balance else {}
    debt = _safe(b0.get("debt_ratio"))
    total_liab = _safe(b0.get("total_liabilities"))
    contract_liab = _safe(b0.get("contract_liab")) or 0.0
    ib = sum(_safe(b0.get(k)) or 0.0 for k in
             ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y"))
    eff_liab = (total_liab - contract_liab) if (total_liab and total_liab > contract_liab) else total_liab
    ib_ratio = (ib / eff_liab) if (eff_liab and eff_liab > 0) else None
    consumer = any(k in industry_text for k in (
        "白酒", "食品", "饮料", "调味", "乳品", "啤酒", "保健", "化妆品", "超级品牌"))
    developer = is_developer_industry(str(profile.get("industry") or ""), hl.get("industry_l3"))
    np_yoy, profit_stable = _growth_metrics(income, annual)
    price = _safe(quote.get("price"))
    div_yield = _dividend_yield(raw_data, price)
    pe_ttm = _safe(quote.get("pe_ttm"))
    gms = [_safe(i.get("gross_margin")) for i in income if _safe(i.get("gross_margin")) is not None]
    gm_now = gms[0] if gms else None
    growth_like = (np_yoy is not None and np_yoy > _value_from(m, "C7_growth_endgame", "net_profit_yoy", 30)
                   and pe_ttm is not None and pe_ttm > _value_from(m, "C7_growth_endgame", "pe_ttm", 40))
    cap_kw = _kw_from(m, "C3_capacity_driven", [
        "电池", "锂电", "光伏", "元件", "电子化学", "储能", "PCB", "算力", "IT服务"])
    cap_kw = list(dict.fromkeys(cap_kw + ["PCB", "印制电路板", "算力", "IT服务"]))
    contract_mfg = _contract_mfg_flag(raw_data, industry_text)
    c3_expanding = any(k in industry_text for k in cap_kw) and capex_expansion_evidence(raw_data)[0]
    gm_extreme = bool(
        gms and gm_now is not None and len(gms) >= 4 and not consumer
        and (max(gms) - min(gms)) >= 5.0 and gm_now >= max(gms) * 0.98
    )
    seg_sig = [s for s in segments if (_safe(s.get("revenue_pct")) or 0) >= 10]
    seg_gms = [_safe(s.get("gross_margin")) for s in seg_sig if _safe(s.get("gross_margin")) is not None]
    seg_spread = (max(seg_gms) - min(seg_gms)) if len(seg_gms) >= 2 else None
    forecast_text = json.dumps(raw_data.get("forecast", []), ensure_ascii=False)
    event_hint = any(k in forecast_text for k in (
        "重大资产重组", "重组", "收购", "借壳", "中标", "重大合同",
        "新产品", "新品发布", "获批", "投产", "量产"))

    if choice == "C8_bank":
        return is_bank_stock(raw_data), "C8 需银行行业（非银金融/期货/保险/证券不算）"
    if choice == "C2_high_debt":
        if is_fin:
            return False, "金融类不走 C2"
        if contract_mfg:
            return False, "代工制造不走含债PE（立讯案例 10-15PE）"
        if debt is None or debt <= _value_from(m, "C2_high_debt", "debt_ratio", 60):
            return False, f"负债率 {debt} ≤60%"
        if consumer:
            return False, "消费品牌高负债不按含债PE（伊利案例）"
        if np_yoy is not None and np_yoy > 100:
            return False, "净利爆发式增长不走含债PE（利通电子案例）"
        if ib_ratio is not None and ib_ratio < 0.35 and not developer:
            return False, f"有息/负债(扣合同负债) {ib_ratio:.0%} <35%（经营负债为主）"
        return True, ""
    if choice == "C3_capacity_driven":
        if not any(k in industry_text for k in cap_kw):
            return False, "行业非产能驱动"
        ok, _ev = capex_expansion_evidence(raw_data)
        return ok, "无产能扩张证据（在建工程/资本开支未显著扩张）"
    if choice == "C1_cycle_price":
        cyc_kw = _kw_from(m, "C1_cycle_price", [
            "航运", "海运", "养殖", "生猪", "饲养", "有色", "煤炭", "石油", "钢铁",
            "化工", "化纤", "造纸", "玻璃", "水泥", "港口"])
        _l3_text = " ".join(str(x) for x in (hl.get("industry_l3") or []))
        if any(k in (str(profile.get("industry") or "") + " " + _l3_text) for k in cyc_kw):
            return True, ""
        if (gm_extreme and gm_now is not None and gm_now >= 15.0
                and not any(k in str(profile.get("industry") or "") for k in _NON_CYCLE_GM_KW)
                and not growth_like and not c3_expanding):
            return True, ""
        return False, "非周期行业且毛利率非历史极值"
    if choice == "C4_dividend_stable":
        div_thr = _value_from(m, "C4_dividend_stable", "dividend_yield", 3)
        ok = (div_yield is not None and div_yield > div_thr
              and (profit_stable or (consumer and (np_yoy is None or np_yoy > -25))))
        return ok, f"股息率 {div_yield} 或利润稳定性不满足 C4"
    if choice == "C5_event_catalyst":
        return _has_event_hint(raw_data), "无事件/公告线索"
    if choice == "C6_sotp_mixed":
        thr_cnt = _value_from(m, "C6_sotp_mixed", "segments_count", 3)
        thr_sp = _value_from(m, "C6_sotp_mixed", "segment_margin_spread", 15)
        ok = len(seg_sig) >= thr_cnt and seg_spread is not None and seg_spread > thr_sp
        return ok, "显著分部数或毛利率差不足 C6"
    if choice == "C7_growth_endgame":
        thr_g = _value_from(m, "C7_growth_endgame", "net_profit_yoy", 30)
        thr_pe = _value_from(m, "C7_growth_endgame", "pe_ttm", 40)
        growth = np_yoy is not None and np_yoy > thr_g and pe_ttm is not None and pe_ttm > thr_pe
        strategic = any(k in industry_text for k in (
            "AI芯片", "AI 芯片", "智能芯片", "算力", "半导体", "先进封装", "晶圆", "创新药", "国产替代", "芯片"))
        terminal_ok = (pe_ttm is not None and pe_ttm > 80 and np_yoy is not None and np_yoy > 50 and strategic)
        return (growth or terminal_ok), f"净利增速 {np_yoy} / PE {pe_ttm} 不满足 C7"
    return True, ""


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
