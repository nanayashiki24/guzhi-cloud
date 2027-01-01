# -*- coding: utf-8 -*-
"""主营产品与商业驱动解构器（Phase 5）。

职责：读懂公司“卖什么、哪块赚钱哪块亏钱”，把业务拆成 1–4 个业务单元（BusinessUnit），
为每个单元选择 6 种通用商业拓扑之一（T1~T6 或 BRIDGE），声明具体物理变量名与单位、
三档初值假设与来源类型，并输出“缺什么搜什么”的定制检索问题（含具体产品/上下游/竞品名）。

纪律：
- 解构器只提议结构、变量名与初值，不负责算术（算术 100% 由 formula_engine 求值）；
- 输出必须通过 Python 强校验（validate_blueprint）才进入下游；
- LLM 解构失败时用纯规则 `fallback_blueprint` 保底（基于分部毛利贡献与利润情况），保证不中断。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .formula_engine import (
    VALID_PRICING_POWER, VALID_ROLES, VALID_TOPOLOGIES, FormulaError, unit_group,
    validate_expr_syntax,
)
from .text_sanitize import sanitize_public_text

DECONSTRUCT_SYSTEM = (
    "你是商业建模分析师，任务是读懂一家公司‘卖什么具体产品/服务、哪块赚钱哪块亏钱’，"
    "为估值引擎生成主营驱动算术树的结构化草图。"
    "只输出一个合法 JSON 对象，不要 Markdown 代码块标记，不要输出任何解释性前后缀。"
)

DECONSTRUCT_SPEC = """## 输出 JSON 结构（字段名严格按此）
{
  "title": "一句话主估值思路（如：榨菜吨销量×吨均价−青菜头成本 / 门店数×RevPAR 等，含具体产品名）",
  "pricing_power": "monopoly_brand | differentiated_leader | toll_spread_processor | oem_contract_mfg | commodity_cyclical | scarce_frontier",
  "valuation_mode": "pe（利润×生态位PE） | sotp_pe（各分部利润×各自PE加总） | direct_mcap（T4事件直接给目标市值）",
  "why_not_volume_price": "若核心主业用 T5 正常化利润而非物理量价，写明具体业务原因（如多SKU分散无统一量纲）；若用物理量价写空字符串",
  "minority_ratio_override": null,
  "business_units": [
    {
      "id": "u1",
      "name": "业务/产品名（必须具体，如‘榨菜及酱菜’‘算力租赁’‘航空货运’）",
      "role": "core_cashcow | growth_engine | loss_drag | pass_through_trade | associate_equity",
      "pricing_power": "同顶层 pricing_power 取值之一",
      "topology": "T1 | T2 | T3 | T4 | T5",
      "qty_is_capacity": true,
      "variables": [
        {"id": "vol", "var_role": "qty", "label": "具体物理量名称（如商品猪出栏量/榨菜销量/可用客房数）", "unit": "万头/万吨/万间等", "low": 数值, "base": 数值, "high": 数值, "direction": "higher_better", "critical": true, "rationale": "一句话初值依据"}
      ],
      "pe": {"low": 10, "base": 12, "high": 15},
      "pe_overall_skip": false
    }
  ],
  "bridge_items": [
    {"id": "b1", "label": "亏损子公司或新业务投入扣减项（无则空数组）", "low": 数值, "base": 数值, "high": 数值, "sign": -1}
  ],
  "pe": {"low": 10, "base": 15, "high": 20},
  "search_queries": ["3到5条高度具体的公开数据检索问题，每条必须含公司简称+具体产品/原料/竞品名称与需要的物理量"],
  "missing_critical_ids": ["最需要联网查证的变量 id"]
}

## 6 种拓扑与变量约定（引擎会自动推导单位换算，单位必须准确写）
1. T1 量价成本/单价利润型（适用绝大多数实物产品/服务单品）：
   - 变量放：销量/产能 `vol`（单位如 万头、万吨、万辆、万台、GW、万P、万吨公里 等物理单位）+ 单价 `price`（单位必须带“元/xxx”或“万元/xxx”，如 元/公斤、元/吨、元/Wh、万元/辆、万元/P/年）；
   - 利润算法二选一（引擎按已有变量自动识别）：
     a) 给单位成本 `cost`（同单价单位，`direction="lower_better"`）：利润 = 量×(单价−成本)×单位换算；
     b) 给净利率 `margin`（unit 填 `%`）：利润 = 量×单价×净利率；
     c) 若 price 变量本身就是“单位净利”（label 含“单P年化净利/头均净利/单位净利”，unit 如 万元/P/年、元/头）：引擎直接按 量×单位净利 算利润，不要再加 margin。
   - **单位配对铁律**：若数量单位用“万头/万只/万件”（按头/只计数），单价单位优先用“元/头、元/只、元/件”（头均口径最稳）；若单价必须用“元/公斤、元/kg、元/斤”（如猪价元/公斤、肉鸡元/公斤），则必须给每个头均体重（在该业务单元上写 `"weight_kg": 120.0` 表示生猪出栏均重 120kg/头，其它品种按常识给对应单重）！若数量单位用“万吨”且单价用“元/公斤”，引擎会自动按 1 吨=1000 公斤换算，无需 weight_kg。
   - 若 vol 是产能而非实际销量且给了 `util`（单位 %，产能利用率），设 qty_is_capacity=true 引擎自动乘利用率；若 vol 已是实际销量，务必设 qty_is_capacity=false 或不放 util，防止重复乘利用率！
   - 单个业务单元变量数控制在 3–5 个（vol、price、cost/margin、util 按需），不要把 pe 放进 variables。
2. T2 终端网络型（连锁酒店、门店零售、船队舱位、电站机柜等）：变量放终端数 `terminals`（如 万间客房/万家门店，unit 用 间/店/艘 等计数单位）、单点年化产出 `unit_rev`（如 元/间夜 配 间夜数，或 万元/店/年 配 门店数；RevPAR 是元/间夜，所以终端量最好是间夜量=客房数×天数，或直接用 万元/间/年 单房年收入）、净利率 `margin`（%）。
3. T3 订单交付/存量池型（工程设备、军工、海缆、在手大单）：变量放 在手订单/年中标额 `backlog`（亿元）+ 交付确认年限 `years`（年，direction="lower_better"）+ 净利率 `margin`（%）。引擎按 backlog÷years×margin 估年化利润。
4. T4 外部缺口/单品事件跃迁型：
   - 外部缺口替代（如芯片国产替代缺口）：mode 用正常估值（pe），变量放 外部供给缺口金额 `gap`（亿元）+ 公司可获得份额 `share`（%）+ 稳态净利率 `margin`（%），pe 给稀缺赛道倍数。此类输出必须说明风险。
   - 新品事件满兑现目标市值（如新车爆款）：valuation_mode 填 "direct_mcap"，topology 填 T4，variables 放一个变量 `target_mcap`（label "事件满兑现目标市值", unit "亿元", low/base/high 三档目标市值），引擎直接以它作市值锚。
5. T5 可持续现金流/正常化利润型（多SKU无单一量纲成熟企业、银行不适用）：
   - 若主业为高分红现金牛且用分红估值：business_units 里只放一个单元 topology="T5"，**在单元上写 `"profit_mode": "dividend_bond"` 并同时顶层 `"valuation_mode": "dividend_bond"`**，variables 放 `div`（可持续年度分红总额，亿元）与 `yield_pct`（10年期国债收益率，unit "%"，用底座给的利率值）；
   - 其它正常化利润型：topology="T5"，variables 放一个 `profit`（label "可持续归母净利", unit "亿元"），pe 给生态位倍数。
6. T6 纯资产参考底型（主业持续巨亏、看不清盈利、也无外部缺口锚）：设顶层 topology 不需要单独填，只要让唯一 business_unit 的 topology="T6"、variables 为空数组 `[]`、pe 可省略。引擎会输出资产参考底并判信息不足。

