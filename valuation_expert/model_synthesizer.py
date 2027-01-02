# -*- coding: utf-8 -*-
"""V4 Stage 3：基于已核验实证的定制算术模型合成（LLM Call 2，medium）。

输入：Stage 0 全景摘要 + Stage 1 InvestigationPlan + Stage 2 VerifiedEvidencePack + 同构案例思维卡。
输出：BespokeValuationModel（兼容现有 formula_engine 求值），支持：
- 任意合法 AST 自定义 expression（+ - * / min max，禁止属性/幂/条件）；
- 多业务单元（量价、分部利润、普通股权益×PB、类债分红折现、事件直接市值、T6 资产底）；
- bridge_items（参股权益/总部费用/新业务亏损/剥离低毛利通道等桥式调整）；
- 每个变量带 anchor_basis（fact_base | verified_evidence:<q_id> | assumption）与 source_quote；
- model_rationale / analog_case_note。

纪律：不调用 deconstructor.apply_topology_skeleton，不使用任何行业关键词模板；
若求值报错或量纲守恒偏差超过 3 倍，带精确错误信息重试一次；连续失败只回退极简通用兜底
（合并常态归母利润×基础倍数或资产底，标 reference_only / insufficient_anchor）。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional

from . import formula_engine as fe
from .verified_evidence import evidence_brief

logger = logging.getLogger(__name__)

MODEL_SYSTEM = (
    "你是估值建模负责人。你只根据已核验的证据与底座事实，为公司量身定制一套可复算的算术估值模型；"
    "不套用行业关键词模板，不编造数字，不把未经原句核验的数字写成可靠事实。"
    "只输出一个合法 JSON 对象，不要 Markdown 代码块标记，不要任何解释性前后缀。"
)

MODEL_SPEC = """## 输出 JSON 结构（兼容估值算术树引擎）
{
  "title": "一句话估值思路（必须体现公司真实利润引擎/核心矛盾）",
  "pricing_power": "monopoly_brand | differentiated_leader | toll_spread_processor | oem_contract_mfg | commodity_cyclical | scarce_frontier",
  "valuation_mode": "pe | sotp_pe | direct_mcap | dividend_bond",
  "model_rationale": "为什么这样建模/为什么相信这个锚（引用底座与已核验证据）",
  "analog_case_note": "参考了哪张同构案例思维卡的什么方法，本案差异是什么",
  "pe": {"low": 10, "base": 12, "high": 15},
  "business_units": [
    {
      "id": "u1",
      "name": "具体业务/产品/权益单元名",
      "role": "core_cashcow | growth_engine | loss_drag | pass_through_trade | associate_equity",
      "pricing_power": "同上取值之一",
      "topology": "T1 | T2 | T3 | T4 | T5 | T6 | BRIDGE",
      "profit_mode": "可选：pb_equity | dividend_bond | event_mcap | 或留空",
      "profit_basis": "parent | pre_minority（可选；拆分自底座归母净利/核心经营归母利润/扣非归母/联营合营收益的单元必须写 parent，严禁二次扣少数股东）",
      "variables": [
        {
          "id": "vol", "var_role": "qty | price | cost | margin | profit | revenue | equity | pb | backlog | years | unit_profit | other",
          "label": "变量中文名", "unit": "万吨/元/吨/亿元/%/倍等",
          "low": 0, "base": 0, "high": 0,
          "direction": "higher_better | lower_better",
          "source_type": "fact_base | exchange_filing | company_ir | industry_data | competitor_proxy | unverified_plan | assumption",
          "anchor_basis": "fact_base | verified_evidence:<q_id> | assumption",
          "source_quote": "来源原句/底座字段说明"
        }
      ],
      "expression": "可选：自由 AST 表达式（只能用 + - * / min max、数字与上面 variables 的 id）",
      "revenue_expression": "可选：与 expression 配套的营收表达式（用于量纲守恒审计）",
      "output_is_mcap": false,
      "pe": {"low": 10, "base": 12, "high": 15}
    }
  ],
  "bridge_items": [
    {"id": "b1", "label": "调整项（如总部费用/参股权益/剥离业务）", "unit": "亿元",
     "low": 0, "base": 0, "high": 0, "sign": -1, "direction": "lower_better",
     "anchor_basis": "fact_base | verified_evidence:<q_id> | assumption", "source_quote": "..."}
  ]
}
建模规则：
1) 优先使用 Stage 2 已核验证据（anchor_basis 写 verified_evidence:q_id，变量数值取该 q_id 核验值或以其为锚）；
   底座财报/forensics 直接可取的数字（如 TTM 归母净利、年报营收、普通股净资产、有息负债、分红等）必须写 fact_base
   并注明字段/报告期，不得因做了保守区间调整就一律标 assumption；只有底座没有、凭主观判断或外推填入的才写 assumption；
