# -*- coding: utf-8 -*-
"""LLM 方法论路由（定性）：由 LLM 根据「行业 + 同花顺看点 + 数据底座 + 规则引擎候选」判定估值方法论分类。

2026-12-28 阶段2：规则关键词只能识别显性行业；像“拓维信息 = 华为生态（鲲鹏/昇腾AI/鸿蒙）+ 智能计算产品、
微利但赛道成长”这类必须结合看点/主营/财务底座做定性 —— 应走 C7 终局反推（寒武纪式、靠猜），
而不是被“利润锚失效”踢去 PB 清算锚。

LLM 结论仍要通过硬性 sanity 护栏（C8 须银行；C2 须负债率>60% 且有息≥35% 且非金融；
C3 须行业+产能扩张证据；C1 须周期行业词或毛利率历史极值）；不符或 LLM 调用失败 → 返回 None，调用方回退规则引擎结果。
"""
from __future__ import annotations

import json
import logging

from . import method_routing as mr

logger = logging.getLogger(__name__)

VALID_CLASSES = (
    "C0_general", "C1_cycle_price", "C2_high_debt", "C3_capacity_driven",
    "C4_dividend_stable", "C5_event_catalyst", "C6_sotp_mixed",
    "C7_growth_endgame", "C8_bank",
)

_CLASS_GUIDE = """分类枚举（company_class）：
- C1_cycle_price 周期价格型：航运/海运/养殖/生猪/有色/煤炭/石油/钢铁/化工/化纤/造纸/玻璃/水泥/港口等价格周期行业，或毛利率处历史高位且业务为价格/成本驱动（消费品牌不算）。
- C2_high_debt 高负债型：非金融、资产负债率>60%，且以有息负债为主（有息负债/总负债≥35%）。
- C3_capacity_driven 产能驱动型：电池/锂电/光伏/元件/PCB/储能/算力（算力规模 P 数×单 P 利润）等，且处于产能扩张期（在建工程/资本开支显著扩张）。注意：若单一高增长主业（如算力/产能）是利润增长主引擎，优先 C3 而非 C6；C6 仅用于真正多主业平台。
- C4_dividend_stable 分红稳定型：股息率>3% 且多年利润稳定（成熟现金牛；消费品牌单期利润小幅波动仍可算）。
- C5_event_catalyst 事件/新品驱动型：重组/借壳/重大订单/新品等事件线索明确。
- C6_sotp_mixed 平台混合型：≥3 个显著分部（各>10% 收入）且分部毛利率差>15pp，且没有单一高增长产能主业。
- C7_growth_endgame 成长/终局型：高增长成长（净利增速>30% 且 PE>40），或“赛道明确、产业地位清晰但利润尚未释放”的终局反推型（寒武纪式，靠猜）。
- C8_bank 银行金融类：银行。
- C0_general 通用型 / 利润锚失效：无明确分类；或微利/亏损/极端PE 且无赛道成长性（衰退/壳型）→ 走资产/清算锚（PB 折扣）。

特别判断（terminal_growth）：
- 若公司“利润锚失效（微利/亏损/PE 极高）”但**看点/主营显示处于高景气赛道、有明确产业地位或成长驱动**（如华为昇腾/鸿蒙生态、智能计算、AI 算力等），
  应选 C7_growth_endgame 且 terminal_growth=true —— 走寒武纪式终局反推（概率/靠猜），**不得按 PB 清算价估值**。
- 若利润已为正、但 PE 极高（>80）、净利高增长（>50%）且属于国家战略稀缺赛道（AI 芯片/先进制程/算力/创新药，看点或主营明确），
  也可视为寒武纪式终局反推：选 C7_growth_endgame 且 terminal_growth=true（结果仅 reference_only、靠猜，情景法允许 50–80× 赛道 PE）。
- 若只是衰退/壳型微利（无赛道、收入萎缩、主业无成长），选 C0_general（资产锚）。"""

_ROUTER_SYSTEM = (
    "你是 A 股估值方法论路由员。根据用户给出的公司资料（行业、同花顺看点、主营、财务底座、规则引擎建议），"
    "判断这家公司应走哪套估值方法论。只输出一个 JSON 对象，不要任何解释文字，字段："
    '{"company_class": "枚举值之一", "terminal_growth": false, "secondary_classes": [], "rationale": "≤120字，点名行业/看点/财务事实"}'
)


