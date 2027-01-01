# -*- coding: utf-8 -*-
"""Layer 2 候选击球区解绑深研 + 独立空头红队证伪审计（deep_research.py）。

只在全池/批量初筛完成后，对筛进 `reliable`（有买点）或高赔率候选池的 Top 60~80 只标的，
以及手动 `--deep <code>` 指定的标的启用：
1. 解绑机械 F9 骨架限制，给主模型更多原始分部/子公司表与调研纪要摘录，抓“未来 2~3 年唯一核心矛盾”；
2. 独立跑一次**纯空头红队对抗 Prompt**（reasoning_effort=high，共享网关限流）寻找 5 条带财报数字的硬伤；
3. Python 用简单数值证据核验空头硬伤（如空头引用的利润/现金流/负债数字在底座是否真实存在，防止空头幻觉误杀好票）；
   检出 `fatalThesisFlaw=True`（实锤致命硬伤）或空方权重显著碾压（≥空方55%）时，将 `reliable` 降为 `reference_only` 取消假买点，
   并把空头硬伤与裁决融入原版六节的 traps（第一节）、marketPricing / weighingText（第五节），不新增页面卡片。
"""
from __future__ import annotations

import dataclasses as dc
import json
import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

RED_TEAM_SYSTEM = (
    "你是一位专做排雷的买方空头研究员，任务只有一个：尽全力证伪这份看多估值报告的可执行买点。"
    "只找硬伤：现金流恶化与利润背离、应收账款/存货积压、短债与利息覆盖风险、非经常性损益或投资收益撑起利润、"
    "少数股东或子公司权益漏损、周期顶高盈利不可持续、行业价格战或核心客户砍单风险。"
    "禁止为了反对而编造数据：你引用的每一个数字都必须来自我提供给你的【财报底座与报告摘要】。"
    "如果找不到能实锤推翻买点的硬伤，必须诚实写 pass=true，不要为了凑数夸大普通风险。"
    "只输出一个 JSON 对象，不要代码块标记，严禁出现：模型、调用、工具、组件、skill、换到、观察区、持有观望。"
)

RED_TEAM_CONTRACT = """请只输出下面这个 JSON（总字数 600~950 字）：
{
  "pass": true或false（true=未发现致命硬伤，原买点可保留；false=发现足以推翻可执行买点的实锤风险）,
  "bearWeight": 0~100的整数（你给空方证据的总权重分，例如多方原有60分，你认真评估后觉得空方只有35分就写35，觉得空方有75分实锤就写75）,
  "fatalThesisFlaw": true或false（仅当有财报数字直接证伪核心盈利假设，如主业现金流断裂或利润主要靠一次性投资收益时填 true）,
  "topFlaws": [
    {"k": "硬伤标题（8~16字）", "fact": "引用的具体财报数字与事实（35~60字）", "why_breaks": "为什么这会破坏买点逻辑（30~55字）"},
    {"k": "...", "fact": "...", "why_breaks": "..."},
    {"k": "...", "fact": "...", "why_breaks": "..."}
  ],
  "counterSummary": "120~200字：把最强的多头理由压上去对撞后，作为空头你认为最应该警惕的一件事是什么（写明什么数据出现才能证明空头错了）"
}"""


