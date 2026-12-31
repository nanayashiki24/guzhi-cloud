# -*- coding: utf-8 -*-
"""作者案例的可复算公式库（纯函数）

每个函数只做小学算术/单位换算，不依赖网络与 LLM：
- 输入：作者案例公开口径下的规范化数值
- 输出：{"inputs": ..., "steps": [...], "outputs": {"...": ...}}
所有结果保留可审计公式步骤；不在此处做“解释性修正”。
原文与机械计算冲突时，由 author_cases.json 的 discrepancy_notes 与
author_stated_result 记录，本模块只负责按给定输入做一致的计算。
"""
from __future__ import annotations

from typing import Any, Iterable, Optional


def _r(x: Optional[float], nd: int = 2) -> Optional[float]:
    if x is None:
        return None
    try:
        return round(float(x), nd)
    except (TypeError, ValueError):
        return None


def _out(inputs: dict, steps: list[str], outputs: dict) -> dict:
    return {"inputs": inputs, "steps": steps, "outputs": outputs}


def head_value(volume_wan: float, head_value_yuan: float, shares_yi: Optional[float] = None) -> dict:
    """出栏/销量(万头) × 头均市值(元/头) → 市值(亿元)。

    6000 万头 × 5000 元/头 = 3000 亿元。
    """
    mcap = volume_wan * head_value_yuan / 10000.0
    outputs = {"market_cap_yi": _r(mcap)}
    if shares_yi:
        outputs["per_share_yuan"] = _r(mcap / shares_yi)
    return _out(
        {"volume_wan": volume_wan, "head_value_yuan": head_value_yuan, "shares_yi": shares_yi},
        [f"{volume_wan}万头×{head_value_yuan}元/头÷10000={_r(mcap)}亿元"],
        outputs,
    )


def unit_profit(
    volume_wan: float,
    price_yuan_per_kg: float,
    cost_yuan_per_kg: float,
    weight_kg: float = 120.0,
    tax_factor: float = 0.9,
    pe: Optional[float] = None,
    shares_yi: Optional[float] = None,
) -> dict:
    """(单价−完全成本)×单体重×出栏×(1−税漏)×PE → 利润/市值。

    作者牧原口径： (猪价−完全成本)×出栏×0.9 = 利润 → 市值。
    """
    unit_profit_yuan = (price_yuan_per_kg - cost_yuan_per_kg) * weight_kg * tax_factor
    profit_yi = volume_wan * unit_profit_yuan / 10000.0
    outputs = {
        "profit_per_head_yuan": _r(unit_profit_yuan),
        "profit_yi": _r(profit_yi),
    }
    if pe is not None:
        outputs["market_cap_yi"] = _r(profit_yi * pe)
        if shares_yi:
            outputs["per_share_yuan"] = _r(profit_yi * pe / shares_yi)
    return _out(
        {
            "volume_wan": volume_wan,
            "price_yuan_per_kg": price_yuan_per_kg,
            "cost_yuan_per_kg": cost_yuan_per_kg,
            "weight_kg": weight_kg,
            "tax_factor": tax_factor,
            "pe": pe,
            "shares_yi": shares_yi,
        },
        [
            f"单头利润=({price_yuan_per_kg}−{cost_yuan_per_kg})×{weight_kg}kg×{tax_factor}={_r(unit_profit_yuan)}元",
            f"利润={volume_wan}万头×{_r(unit_profit_yuan)}元÷10000={_r(profit_yi)}亿元",
            *([f"市值={_r(profit_yi)}亿×{pe}PE={_r(profit_yi * pe)}亿元"] if pe is not None else []),
        ],
        outputs,
    )


