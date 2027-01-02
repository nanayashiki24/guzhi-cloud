# -*- coding: utf-8 -*-
"""财务数据：公开财务数据接口（无鉴权，云端/Actions 可达）

接口地址由 endpoints 配置注入，不在仓库保存地址常量。
主要指标 reportName=RPT_F10_FINANCE_MAINFINADATA
字段（实测 600519）：
  REPORT_DATE / REPORT_TYPE（季报/中报/三季报/年报）/ NOTICE_DATE
  EPSJB 基本每股收益 / BPS 每股净资产 / MGJYXJJE 每股经营现金流
  TOTALOPERATEREVE 营业总收入、MLR 毛利、PARENTNETPROFIT 归母净利
  KCFJCXSYJLR 扣非归母净利
  TOTALOPERATEREVETZ 营收同比%、PARENTNETPROFITTZ 归母净利同比%、KCFJCXSYJLRTZ 扣非同比%
  XSMLL 销售毛利率%、XSJLL 销售净利率%、ROEJQ 加权ROE、ZCFZL 资产负债率%
  TOTAL_ASSETS_PK 总资产、TOTAL_EQUITY_PK 股东权益、NETCASH_OPERATE_PK 经营现金流净额
  TOTAL_SHARE 总股本(股)、A_FREE_SHARE 流通A股(股)、ROIC 投入资本回报率

注：均为「年初至报告期末」累计口径。
"""
from __future__ import annotations

import logging

from .common import get_json, make_session, safe_float
from ..endpoints import require

logger = logging.getLogger(__name__)

REPORT = "RPT_F10_FINANCE_MAINFINADATA"

BAL_COMMON = ("SECUCODE,REPORT_DATE,TOTAL_ASSETS,TOTAL_LIABILITIES,TOTAL_EQUITY,"
              "TOTAL_PARENT_EQUITY,MINORITY_EQUITY,OTHER_EQUITY_TOOL,SHARE_CAPITAL")
BAL_GENERAL_EXTRA = ("ACCOUNTS_RECE,INVENTORY,FIXED_ASSET,CIP,SHORT_LOAN,LONG_LOAN,"
                     "BOND_PAYABLE,LEASE_LIAB,NONCURRENT_LIAB_1YEAR,NOTE_ACCOUNTS_RECE,"
                     "NOTE_ACCOUNTS_PAYABLE,ACCOUNTS_PAYABLE,NOTE_RECE,GOODWILL,INTANGIBLE_ASSET,"
                     "LONG_EQUITY_INVEST,TRADE_FINASSET_NOTFVTPL,TRADE_FINASSET,FINANCE_RECE,"
                     "OTHER_RECE")
# 四类资产负债表：一般企业 G / 银行 B / 保险 I / 证券 S。银行/保险/券商
# 没有 GBALANCE 数据（只取 G 会静默失败并退化为 BPS×股本，导致归母权益少算永续债等）。
BAL_REPORTS = (
    ("RPT_F10_FINANCE_GBALANCE", BAL_COMMON + ",MONETARYFUNDS,CONTRACT_LIAB," + BAL_GENERAL_EXTRA),
    ("RPT_F10_FINANCE_BBALANCE", BAL_COMMON),
    ("RPT_F10_FINANCE_IBALANCE", BAL_COMMON),
    ("RPT_F10_FINANCE_SBALANCE", BAL_COMMON),
)

COLUMNS = ("SECUCODE,REPORT_DATE,REPORT_TYPE,NOTICE_DATE,EPSJB,EPSKCJB,BPS,MGJYXJJE,"
           "TOTALOPERATEREVE,MLR,PARENTNETPROFIT,KCFJCXSYJLR,TOTALOPERATEREVETZ,"
           "PARENTNETPROFITTZ,KCFJCXSYJLRTZ,ROEJQ,XSJLL,XSMLL,ZCFZL,"
           "TOTAL_ASSETS_PK,TOTAL_EQUITY_PK,NETCASH_OPERATE_PK,TOTAL_SHARE,"
           "A_FREE_SHARE,ROIC")


def secucode(code: str, market: str) -> str:
    """600519 + sh → 600519.SH"""
    if market == "bj":
        return f"{code}.BJ"
    return f"{code}.{'SH' if market == 'sh' else 'SZ'}"


def _bal_num(row: dict, key: str):
    v = safe_float(row.get(key))
    return round(v / 1e8, 4) if v is not None else None


