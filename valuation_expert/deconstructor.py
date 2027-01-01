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
        {"id": "vol", "var_role": "qty", "label": "具体物理量名称（如商品猪出栏量/榨菜销量/可用客房数）", "unit": "万头/万吨/万间等", "low": 数值, "base": 数值, "high": 数值, "direction": "higher_better", "critical": true}
      ],
      "pe": {"low": 10, "base": 12, "high": 15},
      "pe_overall_skip": false
    }
  ],
  "bridge_items": [
    {"id": "b1", "label": "扣减项短名(≤8字，无则空数组)", "low": 数值, "base": 数值, "high": 数值, "sign": -1}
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
  3) **产品单一、量价口径清晰的实物主业优先用 T1 量价建模**（有单位成本用 `量×(单价−完全成本)`，无单位成本且分部净利率有披露时用 `量×单价×净利率`）；
  4) **严禁以“底座没披露销量/间夜/单价”为理由放弃 T1 量价改用 T5！** 判断用不用 T1/T2 的唯一标准是“这门生意的产品或服务有没有可量化的物理单位”（榨菜有吨销量→T1，酒店有间夜数与 RevPAR→T2，铜冶炼有阴极铜万吨产量与加工费→T1，养殖有出栏与猪价→T1，水泥有吨销量→T1）。**底座没披露的销量正是后续联网定向检索要去查的数据，你在初值里给出合理估计区间并标 critical=true 即可（引擎会把查不到销量的非主业务降级，而不是让你提前放弃量价）。** 只有多品类无统一量纲（如综合医疗器械、多 SKU 游戏矩阵、分散商贸）或纯类债分红资产才选 T5，并在 why_not_volume_price 说明具体业务原因（不得写“因为底座没披露销量”）。
  5) **bridge_items 只放利润表上的利润/费用收支项（如未并表/亏损子公司利润拖累、新业务期初投入费用，单位亿元）**，严禁把资产负债表科目（有息负债、净负债、净资产、商誉、货币资金）放进 bridge_items 当利润扣减！债务问题由含债EV交叉透镜单独诊断。
  5.5 **乳制品/调味品/食品饮料/家电等多品类成熟品牌消费龙头，以及水电/高速/公用事业高分红现金牛：必须用单单元 T5（优先 `"profit_mode": "dividend_bond"` 分红债 或 `"topology": "T5"` 可持续归母净利），严禁拆成 3 个产品线 T1 后各自拍一个无财报披露的分部净利率（拍分部净利率会人为制造 3~4 倍虚宽区间）！**
  6) **生猪/养殖/有色/煤炭/锂/化工等周期品即便当期产品售价低于完全成本（当期亏损）也必须选 T1 量价，绝对禁止因为当期亏损就放弃量价改用 T5 拍利润额！** 周期品 price 三档：low 填当前现货价（如生猪现价 8.93 元/kg），base 填正常化均衡价格预期（如 14~16 元/kg），high 填景气上沿（如 20 元/kg），cost 填公司实际完全成本（如 11.4~15.5 元/kg，direction="lower_better"）；若 price 中枢低于完全成本，系统会自动按正常猪价区间（成本×1.24–1.46）与固定中枢 PE 校准（复刻作者牧原 L1081–1088 正常猪价 20–22 元定区间 53–87 元的实战口径），三档猪价直接围绕正常猪价波动带填写。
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
    return s[:2100]


