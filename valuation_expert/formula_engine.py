# -*- coding: utf-8 -*-
"""通用估值算术树（Driver Equation DAG）求值引擎（纯 Python，0 LLM，不依赖行业关键词）。

设计核心：
- 商业拓扑（T1~T5、BRIDGE、T6）与行业解耦：涪陵榨菜的“万吨×元/吨”、锦江酒店的“间夜×元/间夜”、
  利通的“万P×万元/P/年”、鹏辉的“GW×元/Wh”，由同一套通用单位解析器推导精确单位换算系数，
  系数显式写进表达式并在 steps 打印换算说明（绝不拿 59 亿投资当产能）。
- 变量三档 `low / base / high` + `direction`（`lower_better` 的成本类变量：bear 取 high 成本、bull 取 low 成本）。
- 安全 AST 求值：只允许四则运算、min/max、数字与显式变量名，禁止一切属性/函数/幂运算。
- 所有计算输出 steps（人类可读算式）与 outputs，可 100% 复算；随后包装为现有 `ValuationRecipe` 进入原有管线。
"""
from __future__ import annotations

import ast
import math
import re
from typing import Any, Optional

from . import case_formulas as cf
from .text_sanitize import sanitize_public_text, sanitize_tree

VALID_TOPOLOGIES = {"T1", "T2", "T3", "T4", "T5", "T6", "BRIDGE"}
VALID_ROLES = {"core_cashcow", "growth_engine", "loss_drag", "pass_through_trade", "associate_equity"}
VALID_PRICING_POWER = {
    "monopoly_brand", "differentiated_leader", "toll_spread_processor",
    "oem_contract_mfg", "commodity_cyclical", "scarce_frontier",
}
# 能支撑 reliable 的“事实级”来源类型
FACT_SOURCE_TYPES = {"fact_base", "exchange_filing", "official_ir", "company_ir"}
# 公开行业代理/估算类来源（只进 reference_only）
PROXY_SOURCE_TYPES = {"industry_data", "competitor_proxy", "estimate", "derived_proxy"}

_VAR_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")


class FormulaError(ValueError):
    pass


# ---------------------------------------------------------------------------
# 安全 AST 求值
# ---------------------------------------------------------------------------

_ALLOWED_BIN = (ast.Add, ast.Sub, ast.Mult, ast.Div)
_ALLOWED_UNARY = (ast.UAdd, ast.USub)


def validate_expr_syntax(expr: str, allowed_names: set[str]) -> None:
    """编译前校验 AST：只允许白名单节点与变量名（不执行任何表达式内容）。"""
    try:
        tree = ast.parse(str(expr or ""), mode="eval")
    except SyntaxError as e:
        raise FormulaError(f"表达式语法错误: {expr!r} ({e})") from e

    def _walk(node):
        if isinstance(node, ast.Expression):
            _walk(node.body)
        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float)) or isinstance(node.value, bool):
                raise FormulaError(f"非法常量 {node.value!r} in {expr!r}")
        elif isinstance(node, ast.Name):
            if node.id not in allowed_names:
                raise FormulaError(f"未声明的变量名 {node.id!r} in {expr!r}")
        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BIN):
                raise FormulaError(f"禁止的运算符 {type(node.op).__name__} in {expr!r}")
            _walk(node.left)
            _walk(node.right)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARY):
                raise FormulaError(f"禁止的一元运算 {type(node.op).__name__}")
            _walk(node.operand)
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ("min", "max"):
                raise FormulaError("只允许 min()/max() 函数调用")
            if node.keywords:
                raise FormulaError("min/max 不支持关键字参数")
            for a in node.args:
                _walk(a)
        else:
            raise FormulaError(f"禁止的语法节点 {type(node).__name__}")

    _walk(tree)


def eval_expr(expr: str, env: dict[str, float]) -> float:
    """在受控 AST 上对数值字典求值。"""
    validate_expr_syntax(expr, set(env.keys()))
    tree = ast.parse(expr, mode="eval")

    def _ev(n):
        if isinstance(n, ast.Expression):
            return _ev(n.body)
        if isinstance(n, ast.Constant):
            return float(n.value)
        if isinstance(n, ast.Name):
            return float(env[n.id])
        if isinstance(n, ast.UnaryOp):
            v = _ev(n.operand)
            return -v if isinstance(n.op, ast.USub) else v
        if isinstance(n, ast.BinOp):
            a, b = _ev(n.left), _ev(n.right)
            if isinstance(n.op, ast.Add):
                return a + b
            if isinstance(n.op, ast.Sub):
                return a - b
            if isinstance(n.op, ast.Mult):
                return a * b
            if isinstance(n.op, ast.Div):
                if abs(b) < 1e-12:
                    raise FormulaError(f"除数为零（{expr}）")
                return a / b
        if isinstance(n, ast.Call):
            vals = [_ev(a) for a in n.args]
            if not vals:
                raise FormulaError("min/max 不能为空参数")
            return min(vals) if n.func.id == "min" else max(vals)
        raise FormulaError("未知 AST 节点")

    out = _ev(tree)
    if not isinstance(out, (int, float)) or math.isnan(out) or math.isinf(out):
        raise FormulaError(f"求值结果非有限数: {out!r} ({expr})")
    return out


# ---------------------------------------------------------------------------
# 通用单位解析（前缀 + 分子/分母），把“量 × 单价”精确换算成亿元
# ---------------------------------------------------------------------------

_UNIT_PREFIXES = [
    ("亿", 1e8), ("千万", 1e7), ("百万", 1e6), ("十万", 1e5), ("万", 1e4), ("千", 1e3), ("百", 1e2),
]

# 特殊基准物理量的“每 1 无前缀单位”换算到目标基本量纲的系数
# 量纲族约定：mass_kg（质量 kg）、energy_wh（电量 Wh）、power_mw（功率 MW 当电量语境）、generic（件/头/辆/台/间夜等计数或物理件）
def _parse_qty_unit(u: str) -> tuple[float, str]:
    """把数量单位解析成 (转换到基本量纲的乘数, 量纲族标识)。

    基本量纲选择（使同族能约分）：
    - 质量：kg（吨=1000kg、公斤=1kg）
    - 电量：Wh（MWh=1e6 Wh、GWh=1e9 Wh、kWh=1000 Wh）
    - 算力：P（万P=1e4 P、千P=1e3 P）
    - 运量/箱量：TEU（万TEU=1e4 TEU）
    - 通用计数/其它物理件（辆/头/台/件/间夜/瓶/吨以外的物理单位）：base_token（前缀已乘上）
    """
    s = str(u or "").strip().replace(" ", "")
    s = re.sub(r"/(年|季|月|半年)$", "", s)
    scale = 1.0
    for pref, mult in _UNIT_PREFIXES:
        if s.startswith(pref) and len(s) > len(pref):
            scale = mult
            s = s[len(pref):]
            break
    # 特殊物理基本单位映射（保证“万吨”与“元/公斤”也能换算！）
    special = {
        "吨": ("mass_kg", 1000.0), "公斤": ("mass_kg", 1.0), "kg": ("mass_kg", 1.0),
        "吨": ("mass_kg", 1000.0), "斤": ("mass_kg", 0.5),
        "GWh": ("energy_wh", 1e9), "MWh": ("energy_wh", 1e6), "kWh": ("energy_wh", 1e3), "Wh": ("energy_wh", 1.0),
        "GW": ("energy_wh", 1e9),  # 行业案例惯例：储能 GW 按电量 GWh 计量（鹏辉案例 40GW×0.29元/Wh=116亿）
        "MW": ("energy_wh", 1e6),
        "万": ("count", 1.0),
    }
    if s in special:
        fam, base_mul = special[s]
        return scale * base_mul, fam
    if s in ("P", "P/年"):
        return scale, "compute_p"
    if s == "TEU":
        return scale, "teu"
    return scale, f"unit:{s}"


def _parse_price_unit(u: str) -> tuple[float, str, str]:
    """解析单价/单值单位如 '元/吨'、'万元/P/年'、'元/kg'。

    返回 (每 1 单位分母的元数因子对应的元标量, 分母基本单位描述, 分母解析键)：
    实际定义为 (yuan_per_unit, denom_family, denom_qty_factor) 三个值：
    - yuan_per_unit：1 个“分母基本单位”对应多少元 = (分子元标量 / 分母原始 scale)
    返回三元组 (numerator_yuan, denom_scale_to_family_base, denom_family)
    以便与 _parse_qty_unit 对齐约分！
    """
    s = str(u or "").strip().replace(" ", "")
    s = re.sub(r"/(年)$", "", s)
    if "/" not in s:
        # 纯金额单位（如 亿元、万元/万元）：交给 unit_factor_to_yuan 处理，不走单价路径
        raise FormulaError(f"非单价单位: {u!r}")
    num, den = s.split("/", 1)
    # 分子：元 / 万元 / 亿元
    num_scale = 1.0
    if num.startswith("亿"):
        num_scale, num = 1e8, num[1:]
    elif num.startswith("万"):
        num_scale, num = 1e4, num[1:]
    if num != "元" and num != "":
        raise FormulaError(f"暂不支持非人民币币种单价 {u!r}（需先换算为人民币元/单位）")
    # 分母：注意“元/吨”里的吨 scale 1，“万元/P/年”里的 P scale 1
    den_factor, den_fam = _parse_qty_unit(den)
    return num_scale, den_factor, den_fam


def unit_group(unit: str) -> str:
    """粗量纲归类（供检索与输入校验）：percent / price / volume / money / multiple / count / other。"""
    u = str(unit or "").replace(" ", "")
    if "%" in u:
        return "percent"
    if "/" in u and "元" in u.split("/")[0]:
        return "price"
    if u in ("倍", "x", "X") or u.endswith("倍"):
        return "multiple"
    if any(k in u for k in ("亿元", "万元")) and "/" not in u:
        return "money"
    if u in ("元", "亿", "万"):
        return "money"
    # 非货币的物理量/计数
    return "volume"


