# -*- coding: utf-8 -*-
"""V4 Stage 1：企业特征挖掘与开放式取证规划（LLM Call 1，medium）。

职责：阅读 Stage 0 全景原始数据档案 + 同构原案例思维卡，回答：
1) 这家公司真正靠什么赚钱（真实利润引擎 / 通道或噪音 / 参股权益或拖累）；
2) 最重要的经营矛盾与市场定价之谜；
3) 候选估值设计（主路径/兜底路径/交叉验证路径/真正可比公司）——只给方向，不给最终算术与初值；
4) 开放式取证清单（3~6 项：去查什么事实、期望量纲、怎么搜、为何需要）。

严格禁止在本阶段输出 business_units / 拓扑 / PE / 公式 / 三档初值；所有数字与公式留待 Stage 2 取证、
Stage 3 基于实证定制算术模型。LLM 校验失败时重试 2 次，仍失败走纯规则保底，不阻塞管线。
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Optional

logger = logging.getLogger(__name__)

INVESTIGATOR_SYSTEM = (
    "你是上市公司基本面侦查负责人。你只做‘读懂企业 + 规划去查什么事实’，"
    "不拍估值公式、不给目标价、不预设行业模板、不凭印象填数。"
    "只输出一个合法 JSON 对象，不要 Markdown 代码块标记，不要任何解释性前后缀。"
)

INVESTIGATOR_SPEC = """## 输出 JSON 结构（字段名严格按此；禁止出现 business_units/valuation_mode/expression/formula/pe 及三档初值）
{
  "company_name": "公司简称",
  "business_anatomy": {
    "real_profit_engines": ["真正贡献利润的业务/产品/服务（写具体名称与利润来源）"],
    "pass_through_or_noise": ["只走营收不赚钱的通道业务、贸易、非经常性损益、公允价值/处置/补助等噪音"],
    "equity_associates_or_drags": ["参股/联营合营权益、亏损新业务或出血点"]
  },
  "core_contradiction": "当前最核心的经营矛盾（一句话，必须引用底座中的具体事实/数字线索）",
  "market_pricing_riddle": "现价与市值隐含了什么盈利/资产假设？市场在赌什么？",
  "candidate_valuation_design": {
    "primary_approach": "主估值路径方向（只写方法名与逻辑，如：物理量价×单位利润 / 分部利润加总 / 普通股权益×PB / 类债分红折现 / 事件直接市值 / 资产底）",
    "fallback_approach": "主路径数据取不齐时的兜底方向",
    "cross_check_approach": "至少一个独立交叉验证方向（如隐含利润锚、历史PB分位、同业对标）",
    "true_comparable_peers": ["真正同商业模式的可比公司名（最多4个，可空）"]
  },
  "evidence_hunt_list": [
    {
      "q_id": "q1",
      "target_fact": "要核实的具体事实（含产品/分部/期间，不要泛泛而谈）",
      "expected_unit_hint": "期望的单位/量纲（如 万吨、万辆、元/吨、亿元、%、万P）",
      "search_query": "可直接用于联网检索的具体查询词",
      "why_needed": "该事实会如何改变估值模型或三档区间",
      "priority": "critical | normal（影响主模型/资产质量的关键项写 critical；一般辅助核实写 normal）"
    }
  ]
}
要求：
- evidence_hunt_list 必须 3~6 项，优先查底座没有、但对盈利/资产/权益归属影响最大的事实；
- 只能基于下方材料里出现的线索提问，不得编造业务或数字；
- 所有字段用中文；q_id 只能用字母数字下划线；不要输出 URL、股票代码列表或投资建议；
- 若档案出现需求/供给失衡、产能或供给受限、客户集中、价格战/产品降价、技术替代、政策变化等线索，
  必须在 core_contradiction / market_pricing_riddle / evidence_hunt_list 中主动追问并查证，不得只看历史报表利润引擎；
- evidence_hunt_list 每项只问一个可核验的数值事实：物理销量/产量、单位售价、单位成本/完全成本、收入/利润、
  毛利率/占比、权益/负债等必须拆成独立条目，禁止把多个不同量纲问题合并成一条（如“销量、均价、收入及结构”）；
  物理销量与单位完全成本等关键项必须分别标 priority=critical；