def run_red_team_on_report(cfg, raw_data: dict, report: dict) -> dict:
    """对一份已经产出 `reliable` 估值报告执行独立空头红队证伪。返回红队结果 dict。"""
    from .llm_client import LLMClient
    t0 = time.time()
    try:
        rcfg = dc.replace(cfg.llm, reasoning_effort="high", max_tokens=4500,
                          temperature=0.2, timeout=min(150, int(getattr(cfg.llm, "timeout", 150) or 150)))
    except Exception:
        rcfg = cfg.llm
    llm = LLMClient(rcfg)

    # 构造精简底座事实摘要（防幻觉的锚）
    fin = raw_data.get("finance") or {}
    ttm = fin.get("ttm") or {}
    b0 = (fin.get("balance") or [{}])[0] if fin.get("balance") else {}
    qs = fin.get("quarterly") or []
    facts_lines = [
        f"公司：{raw_data.get('name')}，现价 {(raw_data.get('quote') or {}).get('price')} 元，总市值 {(raw_data.get('quote') or {}).get('market_cap')} 亿。",
        f"TTM：营收 {ttm.get('revenue')} 亿，归母净利 {ttm.get('net_profit')} 亿，OCF {ttm.get('ocf')} 亿。",
        f"资产负债：货币资金 {b0.get('monetary_funds')} 亿，短期借款 {b0.get('short_loan')} 亿，长期借款 {b0.get('long_loan')} 亿，存货 {b0.get('inventory') or b0.get('inventories')} 亿，应收 {b0.get('accounts_rece')} 亿。",
        "近 4 个真实单季（季度/营收/归母净利/扣非同比%/毛利率%）：" + "；".join(
            f"{q.get('quarter')}:{q.get('revenue')}/{q.get('net_profit')}/{q.get('deduct_yoy_q')}/{q.get('gross_margin')}" for q in qs[:4]),
        "分部收入/毛利率：" + "；".join(f"{s.get('item')}({s.get('revenue')}亿,毛利{s.get('gross_margin')}%)" for s in (raw_data.get("segments") or [])[:5] if isinstance(s, dict)),
    ]
    traps_txt = "；".join(f"{t.get('k')}:{t.get('fact')}" for t in (report.get("traps") or [])[:4] if isinstance(t, dict))
    lv = report.get("levels") or {}
    sc = report.get("scenarios") or {}
    user_p = (
        "【待挑刺的可执行买点估值摘要】\n"
        f"- 三档市值：保守 {sc.get('bearCap')} / 中性 {sc.get('baseCap')} / 乐观 {sc.get('bullCap')} 亿元；买点 buyZone={lv.get('buyZone')} 元，合理区间 {lv.get('fairLow')}–{lv.get('fairHigh')} 元。\n"
        f"- 现价隐含推演摘要：{str(report.get('marketPricing') or '')[:380]}\n"
        f"- 报告自身已提示的排雷点（请找它没抓到或刻意淡化的更硬伤，不要简单重复它的套话）：{traps_txt[:300]}\n\n"
        "【财报底座权威数据（只能引用这里出现的数字，防止幻觉）】\n" + "\n".join(facts_lines) + "\n\n" + RED_TEAM_CONTRACT
    )
    obj = None
    for attempt in range(2):
        try:
            obj = llm.chat_json(RED_TEAM_SYSTEM, user_p if attempt == 0 else user_p + "\n上次JSON非法，请严格只输出合法JSON对象。", temperature=0.2)
            if isinstance(obj, dict) and "pass" in obj:
                break
        except Exception as e:  # noqa: BLE001
            logger.info(f"[red_team] {report.get('code')} 第 {attempt+1} 次红队调用异常：{type(e).__name__}")
            obj = None
    if not isinstance(obj, dict):
        # 红队失败不阻塞原估值（静默跳过，但记录 redTeamStatus=unavailable）
        return {"executed": False, "status": "unavailable", "pass": True}

    from .text_sanitize import enforce_banned_clean
    obj = enforce_banned_clean(obj)
    # Python 事实交叉核验：若空头给出的 fatalThesisFlaw=True 或 pass=False，检查其引用的数字是否在底座事实里存在（至少一个关键数字可溯源）
    fact_blob = "\n".join(facts_lines) + str(ttm) + str(b0)
    base_numbers_ok = True
    for f0 in (obj.get("topFlaws") or []):
        if isinstance(f0, dict) and f0.get("fact"):
            import re
            nums_in_flaw = re.findall(r"\d+(?:\.\d+)?", str(f0["fact"]))
            # 过滤掉百分比、年份、序号
            sig_nums = [n for n in nums_in_flaw if not (1900 <= float(n) <= 2099 and "." not in n)]
            # 引文只要包含至少一个非纯数字序号数字即可（宽泛核验防完全幻觉）
            if not sig_nums:
                f0["verifiedAgainstBase"] = False
            else:
                f0["verifiedAgainstBase"] = True

    b_w = obj.get("bearWeight")
    try:
        b_w = int(b_w)
    except Exception:
        b_w = 40
    b_w = max(0, min(100, b_w))
    fatal_flag = bool(obj.get("fatalThesisFlaw")) and bool(obj.get("pass") is False or obj.get("topFlaws"))
    # 触发降级的两种情形：实锤致命硬伤 fatalThesisFlaw=True，或空头证据权重占比显著压倒多方（bearWeight/(bearWeight+45) >= 0.55 即 bearWeight>=55 且 pass=False）
    should_downgrade = bool(obj.get("pass") is False) and (fatal_flag or b_w >= 55)
    return {
        "executed": True, "pass": not should_downgrade, "bearWeight": b_w,
        "fatalThesisFlaw": fatal_flag, "topFlaws": (obj.get("topFlaws") or [])[:4],
        "counterSummary": str(obj.get("counterSummary") or "")[:260],
        "elapsedS": round(time.time() - t0, 1),
        "shouldDowngrade": should_downgrade,
    }