## 通用规则（违反将不通过校验）
- **建模黄金纪律（务必遵守）**：
  1) 业务单元控制在 1~3 个（只拆核心盈利基盘与核心增量引擎，不要把“其他零散业务”单独列成需要查利润的业务单元）；
  2) 严禁凭空给各分部拍互不相关的利润额——全公司归母净利总额以底座 TTM/近 4 季为锚（当利润可用“合并利润×分部毛利贡献占比”分配时系统会自动校准）；
  3) **有明确物理销量的主业必须优先用 T1 量价建模**（有单位成本用 `量×(单价−完全成本)`，无单位成本用 `量×单价×净利率`）；
  4) **严禁以“底座没披露销量/间夜/单价”为理由放弃 T1 量价改用 T5！** 判断用不用 T1/T2 的唯一标准是“这门生意的产品或服务有没有可量化的物理单位”（榨菜有吨销量→T1，酒店有间夜数与 RevPAR→T2，铜冶炼有阴极铜万吨产量与加工费→T1，养殖有出栏与猪价→T1，水泥有吨销量→T1）。**底座没披露的销量正是后续联网定向检索要去查的数据，你在初值里给出合理估计区间并标 critical=true 即可（引擎会把查不到销量的非主业务降级，而不是让你提前放弃量价）。** 只有多品类无统一量纲（如综合医疗器械、多 SKU 游戏矩阵、分散商贸）或纯类债分红资产才选 T5，并在 why_not_volume_price 说明具体业务原因（不得写“因为底座没披露销量”）。
  5) **bridge_items 只放利润表上的利润/费用收支项（如未并表/亏损子公司利润拖累、新业务期初投入费用，单位亿元）**，严禁把资产负债表科目（有息负债、净负债、净资产、商誉、货币资金）放进 bridge_items 当利润扣减！债务问题由含债EV交叉透镜单独诊断。
  6) **生猪/养殖/有色/煤炭/锂/化工等周期品即便当期产品售价低于完全成本（当期亏损）也必须选 T1 量价，绝对禁止因为当期亏损就放弃量价改用 T5 拍利润额！** 周期品 price 三档：low 填当前现货价（如生猪现价 8.93 元/kg），base 填正常化均衡价格预期（如 14~16 元/kg），high 填景气上沿（如 20 元/kg），cost 填公司实际完全成本（如 11.4~15.5 元/kg，direction="lower_better"）；系统会把低于成本×1.08 的中枢自动修正为成本×1.35 正常化价格，保守档保留现货价以表达底部压力（复刻作者牧原 2023“区间下沿看保守、中枢看正常化盈利”的实战做法）。
- pricing_power 含义要按“商业定价权生态位”判断，不要只看行业名称：
  * oem_contract_mfg：无终端定价权的代工/组装/客户高度集中配套（PE 10–15）；
  * toll_spread_processor：赚固定加工费/通道费/冶炼加工 TC（不给资源涨价的高 PE）；
  * commodity_cyclical：产品价格随大宗周期波动（猪价、锂价、钢材、运价等，周期 PE 10 左右，高景气要回归）；
  * monopoly_brand：强品牌必选消费品（有提价权）；
  * differentiated_leader：有技术壁垒/自主品牌/差异化的成长制造、医疗器械、食品龙头（常规 PE 18–30，增速>40%扩产可 30–40）；
  * scarce_frontier：供给极度稀缺卡脖子前沿（PE 40–60，只能参考）。