def revenue_factor_with_weight(qty_unit: str, price_unit: str, weight_per_unit: float = 0.0) -> tuple[float, str]:
    """数量按“头/只/辆”计数、单价按“元/公斤”给：先乘单只重量 weight_kg（kg/只）折成公斤再乘单价。

    万头 × weight_kg(kg/头) × (元/kg) ÷ 1e8 → 亿元：万头=1e4 头 → 1e4×weight_kg kg。
    """
    n_yuan, d_s, d_fam = _parse_price_unit(price_unit)
    if d_fam == "mass_kg" and weight_per_unit and weight_per_unit > 0:
        q_s, q_fam = _parse_qty_unit(qty_unit)
        kg_per_qty_val = q_s * weight_per_unit
        factor = kg_per_qty_val * n_yuan / (d_s * 1e8)
        note = f"单位换算：{qty_unit}×{weight_per_unit:g}kg/单位×{price_unit}÷1e8={_fmt_coef(factor)}（折公斤口径）"
        return factor, note
    return revenue_factor_yi(qty_unit, price_unit)


def revenue_factor_yi(qty_unit: str, price_unit: str) -> tuple[float, str]:
    """计算 `qty_value × price_value × factor = 营收/利润(亿元)` 的精确换算系数。

    原理：
      qty 的基本单位数 = qty_val × qty_scale（分母基本单位同族）
      每个基本单位价格（元） = price_val × (num_yuan / denom_base_scale)
      总元 = qty_val × qty_scale × price_val × num_yuan / denom_base_scale
      亿元 = 总元 ÷ 1e8
    其中 qty_scale 与 denom_base_scale 同量纲族时可完美约分（如 万吨 与 元/吨：qty_scale=1e4 吨、分母吨=1 → factor=1e-4）；
    若分母是元/公斤而 qty 是万吨：qty_scale=1e4（吨单位），分母按 kg：qty 转 kg 的乘数是 1e4×1000=1e7 kg，分母 factor=1 kg → factor=1e7/1e8=0.1！
    为处理“量用吨、价用元/公斤”这类跨基本单位的情况，统一把两者的 scale 都换算到 **族基本单位**（kg / Wh / count 本身）：
    """
    # 重新用族基本单位计算：qty_scale_in_base 与 denom_scale_in_base 同单位
    def _to_family_base(u: str) -> tuple[float, str]:
        return _parse_qty_unit(u)

    q_s, q_fam = _parse_qty_unit(qty_unit)
    n_yuan, d_s, d_fam = _parse_price_unit(price_unit)
    # 若族一致直接约分；若一方是分母族（如 count）而另一方是 unit:xx，一致名才匹配
    if q_fam != d_fam:
        # 容许“头/头”“辆/辆”等精确字符串已在 unit: 名里一致；不一致时抛错而非瞎乘
        raise FormulaError(f"量纲不匹配：数量单位 {qty_unit!r}（族 {q_fam}）与单价单位 {price_unit!r}（分母族 {d_fam}）不同族")
    factor = q_s * n_yuan / (d_s * 1e8)
    note = f"单位换算：{qty_unit}×{price_unit}×{_fmt_coef(factor)} = 亿元（按 {q_fam} 基准约分）"
    return factor, note


def _fmt_coef(x: float) -> str:
    if x == 0:
        return "0"
    ax = abs(x)
    if ax >= 0.01 and ax <= 100000:
        return f"{x:.6f}".rstrip("0").rstrip(".")
    return f"{x:.6g}"


def _fmt(n: Any) -> str:
    try:
        f = float(n)
        if abs(f) >= 100:
            return f"{f:.1f}"
        return f"{f:.4g}"
    except Exception:  # noqa: BLE001
        return str(n)


# ---------------------------------------------------------------------------
# 拓扑表达式生成（输出单元利润/市值表达式 + 展示标签）
# ---------------------------------------------------------------------------

def _unit_of_safe(vid_map: dict, k: str) -> str:
    return str((vid_map.get(k) or {}).get('unit') or '')