def fetch_balance(code: str, market: str, num_periods: int = 6,
                  session=None) -> dict[str, dict]:
    """资产负债表（亿元）：归母权益/少数股东权益/其他权益工具/货币资金/合同负债

    注意：不能用 BPS×总股本 推算归母权益——BPS 会扣除其他权益工具（永续债/优先股）。
    实测 002307 2026Q3：BPS 2.371×16.49亿股=39.09亿，但实际归母权益 52.99亿
    （其中其他权益工具 13.90亿），差额 13.9亿；必须直接读 TOTAL_PARENT_EQUITY。
    """
    s = session or make_session()
    rows = []
    for report, cols in BAL_REPORTS:
        params = {
            "reportName": report,
            "columns": cols,
            "filter": f'(SECUCODE="{secucode(code, market)}")',
            # 拉取更多历史行供近10年年度趋势使用；输出 income/quarterly 仍取最近 num_periods 期
        "pageSize": max(num_periods * 12, 120),
            "pageNumber": 1,
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
        }
        d = get_json(s, require("finance_api_url"), params=params)
        rows = ((d or {}).get("result") or {}).get("data") or []
        if rows:
            break
    out: dict[str, dict] = {}
    for r in rows:
        p = str(r.get("REPORT_DATE") or "")[:10]
        if not p or p in out:
            continue
        out[p] = {
            "total_assets": _bal_num(r, "TOTAL_ASSETS"),
            "total_liabilities": _bal_num(r, "TOTAL_LIABILITIES"),
            "total_equity": _bal_num(r, "TOTAL_EQUITY"),
            "parent_equity": _bal_num(r, "TOTAL_PARENT_EQUITY"),
            "minority_equity": _bal_num(r, "MINORITY_EQUITY"),
            "other_equity_tool": _bal_num(r, "OTHER_EQUITY_TOOL"),
            "monetary_funds": _bal_num(r, "MONETARYFUNDS"),
            "contract_liab": _bal_num(r, "CONTRACT_LIAB"),
            "shares": _bal_num(r, "SHARE_CAPITAL"),
            "accounts_rece": _bal_num(r, "ACCOUNTS_RECE"),
            "accounts_receivable": _bal_num(r, "ACCOUNTS_RECE"),
            "notes_receivables": _bal_num(r, "NOTE_RECE"),
            "receivables_financing": _bal_num(r, "FINANCE_RECE"),
            "other_receivables": _bal_num(r, "OTHER_RECE"),
            "goodwill": _bal_num(r, "GOODWILL"),
            "intangible_asset": _bal_num(r, "INTANGIBLE_ASSET"),
            "long_equity_invest": _bal_num(r, "LONG_EQUITY_INVEST"),
            "trading_fin_assets": (_bal_num(r, "TRADE_FINASSET_NOTFVTPL")
                                   if _bal_num(r, "TRADE_FINASSET_NOTFVTPL") is not None
                                   else _bal_num(r, "TRADE_FINASSET")),
            "inventory": _bal_num(r, "INVENTORY"),
            "fixed_asset": _bal_num(r, "FIXED_ASSET"),
            "cip": _bal_num(r, "CIP"),
            "short_loan": _bal_num(r, "SHORT_LOAN"),
            "long_loan": _bal_num(r, "LONG_LOAN"),
            "bond_payable": _bal_num(r, "BOND_PAYABLE"),
            "lease_liab": _bal_num(r, "LEASE_LIAB"),
            "current_liab_1y": _bal_num(r, "NONCURRENT_LIAB_1YEAR"),
            "accounts_payable": _bal_num(r, "ACCOUNTS_PAYABLE"),
        }
        if len(out) >= max(num_periods, 14):
            break
    return out