def build_deconstruct_prompt(raw_data: dict, profile, forensics: dict, case_cards_text: str) -> str:
    summary = build_base_summary(raw_data, profile, forensics)
    ann_txt = ""
    anns = raw_data.get("announcements") or []
    if anns:
        bits = []
        for a in anns[:3]:
            txt = re.sub(r"\s+", " ", str(a.get("text") or ""))[:380]
            bits.append(f"[{a.get('date')}]{a.get('title')}：{txt}")
        ann_txt = "\n## 近 180 天官方公告原文摘录（可直接作为变量初值来源，标 exchange_filing）\n" + "\n".join(bits)
    return (
        f"{DECONSTRUCT_SPEC}\n\n"
        f"## 目标公司结构化底座摘要\n{summary}\n"
        f"{ann_txt}\n\n"
        f"{case_cards_text}\n\n"
        "请基于该公司真实卖什么产品、各分部收入与毛利贡献占比、单季运行率与公告原文，输出 ValuationBlueprint JSON。"
        "【输出长度硬约束】整个 JSON 序列化后不得超过 2000 字符！"
        "每个变量只输出 id、var_role、label（≤10字）、unit、low、base、high 和 critical，禁止输出 rationale 和 source_quote 字段；"
        "title ≤22 字；search_queries 只写 3 条、每条 ≤25 字；bridge_items 最多 2 项（无则 []）。"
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






def _f9_clean_entity_segs(raw_data: dict) -> list[dict]:
    """提取 F9 非地区、非内部抵消、非汇总/其他的实体产品/业务分部行。"""
    sd = raw_data.get("segment_detail") or {}
    sh = sd.get("segment_history") or []
    raw_segs = (sh[0].get("items") if sh else None) or raw_data.get("segments") or []
    out = []
    for s in raw_segs:
        if not isinstance(s, dict):
            continue
        it = str(s.get("item") or "").strip()
        if not it or _is_region_item(it):
            continue
        if any(w in it for w in ("抵消", "抵销", "合计", "总计", "汇总", "内部销售", "内部抵", "未分配")):
            continue
        cl = _clean_seg_name(it)
        if cl in ("其他", "") or it in ("其他", "其他业务", "其他收入"):
            continue
        rp = _f(s.get("revenue_pct"))
        rv = _f(s.get("revenue"))
        gp_p = _f(s.get("gross_profit_pct"))
        out.append({"raw": s, "item": it, "revenue": rv, "revenue_pct": rp, "gp_pct": gp_p, "gm": _f(s.get("gross_margin"))})
    return out


def apply_topology_skeleton(raw_data: dict, profile, forensics: dict, bp: dict) -> tuple[dict, list[str]]:
    """确定性拓扑骨架（只依据 F9 分部营收/毛利贡献、行业周期属性、股息率与盈利状态，不看 LLM 给的 role 标签）：

    - 骨架 A（类债 dividend_bond）：股息率 ≥2.5%、非强周期、TTM 盈利 >0 的成熟品牌/公用事业现金牛（或 LLM 已选类债）→ 单单元 T5 dividend_bond。
      伊利因此恒走类债（[fairLow, midPoint] 落在偏低区），长江电力亦走类债，两次绝不漂移到分部利润。
    - 骨架 B（纯 T5 F9 闭合）：多品类组装代工（oem_contract_mfg、非强周期、TTM 盈利 >0）或 F9 ≥2 个实体分部且 LLM 全选 T5 的非强周期消费/医药多 SKU
      → F9 毛利贡献前 3 大实体分部 T5（如立讯：消费电子、汽车电子、通讯及数据中心）。
    - 骨架 C（主实体 T1 + 次要实体 T5）：**按 F9 分部营收占比（毛利占比为负时不用负权重）认定第一大实体分部为主业**，
      固定做主 T1；其余 F9 收入占比 ≥5% 的实体分部按营收占比取最多 2 个做 T5 保守利润槽位。
      → 牧原恒为 `生猪 T1 + 屠宰、肉食产品 T5`；利通恒为 `算力及相关服务 T1 + 精密金属冲压结构件 T5`（即使 LLM 把 role 标反也不受影响）。
    """
    out = json.loads(json.dumps(bp, ensure_ascii=False))
    notes: list[str] = []
    val_mode0 = str(out.get("valuation_mode") or "")
    units_in = [u for u in (out.get("business_units") or []) if u.get("topology") != "T6"]
    if not units_in:
        return out, notes

    f9_segs = _f9_clean_entity_segs(raw_data)
    ttm_np = _f(forensics.get("ttmNetProfit")) or 0.0
    ind_s = str((raw_data.get("profile") or {}).get("industry") or "")
    # 强周期行业词（除制造业通用词外）：按主业商业周期属性判断
    _cyc_ind_kw = ("养殖", "畜牧", "农林", "有色", "铜", "铝", "煤炭", "钢铁", "石油", "采矿", "磷", "化肥", "化工", "航运", "港口", "地产")
    is_cyc_ind = any(k in ind_s for k in _cyc_ind_kw) or str(out.get("pricing_power") or "") == "commodity_cyclical"
    div_y = _f((getattr(profile, "derived", {}) or {}).get("dividend_yield")) if profile is not None else None

    # ---- 骨架 A：类债分红（成熟高股息非周期现金牛，或 LLM 显式选择 dividend_bond）----
    high_div_cashcow = (div_y is not None and div_y >= 2.5 and ttm_np > 0 and not is_cyc_ind
                        and len([s for s in f9_segs if s.get("gm") is not None and (s.get("gm") or 0) < 2.0]) == 0)
    # 若主业为强周期（尽管股息率高，如磷化工周期顶分红）不走类债，除非本身体内现金流极稳的水电（公用事业）
    if val_mode0 == "dividend_bond" or out.get("_brand_div_bond_guard") or high_div_cashcow:
        # 若股息极高但为强周期行业且非公用事业，仍优先物理/利润而非类债
        if is_cyc_ind and "公用" not in ind_s and val_mode0 != "dividend_bond":
            pass
        else:
            keep = json.loads(json.dumps(units_in[0]))
            keep["id"] = "u1"
            keep["name"] = "可持续分红类债估值"
            keep["topology"] = "T5"
            keep["profit_mode"] = "dividend_bond"
            keep["pricing_power"] = "monopoly_brand"
            keep["role"] = "core_cashcow"
            keep["profit_basis"] = "parent"
            keep["variables"] = [
                {"id": "u1_div", "orig_id": "div", "var_role": "dividend", "label": "可持续年度分红总额", "unit": "亿元",
                 "low": 50.0, "base": 55.0, "high": 60.0, "direction": "higher_better", "source_type": "assumption", "critical": True},
                {"id": "u1_yield_pct", "orig_id": "yield_pct", "var_role": "yield", "label": "长期要求回报率", "unit": "%",
                 "low": 2.78, "base": 2.78, "high": 2.78, "direction": "lower_better", "source_type": "assumption", "critical": True},
            ]
            out["business_units"] = [keep]
            out["valuation_mode"] = "dividend_bond"
            out["pricing_power"] = "monopoly_brand"
            out["_skeleton_kind"] = "dividend_bond"
            notes.append("成熟高股息/类债骨架：统一采用单单元可持续分红÷长期收益率模型（股息率参考值 " + str(div_y) + "%）")
            return out, notes

    # 按 F9 营收占比降序排列实体分部（营收占比缺失时按毛利贡献）
    f9_by_rev = sorted(f9_segs, key=lambda x: (-(x["revenue_pct"] or 0), -(x["gp_pct"] or 0)))
    f9_by_gp = sorted(f9_segs, key=lambda x: (-(x["gp_pct"] or x["revenue_pct"] or 0), -(x["revenue_pct"] or 0)))

    # ---- 骨架 B：纯 T5 F9 闭合（仅多品类组装代工或明确全 T5 且主业非强周期单品量价）----
    all_llm_t5 = all(u.get("topology") == "T5" for u in units_in)
    top_pp = str(out.get("pricing_power") or units_in[0].get("pricing_power") or "")
    # 强周期且第一大实体分部营收占比 ≥35% 时不走全 T5（牧原这类生猪主业必须用 T1 量价反映猪价弹性）
    main_rev_share0 = f9_by_rev[0]["revenue_pct"] if f9_by_rev else None
    cyclic_dominant_main = is_cyc_ind and (main_rev_share0 is None or main_rev_share0 >= 35.0)
    # 仅多品类组装且第一大分部营收占比 <65%（立讯 70% 消费电子属多品类组装但 SKU 极分散；有明确物理量价主业如生猪 51%、算力 60% 走骨架 C）
    # 用行业属性区分：农林/养殖/资源/算力/专用设备制造等明确物理量主业不走纯 T5，只有 top_pp==oem_contract_mfg 且第一大分部毛利率<25%（代工组装毛利低）才走骨架B
    _m_gm0 = f9_by_rev[0].get("gm") if f9_by_rev else None
    _m_gm_val = _f(_m_gm0)
    _low_margin_assembly = (_m_gm_val is not None and _m_gm_val < 25.0) or ("消费电子" in str(f9_by_rev[0]["item"]) or "精密制造" in str(f9_by_rev[0]["item"]))
    oem_assembly = (top_pp == "oem_contract_mfg" and not cyclic_dominant_main and ttm_np > 0 and len(f9_segs) >= 2 and _low_margin_assembly)

    if oem_assembly and len(f9_segs) >= 2:
        ordered = f9_by_gp[:3]
        ordered = [s for s in ordered if (s["revenue_pct"] is None or s["revenue_pct"] >= 3.0)]
        if len(ordered) >= 2:
            base_pp = "oem_contract_mfg" if oem_assembly else (top_pp if top_pp in VALID_PRICING_POWER else "differentiated_leader")
            new_units = []
            for idx, s in enumerate(ordered):
                uid = f"u{idx + 1}"
                if base_pp == "oem_contract_mfg":
                    pe_u = {"low": 10.0, "base": 13.0, "high": 15.0} if idx == 0 else {"low": 10.0, "base": 12.0, "high": 15.0}
                    pp_unit = "oem_contract_mfg"
                else:
                    pe_u = {"low": 15.0, "base": 20.0, "high": 25.0}
                    pp_unit = base_pp
                new_units.append({
                    "id": uid, "name": s["item"][:20], "role": "core_cashcow" if idx == 0 else "secondary",
                    "pricing_power": pp_unit, "topology": "T5", "profit_basis": "parent", "qty_is_capacity": False,
                    "seg_f9_item": s["item"],
                    "variables": [{
                        "id": f"{uid}_profit", "orig_id": "profit", "var_role": "profit",
                        "label": f"{s['item'][:10]}归母利润贡献", "unit": "亿元",
                        "low": 5.0, "base": 10.0, "high": 15.0, "direction": "higher_better",
                        "source_type": "assumption", "critical": True,
                    }],
                    "pe": pe_u,
                })
            out["business_units"] = new_units
            out["valuation_mode"] = "sotp_pe"
            out["_skeleton_kind"] = "pure_t5_by_f9"
            notes.append("纯 T5 F9 分部骨架（" + "、".join(s["item"][:6] for s in ordered) + "）")
            return out, notes

    # ---- 骨架 C：按 F9 营收占比第一大实体分部为主业（做主 T1）+ 其余重要实体分部做 T5 ----
    if not f9_by_rev:
        out["business_units"] = units_in
        return out, notes
    main_seg = f9_by_rev[0]
    main_item = main_seg["item"]

    # 在 units_in 中找与 main_seg 匹配的最佳业务单元（优先 T1 且有量价变量的）
    m_cands = []
    for u in units_in:
        mseg = _match_f9_segment(str(u.get("name") or ""), [s["raw"] for s in f9_segs])
        if (mseg and str(mseg.get("item")) == main_item) or u.get("seg_f9_item") == main_item:
            m_cands.append(u)
    # 若 LLM 给的单元名字没匹配上 F9（如“算力租赁业务”与 F9“算力及相关服务”差异大），但 LLM 只有一个主驱动 T1 且主业相符，则借用它的量价变量
    if not m_cands:
        t1_llm = [u for u in units_in if u.get("topology") in ("T1", "T2", "T3")]
        # 判定某 T1 是否属于主业：变量标签与主业核心词有重叠，或它是唯一 T1 且 F9 主业营收占比>50%
        for u in t1_llm:
            lbl_all = str(u.get("name") or "") + " ".join(str(v.get("label") or "") for v in (u.get("variables") or []))
            m_core = _clean_seg_name(main_item)
            m_words = [w for w in (m_core[:2], m_core[-2:] if len(m_core) >= 2 else m_core) if len(w) >= 2]
            if any(w in lbl_all for w in m_words) or (len(t1_llm) == 1 and (main_seg["revenue_pct"] or 0) >= 50.0):
                m_cands.append(u)
    main_u = None
    # 优先选择 topology=T1 的候选（而不是 LLM 把主业错标成 T5 的候选）
    m_cands.sort(key=lambda u: (0 if u.get("topology") == "T1" else 1))
    if m_cands:
        main_u = json.loads(json.dumps(m_cands[0]))
        main_u["topology"] = "T1"
    else:
        # 兜底：从其它 T1 单元借物理量价变量或按标准量价生成占位 T1（交由 resolve_assumptions 用 F9 营收与证据回填）
        src_t1 = next((u for u in units_in if u.get("topology") == "T1"), units_in[0])
        main_u = {
            "id": "u1", "name": main_item, "topology": "T1", "role": "core_cashcow",
            "pricing_power": src_t1.get("pricing_power") or out.get("pricing_power") or "differentiated_leader",
            "qty_is_capacity": False,
            "variables": [
                {"id": "u1_vol", "orig_id": "vol", "var_role": "qty", "label": f"{main_item[:8]}销量", "unit": "万吨",
                 "low": 80, "base": 100, "high": 120, "direction": "higher_better", "source_type": "assumption", "critical": True},
                {"id": "u1_price", "orig_id": "price", "var_role": "price", "label": f"{main_item[:8]}单价", "unit": "元/公斤",
                 "low": 10, "base": 12, "high": 14, "direction": "higher_better", "source_type": "assumption", "critical": True},
            ],
        }

    # 规范主单元 id 为 u1，变量前缀为 u1_
    main_u["id"] = "u1"
    new_vars = []
    for vi, v in enumerate(main_u.get("variables") or []):
        vv = dict(v)
        old_vid = str(vv.get("id") or f"v{vi}")
        orig = str(vv.get("orig_id") or (old_vid.split("_", 1)[1] if "_" in old_vid else old_vid))
        vv["orig_id"] = orig
        vv["id"] = f"u1_{orig}" if not orig.startswith("u1_") else orig
        new_vars.append(vv)
    main_u["variables"] = new_vars
    main_u["seg_f9_item"] = main_item
    main_u["name"] = main_item
    main_u["role"] = "core_cashcow"
    # 主业在强周期行业时 pricing_power 强制 commodity_cyclical 以便触发正常猪价中枢校准（牧原 L1081 口径）
    if is_cyc_ind and top_pp == "commodity_cyclical":
        main_u["pricing_power"] = "commodity_cyclical"
    else:
        main_u["pricing_power"] = main_u.get("pricing_power") or out.get("pricing_power") or "differentiated_leader"

    # 次要实体分部：F9 中排除主业后收入占比 ≥5% 的前 2 个
    sec_segs = []
    for s in f9_by_rev:
        if s["item"] == main_item:
            continue
        rp = s["revenue_pct"]
        if rp is not None and rp < 5.0:
            continue
        # 排除与主业名字高度包含的子项（如主业“生猪”与次项“种猪”若重叠）——这里不做复杂排除，只靠 F9 行互斥（F9 分部本身互斥且剔除抵消）
        sec_segs.append(s)
        if len(sec_segs) >= 2:
            break

    final_units = [main_u]
    for idx, s in enumerate(sec_segs):
        uid = f"u{idx + 2}"
        m_u = next((u for u in units_in if _match_f9_segment(str(u.get("name") or ""), [{"item": s["item"]}])), None)
        pp_s = "oem_contract_mfg"
        # 若 F9 分部毛利率较高（>35%）用 toll_spread_processor 或保持中性保守；为稳定起见统一 T5 保守 PE 10–15
        pe_s = {"low": 10.0, "base": 13.0, "high": 15.0}
        final_units.append({
            "id": uid, "name": s["item"][:20], "role": "secondary",
            "pricing_power": pp_s, "topology": "T5", "profit_basis": "parent", "qty_is_capacity": False,
            "seg_f9_item": s["item"],
            "variables": [{
                "id": f"{uid}_profit", "orig_id": "profit", "var_role": "profit",
                "label": f"{s['item'][:10]}正常化归母利润", "unit": "亿元",
                "low": 2.0, "base": 5.0, "high": 8.0, "direction": "higher_better",
                "source_type": "assumption", "critical": True,
            }],
            "pe": pe_s,
        })
    out["business_units"] = final_units
    out["valuation_mode"] = "sotp_pe" if len(final_units) > 1 else "pe"
    out["_skeleton_kind"] = "t1_plus_secondary_t5" if len(final_units) > 1 else "t1_main"
    notes.append("主量价 T1 + F9 次要实体分部 T5 骨架对齐：" + " + ".join(f"{u['name'][:6]}({u['topology']})" for u in final_units))
    return out, notes


def _namespace_bp_at_parse(bp: dict) -> dict:
    """解构阶段统一变量 id：所有变量 id 变为 {unit_id}_{orig_id}，同步替换 custom_expression 与 u['id'] 关联。"""
    out = json.loads(json.dumps(bp, ensure_ascii=False))
    for u in (out.get("business_units") or []):
        uid = str(u.get("id") or "u1")
        u["id"] = re.sub(r"[^a-zA-Z0-9_]", "", uid) or "u1"
        uid = u["id"]
        rmap = {}
        for v in (u.get("variables") or []):
            old_id = str(v.get("id") or "v")
            new_id = old_id if old_id.startswith(f"{uid}_") else f"{uid}_{old_id}"
            rmap[old_id] = new_id
            v["orig_id"] = old_id
            v["id"] = new_id
        expr = u.get("expression")
        if expr and rmap:
            u["expression"] = re.sub(r"[A-Za-z_][A-Za-z0-9_]*", lambda m: rmap.get(m.group(0), m.group(0)), str(expr))
    return out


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
            obj = llm.chat_json(DECONSTRUCT_SYSTEM, q, temperature=0.0)
            bp = validate_blueprint(obj)
            # 保存 LLM 自报变量来源（official/exchange_filing 初值须经证据核验才能进 reliable）
            # 第一步：统一变量命名空间（所有 id 加单元前缀 u1_xxx），同步重写 custom_expression，杜绝跨单元同名串台
            bp = _namespace_bp_at_parse(bp)
            # 确定性成熟品牌护栏：股息率≥2.5%、TTM 盈利 >0 且非强周期行业，若被拆成 ≥2 个拍净利率的 T1 分部 → 收敛为单单元类债分红 T5（作者伊利 L1114 口径）
            try:
                _ind_s = str((raw_data.get("profile") or {}).get("industry") or "")
                _cyc_s = any(k in _ind_s for k in ("养殖", "畜牧", "有色", "煤炭", "钢铁", "化工", "航运", "石油", "采矿"))
                _div_y_s = _f((getattr(profile, "derived", {}) or {}).get("dividend_yield")) or 0.0
                _np_s = _f(forensics.get("ttmNetProfit")) or 0.0
                _t1_like = [u for u in (bp.get("business_units") or []) if u.get("topology") == "T1"]
                _has_assumed_m = any(any(v.get("source_type") in ("assumption",) and ("净利率" in str(v.get("label")) or unit_group(v.get("unit") or "") == "percent") for v in (u.get("variables") or [])) for u in _t1_like)
                if not _cyc_s and _div_y_s >= 2.5 and _np_s > 0 and len(_t1_like) >= 2 and _has_assumed_m:
                    _y10_s = _f((getattr(profile, "derived", {}) or {}).get("yield_10y")) or 2.2
                    bp["valuation_mode"] = "dividend_bond"
                    bp["pricing_power"] = "monopoly_brand"
                    bp["business_units"] = [{
                        "id": "u1", "name": str(raw_data.get("name") or "主营消费业务") + "整体类债分红估值",
                        "role": "core_cashcow", "pricing_power": "monopoly_brand", "topology": "T5",
                        "profit_mode": "dividend_bond", "qty_is_capacity": False, "profit_basis": "parent",
                        "variables": [
                            {"id": "u1_div", "orig_id": "div", "var_role": "dividend", "label": "可持续年度分红总额", "unit": "亿元",
                             "low": 50.0, "base": 55.0, "high": 60.0, "direction": "higher_better", "source_type": "assumption", "critical": True},
                            {"id": "u1_yield_pct", "orig_id": "yield_pct", "var_role": "yield", "label": "长期要求回报率", "unit": "%",
                             "low": max(2.78, round(_y10_s * 1.3, 2)), "base": max(2.78, round(_y10_s * 1.3, 2)), "high": max(2.78, round(_y10_s * 1.3, 2)),
                             "direction": "lower_better", "source_type": "assumption", "critical": True},
                        ],
                    }]
                    bp["pe"] = {"low": 15, "base": 15, "high": 15}
                    bp["why_not_volume_price"] = f"公司股息率 {_div_y_s:.2f}% 且持续盈利，属于多品类成熟现金牛，按作者分红÷长期收益率类债口径锚定，避免拍分部净利率放大区间。"
                    bp["_brand_div_bond_guard"] = True
            except Exception:
                pass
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

_REGION_TOKENS = ("境内", "境外", "国内", "海外", "内销", "外销", "国际", "大陆", "华东", "华南", "华北", "华中", "西南", "西北", "东北",
                  "亚洲", "欧洲", "美洲", "中国", "省份", "地区", "全国")
_GENERIC_SUFFIXES = ("业务", "产品", "分部", "板块", "及其他", "及其他业务", "其他业务", "及其他产品", "主营", "主营业务收入", "营业收入", "收入", "营收", "销售额")


def _is_region_item(name: str) -> bool:
    t = str(name or "")
    return any(k in t for k in _REGION_TOKENS)


_SEG_SYNONYMS = (
    (("商品猪", "肉猪", "仔猪", "肥猪"), "生猪"),
    (("液晶屏", "显示模组"), "液晶显示"),
    (("新能源车", "新能源汽车"), "新能源汽车"),
)


def _norm_seg_core(text: str) -> str:
    t = str(text or "")
    for keys, canon in _SEG_SYNONYMS:
        for k in keys:
            if k in t:
                t = t.replace(k, canon)
                break
    return t


def _clean_seg_name(name: str) -> str:
    t = re.sub(r"[\s\-—_·/（）()、，,：:]+", "", _norm_seg_core(str(name or "")))
    # 去掉前置通用动词修饰（“自有品牌/国内/新型”不剥，但“商品化”不在这里处理）
    changed = True
    while changed and t:
        changed = False
        for suf in sorted(_GENERIC_SUFFIXES, key=len, reverse=True) + ["养殖", "饲养", "销售", "制造", "生产", "加工", "及相关服务", "相关服务", "肉食", "及"]:
            if t.endswith(suf) and len(t) > len(suf):
                t = t[: -len(suf)]
                changed = True
                break
    return t


def _match_f9_segment(unit_name: str, seg_rows: list) -> Optional[dict]:
    """通用字符二元词重叠匹配 F9 分部（不依赖任何行业白名单）：
    - 先排除地域维度分部（境内/海外/华东等），避免产品+地区合计 200%；
    - 剥离“业务/产品/分部”后缀后计算最长公共子串与 bigram Jaccard 得分。
    """
    target = _clean_seg_name(unit_name)
    if len(target) < 2:
        return None
    best, best_sc = None, 0.0
    for it in seg_rows:
        if not isinstance(it, dict):
            continue
        iname = str(it.get("item") or it.get("name") or "")
        # 排除“合计/总计/汇总”等非明细行
        if any(w in iname for w in ("合计", "总计", "汇总", "其他业务合计")) or iname in ("其他", "其他业务", "其他收入"):
            continue
        if _is_region_item(iname):
            continue
        cand = _clean_seg_name(iname)
        if len(cand) < 2:
            continue
        # 计算得分
        sc = 0.0
        if cand == target:
            sc = 100.0
        elif cand in target or target in cand:
            sc = 70.0 + min(len(cand), len(target))
        else:
            # longest common substring
            lcs = 0
            for i in range(len(target)):
                for j in range(i + 2, len(target) + 1):
                    sub = target[i:j]
                    if sub in cand and len(sub) > lcs:
                        lcs = len(sub)
            bg_t = {target[i:i + 2] for i in range(max(0, len(target) - 1))}
            bg_c = {cand[i:i + 2] for i in range(max(0, len(cand) - 1))}
            jac = len(bg_t & bg_c) / max(1, len(bg_t | bg_c))
            sc = lcs * 12.0 + jac * 20.0
        if sc > best_sc:
            best_sc, best = sc, it
    # 阈值：至少 2 字公共子串或明确包含关系（sc >= 24）才算匹配上，避免“电子”配到“电子元器件其他”
    return best if best_sc >= 24.0 else None


def _fill_from_base(v: dict, profile, raw_data: dict, forensics: dict, is_multi_unit: bool = False,
                    matched_seg: Optional[dict] = None) -> Optional[tuple]:
    """底座精确回填（彻底去行业白名单，只靠语义“合并/分部”边界）：
    - 分部变量（is_multi_unit 为 True 且未匹配到该分部，或标签显式绑定某业务单元）绝不直接填公司合并营收/净利/合并净利率；
    - 分部变量若有 matched_seg（F9 分部行）且变量是金额营收/净利，直接用分部行数值或由占比折算。
    """
    d = getattr(profile, "derived", {}) or {}
    u = str(v.get("unit") or "")
    lbl = str(v.get("label") or "")
    raw_lbl = lbl + str(v.get("id") or "")
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    rev = _f(ttm.get("revenue"))
    np_ttm = _f(ttm.get("net_profit"))

    is_explicit_total = any(k in lbl for k in ("合并", "全公司", "整体", "公司合计", "总计", "全部业务"))
    # 判定是否分部变量：显式带合并词则不是；is_multi_unit 且非单个利润变量（如 label 含业务名修饰）则按分部处理
    # 纯“可持续归母净利”（无业务前缀，长度<=7）在单单元时是合并利润；在多单元时若未说明业务名则为分部利润
    short_total_profit = lbl in ("可持续归母净利", "归母净利", "归母净利润", "净利", "净利润", "正常化利润", "可持续利润")
    is_segment_var = (not is_explicit_total) and is_multi_unit and (not short_total_profit or matched_seg is not None)

    if unit_group(u) == "money":
        if any(k in raw_lbl for k in ("分红", "股利")) and (is_explicit_total or not is_multi_unit) and d.get("annual_dividend_total"):
            return float(d["annual_dividend_total"]), f"底座年度汇总分红 {d['annual_dividend_total']}亿", "dividend_base"
        # 分部金额营收：有 matched_seg 用分部真实营收；否则留给占比分配（绝不塞全公司营收）
        if any(k in lbl for k in ("收入", "营收", "销售额")) and "单价" not in lbl and "均价" not in lbl:
            if matched_seg and _f(matched_seg.get("revenue")):
                r_seg = float(matched_seg["revenue"])
                return r_seg, f"底座分部收入（{matched_seg.get('item')}）{round(r_seg, 2)}亿", "seg_revenue_base"
            if not is_segment_var and rev and rev > 0 and (is_explicit_total or not is_multi_unit):
                return float(rev), f"底座合并TTM营收 {rev}亿", "revenue_base"
            return None
        # 分部利润变量：绝不直接拿合并净利（留给占比分配），除非明确是合并口径
        if any(k in lbl for k in ("净利", "归母", "盈利", "利润")) and "单价" not in lbl and "均" not in lbl:
            if not is_segment_var and (is_explicit_total or short_total_profit or not is_multi_unit):
                base_np = forensics.get("sustainableProfit") if ("可持续" in lbl or "正常化" in lbl) else np_ttm
                if base_np and base_np > 0:
                    return float(base_np), f"底座合并归母利润 {round(base_np, 3)}亿", "profit_base"
            return None
    if unit_group(u) == "percent":
        if ("国债" in lbl or "无风险" in lbl or "yield" in lbl.lower()) and d.get("yield_10y"):
            return float(d["yield_10y"]), f"底座10年期国债收益率 {d['yield_10y']}%", "yield_base"
        # 净利率：分部变量优先取分部毛利率扣费用折算（或留给净利率校准），绝不填合并负净利率倒扣主业！
        if "净利率" in lbl and not is_segment_var and d.get("ttm_net_margin") is not None:
            return float(d["ttm_net_margin"]), f"底座合并 TTM 净利率 {d['ttm_net_margin']}%", "margin_base"
        if "毛利率" in lbl:
            if matched_seg and _f(matched_seg.get("gross_margin")) is not None:
                gm_s = float(matched_seg["gross_margin"])
                return gm_s, f"底座分部毛利率（{matched_seg.get('item')}）{round(gm_s,2)}%", "seg_gm_base"
            if not is_segment_var and forensics.get("currentGrossMarginYtd") is not None:
                return float(forensics["currentGrossMarginYtd"]), f"底座毛利率 {forensics['currentGrossMarginYtd']}%", "gm_base"
    return None


def resolve_assumptions(bp: dict, profile, forensics: dict, raw_data: dict,
                        evidence_map: dict[str, dict]) -> tuple[dict, dict, list[str]]:
    """把底座事实与检索证据回填到蓝图的叶变量（统一权重 w_i，严禁分部越界瓜分 100% 合并利润）。

    权重规则（纯 Python 确定性）：
    - 每个业务单元先用通用模糊匹配绑定 F9 主营分部，权重 w_i = 该分部毛利贡献占比（gross_profit_pct 优先，缺失用 revenue_pct）；
    - 若个别单元没匹配到 F9 行，则 w_i 取剩余份额平均（总份额不超过 1.0）；
    - **只有全树所有可计利润单元都是 T5/直接利润模式时，才对 w_i 做闭合归一（∑w=1）；混合 T1+T5 时 w_i 保持原占比，T5 分部绝不放大到 100%！**
    - 分部利润一律是归母口径（profit_basis="parent"），下游不再二次扣少数股东。
    """
    from .formula_engine import money_unit_to_yi_factor, revenue_factor_yi
    out = json.loads(json.dumps(bp, ensure_ascii=False))
    notes: list[str] = []
    units = out.get("business_units") or []
    fin_raw = raw_data.get("finance") or {}
    ttm_rev = _f((fin_raw.get("ttm") or {}).get("revenue"))
    np_sus = _f(forensics.get("sustainableProfit")) or _f(forensics.get("ttmNetProfit"))
    np_ttm = _f(forensics.get("ttmNetProfit"))
    nm_ttm = _f((getattr(profile, "derived", {}) or {}).get("ttm_net_margin"))
    gm_total = _f(forensics.get("currentGrossMarginYtd"))

    # F9 分部明细行（过滤地区维度与汇总行）
    sd_h = ((raw_data.get("segment_detail") or {}).get("segment_history") or [])
    f9_items = list((sd_h[0].get("items") or []) if sd_h else [])
    if not f9_items:
        f9_items = [s for s in (raw_data.get("segments") or []) if isinstance(s, dict)]
    f9_detail = [it for it in f9_items if not _is_region_item(str(it.get("item") or ""))
                 and not any(w in str(it.get("item") or "") for w in ("合计", "总计", "其他业务"))]

    # 1. 每个单元绑定 F9 分部 & 计算权重 w_i
    n_units_eff = max(1, len(units))
    weights: dict[str, float] = {}
    matched_segs: dict[str, Optional[dict]] = {}
    for u in units:
        u_name = str(u.get("name") or "")
        mseg = None
        if u.get("seg_f9_item"):
            mseg = next((it for it in f9_detail if str(it.get("item") or "") == str(u["seg_f9_item"])), None)
        if mseg is None:
            mseg = _match_f9_segment(u_name, f9_detail)
        # 多单元同名业务（很少见）用单元 id 后缀二次匹配
        if mseg is None and len(units) > 1:
            mseg = _match_f9_segment(u_name + str(u.get("id") or ""), f9_detail)
        matched_segs[u["id"]] = mseg
        w = None
        if mseg is not None:
            gp_p = _f(mseg.get("gross_profit_pct"))
            rv_p = _f(mseg.get("revenue_pct"))
            if gp_p is not None and gp_p > 0:
                w = min(gp_p, 100.0) / 100.0
            elif rv_p is not None and rv_p > 0:
                w = rv_p / 100.0
        weights[u["id"]] = w  # None 稍后补齐

    # 补齐未匹配单元的权重（从剩余份额 1 - sum(known_w) 中分配，不超过合理上限）
    known_sum = sum(v for v in weights.values() if v is not None)
    unknown_ids = [uid for uid, v in weights.items() if v is None]
    if unknown_ids:
        rem = max(0.05, min(1.0, 1.0 - known_sum)) if known_sum < 0.98 else max(0.0, 1.0 - known_sum)
        # 若已知份额之和已 >1（如分部重叠导致），等比压缩全部已知份额到 0.9 以留出尾部空间
        if known_sum > 1.0:
            for uid in list(weights.keys()):
                if weights[uid] is not None:
                    weights[uid] = round(weights[uid] / known_sum * 0.9, 4)
            rem = max(0.1, 1.0 - sum(v for v in weights.values() if v is not None))
        each_u = rem / max(1, len(unknown_ids))
        for uid in unknown_ids:
            weights[uid] = round(each_u, 4)
    # 全树合计不超 1.05（微浮点容差），若超出则等比归一
    tot_w = sum(weights.values())
    if tot_w > 1.02:
        for uid in weights:
            weights[uid] = round(weights[uid] / tot_w * 0.99, 4)

    _is_div_bond = (str(out.get("valuation_mode") or "") == "dividend_bond")
    # 判定是否“全 T5 正常化/利润”模式（只有这种纯利润模式下，全部分部利润份额闭合归一到合并利润）
    profit_units = [u for u in units if u.get("topology") != "T6" and u.get("role") != "pass_through_trade"]
    all_profit_t5 = (not _is_div_bond) and bool(profit_units) and all(
        u.get("topology") == "T5" for u in profit_units
    )

    # 2. 逐变量回填（证据匹配 -> 物理量价 vs 分部金额分开处理）
    ev_by_scoped: dict[str, dict] = {}
    # evidence_map 可能用原裸 id 或带前缀 id；构建映射时同时支持 orig_id
    for u in units:
        for v in (u.get("variables") or []):
            for cand_key in (v["id"], v.get("orig_id"), f"{u['id']}__{v.get('orig_id')}"):
                if cand_key and cand_key in evidence_map:
                    ev_by_scoped[v["id"]] = evidence_map[cand_key]
                    break

    # 类债分红模型（dividend_bond）专用变量校准（必须在通用 _fill_from_base 填当期分红之前执行）：
    # 作者伊利案例（L1114–1116）用“未来 10 年保守分红 50–60 亿 ÷ 约 2.78% 长期收益率”，而不是拿 1.56% 的超低当期国债倒数放大 64 倍，也不是把 75% 派息率当永续保底。
    _norm_np_div = _f(forensics.get("normalProfitRef")) or (_f(forensics.get("ttmNetProfit")) if (_f(forensics.get("ttmNetProfit")) or 0) > 0 else None)
    _ann_div_tot = _f((getattr(profile, "derived", {}) or {}).get("annual_dividend_total")) if profile is not None else None
    _y10_raw = _f((getattr(profile, "derived", {}) or {}).get("yield_10y")) if profile is not None else None
    if _is_div_bond and _norm_np_div and _norm_np_div > 0:
        _div_base_pool = min(_ann_div_tot, round(_norm_np_div * 0.60, 2)) if _ann_div_tot else round(_norm_np_div * 0.55, 2)
        # 长期要求回报率：不低于 2.5%（10Y 国债低于 2.5% 时按长期正常化利率下限 2.5–3.1% 计，标 assumption → reference_only 保守口径）
        _y_base_req = max(2.78, round((_y10_raw or 2.2) * 1.35, 2), 2.78)
        _y_low_req = round(_y_base_req * 0.96, 2)
        _y_high_req = round(max(3.1, _y_base_req * 1.10), 2)
        for u in units:
            u["profit_basis"] = "parent"
            for v in u.get("variables") or []:
                ug_v = unit_group(v.get("unit") or "")
                if ug_v == "percent" and ("yield" in str(v.get("id")).lower() or "利率" in str(v.get("label")) or "国债" in str(v.get("label"))):
                    v.update({"low": _y_base_req, "base": _y_base_req, "high": _y_base_req,
                              "unit": "%", "direction": "lower_better", "source_type": "assumption",
                              "source_quote": f"长期要求回报率取 {_y_low_req}/{_y_base_req}/{_y_high_req}%（当期10Y国债 {_y10_raw}% 偏低，按长期利率下限保守锚定，origin=system）"})
                elif ug_v == "money":
                    v.update({"low": round(_div_base_pool, 2), "base": round(_div_base_pool * 1.05, 2), "high": round(_div_base_pool * 1.2, 2),
                              "unit": "亿元", "_unit_already_yi": True, "source_type": "assumption",
                              "source_quote": f"可持续年度分红参考（年度分红 {_ann_div_tot} 亿 vs 正常净利中位数 {_norm_np_div}亿×60%={round(_norm_np_div*0.60,1)}亿 取审慎值）"})

    for u in units:
        uid = u["id"]
        w_i = weights.get(uid, 0.5)
        mseg = matched_segs.get(uid)
        seg_rev = _f((mseg or {}).get("revenue"))
        seg_gm = _f((mseg or {}).get("gross_margin"))
        # 分部营业净利率的合理推断：不用合并亏损净利率倒扣（合并负净利率只在分部本身明确亏损时才用）；
        # 正常化周期分部净利率 = max(0.5%, min(seg_gm - 期间费用率(保守5pp), 公司历史正常净利率))；缺乏分部毛利则标 assumption 由净利率初值保留
        seg_nm_est = None
        if seg_gm is not None and seg_gm > 3.0:
            # 扣除期间费用（按公司正常费用率 6% 或毛利差的 45% 近似），且不低于 1%
            seg_nm_est = round(max(1.2, min(seg_gm * 0.55, seg_gm - 5.0)), 2)

        for v in u.get("variables") or []:
            if _is_div_bond and (unit_group(v.get("unit") or "") in ("percent", "money")):
                # dividend_bond 变量已在上面统一校准为长期要求回报率与可持续分红，不再被当期分红/1.56% 利率覆盖
                continue
            # A. 已核验证据回填（排除 amount mismatch 与月度混年）
            ev = ev_by_scoped.get(v["id"])
            filled_by_ev = False
            if ev and ev.get("value") is not None and ev.get("source_type") != "not_found" and ev.get("quote_verified", True):
                val = _f(ev.get("value"))
                hi = _f(ev.get("value_high"))
                eu_unit = str(ev.get("unit") or v.get("unit") or "")
                lbl_v = str(v.get("label") or "")
                reject_why = ""
                # 拒收：利润金额超过合并利润 3 倍（搜成营收）
                if val is not None and unit_group(eu_unit) == "money" and "利润" in lbl_v and np_ttm and np_ttm > 0:
                    val_yi = val * money_unit_to_yi_factor(eu_unit)
                    if val_yi > np_ttm * 3.0:
                        reject_why = f"证据金额 {val}{eu_unit} 超合并净利 3 倍，疑抓成营收"
                # 拒收：单月销量当年度销量（若 quote 明确含“X月份”且无“累计”）
                if val is not None and unit_group(eu_unit) == "volume" and any(w in lbl_v for w in ("年", "销量", "产量", "出栏")):
                    eq_q = str(ev.get("quote") or "")
                    if "月份" in eq_q and "累计" not in eq_q and "全年" not in eq_q and "1-" not in eq_q:
                        # 单月值年化×12 仅作参考
                        val = val * 12.0
                        if hi is not None:
                            hi = hi * 12.0
                        ev = dict(ev, source_type="industry_data")
                        notes.append(f"{lbl_v} 证据为单月值，按月×12 折年化参考（非官方全年累计）")
                if not reject_why and val is not None and unit_group(eu_unit) == unit_group(v.get("unit") or ""):
                    # 体重类单位特殊处理已在前端拦截
                    lo_v, hi_v = (min(val, hi), max(val, hi)) if hi is not None else (val * 0.95, val * 1.05)
                    v["low"], v["base"], v["high"] = round(lo_v, 4), round(val, 4), round(hi_v, 4)
                    v["unit"] = eu_unit
                    v["source_type"] = str(ev.get("source_type") or "industry_data")
                    v["source_quote"] = sanitize_public_text(str(ev.get("quote") or ev.get("source_label") or ""), 160)
                    v["period"] = str(ev.get("period") or "")
                    v["origin"] = "evidence"
                    filled_by_ev = True
                    notes.append(f"{lbl_v} 采用证据值 {v['base']} {eu_unit}（{v['source_type']}）")

            if filled_by_ev:
                # 若填入的是物理量且属于“头/吨/件”计数，检查是否极不合理（如单位对但数量级偏离解构初值 100 倍以上，则不强制）
                continue

            # B. 底座回填（严格按分部/合并边界）
            is_multi = len(units) > 1
            fb = _fill_from_base(v, profile, raw_data, forensics, is_multi_unit=is_multi, matched_seg=mseg)
            if fb is not None:
                val, qtxt, kind = fb
                mf = money_unit_to_yi_factor(v.get("unit") or "") if unit_group(v.get("unit") or "") == "money" else 1.0
                val_yi = val * mf
                u_out_unit = "亿元" if unit_group(v.get("unit") or "") == "money" else v.get("unit") or ""
                v["low"], v["base"], v["high"] = round(val_yi * 0.92, 4), round(val_yi, 4), round(val_yi * 1.1, 4)
                v["unit"] = u_out_unit
                v["_unit_already_yi"] = True if u_out_unit == "亿元" else False
                v["source_type"] = "fact_base"
                v["source_quote"] = qtxt
                v["origin"] = "fact_base"
                continue

            # C. 分部金额营收/利润未直接填上：按 F9 分部行或权重 w_i 分配（绝不填 100% 合并值）
            u_s = str(v.get("unit") or "")
            lbl_v = str(v.get("label") or "")
            is_money_var = unit_group(u_s) == "money"
            v["_unit_already_yi"] = False
            if is_money_var:
                v["unit"] = "亿元"
                v["_unit_already_yi"] = True
                # 金额变量输入数值统一换算成亿元（若解构器给了万元值）
                mf = money_unit_to_yi_factor(u_s)
                cur_low, cur_base, cur_high = (_f(v.get("low")) or 0) * mf, (_f(v.get("base")) or 0) * mf, (_f(v.get("high")) or 0) * mf
                if any(k in lbl_v for k in ("收入", "营收", "销售额")) and "单价" not in lbl_v:
                    alloc_r = seg_rev if (seg_rev and seg_rev > 0) else (round(ttm_rev * w_i, 4) if ttm_rev else None)
                    if alloc_r and alloc_r > 0:
                        v["low"], v["base"], v["high"] = round(alloc_r * 0.92, 4), round(alloc_r, 4), round(alloc_r * 1.12, 4)
                        v["source_type"] = "fact_base" if seg_rev else "assumption"
                        v["source_quote"] = f"分部营业收入 {alloc_r} 亿元（按F9分部或权重占比）"
                        continue
                if "利润" in lbl_v or "净利" in lbl_v or "盈利" in lbl_v:
                    # 利润变量：按 w_i 权重分配合并可持续利润（若本单元权重占总权重份额）
                    alloc_p = round((np_sus or 0) * w_i, 4) if np_sus and np_sus > 0 else None
                    if alloc_p is not None:
                        v["low"], v["base"], v["high"] = round(alloc_p * 0.88, 4), alloc_p, round(alloc_p * 1.15, 4)
                        v["source_type"] = "fact_base" if (seg_rev or mseg) else "assumption"
                        v["source_quote"] = f"合并可持续利润×本分部权重{round(w_i*100,1)}%分配（份额为占合并份额，不在子集内放大）"
                        v["profit_basis"] = "parent"
                        notes.append(f"{u.get('name')} 利润按权重 {round(w_i*100,1)}% 分配为 {alloc_p} 亿（{alloc_p}={np_sus}×{w_i}）")
                        continue

            # D. 净利率变量：分部变量绝不用负的合并净利率倒扣；用分部合理净利率估计或保留非负初值
            if unit_group(u_s) == "percent" and "净利率" in lbl_v:
                if seg_nm_est is not None:
                    # 分部净利率按分部毛利率折算，来源标 assumption（非财报直接分部净利率）
                    base_nm = seg_nm_est if nm_ttm is None or nm_ttm <= 0 else min(max(seg_nm_est, 1.2), max(seg_nm_est, min(seg_gm * 0.65, 20.0)))
                    v["low"], v["base"], v["high"] = round(max(0.5, base_nm * 0.85), 2), round(base_nm, 2), round(base_nm * 1.2, 2)
                    v["source_type"] = "assumption"
                    v["source_quote"] = f"分部毛利率 {seg_gm}% 折算合理净利率约 {base_nm}%（不采用公司周期谷底合并净利率 {nm_ttm}%）"
                else:
                    # 合并净利率 ≤0（周期亏损期）：分部净利率绝不用负值，保守取 min(5%, 初值非负值)
                    cur_m = _f(v.get("base"))
                    if nm_ttm is None or nm_ttm <= 0:
                        safe_m = cur_m if (cur_m is not None and 0 < cur_m <= 25) else 3.0
                        v["low"], v["base"], v["high"] = round(safe_m * 0.8, 2), round(safe_m, 2), round(min(20.0, safe_m * 1.3), 2)
                        v["source_type"] = "assumption"
                        v["source_quote"] = f"合并当期净利率{nm_ttm}%为周期谷底值不作分部永续基准，保守取 {safe_m}%"

            # E. 剩余未命中变量：凡被联网查过且标记 missing 的，清成 not_found(None)
            if v.get("searched_missing") or v.get("_searched_missing"):
                v["source_type"] = "not_found"
                v["low"] = v["base"] = v["high"] = None
            elif v.get("source_type") in ("not_found", "unverified_text"):
                v["source_type"] = "not_found"
                v["low"] = v["base"] = v["high"] = None
            else:
                # 初值（净利率/单价区间假设等）保留，标 assumption → reference_only
                # 例外：若单位是金额利润且数值超过 w_i 对应合理份额 2.5 倍，夹回权重份额（防拍大数）
                if unit_group(v.get("unit") or "") == "money" and np_sus and np_sus > 0 and ("利润" in lbl_v or v.get("var_role") == "profit"):
                    mf = money_unit_to_yi_factor(v.get("unit") or "")
                    max_p = np_sus * min(1.0, max(w_i * 1.6, 0.1)) * 1.5
                    b_cur = (_f(v.get("base")) or 0) * mf
                    if b_cur > max_p and max_p > 0:
                        alloc_p = round(np_sus * w_i, 4)
                        v["low"], v["base"], v["high"] = round(alloc_p * 0.88, 4), alloc_p, round(alloc_p * 1.15, 4)
                        v["unit"] = "亿元"
                        v["_unit_already_yi"] = True
                        notes.append(f"{lbl_v} 解构初值量级 {round(b_cur,1)} 亿超本分部合理份额，按权重收敛为 {alloc_p} 亿")
                # 幂等保护：已是事实/已核验证据/单位净利代理来源且数值非空时保持原 source_type，避免二次回填被洗成 assumption
                _st_keep = v.get("source_type")
                if _st_keep in ("fact_base", "derived_proxy", "exchange_filing", "company_ir", "industry_data", "competitor_proxy") and _f(v.get("base")) is not None:
                    v["source_type"] = _st_keep
                else:
                    v["source_type"] = "assumption"

    # ---- 骨架 C 的次要实体 T5 分部利润：按“分部 TTM 营收（=合并TTM营收×分部营收占比）× 分部毛利率保守折算净利率”计算 ----
    # 避免屠宰（gm 4%）/冲压件等低毛利加工业务按 F9 毛利额占比分配合并利润而被放大数倍。
    if not (all_profit_t5 and not _is_div_bond):
        _np_pool_sec = (np_sus if (np_sus and np_sus > 0) else _f(forensics.get("normalProfitRef"))) or None
        for u in profit_units:
            if u.get("topology") != "T5" or not u.get("seg_f9_item") or u.get("role") != "secondary":
                continue
            mseg_s = matched_segs.get(u["id"]) or {}
            s_rev_pct = _f(mseg_s.get("revenue_pct"))
            s_gm = _f(mseg_s.get("gross_margin"))
            ttm_rev_s = _f(ttm_rev)
            seg_ttm_rev = round(ttm_rev_s * s_rev_pct / 100.0, 4) if (ttm_rev_s and s_rev_pct and s_rev_pct > 0) else None
            # 保守净利率：低毛利加工 1.5%~4%（gm 的 45% 封顶 4%）；高毛利（gm>30%）最多 8%，同时不超过合并净利率的合理参照
            if s_gm is not None and s_gm > 0:
                nm_s = round(min(8.0 if s_gm >= 30 else 4.0, max(1.2, s_gm * 0.45)), 2)
            else:
                nm_s = 2.5
            if seg_ttm_rev and seg_ttm_rev > 0:
                alloc_p = round(seg_ttm_rev * nm_s / 100.0, 4)
                # 封顶：分部利润不超正常化利润池的 40%，也不低于利润池的 0.5%（防失真到 0）
                if _np_pool_sec and _np_pool_sec > 0:
                    cap_p = _np_pool_sec * 0.40
                    if alloc_p > cap_p:
                        alloc_p = round(cap_p, 4)
                for v in u.get("variables") or []:
                    if unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or v.get("var_role") == "profit" or "净利" in str(v.get("label"))):
                        v["low"], v["base"], v["high"] = round(alloc_p * 0.85, 4), alloc_p, round(alloc_p * 1.2, 4)
                        v["unit"] = "亿元"
                        v["_unit_already_yi"] = True
                        v["source_type"] = "assumption"
                        v["profit_basis"] = "parent"
                        u["profit_basis"] = "parent"
                        v["source_quote"] = f"次要分部保守利润估算：分部TTM营收参考 {seg_ttm_rev}亿（合并TTM×占比{s_rev_pct}%）×保守净利率 {nm_s}%（分部毛利率 {s_gm}%）→ 约 {alloc_p} 亿"
                        notes.append(f"次要分部[{u.get('name')}]按分部营收×保守净利率估算利润 {alloc_p} 亿（不按合并毛利权重放大）")

    # 为所有 F9 实体分部单元写入确定性的分部营收表达式（常数亿元，供前端/审计核对分部营收之和 ≤ 合并营收）
    _tot_f9_rev_pct = sum(float((matched_segs.get(u["id"]) or {}).get("revenue_pct") or 0) for u in profit_units)
    _scale_rev = (100.0 / _tot_f9_rev_pct) if _tot_f9_rev_pct > 100.0 else 1.0
    for u in profit_units:
        mseg_r = matched_segs.get(u["id"]) or {}
        rp_u = _f(mseg_r.get("revenue_pct"))
        rv_u = _f(mseg_r.get("revenue"))
        rev_est = None
        if rv_u and rv_u > 0 and rp_u and rp_u > 0:
            # F9 半年度/年报收入占比外推到 TTM（按营收占比分配 TTM 总营收，归一若存在抵消）
            rev_est = round((ttm_rev or rv_u) * min(rp_u * _scale_rev, 100.0) / 100.0, 4)
        elif rv_u and rv_u > 0:
            rev_est = round(rv_u, 4)
        if rev_est and rev_est > 0:
            u["revenue_expr"] = str(rev_est)
            u["revenue_yi_est"] = rev_est

    # ---- 纯 T5 全利润模式：按 w_i 闭合归一到合并可持续利润（若当期亏损则用正常利润参考池做情景利润分配，绝不保留拍的负利润初值）----
    _np_t5_pool = (np_sus if (np_sus and np_sus > 0) else None) or (_f(forensics.get("normalProfitRef")) or None)
    t5_vars = []
    if all_profit_t5 and not _is_div_bond and _np_t5_pool and _np_t5_pool > 0:
        for u in profit_units:
            if u.get("topology") != "T5":
                continue
            # 混合骨架中的次要实体分部（骨架C）不纳入纯 T5 闭合池（只有全树都是 T5 时 all_profit_t5 才为 True，此处是双重保险）
            if out.get("_skeleton_kind") != "pure_t5_by_f9" and any(x.get("topology") != "T5" for x in profit_units):
                continue
            for v in u.get("variables") or []:
                if unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or v.get("var_role") == "profit" or "净利" in str(v.get("label"))):
                    t5_vars.append((u, v))
        if t5_vars:
            ws = [max(0.02, weights.get(u["id"], 0.2)) for u, _ in t5_vars]
            sw = sum(ws) or 1.0
            use_norm_pool = not (np_sus and np_sus > 0)
            for (u, v), w in zip(t5_vars, ws):
                alloc = round(_np_t5_pool * (w / sw) * (0.85 if use_norm_pool else 1.0), 4)
                v["low"], v["base"], v["high"] = round(alloc * 0.88, 4), alloc, round(alloc * 1.15, 4)
                v["unit"] = "亿元"
                v["_unit_already_yi"] = True
                # 纯 F9 毛利权重闭合分配完全由财报合并归母净利×F9披露毛利占比推导（非LLM拍数），标 fact_base；历史利润池/单分部保守估净利率标 assumption
                v["source_type"] = "assumption" if use_norm_pool else ("fact_base" if not use_norm_pool else "assumption")
                v["profit_basis"] = "parent"
                u["profit_basis"] = "parent"
                v["source_quote"] = (f"合并当期亏损，分部利润按近几个盈利年度参考利润池 {round(_np_t5_pool,1)}亿×权重份额{round(w/sw*100,1)}%审慎分配（非当期实际利润）"
                                     if use_norm_pool else
                                     f"全利润口径分部模型：合并可持续归母净利{round(np_sus,2)}亿按分部权重{round(w/sw*100,1)}%闭合分配")
            notes.append(f"纯 T5 分部模型：分部利润份额合计闭合于参考利润池 {round(_np_t5_pool,2)} 亿（当期{'亏损期审慎分配' if use_norm_pool else '可持续净利'}）")
    elif all_profit_t5 and not _is_div_bond:
        for u in profit_units:
            if u.get("topology") == "T5":
                for v in u.get("variables") or []:
                    if unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or "净利" in str(v.get("label")) or v.get("var_role") == "profit"):
                        v["source_type"] = "not_found"
                        v["low"] = v["base"] = v["high"] = None
    elif not all_profit_t5:
        # 混合 T1+T5：T5 辅助分部的利润额只允许是 np_sus × w_i（绝不乘 1/Σw_T5 放大）
        # 若 T5 利润初值远超 w_i×np_sus，夹逼到该份额
        for u in profit_units:
            if u.get("topology") != "T5":
                continue
            if u.get("seg_f9_item") and u.get("role") == "secondary":
                u["profit_basis"] = "parent"
                continue
            u["profit_basis"] = "parent"
            for v in u.get("variables") or []:
                if unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or "净利" in str(v.get("label")) or v.get("var_role") == "profit"):
                    mf = money_unit_to_yi_factor(v.get("unit") or "")
                    b_yi = (_f(v.get("base")) or 0) * mf
                    fair_share = (np_sus * weights.get(u["id"], 0.2)) if np_sus and np_sus > 0 else None
                    if fair_share and (b_yi > fair_share * 1.8 or b_yi < fair_share * 0.2):
                        v["low"], v["base"], v["high"] = round(fair_share * 0.88, 4), round(fair_share, 4), round(fair_share * 1.15, 4)
                        v["unit"] = "亿元"
                        v["_unit_already_yi"] = True
                        v["source_type"] = "assumption"
                        v["source_quote"] = f"混合拓扑下辅助分部利润按权重{round(weights.get(u['id'],0.2)*100,1)}%份额分配（不在T5子集内放大）"
                        notes.append(f"混合拓扑辅助分部[{u.get('name')}] 利润收敛至份额 {round(fair_share,2)} 亿（防越界放大）")

    # ---- 核心 T1 量价残缺兜底：有可靠销量但价格/成本 not_found → 用“本业务份额利润 ÷ 销量”求吨均净利（只拿 w_i 份额，不独吞100%）----
    run_rate_hints: dict[str, float] = {}
    t1_units = [u for u in units if u.get("topology") == "T1"]
    for u in t1_units:
        uid = u["id"]
        w_i = weights.get(uid, 1.0 / max(1, len(t1_units)))
        _vol_v = next((v for v in u.get("variables") or [] if (v.get("var_role") == "qty" or unit_group(v.get("unit") or "") == "volume") and v.get("source_type") not in ("not_found", "unverified_text") and _f(v.get("base"))), None)
        # 排除体重类变量当销量
        if _vol_v and ("体重" in str(_vol_v.get("label")) or "重" == str(_vol_v.get("label"))[-1:] and "公斤" in str(_vol_v.get("unit"))):
            _vol_v = None
        _missing_price_cost = [v for v in u.get("variables") or [] if v is not _vol_v and v.get("source_type") == "not_found"
                               and (unit_group(v.get("unit") or "") == "price" or v.get("var_role") in ("price", "cost") or "价" in str(v.get("label")) or "成本" in str(v.get("label")))]
        if _vol_v and _missing_price_cost and _vol_v.get("source_type") in ("exchange_filing", "company_ir", "fact_base", "industry_data") and np_sus and np_sus > 0:
            qu = str(_vol_v.get("unit") or "万吨")
            den_tok = qu[1:] if qu.startswith(("万", "亿")) else qu
            up_unit = f"元/{den_tok}"
            share_np = np_sus * w_i  # 只拿本单元份额利润！
            try:
                _f_up, _ = revenue_factor_yi(qu, up_unit)
                # 若销量来自单季（明确季度且无累计），把销量三档同步年化×4
                qtxt = str(_vol_v.get("source_quote") or "") + str(_vol_v.get("period") or "")
                if ("季度" in qtxt or re.search(r"20\d{2}Q[1-4]", qtxt)) and "累计" not in qtxt and "年" not in str(_vol_v.get("label")):
                    _vol_v["low"] = round((_vol_v.get("low") or _vol_v["base"] * 0.95) * 4.0, 2)
                    _vol_v["base"] = round(_vol_v["base"] * 4.0, 2)
                    _vol_v["high"] = round((_vol_v.get("high") or _vol_v["base"] * 1.05) * 4.0, 2)
                    _vol_v["label"] = str(_vol_v.get("label"))[:14] + "（年化）"
                vol_b = float(_vol_v["base"])
                if _f_up > 0 and vol_b > 0:
                    up_np = round(share_np / (vol_b * _f_up), 4)
                    if up_np > 0:
                        # 移除残缺的 price/cost 变量（防止公式残留引用）与冲突的 margin（若 profit_mode 为单位净利，margin 不用）
                        _miss_obj_ids = {id(x) for x in _missing_price_cost}
                        u["variables"] = [x for x in u["variables"] if id(x) not in _miss_obj_ids]
                        if not any(x["id"] == "unit_np_proxy" for x in u["variables"]):
                            u["variables"].append({
                                "id": f"{uid}_unit_np_proxy", "orig_id": "unit_np_proxy", "var_role": "unit_profit",
                                "label": f"单位净利代理（每{den_tok}归母净利）", "unit": up_unit,
                                "low": round(up_np * 0.82, 4), "base": up_np, "high": round(up_np * 1.22, 4),
                                "direction": "higher_better", "source_type": "derived_proxy",
                                "source_quote": f"单价/成本未直接查到：按本业务利润份额 {round(share_np,2)}亿（合并利润{round(np_sus,1)}亿×权重{round(w_i*100,1)}%）÷销量{round(vol_b,1)}{qu}推算",
                                "critical": True, "origin": "derived_proxy", "profit_basis": "parent",
                            })
                        u["profit_mode"] = "unit_profit_direct"
                        u["profit_basis"] = "parent"
                        notes.append(f"{u.get('name')} 价格/成本未获取：用‘可靠销量×本份额推算单位净利 {up_np}{up_unit}’降级（不拿模型拍价，reference_only）")
            except Exception:
                pass

    # 前置于审计的结构检查：T1/T2 若缺 margin/cost/unit_profit 导致公式无法形成，补代理净利率（assumption）让预检与审计接管
    for u in out.get("business_units") or []:
        if u.get("topology") not in ("T1", "T2"):
            continue
        # 若变量中存在 None（未查到的关键值），保留给审计/预检处理，不在此处掩盖
        has_null = any(v.get("base") is None for v in u.get("variables") or [])
        if has_null:
            continue
        has_profit_direct = any(v.get("var_role") == "unit_profit" or "均净利" in str(v.get("label")) or "单位净利" in str(v.get("label")) for v in u.get("variables") or [])
        has_cost = any(v.get("var_role") == "cost" or ("成本" in str(v.get("label")) and unit_group(v.get("unit") or "") == "price") for v in u.get("variables") or [])
        has_margin = any(unit_group(v.get("unit") or "") == "percent" for v in u.get("variables") or [])
        # 若公式为 营收×净利率（有 money 收入变量与 percent）也视为完整
        has_money_rev = any(unit_group(v.get("unit") or "") == "money" for v in u.get("variables") or [])
        if not (has_profit_direct or has_cost or has_margin or has_money_rev):
            nm_def = _f(nm_ttm) if (nm_ttm and nm_ttm > 0) else 5.0
            u["variables"].append({
                "id": f"{u['id']}_margin_proxy", "var_role": "margin", "label": "代理净利率（保守假设）", "unit": "%",
                "low": round(nm_def * 0.85, 2), "base": round(nm_def, 2), "high": round(nm_def * 1.15, 2),
                "direction": "higher_better", "source_type": "assumption",
                "source_quote": "缺单位成本/净利率，注入保守净利率代理（非披露事实）", "critical": True,
            })
            notes.append(f"{u.get('name')} 缺少成本/净利率输入，注入代理净利率 {round(nm_def,2)}%（assumption → reference_only）")

    # 头数→公斤折算代理标记
    out["weight_kg_assumed"] = any(u.get("_weight_kg_assumed") for u in units)
    out["unit_weights"] = weights
    out["run_rate_hints"] = run_rate_hints
    return out, run_rate_hints, notes


def _missing_others_safe(x, _missing_others, all_v):
    """兼容保留：判断变量 x 是否不在待移除列表中（按对象 id 比较）。"""
    miss_ids = {id(o) for o in (_missing_others or [])}
    return id(x) not in miss_ids