2) expression 若输出归母利润（亿元）设 output_is_mcap=false；若输出目标市值（亿元）设 true；
   若直接用“归母利润×PE”：优先把 PE 放在 business_units[].pe / 顶层 pe（不要既给 pe 字段又把 PE 写成变量）；
   若自定义 expression 引用 PE 倍数变量，其三档必须与 unit.pe / 顶层 pe 一致；
3) 普通股权益×PB：profit_mode 写 pb_equity，变量含 ordinary_equity（role=equity，亿元，必须为扣除其他权益工具/永续债后的普通股归母净资产）
   与 pb（role=pb，倍），或给 unit.pe 作为 PB 三档；
4) 类债分红：profit_mode 写 dividend_bond，变量含分红额（亿元）与利率/要求回报率（%）；事件直接市值写 profit_mode=event_mcap；
5) 参股权益/亏损新业务/剥离低毛利通道用独立业务单元或 bridge_items 显式拆桥，不要把通道收入当利润；
   business_units 只放真正参与主估值的单元：不要把“交叉校验/辅助校验”单元放进 business_units（会重复计值），
   交叉验证逻辑写进 model_rationale；若主模型为 pb_equity，business_units 只保留普通股权益×PB 单元；
6) 量价模型必须保证 量×价 的隐含营收与真实分部/合并营收在 3 倍以内；注意单位换算（亿元、万元、万吨、元/吨等）；
   量价单元必须同时提供 revenue_expression（营收=量×价的表达式），供量纲守恒检查与 Stage4 拦截；
7) 物理单位经济模型优先（V4.1 反转优先级）：
   当 Stage 2 或定期报告三表已原句核验出当前物理产销量/运行率与当前单位完全成本（或单位利润）时，必须优先采用 T1 物理单位经济模型：
   已核验当前销量运行率（月度数据按 12/月份数年化或取年报销量）×（跨周期历史实现均衡单价 − 已核验当前单位成本）× 单重/换算系数 × 审慎周期PE；
   如为总利润口径则按实测少数股东损益占比扣减；跨周期历史实现均衡单价 = 底座近 4~5 年该业务年度收入中位数 ÷（年化销量 × 单头重量），
   必须用底座已有年度分部收入与销量/单重反推并标 fact_base（source_quote 写清计算式与报告期）；不得直接拿当前周期底部现货价作低档/基准；
   售价三档围绕历史实现均衡价设置（低档约均衡价下浮 10~15%、高档上浮 10~15%），不得把低档价格设成等于当前单位成本造成保守情景利润归零；
   单头重量/折算系数属于单位换算参数，可标 assumption/fact_base 但不得替代真实价格与成本锚；
   只有当物理销量或单位成本未核验（not_found）时，才回退到近 4~5 年完整周期历史归母净利低/中/高分位（T5）；
   回退 T5 时若当期 TTM<=0，状态上限由审计锁为 reference_only；仅当连续亏损且历史无正盈利参考、或盈利确实无法验证时才用普通股权益PB/资产底（T6）；
   凡由底座 TTM 归母净利/核心经营归母利润/扣非归母/联营合营投资收益拆出的单元，unit.profit_basis 必须写 "parent"；