def build_unit_expression(unit: dict, global_val_mode: str = "") -> dict:
    """为单个 BusinessUnit 生成利润表达式（亿元）与默认 PE 变量或市值表达式。

    支持的显式模式（若解构器给了 custom_expression 且通过语法校验则优先采用，但仍受单位校验）：
    - T1 量价成本：
      - 模式 A（有 margin_var_id）：`qty_var × price_var × factor × (margin_var / 100)`
      - 模式 B（有 cost_var_id，无 margin）：`qty_var × (price_var - cost_var) × factor`（成本按 direction=lower_better 代入）
    - T2 终端网络：`terminals_var × unit_rev_var × (util_var/100 可选) × (margin_var/100) × factor`
    - T3 订单生命周期：`backlog_var ÷ years_var × (margin_var/100) × factor`
    - T4 外部缺口：`gap_var × (share_var/100) × (margin_var/100)`（利润亿）或直接目标市值
    - T5 正常化盈利：`profit_var`（亿元）直接作为利润叶变量
    """
    topo = str(unit.get("topology") or "").upper()
    if topo == "BRIDGE":
        topo = "BRIDGE"
    if topo not in VALID_TOPOLOGIES:
        raise FormulaError(f"不支持的拓扑 {unit.get('topology')!r}")

    vid_map = {v["id"]: v for v in (unit.get("variables") or []) if _VAR_ID_RE.match(str(v.get("id") or ""))}
    by_role: dict[str, str] = {}
    for _vid, _vv in vid_map.items():
        _r = str(_vv.get("var_role") or "")
        if _r and _r not in by_role:
            by_role[_r] = _vid
    mode = str(unit.get("profit_mode") or "").strip()
    if not mode:
        if global_val_mode == "dividend_bond" and topo == "T5":
            mode = "dividend_bond"
        elif global_val_mode == "direct_mcap" and topo == "T4":
            mode = "event_mcap"

    # V4：显式自定义表达式优先于任何拓扑模板分支（必须在 T5/T3/T4/BRIDGE 默认分支之前）
    if unit.get("expression"):
        expr = str(unit["expression"])
        validate_expr_syntax(expr, set(vid_map.keys()))
        if unit.get("output_is_mcap"):
            return {"kind": "direct_mcap", "mcap_expr": expr, "profit_expr": None,
                    "formula_note": f"业务单元直接市值表达式（单位亿元）：{expr}"}
        return {"kind": "unit_profit", "profit_expr": expr, "revenue_expr": unit.get("revenue_expression") or None,
                "formula_note": f"自定义业务利润表达式：{expr}"}

    # V4：普通股权益×PB 模式（如银行/重资产/破净资产锚，统一用普通股净资产变量，不混入永续债）
    if mode == "pb_equity":
        eq_id = by_role.get("equity") or by_role.get("book_equity")
        if not eq_id:
            for k, v in vid_map.items():
                lbl = str(v.get("label") or "")
                if any(t in k.lower() for t in ("ordinary_equity", "book_equity", "parent_equity", "net_asset", "equity")) or any(w in lbl for w in ("普通股", "归母净资产", "每股净资产", "净资产")):
                    eq_id = k
                    break
        if not eq_id:
            raise FormulaError("pb_equity 模式缺少普通股净资产变量（ordinary_equity）")
        pb_id = by_role.get("pb") or by_role.get("pb_multiple")
        if not pb_id:
            for k, v in vid_map.items():
                lbl = str(v.get("label") or "")
                if k.lower() in ("pb", "pb_multiple", "pb_ratio") or "PB" in lbl.upper() or "市净率" in lbl:
                    pb_id = k
                    break
        if pb_id:
            return {"kind": "direct_mcap", "mcap_expr": f"{eq_id} * {pb_id}", "profit_expr": None,
                    "formula_note": f"普通股净资产×PB：{eq_id}（亿元）×{pb_id}（倍）→ 目标市值（亿元）"}
        if isinstance(unit.get("pe"), (dict, int, float)):
            return {"kind": "pb_mcap", "equity_expr": eq_id, "profit_expr": None, "mcap_expr": None,
                    "formula_note": f"普通股净资产×PB三档（{eq_id}×PB）→ 目标市值（亿元）"}
        raise FormulaError("pb_equity 模式缺少 PB 变量或 pe(PB) 三档")

    if topo == "T6":
        return {"kind": "asset_floor", "profit_expr": None, "steps": ["纯资产参考底模式：不计算利润锚"]}

    # 显式 T5 分红类债：dividend ÷ yield 直接出市值（单独 kind）
    if topo == "T5" and mode == "dividend_bond":
        d_id = unit.get("dividend_var_id") or "div"
        y_id = unit.get("yield_var_id") or "yield_pct"
        if d_id not in vid_map or y_id not in vid_map:
            # 自动按单位/标签识别分红与利率变量 id
            for vid, vv in vid_map.items():
                if unit_group(vv.get("unit") or "") == "percent" and y_id not in vid_map:
                    y_id = vid
                if unit_group(vv.get("unit") or "") == "money" and d_id not in vid_map:
                    d_id = vid
        if d_id not in vid_map or y_id not in vid_map:
            raise FormulaError("dividend_bond 模式缺少分红或利率变量")
        # yield 是百分数（如 2.78），市值亿 = div / (y/100) = div*100/y
        # 利率分母越高估值越低：自动标记 direction=lower_better（原地写入 variables 对象，scenario_env 读取时生效）
        for _vv in (unit.get("variables") or []):
            if _vv.get("id") == y_id:
                _vv["direction"] = "lower_better"
        expr = f"{d_id} * 100 / {y_id}"
        return {
            "kind": "direct_mcap", "mcap_expr": expr, "profit_expr": None,
            "formula_note": f"类债估值：分红 ÷ (利率% ÷100) = {d_id}×100÷{y_id}（亿元）",
        }

    # T4 事件/目标市值直接给（北汽模式）
    if topo == "T4" and mode == "event_mcap":
        t_id = unit.get("target_mcap_var_id") or next((k for k in vid_map if "target" in k or "mcap" in k), next(iter(vid_map.keys()), ""))
        if t_id not in vid_map:
            raise FormulaError("event_mcap 模式缺少目标市值变量")
        return {"kind": "direct_mcap", "mcap_expr": t_id, "profit_expr": None,
                "formula_note": f"事件目标市值直接锚定 {t_id}（亿元）"}

    # 指定变量名查找 helper
    def _find_by_role(cands: tuple[str, ...]) -> Optional[str]:
        _role_map = {
            "qty": ("qty",), "vol": ("qty",), "volume": ("qty",), "capacity": ("qty",), "terminals": ("qty",),
            "price": ("price",), "asp": ("price",), "unit_price": ("price",),
            "cost": ("cost",), "unit_cost": ("cost",),
            "margin": ("margin",), "net_margin": ("margin",),
            "util": ("util",), "utilization": ("util",),
        }
        _r_keys = set()
        for c in cands:
            _r_keys.update(_role_map.get(c, ()))
        for rk in _r_keys:
            if rk in by_role:
                return by_role[rk]
        if "unit_profit" in by_role and any(c in ("price", "unit_price", "asp", "unit_profit", "head_profit") for c in cands):
            return by_role["unit_profit"]
        for c in cands:
            if c in vid_map:
                return c
        # 模糊匹配变量 unit/label
        for k, v in vid_map.items():
            lbl = str(v.get("label") or "")
            u = str(v.get("unit") or "")
            for token in cands:
                if token in k or token in lbl:
                    return k
                if token in ("price", "asp", "unit_price") and any(w in lbl for w in ("单价", "均价", "售价", "价格", "猪价", "奶价", "RevPAR", "单P", "头均", "加工费", "单值")):
                    return k
                if token in ("qty", "vol", "volume", "capacity", "units", "sales") and any(w in lbl for w in ("销量", "产量", "出栏", "产能", "规模", "出货", "销量", "运量", "间夜")):
                    return k
        return None

    def _unit_of(vid: str) -> str:
        return str(vid_map[vid].get("unit") or "")

    if topo == "T5" or unit.get("use_t5_profit"):
        p_id = _find_by_role(("norm_profit", "profit", "profit_yi", "np", "np_norm")) or next(iter(vid_map.keys()), None)
        if not p_id:
            raise FormulaError("T5 正常化利润模式缺少利润变量")
        return {"kind": "unit_profit", "profit_expr": p_id, "revenue_expr": unit.get("revenue_expr"),
                "formula_note": f"正常化/可持续归母利润：{vid_map[p_id].get('label', p_id)}（亿元）"}

    if topo == "T3":
        # 在手订单/年交付额（亿元） ÷ 确认年限 T × 净利率%
        b_id = _find_by_role(("backlog", "orders", "order_amount", "contract")) or next((k for k, v in vid_map.items() if unit_group(v.get("unit") or "") == "money"), None)
        y_id = _find_by_role(("years", "duration", "period_years")) or next((k for k, v in vid_map.items() if "年" in str(v.get("unit")) and "%" not in str(v.get("unit")) and unit_group(v.get("unit") or "") != "money"), None)
        m_id = _find_by_role(("margin", "net_margin")) or next((k for k, v in vid_map.items() if unit_group(v.get("unit") or "") == "percent"), None)
        if not b_id or not y_id or not m_id:
            raise FormulaError("T3 订单生命周期模式缺少 backlog(亿元)/years(年)/margin(%) 变量")
        expr = f"({b_id} / {y_id}) * ({m_id} / 100)"
        return {"kind": "unit_profit", "profit_expr": expr, "revenue_expr": f"({b_id} / {y_id})",
                "formula_note": f"在手订单÷交付年限×净利率：({b_id}÷{y_id})×({m_id}%) → 年化利润(亿元)"}

    if topo == "T4":
        # 外部缺口替代（gap 亿元 × share% × margin%）；若 mode 为 event_mcap 已在上面处理
        g_id = _find_by_role(("gap", "tam", "space", "demand")) or next((k for k, v in vid_map.items() if unit_group(v.get("unit") or "") == "money"), None)
        pct_ids = [k for k, v in vid_map.items() if unit_group(v.get("unit") or "") == "percent"]
        s_id = next((k for k in pct_ids if any(w in str(vid_map[k].get("label")) for w in ("份额", "占比", "获取"))), pct_ids[0] if pct_ids else None)
        m_id = next((k for k in pct_ids if k != s_id and any(w in str(vid_map[k].get("label")) for w in ("净利", "净利率", "利润"))), None) or (pct_ids[1] if len(pct_ids) > 1 else None)
        if g_id and s_id and m_id:
            expr = f"{g_id} * ({s_id} / 100) * ({m_id} / 100)"
            return {"kind": "unit_profit", "profit_expr": expr,
                    "revenue_expr": f"{g_id} * ({s_id} / 100)",
                    "formula_note": f"外部缺口替代：缺口{g_id}亿×份额({s_id}%)×净利率({m_id}%) → 利润(亿元)，再乘生态位PE"}
        # 若直接给了单变量利润（如外部给定的目标利润三档）：用唯一数值变量
        if len(vid_map) == 1:
            pk = next(iter(vid_map.keys()))
            return {"kind": "unit_profit", "profit_expr": pk, "revenue_expr": None,
                    "formula_note": f"事件/情景利润变量 {pk}（亿元）"}

    if topo == "BRIDGE":
        # 桥式：可带一个主利润基线变量 base_profit
        p_id = _find_by_role(("base_profit", "profit", "profit_base", "net_profit"))
        base_expr = p_id if p_id else "0"
        lbl = vid_map[p_id].get("label") if p_id else "收支桥起点0"
        return {"kind": "unit_profit", "profit_expr": base_expr, "revenue_expr": None,
                "formula_note": f"收支桥起点：{lbl}"}

    # 优先显式识别变量角色：unit_profit（单位净利）与 revenue（营业收入亿元）与 margin（净利率%）
    _up_var_id = next((v["id"] for v in unit.get("variables") or [] if v.get("var_role") == "unit_profit"), None)
    if _up_var_id is None:
        for v in (unit.get("variables") or []):
            _lbl_v = str(v.get("label") or "")
            if any(k in _lbl_v for k in ("均净利", "均利润", "单位净利", "单P净利", "头均净利")) and unit_group(str(v.get("unit") or "")) == "price":
                _up_var_id = v["id"]
                break
    _rev_var_id = next((v["id"] for v in unit.get("variables") or [] if v.get("var_role") in ("revenue", "income_rev")), None)
    if _rev_var_id is None:
        # 金额（亿元）且标签含“收入/营收/销售额”的变量
        for v in (unit.get("variables") or []):
            _u_s = str(v.get("unit") or "")
            if "/" not in _u_s and "%" not in _u_s and any(w in _u_s for w in ("亿元", "亿", "万元", "万")):
                if any(k in str(v.get("label") or "") for k in ("收入", "营收", "销售额")):
                    _rev_var_id = v["id"]
                    break

    qty_id = _find_by_role(("qty", "vol", "volume", "capacity", "cap", "units", "sales", "shipment", "terminals", "backlog", "gap", "store"))
    if qty_id and (unit_group(_unit_of_safe(vid_map, qty_id)) in ("money", "percent") or "体重" in str(vid_map[qty_id].get("label")) or "单价" in str(vid_map[qty_id].get("label")) or "均价" in str(vid_map[qty_id].get("label"))):
        # 数量槽被误配成了金额/百分率/体重：换一个真正物理量纲且非体重/单价的变量
        qty_id = next((k for k, v in vid_map.items() if unit_group(str(v.get("unit") or "")) == "volume" and "体重" not in str(v.get("label")) and "单价" not in str(v.get("label"))), None)
    price_id = None if mode in ("unit_profit_direct", "head_profit") else _find_by_role(("price", "up", "asp", "unit_price", "profit_per_unit", "head_profit", "tariff", "revpar", "unit_rev", "fee", "tc"))
    if price_id and (unit_group(str(vid_map[price_id].get("unit") or "")) != "price" or price_id == qty_id or "成本" in str(vid_map[price_id].get("label"))):
        # price 槽误配到百分率或非单价变量：改找真正的 price 单位变量
        price_id = next((k for k, v in vid_map.items() if k != qty_id and unit_group(str(v.get("unit") or "")) == "price" and "成本" not in str(v.get("label"))), None)
    # 若有明确 unit_profit 变量，直接进入单位净利模式
    if _up_var_id and qty_id:
        _uu = _unit_of_safe(vid_map, _up_var_id)
        if unit_group(_uu) == "price":
            try:
                _f_up, _n_up = revenue_factor_yi(_unit_of_safe(vid_map, qty_id), _uu)
                return {"kind": "unit_profit", "profit_expr": f"{qty_id} * {_up_var_id} * {_fmt_coef(_f_up)}", "revenue_expr": None,
                        "factor_note": _n_up,
                        "formula_note": f"{vid_map[qty_id].get('label')}×{vid_map[_up_var_id].get('label')}（单位净利口径）→ 利润(亿元)；{_n_up}"}
            except Exception:
                pass

    # 营收(亿元) × 净利率(%) 模式（服务业/软件/算力租赁等金额口径建模常用）
    _margin_any = next((v["id"] for v in unit.get("variables") or [] if unit_group(str(v.get("unit") or "")) == "percent" and ("margin" in v["id"] or "净利率" in str(v.get("label")) or v.get("var_role") == "margin")), None)
    if _rev_var_id and _margin_any and unit.get("topology") in ("T1", "T5"):
        return {"kind": "unit_profit",
                "profit_expr": f"{_rev_var_id} * {_margin_any} / 100",
                "revenue_expr": _rev_var_id,
                "formula_note": f"营业收入×净利率：{_rev_var_id}(亿元)×{_margin_any}%÷100 → 利润(亿元)"}

    if qty_id is None or price_id is None:
        # 实在抽不出量价对 → 回退纯利润变量（若有）
        p_id = _find_by_role(("profit", "np", "profit_yi"))
        if p_id:
            return {"kind": "unit_profit", "profit_expr": p_id, "revenue_expr": None,
                    "formula_note": f"利润叶变量 {vid_map[p_id].get('label', p_id)}（亿元）"}
        raise FormulaError(f"拓扑 {topo} 缺少可识别的销量与单价变量（变量: {list(vid_map.keys())}）")

    util_id = _find_by_role(("util", "utilization", "load_factor", "occupancy"))
    # 自动识别“单位净利/头均利润/单P利润”型单价变量（不含“收入/售价/均价”字样时）
    # 单位净利口径检测前置到 margin/cost 选取之前（支持“吨均净利/件均净利/店均净利/头均净利/单P净利”等任意“均净利/均利润”）
    if price_id and mode not in ("unit_profit_direct",):
        _plbl = str(vid_map[price_id].get("label") or "")
        if (vid_map[price_id].get("var_role") == "unit_profit"
                or (price_id == by_role.get("unit_profit"))
                or (any(k in _plbl for k in ("均净利", "均利润", "单位净利", "单件利润", "单品净利", "单P", "头均利润")) and "净利" in _plbl and not any(k in _plbl for k in ("售价", "均价", "收入")))):
            mode = "unit_profit_direct"
    # 净利率优先取显式 margin 角色或标签含“净利”的 % 变量，严禁把“利用率/渗透率/份额”误当净利率相乘！
    _pct_vars = [k for k, v in vid_map.items() if unit_group(str(v.get("unit") or "")) == "percent"]
    margin_id = next((k for k in _pct_vars if vid_map[k].get("var_role") == "margin" or "净利" in str(vid_map[k].get("label")) or k == "margin" or k.endswith("_margin")), None)
    if margin_id is None:
        margin_id = next((k for k in _pct_vars if not any(w in str(vid_map[k].get("label")) for w in ("利用率", "渗透率", "份额", "占比", "市占"))), None)
    cost_id = None if margin_id else _find_by_role(("cost", "unit_cost", "full_cost"))
    if cost_id and cost_id == price_id:
        cost_id = None
    if margin_id and unit_group(str(vid_map[margin_id].get("unit") or "")) != "percent":
        margin_id = None

    qty_u = _unit_of(qty_id)
    pr_u = _unit_of(price_id)

    if mode in ("unit_profit_direct", "head_profit"):
        factor, note = revenue_factor_yi(qty_u, pr_u)
        p_expr = f"{qty_id} * {price_id} * {_fmt_coef(factor)}"
        return {"kind": "unit_profit", "profit_expr": p_expr, "revenue_expr": None,
                "factor_note": note,
                "formula_note": f"{vid_map[qty_id].get('label')}×{vid_map[price_id].get('label')}（单位净利口径） → 利润(亿元)；{note}"}
    if cost_id is not None:
        # 利润 = qty × (price − cost) × 换算系数（单价与成本同单位；若给 weight_kg 则先把“头/只”折成 kg）
        w_kg = _f_or_none(unit.get("weight_kg")) or 0.0
        factor, note = revenue_factor_with_weight(qty_u, pr_u, w_kg)
        wf = _f_or_none(unit.get("weight_factor")) or 1.0
        w_expr = f" * {_fmt_coef(wf)}" if wf != 1.0 else ""
        p_expr = f"{qty_id} * ({price_id} - {cost_id}) * {_fmt_coef(factor)}{w_expr}"
        r_expr = f"{qty_id} * {price_id} * {_fmt_coef(factor)}{w_expr}"
        if util_id:
            # 利用率对销量产能生效（避免重复乘：假设 qty 是产能时乘 util，qty 已是销量时解构器不加 util）
            if unit.get("qty_is_capacity", True):
                p_expr = f"({qty_id} * {util_id} / 100) * ({price_id} - {cost_id}) * {_fmt_coef(factor)}{w_expr}"
                r_expr = f"({qty_id} * {util_id} / 100) * {price_id} * {_fmt_coef(factor)}{w_expr}"
        return {"kind": "unit_profit", "profit_expr": p_expr, "revenue_expr": r_expr, "factor_note": note,
                "formula_note": f"{vid_map[qty_id].get('label')}{('×利用率' if util_id and unit.get('qty_is_capacity', True) else '')}×({price_id}单价−{cost_id}单位成本){('×单重' + _fmt_coef(wf)) if wf != 1.0 else ''} → 利润(亿元)；{note}"}

    if mode in ("unit_profit_direct", "head_profit") or ("profit" in price_id and "price" == price_id and False):
        # 规模×单单位净利（利通单P年化净利、头均利润）：price_id 本身就是单位利润（不是营收单价）
        factor, note = revenue_factor_yi(qty_u, pr_u)
        p_expr = f"{qty_id} * {price_id} * {_fmt_coef(factor)}"
        return {"kind": "unit_profit", "profit_expr": p_expr, "revenue_expr": None,
                "factor_note": note,
                "formula_note": f"{vid_map[qty_id].get('label')}×{vid_map[price_id].get('label')}（单位净利口径） → 利润(亿元)；{note}"}
    if margin_id is None:
        raise FormulaError(f"拓扑 {topo} 既缺净利率变量又缺单位成本变量")
    factor, note = revenue_factor_yi(qty_u, pr_u)
    prefix = f"{qty_id}"
    if util_id:
        if unit.get("qty_is_capacity", True):
            prefix = f"({qty_id} * {util_id} / 100)"
    p_expr = f"{prefix} * {price_id} * {_fmt_coef(factor)} * ({margin_id} / 100)"
    r_expr = f"{prefix} * {price_id} * {_fmt_coef(factor)}"
    return {
        "kind": "unit_profit", "profit_expr": p_expr, "revenue_expr": r_expr, "factor_note": note,
        "formula_note": f"{vid_map[qty_id].get('label')}{'×利用率' if util_id and unit.get('qty_is_capacity', True) else ''}×单价 × 净利率 ÷100 → 利润(亿元)；{note}",
    }