def cycle_pb(
    prior_equity: float,
    current_profit: float,
    pb_low: float,
    pb_high: float,
    shares_yi: Optional[float] = None,
) -> dict:
    """(上年净资产+当年利润)×PB 区间 → 市值区间（作者中远海控口径）。"""
    base = prior_equity + current_profit
    low, high = base * pb_low, base * pb_high
    outputs = {
        "equity_plus_profit": _r(base),
        "market_cap_low_yi": _r(low),
        "market_cap_high_yi": _r(high),
    }
    if shares_yi:
        outputs["per_share_low_yuan"] = _r(low / shares_yi)
        outputs["per_share_high_yuan"] = _r(high / shares_yi)
    return _out(
        {
            "prior_equity": prior_equity,
            "current_profit": current_profit,
            "pb_low": pb_low,
            "pb_high": pb_high,
            "shares_yi": shares_yi,
        },
        [
            f"({prior_equity}+{current_profit})×{pb_low}PB={_r(low)}亿元",
            f"({prior_equity}+{current_profit})×{pb_high}PB={_r(high)}亿元",
        ],
        outputs,
    )


def profit_pe(profit_yi: float, pe: float, shares_yi: Optional[float] = None) -> dict:
    """利润(亿元) × PE → 市值(亿元)。"""
    mcap = profit_yi * pe
    outputs = {"market_cap_yi": _r(mcap)}
    if shares_yi:
        outputs["per_share_yuan"] = _r(mcap / shares_yi)
    return _out(
        {"profit_yi": profit_yi, "pe": pe, "shares_yi": shares_yi},
        [f"{profit_yi}亿×{pe}PE={_r(mcap)}亿元"],
        outputs,
    )


def profit_pe_range(
    profit_yi: float,
    pe_low: float,
    pe_high: float,
    shares_yi: Optional[float] = None,
) -> dict:
    """利润 × PE 低位/高位 → 市值区间。"""
    low, high = profit_yi * pe_low, profit_yi * pe_high
    outputs = {"market_cap_low_yi": _r(low), "market_cap_high_yi": _r(high)}
    if shares_yi:
        outputs["per_share_low_yuan"] = _r(low / shares_yi)
        outputs["per_share_high_yuan"] = _r(high / shares_yi)
    return _out(
        {"profit_yi": profit_yi, "pe_low": pe_low, "pe_high": pe_high, "shares_yi": shares_yi},
        [
            f"{profit_yi}亿×{pe_low}PE={_r(low)}亿元",
            f"{profit_yi}亿×{pe_high}PE={_r(high)}亿元",
        ],
        outputs,
    )


def dividend_bond(
    dividend_low: float,
    dividend_high: float,
    yield_pct: float,
    stress_bp: float = 100.0,
    shares_yi: Optional[float] = None,
) -> dict:
    """年度分红(亿元) ÷ 10Y国债收益率 → 类债市值；并给 +stress_bp 压力情景。"""
    y = yield_pct / 100.0
    stress_y = y + stress_bp / 10000.0
    low, high = dividend_low / y, dividend_high / y
    stress_low, stress_high = dividend_low / stress_y, dividend_high / stress_y
    outputs = {
        "market_cap_low_yi": _r(low),
        "market_cap_high_yi": _r(high),
        "stress_market_cap_low_yi": _r(stress_low),
        "stress_market_cap_high_yi": _r(stress_high),
    }
    if shares_yi:
        outputs["per_share_low_yuan"] = _r(low / shares_yi)
        outputs["per_share_high_yuan"] = _r(high / shares_yi)
    return _out(
        {
            "dividend_low": dividend_low,
            "dividend_high": dividend_high,
            "yield_pct": yield_pct,
            "stress_bp": stress_bp,
            "shares_yi": shares_yi,
        },
        [
            f"{dividend_low}~{dividend_high}亿÷{yield_pct}%={_r(low)}~{_r(high)}亿元",
            f"+{stress_bp}bp 压力：{dividend_low}~{dividend_high}亿÷{_r(yield_pct + stress_bp / 100.0, 2)}%={_r(stress_low)}~{_r(stress_high)}亿元",
        ],
        outputs,
    )