def fetch_cashflow_detail(code: str, market: str, num_periods: int = 6,
                          session=None) -> dict[str, dict]:
    """现金流量表补充：资本开支（购建固定/无形资产支付的现金）、FCF 等。"""
    s = session or make_session()
    reports = (
        ("RPT_F10_FINANCE_GCASHFLOW", "SECUCODE,REPORT_DATE,NETCASH_OPERATE,CONSTRUCT_LONG_ASSET,NETCASH_INVEST,NETCASH_FINANCE"),
        ("RPT_F10_FINANCE_BCASHFLOW", "SECUCODE,REPORT_DATE,NETCASH_OPERATE"),
        ("RPT_F10_FINANCE_ICASHFLOW", "SECUCODE,REPORT_DATE,NETCASH_OPERATE"),
        ("RPT_F10_FINANCE_SCASHFLOW", "SECUCODE,REPORT_DATE,NETCASH_OPERATE"),
    )
    rows = []
    for report, cols in reports:
        params = {
            "reportName": report,
            "columns": cols,
            "filter": f'(SECUCODE="{secucode(code, market)}")',
            "pageSize": 80,
            "pageNumber": 1,
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
        }
        d = get_json(s, require("finance_api_url"), params=params)
        rows = ((d or {}).get("result") or {}).get("data") or []
        if rows:
            break
    out: dict[str, dict] = {}
    for r in rows:
        p = str(r.get("REPORT_DATE") or "")[:10]
        if not p or p in out:
            continue
        ocf = safe_float(r.get("NETCASH_OPERATE"))
        capex = safe_float(r.get("CONSTRUCT_LONG_ASSET"))
        out[p] = {
            "ocf": round(ocf / 1e8, 4) if ocf is not None else None,
            "capex": round(capex / 1e8, 4) if capex is not None else None,
            "fcf": round((ocf - capex) / 1e8, 4) if (ocf is not None and capex is not None) else None,
            "netcash_invest": round(safe_float(r.get("NETCASH_INVEST")) / 1e8, 4)
                if safe_float(r.get("NETCASH_INVEST")) is not None else None,
            "netcash_finance": round(safe_float(r.get("NETCASH_FINANCE")) / 1e8, 4)
                if safe_float(r.get("NETCASH_FINANCE")) is not None else None,
        }
    return out