- 表述力求精炼、信息密度高（总 JSON 建议 1500~2200 字），不要把底座原句整段照抄进每个数组。"""

_FORBIDDEN_KEYS = {
    "business_units", "valuation_mode", "bridge_items", "expression",
    "formula", "custom_expression", "pe", "low", "base", "high",
}
_REQUIRED_TOP = ("business_anatomy", "core_contradiction", "market_pricing_riddle",
                 "candidate_valuation_design", "evidence_hunt_list")
_APPROACH_KEYS = ("primary_approach", "fallback_approach", "cross_check_approach")
_Q_REQUIRED = ("q_id", "target_fact", "expected_unit_hint", "search_query", "why_needed")


def _as_str(x, max_len: int = 400) -> str:
    if x is None:
        return ""
    return re.sub(r"\s+", " ", str(x)).strip()[:max_len]


def _as_str_list(x, max_items: int = 6, max_len: int = 160) -> list[str]:
    if isinstance(x, str):
        x = [x]
    if not isinstance(x, list):
        return []
    out = []
    for it in x:
        s = _as_str(it, max_len)
        if s and s not in out:
            out.append(s)
        if len(out) >= max_items:
            break
    return out


def _find_forbidden(obj, path="") -> list[str]:
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k).strip()
            p = f"{path}.{ks}" if path else ks
            if ks.lower() in _FORBIDDEN_KEYS:
                hits.append(p)
            hits.extend(_find_forbidden(v, p))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:12]):
            hits.extend(_find_forbidden(v, f"{path}[{i}]"))
    return hits


def validate_investigation_plan(obj: dict) -> tuple[dict, list[str]]:
    """校验并归一化 InvestigationPlan。返回 (plan, errors)；errors 为空才表示通过。"""
    errors: list[str] = []
    if not isinstance(obj, dict):
        return {}, ["响应不是 JSON 对象"]
    forb = _find_forbidden(obj)
    if forb:
        errors.append(f"本阶段禁止输出最终算术/初值字段: {', '.join(forb[:6])}")
    for k in _REQUIRED_TOP:
        if k not in obj:
            errors.append(f"缺少顶层字段 {k}")

    anatomy_in = obj.get("business_anatomy") if isinstance(obj.get("business_anatomy"), dict) else {}
    anatomy = {
        "real_profit_engines": _as_str_list(anatomy_in.get("real_profit_engines"), max_items=6),
        "pass_through_or_noise": _as_str_list(anatomy_in.get("pass_through_or_noise"), max_items=6),
        "equity_associates_or_drags": _as_str_list(anatomy_in.get("equity_associates_or_drags"), max_items=6),
    }
    if not anatomy["real_profit_engines"]:
        errors.append("business_anatomy.real_profit_engines 不能为空")

    core = _as_str(obj.get("core_contradiction"), 360)
    riddle = _as_str(obj.get("market_pricing_riddle"), 360)
    if not core:
        errors.append("core_contradiction 不能为空")
    if not riddle:
        errors.append("market_pricing_riddle 不能为空")

    design_in = obj.get("candidate_valuation_design") if isinstance(obj.get("candidate_valuation_design"), dict) else {}
    design = {}
    for k in _APPROACH_KEYS:
        v = _as_str(design_in.get(k), 220)
        if not v:
            errors.append(f"candidate_valuation_design.{k} 不能为空")
        design[k] = v
    design["true_comparable_peers"] = _as_str_list(design_in.get("true_comparable_peers"), max_items=4, max_len=40)

    hunt_raw = obj.get("evidence_hunt_list")
    hunt: list[dict] = []
    seen_q = set()
    if not isinstance(hunt_raw, list):
        errors.append("evidence_hunt_list 必须是数组")
        hunt_raw = []
    for i, it in enumerate(hunt_raw[:6]):
        if not isinstance(it, dict):
            errors.append(f"evidence_hunt_list[{i}] 不是对象")
            continue
        rec = {}
        for k in _Q_REQUIRED:
            rec[k] = _as_str(it.get(k), 240)
        _pri = _as_str(it.get("priority"), 20).lower()
        rec["priority"] = _pri if _pri in ("critical", "normal") else "critical"
        qid = rec["q_id"]
        if not qid or not re.match(r"^[A-Za-z][A-Za-z0-9_]{0,30}$", qid):
            errors.append(f"evidence_hunt_list[{i}].q_id 必须为字母开头的字母数字下划线")
        elif qid in seen_q:
            errors.append(f"evidence_hunt_list[{i}].q_id 重复: {qid}")
        seen_q.add(qid)
        for k in _Q_REQUIRED:
            if not rec[k]:
                errors.append(f"evidence_hunt_list[{i}].{k} 不能为空")
        hunt.append(rec)
    if len(hunt_raw) < 3 or len(hunt) < 3:
        errors.append(f"evidence_hunt_list 至少 3 项（当前 {len(hunt)}）")
    if len(hunt_raw) > 6:
        errors.append(f"evidence_hunt_list 最多 6 项（当前 {len(hunt_raw)}）")

    plan = {
        "company_name": _as_str(obj.get("company_name"), 40),
        "business_anatomy": anatomy,
        "core_contradiction": core,
        "market_pricing_riddle": riddle,
        "candidate_valuation_design": design,
        "evidence_hunt_list": hunt,
    }
    return plan, errors


def build_investigation_prompt(dossier_text: str, case_mind_cards: str = "",
                                errors: Optional[list[str]] = None,
                                raw_data: Optional[dict] = None) -> str:
    nm = ""
    code = ""
    if isinstance(raw_data, dict):
        nm = str(raw_data.get("name") or "")
        code = str(raw_data.get("code") or "")
    head = f"公司：{nm}（{code}）\n" if (nm or code) else ""
    parts = [
        head + "以下是该公司的全景原始数据档案（唯一事实底稿）：",
        "===== 全景原始数据档案 BEGIN =====",
        str(dossier_text or "")[:5200],
        "===== 全景原始数据档案 END =====",
    ]
    if case_mind_cards:
        parts.append(str(case_mind_cards)[:1700])
    parts.append(INVESTIGATOR_SPEC)
    if errors:
        parts.append("## 上次输出校验未通过，请逐条修正后只输出完整 JSON：\n" + "\n".join(f"- {e}" for e in errors[:8]))
    return "\n\n".join(parts)


def fallback_investigation_plan(dossier_text: str = "", raw_data: Optional[dict] = None,
                                forensics: Optional[dict] = None) -> dict:
    """纯规则保底：从档案/底座抽基本信息，给出通用取证清单，不再调用 LLM、不丢管线。"""
    raw = raw_data if isinstance(raw_data, dict) else {}
    fx = forensics if isinstance(forensics, dict) else {}
    name = str(raw.get("name") or "").strip()
    if not name:
        m = re.search(r"公司[：:]\s*([^\s（(，,]+)", str(dossier_text or ""))
        name = m.group(1) if m else "本公司"
    prof = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
    main_biz = str(prof.get("main_business") or prof.get("business") or "").strip()[:80]
    engine_txt = main_biz or "公司披露的主营业务与核心产品/服务（需在取证明细中核实收入与利润贡献）"
    snippet = re.sub(r"\s+", " ", str(dossier_text or "")).strip()[:120]
    core = "需先核清真实利润引擎与报表归母利润之间的差异（业务结构、非经常性损益、参股权益与负债口径）"
    if snippet:
        core = f"基于底座事实：{snippet}"
    plan = {
        "company_name": name[:40],
        "business_anatomy": {
            "real_profit_engines": [engine_txt],
            "pass_through_or_noise": [],
            "equity_associates_or_drags": [],
        },
        "core_contradiction": core[:360],
        "market_pricing_riddle": (
            f"现价总市值 {fx.get('mcap') if fx.get('mcap') is not None else raw.get('quote', {}).get('market_cap', '未知')} 亿元，"
            "需核实市场隐含的盈利/资产要求与公司真实经营能力是否匹配"
        )[:360],
        "candidate_valuation_design": {
            "primary_approach": "先核实核心业务量价/利润与利润纯度，再按实证结果选择利润倍数、资产权益或分部加总路径",
            "fallback_approach": "若关键经营数据或利润不可验证，退回普通股净资产/资产参考底并降级状态",
            "cross_check_approach": "用现价隐含利润锚、历史PB分位与真正同商业模式同业做交叉校验",
            "true_comparable_peers": [],
        },
        "evidence_hunt_list": [
            {"q_id": "q1", "target_fact": "核心业务最新销量/产量/产能/订单或用户数等经营数量（分产品/分部）",
             "expected_unit_hint": "与业务匹配的物理量单位", "search_query": f"{name} 最新 经营数据 销量 产量 产能",
             "why_needed": "决定量价模型的基准运行率与三档区间", "priority": "critical"},
            {"q_id": "q2", "target_fact": "核心业务最新单位售价与单位成本/毛利率（分产品/分部）",
             "expected_unit_hint": "元/吨、元/件或百分比等", "search_query": f"{name} 最新 销售均价 单位成本 毛利率",
             "why_needed": "决定单位利润与利润对价格/成本的敏感度", "priority": "critical"},
            {"q_id": "q3", "target_fact": "利润表中的参股联营收益、非经常性损益、其他权益工具与扣合同负债负债口径",
             "expected_unit_hint": "亿元、%", "search_query": f"{name} 年报 联营合营 非经常性损益 其他权益工具 负债率",
             "why_needed": "用于利润纯度三拆、普通股权益与清偿能力判断", "priority": "normal"},
        ],
    }
    plan, _errs = validate_investigation_plan(plan)
    return plan


def investigate_company(dossier_text: str, case_mind_cards: str, llm,
                        cfg=None, raw_data: Optional[dict] = None,
                        forensics: Optional[dict] = None,
                        max_retries: int = 2) -> tuple[dict, dict]:
    """Stage 1 主入口：LLM 侦查规划 + 校验重试 + 规则保底。

    config 仅用于记录/超时策略（不读取任何私有地址）；llm 需提供 chat_json(system, user, ...)。
    返回 (plan, meta{llm_calls, elapsed_s, fallback, errors})。
    """
    t0 = time.time()
    meta = {"llm_calls": 0, "elapsed_s": 0.0, "fallback": False, "errors": []}
    last_errors: list[str] = []
    for attempt in range(max(1, int(max_retries) + 1)):
        if llm is None:
            break
        prompt = build_investigation_prompt(
            dossier_text, case_mind_cards,
            errors=(last_errors if attempt > 0 else None), raw_data=raw_data)
        try:
            meta["llm_calls"] += 1
            obj = llm.chat_json(
                INVESTIGATOR_SYSTEM, prompt,
                temperature=0.1, reasoning_effort="low", max_tokens=1800,
            )
        except Exception as e:  # noqa: BLE001
            last_errors = [f"LLM 调用/解析失败: {type(e).__name__}: {str(e)[:160]}"]
            meta["errors"] = last_errors
            logger.warning(f"[v4_investigator] 第 {attempt + 1} 次调用失败: {type(e).__name__}")
            continue
        plan, errs = validate_investigation_plan(obj)
        if not errs:
            meta["elapsed_s"] = round(time.time() - t0, 1)
            logger.info(f"[v4_investigator] 侦查规划通过（调用 {meta['llm_calls']} 次，{meta['elapsed_s']}s）："
                        f"引擎={plan['business_anatomy']['real_profit_engines'][:2]} 取证={len(plan['evidence_hunt_list'])}项")
            return plan, meta
        last_errors = errs
        meta["errors"] = errs
        logger.warning(f"[v4_investigator] 第 {attempt + 1} 次规划校验失败: {errs[:3]}")

    plan = fallback_investigation_plan(dossier_text, raw_data, forensics)
    meta["fallback"] = True
    meta["elapsed_s"] = round(time.time() - t0, 1)
    logger.info(f"[v4_investigator] 使用规则保底侦查规划（{meta['elapsed_s']}s，LLM调用 {meta['llm_calls']} 次）")
    return plan, meta


def plan_brief(plan: dict, max_chars: int = 1200) -> str:
    """把 InvestigationPlan 压成可注入 Stage 2/3/5 prompt 的中文摘要。"""
    if not isinstance(plan, dict):
        return ""
    an = plan.get("business_anatomy") or {}
    des = plan.get("candidate_valuation_design") or {}
    lines = [
        f"公司：{plan.get('company_name') or ''}",
        "真实利润引擎：" + "；".join(an.get("real_profit_engines") or []),
        "通道/噪音：" + ("；".join(an.get("pass_through_or_noise") or []) or "无明显通道/噪音线索"),
        "参股/出血：" + ("；".join(an.get("equity_associates_or_drags") or []) or "无明显参股/新业务线索"),
        f"核心矛盾：{plan.get('core_contradiction') or ''}",
        f"定价之谜：{plan.get('market_pricing_riddle') or ''}",
        f"主路径方向：{des.get('primary_approach') or ''}；兜底：{des.get('fallback_approach') or ''}；交叉：{des.get('cross_check_approach') or ''}",
        "可取证的真正同业：" + ("、".join(des.get("true_comparable_peers") or []) or "未指定"),
    ]
    for it in (plan.get("evidence_hunt_list") or [])[:6]:
        lines.append(
            f"- [{it.get('q_id')}] {it.get('target_fact')}（期望单位：{it.get('expected_unit_hint')}；"
            f"查询：{it.get('search_query')}；为何：{it.get('why_needed')}）"
        )
    return "\n".join(lines)[:max_chars]