def terminal_profit_pe(
    profit_tiers: dict,
    pe_tiers: dict,
    shares_yi: Optional[float] = None,
) -> dict:
    """终局三档利润 × 对应 PE → 三档市值（作者寒武纪/拓维情景法）。

    profit_tiers / pe_tiers: {"bear": x, "base": y, "bull": z}
    """
    caps = {}
    steps = []
    for k in ("bear", "base", "bull"):
        p, pe = profit_tiers.get(k), pe_tiers.get(k)
        if p is None or pe is None:
            continue
        caps[k] = _r(p * pe)
        steps.append(f"{k}：{p}亿×{pe}PE={_r(p * pe)}亿元")
    outputs = {"market_cap_yi": caps}
    if shares_yi:
        outputs["per_share_yuan"] = {k: _r(v / shares_yi) for k, v in caps.items()}
    return _out(
        {"profit_tiers": profit_tiers, "pe_tiers": pe_tiers, "shares_yi": shares_yi},
        steps,
        outputs,
    )


def growth_volume(
    total_units_wan: float,
    penetration_pct: float,
    share_pct: float,
    unit_value_yuan: float,
    net_margin_pct: float,
    pe: float,
    shares_yi: Optional[float] = None,
) -> dict:
    """总市场×渗透率×份额×单车价值×净利率×PE（宁德需求空间模型）。

    total_units_wan 单位万；unit_value_yuan 单位元。
    """
    units_wan = total_units_wan * penetration_pct / 100.0 * share_pct / 100.0
    revenue_yi = units_wan * unit_value_yuan / 10000.0
    profit_yi = revenue_yi * net_margin_pct / 100.0
    mcap_yi = profit_yi * pe
    outputs = {
        "units_wan": _r(units_wan),
        "revenue_yi": _r(revenue_yi),
        "profit_yi": _r(profit_yi),
        "market_cap_yi": _r(mcap_yi),
    }
    if shares_yi:
        outputs["per_share_yuan"] = _r(mcap_yi / shares_yi)
    return _out(
        {
            "total_units_wan": total_units_wan,
            "penetration_pct": penetration_pct,
            "share_pct": share_pct,
            "unit_value_yuan": unit_value_yuan,
            "net_margin_pct": net_margin_pct,
            "pe": pe,
            "shares_yi": shares_yi,
        },
        [
            f"销量={total_units_wan}万×{penetration_pct}%×{share_pct}%={_r(units_wan)}万辆",
            f"营收={_r(units_wan)}万辆×{unit_value_yuan}元={_r(revenue_yi)}亿元",
            f"利润={_r(revenue_yi)}亿×{net_margin_pct}%={_r(profit_yi)}亿元",
            f"市值={_r(profit_yi)}亿×{pe}PE={_r(mcap_yi)}亿元",
        ],
        outputs,
    )


def capacity_revenue(
    capacity_gw: float,
    price_yuan_per_wh: float,
    utilization_pct: float = 100.0,
) -> dict:
    """产能(GW)×10(亿Wh/GW)×单价(元/Wh)×利用率 → 年营收(亿元)。

    40GW×0.29元/Wh=400亿Wh×0.29=116亿元；20GW×0.38×88%=66.88亿元。
    """
    max_wh_yi = capacity_gw * 10.0
    used_wh_yi = max_wh_yi * utilization_pct / 100.0
    revenue_yi = used_wh_yi * price_yuan_per_wh
    return _out(
        {
            "capacity_gw": capacity_gw,
            "price_yuan_per_wh": price_yuan_per_wh,
            "utilization_pct": utilization_pct,
        },
        [
            f"有效电量={capacity_gw}GW×10×{utilization_pct}%={_r(used_wh_yi)}亿Wh",
            f"收入={_r(used_wh_yi)}亿Wh×{price_yuan_per_wh}元/Wh={_r(revenue_yi)}亿元",
        ],
        {
            "max_wh_yi": _r(max_wh_yi),
            "used_wh_yi": _r(used_wh_yi),
            "revenue_yi": _r(revenue_yi),
        },
    )