def _industry_text(raw_data: dict) -> str:
    profile = raw_data.get("profile") or {}
    hl = raw_data.get("highlight") or {}
    parts = [str(profile.get("industry") or "")]
    for k in ("industry_l3", "concept_top"):
        for v in (hl.get(k) or []):
            if v:
                parts.append(str(v))
    for v in (profile.get("sectors") or []):
        if v:
            parts.append(str(v))
    return " ".join(parts)


def _guard(choice: str, raw: dict, terminal: bool) -> tuple[bool, str]:
    """硬性护栏：与客观数据冲突的 LLM 分类直接否决（返回 False）。"""
    text = _industry_text(raw)
    quote = raw.get("quote") or {}
    fin = raw.get("finance") or {}
    balance = [b for b in (fin.get("balance") or []) if isinstance(b, dict)]
    b0 = balance[0] if balance else {}
    debt = b0.get("debt_ratio")
    is_fin = any(k in text for k in ("银行", "保险", "证券", "信托", "期货", "多元金融"))
    if choice == "C8_bank":
        return ("银行" in text), "C8 需银行行业"
    if choice == "C2_high_debt":
        if is_fin:
            return False, "金融类不走 C2"
        if not isinstance(debt, (int, float)) or debt <= 60:
            return False, f"负债率 {debt} ≤60%"
        tl = b0.get("total_liabilities")
        ib = sum((b0.get(k) or 0) for k in ("short_loan", "long_loan", "bond_payable", "lease_liab", "current_liab_1y"))
        if isinstance(tl, (int, float)) and tl > 0 and ib / tl < 0.35:
            return False, f"有息负债占比 {ib / tl:.0%} <35%（经营负债为主，不走含债PE）"
        return True, ""
    if choice == "C3_capacity_driven":
        cap_kw = ("电池", "锂电", "光伏", "元件", "电子化学", "储能", "PCB", "算力", "IT服务")
        if not any(k in text for k in cap_kw):
            return False, "行业非产能驱动"
        ok, _ev = mr.capex_expansion_evidence(raw)
        return ok, "无产能扩张证据（在建工程/资本开支未显著扩张）"
    if choice == "C1_cycle_price":
        cyc_kw = ("航运", "海运", "养殖", "生猪", "饲养", "有色金属", "煤炭开采", "石油开采",
                  "钢铁", "化工", "化纤", "造纸", "玻璃", "水泥", "航运港口")
        if any(k in text for k in cyc_kw):
            return True, ""
        inc = [i for i in (fin.get("income") or []) if isinstance(i, dict)]
        gms = [i.get("gross_margin") for i in inc if isinstance(i.get("gross_margin"), (int, float))]
        consumer = any(k in text for k in ("白酒", "食品", "饮料", "调味", "乳品", "啤酒", "保健", "化妆品", "超级品牌"))
        if len(gms) >= 4 and not consumer and max(gms) - min(gms) >= 5.0 and gms[0] >= max(gms) * 0.98:
            return True, ""
        return False, "非周期行业且毛利率非历史极值"
    return True, ""


def _fmt(v):
    if isinstance(v, (int, float)):
        return f"{v:.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
    return "缺失"