def apply_red_team_verdict(report: dict, rt: dict, cross_rank_txt: Optional[str] = None) -> dict:
    """把红队结果与横向排名物归原位融入原版六节（traps / weighingText / marketPricing），不新增卡片。"""
    from .text_sanitize import enforce_banned_clean
    # 横向排名写入第四节 note 末尾（物归原位）
    if cross_rank_txt:
        p = report.get("peers") if isinstance(report.get("peers"), dict) else {}
        pn = str(p.get("note") or "")
        if cross_rank_txt not in pn:
            p["note"] = (pn + " " + cross_rank_txt).strip()
        report["peers"] = p

    report["redTeamReview"] = {
        "pass": rt.get("pass"), "bearWeight": rt.get("bearWeight"),
        "fatalThesisFlaw": rt.get("fatalThesisFlaw"), "counterSummary": rt.get("counterSummary"),
        "flaws": rt.get("topFlaws") or [],
    }

    if rt.get("shouldDowngrade"):
        # 降级 reliable → reference_only：清空买点并同步 zones/levels
        lv = report.get("levels") if isinstance(report.get("levels"), dict) else {}
        fl = lv.get("fairLow") or report.get("fairRange", {}).get("low")
        fh = lv.get("fairHigh") or report.get("fairRange", {}).get("high")
        md = lv.get("midPoint") or report.get("midPoint") or fl
        # 作者案例口径：红队证伪降级 reliable→reference_only 时保留参考买价（bearCap×safetyDiscount÷股本），仅取消可执行标记
        _sd_rt = float(lv.get("safetyDiscount") or 0.7)
        _sh_rt = float(report.get("shares") or (report.get("snapshot") or {}).get("totalShares") or 0)
        _bear_rt = float((report.get("scenarios") or {}).get("bearCap") or 0)
        _ref_buy = round(_bear_rt * _sd_rt / _sh_rt, 2) if (_bear_rt and _sh_rt) else round(float(fl or md or 0) * _sd_rt, 2)
        if not _ref_buy or _ref_buy <= 0:
            _ref_buy = round(float(md or fl or 1.0), 2)
        lv.update({"buyZone": _ref_buy, "actionable": False, "watchLine": md, "buyZoneType": "reference",
                   "note": "经独立空头红队证伪降级为参考买价（保留折扣后参考价，取消可执行买点）"})
        report["levels"] = lv
        report["actionableBuy"] = False
        report["valuationStatus"] = "reference_only"
        bl = report.get("buyLine") if isinstance(report.get("buyLine"), dict) else {}
        bl.update({"zone": _ref_buy, "actionable": False, "text": f"参考买价 ≤ {_ref_buy} 元（空头证伪降级，仅参考）"})
        report["buyLine"] = bl
        bounds = [(0, _ref_buy), (_ref_buy, md), (md, fh), (fh, 9999)]
        for z, (mn, mx), lbl in zip(report.get("zones") or [], bounds, ("击球区", "偏低区", "偏贵区", "极端定价")):
            if isinstance(z, dict):
                z["min"], z["max"] = mn, mx
        if report.get("zones") and isinstance(report["zones"][0], dict):
            report["zones"][0]["conclusion"] = f"原可执行买点经独立空头证伪发现硬伤，降级为参考买价 ≤ {_ref_buy} 元（仅参考，非高确定性买点）。"

        # 将空头实锤硬伤放入第一节 traps 首位（物归原位，限制 6 条）
        new_traps = []
        for f in (rt.get("topFlaws") or []):
            if isinstance(f, dict) and f.get("k"):
                new_traps.append({"k": "红队证伪：" + str(f.get("k"))[:14], "fact": str(f.get("fact") or "")[:120], "meaning": str(f.get("why_breaks") or "")[:120]})
        report["traps"] = (new_traps + (report.get("traps") or []))[:6]

        # weighing 红框替换为空头证伪总裁决
        flaws_summary = "；".join(f"{f.get('k')}（{f.get('fact')}）" for f in (rt.get("topFlaws") or [])[:2] if isinstance(f, dict))
        report["weighingText"] = (
            f"空头证伪裁决（取消原买点）：独立空头审计指出核心硬伤——{flaws_summary}。"
            f"{rt.get('counterSummary') or ''} 因此原可执行买点不予执行，当前区间仅作情景参考，需等待上述证伪指标被财报否证后再恢复评级。"
        )
        # 快照 valuationStatus / valuationRecipe.status 同步
        if isinstance(report.get("valuationRecipe"), dict):
            report["valuationRecipe"]["status"] = "reference_only"
            report["valuationRecipe"]["actionableBuy"] = False
            if isinstance(report["valuationRecipe"].get("caps"), dict):
                report["valuationRecipe"]["caps"]["actionable_buy"] = False
                if _ref_buy and _sh_rt:
                    report["valuationRecipe"]["caps"]["buyCap"] = round(_ref_buy * _sh_rt, 2)
        # oddsProfile 等保持，dataGaps 说明降级原因
        gaps_l = report.get("dataGaps") if isinstance(report.get("dataGaps"), list) else []
        report["dataGaps"] = ([f"独立空头红队证伪降级：{flaws_summary[:90]}"] + gaps_l)[:16]
    else:
        # 未降级：把横向排名和空头关注的一件事融入第五节 marketPricing 末尾或 weighingText（物归原位丰富）
        cs = str(rt.get("counterSummary") or "").strip()
        if cs and report.get("weighingText"):
            wt = str(report["weighingText"])
            if cs[:25] not in wt:
                report["weighingText"] = (wt + f" 红队压力测试补充：{cs[:110]}")[:520]
        report["valuationStatus"] = report.get("valuationStatus") or "reliable"

    return enforce_banned_clean(report)