def capacity_profit(
    capacity_gw: float,
    price_yuan_per_wh: float,
    utilization_pct: float,
    net_margin_pct: float,
    pe: Optional[float] = None,
) -> dict:
    """产能×单价×利用率×净利率 → 利润；可选 ×PE。"""
    rev = capacity_revenue(capacity_gw, price_yuan_per_wh, utilization_pct)
    revenue_yi = rev["outputs"]["revenue_yi"] or 0.0
    profit_yi = revenue_yi * net_margin_pct / 100.0
    outputs = {
        "revenue_yi": _r(revenue_yi),
        "profit_yi": _r(profit_yi),
    }
    if pe is not None:
        outputs["market_cap_yi"] = _r(profit_yi * pe)
    steps = list(rev["steps"]) + [
        f"利润={_r(revenue_yi)}亿×{net_margin_pct}%={_r(profit_yi)}亿元",
    ]
    if pe is not None:
        steps.append(f"市值={_r(profit_yi)}亿×{pe}PE={_r(profit_yi * pe)}亿元")
    return _out(
        {
            "capacity_gw": capacity_gw,
            "price_yuan_per_wh": price_yuan_per_wh,
            "utilization_pct": utilization_pct,
            "net_margin_pct": net_margin_pct,
            "pe": pe,
        },
        steps,
        outputs,
    )


def unit_profit_scale(volume_wan_p: float, unit_profit_wan_per_p: float) -> dict:
    """算力规模(万P) × 单P年化利润(万元/P/年) → 利润(亿元)。

    3.3 万P × 3.28 万元/P = 10.824 亿元。
    """
    profit_yi = volume_wan_p * unit_profit_wan_per_p
    return _out(
        {"volume_wan_p": volume_wan_p, "unit_profit_wan_per_p": unit_profit_wan_per_p},
        [f"{volume_wan_p}万P×{unit_profit_wan_per_p}万元/P={_r(profit_yi)}亿元"],
        {"profit_yi": _r(profit_yi)},
    )


def unit_profit_pe(
    volume_low_wan_p: float,
    volume_high_wan_p: float,
    unit_profit_wan_per_p: float,
    pe_low: float,
    pe_high: float,
    shares_yi: Optional[float] = None,
) -> dict:
    """规模上/下沿 × 单P利润 × PE 下/上沿 → 市值区间。"""
    p_low = volume_low_wan_p * unit_profit_wan_per_p
    p_high = volume_high_wan_p * unit_profit_wan_per_p
    mcap_low, mcap_high = p_low * pe_low, p_high * pe_high
    outputs = {
        "profit_low_yi": _r(p_low),
        "profit_high_yi": _r(p_high),
        "market_cap_low_yi": _r(mcap_low),
        "market_cap_high_yi": _r(mcap_high),
    }
    if shares_yi:
        outputs["per_share_low_yuan"] = _r(mcap_low / shares_yi)
        outputs["per_share_high_yuan"] = _r(mcap_high / shares_yi)
    return _out(
        {
            "volume_low_wan_p": volume_low_wan_p,
            "volume_high_wan_p": volume_high_wan_p,
            "unit_profit_wan_per_p": unit_profit_wan_per_p,
            "pe_low": pe_low,
            "pe_high": pe_high,
            "shares_yi": shares_yi,
        },
        [
            f"利润={volume_low_wan_p}~{volume_high_wan_p}万P×{unit_profit_wan_per_p}万元/P={_r(p_low)}~{_r(p_high)}亿元",
            f"市值={_r(p_low)}~{_r(p_high)}亿×{pe_low}~{pe_high}PE={_r(mcap_low)}~{_r(mcap_high)}亿元",
        ],
        outputs,
    )