- 亏损拖累业务（loss_drag，如未并表或并表亏损的新业务）不要给它正利润×高 PE：它的亏损投入额写进 bridge_items（sign=-1，单位亿元）！若是并表子公司，其营收利润已含在合并报表里时不要重复扣减，改在 cross 中提示（bridge_items 只扣尚未并表/额外的新业务投入或参股亏损）。
- pass_through_trade（低毛利设备经销/贸易通道业务）：可放在 bridge_items 或标注 role，不要给它高 PS/高 PE 放大市值。
- 初值三档（low/base/high）必须在合理量级：优先参考底座财报的营收、净利、单季运行率和分部收入规模（例如公司整体营收只有 30 亿，不要拍某分部收入 500 亿）。
- 所有初值必须同时给出对公开披露的估算依据（rationale），标明这是初值——后续系统会用检索到的真实披露值覆盖。
"""


def _f(v) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def build_base_summary(raw_data: dict, profile, forensics: dict) -> str:
    lines = []
    q = (raw_data.get("quote") or {})
    p = (raw_data.get("profile") or {})
    hl = (raw_data.get("highlight") or {})
    d = getattr(profile, "derived", {}) or {}
    lines.append(f"公司：{raw_data.get('name')}（{raw_data.get('code')}），一级行业：{p.get('industry')}，"
                 f"三级行业：{'/'.join(str(x) for x in (hl.get('industry_l3') or []))}，看点：{str(hl.get('describe') or '')[:120]}")
    lines.append(f"主营业务描述：{str(p.get('main_business') or hl.get('base_business') or '')[:260]}")
    lines.append(f"现价 {q.get('price')} 元、总市值 {q.get('market_cap')} 亿、总股本 {q.get('total_shares')} 亿股、"
                 f"PE(TTM) {q.get('pe_ttm')}、PB {q.get('pb')}、股息率 {d.get('dividend_yield')}%、10Y国债 {d.get('yield_10y')}%")
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    lines.append(f"TTM：营收 {ttm.get('revenue')} 亿、归母净利 {ttm.get('net_profit')} 亿、OCF {ttm.get('ocf')} 亿、"
                 f"TTM净利率 {d.get('ttm_net_margin')}%")
    anns = (fin.get("annual") or [])[:5]
    if anns:
        lines.append("近5年年度（营收/归母净利/毛利率%/FCF亿）：" + "；".join(
            f"{str(a.get('period'))[:4]}:{a.get('revenue')}/{a.get('net_profit')}/{a.get('gross_margin')}/{a.get('fcf')}" for a in anns))
    qs = (fin.get("quarterly") or [])[:5]
    if qs:
        lines.append("近5个真实单季（营收/同比%/归母/扣非同比%/单季毛利率%）：" + "；".join(
            f"{x.get('quarter')}:{x.get('revenue')}/{x.get('revenue_yoy_q')}/{x.get('net_profit')}/{x.get('deduct_yoy_q')}/{x.get('gross_margin')}" for x in qs))
    sd = raw_data.get("segment_detail") or {}
    sh = sd.get("segment_history") or []
    for h in sh[:2]:
        lines.append(f"分部构成（{h.get('period')}按{h.get('kind')}）: " + " | ".join(
            f"{x['item']}(收入{x.get('revenue')}亿,占收{x.get('revenue_pct')}%,占毛利{x.get('gross_profit_pct')}%,毛利率{x.get('gross_margin')}%,同比{x.get('revenue_yoy')}%)"
            for x in (h.get("items") or [])[:6]))
    regs = sd.get("region_segments") or []
    if regs:
        lines.append("境内外分部: " + " | ".join(
            f"{r['item']}(占{r.get('revenue_pct')}%,同比{r.get('revenue_yoy')}%,毛利率{r.get('gross_margin')}%)" for r in regs[:4]))
    fc = fin.get("forecast") or raw_data.get("forecast") or []
    if fc:
        lines.append("业绩预告: " + "；".join(
            f"{x.get('report_date')}{x.get('type')}净利{x.get('amount_lower')}~{x.get('amount_upper')}亿({x.get('yoy_lower')}%~{x.get('yoy_upper')}%)"
            for x in fc[:2] if isinstance(x, dict)))
    b0 = (fin.get("balance") or [{}])[0]
    lines.append(f"资产负债（最新 {b0.get('period')}）：归母净资产 {b0.get('parent_equity')} 亿，货币资金 {b0.get('monetary_funds')}，"
                 f"理财 {b0.get('trading_fin_assets')}，总负债 {b0.get('total_liabilities')}，合同负债 {b0.get('contract_liab')}，"
                 f"商誉 {b0.get('goodwill')}，长投 {b0.get('long_equity_invest')}，应收 {b0.get('accounts_rece')}，存货 {b0.get('inventory')}")
    if forensics:
        lines.append(f"体检：净有息债 {forensics.get('netIbDebt')} 亿、还债年数 {forensics.get('ibRepayYears')}、"
                     f"负债风险标志 {forensics.get('debtRiskFlag')}、红旗 {[f.get('metric') for f in (forensics.get('redFlags') or [])[:4]]}")
    s = "\n".join(lines)
    return s[:3200]


def build_deconstruct_prompt(raw_data: dict, profile, forensics: dict, case_cards_text: str) -> str:
    summary = build_base_summary(raw_data, profile, forensics)
    ann_txt = ""
    anns = raw_data.get("announcements") or []
    if anns:
        bits = []
        for a in anns[:3]:
            txt = re.sub(r"\s+", " ", str(a.get("text") or ""))[:700]
            bits.append(f"[{a.get('date')}]{a.get('title')}：{txt}")
        ann_txt = "\n## 近 180 天官方公告原文摘录（可直接作为变量初值来源，标 exchange_filing）\n" + "\n".join(bits)
    return (
        f"{DECONSTRUCT_SPEC}\n\n"
        f"## 目标公司结构化底座摘要\n{summary}\n"
        f"{ann_txt}\n\n"
        f"{case_cards_text}\n\n"
        "请基于该公司真实卖什么产品、各分部收入与毛利贡献占比、单季运行率与公告原文，输出 ValuationBlueprint JSON。"
        "特别注意：variables 里的 low/base/high 要填具体数字（不要填字符串或 null，除非该拓扑明确无 variables），单位必须写标准中文物理/金额/百分号单位。"
    )


_VAR_ID_OK = re.compile(r"^[a-z][a-z0-9_]{0,24}$")


def validate_blueprint(obj: dict) -> dict:
    """严格校验解构器输出，返回规范化 blueprint；不通过抛 ValueError（消息列出原因）。"""
    errors: list[str] = []
    if not isinstance(obj, dict):
        raise ValueError("解构结果不是 JSON 对象")
    raw_units = obj.get("business_units")
    if not isinstance(raw_units, list) or not (1 <= len(raw_units) <= 5):
        raise ValueError("business_units 必须为 1~5 个业务单元的数组")

    val_mode = str(obj.get("valuation_mode") or "pe").strip()
    if val_mode not in ("pe", "sotp_pe", "direct_mcap", "dividend_bond"):
        errors.append(f"非法 valuation_mode={val_mode}")

    units_out = []
    seen_ids: set[str] = set()
    seen_vids: set[str] = set()
    top_pp = str(obj.get("pricing_power") or "differentiated_leader")
    if top_pp not in VALID_PRICING_POWER:
        errors.append(f"非法顶层 pricing_power={top_pp}")

    for idx, u in enumerate(raw_units):
        if not isinstance(u, dict):
            errors.append(f"business_units[{idx}] 非对象")
            continue
        uid = str(u.get("id") or f"u{idx + 1}").strip()
        if not _VAR_ID_OK.match(uid):
            uid = f"u{idx + 1}"
        while uid in seen_ids:
            uid = uid + "x"
        seen_ids.add(uid)
        role = str(u.get("role") or "core_cashcow")
        if role not in VALID_ROLES:
            role = "core_cashcow"
        pp = str(u.get("pricing_power") or top_pp)
        if pp not in VALID_PRICING_POWER:
            pp = top_pp if top_pp in VALID_PRICING_POWER else "differentiated_leader"
        topo = str(u.get("topology") or "").upper().strip()
        # 兼容 LLM 写全名
        _t_alias = {
            "T1_UNIT_VOLUME_PRICE_COST": "T1", "T2_NETWORK_STORE_YIELD": "T2",
            "T3_ORDER_BACKLOG_LIFECYCLE": "T3", "T4_EXTERNAL_GAP_CATALYST": "T4",
            "T5_YIELD_OR_NORMALIZED_PROFIT": "T5", "T6_ASSET_LIQUIDATION_ONLY": "T6",
        }
        topo = _t_alias.get(topo, topo)
        if topo not in VALID_TOPOLOGIES:
            errors.append(f"单元[{u.get('name')}] 拓扑 {topo!r} 不在 T1~T6/BRIDGE")
            continue
        v_out = []
        for vi, v in enumerate(u.get("variables") or []):
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or f"v{vi + 1}").strip()
            if not _VAR_ID_OK.match(vid):
                vid = f"v_{vi + 1}"
            lo = _f(v.get("low"))
            ba = _f(v.get("base"))
            hi = _f(v.get("high"))
            if ba is None and lo is None and hi is None:
                single = _f(v.get("value"))
                if single is not None:
                    lo = ba = hi = single
            if lo is None and ba is not None:
                lo = round(ba * 0.9, 4)
            if hi is None and ba is not None:
                hi = round(ba * 1.1, 4)
            if ba is None and lo is not None and hi is not None:
                ba = round((lo + hi) / 2.0, 4)
            unit_str = str(v.get("unit") or "").strip()[:16]
            label = sanitize_public_text(str(v.get("label") or vid), 40)
            if lo is None or ba is None or hi is None:
                # T6 不需要变量；其它拓扑若关键变量无数值先保留空，交由后续证据填补/审计判定缺失
                v_out.append({
                    "var_role": str(v.get("var_role") or "").strip(),
                "id": vid, "label": label, "unit": unit_str,
                    "low": lo, "base": ba, "high": hi,
                    "direction": "lower_better" if v.get("direction") == "lower_better" else "higher_better",
                    "source_type": "unverified_plan", "initial_source_type": v.get("source_type"),
                    "source_quote": "", "critical": bool(v.get("critical", True)),
                    "rationale": sanitize_public_text(str(v.get("rationale") or ""), 80),
                    "missing_initial": True,
                })
                continue
            # 数值区间排序为 lo<=ba<=hi 作为原始数值三档（情景方向由 scenario_env 的 direction 处理）
            lo, ba, hi = sorted([float(lo), float(ba), float(hi)])
            # 修正：排序后低值给 low、中值给 base、高值给 high
            st = str(v.get("source_type") or "assumption").strip()
            v_out.append({
                "var_role": str(v.get("var_role") or "").strip(),
                "id": vid, "label": label, "unit": unit_str,
                "low": round(lo, 4), "base": round(ba, 4), "high": round(hi, 4),
                "direction": "lower_better" if v.get("direction") == "lower_better" else "higher_better",
                "source_type": st,
                "source_quote": sanitize_public_text(str(v.get("source_quote") or ""), 160),
                "critical": bool(v.get("critical", True)),
                "rationale": sanitize_public_text(str(v.get("rationale") or ""), 80),
            })
        pe_u = u.get("pe") if isinstance(u.get("pe"), dict) else None
        # 过滤伪转换变量：如“收入折算单价 元/元 = 1.0”（没有物理意义，会在公式里多余引入变量）
        _v_clean = [v for v in v_out if not (str(v.get("unit")) in ("元/元", "万/万") or (v.get("base") == 1.0 and "折算" in str(v.get("label"))))]
        v_out = _v_clean if _v_clean else v_out
        uo = {
            "id": uid, "name": sanitize_public_text(str(u.get("name") or f"分部{idx + 1}"), 40),
            "role": role, "pricing_power": pp, "topology": topo,
            "qty_is_capacity": bool(u.get("qty_is_capacity", False)),  # 默认 qty 为销量，防止误乘利用率
            "variables": v_out, "pe": pe_u,
        }
        if u.get("profit_mode"):
            uo["profit_mode"] = str(u["profit_mode"])
        if u.get("output_is_mcap"):
            uo["output_is_mcap"] = True
        if _f(u.get("weight_factor")):
            uo["weight_factor"] = float(u["weight_factor"])
        if _f(u.get("weight_kg")):
            uo["weight_kg"] = float(u["weight_kg"])
        if u.get("expression") and u.get("custom_expression_verified"):
            try:
                validate_expr_syntax(str(u["expression"]), {x["id"] for x in v_out})
                uo["expression"] = str(u["expression"])
            except FormulaError as e:
                errors.append(f"单元 {uo['name']} 自定义表达式非法: {e}")
        units_out.append(uo)

    # T6 特例放行无变量；其余单元做结构性预检（在证据回填前允许缺数值但记录，不允许全空非 T6）
    for u in units_out:
        if u["topology"] == "T6":
            continue
        if not u["variables"]:
            errors.append(f"非资产底业务单元[{u['name']}] variables 为空")

    pe_top = obj.get("pe") if isinstance(obj.get("pe"), dict) else {}
    pe_out = {}
    for k in ("low", "base", "high"):
        if _f(pe_top.get(k)) is not None:
            pe_out[k] = float(pe_top[k])

    bridge_out = []
    for i, b in enumerate(obj.get("bridge_items") or []):
        if not isinstance(b, dict):
            continue
        b_lo, b_ba, b_hi = _f(b.get("low")), _f(b.get("base")), _f(b.get("high"))
        if b_ba is None and b_lo is None and b_hi is None:
            continue
        vals = [x for x in (b_lo, b_ba, b_hi) if x is not None]
        n_lo, n_hi = min(vals), max(vals)
        n_ba = b_ba if b_ba is not None else round((n_lo + n_hi) / 2, 4)
        bridge_out.append({
            "id": str(b.get("id") or f"b{i + 1}"), "label": sanitize_public_text(str(b.get("label") or "调整项"), 40),
            "low": n_lo, "base": n_ba, "high": n_hi,
            "sign": -1 if _f(b.get("sign")) == -1 else 1,
            "source_type": str(b.get("source_type") or "assumption"),
            "source_quote": sanitize_public_text(str(b.get("source_quote") or ""), 120),
        })

    queries = [sanitize_public_text(str(q), 120) for q in (obj.get("search_queries") or []) if isinstance(q, str) and q.strip()][:5]

    out = {
        "title": sanitize_public_text(str(obj.get("title") or "主营驱动估值"), 90),
        "pricing_power": top_pp if top_pp in VALID_PRICING_POWER else "differentiated_leader",
        "valuation_mode": val_mode,
        "why_not_volume_price": sanitize_public_text(str(obj.get("why_not_volume_price") or ""), 200),
        "run_rate_hints": obj.get("run_rate_hints") if isinstance(obj.get("run_rate_hints"), dict) else {},
        "minority_ratio_override": _f(obj.get("minority_ratio_override")),
        "business_units": units_out,
        "bridge_items": bridge_out,
        "pe": pe_out or {"low": 10.0, "base": 15.0, "high": 20.0},
        "search_queries": queries,
        "missing_critical_ids": [str(x) for x in (obj.get("missing_critical_ids") or [])][:10],
        "_validation_warnings": errors,
    }
    # 硬错误（结构性损坏）抛错；_validation_warnings 里非致命项保留但若无任何可用单元则抛错
    hard_errs = [e for e in errors if "不在 T1" in e or "variables 为空" in e or "表达式非法" in e or "非法 valuation_mode" in e]
    if hard_errs:
        raise ValueError("；".join(hard_errs))
    if not units_out:
        raise ValueError("无有效业务单元")
    return out


def _has_kw(text: str, kws: tuple[str, ...]) -> bool:
    return any(k in text for k in kws)


def fallback_blueprint(raw_data: dict, profile, forensics: dict, reason: str = "") -> dict:
    """LLM 解构失败时的纯规则保底解构（基于分部毛利贡献、行业定价属性、利润正负）。"""
    p = raw_data.get("profile") or {}
    hl = raw_data.get("highlight") or {}
    ind_text = str(p.get("industry") or "") + " " + " ".join(str(x) for x in (hl.get("industry_l3") or []))
    d = getattr(profile, "derived", {}) or {}
    np_ttm = _f(d.get("ttm_net_profit"))
    pos_avg = _f(d.get("recent4_positive_avg"))
    div_tot = _f(d.get("annual_dividend_total"))
    y10 = _f(d.get("yield_10y"))
    shares = _f(d.get("total_shares")) or 1.0

    is_bank = "银行" in ind_text
    is_cyc = any(k in ind_text for k in ("养殖", "生猪", "有色", "煤炭", "钢铁", "化工", "石油", "航运", "水泥", "锂"))
    is_mfg = any(k in ind_text for k in ("电子", "汽车", "机械", "电器", "设备", "制造", "光伏", "电池", "通信"))
    is_brand = any(k in ind_text for k in ("食品", "饮料", "酒", "乳", "调味", "医药", "消费", "家电"))

    # 亏损且净资产为正 → T6 资产参考底
    if (np_ttm is None or np_ttm <= 0) and not pos_avg and (forensics.get("parentEquity") or 0) > 0:
        return {
            "title": "利润锚失效：资产参考底评估（规则保底）",
            "pricing_power": "commodity_cyclical" if is_cyc else "differentiated_leader",
            "valuation_mode": "pe",
            "why_not_volume_price": "当前 TTM 亏损且缺少可靠正盈利基线，不虚构盈利预测，改用资产参考底（规则保底）",
            "business_units": [{
                "id": "u1", "name": p.get("industry") or "主营业务", "role": "core_cashcow",
                "pricing_power": "commodity_cyclical", "topology": "T6", "variables": [], "pe": None,
            }],
            "bridge_items": [], "pe": {"low": 10.0, "base": 15.0, "high": 20.0},
            "search_queries": [f"{raw_data.get('name')} 最新产销量 单价 成本 业绩预告"],
            "_fallback_reason": reason,
        }

    np_use = np_ttm if (np_ttm and np_ttm > 0) else (pos_avg or 1.0)
    pe = {"low": 12.0, "base": 15.0, "high": 20.0}
    pp = "differentiated_leader"
    if is_bank or (div_tot and y10 and (d.get("dividend_yield") or 0) >= 3.5 and not is_cyc):
        # 银行按利润×PB 交叉，不走分红债硬套
        pe = {"low": 10.0, "base": 14.0, "high": 18.0} if not is_bank else {"low": 5.0, "base": 6.5, "high": 8.0}
        pp = "monopoly_brand" if not is_bank else "toll_spread_processor"
    elif is_cyc:
        pp = "commodity_cyclical"
        pe = {"low": 8.0, "base": 10.0, "high": 12.0}
    elif is_mfg and not is_brand:
        pp = "differentiated_leader"
        pe = {"low": 15.0, "base": 20.0, "high": 25.0}

    # 用 TTM 净利作保守基线（亏损子公司拖累已由合并报表反映，不重复扣减）
    fin_q = (raw_data.get("finance") or {}).get("quarterly") or []
    q_revs = [_f(q.get("net_profit")) for q in fin_q[:4]]
    run_rate_np = round(sum(x for x in q_revs if x is not None), 4) if len(q_revs) >= 3 and all(x is not None for x in q_revs) else None
    base_np = round(run_rate_np, 4) if (run_rate_np and run_rate_np > 0) else round(np_use, 4)
    bp = {
        "title": f"{p.get('industry') or '主业'}正常化利润×生态位PE（规则保底：{reason[:24] if reason else '无外部解构'}）",
        "pricing_power": pp, "valuation_mode": "pe",
        "why_not_volume_price": "规则保底：解构器未给出具体产品量价对，按公司合并正常化利润为基线，并列出关键业务量价补充查询",
        "business_units": [{
            "id": "u1", "name": str(p.get("industry") or "主营业务")[:20],
            "role": "core_cashcow", "pricing_power": pp, "topology": "T5",
            "qty_is_capacity": False,
            "variables": [{
                "id": "profit", "label": "可持续归母净利", "unit": "亿元",
                "low": round(base_np * 0.85, 3), "base": base_np, "high": round(base_np * 1.2, 3),
                "direction": "higher_better", "source_type": "fact_base", "source_quote": "底座 TTM/近4季归母净利",
                "critical": True, "rationale": "底座财报归母净利作为正常化初值",
            }],
            "pe": pe,
        }],
        "bridge_items": [], "pe": pe,
        "search_queries": [
            f"{raw_data.get('name')} 核心产品 销量 单价 产能利用率 最新季报",
            f"{raw_data.get('name')} 主要原材料 成本 价格 毛利率 2026",
        ],
        "_fallback_reason": reason,
    }
    return bp


def deconstruct(raw_data: dict, profile, forensics: dict, case_cards_text: str,
                llm) -> tuple[dict, int, list[str]]:
    """调用 LLM 解构（最多 2 次尝试），失败回退规则保底。返回 (blueprint, llm_calls, warnings)。"""
    prompt = build_deconstruct_prompt(raw_data, profile, forensics, case_cards_text)
    llm_calls = 0
    last_err = ""
    for attempt in range(2):
        q = prompt if attempt == 0 else (
            prompt + f"\n\n[修正重试] 上一次输出未通过结构校验：{last_err}\n"
            "请重新输出严格合法的 JSON（不要代码块），确保 business_units 为 1–4 个、每个非 T6 单元有 2–5 个带单位与数值的 variables、"
            "valuation_mode 取 pe/sotp_pe/direct_mcap/dividend_bond、变量 low/base/high 为递增数值。"
        )
        try:
            llm_calls += 1
            obj = llm.chat_json(DECONSTRUCT_SYSTEM, q)
            bp = validate_blueprint(obj)
            # 保存 LLM 自报变量来源（official/exchange_filing 初值须经证据核验才能进 reliable）
            for u in bp["business_units"]:
                for v in u.get("variables") or []:
                    init_st = str(v.get("source_type") or "assumption").lower()
                    if init_st in ("exchange_filing", "official", "company_ir", "fact_base", "derived"):
                        # 初值来自模型声称：若是底座能直接对应的指标后续 resolve 会改写来源，否则标 initial_llm_claim
                        v["claimed_source"] = init_st
                        v["source_type"] = "assumption"  # 默认先按模型初值，证据核验后升级！
            return bp, llm_calls, []
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:200]
            import logging
            logging.getLogger(__name__).info(f"[deconstruct] 第 {attempt+1} 次输出未过校验: {last_err}")
    fb = fallback_blueprint(raw_data, profile, forensics, reason=last_err or "JSON 校验失败")
    return fb, llm_calls, [f"解构器回退规则保底：{last_err[:80]}"]


# ---------------------------------------------------------------------------
# 证据/底座数值回填（纯 Python）
# ---------------------------------------------------------------------------

def _fill_from_base(v: dict, profile, raw_data: dict, forensics: dict) -> Optional[tuple]:
    """底座精确回填（严格防错配）：
    - 只有“合并/全公司/整体”营收或净利（或无分部修饰的短标签）才直接填公司 TTM 营收/净利；
    - 分部变量绝不直接填公司总营收或总净利，由 resolve_assumptions 的占比分配按分部真实收入/毛利占比处理！
    """
    d = getattr(profile, "derived", {}) or {}
    u = str(v.get("unit") or "")
    lbl = str(v.get("label") or "")
    raw_lbl = lbl + str(v.get("id") or "")
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    rev = _f(ttm.get("revenue"))
    np_ttm = _f(ttm.get("net_profit"))

    seg_modifiers = ("消费电子", "汽车", "通讯", "通信", "算力", "屠宰", "肉食", "饲料", "养殖", "生猪", "铜", "锂", "光伏", "储能", "酒", "乳",
                     "家电", "空调", "冰箱", "银行", "证券", "保险", "地产", "物业", "海外", "境内", "国内", "国际", "BOPET", "光学", "聚酯", "热缩", "榨菜", "泡菜")
    is_segment_specific = any(m in lbl for m in seg_modifiers)
    is_explicit_total = any(k in lbl for k in ("合并", "全公司", "整体", "公司合计", "总计"))
    is_short_plain = len(lbl) <= 8 and not is_segment_specific

    if unit_group(u) == "money":
        if any(k in raw_lbl for k in ("分红", "股利")) and d.get("annual_dividend_total"):
            return float(d["annual_dividend_total"]), f"底座年度汇总分红 {d['annual_dividend_total']}亿", "dividend_base"
        if (any(k in lbl for k in ("净利", "归母", "盈利")) and "扣非" not in lbl) and (is_explicit_total or is_short_plain or (v.get("var_role") == "profit" and not is_segment_specific)):
            base_np = forensics.get("sustainableProfit") if ("可持续" in lbl or "正常化" in lbl) else np_ttm
            if base_np and base_np > 0:
                return float(base_np), f"底座利润 {round(base_np, 3)}亿", "profit_base"
        if ("营收" in lbl or "收入" in lbl or "销售额" in lbl) and (is_explicit_total or is_short_plain):
            if rev and rev > 0:
                return float(rev), f"底座合并TTM营收 {rev}亿", "revenue_base"
    if unit_group(u) == "percent":
        if ("国债" in lbl or "无风险" in lbl or "yield" in lbl.lower()) and d.get("yield_10y"):
            return float(d["yield_10y"]), f"底座10年期国债收益率 {d['yield_10y']}%", "yield_base"
        if "净利率" in lbl and d.get("ttm_net_margin") is not None and (is_explicit_total or is_short_plain):
            return float(d["ttm_net_margin"]), f"底座合并 TTM 净利率 {d['ttm_net_margin']}%", "margin_base"
        if "毛利率" in lbl and forensics.get("currentGrossMarginYtd") is not None and (is_explicit_total or is_short_plain):
            return float(forensics["currentGrossMarginYtd"]), f"底座毛利率 {forensics['currentGrossMarginYtd']}%", "gm_base"
    return None


def resolve_assumptions(bp: dict, profile, forensics: dict, raw_data: dict,
                        evidence_map: dict[str, dict]) -> tuple[dict, dict, list[str]]:
    """把底座事实与检索证据回填到蓝图的叶变量上。

    evidence_map: {var_id: {value, value_high, unit, period, source_type, quote, source_label, quote_verified}}
    返回 (解析后 bp, run_rate_hints, notes)。
    """
    out = json.loads(json.dumps(bp, ensure_ascii=False))  # deep copy via json
    run_rate_hints: dict[str, float] = {}
    notes: list[str] = []

    # 计算单季运行率年化（用于新五丰进度门禁 run_rate）
    qs = ((raw_data.get("finance") or {}).get("quarterly") or [])[:2]
    if qs and _f(qs[0].get("revenue")):
        run_rate_rev = round(float(qs[0]["revenue"]) * 4.0, 2)

    # 1. 把 evidence_map 映射到变量 id（支持 unit_id__vid 前缀或裸 vid）
    for u in out.get("business_units") or []:
        for v in u.get("variables") or []:
            vid = v["id"]
            ev = evidence_map.get(vid) or evidence_map.get(f"{u['id']}__{vid}")
            matched_from = None
            if ev and ev.get("value") is not None and ev.get("source_type") not in ("not_found",):
                val = _f(ev.get("value"))
                hi = _f(ev.get("value_high"))
                if val is not None:
                    # 同量纲核验 + 指标合理性检查（防止把营收金额当利润、把单月出栏量当全年出栏量）
                    eu_unit = str(ev.get("unit") or v.get("unit") or "")
                    reject_ev = False
                    reject_why = ""
                    ug_v = unit_group(v.get("unit") or "")
                    lbl_v = str(v.get("label") or "")
                    # 利润变量：搜到的金额若超过合并 TTM 净利 3 倍以上且原单位是金额，几乎一定搜成了营收（如 12.74 亿营收当利润塞给 1 亿净利的分部）
                    np_ttm_chk = _f((forensics or {}).get("ttmNetProfit"))
                    if unit_group(eu_unit) == "money" and "利润" in lbl_v and np_ttm_chk and np_ttm_chk > 0:
                        from .formula_engine import money_unit_to_yi_factor
                        val_yi = val * money_unit_to_yi_factor(eu_unit)
                        if val_yi > np_ttm_chk * 3.0 and abs(val_yi - np_ttm_chk) > np_ttm_chk * 2.5:
                            # 若只是全公司合并利润本身（lbl 很短且等于 TTM）允许，分部利润超 3 倍拒绝
                            if len(lbl_v) > 8 or val_yi > np_ttm_chk * 3.5:
                                reject_ev = True
                                reject_why = f"证据数值 {val}{eu_unit}（{round(val_yi,2)}亿）远超合并TTM净利{np_ttm_chk}亿的3倍，疑为错抓营收/口径"
                    # 数量变量：若变量为“年销量/年出栏/全年产量”而证据来自月度简报（quote 含“月份”且无“累计”），不能把单月当全年
                    if (not reject_ev and ug_v == "volume" and any(w in lbl_v for w in ("年销量", "全年", "年度销量", "年出栏", "出栏量", "销量", "产量"))
                            and "累计" not in str(ev.get("quote") or "") and "月份" in str(ev.get("quote") or "")):
                        # 单月数据：若能从 quote 的同比推不出年化则保守不采用单月为年度事实，交由 research 查年累计或标 assumption
                        # 但若有 run_rate（单月×12）可折算为参考：label 明确月度则按 ×12 折算成年化运行率并标 industry_data(推算)
                        v["_monthly_single_ev"] = True
                        val_y = val * 12.0
                        if hi is not None:
                            hi = hi * 12.0
                        notes.append(f"{v.get('label')} 证据为单月值 {val}{eu_unit}，暂按月×12折年化 {round(val_y,1)}（后续优先取累计值）")
                        val = val_y
                    if not reject_ev and unit_group(eu_unit) == unit_group(v.get("unit") or ""):
                        lo_v, hi_v = (min(val, hi), max(val, hi)) if hi is not None else (val * 0.95, val * 1.05)
                        v["low"], v["base"], v["high"] = round(lo_v, 4), round(val, 4), round(hi_v, 4)
                        v["unit"] = eu_unit
                        # 若做过单月年化折算，来源降为 derived 代理（非原生披露值）→ reference
                        st_ev = "industry_data" if v.pop("_monthly_single_ev", False) else str(ev.get("source_type") or "industry_data")
                        v["source_type"] = st_ev
                        v["source_quote"] = sanitize_public_text(str(ev.get("quote") or ev.get("source_label") or ""), 160)
                        v["quote_verified"] = ev.get("quote_verified", True) and (st_ev != "industry_data" or not v.get("_annualized"))
                        v["period"] = str(ev.get("period") or "")
                        v["origin"] = "evidence"
                        notes.append(f"{v.get('label')} 采用证据值 {v['low']}/{v['base']}/{v['high']} {v['unit']}（{v['source_type']}）")
                        matched_from = "evidence"
                    elif reject_ev:
                        v["searched_missing"] = True
                        notes.append(reject_why + " → 弃用该错误证据，不用它硬拍")

            if matched_from:
                # 若该变量是物理量且为最新披露事实，顺便记 run_rate（年化由审计门禁判断）
                continue

            # 单位成本推导回退（纯 Python 精确恒等式）：若 cost（单位成本）未查到，而同单元 price（售价）已知，
            # 用底座该分部（或整体）毛利率推导 cost = price × (1 − 毛利率)，标 derived 推算 → reference_only。
            # （不跨报告期用“半年收入÷季度销量”硬除 ASP，避免 814 元轮胎类口径错配！）
            if not matched_from and (v.get("var_role") == "cost" or "成本" in str(v.get("label"))) and v.get("source_type") == "not_found":
                _pr_sib = next((x for x in u.get("variables") or [] if x is not v and (x.get("var_role") == "price" or ("价" in str(x.get("label")) and unit_group(x.get("unit") or "") == "price")) and x.get("base") and x.get("source_type") not in ("not_found", "unverified_text")), None)
                if _pr_sib is not None:
                    # 找该分部毛利率（优先分部毛利匹配）
                    _gm_use = None
                    for _sg in (raw_data.get("segments") or []):
                        if isinstance(_sg, dict):
                            _gm_v = _f(_sg.get("gross_margin"))
                            if _gm_v is not None and _gm_v > 1:
                                # 简单取主营毛利率或整体毛利率兜底（分部毛利率若匹配不上用整体）
                                _in2 = str(_sg.get("item") or "")
                                if len(_in2) >= 2 and _in2[:2] in str(u.get("name")):
                                    _gm_use = _gm_v
                                    break
                    if _gm_use is None:
                        _gm_use = _f(forensics.get("currentGrossMarginYtd")) or _f(((raw_data.get("finance") or {}).get("income") or [{}])[0].get("gross_margin"))
                    if _gm_use and 0 < _gm_use < 85:
                        _gm_frac = _gm_use / 100.0
                        # 净利率 margin 变量若也有，直接用 净利率 当利润率近似利润推导（cost 口径为完全成本含税费时比毛利口径略低）
                        _nm_v = next((x for x in u.get("variables") or [] if unit_group(x.get("unit") or "") == "percent" and "净利率" in str(x.get("label")) and x.get("base")), None)
                        _m_frac = (_f(_nm_v.get("base")) / 100.0) if (_nm_v and _f(_nm_v.get("base")) and 0 < _f(_nm_v.get("base")) < 70) else _gm_frac
                        _c_der = round(_pr_sib["base"] * (1.0 - _m_frac), 4)
                        if _c_der > 0 and _c_der < _pr_sib["base"] * 1.1:
                            v["low"], v["base"], v["high"] = round(_c_der * 1.04, 4), _c_der, round(_c_der * 1.12, 4)
                            v["unit"] = _pr_sib.get("unit") or v.get("unit")
                            v["source_type"] = "industry_data"  # 推算成本 → reference_only（绝不冒充公告披露成本）
                            v["direction"] = "lower_better"
                            v["source_quote"] = f"未查到直接单位成本披露，按售价{_pr_sib['base']}×(1−利润率{round(_m_frac*100,2)}%)推算≈{_c_der}{v['unit']}（推算口径）"
                            notes.append(f"{u.get('name')} 单位成本未直接披露，按售价×(1−利润率)推算≈{_c_der}{v['unit']}（标推算 → reference）")
                            matched_from = "derived_cost"

            if matched_from:
                continue

            # 未被外部证据命中：尝试从底座财报回填精确指标
            fb = _fill_from_base(v, profile, raw_data, forensics)
            if fb is not None:
                val, qtxt, kind = fb
                v["low"], v["base"], v["high"] = round(val * 0.9, 4), round(val, 4), round(val * 1.1, 4)
                v["source_type"] = "fact_base"
                v["source_quote"] = qtxt
                v["origin"] = "fact_base"
                notes.append(f"{v.get('label')} 取底座财报值 {val}（{qtxt}）")
                continue

            # 既无证据又无底座直对指标：
            # 若变量被标记为需要联网核实（在 search 候选里且本次搜索明确查了但没查到可信值）→ 记 not_found，不拿模型初值冒充
            if v.get("searched_missing") or v.get("_searched_missing"):
                v["source_type"] = "not_found"
                v["low"] = v["base"] = v["high"] = None
                notes.append(f"{v.get('label')} 联网检索未找到可核验数值，标记 not_found（不用模型初值硬拍）")
            else:
                # 未触发搜索（非关键/搜索关闭）或纯利润率/PE类内部参数：保留模型初值，但标 assumption → reference_only
                v["source_type"] = "assumption"
                notes.append(f"{v.get('label')} 保留解构初值 {v.get('low')}/{v.get('base')}/{v.get('high')}（assumption，参考性质）")

    # ---- 核心 T1 量价残缺时的诚实降级兜底（不让核心生意因缺一个价格/成本直接崩盘）----
    # 策略：若核心单元已知“销量 vol”（官方/检索证据），而“单价 price”或“成本 cost”未查到（not_found）：
    #   构造“吨均归母净利 = 公司可持续归母净利 ÷ 年度销量”（若分部利润已按占比分配则用该分部利润÷该分部销量），
    #   把模型改成 销量 × 单位净利（unit_profit_direct），来源标 derived_proxy（推算 → 状态强制 reference_only）；
    #   若连销量也未查到，则整个核心单元转 insufficient（由审计判定）。
    for u in out.get("business_units") or []:
        if u.get("topology") != "T1":
            continue
        _vol_v = next((v for v in u.get("variables") or [] if v.get("var_role") == "qty" or (unit_group(v.get("unit") or "") == "volume" and v.get("base"))), None)
        _missing_others = [v for v in u.get("variables") or [] if v is not _vol_v and v.get("source_type") == "not_found" and (v.get("var_role") in ("price", "cost") or unit_group(v.get("unit") or "") == "price" or "价" in str(v.get("label")) or "成本" in str(v.get("label")))]
        if (_vol_v and _vol_v.get("base") and _vol_v["base"] > 0 and _missing_others and unit_group(_vol_v.get("unit") or "") == "volume"
                and _vol_v.get("source_type") in ("exchange_filing", "company_ir", "fact_base", "industry_data")):
            # 有官方/可靠销量，但价格或成本缺失：推导“单位净利”代理
            from .formula_engine import revenue_factor_yi, FormulaError
            # 选一个与新变量同分母的单位单位：用元/<计数或重量单位>，或直接保留原 _missing_others[0] 的单位（若它也是价格单位）
            # 单位净利单位 = “元/每吨或元/每头或元/每条”：由数量单位推出分母
            qu = str(_vol_v.get("unit") or "万吨")
            den_tok = qu[1:] if qu.startswith("万") else (qu[1:] if qu.startswith("亿") else qu)
            up_unit = f"元/{den_tok}" if not den_tok.startswith("元") else den_tok
            # 归属利润基数：优先用该分部毛利占比×可持续净利，否则用整体可持续净利（单核心单元时）
            np_sus_p = _f(forensics.get("sustainableProfit")) or _f(forensics.get("ttmNetProfit"))
            # 若存在多个 T1 单元同时需要吨净利代理，按各单元毛利/数量份额占比分摊总利润（不重复计全公司利润）
            _t1_cnt = len([x for x in out.get("business_units") or [] if x.get("topology") == "T1"])
            if np_sus_p and _t1_cnt > 1:
                np_sus_p = round(np_sus_p / _t1_cnt, 4)
            if np_sus_p and np_sus_p > 0:
                # 销量年化一致性检查：若销量来自单季（quote 含“季度”且不含累计），年化 ×4
                qtxt = str(_vol_v.get("source_quote") or "") + str(_vol_v.get("period") or "") + str(_vol_v.get("unit") or "") + str(evidence_map.get(_vol_v["id"], {}).get("source_label") or "")
                vol_annual = float(_vol_v["base"])
                vol_note = ""
                # 若销量证据明确是单季口径（如赛轮 Q3 销量 2433.79 万条），把 vol 变量自身三档同步年化×4，保证量纲与年利润严格一致
                if ("季度" in qtxt or "Q1" in qtxt or "Q3" in qtxt or "Q2" in qtxt or "Q4" in qtxt or re.match(r"^\d{1,2}$", str(_vol_v.get("period") or "")[:2])) and "累计" not in qtxt and "全年" not in str(_vol_v.get("label") or "") and "年" not in str(_vol_v.get("label") or ""):
                    _vol_v["low"] = round((_vol_v.get("low") or _vol_v["base"] * 0.95) * 4.0, 2)
                    _vol_v["base"] = round(vol_annual * 4.0, 2)
                    _vol_v["high"] = round((_vol_v.get("high") or _vol_v["base"] * 1.05) * 4.0, 2)
                    _vol_v["label"] = str(_vol_v.get("label") or "销量")[:14] + "（年化）"
                    _vol_v["source_quote"] = (qtxt[:80] + "｜按单季×4年化处理（origin=system 线性外推，非全年指引）")
                    vol_annual = float(_vol_v["base"])
                    vol_note = "（单季销量已同步年化×4）"
                # 单位换算因子：vol_unit × up_unit → 亿元
                try:
                    _f_up, _ = revenue_factor_yi(qu, up_unit)
                    up_np = round((np_sus_p / _f_up) / vol_annual, 4)  # np_sus_p = vol × up_np × f_up → up_np = np_sus_p/(vol*f_up)
                    if up_np > 0:
                        # 移除残缺 price/cost 变量，插入单位净利变量（标记为推算 → reference_only）
                        u["variables"] = [x for x in u["variables"] if x not in _missing_others]
                        # 移除利用率（若非产能口径重复乘）
                        u["variables"].append({
                            "id": "unit_np_proxy", "var_role": "unit_profit",
                            "label": f"单位净利代理（{den_tok}均归母净利）", "unit": up_unit,
                            "low": round(up_np * 0.8, 4), "base": up_np, "high": round(up_np * 1.25, 4),
                            "direction": "higher_better", "source_type": "derived_proxy",
                            "source_quote": f"单位净利未直接披露，按可持续归母净利{round(np_sus_p,1)}亿÷{qu}销量{round(vol_annual,1)}{vol_note}推算≈{up_np}{up_unit}（推算代理）",
                            "critical": True, "origin": "derived_proxy",
                        })
                        u["profit_mode"] = "unit_profit_direct"
                        notes.append(f"{u.get('name')} 价格/成本未查到但销量已验证：改用‘销量×推算单位净利({up_np}{up_unit})’口径（derived_proxy → reference_only，不拿未查到拍数入公式）")
                except Exception:
                    pass

    # ---- 分部利润守恒与合理性护栏（纯 Python 硬护栏，消灭 LLM 拍分部利润导致总市值失真）----
    from .formula_engine import money_unit_to_yi_factor
    np_ttm_cons = _f(forensics.get("ttmNetProfit"))
    sd_h = ((raw_data.get("segment_detail") or {}).get("segment_history") or [])
    seg_rows_latest = (sd_h[0].get("items") or []) if sd_h else []

    def _seg_share_for_unit(u: dict) -> Optional[float]:
        uname = str(u.get("name") or "")
        if not seg_rows_latest or not uname:
            return None
        best_it, best_sc = None, 0
        for it in seg_rows_latest:
            iname = str(it.get("item") or "")
            if not iname:
                continue
            sc = 0
            if uname == iname:
                sc = 100
            elif iname in uname:
                sc = 50 + len(iname)
            elif uname in iname:
                sc = 40 + len(uname)
            else:
                for klen in (4, 3, 2):
                    hit = any(uname[i:i + klen] in iname for i in range(max(1, len(uname) - klen + 1)))
                    if hit:
                        sc = klen * 8
                        break
            if sc > best_sc:
                best_sc, best_it = sc, it
        if best_it is None or best_sc < 16:
            return None
        gp_pct = _f(best_it.get("gross_profit_pct"))
        rev_pct = _f(best_it.get("revenue_pct"))
        if gp_pct is not None and gp_pct > 0:
            return min(gp_pct, 100.0) / 100.0
        if rev_pct is not None and rev_pct > 0:
            return rev_pct / 100.0
        return None

    non_t6_units = [u for u in (out.get("business_units") or []) if u.get("topology") != "T6"]
    for u in non_t6_units:
        for v in u.get("variables") or []:
            is_money_profit = unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or v.get("var_role") == "profit")
            if not is_money_profit:
                continue
            v["_unit_already_yi"] = True
            # 先把货币单位统一成亿元数值（万元→亿元）
            mf = money_unit_to_yi_factor(v.get("unit") or "")
            if abs(mf - 1.0) > 1e-9:
                v["low"], v["base"], v["high"] = round(v["low"] * mf, 6), round(v["base"] * mf, 6), round(v["high"] * mf, 6)
                v["unit"] = "亿元"
            share = _seg_share_for_unit(u)
            cur_b = _f(v.get("base")) or 0.0
            unreasonable = (np_ttm_cons and np_ttm_cons > 0 and (cur_b > np_ttm_cons * 1.5 or cur_b <= 0)) or (v.get("source_type") in ("not_found", "unverified_text"))
            if np_ttm_cons and np_ttm_cons > 0 and share is not None and share > 0:
                # 对非整体单一 T5 的分部利润单元：用“合并 TTM 利润×分部毛利占比”确定性分配（避免模型拍数与搜错营收）
                if (v.get("origin") != "evidence" or unreasonable) and (v.get("source_type") != "fact_base" or unreasonable):
                    alloc = round(np_ttm_cons * min(share, 1.0), 4)
                    v["low"], v["base"], v["high"] = round(alloc * 0.9, 4), alloc, round(alloc * 1.15, 4)
                    v["source_type"] = "fact_base" if v.get("origin") != "evidence" else "assumption"
                    v["source_quote"] = f"合并TTM归母净利{np_ttm_cons}亿×该分部毛利/收入占比{round(share*100,1)}%确定性分配"
                    notes.append(f"{u.get('name')} 利润按合并利润×分部占比{round(share*100,1)}%分配为 {alloc} 亿（原值 {cur_b}）")
            if v.get("source_type") == "not_found":
                # 次要分部查不到：非关键处理（不给整股判 insufficient），保留校准值或按 0 处理
                # 注意：不修改 critical 标志——若它是核心主驱动的必需变量，仍由审计器判定缺失；
                # 但将初值清空为 None，确保后续即使因角色降级保留在树里也绝不会把未查到的拍数当数值求值！
                v["low"] = v["base"] = v["high"] = None
                v["value"] = None

    # 分部收入匹配与守恒（纯 Python）：分部营收变量优先按 F9 分部表对应项收入填入（收入占比），且所有分部营收之和 ≤ 合并营收×1.05！
    rev_ttm_tot = _f(((raw_data.get("finance") or {}).get("ttm") or {}).get("revenue"))
    sd_items_for_rev = (seg_rows_latest or raw_data.get("segments") or [])
    for u in non_t6_units:
        for v in u.get("variables") or []:
            u_s = str(v.get("unit") or "")
            lbl_v = str(v.get("label") or "")
            if unit_group(u_s) == "money" and any(k in lbl_v for k in ("收入", "营收", "销售额")) and "单价" not in lbl_v:
                v["_unit_already_yi"] = True
                # 找该分部对应的真实分部收入
                sh_seg = None
                for _it in sd_items_for_rev:
                    _inm = str(_it.get("item") or "")
                    if not _inm:
                        continue
                    # 匹配业务名关键词（如“消费电子”“汽车电子”“通信/通讯”“屠宰”）
                    if any(k in _inm and k in (str(u.get("name")) + lbl_v) for k in ("消费电子", "汽车", "通讯", "通信", "算力", "屠宰", "榨菜", "泡菜", "光学", "聚酯", "热缩", "BOPET", "饲料", "养殖")):
                        _rv_it = _f(_it.get("revenue"))
                        if _rv_it and _rv_it > 0:
                            sh_seg = _rv_it
                            break
                if sh_seg is not None:
                    v["low"], v["base"], v["high"] = round(sh_seg * 0.9, 4), round(sh_seg, 4), round(sh_seg * 1.15, 4)
                    v["unit"] = "亿元"
                    v["source_type"] = "fact_base"
                    v["source_quote"] = f"底座主营构成对应分部收入 {sh_seg} 亿元（按产品分部口径）"
                elif v.get("source_type") != "evidence":
                    # 未匹配到对应分部：若为分部收入变量但初值超过公司总营收 40% 或等于总营收，用合并利润占比推算的分部营收替代
                    _sh_m = _seg_share_for_unit(u)
                    if rev_ttm_tot and rev_ttm_tot > 0 and _sh_m:
                        alloc_r = round(rev_ttm_tot * min(_sh_m, 1.0), 4)
                        v["low"], v["base"], v["high"] = round(alloc_r * 0.9, 4), alloc_r, round(alloc_r * 1.12, 4)
                        v["unit"] = "亿元"
                        v["source_type"] = "assumption" if not v.get("source_quote") else v["source_type"]
                        v["source_quote"] = f"分部收入按合并TTM营收{rev_ttm_tot}亿×该业务占比{round(_sh_m*100,1)}%估算"
                        notes.append(f"{u.get('name')} 营收变量未匹配到独立分部，按占比分配为 {alloc_r} 亿（不再直接塞全公司总营收）")

    # 分部收入总和上限门控：所有分部 money 收入变量之和不得超过合并 TTM 营收 × 1.1（防止立讯 3×3964 亿重复加总）
    rev_vars_all = []
    for u in non_t6_units:
        for v in u.get("variables") or []:
            if unit_group(v.get("unit") or "") == "money" and any(k in str(v.get("label") or "") for k in ("收入", "营收", "销售额")) and "单价" not in str(v.get("label") or ""):
                rev_vars_all.append(v)
    if len(rev_vars_all) >= 2 and rev_ttm_tot and rev_ttm_tot > 0:
        s_rev_b = sum((_f(v.get("base")) or 0.0) for v in rev_vars_all)
        if s_rev_b > rev_ttm_tot * 1.15:
            scale_r = (rev_ttm_tot / s_rev_b) * 0.98
            for v in rev_vars_all:
                v["low"] = round((v.get("low") or v["base"]) * scale_r, 4)
                v["base"] = round(v["base"] * scale_r, 4)
                v["high"] = round((v.get("high") or v["base"]) * scale_r, 4)
            notes.append(f"分部收入之和 {round(s_rev_b,1)} 亿超过合并营收 {rev_ttm_tot} 亿，已按比例收敛至合并口径（守恒护栏）")

    # 多分部利润总和守恒（无条件按权重归一）：所有 T5 利润分部的 base 之和严格等于公司可持续归母利润，
    # 防止分部权重匹配错位导致某分部只分到 0.01 亿（如安克智能创新分到 112 万元的失真）。
    t5_profit_vars = []
    for u in non_t6_units:
        if u.get("topology") != "T5" or u.get("role") == "pass_through_trade":
            continue
        for v in u.get("variables") or []:
            if unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or v.get("var_role") == "profit"):
                t5_profit_vars.append((u, v))
    # 若公司本身有正可持续利润（TTM 扣非/归母 或 近4季正常化利润）才做守恒分配
    np_sus = _f(forensics.get("sustainableProfit")) or np_ttm_cons
    if len(t5_profit_vars) >= 2 and np_sus and np_sus > 0:
        shs = []
        for u, _ in t5_profit_vars:
            s_val = _seg_share_for_unit(u)
            # 权重为 None 或极小（<1%）且是主要业务单元时给合理默认权重，防止分配坍缩
            shs.append(s_val if (s_val is not None and s_val >= 0.01) else 0.12)
        sh_sum = sum(shs) or 1.0
        for (_, v), sh in zip(t5_profit_vars, shs):
            alloc = round(np_sus * (sh / sh_sum), 4)
            v["low"], v["base"], v["high"] = round(alloc * 0.88, 4), alloc, round(alloc * 1.15, 4)
            v["unit"] = "亿元"
            v["_unit_already_yi"] = True
            v["source_type"] = "fact_base" if v.get("origin") != "evidence" else "assumption"
            v["source_quote"] = f"合并可持续归母净利{round(np_sus,2)}亿按分部毛利/收入贡献权重({round(sh/sh_sum*100,1)}%)归一分配（分部之和=总利润）"
        notes.append(f"分部 T5 利润按合并可持续利润 {round(np_sus,2)} 亿与业务权重严格归一分配（各分部之和=总利润）")

    # 量纲预配平（在审计与求值前）：
    # 1) 数量按“头/只”（万头/万只）且单价/成本分母按“公斤/kg”：自动补默认单体重量（生猪出栏均重 120kg、禽类 2.5kg、缺省 100kg）
    # 2) 成本类 price/cost 单位对齐：若 cost 与 price 分母不一致（如 price 元/kg、cost 元/头），优先统一到同一分母或换 margin 口径
    for u in out.get("business_units") or []:
        if u.get("topology") not in ("T1",):
            continue
        vol_v = next((v for v in u.get("variables") or [] if v.get("var_role") == "qty" or unit_group(v.get("unit") or "") == "volume"), None)
        pr_v = next((v for v in u.get("variables") or [] if v.get("var_role") == "price"), None)
        if pr_v is None:
            for v in u.get("variables") or []:
                if unit_group(v.get("unit") or "") == "price" and v is not vol_v:
                    pr_v = v
                    break
        cost_v = next((v for v in u.get("variables") or [] if v.get("var_role") == "cost" or "成本" in str(v.get("label"))), None)
        if vol_v and pr_v and "头" in str(vol_v.get("unit")) and "公斤" in str(pr_v.get("unit")) + str((cost_v or {}).get("unit") or ""):
            if not u.get("weight_kg"):
                u["weight_kg"] = 120.0
                u["_weight_kg_assumed"] = True
                notes.append(f"{u.get('name')} 数量为万头、单价为公斤价：按生猪/畜禽常规出栏单重 120kg 折算（origin=system 代理假设）")
                # 若带 weight_kg 折算，则该体重也是假设 → 引擎金额可算，状态由 assumption 降级控制
        # 若 cost 单位分母与 price 不同（如 price 元/公斤、cost 元/头），移除 cost 让净利率或头均利润接管
        if cost_v and pr_v:
            from .dynamic_evidence import coarse_group_of
            pu_den = str(pr_v.get("unit") or "").split("/")[-1]
            cu_den = str(cost_v.get("unit") or "").split("/")[-1]
            if pu_den != cu_den and not ("公斤" in pu_den and "kg" in cu_den or "kg" in pu_den and "公斤" in cu_den):
                # 若 cost 是元/头 而 price 是元/公斤，两者不能直接相减：移除不兼容的 cost 变量
                u["variables"] = [x for x in u["variables"] if x is not cost_v]
                notes.append(f"{u.get('name')} 成本单位({cost_v.get('unit')})与售价单位({pr_v.get('unit')})分母不同，弃用不兼容成本变量")

    # 前置结构完整性检查（在审计之前完成）：T1/T2 若既无成本又无净利率也无单位净利模式，则在此合成代理净利率（assumption）
    for u in out.get("business_units") or []:
        if u.get("topology") not in ("T1", "T2"):
            continue
        has_profit_direct = any(v.get("var_role") == "unit_profit" or "均净利" in str(v.get("label")) or "均利润" in str(v.get("label")) or "单位净利" in str(v.get("label")) for v in u.get("variables") or [])
        has_cost = any(v.get("var_role") == "cost" or "成本" in str(v.get("label")) for v in u.get("variables") or [])
        has_margin = any(v.get("var_role") == "margin" or unit_group(v.get("unit") or "") == "percent" for v in u.get("variables") or [])
        if not (has_profit_direct or has_cost or has_margin):
            nm_def = 8.0
            nm_base = _f(getattr(profile, "derived", {}).get("ttm_net_margin")) if profile is not None else None
            if nm_base is not None and nm_base > 0:
                nm_def = nm_base
            v_nm = {"id": "margin_proxy", "var_role": "margin", "label": "代理净利率（TTM/保守）", "unit": "%",
                    "low": round(nm_def * 0.85, 2), "base": round(nm_def, 2), "high": round(nm_def * 1.15, 2),
                    "direction": "higher_better", "source_type": "assumption",
                    "source_quote": "未搜到单位成本或净利率，用保守净利率代理", "critical": True}
            u["variables"].append(v_nm)
            notes.append(f"{u.get('name')} 缺少成本/净利率输入，注入代理净利率 {v_nm['base']}%（assumption → reference_only）")

    # run_rate 供进度门禁（新五丰口径：单季销量×4 作为保守线性年化运行率；无单季销量时按单季营收/单价折算）
    q_rev = _f(qs[0].get("revenue")) if qs else None
    q_np = _f(qs[0].get("net_profit")) if qs else None
    for u in out.get("business_units") or []:
        vol_v = None
        pr_v = None
        for v in u.get("variables") or []:
            ug = unit_group(v.get("unit") or "")
            lbl = str(v.get("label") or "") + v["id"]
            if ug == "volume" and any(k in lbl for k in ("销量", "产量", "出栏", "产能", "vol", "qty", "capacity", "交付", "出货")):
                vol_v = v
            if ug == "price" and any(k in lbl for k in ("价", "ASP", "price", "单价")) and "成本" not in lbl:
                pr_v = v
        if vol_v is not None:
            # 显式给了单季销量字段直接用；否则按单季营收×该分部占比/单价粗估
            q_vol = _f(vol_v.get("quarterly_volume"))
            if q_vol and q_vol > 0:
                rr = round(q_vol * 4.0, 4)
            elif q_rev and pr_v and _f(pr_v.get("base")):
                from .formula_engine import revenue_factor_yi
                try:
                    fac, _ = revenue_factor_yi(vol_v.get("unit") or "", pr_v.get("unit") or "")
                    # 单季收入÷单价得到单季数量近似（营收含多业务时偏保守取 50% 权重，避免高估 run_rate）
                    rev_share = _f(vol_v.get("rev_share_in_total")) or 0.6
                    q_est = q_rev * rev_share / (fac * float(pr_v["base"])) if fac > 0 else None
                    rr = round(q_est * 4.0, 4) if q_est else None
                except Exception:
                    rr = None
            else:
                rr = None
            if rr:
                vol_v["run_rate"] = rr
                run_rate_hints[vol_v["id"]] = rr
    # 最终不变量兜底：source_type == not_found 的变量严禁携带数值进入下游
    for _u in out.get("business_units") or []:
        for _v in _u.get("variables") or []:
            if _v.get("source_type") in ("not_found", "unverified_text") and _v.get("origin") != "derived_proxy":
                _v["low"] = _v["base"] = _v["high"] = None
                _v["value"] = None
    out["weight_kg_assumed"] = any(u.get("_weight_kg_assumed") for u in out.get("business_units") or [])
    out["run_rate_hints"] = run_rate_hints
    return out, run_rate_hints, notes