# ---------------------------------------------------------------------------
# 情景向量映射与求值
# ---------------------------------------------------------------------------

SCENARIOS = ("bear", "base", "bull")


def money_unit_to_yi_factor(unit: str) -> float:
    """货币金额单位 → 亿元 的换算乘数（万元/亿元/千元/元 等）。非纯金额单位返回 1.0。"""
    u = str(unit or "").strip().replace(" ", "")
    if "/" in u or "%" in u:
        return 1.0
    if u.startswith("亿"):
        return 1.0
    if u.startswith("千万"):
        return 1e7 / 1e8
    if u.startswith("百万"):
        return 1e6 / 1e8
    if u.startswith("十万"):
        return 1e5 / 1e8
    if u.startswith("万"):
        return 1e4 / 1e8
    if u.startswith("千"):
        return 1e3 / 1e8
    if u == "元" or u.startswith("元"):
        return 1.0 / 1e8
    return 1.0


def scenario_env(v: dict, scen: str, overrides: Optional[dict[str, float]] = None) -> float:
    key = {"bear": "low", "base": "base", "bull": "high"}[scen]
    val = v.get(key)
    if val is None:
        # 单点值兜底：兼容只给 value 的输入
        val = v.get("value")
    if val is None:
        raise FormulaError(f"变量 {v.get('id')} 缺少数值（{key}）")
    x = float(val)
    direction = str(v.get("direction") or "higher_better")
    if v.get("_is_bridge_item") and (v.get("sign") is not None and float(v.get("sign") or 0) < 0 or v.get("effect") == "deduct"):
        direction = "lower_better"
    if direction == "lower_better":
        # 成本/费用/年限：对利润不利的一端（高值）放在 bear
        if scen == "bear":
            x = float(v.get("high") if v.get("high") is not None else x)
        elif scen == "bull":
            x = float(v.get("low") if v.get("low") is not None else x)
    if overrides and v["id"] in overrides:
        x = float(overrides[v["id"]])
    # 纯金额变量统一归一为亿元（除非它是单价类，price_per_unit 含 '/' 不会到这里）
    ug = unit_group(v.get("unit") or "")
    if ug == "money" and not v.get("_unit_already_yi"):
        x = x * money_unit_to_yi_factor(v.get("unit") or "")
    return x