def high_debt_ev(
    market_cap: float,
    debt: float,
    cash: float,
    profit: float,
    years_profit: Optional[float] = None,
) -> dict:
    """(市值+有息负债−现金)÷利润 = 真实PE；另算负债÷利润消化年数。"""
    ev = market_cap + debt - cash
    true_pe = ev / profit if profit else None
    yen_profit = years_profit if years_profit else profit
    years = debt / yen_profit if yen_profit else None
    return _out(
        {
            "market_cap": market_cap,
            "debt": debt,
            "cash": cash,
            "profit": profit,
            "years_profit": yen_profit,
        },
        [
            f"真实EV={market_cap}+{debt}−{cash}={_r(ev)}亿元",
            f"真实PE={_r(ev)}÷{profit}={_r(true_pe, 2)}倍",
            f"负债消化={debt}÷{yen_profit}={_r(years, 2)}年",
        ],
        {"ev_yi": _r(ev), "true_pe": _r(true_pe, 2), "repay_years": _r(years, 2)},
    )


def reverse_pe(market_cap: float, peer_pe: float) -> dict:
    """市值 ÷ 同业PE → 现价隐含需要的利润。"""
    required = market_cap / peer_pe if peer_pe else None
    return _out(
        {"market_cap": market_cap, "peer_pe": peer_pe},
        [f"所需利润={market_cap}÷{peer_pe}PE={_r(required)}亿元"],
        {"required_profit_yi": _r(required)},
    )


def implied_pe(market_cap: float, profit: float) -> dict:
    """市值 ÷ 利润 → 隐含PE（韦尔/长春高新反推）。"""
    pe = market_cap / profit if profit else None
    return _out(
        {"market_cap": market_cap, "profit": profit},
        [f"隐含PE={market_cap}÷{profit}={_r(pe, 2)}倍"],
        {"implied_pe": _r(pe, 2)},
    )


def profit_bridge(revenue: float, cost_items: Iterable[float]) -> dict:
    """分部/渠道收支桥：收入 − 各项投入 = 净利。"""
    costs = list(cost_items)
    profit = revenue - sum(costs)
    return _out(
        {"revenue": revenue, "cost_items": costs},
        [f"{revenue}−{'−'.join(str(x) for x in costs)}={_r(profit)}亿元"],
        {"profit_yi": _r(profit)},
    )


def event_target(
    volume_wan: float,
    asp_low_yuan: float,
    asp_high_yuan: float,
    discount: float = 0.7,
    shares_yi: Optional[float] = None,
) -> dict:
    """事件满兑现：销量×单价 → 目标市值区间；买点=目标低端×折扣。"""
    low = volume_wan * asp_low_yuan / 10000.0
    high = volume_wan * asp_high_yuan / 10000.0
    buy = low * discount
    outputs = {
        "target_low_yi": _r(low),
        "target_high_yi": _r(high),
        "buy_mcap_yi": _r(buy),
    }
    if shares_yi:
        outputs["buy_per_share_yuan"] = _r(buy / shares_yi)
    return _out(
        {
            "volume_wan": volume_wan,
            "asp_low_yuan": asp_low_yuan,
            "asp_high_yuan": asp_high_yuan,
            "discount": discount,
            "shares_yi": shares_yi,
        },
        [
            f"满兑现市值={volume_wan}万×{asp_low_yuan}~{asp_high_yuan}元={_r(low)}~{_r(high)}亿元",
            f"买点={_r(low)}×{discount}={_r(buy)}亿元"
            + (f" ÷{shares_yi}亿股={_r(buy / shares_yi)}元" if shares_yi else ""),
        ],
        outputs,
    )


def contract_mfg(profit_yi: float, pe_low: float = 10.0, pe_high: float = 15.0) -> dict:
    """代工制造：利润×10–15PE（作者立讯案例）。"""
    return profit_pe_range(profit_yi, pe_low, pe_high)