8) 若现价隐含利润远高于当前可持续利润且缺少已核验的产能/订单/供给/客户证据，必须在 model_rationale/gaps 说明其“靠猜”性质，
   不得把未核验增量写进 base；不得输出 URL、股票代码清单、行业硬编码判断或投资建议。"""

_TOP_VAL_MODES = {"pe", "sotp_pe", "direct_mcap", "dividend_bond"}
_VALID_DIRECTIONS = {"higher_better", "lower_better"}


def _as_str(x, max_len: int = 400) -> str:
    if x is None:
        return ""
    return re.sub(r"\s+", " ", str(x)).strip()[:max_len]


def _f(v) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except Exception:  # noqa: BLE001
        return None


def _norm_anchor_basis(v: dict) -> str:
    ab = _as_str(v.get("anchor_basis"), 80)
    qid = _as_str(v.get("q_id"), 40)
    if ab in ("fact", "base", "fact_base"):
        return "fact_base"
    if ab.startswith("verified_evidence:"):
        return ab
    if ab in ("q_id+quote_verified", "quote_verified"):
        return f"verified_evidence:{qid}" if qid else "assumption"
    if qid and ab in ("", "q"):
        return f"verified_evidence:{qid}"
    if ab in ("", "assumption", "industry_data", "competitor_proxy", "unverified_plan"):
        return "assumption" if ab in ("", "assumption") else ab
    # 其它写法（如 q1 或 evidence:q1）归一为 verified_evidence:qid
    m = re.search(r"(q\d+)", ab)
    if m and ("verified" in ab or "evidence" in ab or ab.startswith("q")):
        return f"verified_evidence:{m.group(1)}"
    return ab


def _validate_variables(uid: str, raw_vars: Any, unit_errors: list[str]) -> list[dict]:
    out: list[dict] = []
    seen = set()
    if raw_vars is None:
        raw_vars = []
    if not isinstance(raw_vars, list):
        unit_errors.append(f"业务[{uid}] variables 必须是数组")
        return out
    for i, v in enumerate(raw_vars):
        if not isinstance(v, dict):
            unit_errors.append(f"业务[{uid}] variables[{i}] 不是对象")
            continue
        vid = _as_str(v.get("id"), 32)
        if not fe._VAR_ID_RE.match(vid):
            unit_errors.append(f"业务[{uid}] variables[{i}].id 非法: {vid!r}")
            continue
        if vid in seen:
            unit_errors.append(f"业务[{uid}] 变量 id 重复: {vid}")
            continue
        seen.add(vid)
        low, base, high = _f(v.get("low")), _f(v.get("base")), _f(v.get("high"))
        if base is None:
            unit_errors.append(f"业务[{uid}].{vid} 缺少 base 数值")
            continue
        if low is None:
            low = base
        if high is None:
            high = base
        direction = _as_str(v.get("direction"), 20) or "higher_better"
        if direction not in _VALID_DIRECTIONS:
            unit_errors.append(f"业务[{uid}].{vid} direction 非法: {direction}")
            direction = "higher_better"
        nv = dict(v)
        nv.update({
            "id": vid,
            "label": _as_str(v.get("label"), 60) or vid,
            "unit": _as_str(v.get("unit"), 24),
            "low": low, "base": base, "high": high,
            "direction": direction,
            "var_role": _as_str(v.get("var_role"), 24),
            "source_type": _as_str(v.get("source_type"), 24) or "assumption",
            "anchor_basis": _norm_anchor_basis(v),
            "q_id": _as_str(v.get("q_id"), 40),
            "source_quote": _as_str(v.get("source_quote"), 240),
        })
        out.append(nv)
    return out


def _validate_bridge_items(raw_bridge: Any, errors: list[str]) -> list[dict]:
    out = []
    if raw_bridge is None:
        return out
    if not isinstance(raw_bridge, list):
        errors.append("bridge_items 必须是数组")
        return out
    for i, b in enumerate(raw_bridge):
        if not isinstance(b, dict):
            errors.append(f"bridge_items[{i}] 不是对象")
            continue
        bid = _as_str(b.get("id"), 32) or f"bridge{i + 1}"
        base = _f(b.get("base"))
        if base is None:
            base = _f(b.get("value"))
        if base is None:
            errors.append(f"bridge_items[{i}] 缺少 base 数值")
            continue
        low = _f(b.get("low"))
        high = _f(b.get("high"))
        nb = dict(b)
        nb.update({
            "id": bid,
            "label": _as_str(b.get("label"), 60) or bid,
            "unit": _as_str(b.get("unit"), 24) or "亿元",
            "low": low if low is not None else base,
            "base": base,
            "high": high if high is not None else base,
            "sign": b.get("sign") if b.get("sign") is not None else -1,
            "direction": _as_str(b.get("direction"), 20) or "higher_better",
            "anchor_basis": _norm_anchor_basis(b),
            "source_quote": _as_str(b.get("source_quote"), 240),
        })
        out.append(nb)
    return out


def validate_bespoke_model(obj: dict, raw_data: Optional[dict] = None,
                           forensics: Optional[dict] = None) -> tuple[dict, list[str]]:
    """校验并归一化 BespokeValuationModel。返回 (model, errors)。"""
    errors: list[str] = []
    if not isinstance(obj, dict):
        return {}, ["响应不是 JSON 对象"]
    pp = _as_str(obj.get("pricing_power"), 40)
    if pp and pp not in fe.VALID_PRICING_POWER:
        errors.append(f"pricing_power 非法: {pp}")
    if not pp:
        pp = "differentiated_leader"

    val_mode = _as_str(obj.get("valuation_mode"), 24) or "pe"
    if val_mode == "custom":
        val_mode = "sotp_pe"
    if val_mode not in _TOP_VAL_MODES:
        errors.append(f"valuation_mode 非法: {val_mode}")
        val_mode = "pe"

    raw_units = obj.get("business_units")
    if not isinstance(raw_units, list) or not raw_units:
        errors.append("business_units 必须为非空数组")
        raw_units = []
    units: list[dict] = []
    seen_uid = set()
    for i, u in enumerate(raw_units):
        if not isinstance(u, dict):
            errors.append(f"business_units[{i}] 不是对象")
            continue
        uid = _as_str(u.get("id"), 32) or f"u{i + 1}"
        if uid in seen_uid:
            errors.append(f"business_units 单元 id 重复: {uid}")
            continue
        seen_uid.add(uid)
        topo = _as_str(u.get("topology"), 16).upper() or "T5"
        if topo not in fe.VALID_TOPOLOGIES:
            errors.append(f"业务[{uid}] topology 非法: {topo}")
            topo = "T5"
        role = _as_str(u.get("role"), 28) or "core_cashcow"
        if role not in fe.VALID_ROLES:
            errors.append(f"业务[{uid}] role 非法: {role}")
            role = "core_cashcow"
        upp = _as_str(u.get("pricing_power"), 40) or pp
        if upp not in fe.VALID_PRICING_POWER:
            errors.append(f"业务[{uid}] pricing_power 非法: {upp}")
            upp = pp
        uerr: list[str] = []
        variables = _validate_variables(uid, u.get("variables"), uerr)
        errors.extend(uerr)
        if topo != "T6" and not variables:
            errors.append(f"业务[{uid}] 非 T6 单元必须提供 variables")
        expr = _as_str(u.get("expression"), 500)
        if expr:
            try:
                fe.validate_expr_syntax(expr, {v["id"] for v in variables})
            except Exception as e:  # noqa: BLE001
                errors.append(f"业务[{uid}] expression 语法错误: {str(e)[:160]}")
        nu = dict(u)
        nu.update({
            "id": uid,
            "name": _as_str(u.get("name"), 60) or uid,
            "role": role,
            "pricing_power": upp,
            "topology": topo,
            "variables": variables,
            "expression": expr,
            "revenue_expression": _as_str(u.get("revenue_expression"), 500),
            "output_is_mcap": bool(u.get("output_is_mcap")),
            "profit_mode": _as_str(u.get("profit_mode"), 28),
        })
        if expr:
            nu["custom_expression_verified"] = True
        if isinstance(u.get("pe"), dict):
            nu["pe"] = dict(u["pe"])
        # V4.1：源自底座归母利润/核心经营归母利润/联营合营收益的单元自动标 parent，避免二次扣少数股东
        if not nu.get("profit_basis"):
            try:
                if fe._resolve_profit_basis(nu, {}) == "parent":
                    nu["profit_basis"] = "parent"
            except Exception:
                pass
        units.append(nu)

    if not units:
        errors.append("business_units 无有效单元")
    # pb_equity 必须单独作为主锚：并列利润/桥单元会被公式引擎重复加总，交叉校验应写入 model_rationale
    _pb_units = [u for u in units if u.get("profit_mode") == "pb_equity"]
    if _pb_units and len(units) > 1:
        errors.append("pb_equity 主模型不应在 business_units 并列其他利润/桥/校验单元（会重复计值）；"
                      "请只保留普通股权益×PB单元，归母净利/分红交叉校验写入 model_rationale")
    _aux_names = ("交叉校验", "辅助校验", "交叉验证", "校验单元", "交叉检验")
    for u in units:
        if len(units) > 1 and any(w in str(u.get("name") or "") for w in _aux_names):
            errors.append(f"业务[{u.get('name')}] 名称像交叉校验单元；business_units 只放参与主估值的单元，"
                          "辅助验证写入 model_rationale 或交叉透镜")
    bridges = _validate_bridge_items(obj.get("bridge_items"), errors)

    pe_obj = obj.get("pe")
    if not isinstance(pe_obj, dict):
        pe_obj = {}
    else:
        pe_obj = {k: _f(v) for k, v in pe_obj.items() if _f(v) is not None}

    # 调用引擎 build_unit_expression 预检：提前捕获缺变量/缺PB/单位不匹配等错误
    for u in units:
        if u.get("topology") == "T6" and not u.get("variables"):
            continue
        try:
            fe.build_unit_expression(u, val_mode)
        except Exception as e:  # noqa: BLE001
            errors.append(f"业务[{u['id']}] 无法构建算术表达式: {str(e)[:160]}")

    model = {
        "title": _as_str(obj.get("title"), 120) or "定制估值模型",
        "pricing_power": pp,
        "valuation_mode": val_mode,
        "business_units": units,
        "bridge_items": bridges,
        "pe": pe_obj,
        "model_rationale": _as_str(obj.get("model_rationale"), 400),
        "analog_case_note": _as_str(obj.get("analog_case_note"), 300),
        "_fallback_generic": False,
    }
    for k in ("_forced_status", "_skeleton_note"):
        if obj.get(k):
            model[k] = obj[k]
    return model, errors


def build_model_prompt(dossier_text: str, plan: dict, evidence_pack: dict,
                       case_mind_cards: str = "", raw_data: Optional[dict] = None,
                       errors: Optional[list[str]] = None) -> str:
    from .feature_investigator import plan_brief
    nm = str((raw_data or {}).get("name") or "")
    code = str((raw_data or {}).get("code") or "")
    parts = [
        (f"公司：{nm}（{code}）\n" if (nm or code) else "") + "以下是全景原始数据档案（唯一事实底稿）：",
        "===== 全景档案 BEGIN =====",
        str(dossier_text or "")[:4600],
        "===== 全景档案 END =====",
        "===== Stage1 侦查规划 =====",
        plan_brief(plan, 1300),
        "===== Stage2 已核验取证包 =====",
        evidence_brief(evidence_pack, 1700),
    ]
    if case_mind_cards:
        parts.append(str(case_mind_cards)[:1400])
    parts.append(MODEL_SPEC)
    if errors:
        parts.append("## 上次模型校验/求值/量纲守恒未通过，请逐条修正后只输出完整 JSON：\n"
                     + "\n".join(f"- {e}" for e in errors[:10]))
    return "\n\n".join(parts)


def fallback_generic_model(raw_data: Optional[dict] = None,
                           forensics: Optional[dict] = None) -> dict:
    """Stage 3 连续失败时的极简通用兜底（绝不调用行业骨架/行业关键词）。"""
    fx = forensics if isinstance(forensics, dict) else {}
    np_base = _f(fx.get("sustainableProfit")) or _f(fx.get("normalProfitRef")) or _f(fx.get("ttmNetProfit"))
    if np_base is not None and np_base > 0:
        low = round(np_base * 0.85, 4)
        hi = round(np_base * 1.15, 4)
        model = {
            "title": "合并常态归母利润×基础倍数（通用兜底）",
            "pricing_power": "differentiated_leader",
            "valuation_mode": "pe",
            "model_rationale": "Stage3 连续未产出可复算模型：仅按合并可持续/常态归母利润×基础倍数保守兜底，不采用任何行业模板",
            "analog_case_note": "",
            "pe": {"low": 10.0, "base": 12.0, "high": 15.0},
            "business_units": [{
                "id": "u1", "name": "合并归母利润", "role": "core_cashcow",
                "pricing_power": "differentiated_leader", "topology": "T5",
                "variables": [{
                    "id": "np_core", "var_role": "profit", "label": "合并常态归母利润",
                    "unit": "亿元", "low": low, "base": round(np_base, 4), "high": hi,
                    "direction": "higher_better", "source_type": "fact_base",
                    "anchor_basis": "fact_base",
                    "source_quote": "底座 forensics sustainableProfit/normalProfitRef 保守取值",
                }],
                "expression": "", "output_is_mcap": False,
                "pe": {"low": 10.0, "base": 12.0, "high": 15.0},
            }],
            "bridge_items": [],
            "_fallback_generic": True,
            "_forced_status": "reference_only",
        }
        return model
    model = {
        "title": "资产参考底（通用兜底）",
        "pricing_power": "commodity_cyclical",
        "valuation_mode": "pe",
        "model_rationale": "Stage3 连续未产出可复算模型且无正可持续利润：退回资产参考底，不给利润倍数硬拍",
        "analog_case_note": "",
        "pe": {"low": 8.0, "base": 10.0, "high": 12.0},
        "business_units": [{
            "id": "u1", "name": "资产参考底", "role": "core_cashcow",
            "pricing_power": "commodity_cyclical", "topology": "T6",
            "variables": [], "expression": "", "output_is_mcap": False,
        }],
        "bridge_items": [],
        "_fallback_generic": True,
        "_forced_status": "insufficient_anchor",
    }
    return model


def _v41_pack_entries(pack: dict) -> list[dict]:
    if not isinstance(pack, dict):
        return []
    if isinstance(pack.get("by_qid"), dict):
        return [x for x in pack["by_qid"].values() if isinstance(x, dict)]
    return [x for x in (pack.get("entries") or []) if isinstance(x, dict)]


def _f_local(x):
    try:
        if x is None or isinstance(x, bool):
            return None
        f = float(x)
        return f if (f == f and abs(f) != float("inf")) else None
    except Exception:
        return None


def _v41_pack_verified_volume_cost(pack: dict) -> tuple[list[str], list[str]]:
    """识别可支撑强制 T1 物理单位经济模型的“真实物理销量 + 单位成本/完全成本”证据对。

    防误判纪律：
    - 销量必须是本公司物理产销量/出栏/交付（排除全国/全社会用电量与单价单位）；
    - 单位成本必须是完全成本/单位成本/度电成本/养殖成本，且原句 verbatim_quote 里数字紧邻“成本”二字
      （防止 target_fact 写成本、原句却是“销售均价 8.93元/公斤”的串台假成本）；
    - 同一个 q_id 不得同时充当销量与成本。
    """
    vol_qids, cost_qids = [], []
    for e in _v41_pack_entries(pack):
        if e.get("quote_verified") is not True or e.get("numeric_value") is None:
            continue
        if e.get("source_type") in ("unverified_text", "not_found"):
            continue
        qid = str(e.get("q_id") or "")
        if not qid:
            continue
        tf = str(e.get("target_fact") or "")
        fs = str(e.get("fact_summary") or "")
        vq = str(e.get("verbatim_quote") or "")
        txt = f"{tf} {fs} {vq}"
        unit = str(e.get("unit") or "")
        unit_is_price = ("/" in unit) or unit in ("元", "万元", "亿元", "%", "倍")
        macro_only = any(w in vq for w in ("全国全社会", "全社会用电量", "全国全口径", "全社会用电")) and not any(
            w in vq[:40] for w in ("本公司", "公司实现", "公司完成", "本集团"))
        is_vol = (not unit_is_price) and (not macro_only) and (
            any(w in tf for w in ("销量", "销售量", "产量", "生产量", "出栏", "出货量", "上网电量", "发电量"))
            or any(u in unit for u in ("万头", "万吨", "万辆", "万台", "万片", "万套", "万条", "万千瓦时", "亿千瓦时", "GWh", "MWh", "TEU"))
        )
        if is_vol:
            vol_qids.append(qid)

        has_unit_cost_word = any(w in txt for w in (
            "完全成本", "单位成本", "单位利润", "度电成本", "度电完全成本", "度电净利", "养殖成本",
            "每公斤成本", "单头成本", "吨成本", "单位燃料成本", "单位营业成本"))
        has_price_word_only = any(w in txt for w in ("电价", "上网电价", "销售均价", "售价", "单价", "煤价", "收购价")) and not has_unit_cost_word
        _vq_has_cost_near_num = bool(re.search(r"成本[^。；\n]{0,12}\d+(?:\.\d+)?\s*(?:元|万)", vq)) or bool(
            re.search(r"\d+(?:\.\d+)?\s*(?:元/公斤|元/吨|元/kg|元/头)[^。；]{0,10}成本", vq))
        is_cost = has_unit_cost_word and not has_price_word_only and _vq_has_cost_near_num
        if is_cost:
            cost_qids.append(qid)

    vol_qids = list(dict.fromkeys(vol_qids))
    cost_qids = [q for q in dict.fromkeys(cost_qids) if q not in vol_qids]
    return vol_qids, cost_qids


def _v41_var_verified_in_pack(v: dict, pack: dict) -> bool:
    """变量是否引用了证据包中已原句核验的条目（兼容 verified_evidence:q1、q1、q_id 字段等写法）。"""
    ev_by = pack.get("by_qid") if isinstance(pack, dict) and isinstance(pack.get("by_qid"), dict) else {}
    ab = str(v.get("anchor_basis") or "").strip()
    qid_cands: list[str] = []
    if ab.startswith("verified_evidence:"):
        part = ab.split(":", 1)[1].strip()
        m_q = re.search(r"(q\d+)", part, flags=re.I)
        qid_cands.append(m_q.group(1) if m_q else part)
    if v.get("q_id"):
        qid_cands.append(str(v.get("q_id")).strip())
    for m in re.finditer(r"\bq(\d+)\b", ab, flags=re.I):
        if ab and ("evidence" in ab.lower() or len(ab.strip()) <= 14):
            qid_cands.append("q" + m.group(1))
    for qid in dict.fromkeys(q for q in qid_cands if q):
        ev = ev_by.get(qid)
        if isinstance(ev, dict) and ev.get("quote_verified") is True and ev.get("source_type") not in ("unverified_text", "not_found"):
            return ev.get("numeric_value") is not None or bool(ev.get("fact_summary"))
    if v.get("quote_verified") is True:
        return True
    vq_txt = str(v.get("source_quote") or "")
    v_base = _f_local(v.get("base"))
    if vq_txt and v_base is not None:
        for ev in ev_by.values():
            if not isinstance(ev, dict) or ev.get("quote_verified") is not True:
                continue
            ev_q = str(ev.get("verbatim_quote") or "")
            ev_v = _f_local(ev.get("numeric_value"))
            if (ev_v is not None and abs(ev_v - v_base) <= max(1e-4, abs(ev_v) * 0.01)
                    and len(vq_txt[:25].strip()) >= 6 and vq_txt[:25].strip() in ev_q):
                return True
    return False


def _v41_model_uses_verified_t1(model: dict, pack: dict) -> bool:
    for u in (model.get("business_units") or []):
        if not isinstance(u, dict) or str(u.get("topology") or "").upper() != "T1":
            continue
        qv = cv = None
        for v in (u.get("variables") or []):
            if not isinstance(v, dict):
                continue
            role = str(v.get("var_role") or "").lower()
            lbl = str(v.get("label") or "") + str(v.get("id") or "")
            unit = str(v.get("unit") or "")
            if qv is None and (role in ("qty", "volume", "capacity")
                               or any(w in lbl for w in ("销量", "出栏", "产量", "产能", "出货", "交付量"))
                               or any(k in unit for k in ("万头", "万吨", "万只", "万辆", "万台"))):
                qv = v
            if cv is None and (role in ("cost", "unit_cost", "full_cost")
                               or any(w in lbl for w in ("完全成本", "单位成本", "单位利润", "养殖成本", "吨成本", "度电成本"))
                               or ("成本" in lbl and "元/" in unit)):
                cv = v
        if qv is not None and cv is not None and _v41_var_verified_in_pack(qv, pack) and _v41_var_verified_in_pack(cv, pack):
            return True
    return False


def synthesize_bespoke_model(dossier_text: str, plan: dict, evidence_pack: dict,
                             case_mind_cards: str, llm,
                             raw_data: Optional[dict] = None,
                             forensics: Optional[dict] = None,
                             max_attempts: int = 2) -> tuple[dict, dict]:
    """Stage 3 主入口。返回 (model, meta{llm_calls,elapsed_s,fallback,errors,dimension_errors})。"""
    t0 = time.time()
    meta = {"llm_calls": 0, "elapsed_s": 0.0, "fallback": False,
            "errors": [], "dimension_errors": [], "dimension_fixed": False}
    last_errors: list[str] = []
    for attempt in range(max(1, int(max_attempts))):
        if llm is None:
            break
        prompt = build_model_prompt(dossier_text, plan, evidence_pack, case_mind_cards,
                                    raw_data=raw_data, errors=(last_errors if attempt > 0 else None))
        try:
            meta["llm_calls"] += 1
            obj = llm.chat_json(
                MODEL_SYSTEM, prompt,
                temperature=0.1, reasoning_effort="medium", max_tokens=4200,
            )
        except Exception as e:  # noqa: BLE001
            last_errors = [f"LLM 调用/解析失败: {type(e).__name__}: {str(e)[:180]}"]
            meta["errors"] = last_errors
            logger.warning(f"[v4_model] 第 {attempt + 1} 次调用失败: {type(e).__name__}")
            continue
        model, errs = validate_bespoke_model(obj, raw_data=raw_data, forensics=forensics)
        if errs:
            last_errors = errs
            meta["errors"] = errs
            logger.warning(f"[v4_model] 第 {attempt + 1} 次模型校验失败: {errs[:3]}")
            continue
        # V4.1：Stage2 已原句核验物理销量与单位成本时，强制采用 T1 物理单位经济模型，不得退回历史利润 T5
        _vol_q, _cost_q = _v41_pack_verified_volume_cost(evidence_pack or {})
        if _vol_q and _cost_q and not _v41_model_uses_verified_t1(model, evidence_pack or {}):
            last_errors = [
                f"已原句核验当前物理销量（q_id={','.join(_vol_q[:2])}）与当前单位成本/单位利润（q_id={','.join(_cost_q[:2])}），"
                "按规则7必须优先采用 T1 物理单位经济模型（销量运行率 ×（跨周期历史均衡单价 − 已核验单位成本）× 换算系数 × 审慎周期PE），"
                "不得回退为历史年度/TTM 利润 T5；请在 unit.topology=T1 中设置 qty、price、cost 变量并用 anchor_basis=verified_evidence:<q_id> 引用已核验证据"
            ]
            meta["errors"] = last_errors
            logger.warning(f"[v4_model] 第 {attempt + 1} 次未采用已核验物理单位成本模型: {last_errors[0][:120]}")
            continue
        # 量纲/量级守恒预检（超过 3x 打回自修）
        dim_errs = fe.check_dimension_conservation(model, raw_data or {}, forensics or {})
        if dim_errs:
            msgs = [d.get("message") or str(d) for d in dim_errs]
            meta["dimension_errors"] = dim_errs
            if attempt < max(1, int(max_attempts)) - 1:
                last_errors = ["量纲守恒未通过: " + m for m in msgs]
                meta["errors"] = last_errors
                logger.warning(f"[v4_model] 量纲守恒打回自修: {msgs[:2]}")
                continue
            # 最后一轮仍偏离：保留模型交给 Stage4 降级拦截（不伪装通过）
            meta["dimension_fixed"] = False
        # 尝试求值以捕获表达式/单位换算运行时错误
        try:
            _audit_tmp = {"status": "reference_only", "actionable_buy": False,
                          "safety_discount": 0.7, "gaps": [], "notes": []}
            fe.evaluate_blueprint(model, raw_data=raw_data or {}, forensics=forensics or {}, audit=_audit_tmp)
        except Exception as e:  # noqa: BLE001
            last_errors = [f"公式求值失败: {type(e).__name__}: {str(e)[:180]}"]
            meta["errors"] = last_errors
            logger.warning(f"[v4_model] 第 {attempt + 1} 次求值失败: {last_errors[0]}")
            continue
        meta["elapsed_s"] = round(time.time() - t0, 1)
        logger.info(f"[v4_model] 定制模型通过（调用 {meta['llm_calls']} 次，{meta['elapsed_s']}s）："
                    f"mode={model.get('valuation_mode')} units={[(u['name'], u['topology'], u.get('profit_mode')) for u in model['business_units']]}")
        return model, meta

    model = fallback_generic_model(raw_data, forensics)
    meta["fallback"] = True
    meta["elapsed_s"] = round(time.time() - t0, 1)
    meta["errors"] = last_errors
    logger.warning(f"[v4_model] 连续失败，使用极简通用兜底（{meta['elapsed_s']}s，调用 {meta['llm_calls']} 次）")
    return model, meta


def model_brief(model: dict, max_chars: int = 1500) -> str:
    """把 BespokeValuationModel 概要与算式注入主文 writer prompt。"""
    if not isinstance(model, dict):
        return ""
    lines = [
        f"模型标题：{model.get('title') or ''}（{model.get('valuation_mode') or 'pe'}）",
        f"建模理由：{model.get('model_rationale') or ''}",
        f"案例参照说明：{model.get('analog_case_note') or ''}",
    ]
    for u in (model.get("business_units") or [])[:6]:
        vtxt = "；".join(
            f"{v.get('label')}={v.get('low')}/{v.get('base')}/{v.get('high')}{v.get('unit') or ''}"
            f"（{v.get('anchor_basis') or v.get('source_type') or ''}）"
            for v in (u.get("variables") or [])[:8]
        )
        extra = f" expression={u.get('expression')}" if u.get("expression") else ""
        extra += f" profit_mode={u.get('profit_mode')}" if u.get("profit_mode") else ""
        lines.append(f"- 单元[{u.get('name')}] role={u.get('role')} topology={u.get('topology')} pe={u.get('pe')}：{vtxt}{extra}")
    for b in (model.get("bridge_items") or [])[:6]:
        lines.append(f"- 桥调整[{b.get('label') or b.get('id')}] {b.get('low')}/{b.get('base')}/{b.get('high')}{b.get('unit') or '亿元'} sign={b.get('sign')}（{b.get('anchor_basis')}）")
    return "\n".join(lines)[:max_chars]