def _build_user_prompt(raw: dict, rule_cls: dict, pa: dict) -> str:
    profile = raw.get("profile") or {}
    hl = raw.get("highlight") or {}
    quote = raw.get("quote") or {}
    fin = raw.get("finance") or {}
    ttm = fin.get("ttm") or {}
    inc = [i for i in (fin.get("income") or []) if isinstance(i, dict)]
    inc0 = inc[0] if inc else {}
    balance = [b for b in (fin.get("balance") or []) if isinstance(b, dict)]
    b0 = balance[0] if balance else {}
    segs = [s for s in (raw.get("segments") or []) if isinstance(s, dict)]
    seg_txt = "；".join(f"{s.get('item')} 收入{s.get('revenue')}亿 占比{s.get('revenue_pct')}% 毛利率{s.get('gross_margin')}%"
                       for s in segs[:4]) or "缺失"
    lines = [
        f"公司：{raw.get('name', '')}（{raw.get('code', '')}）",
        f"行业：{profile.get('industry', '缺失')}；板块：{'/'.join(profile.get('sectors') or [])}",
        f"同花顺看点：{hl.get('describe', '缺失')}",
        f"主营：{hl.get('base_business', '缺失')}；公司性质：{hl.get('business_nature', '')}",
        f"申万三级行业：{'/'.join(hl.get('industry_l3') or []) or '缺失'}；最相关概念：{'/'.join(hl.get('concept_top') or []) or '缺失'}",
        f"行情：价 {quote.get('price')} 元 市值 {quote.get('market_cap')} 亿 PE(TTM) {quote.get('pe_ttm')} PB {quote.get('pb')}",
        f"TTM：营收 {_fmt(ttm.get('revenue'))} 亿 归母净利 {_fmt(ttm.get('net_profit'))} 亿 EPS {ttm.get('eps')} OCF {ttm.get('ocf')} 亿",
        f"最新累计({inc0.get('period')})：营收 {inc0.get('revenue')} 亿（同比 {inc0.get('revenue_yoy')}%）归母 {inc0.get('net_profit')} 亿（同比 {inc0.get('net_profit_yoy')}%）扣非 {inc0.get('deduct_profit')} 亿 毛利率 {inc0.get('gross_margin')}%",
        f"资产负债表：资产负债率 {b0.get('debt_ratio')}% 归母净资产 {b0.get('parent_equity')} 亿",
        f"主营构成：{seg_txt}",
        f"规则引擎建议：{rule_cls.get('company_class')}（{rule_cls.get('evidence', '')[:80]}）；利润锚失效={pa.get('broken')} {('；'.join(pa.get('reasons') or []))[:80]}",
        "",
        _CLASS_GUIDE,
        "",
        "请独立判断（可以不同意规则引擎建议），只输出 JSON。",
    ]
    return "\n".join(lines)


def route_by_llm(llm, raw_data: dict, rule_cls: dict | None = None) -> dict | None:
    """LLM 定性路由。返回 classification dict（与 method_routing.classify 同结构 + terminal_growth/routing_source），
    失败或被护栏否决返回 None（调用方回退规则结果）。"""
    try:
        rule_cls = rule_cls or mr.classify(raw_data)
        pa = mr.profit_anchor_status(raw_data)
        user = _build_user_prompt(raw_data, rule_cls, pa)
        out = llm.chat_json(_ROUTER_SYSTEM, user)
        if not isinstance(out, dict):
            return None
        choice = str(out.get("company_class") or "").strip()
        if choice not in VALID_CLASSES:
            logger.info(f"LLM 路由返回非法分类: {choice!r}")
            return None
        terminal = bool(out.get("terminal_growth"))
        rationale = str(out.get("rationale") or "").strip()[:160]
        ok, why = _guard(choice, raw_data, terminal)
        if not ok:
            logger.info(f"LLM 路由被护栏否决({choice}): {why}")
            return None
        if pa.get("broken"):
            if choice in ("C2_high_debt", "C6_sotp_mixed"):
                logger.info(f"LLM 路由被护栏否决({choice}): 利润锚失效")
                return None
            if choice == "C7_growth_endgame":
                terminal = True  # 利润锚失效仍选 C7 → 只能是终局反推（寒武纪式）
        if terminal and choice != "C7_growth_endgame":
            choice = "C7_growth_endgame"

        m = mr._load_methodology()  # noqa: SLF001
        cls_def = (m.get("classes") or {}).get(choice) or {}
        rules = list(cls_def.get("rules") or [])
        if pa.get("broken") and not terminal:
            rules = list((m.get("profit_anchor_broken") or {}).get("rules") or []) + rules
        if terminal:
            rules = list((m.get("terminal_growth") or {}).get("rules") or []) + rules
        sec = [str(s) for s in (out.get("secondary_classes") or []) if str(s) in VALID_CLASSES and str(s) != choice][:2]
        return {
            "company_class": choice,
            "class_name": ("终局反推型（赛道成长微利）" if terminal else cls_def.get("name", choice)),
            "evidence": f"LLM定性：{rationale}" if rationale else "LLM定性",
            "secondary_classes": sec,
            "all_evidence": [],
            "rules": rules,
            "few_shot_case": cls_def.get("few_shot_case", ""),
            "meta_rules": m.get("meta_rules", []),
            "profit_anchor_broken": bool(pa.get("broken")),
            "profit_anchor_reasons": list(pa.get("reasons") or []),
            "capital_intensive": bool(rule_cls.get("capital_intensive")),
            "terminal_growth": terminal,
            "routing_source": "llm",
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"LLM 路由调用失败，回退规则分类: {type(e).__name__}: {e}")
        return None