def _resolve_profit_basis(u: dict, unit_profit_ids: dict[str, str]) -> str:
    """判断业务单元算出的利润是否已属“归母口径（parent）”还是“含少数股东的总利润（pre_minority）”。

    - 单元显式声明 profit_basis 时优先使用；
    - 若公式直接来自底座归母利润变量（fact_base 来源）或“归母净利/净利率”代理 → parent（不再二次扣少数股东）；
    - 若是物理量价（销量×单价×净利率 或 销量×(价格−成本)，其中净利率来自合并报表时需区分）：
      * 销量×单位净利 来自外部毛估（derived_proxy 由归母净利推导）→ parent；
      * 物理量价来自毛估行业净利率时无法确定归属，保守按 blueprint 显式 minority_ratio_override 扣减一次。
    """
    pb = str(u.get("profit_basis") or "").strip()
    if pb in ("parent", "pre_minority"):
        return pb
    # 单元是否由“归母净利/归母利润/核心经营归母利润/联营合营收益/扣非归母”直接驱动
    # V4.1：凡源自底座归母净利、利润纯度 TTM(coreAdjustedParentProfitTTM)、联营投资收益或扣非归母的变量，
    # 强制 parent，绝不二次乘 (1 - minority_ratio)。
    for v in (u.get("variables") or []):
        role = str(v.get("var_role") or "").strip().lower()
        lbl = str(v.get("label") or "") + str(v.get("id") or "")
        ab = str(v.get("anchor_basis") or "").strip()
        st = str(v.get("source_type") or "").strip()
        origin = str(v.get("origin") or "").strip()
        is_fact = bool(ab == "fact_base" or st == "fact_base" or origin in ("fact_base", "evidence")
                       or ab.startswith("verified_evidence:"))
        if role in ("associate_income", "associate_profit", "joint_income", "equity_income", "associate_equity"):
            return "parent"
        if role in ("profit", "np", "net_profit", "norm_profit", "profit_yi", "core_profit", "parent_profit"):
            if is_fact or any(w in lbl for w in ("归母", "核心经营利润", "联营", "合营", "扣非")):
                return "parent"
        if any(w in lbl for w in ("归母", "核心经营利润", "核心调整利润", "扣非", "联营合营", "联营企业", "合营企业", "权益法投资收益")):
            if is_fact or role in ("profit", "associate_income", "associate_profit", "other"):
                return "parent"
        if origin == "derived_proxy" and role == "unit_profit":
            return "parent"
        if "归母净利率" in str(v.get("label") or "") and unit_group(str(v.get("unit") or "")) == "percent":
            return "parent"
    if u.get("profit_mode") == "unit_profit_direct" and any(v.get("origin") == "derived_proxy" for v in (u.get("variables") or [])):
        return "parent"
    # 其余（纯物理量价×单价−成本、或行业净利率推算）按“未扣少数股东”口径处理（仅当有 override 或实测占比时扣减一次）
    return "pre_minority"


def evaluate_blueprint(bp: dict, profile=None, raw_data: Optional[dict] = None,
                       forensics: Optional[dict] = None,
                       audit: Optional[dict] = None) -> dict:
    """对完整 DriverBlueprint 做确定性求值（audit 为已执行的审计结果或 None）。

    口径纪律：
    - `minority_ratio_override`（如牧原案例 0.1）只作用于 `pre_minority` 口径单元；未显式指定 override 时，
      `fact_base`（底座归母净利/归母净利率）来源的单元本身已经是归母口径，不再二次扣减少数股东！
    - `sotp_pe` 混合 direct_mcap 与 profit 单元时，direct_mcap 部分绝不丢失或清零。
    - 多单元同名变量 id 在入口处做前缀隔离重写（见 _namespace_unique_ids）。
    """
    raw_data = raw_data or {}
    audit = audit or {}
    bp = _namespace_unique_ids(bp)
    units_in = bp.get("business_units") or []
    if not units_in:
        raise FormulaError("blueprint 无 business_units")

    resolved_units = []
    for u in units_in:
        spec = build_unit_expression(u, str(bp.get("valuation_mode") or ""))
        resolved_units.append({**u, "_spec": spec, "_basis": _resolve_profit_basis(u, {})})

    # 少数股东折算基数：优先显式 override（作者案例指定折算系数，作用 pre_minority 单元）；
    # 未给 override 时：对 fact_base 归母口径单元不再扣减，对非归母口径（如未说明权益比例的毛估利润）才按实测 minor_ratio 折算。
    explicit_minor = audit.get("minority_ratio_override")
    if explicit_minor is None and "minority_ratio" in (audit or {}):
        # audit 的 minority_ratio 默认取的是 blueprint override 或 forensics 实测——区分两者：
        explicit_minor = bp.get("minority_ratio_override")
    minor_ratio_auto = _f_or_none(forensics.get("minorityRatioEst")) if forensics else None
    minor_ratio_auto = minor_ratio_auto or 0.0
    explicit_minor_f = float(explicit_minor) if explicit_minor is not None else None

    val_mode = bp.get("valuation_mode") or "pe"
    bridge_items = bp.get("bridge_items") or []

    env_by_scen: dict[str, dict[str, Any]] = {}

    def _unit_minor_factor(u: dict) -> float:
        if u.get("_basis") == "parent":
            return 1.0  # 已是归母净利，绝不再二次扣减！
        # pre_minority：优先用显式 override（牧原×0.9）；否则用实测少数股东损益占比（若该单元利润本身不是财报归母口径）
        if explicit_minor_f is not None:
            return 1.0 - explicit_minor_f
        return 1.0 - minor_ratio_auto

    def _run_one_scen(scen: str, overrides: Optional[dict[str, float]] = None) -> dict:
        u_profits: dict[str, float] = {}
        u_parent_profits: dict[str, float] = {}
        u_direct: dict[str, float] = {}
        u_details = []
        for u in resolved_units:
            uid = u["id"]
            spec = u["_spec"]
            local_env = {}
            for v in (u.get("variables") or []):
                local_env[v["id"]] = scenario_env(v, scen, overrides)
            for g in (bp.get("global_variables") or []):
                local_env[g["id"]] = scenario_env(g, scen)
            if spec["kind"] == "direct_mcap":
                m = eval_expr(spec["mcap_expr"], local_env)
                u_direct[uid] = m
                u_details.append({"id": uid, "name": u.get("name"), "mcap_yi": round(m, 2)})
            elif spec["kind"] == "pb_mcap":
                eqv = eval_expr(spec["equity_expr"], local_env)
                pbv = _pe_val(u.get("pe") or {}, scen, bp.get("pe") or {})
                m = eqv * pbv
                u_direct[uid] = m
                u_details.append({"id": uid, "name": u.get("name"), "mcap_yi": round(m, 2)})
            elif spec["kind"] == "asset_floor":
                u_details.append({"id": uid, "name": u.get("name"), "note": "资产参考底，无利润"})
            else:
                p = eval_expr(spec["profit_expr"], local_env)
                r = eval_expr(spec["revenue_expr"], local_env) if spec.get("revenue_expr") else None
                u_profits[uid] = p
                u_parent_profits[uid] = p * _unit_minor_factor(u)
                item = {"id": uid, "name": u.get("name"), "profit_yi": round(p, 2),
                        "parent_profit_yi": round(p * _unit_minor_factor(u), 2), "basis": u.get("_basis")}
                if r is not None:
                    item["revenue_yi"] = round(r, 2)
                u_details.append(item)

        core_profit = sum(u_profits.values())
        # bridge_items 是否已属归母口径：bridge 明确给的是归母调整项（如总部费用、归母口径投入），不再额外扣少数股东
        b_adjust = 0.0
        for i, b in enumerate(bridge_items):
            _b_ctx = dict(b, _is_bridge_item=True)
            bval = scenario_env(_b_ctx, scen, overrides)
            sign = -1.0 if (b.get("sign") is not None and float(b["sign"]) < 0) or b.get("effect") == "deduct" else 1.0
            # 统一先取绝对额再乘符号：避免 LLM 同时给负数金额和 sign=-1 导致负负得正变成利润加项
            b_adjust += sign * abs(float(bval))

        parent_sum_units = sum(u_parent_profits.values())
        assoc_inc = _f_or_none(bp.get("associate_income_yi")) or 0.0
        # 归母合并利润 = 各单元按口径折算后求和 + 收支桥调整 + 联营收益
        parent_profit_total = parent_sum_units + b_adjust + assoc_inc

        mcap = None
        mcap_formula = ""
        if val_mode in ("direct_mcap", "dividend_bond"):
            mcap = sum(u_direct.values())
            mcap_formula = f"目标市值直接汇总 = {_fmt(mcap)} 亿元"
        elif val_mode == "sotp_pe":
            # 分部各自乘各自 PE 加总（直接市值单元 u_direct 不丢；利润单元按各自归母口径折算后的利润乘 PE）
            parts = []
            tot = 0.0
            for u in resolved_units:
                uid = u["id"]
                if u.get("_spec", {}).get("kind") in ("direct_mcap", "pb_mcap"):
                    mv = u_direct.get(uid, 0.0)
                    tot += mv
                    parts.append(f"{u.get('name', uid)} 直接市值 {_fmt(mv)}亿")
                elif u.get("_spec", {}).get("kind") == "unit_profit":
                    pp = u_parent_profits.get(uid, 0.0)
                    pe_val = _pe_val(u.get("pe") or {}, scen, bp.get("pe") or {})
                    contrib = max(0.0, pp) * pe_val  # 负利润分部给 0 市值，其亏损投入由 bridge_items 负向扣减表达
                    tot += contrib
                    parts.append(f"{u.get('name', uid)} {_fmt(pp)}亿×{_fmt(pe_val)}PE")
            # 合并层面收支桥与联营按整体 PE 折算（与单元并列展示）
            pe_global = _pe_val(bp.get("pe") or {}, scen, {})
            if abs(b_adjust) > 1e-6:
                b_mcap = b_adjust * pe_global
                tot += b_mcap
                parts.append(f"收支桥调整 {_fmt(b_adjust)}亿×{_fmt(pe_global)}PE={_fmt(b_mcap)}亿")
            if abs(assoc_inc) > 1e-6:
                a_mcap = assoc_inc * pe_global
                tot += a_mcap
                parts.append(f"联营收益 {_fmt(assoc_inc)}亿×{_fmt(pe_global)}PE")
            mcap = tot
            mcap_formula = f"SOTP 分部加总：{' + '.join(parts)} = {_fmt(mcap)} 亿元（利润口径含少数股东者已折算）"
        elif u_direct and not u_profits:
            mcap = sum(u_direct.values())
            mcap_formula = f"单元直接市值加总 = {_fmt(mcap)} 亿元"
        else:
            # 默认 pe 模式：合并归母利润（各单元口径已统一折算）× 整体合理 PE；含 direct_mcap 单元则直接加
            pe_global = _pe_val(bp.get("pe") or {}, scen, {})
            op_mcap = parent_profit_total * pe_global
            mcap = op_mcap + sum(u_direct.values())
            mcap_formula = (f"合并归母净利（口径已统一）= {_fmt(parent_profit_total)} 亿元"
                            f"（分部归母利润和 {_fmt(parent_sum_units)} + 收支桥 {_fmt(b_adjust)} + 联营 {_fmt(assoc_inc)}）"
                            f" × {_fmt(pe_global)}PE"
                            + (f" + 直接市值单元 {_fmt(sum(u_direct.values()))}亿" if u_direct else "")
                            + f" = {_fmt(mcap)} 亿元")
        if mcap is not None and mcap <= 0:
            mcap = None
        return {"mcap": mcap, "parent_profit": parent_profit_total, "core_profit": core_profit,
                "b_adjust": b_adjust, "pe": _pe_val(bp.get("pe") or {}, scen, {}),
                "formula": mcap_formula, "units": u_details}

    for scen in SCENARIOS:
        env_by_scen[scen] = _run_one_scen(scen)

    caps = None
    caps_dict = {s: env_by_scen[s]["mcap"] for s in SCENARIOS}
    bear_floor_note = ""
    # 若中性/乐观市值为正、仅悲观档因分部亏损被归零或负值：不丢弃整股估值，用资产参考底或 0.45×base 保守托底下沿
    if (isinstance(caps_dict.get("base"), (int, float)) and caps_dict["base"] > 0
            and isinstance(caps_dict.get("bull"), (int, float)) and caps_dict["bull"] > 0
            and not (isinstance(caps_dict.get("bear"), (int, float)) and caps_dict["bear"] > 0)):
        fl_cap = _f_or_none(((forensics or {}).get("downsideFloor") or {}).get("floorCap"))
        bear_floor = fl_cap if (fl_cap and fl_cap > 0 and fl_cap < caps_dict["base"]) else round(caps_dict["base"] * 0.45, 2)
        caps_dict["bear"] = bear_floor
        bear_floor_note = f"悲观情景主业利润承压转亏，保守下沿以资产参考底/保守折扣托底 {round(bear_floor,2)} 亿（非可执行买点）"
        if audit is not None and isinstance(audit, dict):
            audit["status"] = "reference_only"
            audit["actionable_buy"] = False
            audit.setdefault("gaps", []).append(bear_floor_note)
    non_monotonic_flag = False
    if all(isinstance(v, (int, float)) and v > 0 for v in caps_dict.values()):
        raw_b, raw_m, raw_u = caps_dict["bear"], caps_dict["base"], caps_dict["bull"]
        if raw_b > raw_m * 1.02 or raw_m > raw_u * 1.02:
            non_monotonic_flag = True
            # 不悄悄交换标签掩盖：按保守单调链投影（悲观不高于中性、中性不高于乐观），并强制 reference_only
            caps_dict["base"] = min(raw_m, raw_u)
            caps_dict["bear"] = min(raw_b, caps_dict["base"])
            caps_dict["bull"] = max(raw_u, caps_dict["base"])
            if audit is not None and isinstance(audit, dict):
                audit["status"] = "reference_only"
                audit["actionable_buy"] = False
                audit.setdefault("gaps", []).append(
                    f"情景投影原始值非单调（悲观/中性/乐观原算得 {round(raw_b,1)}/{round(raw_m,1)}/{round(raw_u,1)} 亿），已按保守单调链收敛并降为参考区间")
        bear, base, bull = sorted([caps_dict["bear"], caps_dict["base"], caps_dict["bull"]])
        caps = {"bearCap": round(bear, 2), "baseCap": round(base, 2), "bullCap": round(bull, 2)}
    if bear_floor_note:
        env_by_scen["bear"]["formula"] = (env_by_scen["bear"].get("formula") or "") + "；" + bear_floor_note

    sens_table = _sensitivity_scan_v2(bp, resolved_units, bridge_items, val_mode, caps, _run_one_scen)
    mr_show = explicit_minor_f if explicit_minor_f is not None else minor_ratio_auto
    return {
        "caps": caps,
        "caps_by_raw_scenario": {k: (round(v, 2) if isinstance(v, (int, float)) else None) for k, v in caps_dict.items()},
        "scenario_details": env_by_scen,
        "steps": _build_steps(resolved_units, env_by_scen, caps, mr_show),
        "sensitivity": sens_table,
        "topSensitivity": sens_table[0] if sens_table else None,
        "minority_ratio_used": round(mr_show, 4),
        "units": resolved_units,
    }