def fetch_finance(code: str, market: str, num_periods: int = 10,
                  session=None) -> dict:
    """返回财务指标 dict（默认取近 10 期累计报表以支持近 8 个真实单季差分）

    {income, balance, cashflow, ttm, annual, quarterly, profit_extra}
    """
    empty = {"income": [], "balance": [], "cashflow": [], "ttm": {}, "quarterly": [], "profit_extra": []}
    s = session or make_session()
    params = {
        "reportName": REPORT,
        "columns": COLUMNS,
        "filter": f'(SECUCODE="{secucode(code, market)}")',
        "pageSize": max(num_periods * 12, 120),
        "pageNumber": 1,
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
    }
    d = get_json(s, require("finance_api_url"), params=params)
    if not d:
        return empty
    data = ((d.get("result") or {}).get("data")) or []
    if not isinstance(data, list) or not data:
        return empty

    income, balance, cashflow = [], [], []
    by_period: dict[str, dict] = {}
    try:
        bal = fetch_balance(code, market, max(num_periods, 14), session=s)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"资产负债表获取失败 {code}: {e}")
        bal = {}
    try:
        cf_detail = fetch_cashflow_detail(code, market, max(num_periods, 20), session=s)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"现金流量表明细获取失败 {code}: {e}")
        cf_detail = {}
    # 全量累计缓存（用于 TTM / 单季差分 / 同比基期，不受 income 展示期数限制）
    all_cum: dict[str, dict] = {}
    for r in data:
        pk = str(r.get("REPORT_DATE") or "")[:10]
        if not pk:
            continue
        mlv = safe_float(r.get("MLR"))
        all_cum[pk] = {
            "period": pk,
            "revenue": round(safe_float(r.get("TOTALOPERATEREVE")) / 1e8, 6)
                if safe_float(r.get("TOTALOPERATEREVE")) is not None else None,
            "net_profit": round(safe_float(r.get("PARENTNETPROFIT")) / 1e8, 6)
                if safe_float(r.get("PARENTNETPROFIT")) is not None else None,
            "deduct_profit": round(safe_float(r.get("KCFJCXSYJLR")) / 1e8, 6)
                if safe_float(r.get("KCFJCXSYJLR")) is not None else None,
            "mlr_yi": round(mlv / 1e8, 6) if mlv is not None else None,
            "gross_margin_ytd": safe_float(r.get("XSMLL")),
            "ocf": round(safe_float(r.get("NETCASH_OPERATE_PK")) / 1e8, 6)
                if safe_float(r.get("NETCASH_OPERATE_PK")) is not None else None,
            "capex": (cf_detail.get(pk) or {}).get("capex"),
            "fcf": (cf_detail.get(pk) or {}).get("fcf"),
        }

    for r in data[:num_periods]:
        p = str(r.get("REPORT_DATE") or "")[:10]
        if not p:
            continue
        rev = safe_float(r.get("TOTALOPERATEREVE"))
        np_ = safe_float(r.get("PARENTNETPROFIT"))
        ded = safe_float(r.get("KCFJCXSYJLR"))
        ta = safe_float(r.get("TOTAL_ASSETS_PK"))
        te = safe_float(r.get("TOTAL_EQUITY_PK"))
        bps = safe_float(r.get("BPS"))
        shares = safe_float(r.get("TOTAL_SHARE"))
        ocf = safe_float(r.get("NETCASH_OPERATE_PK"))
        debt = safe_float(r.get("ZCFZL"))
        parent_eq = (bps * shares / 1e8) if (bps and shares) else None
        b = bal.get(p) or {}
        if b.get("total_assets") is not None:
            ta = b["total_assets"] * 1e8
        if b.get("total_equity") is not None:
            te = b["total_equity"] * 1e8
        if b.get("parent_equity") is not None:
            parent_eq = b["parent_equity"]  # 亿（下方直接 round 使用）
        if b.get("total_liabilities") is not None and ta is not None and ta > 0:
            debt = round(b["total_liabilities"] * 1e8 / ta * 100, 4)
        mlr = safe_float(r.get("MLR"))
        inc = {
            "period": p,
            "revenue": round(rev / 1e8, 4) if rev is not None else None,
            "net_profit": round(np_ / 1e8, 4) if np_ is not None else None,
            "deduct_profit": round(ded / 1e8, 4) if ded is not None else None,
            "gross_margin": safe_float(r.get("XSMLL")),  # 累计毛利率（利润表口径）
            "mlr": round(mlr / 1e8, 4) if mlr is not None else None,
            "roic": safe_float(r.get("ROIC")),
            "total_shares": round(shares / 1e8, 4) if shares is not None else None,
            "eps": safe_float(r.get("EPSJB")),
            "roe": safe_float(r.get("ROEJQ")),
            "net_profit_yoy": safe_float(r.get("PARENTNETPROFITTZ")),
            "revenue_yoy": safe_float(r.get("TOTALOPERATEREVETZ")),
            "source": "public_finance",
        }
        income.append(inc)
        by_period[p] = inc
        minority = b.get("minority_equity")
        if minority is None and te is not None and parent_eq is not None:
            minority = round(te / 1e8 - parent_eq, 4)
        bal_liab = b.get("total_liabilities")
        if bal_liab is None and ta is not None and debt is not None:
            bal_liab = round(ta / 1e8 * debt / 100, 4)
        balance.append({
            "period": p,
            "total_assets": round(ta / 1e8, 4) if ta is not None else None,
            "total_equity": round(te / 1e8, 4) if te is not None else None,
            "parent_equity": round(parent_eq, 4) if parent_eq is not None else None,
            "minority_equity": minority,
            "total_liabilities": bal_liab,
            "debt_ratio": debt,
            "other_equity_tool": b.get("other_equity_tool"),
            "monetary_funds": b.get("monetary_funds"),
            "contract_liab": b.get("contract_liab"),
            "accounts_rece": b.get("accounts_rece"),
            "accounts_receivable": b.get("accounts_rece"),
            "notes_receivables": b.get("notes_receivables"),
            "receivables_financing": b.get("receivables_financing"),
            "other_receivables": b.get("other_receivables"),
            "goodwill": b.get("goodwill"),
            "intangible_asset": b.get("intangible_asset"),
            "long_equity_invest": b.get("long_equity_invest"),
            "trading_fin_assets": b.get("trading_fin_assets"),
            "inventory": b.get("inventory"),
            "fixed_asset": b.get("fixed_asset"),
            "cip": b.get("cip"),
            "short_loan": b.get("short_loan"),
            "long_loan": b.get("long_loan"),
            "bond_payable": b.get("bond_payable"),
            "lease_liab": b.get("lease_liab"),
            "current_liab_1y": b.get("current_liab_1y"),
            "accounts_payable": b.get("accounts_payable"),
            "source": "public_finance" if not b else "public_balance",
        })
        cfd = cf_detail.get(p) or {}
        cashflow.append({
            "period": p,
            "ocf": round(ocf / 1e8, 4) if ocf is not None else None,
            "capex": cfd.get("capex"),
            "fcf": cfd.get("fcf"),
            "netcash_invest": cfd.get("netcash_invest"),
            "netcash_finance": cfd.get("netcash_finance"),
            "source": "public_finance",
        })

    # ---- 年度历史（近 10 个完整年度，供自建基准情景/周期分位用，不依赖卖方预测）----
    annual = []
    seen_annual = set()
    for r in data:
        p0 = str(r.get("REPORT_DATE") or "")[:10]
        if not p0.endswith("12-31") or p0 in seen_annual:
            continue
        seen_annual.add(p0)
        rev = safe_float(r.get("TOTALOPERATEREVE"))
        np0 = safe_float(r.get("PARENTNETPROFIT"))
        ded = safe_float(r.get("KCFJCXSYJLR"))
        ocf0 = safe_float(r.get("NETCASH_OPERATE_PK"))
        annual.append({
            "period": p0,
            "revenue": round(rev / 1e8, 4) if rev is not None else None,
            "net_profit": round(np0 / 1e8, 4) if np0 is not None else None,
            "deduct_profit": round(ded / 1e8, 4) if ded is not None else None,
            "gross_margin": safe_float(r.get("XSMLL")),
            "roe": safe_float(r.get("ROEJQ")),
            "ocf": round(ocf0 / 1e8, 4) if ocf0 is not None else None,
            "debt_ratio": safe_float(r.get("ZCFZL")),
        "roic": safe_float(r.get("ROIC")),
            "eps": safe_float(r.get("EPSJB")),
            "capex": (cf_detail.get(p0) or {}).get("capex"),
            "fcf": (cf_detail.get(p0) or {}).get("fcf"),
            "total_shares": round(safe_float(r.get("TOTAL_SHARE")) / 1e8, 4) if safe_float(r.get("TOTAL_SHARE")) is not None else None,
            "roic": safe_float(r.get("ROIC")),
            "mlr": round(safe_float(r.get("MLR")) / 1e8, 4) if safe_float(r.get("MLR")) is not None else None,
            "source": "public_finance",
        })
        if len(annual) >= 10:
            break

    # ---- 单季运行率（累计报表差分；季报是年内累计口径）----
    cf_by_period = {c["period"]: c for c in cashflow}
    prev_md = {"06-30": "03-31", "09-30": "06-30", "12-31": "09-30"}
    q_map = {"03-31": 1, "06-30": 2, "09-30": 3, "12-31": 4}

    def _diff(a, b):
        return round(a - b, 4) if (a is not None and b is not None) else None

    quarterly = []
    cum_periods_desc = sorted(all_cum.keys(), reverse=True)
    for inc in income:
        p0 = inc.get("period", "")
        y, md = p0[:4], p0[5:]
        if md not in q_map:
            continue
        if md == "03-31":
            prev_p = None
        else:
            prev_p = f"{y}-{prev_md[md]}"
        cur_c = all_cum.get(p0) or {}
        prev_c = all_cum.get(prev_p) if prev_p else None
        if prev_p and not prev_c:
            continue  # 单季差分上期缺失，不硬凑
        rev_q = cur_c.get("revenue") if prev_c is None else _diff(cur_c.get("revenue"), prev_c.get("revenue"))
        np_q = cur_c.get("net_profit") if prev_c is None else _diff(cur_c.get("net_profit"), prev_c.get("net_profit"))
        ded_q = cur_c.get("deduct_profit") if prev_c is None else _diff(cur_c.get("deduct_profit"), prev_c.get("deduct_profit"))
        ocf_q = cur_c.get("ocf") if prev_c is None else _diff(cur_c.get("ocf"), prev_c.get("ocf"))
        capex_q = cur_c.get("capex") if prev_c is None else _diff(cur_c.get("capex"), prev_c.get("capex"))
        fcf_q = _diff(ocf_q, capex_q) if (ocf_q is not None and capex_q is not None) else None
        # 真实单季毛利率 = 单季毛利(MLR差分) ÷ 单季营收（修复旧代码直接复制累计 XSMLL 的 Bug）
        gp_q = cur_c.get("mlr_yi") if prev_c is None else _diff(cur_c.get("mlr_yi"), prev_c.get("mlr_yi"))
        if gp_q is not None and rev_q and rev_q > 0:
            gm_q = round(gp_q / rev_q * 100.0, 2)
            gm_source = "mlr_diff"
        elif inc.get("gross_margin") is not None:
            gm_q = inc.get("gross_margin")
            gm_source = "ytd_fallback"
        else:
            gm_q, gm_source = None, "missing"
        # 同比（去年同期单季）与环比（上一个单季）
        yoy_p = f"{int(y) - 1}{p0[4:]}"
        yoy_base = all_cum.get(yoy_p)
        yoy_cur = all_cum.get(f"{int(y) - 1}-{prev_md[md]}") if md != "03-31" else None

        def _single_yoy(key):
            if not yoy_base or yoy_base.get(key) is None or yoy_base.get(key) <= 0:
                return None
            if md == "03-31":
                vb = yoy_base.get(key)
            else:
                if not yoy_cur or yoy_cur.get(key) is None:
                    return None
                vb = _diff(yoy_base.get(key), yoy_cur.get(key))
            vv = {"revenue": rev_q, "net_profit": np_q, "deduct_profit": ded_q}[key]
            if vv is None or vb is None or vb == 0:
                return None
            return round((vv / vb - 1.0) * 100.0, 2)

        prev_q_item = next((x for x in quarterly if True), None)  # placeholder, 下面用序列索引算环比
        quarterly.append({
            "period": p0,
            "quarter": f"{y}Q{q_map[md]}",
            "revenue": rev_q,
            "net_profit": np_q,
            "deduct_profit": ded_q,
            "ocf": ocf_q,
            "capex": capex_q,
            "fcf": fcf_q,
            "gross_margin": gm_q,
            "gross_margin_ytd": inc.get("gross_margin"),
            "gross_margin_source": gm_source,
            "revenue_yoy_q": _single_yoy("revenue"),
            "net_profit_yoy_q": _single_yoy("net_profit"),
            "deduct_yoy_q": _single_yoy("deduct_profit"),
        })
    # 环比（quarterly 为倒序：最新在前，下一个元素是上一季）
    for i, qit in enumerate(quarterly):
        nxt = quarterly[i + 1] if i + 1 < len(quarterly) else None
        qit["revenue_qoq"] = (round((qit["revenue"] / nxt["revenue"] - 1.0) * 100.0, 2)
                              if nxt and qit.get("revenue") is not None and nxt.get("revenue")
                              else None)
        qit["deduct_qoq"] = (round((qit["deduct_profit"] / nxt["deduct_profit"] - 1.0) * 100.0, 2)
                             if nxt and qit.get("deduct_profit") is not None and nxt.get("deduct_profit")
                             and nxt["deduct_profit"] != 0 else None)
    quarterly = quarterly[:8]

    # ---- TTM：最新一期累计 + 上一年年报 - 上年同期累计 ----
    ttm = {}
    shares_raw = safe_float(data[0].get("TOTAL_SHARE"))
    if income:
        latest = income[0]
        lp = latest["period"]         # 2026-09-30
        ttm["period"] = lp
        ttm["eps"] = latest.get("eps")  # 年报口径正确；季报随后用 TTM 净利/股本重算
        ttm["net_profit"] = latest.get("net_profit")
        ttm["revenue"] = latest.get("revenue")
        ttm["deduct_profit"] = latest.get("deduct_profit")
        y, md = lp[:4], lp[5:]
        prev_year_annual = f"{int(y)-1}-12-31"
        prev_same = f"{int(y)-1}{lp[4:]}"
        if md == "12-31":
            ttm["net_profit"] = latest.get("net_profit")
            ttm["revenue"] = latest.get("revenue")
            ttm["deduct_profit"] = latest.get("deduct_profit")
            ttm["ocf"] = cashflow[0].get("ocf")
        else:
            a = by_period.get(prev_year_annual) or all_cum.get(prev_year_annual)
            b = by_period.get(prev_same) or all_cum.get(prev_same)
            if a and b and None not in (latest.get("net_profit"), a.get("net_profit"), b.get("net_profit")):
                ttm["net_profit"] = round(latest["net_profit"] + a["net_profit"] - b["net_profit"], 4)
            if a and b and None not in (latest.get("revenue"), a.get("revenue"), b.get("revenue")):
                ttm["revenue"] = round(latest["revenue"] + a["revenue"] - b["revenue"], 4)
            # V4.2：补四季度滚动税后归母扣非净利（KCFJCXSYJLR），供利润纯度严格恒等式勾稽
            if a and b and None not in (latest.get("deduct_profit"), a.get("deduct_profit"), b.get("deduct_profit")):
                ttm["deduct_profit"] = round(latest["deduct_profit"] + a["deduct_profit"] - b["deduct_profit"], 4)
            # OCF TTM
            cf_by_p = {c["period"]: c for c in cashflow}
            ca = cf_by_p.get(prev_year_annual)
            cb = cf_by_p.get(prev_same)
            if ca and cb and None not in (cashflow[0].get("ocf"), ca.get("ocf"), cb.get("ocf")):
                ttm["ocf"] = round(cashflow[0]["ocf"] + ca["ocf"] - cb["ocf"], 4)
            # TTM EPS 必须用 TTM 净利 / 总股本：季报 EPSJB 是年内累计值（如 600519
            # 2026Q3 EPSJB=51.53 是 9 个月累计，TTM EPS 应≈65.72）。
            if ttm.get("net_profit") is not None and shares_raw:
                ttm["eps"] = round(ttm["net_profit"] / (shares_raw / 1e8), 4)

    try:
        profit_extra = fetch_income_extra(code, market, num_periods=8, session=s)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"利润表补充（投资收益/少数股东损益）获取失败 {code}: {type(e).__name__}")
        profit_extra = []
    return {"income": income, "balance": balance, "cashflow": cashflow, "ttm": ttm,
            "annual": annual, "quarterly": quarterly, "profit_extra": profit_extra}


