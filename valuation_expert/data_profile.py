# -*- coding: utf-8 -*-
"""数据底座画像（StockProfile）

把 raw_data 的结构化事实、派生指标、覆盖度/缺口集中一次计算，供：
- Playbook 选择（playbooks.select_playbook）
- 搜索计划（evidence.build_search_plan）
- Recipe 计算（recipes.build_recipe）
- 校验/审计（validator / eval_author_cases）

设计原则：只读底座，不产生任何推断性“事实”；搜索证据另行进入 EvidenceBundle。
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CONSUMER_BRAND_KW = ("白酒", "食品", "饮料", "调味", "乳品", "啤酒", "保健", "化妆品", "超级品牌")
_STRATEGIC_GROWTH_KW = (
    "AI芯片", "AI 芯片", "智能芯片", "算力", "半导体", "先进封装", "晶圆", "创新药", "国产替代",
)
_CYCLE_KW = ("航运", "海运", "养殖", "生猪", "饲养", "有色", "煤炭", "石油", "钢铁",
             "化工", "化纤", "造纸", "玻璃", "水泥", "港口", "锂", "稀土", "资源")
_CAPACITY_KW = ("电池", "锂电", "光伏", "元件", "电子化学", "储能", "PCB", "印制电路板",
                "算力", "IT服务", "面板", "半导体设备")
_BANK_KW = ("银行", "城商行", "农商行")
_CONTRACT_MFG_KW = ("代工", "组装", "精密制造", "消费电子", "EMS", "ODM", "电子制造", "客户集中")




def compute_clean_dividend(raw_data: dict, price: Optional[float] = None,
                           annual: Optional[list] = None, np_ttm: Optional[float] = None) -> dict:
    """V4.2 清洗股息率：严控分红年份时效性，根治“陈旧分红÷暴跌现价”幽灵高股息。

    规则：
    - latest_fy 为最新已披露年报年份；仅当年报期有分红记录时采用该年 DPS；
    - 年报期无分红时，仅在年报刚披露 60 天内 + 近 370 天确有实际除息 + 最新年度及 TTM 归母均 >0 时临时回退 trailing；
    - 其余一律判定最新财年已停分红 annual_dps=0 / dividend_yield=0，绝不回退抓取更早年度陈旧分红；
    - 当期 np_ttm<=0 且近 370 天无实际除息：强制股息率 0 并标 dividendSuspended=True。
    """
    raw = raw_data if isinstance(raw_data, dict) else {}
    q = raw.get("quote") or {}
    dividend = raw.get("dividend") or []
    fin = raw.get("finance") or {}
    if annual is None:
        annual = fin.get("annual") or []
    if price is None:
        price = _f(q.get("price"))
    if np_ttm is None:
        np_ttm = _f((fin.get("ttm") or {}).get("net_profit"))
    quote_y = _f(q.get("dividend_yield"))
    annual_dps = None
    dividend_suspended = False
    trailing_cash = 0.0
    trailing_used = False
    interim_dps_cur_year = None
    if dividend:
        cutoff = date.today() - timedelta(days=370)
        by_year: dict[int, float] = {}
        for rec in dividend:
            if not isinstance(rec, dict):
                continue
            cash10 = _f(rec.get("cash_div_per_10"))
            if not cash10 or cash10 <= 0:
                continue
            cash_ps = cash10 / 10.0
            date_s = str(rec.get("date") or rec.get("ex_date") or "")[:10]
            try:
                y = int(date_s[:4])
                if 1990 < y <= date.today().year:
                    by_year[y] = by_year.get(y, 0.0) + cash_ps
            except Exception:  # noqa: BLE001
                pass
            ex = str(rec.get("ex_date") or "")[:10]
            if ex:
                try:
                    if date.fromisoformat(ex) >= cutoff:
                        trailing_cash += cash_ps
                        trailing_used = True
                except ValueError:
                    pass
        latest_fy = None
        last_row = None
        for a in (annual or []):
            py = str((a or {}).get("period") or "")[:4]
            if py.isdigit():
                yy = int(py)
                if latest_fy is None or yy > latest_fy:
                    latest_fy = yy
                    last_row = a
        if latest_fy is None:
            latest_fy = date.today().year - 1 if date.today().month >= 6 else date.today().year - 2
            last_row = (annual or [{}])[0] if annual else {}
        # 兼容仅给 ex_date 的分红记录：除息年 = 财年 + 1 时归属该最近财年（如 2026-06 派发 2025 年度分红）
        if latest_fy and by_year.get(latest_fy, 0) <= 0:
            for rec in dividend:
                if not isinstance(rec, dict) or rec.get("date"):
                    continue
                cash10 = _f(rec.get("cash_div_per_10"))
                ex = str(rec.get("ex_date") or "")[:10]
                if cash10 and cash10 > 0 and ex[:4].isdigit() and int(ex[:4]) == int(latest_fy) + 1:
                    by_year[latest_fy] = by_year.get(latest_fy, 0.0) + cash10 / 10.0
        latest_fy_np = _f((last_row or {}).get("net_profit"))
        if latest_fy_np is None:
            for a in (annual or []):
                if str((a or {}).get("period") or "")[:4] == str(latest_fy):
                    latest_fy_np = _f((a or {}).get("net_profit"))
                    break
        if by_year.get(latest_fy, 0) > 0:
            annual_dps = round(by_year[latest_fy], 4)
        else:
            notice_date = None
            for k in ("notice_date", "disclose_date", "ann_date", "publish_date"):
                ds = str((last_row or {}).get(k) or "")[:10]
                if ds:
                    try:
                        notice_date = date.fromisoformat(ds)
                        break
                    except ValueError:
                        pass
            if notice_date is None:
                try:
                    notice_date = date(int(latest_fy) + 1, 4, 30)
                except Exception:  # noqa: BLE001
                    notice_date = None
            window_ok = bool(notice_date and 0 <= (date.today() - notice_date).days <= 60)
            if (window_ok and trailing_used and latest_fy_np is not None and latest_fy_np > 0
                    and np_ttm is not None and np_ttm > 0):
                annual_dps = round(trailing_cash, 4)
            else:
                annual_dps = 0.0
                dividend_suspended = True
        cur_year = date.today().year
        if cur_year > latest_fy and by_year.get(cur_year, 0) > 0:
            interim_dps_cur_year = round(by_year[cur_year], 4)
        if np_ttm is not None and np_ttm <= 0:
            # 全池体检硬门槛 RF4=0：当期 TTM 亏损，无论是否有历史/近期除息记录，一律清洗股息率为 0 并标停分红
            annual_dps = 0.0
            dividend_suspended = True
            div_yield = 0.0
        elif annual_dps is not None:
            if annual_dps <= 0:
                div_yield = 0.0
            elif price and price > 0:
                div_yield = round(annual_dps / price * 100.0, 2)
            else:
                div_yield = quote_y
        else:
            div_yield = quote_y
    else:
        if np_ttm is not None and np_ttm <= 0:
            div_yield = 0.0
            dividend_suspended = True
        else:
            div_yield = quote_y
    return {
        "dividend_yield": div_yield,
        "annual_dps": annual_dps,
        "dividend_suspended": bool(dividend_suspended),
        "trailing_cash": round(trailing_cash, 4),
        "trailing_used": bool(trailing_used),
        "interim_dps_cur_year": interim_dps_cur_year,
        "latest_fy": latest_fy if dividend else None,
    }


def _f(v) -> Optional[float]:
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _l(v) -> list:
    return v if isinstance(v, list) else []


def _annual_rows(fin: dict) -> list[dict]:
    rows = [a for a in _l(fin.get("annual")) if isinstance(a, dict)]
    rows.sort(key=lambda a: str(a.get("period") or ""), reverse=True)
    return rows


def _yoy_from_annual(rows: list[dict], key: str) -> list[float]:
    """从年度数组取同比：优先字段 net_profit_yoy/revenue_yoy，缺失时由相邻年度计算。"""
    vals: list[float] = []
    yoy_key = "net_profit_yoy" if key == "net_profit" else "revenue_yoy"
    for i, row in enumerate(rows[:4]):
        v = _f(row.get(yoy_key))
        if v is None and i + 1 < len(rows):
            cur, prev = _f(row.get(key)), _f(rows[i + 1].get(key))
            if cur is not None and prev is not None and prev > 0:
                v = (cur / prev - 1.0) * 100.0
        if v is not None:
            vals.append(v)
    return vals


@dataclass
class StockProfile:
    code: str
    name: str
    industry: str
    industry_text: str
    facts: dict
    derived: dict
    coverage: dict
    gaps: list[str]
    available_fields: set[str]
    raw_data: dict = field(repr=False, default_factory=dict)

    def has(self, field_id: str) -> bool:
        return field_id in self.available_fields

    def get(self, field_id: str, default=None):
        """按点路径读取 derived/facts（例如 finance.ttm.net_profit）。"""
        cur: Any = {"facts": self.facts, "derived": self.derived}.get(
            field_id.split(".")[0], None)
        if cur is None:
            return default
        for part in field_id.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def to_prompt_summary(self) -> str:
        d = self.derived
        lines = [
            f"【底座画像】{self.name}({self.code}) 行业：{self.industry}；看点行业：{self.industry_text}",
            f"- 行情：价 {d.get('price')} 元，市值 {d.get('market_cap')} 亿，PE {d.get('pe_ttm')}，PB {d.get('pb')}",
            f"- TTM：营收 {d.get('ttm_revenue')} 亿，归母净利 {d.get('ttm_net_profit')} 亿，净利率 {d.get('ttm_net_margin')}%",
            f"- 年度：{self.coverage.get('annual_years')} 年；近3年利润同比 {d.get('annual_profit_yoy')}；利润稳定={d.get('profit_stable')}",
            f"- 负债：资产负债率 {d.get('debt_ratio')}%，有息负债 {d.get('interest_bearing_debt')} 亿，"
            f"有息/(总负债−合同负债)={d.get('interest_bearing_ratio_eff')}",
            f"- 现金流：FCF {d.get('fcf')} 亿；capex/营收 {d.get('capex_to_revenue')}",
            f"- 股息率 {d.get('dividend_yield')}%，近12月每股分红合计 {d.get('annual_dps')} 元",
            f"- 利润锚失效={d.get('profit_anchor_broken')}；周期位置={d.get('cycle_position')}；"
            f"资本密集={d.get('capital_intensive')}；产能扩张={d.get('capex_expansion')}",
            f"- 缺口：{self.gaps or '无'}",
        ]
        return "\n".join(lines)

    def to_cache_key(self) -> str:
        parts = [self.code]
        try:
            from .fingerprint import compute_data_fingerprint
            fp = compute_data_fingerprint(self.raw_data)
            if isinstance(fp, str):
                parts.append(fp)
            elif isinstance(fp, dict):
                parts.append(str(fp.get("hash") or fp))
        except Exception:
            pass
        return "|".join(parts)


def compute_peer_medians(peer_data, exclude_name: str = "") -> dict:
    """同业 PE/PB 中位数（单一口径）：只取 0<PE<200、0<PB<50 的有效样本，剔除本股。"""
    pes, pbs = [], []
    for p in _l(peer_data):
        if not isinstance(p, dict):
            continue
        if exclude_name and str(p.get("name") or "").strip() == exclude_name:
            continue
        v = _f(p.get("pe_ttm") if p.get("pe_ttm") is not None else p.get("pe"))
        if v is not None and 0 < v < 200:
            pes.append(v)
        b = _f(p.get("pb"))
        if b is not None and 0 < b < 50:
            pbs.append(b)
    return {"pe": (round(statistics.median(pes), 2) if pes else None),
            "pb": (round(statistics.median(pbs), 2) if pbs else None),
            "n": len(pes)}


def build_profile(raw_data: dict, peer_data: Optional[list] = None) -> StockProfile:
    raw = raw_data if isinstance(raw_data, dict) else {}
    quote = _d(raw.get("quote"))
    profile = _d(raw.get("profile"))
    fin = _d(raw.get("finance"))
    ttm = _d(fin.get("ttm"))
    balance = [b for b in _l(fin.get("balance")) if isinstance(b, dict)]
    b0 = balance[0] if balance else {}
    cf = [c for c in _l(fin.get("cashflow")) if isinstance(c, dict)]
    c0 = cf[0] if cf else {}
    annual = _annual_rows(fin)
    income = [i for i in _l(fin.get("income")) if isinstance(i, dict)]
    income.sort(key=lambda i: str(i.get("period") or ""), reverse=True)
    segments = [s for s in _l(raw.get("segments")) if isinstance(s, dict)]
    dividend = [d for d in _l(raw.get("dividend")) if isinstance(d, dict)]
    forecast = [f for f in _l(raw.get("forecast")) if isinstance(f, dict)]
    vh = _d(raw.get("valuation_history"))
    pb_h = _d(vh.get("pb_mrq"))
    pe_h = _d(vh.get("pe_ttm"))
    macro = _d(raw.get("macro"))
    hl = _d(raw.get("highlight"))

    industry = str(profile.get("industry") or "")
    extra = []
    for k in ("industry_l3", "concept_top"):
        for v in _l(hl.get(k)):
            if v:
                extra.append(str(v))
    for v in _l(profile.get("sectors")):
        if v:
            extra.append(str(v))
    industry_text = industry + (" " + " ".join(extra) if extra else "")
    consumer = any(k in industry_text for k in _CONSUMER_BRAND_KW)
    strategic = any(k in industry_text for k in _STRATEGIC_GROWTH_KW)

    price = _f(quote.get("price"))
    mcap = _f(quote.get("market_cap"))
    shares = _f(quote.get("total_shares"))
    if mcap is None and price and shares:
        mcap = price * shares
    pe = _f(quote.get("pe_ttm"))
    pb = _f(quote.get("pb"))
    np_ttm, rev_ttm = _f(ttm.get("net_profit")), _f(ttm.get("revenue"))
    net_margin = (np_ttm / rev_ttm * 100.0) if (np_ttm is not None and rev_ttm and rev_ttm > 0) else None
    equity = _f(b0.get("parent_equity"))
    roe_ttm = (np_ttm / equity * 100.0) if (np_ttm is not None and equity and equity > 0) else None
    if roe_ttm is None and income and _f(income[0].get("roe")) is not None:
        roe_ttm = _f(income[0].get("roe"))

    # 年度口径增长/稳定性（优先 finance.annual 的 10 年，而非 6 期 income）
    annual_nps = [x for x in (_f(a.get("net_profit")) for a in annual) if x is not None]
    annual_profit_yoy = _yoy_from_annual(annual, "net_profit")
    annual_rev_yoy = _yoy_from_annual(annual, "revenue")
    latest_profit_yoy = annual_profit_yoy[0] if annual_profit_yoy else None
    latest_rev_yoy = annual_rev_yoy[0] if annual_rev_yoy else None
    if latest_profit_yoy is None:
        for row in income[:4]:
            v = _f(row.get("net_profit_yoy"))
            if v is not None:
                latest_profit_yoy = v
                break
    if latest_rev_yoy is None:
        for row in income[:4]:
            v = _f(row.get("revenue_yoy"))
            if v is not None:
                latest_rev_yoy = v
                break
    stable_vals = annual_profit_yoy[:3] if len(annual_profit_yoy) >= 2 else [
        x for x in (_f(i.get("net_profit_yoy")) for i in income[:4]) if x is not None][:3]
    profit_stable = bool(stable_vals) and all(abs(v) < 20 for v in stable_vals)
    consecutive_positive = 0
    for x in annual_nps:
        if x > 0:
            consecutive_positive += 1
        else:
            break
    recent4 = annual_nps[:4]
    recent4_pos = [x for x in recent4 if x > 0]
    median_annual_np = statistics.median(annual_nps) if annual_nps else None

    # 负债/有息
    total_liab = _f(b0.get("total_liabilities"))
    contract_liab = _f(b0.get("contract_liab")) or 0.0
    ib_fields = ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y")
    ib_vals = [_f(b0.get(k)) for k in ib_fields]
    ib_known = any(v is not None for v in ib_vals)
    ib = sum(v for v in ib_vals if v is not None) if ib_known else None
    effective_liab = (total_liab - contract_liab) if (total_liab and total_liab > contract_liab) else total_liab
    ib_ratio_raw = (ib / total_liab) if (ib is not None and total_liab and total_liab > 0) else None
    ib_ratio_eff = (ib / effective_liab) if (ib is not None and effective_liab and effective_liab > 0) else None
    op_liab_dominant = bool(ib_ratio_eff is not None and ib_ratio_eff < 0.35)
    # 地产开发类：合同负债大、经营负债为主，但作者万科案例仍走含债PE
    try:
        from .method_routing import is_developer_industry
        is_developer = is_developer_industry(industry, hl.get("industry_l3"))
    except Exception:
        is_developer = any(k in str(industry) for k in ("房地产", "地产"))

    # 现金流/资本
    capex, fcf = _f(c0.get("capex")), _f(c0.get("fcf"))
    capex_to_rev = (capex / rev_ttm * 100.0) if (capex is not None and rev_ttm and rev_ttm > 0) else None
    ta = _f(b0.get("total_assets"))
    fixed_asset = _f(b0.get("fixed_asset")) or 0.0
    cip = _f(b0.get("cip")) or 0.0
    inventory = _f(b0.get("inventory")) or 0.0
    receivables = _f(b0.get("accounts_receivable") if b0.get("accounts_receivable") is not None else b0.get("accounts_rece")) or 0.0
    fa_cip = fixed_asset + cip
    heavy_ratio = (fa_cip / ta * 100.0) if (ta and ta > 0) else None
    hard_asset_ratio = ((fa_cip + inventory) / ta * 100.0) if (ta and ta > 0) else None
    current_gm = None
    for row in income[:1]:
        current_gm = _f(row.get("gross_margin"))
    desc_text = str(hl.get("describe") or "") + " " + " ".join(str(x) for x in _l(hl.get("industry_l3")))
    contract_mfg_hits = [k for k in _CONTRACT_MFG_KW if k in (industry_text + " " + desc_text)]
    contract_mfg = bool(contract_mfg_hits) and (current_gm is not None and current_gm <= 22.0)
    contract_mfg_score = round(
        (len(contract_mfg_hits) * 0.5)
        + (1.0 if contract_mfg else 0.0)
        + (0.5 if (current_gm is not None and current_gm < 15.0) else 0.0),
        2,
    )
    # 资产底资格：必须有足够硬的固定资产/在建/库存，排除轻资产软件/服务/高 PB 亏损股
    liquidation_eligible = bool(
        hard_asset_ratio is not None and hard_asset_ratio >= 25.0
        and (fa_cip + inventory) > 0 and not consumer
    )
    capacity_driven = any(k in industry_text for k in _CAPACITY_KW)
    resource_cycle = any(k in industry_text for k in _CYCLE_KW)
    # 同业 PE/PB 中位数（fetch_all 不含 peers，可由调用方传入）；口径与 batch_runner.apply_peer_fields 共用
    _pm = compute_peer_medians(peer_data)
    peer_pe_median = _pm.get("pe")

    # 股息率/分红（V4.2：严格清洗陈旧分红，杜绝停分红股出现幽灵高股息）
    _dq = compute_clean_dividend(raw_data, price=price, annual=annual, np_ttm=np_ttm)
    div_yield = _f(_dq.get("dividend_yield"))
    annual_dps = _dq.get("annual_dps")
    dividend_suspended = bool(_dq.get("dividend_suspended"))
    interim_dps_cur_year = _dq.get("interim_dps_cur_year")
    if annual_dps and shares:
        annual_dividend_total = annual_dps * shares
    elif div_yield is not None and mcap:
        annual_dividend_total = div_yield / 100.0 * mcap
    else:
        annual_dividend_total = None

    # 周期位置
    cycle_position = "mid"
    if np_ttm is not None and median_annual_np and median_annual_np > 0:
        if np_ttm >= median_annual_np * 1.25:
            cycle_position = "high"
        elif np_ttm <= median_annual_np * 0.75:
            cycle_position = "low"

    # 分部
    seg_sig = [s for s in segments if (_f(s.get("revenue_pct")) or 0) >= 10]
    seg_gms = [_f(s.get("gross_margin")) for s in seg_sig if _f(s.get("gross_margin")) is not None]
    seg_spread = (max(seg_gms) - min(seg_gms)) if len(seg_gms) >= 2 else None
    seg_profit_fields = ("net_profit", "profit", "segment_profit", "operating_profit")
    segment_profit_available = any(any(s.get(k) is not None for k in seg_profit_fields) for s in seg_sig)
    seg_max_share = max(((_f(s.get("revenue_pct")) or 0.0) for s in seg_sig), default=None)
    payout_ratio = None
    if annual_dps and annual_nps:
        # 优先用最近完整年度归母净利作分母
        latest_np = annual_nps[0]
        if latest_np and latest_np > 0 and shares:
            payout_ratio = round(annual_dps * shares / latest_np * 100.0, 2)

    # 复用 method_routing 的公共判断（独立函数，不依赖 classify）
    try:
        from .method_routing import profit_anchor_status, capex_expansion_evidence, is_capital_intensive
        pa = profit_anchor_status(raw)
        exp_ok, exp_ev = capex_expansion_evidence(raw)
        capital_intensive = is_capital_intensive(raw)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"profile: method_routing 指标计算失败: {e}")
        pa = {"broken": False, "reasons": []}
        exp_ok, exp_ev, capital_intensive = False, "", False

    # 事件线索：公告/业绩预告/新闻/stage0 中的强事件词（C5 催化型）
    import json as _json
    _event_blob = (
        _json.dumps(raw.get("forecast", []), ensure_ascii=False)
        + _json.dumps(raw.get("news", []), ensure_ascii=False)
        + _json.dumps(raw.get("stage0_events", []), ensure_ascii=False)
    )
    _event_kw = ("重大资产重组", "重组", "收购", "借壳", "中标", "重大合同",
                 "新产品", "新品发布", "获批", "投产", "量产")
    event_hint = any(k in _event_blob for k in _event_kw)

    derived = {
        "price": price, "market_cap": mcap, "total_shares": shares, "pe_ttm": pe, "pb": pb,
        "eps_ttm": _f(ttm.get("eps")), "bps": _f(quote.get("bps")),
        "ttm_net_profit": np_ttm, "ttm_revenue": rev_ttm, "ttm_net_margin": round(net_margin, 2) if net_margin is not None else None,
        "parent_equity": equity, "roe_ttm": round(roe_ttm, 2) if roe_ttm is not None else None,
        "annual_years": len(annual), "annual_net_profits": annual_nps[:10],
        "median_annual_net_profit": median_annual_np,
        "recent4_positive_net_profits": recent4_pos,
        "recent4_positive_avg": round(statistics.mean(recent4_pos), 2) if recent4_pos else None,
        "annual_profit_yoy": annual_profit_yoy[:4], "annual_revenue_yoy": annual_rev_yoy[:4],
        "profit_growth": latest_profit_yoy, "revenue_growth": latest_rev_yoy,
        "profit_stable": profit_stable, "consecutive_positive_years": consecutive_positive,
        "debt_ratio": _f(b0.get("debt_ratio")), "total_liabilities": total_liab,
        "contract_liab": contract_liab, "monetary_funds": _f(b0.get("monetary_funds")),
        "interest_bearing_debt": ib, "interest_bearing_ratio_raw": round(ib_ratio_raw, 3) if ib_ratio_raw is not None else None,
        "interest_bearing_ratio_eff": round(ib_ratio_eff, 3) if ib_ratio_eff is not None else None,
        "op_liab_dominant": op_liab_dominant, "is_developer": is_developer,
        "developer_flag": is_developer,
        "net_debt": round((ib - (_f(b0.get("monetary_funds")) or 0.0)), 2) if ib is not None else None,
        "debt_repay_years": round(ib / np_ttm, 2) if (ib is not None and np_ttm and np_ttm > 0) else None,
        "net_debt_to_profit": round((ib - (_f(b0.get("monetary_funds")) or 0.0)) / np_ttm, 2)
        if (ib is not None and np_ttm and np_ttm > 0) else None,
        "minority_equity": _f(b0.get("minority_equity")), "other_equity_tool": _f(b0.get("other_equity_tool")),
        "inventory": _f(b0.get("inventory")), "accounts_receivable": receivables if receivables else None,
        "notes_receivables": _f(b0.get("notes_receivables")), "trading_fin_assets": _f(b0.get("trading_fin_assets")),
        "goodwill": _f(b0.get("goodwill")), "intangible_asset": _f(b0.get("intangible_asset")),
        "long_equity_invest": _f(b0.get("long_equity_invest")),
        "fixed_asset": _f(b0.get("fixed_asset")), "cip": _f(b0.get("cip")),
        "ocf": _f(c0.get("ocf")), "capex": capex, "fcf": fcf, "capex_to_revenue": round(capex_to_rev, 2) if capex_to_rev is not None else None,
        "fixed_plus_cip_ratio": round(heavy_ratio, 2) if heavy_ratio is not None else None,
        "hard_asset_ratio": round(hard_asset_ratio, 2) if hard_asset_ratio is not None else None,
        "liquidation_eligible": liquidation_eligible,
        "dividend_yield": round(div_yield, 2) if div_yield is not None else None,
        "annual_dps": annual_dps, "annual_dividend_total": round(annual_dividend_total, 2) if annual_dividend_total else None,
        "payout_ratio": payout_ratio, "dividend_records": len(dividend),
        "dividend_suspended": dividend_suspended,
        "interim_dps_cur_year": interim_dps_cur_year,
        "gross_margin": round(current_gm, 2) if current_gm is not None else None,
        "contract_mfg": contract_mfg, "contract_mfg_score": contract_mfg_score,
        "contract_mfg_hits": contract_mfg_hits,
        "capacity_driven": capacity_driven, "resource_cycle": resource_cycle,
        "peer_pe_median": round(peer_pe_median, 2) if peer_pe_median is not None else None,
        "yield_10y": _f(macro.get("yield_10y")), "macro_date": macro.get("date"),
        "pb_history": {"median": _f(pb_h.get("median")), "p10": _f(pb_h.get("p10")),
                       "p90": _f(pb_h.get("p90")), "min": _f(pb_h.get("min")),
                       "trading_days": vh.get("trading_days"), "short_history": bool(vh.get("short_history"))},
        "pe_history": {"median": _f(pe_h.get("median")), "p10": _f(pe_h.get("p10")),
                       "p90": _f(pe_h.get("p90")), "trading_days": vh.get("trading_days")},
        "cycle_position": cycle_position,
        "profit_anchor_broken": bool(pa.get("broken")), "profit_anchor_reasons": pa.get("reasons") or [],
        "capex_expansion": bool(exp_ok), "capex_expansion_evidence": exp_ev,
        "capital_intensive": bool(capital_intensive),
        "segment_count": len(seg_sig), "segment_gross_margin_spread": round(seg_spread, 2) if seg_spread is not None else None,
        "segment_max_revenue_share": round(seg_max_share, 2) if seg_max_share is not None else None,
        "segment_profit_available": bool(segment_profit_available),
        "consumer_brand": consumer, "strategic_growth": strategic,
        "event_hint": event_hint,
        "industry_keywords_hit": {
            "cycle": resource_cycle,
            "capacity": capacity_driven,
            "bank": (("银行" in industry and "非银" not in industry and "非银行" not in industry)
                     or any("银行" in str(x) and "非银" not in str(x) and "非银行" not in str(x)
                            for x in _l(hl.get("industry_l3")))),
        },
        "peers": peer_data or [],
    }
    derived["derived_sources"] = {
        "ttm_net_profit": "finance.ttm", "annual_net_profits": "finance.annual",
        "parent_equity": "finance.balance[0]", "annual_dps": "dividend(按报告期年度汇总)",
        "yield_10y": "macro.yield_10y", "pb_history": "valuation_history.pb_mrq",
        "peer_pe_median": "peer_data", "payout_ratio": "annual_dps×shares÷最近年度归母净利",
    }

    def avail(fid: str, ok: bool):
        if ok:
            available_fields.add(fid)

    available_fields: set[str] = set()
    avail("quote.price", bool(price))
    avail("quote.market_cap", bool(mcap))
    avail("quote.total_shares", bool(shares))
    avail("quote.pe_ttm", pe is not None)
    avail("quote.pb", pb is not None)
    avail("finance.ttm.net_profit", np_ttm is not None)
    avail("finance.ttm.revenue", rev_ttm is not None)
    avail("finance.annual.net_profit", bool(annual_nps))
    avail("finance.balance.parent_equity", equity is not None and equity > 0)
    avail("finance.balance.debt_ratio", _f(b0.get("debt_ratio")) is not None)
    avail("finance.balance.total_liabilities", total_liab is not None)
    avail("finance.balance.contract_liab", contract_liab > 0)
    avail("finance.balance.monetary_funds", _f(b0.get("monetary_funds")) is not None)
    avail("finance.balance.interest_bearing_debt", ib_known)
    avail("finance.cashflow.fcf", fcf is not None)
    avail("finance.cashflow.capex", capex is not None)
    avail("finance.balance.cip", _f(b0.get("cip")) is not None)
    avail("finance.balance.inventory", _f(b0.get("inventory")) is not None)
    avail("finance.balance.accounts_receivable", _f(b0.get("accounts_receivable")) is not None)
    avail("finance.balance.fixed_asset", _f(b0.get("fixed_asset")) is not None)
    avail("peer_pe", peer_pe_median is not None)
    avail("segments.net_profit", segment_profit_available)
    avail("macro.yield_10y", _f(macro.get("yield_10y")) is not None)
    avail("dividend", bool(dividend))
    avail("segments", bool(segments))
    avail("segments.gross_margin", bool(seg_gms))
    avail("forecast", bool(forecast))
    avail("valuation_history.pb_mrq", _f(pb_h.get("median")) is not None)
    avail("valuation_history.pe_ttm", _f(pe_h.get("median")) is not None)
    avail("highlight.describe", bool(hl.get("describe")))
    avail("highlight.industry_l3", bool(hl.get("industry_l3")))
    avail("highlight", bool(hl))

    gaps: list[str] = []
    if not price:
        gaps.append("quote.price 缺失")
    if not mcap:
        gaps.append("quote.market_cap 缺失")
    if len(annual) < 3:
        gaps.append("近3年年度财务")
    if not dividend:
        gaps.append("分红记录")
    if not segments:
        gaps.append("分部收入/毛利率")
    elif not seg_gms:
        gaps.append("分部毛利率")
    if not forecast:
        gaps.append("业绩预告/经营指引")
    if not ib_known:
        gaps.append("有息负债明细")
    if not (hl.get("describe") or hl.get("industry_l3")):
        gaps.append("同花顺看点/主营")
    if _f(pb_h.get("median")) is None:
        gaps.append("历史估值分位(PB)")
    if vh.get("short_history"):
        gaps.append("历史估值样本不足1年")
    if _f(macro.get("yield_10y")) is None:
        gaps.append("10年期国债收益率")
    if not cf:
        gaps.append("现金流数据")

    coverage = {
        "price": bool(price), "market_cap": bool(mcap), "income_periods": len(income),
        "annual_years": len(annual), "balance_rows": len(balance), "cashflow_rows": len(cf),
        "segments_count": len(segments), "segment_gross_margin": bool(seg_gms),
        "dividend_count": len(dividend), "forecast_count": len(forecast),
        "history_days": vh.get("trading_days"), "short_history": bool(vh.get("short_history")),
        "macro_yield": _f(macro.get("yield_10y")) is not None,
        "highlight_l3": bool(hl.get("industry_l3")),
        "fetch_errors": _l(raw.get("_fetch_errors")),
        "peer_count": len(peer_data or []),
    }

    facts = {
        "quote": quote, "profile": profile, "finance": fin, "segments": segments,
        "dividend": dividend, "forecast": forecast, "valuation_history": vh,
        "macro": macro, "highlight": hl, "fetch_errors": _l(raw.get("_fetch_errors")),
    }
    return StockProfile(
        code=str(raw.get("code") or ""), name=str(raw.get("name") or quote.get("name") or ""),
        industry=industry, industry_text=industry_text, facts=facts, derived=derived,
        coverage=coverage, gaps=gaps, available_fields=available_fields, raw_data=raw,
    )