def _namespace_unique_ids(bp: dict) -> dict:
    """把跨单元重名的变量 id 统一加单元前缀（如 u1_vol / u2_vol），同步重写 custom_expression。

    解决两个单元都叫 id="vol" 时互相覆盖 env、前端沙盘滑块串台的问题。
    """
    import copy as _copy
    import re as _re
    out = _copy.deepcopy(bp)
    cnt_by_id: dict[str, int] = {}
    for u in (out.get("business_units") or []):
        for v in (u.get("variables") or []):
            vid = str(v.get("id") or "v")
            cnt_by_id[vid] = cnt_by_id.get(vid, 0) + 1
    for u in (out.get("business_units") or []):
        uid = str(u.get("id") or "u")
        rename_map: dict[str, str] = {}
        for v in (u.get("variables") or []):
            old_id = str(v.get("id") or "v")
            new_id = f"{uid}_{old_id}" if cnt_by_id.get(old_id, 0) > 1 or not old_id.startswith(f"{uid}_") else old_id
            # 统一加单元前缀，保证全局唯一（除非已带本单元前缀且全库唯一）
            if not old_id.startswith(f"{uid}_"):
                new_id = f"{uid}_{old_id}"
            if new_id != old_id:
                rename_map[old_id] = new_id
                v["id"] = new_id
        def _sub(m):
            tok = m.group(0)
            return rename_map.get(tok, tok)
        for _ek in ("expression", "revenue_expression"):
            expr = u.get(_ek)
            if expr and rename_map:
                u[_ek] = _re.sub(r"[A-Za-z_][A-Za-z0-9_]*", _sub, str(expr))
        u["profit_mode"] = u.get("profit_mode")  # unchanged
    for b in (out.get("bridge_items") or []):
        pass
    return out


def _sensitivity_scan_v2(bp, resolved_units, bridge_items, val_mode, caps, run_fn) -> list[dict]:
    if not caps:
        return []
    mcap0 = caps["baseCap"]
    out = []
    for u in resolved_units:
        for v in (u.get("variables") or []):
            vid = v.get("id")
            base_v = _f_or_none(v.get("base") if v.get("base") is not None else v.get("value"))
            if base_v is None or not vid:
                continue
            r_up = run_fn("base", {vid: base_v * 1.1})["mcap"]
            r_dn = run_fn("base", {vid: base_v * 0.9})["mcap"]
            if r_up is None or r_dn is None or not mcap0:
                continue
            d_m = r_up - mcap0
            d_dn = mcap0 - r_dn
            impact_pct = max(abs(d_m), abs(d_dn)) / abs(mcap0) * 100.0
            out.append({
                "id": vid, "label": v.get("label", vid), "unit": v.get("unit", ""),
                "delta10PctProfitImpactPct": round(impact_pct, 2),
                "deltaProfitUp10Yi": round(d_m, 2),
                "note": f"{v.get('label', vid)} 每变动 10%，估值中枢约变动 {round(impact_pct, 1)}%",
            })
    out.sort(key=lambda x: abs(x.get("delta10PctProfitImpactPct") or 0), reverse=True)
    return out[:8]


def _f_or_none(x):
    try:
        if x is None:
            return None
        f = float(x)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _pe_val(pe_v: dict, scen: str, fallback: dict) -> float:
    key = {"bear": "low", "base": "base", "bull": "high"}.get(scen, "base")
    for src in (pe_v, fallback):
        for k in (key, scen):
            if isinstance(src, dict) and src.get(k) is not None:
                return float(src[k])
        if isinstance(src, dict) and src.get("base") is not None:
            return float(src["base"])
        if isinstance(src, (int, float)):
            return float(src)
    return 15.0


def _build_steps(units, env_by_scen, caps, minor_ratio) -> list[str]:
    steps = []
    for u in units:
        spec = u.get("_spec") or {}
        if spec.get("formula_note"):
            steps.append(f"[{u.get('name') or u.get('id')}] {spec['formula_note']}")
        for v in (u.get("variables") or [])[:6]:
            st = v.get("source_type") or "assumption"
            steps.append(f"  输入 {v.get('label')} = {v.get('low')}/{v.get('base')}/{v.get('high')} {v.get('unit','')}（来源类型 {st}）")
    for scen in SCENARIOS:
        f = (env_by_scen.get(scen) or {}).get("formula")
        if f:
            steps.append(f"[{'悲观' if scen=='bear' else '中性' if scen=='base' else '乐观'}情景] {f}")
    if caps:
        steps.append(f"主透镜三档市值：bearCap={caps['bearCap']} 亿、baseCap={caps['baseCap']} 亿、bullCap={caps['bullCap']} 亿")
    return [sanitize_public_text(s, 220) for s in steps]