_INCOME_EXTRA_OLD_COLS = "SECUCODE,REPORT_DATE,INVEST_INCOME,INVEST_JOINT_INCOME,MINORITY_INTEREST"
_INCOME_EXTRA_V4_COLS = (
    "SECUCODE,REPORT_DATE,INVEST_INCOME,INVEST_JOINT_INCOME,MINORITY_INTEREST,"
    "OPERATE_PROFIT,SALE_EXPENSE,MANAGE_EXPENSE,RESEARCH_EXPENSE,FINANCE_EXPENSE,"
    "ASSET_IMPAIRMENT_LOSS,CREDIT_IMPAIRMENT_LOSS,FAIRVALUE_CHANGE_INCOME,"
    "ASSET_DISPOSAL_INCOME,OTHER_INCOME"
)


def fetch_income_extra(code: str, market: str, num_periods: int = 8, session=None) -> list[dict]:
    """利润表补充（V4 Stage0 同表零新增 HTTP 扩列）：
    - 原有：投资收益(对联营合营)与少数股东损益（亿元，累计口径）
    - V4 新增：营业利润、销售/管理/研发/财务四费、资产减值/信用减值、公允价值变动、资产处置收益、其他收益。
    """
    s = session or make_session()
    reports = (("RPT_F10_FINANCE_GINCOME",), ("RPT_F10_FINANCE_GINCOMEQC",))
    for (rep_name,) in reports:
        cols_variants = (_INCOME_EXTRA_V4_COLS, _INCOME_EXTRA_OLD_COLS)
        for cols in cols_variants:
            try:
                d = get_json(s, require("finance_api_url"), params={
                    "reportName": rep_name, "columns": cols,
                    "filter": f'(SECUCODE="{secucode(code, market)}")',
                    "pageSize": max(num_periods * 4, 40), "pageNumber": 1,
                    "sortColumns": "REPORT_DATE", "sortTypes": "-1",
                })
                rows = ((d or {}).get("result") or {}).get("data") or []
            except Exception as e:  # noqa: BLE001
                logger.debug(f"{rep_name} 请求异常 {code}: {type(e).__name__}")
                rows = []
            if not rows:
                continue
            out: list[dict] = []
            seen = set()
            for r in rows:
                p = str(r.get("REPORT_DATE") or "")[:10]
                if not p or p in seen:
                    continue
                seen.add(p)

                def _cv(k: str):
                    v = safe_float(r.get(k))
                    return round(v / 1e8, 4) if v is not None else None

                out.append({
                    "period": p,
                    "invest_income": _cv("INVEST_INCOME"),
                    "invest_joint_income": _cv("INVEST_JOINT_INCOME"),
                    "minority_profit": _cv("MINORITY_INTEREST"),
                    "operate_profit": _cv("OPERATE_PROFIT"),
                    "sale_expense": _cv("SALE_EXPENSE"),
                    "manage_expense": _cv("MANAGE_EXPENSE"),
                    "research_expense": _cv("RESEARCH_EXPENSE"),
                    "finance_expense": _cv("FINANCE_EXPENSE"),
                    "asset_impairment_loss": _cv("ASSET_IMPAIRMENT_LOSS"),
                    "credit_impairment_loss": _cv("CREDIT_IMPAIRMENT_LOSS"),
                    "fairvalue_change_income": _cv("FAIRVALUE_CHANGE_INCOME"),
                    "asset_disposal_income": _cv("ASSET_DISPOSAL_INCOME"),
                    "other_income": _cv("OTHER_INCOME"),
                })
                if len(out) >= num_periods:
                    break
            if out:
                return out
    return []


