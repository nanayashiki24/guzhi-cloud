# -*- coding: utf-8 -*-
"""无可靠盈利锚（insufficient_anchor）时的参考买价三级阶梯（2027-01-01 终审 P0-2）。

原则：
1) 有正资产参考底（floorPrice > 0，商汤案例口径已扣应收/存货）→ 直接作为参考买价（不二次打折），
   类型 `reference`；
2) 无正资产底（floorPrice <= 0 或缺失）但每股净资产 bps > 0 → 按作者语料“破净不是底，危机情形参考
   0.1PB”取危机极限底：max(0.01, min(bps×0.1, price×0.25))，类型 `crisis_floor`；
   **严禁用现价 100% 兜底**（否则高危股盘中跌 1 分钱就掉进击球区）；
3) bps <= 0（资不抵债）→ 取 0.01（既非 0 也非 null，防下游除零；任何正常股价不会误入 <0.01 区间），
   类型 `none`。
"""
from __future__ import annotations

from typing import Optional, Tuple


def resolve_insufficient_buy_reference(price, floor_price=None, bps=None) -> Tuple[float, str]:
    p = float(price) if isinstance(price, (int, float)) and price > 0 else None
    fp = float(floor_price) if isinstance(floor_price, (int, float)) and floor_price > 0 else None
    b = float(bps) if isinstance(bps, (int, float)) and bps > 0 else None
    if fp is not None:
        return round(fp, 2), "reference"
    if b is not None:
        cap = b * 0.1
        val = min(cap, p * 0.25) if p is not None else cap
        return round(max(0.01, val), 2), "crisis_floor"
    return 0.01, "none"