# ---------------------------------------------------------------------------
# 5 条交叉透镜 + 包装成现有 ValuationRecipe
# ---------------------------------------------------------------------------

def build_cross_lenses(profile, raw_data: dict, forensics: dict, eval_out: dict, status: str):
    """计算 5 条标准交叉透镜（主透镜由 to_recipe 单独作为 primary_lens，lenses 放辅助 4~5 条）。"""
    from .recipes import LensResult
    from .anchors import compute_cycle_pb_anchors

    lenses = []
    kpis = {}
    # L2 资产/周期 PB
    try:
        a = compute_cycle_pb_anchors(raw_data or {})
    except Exception:  # noqa: BLE001
        a = {}
    if a and a.get("baseCap"):
        pb_c = {"bearCap": a["bearCap"], "baseCap": a["baseCap"], "bullCap": a["bullCap"]}
        lenses.append(LensResult(
            id="asset_pb", label="资产/周期PB交叉透镜", formula_id="cycle_pb",
            inputs={"pb_history": a.get("pb"), "equity": a.get("equity_parent")},
            steps=[f"PB {a['pb']['bear']}/{a['pb']['base']}/{a['pb']['bull']} × 归母净资产 {a['equity_parent']}亿 → "
                   f"{a['bearCap']}/{a['baseCap']}/{a['bullCap']}亿（周期位置 {a.get('cycle_position')}）"],
            caps=pb_c, status="reference_only" if a.get("loss_floor") else "info",
            kpis={"pb": a.get("pb"), "cycle_position": a.get("cycle_position")},
        ))

    # L3 含债 EV / 还债年数（诊断 KPI，不给硬 caps）
    if forensics and forensics.get("netIbDebt") is not None:
        kpis["true_pe_ib"] = forensics.get("trueDebtPeIb")
        kpis["true_pe_full_liab_ex_cl"] = forensics.get("truePeFullLiabExContractLiab")
        kpis["ib_repay_years"] = forensics.get("ibRepayYears")
        steps = [
            f"净有息债口径：有息债 {forensics.get('interestBearingDebt')} 亿 − 广义现金 {forensics.get('broadCash')} 亿 = 净有息债 {forensics.get('netIbDebt')} 亿",
            f"还债年数 = 净有息债 {forensics.get('netIbDebt')} ÷ 可持续利润 {forensics.get('sustainableProfit')} = {forensics.get('ibRepayYears')} 年",
        ]
        if forensics.get("truePeFullLiabExContractLiab") is not None:
            steps.append(f"全负债扣合同负债口径（不减现金，格力算式）：(市值 {forensics.get('mcap')}+总负债−合同负债)÷利润 = {forensics.get('truePeFullLiabExContractLiab')} 倍")
        lenses.append(LensResult(id="high_debt_ev", label="含债EV/真实PE/还债年数（诊断交叉）",
                                 formula_id="high_debt_ev", steps=steps, kpis={
                                     "true_pe_ib": forensics.get("trueDebtPeIb"),
                                     "repay_years": forensics.get("ibRepayYears"),
                                     "net_debt": forensics.get("netIbDebt"),
                                 }, status="info"))

    # L4 分红 ÷ 国债
    if profile is not None:
        d = _d_get(profile, "derived")
        div_t = _f_or_none(d.get("annual_dividend_total"))
        y10 = _f_or_none(d.get("yield_10y"))
        if div_t and div_t > 0 and y10 and y10 > 0:
            # 长期要求回报率与主类债模型一致采用 max(2.78%, 10Y) 下限，避免 1.56% 即期低利率放大出与主模型脱节的交叉值
            y_req = round(max(2.78, float(y10)), 2)
            r = cf.dividend_bond(div_t * 0.9, div_t * 1.05, y_req, stress_bp=100.0)
            low = r["outputs"]["market_cap_low_yi"]
            high = r["outputs"]["market_cap_high_yi"]
            mid = round(div_t / (y_req / 100.0), 2)
            _div_bond_label = "分红÷长期收益率类债交叉透镜" if y_req != y10 else "分红÷国债类债交叉透镜"
            lenses.append(LensResult(
                id="dividend_bond", label=_div_bond_label, formula_id="dividend_bond",
                inputs={"annual_dividend_total": div_t, "yield_10y": y10, "long_term_req_yield_pct": y_req},
                steps=[f"审慎分红代理 {round(div_t*0.9,1)}~{round(div_t*1.05,1)} 亿 ÷ 长期要求回报率 {y_req}%（即期10Y {y10}%）→ {low}~{high} 亿（中枢 {mid} 亿）",
                       f"+100bp 压力情景（system_stress 系统扩展，非作者原话）：{r['outputs']['stress_market_cap_low_yi']} 亿"],
                caps={"bearCap": low, "baseCap": mid, "bullCap": high}, status="reference_only",
                kpis={"yield_10y": y10, "stress_100bp_cap": r["outputs"]["stress_market_cap_low_yi"]},
            ))

    # L5 现价隐含反推
    if forensics and forensics.get("mcap"):
        mcap_now = forensics["mcap"]
        np_ttm = forensics.get("ttmNetProfit")
        steps = []
        kpis_im = {"mcap": mcap_now}
        if np_ttm and np_ttm > 0:
            r = cf.implied_pe(mcap_now, np_ttm)
            steps.extend(r["steps"])
            kpis_im["implied_pe_ttm"] = r["outputs"]["implied_pe"]
        # 固定合理 PE（取主透镜 base PE 或 15x）反推支撑现价所需利润
        pe_ref = None
        sd_pe = (eval_out.get("scenario_details", {}).get("base", {}) or {}).get("pe")
        pe_ref = sd_pe if sd_pe and sd_pe > 0 else 15.0
        req_profit = mcap_now / pe_ref
        steps.append(f"现价隐含检验：总市值 {mcap_now} 亿 ÷ 参考生态位PE {_fmt(pe_ref)} = 市场要求稳态归母净利 {_fmt(req_profit)} 亿元")
        kpis_im["required_profit_at_ref_pe"] = round(req_profit, 2)
        kpis_im["ref_pe"] = round(pe_ref, 2)
        if forensics.get("sustainableProfit") and forensics["sustainableProfit"] > 0:
            kpis_im["profit_gap_vs_required_pct"] = round((forensics["sustainableProfit"] / req_profit - 1.0) * 100.0, 1)
        lenses.append(LensResult(id="market_implied", label="现价反向隐含要求透镜",
                                 formula_id="implied_pe", steps=steps, kpis=kpis_im, status="info"))
    return lenses, kpis


def _d_get(obj, attr):
    v = getattr(obj, attr, {}) if obj is not None else {}
    return v if isinstance(v, dict) else {}


def compute_odds_profile(forensics: dict, caps: Optional[dict]) -> dict:
    """参考赔率指标（origin=system：系统量化指标，非原作者固定阈值）。"""
    price = (forensics or {}).get("price")
    floor_price = ((forensics or {}).get("downsideFloor") or {}).get("floorPrice")
    floor_pos = ((forensics or {}).get("downsideFloor") or {}).get("positive", False)
    out = {"origin": "system", "note": "参考赔率=上行空间÷距资产参考底下行风险（分母下限5%）；非原作者固定阈值"}
    if not price or price <= 0:
        return out
    if caps:
        lo_px = round(caps["bearCap"] / (forensics.get("shares") or 1), 2)
        mid_px = round(caps["baseCap"] / (forensics.get("shares") or 1), 2)
        hi_px = round(caps["bullCap"] / (forensics.get("shares") or 1), 2)
        up_base = round((mid_px / price - 1.0) * 100.0, 1)
        up_bull = round((hi_px / price - 1.0) * 100.0, 1)
        up_low = round((lo_px / price - 1.0) * 100.0, 1)
        out.update({"upsideBearPct": up_low, "upsideBasePct": up_base, "upsideBullPct": up_bull})
    if floor_pos and floor_price and floor_price > 0:
        dn_pct = max(0.0, (price - floor_price) / price * 100.0)
        out["downsideFloorPct"] = round(dn_pct, 1)
        if "upsideBasePct" in out:
            out["oddsRatio"] = round(out["upsideBasePct"] / max(dn_pct, 5.0), 2)
    else:
        out["downsideFloorPct"] = None
        out["oddsRatio"] = None
        out["note"] += "；资产参考底非正值时不计算下行赔率比"
    return out


def _real_revenue_for_unit(unit: dict, raw_data: dict) -> Optional[float]:
    """取该业务单元对应的真实营收基数（优先分部同项营收，其次合并营收），单位亿元。"""
    raw = raw_data if isinstance(raw_data, dict) else {}
    name = str(unit.get("name") or "")
    sd = raw.get("segment_detail") if isinstance(raw.get("segment_detail"), dict) else {}
    for h in (sd.get("segment_history") or [])[:2]:
        if not isinstance(h, dict):
            continue
        for it in (h.get("items") or []):
            if not isinstance(it, dict):
                continue
            iname = str(it.get("item") or "")
            rev = _f_or_none(it.get("revenue"))
            if rev is None or rev <= 0:
                continue
            if name and iname and (iname in name or name in iname or (len(iname) >= 3 and iname[:3] in name) or (len(name) >= 3 and name[:3] in iname)):
                return float(rev)
    fin = raw.get("finance") if isinstance(raw.get("finance"), dict) else {}
    ann = fin.get("annual") if isinstance(fin.get("annual"), list) else []
    if ann and isinstance(ann[0], dict):
        rv = _f_or_none(ann[0].get("revenue"))
        if rv and rv > 0:
            return float(rv)
    ttm = fin.get("ttm") if isinstance(fin.get("ttm"), dict) else {}
    rv = _f_or_none(ttm.get("revenue"))
    if rv and rv > 0:
        return float(rv)
    inc = fin.get("income") if isinstance(fin.get("income"), list) else []
    if inc and isinstance(inc[0], dict):
        rv = _f_or_none(inc[0].get("revenue"))
        if rv and rv > 0:
            return float(rv)
    return None