def fetch_main_income(code: str, market: str, num_periods: int = 6,
                      session=None) -> list[dict]:
    """轻量版主要财务指标：只请求 RPT_F10_FINANCE_MAINFINADATA（用于每日数据变化指纹）。

    字段与 fetch_finance() 返回的 income[] 保持同口径，不额外请求资产负债表/现金流明细。
    """
    s = session or make_session()
    params = {
        "reportName": REPORT,
        "columns": COLUMNS,
        "filter": f'(SECUCODE="{secucode(code, market)}")',
        "pageSize": max(num_periods * 12, 120),
        "pageNumber": 1,
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
    }
    try:
        d = get_json(s, require("finance_api_url"), params=params)
    except Exception:  # noqa: BLE001
        return []
    data = ((d or {}).get("result") or {}).get("data") or []
    if not isinstance(data, list):
        return []
    out = []
    for r in data[:num_periods]:
        p = str(r.get("REPORT_DATE") or "")[:10]
        if not p:
            continue
        rev = safe_float(r.get("TOTALOPERATEREVE"))
        np_ = safe_float(r.get("PARENTNETPROFIT"))
        ded = safe_float(r.get("KCFJCXSYJLR"))
        out.append({
            "period": p,
            "revenue": round(rev / 1e8, 4) if rev is not None else None,
            "net_profit": round(np_ / 1e8, 4) if np_ is not None else None,
            "deduct_profit": round(ded / 1e8, 4) if ded is not None else None,
            "gross_margin": safe_float(r.get("XSMLL")),
            "eps": safe_float(r.get("EPSJB")),
            "roe": safe_float(r.get("ROEJQ")),
            "net_profit_yoy": safe_float(r.get("PARENTNETPROFITTZ")),
            "revenue_yoy": safe_float(r.get("TOTALOPERATEREVETZ")),
            "source": "public_finance",
        })
    return out