def asset_floor(
    net_assets: float,
    inventory: float,
    inventory_haircut_pct: float = 100.0,
    base_discount_pct: float = 70.0,
) -> dict:
    """净资产 − 库存减值 → 折后资产底（双星案例；折扣率为示例假设）。"""
    inventory_left = inventory * (1.0 - inventory_haircut_pct / 100.0)
    adjusted = net_assets - inventory * (inventory_haircut_pct / 100.0)
    floor = adjusted * base_discount_pct / 100.0
    return _out(
        {
            "net_assets": net_assets,
            "inventory": inventory,
            "inventory_haircut_pct": inventory_haircut_pct,
            "base_discount_pct": base_discount_pct,
        },
        [
            f"库存扣减后净资产={net_assets}−{inventory}×{inventory_haircut_pct}%={_r(adjusted)}亿元（剩余库存{_r(inventory_left)}）",
            f"再按{base_discount_pct}%折={_r(floor)}亿元",
        ],
        {"adjusted_equity_yi": _r(adjusted), "asset_floor_yi": _r(floor)},
    )


def price_sensitivity(volume_yi_wh: float, delta_yuan_per_wh: float) -> dict:
    """单价变动 → 利润变动（鹏辉案例：44.5亿Wh × 0.04元/Wh = 1.78亿）。"""
    delta = volume_yi_wh * delta_yuan_per_wh
    return _out(
        {"volume_yi_wh": volume_yi_wh, "delta_yuan_per_wh": delta_yuan_per_wh},
        [f"{volume_yi_wh}亿Wh×{delta_yuan_per_wh}元/Wh={_r(delta)}亿元"],
        {"delta_profit_yi": _r(delta)},
    )


def sotp_segments(segments: Iterable[dict]) -> dict:
    """分部利润×分部PE 加总（SOTP）。"""
    items = list(segments)
    total = 0.0
    steps = []
    for s in items:
        val = float(s.get("profit", 0)) * float(s.get("pe", 0))
        total += val
        steps.append(f"{s.get('name', '分部')}：{s.get('profit')}亿×{s.get('pe')}PE={_r(val)}亿元")
    steps.append(f"合计={_r(total)}亿元")
    return _out({"segments": items}, steps, {"sotp_market_cap_yi": _r(total)})


def bank_pb(common_equity_yi: float, pb: float) -> dict:
    """银行：PB × 普通股权益（扣其他权益工具）。"""
    mcap = common_equity_yi * pb
    return _out(
        {"common_equity_yi": common_equity_yi, "pb": pb},
        [f"{common_equity_yi}亿×{pb}PB={_r(mcap)}亿元"],
        {"market_cap_yi": _r(mcap)},
    )


def scenario_band(low: float, high: float) -> dict:
    """情景区间中值（胜宏预期 35–38 亿 → 中值 36.5 亿）。"""
    mid = (low + high) / 2.0
    return _out(
        {"low": low, "high": high},
        [f"中值=({low}+{high})÷2={_r(mid)}亿元"],
        {"mid_yi": _r(mid)},
    )


FORMULA_REGISTRY = {
    "head_value": head_value,
    "unit_profit": unit_profit,
    "cycle_pb": cycle_pb,
    "profit_pe": profit_pe,
    "profit_pe_range": profit_pe_range,
    "dividend_bond": dividend_bond,
    "terminal_profit_pe": terminal_profit_pe,
    "growth_volume": growth_volume,
    "capacity_revenue": capacity_revenue,
    "capacity_profit": capacity_profit,
    "unit_profit_scale": unit_profit_scale,
    "unit_profit_pe": unit_profit_pe,
    "high_debt_ev": high_debt_ev,
    "reverse_pe": reverse_pe,
    "implied_pe": implied_pe,
    "profit_bridge": profit_bridge,
    "event_target": event_target,
    "contract_mfg": contract_mfg,
    "asset_floor": asset_floor,
    "price_sensitivity": price_sensitivity,
    "sotp_segments": sotp_segments,
    "bank_pb": bank_pb,
    "scenario_band": scenario_band,
}