def check_dimension_conservation(model: dict, raw_data: Optional[dict] = None,
                                 forensics: Optional[dict] = None) -> list[dict]:
    """V4 量纲/量级守恒检查：量价单元隐含基准营收 vs 真实分部/合并营收偏离 >3x 返回错误清单。

    返回 [{"unit_id","unit_name","implied_revenue_yi","actual_revenue_yi","ratio","message"}, ...]
    """
    raw_data = raw_data if isinstance(raw_data, dict) else {}
    errors: list[dict] = []
    units = (model or {}).get("business_units") or []
    val_mode = str((model or {}).get("valuation_mode") or "")
    specs = []
    for u in units:
        if not isinstance(u, dict):
            continue
        if u.get("topology") == "T6" and not u.get("expression") and not u.get("variables"):
            continue
        try:
            spec = build_unit_expression(u, val_mode)
        except Exception:  # noqa: BLE001
            continue
        rev_expr = spec.get("revenue_expr") or u.get("revenue_expression")
        if not rev_expr:
            continue
        try:
            env = {}
            for v in (u.get("variables") or []):
                env[v["id"]] = scenario_env(v, "base")
            for g in ((model or {}).get("global_variables") or []):
                env[g["id"]] = scenario_env(g, "base")
            implied = eval_expr(str(rev_expr), env)
        except Exception:  # noqa: BLE001
            continue
        specs.append((u, spec, implied))
    for u, spec, implied in specs:
        actual = _real_revenue_for_unit(u, raw_data)
        if actual is None or actual <= 0:
            continue
        if implied is None or implied != implied or abs(implied) == float("inf"):
            errors.append({"unit_id": u.get("id"), "unit_name": u.get("name"), "implied_revenue_yi": None,
                           "actual_revenue_yi": round(float(actual), 2), "ratio": None,
                           "message": f"业务[{u.get('name')}]营收表达式无法求值"})
            continue
        if implied <= 0:
            errors.append({"unit_id": u.get("id"), "unit_name": u.get("name"),
                           "implied_revenue_yi": round(float(implied), 2),
                           "actual_revenue_yi": round(float(actual), 2), "ratio": 0.0,
                           "message": f"业务[{u.get('name')}]量价隐含营收 {round(float(implied),2)} 亿元非正"})
            continue
        ratio = float(implied) / float(actual)
        if ratio > 3.0 or ratio < (1.0 / 3.0):
            errors.append({
                "unit_id": u.get("id"), "unit_name": u.get("name"),
                "implied_revenue_yi": round(float(implied), 2),
                "actual_revenue_yi": round(float(actual), 2), "ratio": round(ratio, 2),
                "message": (f"业务[{u.get('name')}]量价隐含基准营收 {round(float(implied),2)} 亿元 与真实营收 "
                            f"{round(float(actual),2)} 亿元 偏离 {round(ratio,2)}x（超过 3x 守恒线），"
                            "请检查量价单位/换算系数/是否把投资额当产能或漏乘利用率"),
            })
    return errors


def to_recipe(eval_out: dict, audit: dict, forensics: dict, bp: dict, profile, raw_data: dict) -> Any:
    """包装为现有 ValuationRecipe 对象（供 apply_caps_to_data / Validator / API 零改动复用）。"""
    from .recipes import LensResult, ValuationRecipe
    from .validator import Validator  # noqa: F401

    caps = eval_out.get("caps")
    status = audit.get("status") or "insufficient_anchor"
    if not caps:
        status = "insufficient_anchor"
    elif status == "insufficient_anchor":
        # 不变量：信息不足不参与时不同时给 scenario_caps（避免占位覆盖 caps 与 Recipe 校验分裂）
        caps = None
    actionable = bool(audit.get("actionable_buy") and status == "reliable" and caps)
    buy_cap = None
    if caps and (actionable or status == "reference_only"):
        # 作者弹性折扣：reliable 给可执行买点，reference_only 也给参考买价（参考买入价）
        buy_cap = round(caps["bearCap"] * float(audit.get("safety_discount") or 0.7), 2)
    if caps:
        caps = dict(caps)
        caps["anchor_note"] = sanitize_public_text(
            f"主透镜（{bp.get('title') or '主营驱动算术树'}）：" + (eval_out["scenario_details"]["base"]["formula"] or ""), 180)
        if buy_cap is not None:
            caps["buyCap"] = buy_cap
        caps["actionable_buy"] = actionable

    steps = list(eval_out.get("steps") or [])[:12]
    if audit.get("notes"):
        steps += [sanitize_public_text(f"审计：{n}") for n in audit["notes"][:5]]

    units = eval_out.get("units") or []
    topology = units[0].get("topology") if units else "T5"
    topology_summary = (units[0].get("topology") if len(units) == 1 else "MULTI_" + "+".join(u.get("topology", "") for u in units[:3]))
    primary_lens = LensResult(
        id="driver_tree", label=f"主透镜：{bp.get('title') or '主营驱动算术树'}",
        formula_id=topology_summary,
        inputs={},
        steps=steps[:6], caps=caps, status=status,
        confidence=0.75 if status == "reliable" else (0.5 if status == "reference_only" else 0.2),
        gaps=audit.get("gaps", [])[:6],
    )
    cross_lenses, extra_kpis = build_cross_lenses(profile, raw_data or {}, forensics or {}, eval_out, status)

    # 在 driverTree.variables 中汇总展示（带单位与来源，供前端沙盘滑块渲染）
    flat_vars = []
    for u in units:
        for v in (u.get("variables") or []):
            flat_vars.append({
                "id": v["id"], "unitScope": u["id"], "unitName": u.get("name") or "",
                "varRole": v.get("var_role") or "",
                "label": v.get("label", v["id"]),
                "unit": v.get("unit", ""),
                "low": v.get("low"), "base": v.get("base"), "high": v.get("high"),
                "direction": v.get("direction", "higher_better"),
                "sourceType": v.get("source_type", "assumption"),
                "anchorBasis": v.get("anchor_basis") or "",
                "qId": v.get("q_id") or "",
                "quote": sanitize_public_text(v.get("source_quote") or "", 160),
            })

    driver_tree = {
        "title": bp.get("title") or "主营驱动算术树",
        "topology": topology_summary,
        "pricingPower": bp.get("pricing_power") or (units[0].get("pricing_power") if units else ""),
        "valuationMode": bp.get("valuation_mode") or "pe",
        "variables": flat_vars,
        "businessUnits": [
            {
                "id": u.get("id"), "name": u.get("name"), "role": u.get("role"),
                "topology": u.get("topology"), "pricingPower": u.get("pricing_power"),
                "profitBasis": u.get("_basis") or "pre_minority",
                "profitMode": u.get("profit_mode") or "",
                "profitExpr": (u.get("_spec") or {}).get("profit_expr"),
                "revenueExpr": (u.get("_spec") or {}).get("revenue_expr"),
                "mcapExpr": (u.get("_spec") or {}).get("mcap_expr"),
                "factorNote": (u.get("_spec") or {}).get("factor_note"),
                "formulaNote": (u.get("_spec") or {}).get("formula_note"),
                "pe": u.get("pe"),
            }
            for u in units
        ],
        "bridgeItems": bp.get("bridge_items") or [],
        "pe": bp.get("pe"),
        "minorityRatio": eval_out.get("minority_ratio_used", 0.0),
        "associateIncomeYi": float(bp.get("associate_income_yi") or 0.0),
        "sensitivity": eval_out.get("sensitivity") or [],
        "topSensitivity": eval_out.get("topSensitivity"),
        "whyNotVolumePrice": bp.get("why_not_volume_price") or "",
        "expressionSummary": (eval_out.get("scenario_details", {}).get("base", {}) or {}).get("formula", ""),
        "modelRationale": bp.get("model_rationale") or "",
        "analogCaseNote": bp.get("analog_case_note") or "",
        "fallbackGeneric": bool(bp.get("_fallback_generic")),
    }
    odds = compute_odds_profile(forensics or {}, caps)

    gaps = list(audit.get("gaps") or [])
    rec = ValuationRecipe(
        playbook_id=f"DRIVER_{topology_summary[:20]}",
        class_id="C0_general",
        status=status,
        mode="driver_tree",
        buy_discount=float(audit.get("safety_discount") or 0.7),
        scenario_caps=caps,
        formula_steps=steps,
        kpis={
            **(forensics or {}),
            **extra_kpis,
            "downsideFloor": (forensics or {}).get("downsideFloor"),
            "oddsProfile": odds,
            "safetyDiscount": float(audit.get("safety_discount") or 0.7),
            "sensitivity": eval_out.get("sensitivity") or [],
        },
        gaps=gaps[:16],
        primary_lens=primary_lens,
        lenses=cross_lenses,
        actionable_buy=actionable,
    )
    rec.driver_tree = driver_tree
    rec.downside_floor = (forensics or {}).get("downsideFloor")
    rec.odds_profile = odds
    rec.safety_discount = float(audit.get("safety_discount") or 0.7)
    rec.forensics = forensics or {}
    rec.red_team_trigger = bool(
        (odds.get("oddsRatio") is not None and (odds.get("oddsRatio") or 0) >= 2.0)
        or (forensics or {}).get("fatalRedFlagCount", 0) > 0
    )
    return rec


# 给 ValuationRecipe 附加字段在运行时挂载（同步也改 recipes.py 定义使 summary() 输出）