def fetch_forecast(code: str, market: str, limit: int = 6, session=None) -> list[dict]:
    """公司业绩预告/业绩快报等自身披露（公告口径，非卖方预测）"""
    import datetime as _dt
    s = session or make_session()
    params = {
        "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
        "columns": ("SECURITY_CODE,NOTICE_DATE,REPORT_DATE,PREDICT_FINANCE,"
                    "PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,ADD_AMP_LOWER,ADD_AMP_UPPER,"
                    "PREDICT_TYPE,PREDICT_CONTENT"),
        "filter": f'(SECURITY_CODE="{code}")',
        "pageSize": 30,
        "pageNumber": 1,
        "sortColumns": "NOTICE_DATE",
        "sortTypes": "-1",
    }
    try:
        d = get_json(s, require("finance_api_url"), params=params)
    except Exception:  # noqa: BLE001
        return []
    rows = ((d or {}).get("result") or {}).get("data") or []
    out = []
    seen = set()
    min_year = _dt.date.today().year - 1
    for r in rows:
        notice = str(r.get("NOTICE_DATE") or "")[:10]
        report = str(r.get("REPORT_DATE") or "")[:10]
        fin = str(r.get("PREDICT_FINANCE") or "").strip()
        if not notice or not report:
            continue
        try:
            if int(notice[:4]) < min_year:
                continue
        except ValueError:
            pass
        key = (report, fin)
        if key in seen:
            continue
        seen.add(key)
        lo = safe_float(r.get("PREDICT_AMT_LOWER"))
        hi = safe_float(r.get("PREDICT_AMT_UPPER"))
        out.append({
            "notice_date": notice,
            "report_date": report,
            "type": str(r.get("PREDICT_TYPE") or "").strip(),
            "finance": fin,
            "amount_lower": round(lo / 1e8, 4) if lo is not None else None,
            "amount_upper": round(hi / 1e8, 4) if hi is not None else None,
            "yoy_lower": safe_float(r.get("ADD_AMP_LOWER")),
            "yoy_upper": safe_float(r.get("ADD_AMP_UPPER")),
            "content": str(r.get("PREDICT_CONTENT") or "").strip()[:180],
        })
        if len(out) >= limit:
            break
    return out


def fetch_peer_summary(code: str, market: str, session=None) -> dict:
    """同业关键财务摘要（复用现有 F10 主要指标接口，1 次请求）。"""
    s = session or make_session()
    params = {
        "reportName": REPORT,
        "columns": ("SECUCODE,REPORT_DATE,TOTALOPERATEREVE,PARENTNETPROFIT,"
                    "TOTALOPERATEREVETZ,PARENTNETPROFITTZ,ROEJQ,XSMLL,ZCFZL,ROIC"),
        "filter": f'(SECUCODE="{secucode(code, market)}")',
        "pageSize": 4,
        "pageNumber": 1,
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
    }
    d = get_json(s, require("finance_api_url"), params=params)
    rows = ((d or {}).get("result") or {}).get("data") or []
    if not isinstance(rows, list) or not rows:
        return {}
    r = rows[0]
    rev = safe_float(r.get("TOTALOPERATEREVE"))
    np_ = safe_float(r.get("PARENTNETPROFIT"))
    return {
        "period": str(r.get("REPORT_DATE") or "")[:10],
        "revenue": round(rev / 1e8, 4) if rev is not None else None,
        "net_profit": round(np_ / 1e8, 4) if np_ is not None else None,
        "revenue_yoy": safe_float(r.get("TOTALOPERATEREVETZ")),
        "net_profit_yoy": safe_float(r.get("PARENTNETPROFITTZ")),
        "roe": safe_float(r.get("ROEJQ")),
        "gross_margin": safe_float(r.get("XSMLL")),
        "debt_ratio": safe_float(r.get("ZCFZL")),
        "source": "public_finance",
    }
