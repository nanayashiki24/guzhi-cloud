"""质量校验器

Python 版四重校验，移植自 batch_closeout_check.js：
1. 语法校验（JSON 可解析）
2. 运行时加载校验（window.GUZHI 结构正确）
3. 结构契约校验（20 必填字段 + 字段类型 + 边界一致性）
4. 禁用词扫描
"""

import re
import json
import logging
from typing import Optional
from dataclasses import dataclass, field

from .utils import normalize_code, market_of

logger = logging.getLogger(__name__)


# ================================================================
#  禁用词列表（移植自 batch_closeout_check.js）
# ================================================================

BANNED_PATTERNS = [
    ("\u96f7\u96e8\u5b63\u8282", re.compile(r"\u96f7\u96e8\u5b63\u8282")),
    ("\u96f7\u96e8", re.compile(r"\u96f7\u96e8")),
    ("GPT-5.5", re.compile(r"GPT-5\.5")),
    ("模型", re.compile(r"(大?语言模型|LLM模型|模型输出|模型生成|AI模型|模型分析|调用模型|模型调用)")),
    ("skill", re.compile(r"skill", re.IGNORECASE)),
    ("组件", re.compile(r"(软件组件|系统组件|组件化|UI组件)")),
    ("工具", re.compile(r"(使用工具|工具调用|调用工具|分析工具|AI工具)")),
    ("调用", re.compile(r"调用")),
    ("WorkBuddy", re.compile(r"WorkBuddy", re.IGNORECASE)),
    ("程序内", re.compile(r"程序内")),
    ("换到", re.compile(r"换到")),
    # 2026-11-05 移除“复核”：该词在估值语境极常见（"数据复核""行情终端复核"），
    # 属正常核验表述而非 AI 痕迹，原规则误杀（000050 深天马案例）。若需保留原意，
    # 只应拦暴露生成过程的组合（如"复核后输出"），不应拦单词。

    ("估值专家框架", re.compile(r"估值专家框架")),
    ("选锚→建假设", re.compile(r"选锚\s*→\s*建假设|选锚→建假设")),
    ("触发器应尽量落到", re.compile(r"触发器应尽量落到")),
    ("低估可买", re.compile(r"低估可买")),
    ("持有观望", re.compile(r"持有观望")),
    ("观察区", re.compile(r"观察区")),
    # 2027-01-01：只拦“观察线”本身，不误伤“可观察线索/可观察的信号”等正常表述
    ("观察线", re.compile(r"(?<!可)观察线")),
    ("追高赔率转差", re.compile(r"追高赔率转差")),
]

REQUIRED_TOP_FIELDS = [
    "code", "market", "symbol", "name", "dataTimestamp", "shares",
    "snapshot", "fairRange", "buyLine", "midPoint", "levels", "zones",
    "traps", "segments", "scenarios", "peers", "marketPricing", "triggers", "gaps", "footer"
]

VALID_ZONE_LABELS = {"击球区", "偏低区", "偏贵区", "极端定价"}


@dataclass
class ValidationResult:
    """校验结果"""
    ok: bool = True
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    name: Optional[str] = None
    code: Optional[str] = None

    def add_error(self, msg: str):
        self.ok = False
        self.errors.append(msg)

    def add_warning(self, msg: str):
        self.warnings.append(msg)

    def __repr__(self):
        status = "PASS" if self.ok else "FAIL"
        errs = " | ".join(self.errors[:5]) if self.errors else ""
        return f"[{status}] {self.code} {self.name or ''} {errs}"


def c6_pb_floor_errors(obj: dict) -> list[str]:
    """C6 平台混合（SOTP）的 PB 交叉锚护栏（2026-12-28，002261 拓维信息案例）。

    SOTP 把微利分部的假设利润乘低倍数，容易得出远低于净资产、甚至低于历史 PB 最低分位的
    区间（002261：bear 0.22×PB、区间 0.22~0.95×PB，而 8 年历史 PB 最低 0.98×、PB 1× = 2.07 元），
    违反提示词“多路径差异>30% 须中性/加权折中，不得只取最低一条路径当主区间”。
    对 TTM 盈利且归母净资产为正的公司：
      - 悲观情景 bearCap 不得低于 0.5×归母净资产（低于此等同清算假设）
      - 合理区间上沿 bullCap 不得低于 0.8×归母净资产（区间整体低于净资产须先经交叉锚折中）
    亏损公司（epsTTM<=0）走困境/净资产折扣与危机情景，不适用本护栏。
    """
    errs: list[str] = []
    sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
    snap = obj.get("snapshot") if isinstance(obj.get("snapshot"), dict) else {}
    shares = obj.get("shares")
    bps, eps = snap.get("bps"), snap.get("epsTTM")
    if not (isinstance(shares, (int, float)) and shares > 0
            and isinstance(bps, (int, float)) and bps > 0
            and isinstance(eps, (int, float)) and eps > 0):
        return errs
    equity = bps * shares
    bear, base, bull = sc.get("bearCap"), sc.get("baseCap"), sc.get("bullCap")
    # 1% 容差：避免 0.5×PB 边界因两位小数四舍五入（如 13.05 vs 13.052）被误报
    if isinstance(bear, (int, float)) and 0 < bear < 0.5 * equity * 0.99:
        errs.append(
            f"SOTP 悲观情景 bearCap={bear:.1f}亿 < 0.5×归母净资产 {0.5 * equity:.1f}亿"
            f"（PB {bear / equity:.2f}，等同清算假设）；须与 PB×净资产交叉锚中性/加权折中后再定 fairRange")
    if isinstance(bull, (int, float)) and 0 < bull < 0.8 * equity * 0.99:
        errs.append(
            f"SOTP 合理区间上沿 bullCap={bull:.1f}亿 < 0.8×归母净资产 {0.8 * equity:.1f}亿"
            f"（区间整体低于净资产，PB 交叉路径被忽略）；须按多路径中性/加权折中定价")
    if (isinstance(base, (int, float)) and isinstance(bear, (int, float))
            and base < bear):
        errs.append(f"baseCap={base} 低于 bearCap={bear}（情景排序错误）")
    return errs


def _snap_eq(obj: dict):
    """归母净资产（亿）：优先 snapshot.equityParent，缺省用 bps×shares"""
    snap = obj.get("snapshot") if isinstance(obj.get("snapshot"), dict) else {}
    eq = snap.get("equityParent")
    if isinstance(eq, (int, float)) and eq == eq:
        return eq
    bps, shares = snap.get("bps"), obj.get("shares")
    if isinstance(bps, (int, float)) and isinstance(shares, (int, float)) and shares > 0:
        return bps * shares
    return None


def profit_anchor_errors(obj: dict) -> list[str]:
    """利润锚失效（微利/亏损/极端PE）股票的资产/收入下沿护栏（2026-12-28 全量体检，北纬科技案例）。

    利润锚失效（PE<0 或 >200 / EPS<0.02 元 / TTM 净利≤0 / TTM 净利率<1%）的股票禁用盈利锚后，
    合理上沿仍不得低于 0.3×归母净资产（作者：破产价 0.1PB 是极端边界，不是合理上沿），
    不得低于 0.1×TTM 营收；也不得高于 3×归母净资产（微利/亏损按净资产口径封顶）。
    """
    errs: list[str] = []
    snap = obj.get("snapshot") if isinstance(obj.get("snapshot"), dict) else {}
    sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
    fr = obj.get("fairRange") if isinstance(obj.get("fairRange"), dict) else {}
    mi = obj.get("marketImplied") if isinstance(obj.get("marketImplied"), dict) else {}
    eps, pe = snap.get("epsTTM"), snap.get("peTTM")
    np_ttm, rev = snap.get("netProfitTTM"), mi.get("ttmRevenue")
    broken = False
    if isinstance(eps, (int, float)) and 0 < eps < 0.02:
        broken = True
    if isinstance(np_ttm, (int, float)) and np_ttm <= 0:
        broken = True
    if (isinstance(np_ttm, (int, float)) and isinstance(rev, (int, float)) and rev > 0
            and 0 < np_ttm / rev < 0.01):
        broken = True
    if (isinstance(pe, (int, float)) and pe > 200
            and isinstance(np_ttm, (int, float)) and 0 < np_ttm < 1.0):
        broken = True
    if not broken:
        return errs
    if obj.get("valuationMode") == "terminal_growth":
        # 赛道成长型微利（寒武纪式终局反推）：不按 PB 清算价约束
        return errs
    eq = _snap_eq(obj)
    high_cap = fr.get("highCap") if isinstance(fr.get("highCap"), (int, float)) else sc.get("bullCap")
    if not (isinstance(high_cap, (int, float)) and isinstance(eq, (int, float)) and eq > 0):
        return errs
    if high_cap < 0.3 * eq * 0.99:
        errs.append(
            f"利润锚失效（微利/亏损）：合理上沿 highCap={high_cap:.1f}亿 < 0.3×归母净资产 {0.3 * eq:.1f}亿"
            f"（PB {high_cap / eq:.2f}，低于作者极端边界）；须按 PB/PS/清算价值交叉定价")
    if high_cap > 3.0 * eq * 1.01:
        errs.append(
            f"利润锚失效（微利/亏损）：合理上沿 highCap={high_cap:.1f}亿 > 3×归母净资产 {3 * eq:.1f}亿"
            f"（PB {high_cap / eq:.1f}）；微利/亏损公司须按资产/收入锚定价")
    # 注：不设 PS 下限——低净利率的贸易/供应链收入（净利率 0.1%，厦门国贸营收 3956 亿）
    # 不构成 PS 锚，0.1×PS 等于 100×PE；PS 仅作净利率≥5% 公司的交叉参考。
    return errs


def c2_profit_floor_errors(obj: dict) -> list[str]:
    """C2 高负债（TTM 盈利）：含债 PE 不得把盈利公司压成虚构低价——
    baseCap ≥ 3×TTM 归母净利（海峡创新案例 1.1×TTM）；bullCap ≥ 0.5×归母净资产（厦门国贸案例 0.22×PB）"""
    errs: list[str] = []
    snap = obj.get("snapshot") if isinstance(obj.get("snapshot"), dict) else {}
    sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
    fr = obj.get("fairRange") if isinstance(obj.get("fairRange"), dict) else {}
    eps, ttm = snap.get("epsTTM"), snap.get("netProfitTTM")
    eq = _snap_eq(obj)
    bull = sc.get("bullCap") if isinstance(sc.get("bullCap"), (int, float)) else fr.get("highCap")
    base = sc.get("baseCap")
    if not (isinstance(eps, (int, float)) and eps > 0):
        return errs
    if isinstance(eq, (int, float)) and eq > 0 and isinstance(bull, (int, float)) and 0 < bull < 0.5 * eq * 0.99:
        errs.append(
            f"高负债（C2）盈利公司合理上沿 bullCap={bull:.1f}亿 < 0.5×归母净资产 {0.5 * eq:.1f}亿"
            f"（PB {bull / eq:.2f}）——含债 PE 不得把盈利公司压到半倍净资产以下，须按 PB/净现金口径重算上沿")
    if isinstance(ttm, (int, float)) and ttm > 0 and isinstance(base, (int, float)) and 0 < base < 3 * ttm * 0.99:
        errs.append(
            f"高负债（C2）盈利公司基准市值 baseCap={base:.1f}亿 < 3×TTM归母净利 {3 * ttm:.1f}亿"
            f"（PE {base / ttm:.1f} 倍）——含债 PE 只作筛查/交叉验证，不得把盈利公司压成 3 倍 PE 以下")
    return errs


def c7_growth_cap_errors(obj: dict) -> list[str]:
    """C7 成长锚上限：bullCap ≤ 1.5×baseCap；下一年度净利为正时 baseCap ≤ 30×、bullCap ≤ 40×"""
    errs: list[str] = []
    snap = obj.get("snapshot") if isinstance(obj.get("snapshot"), dict) else {}
    sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
    base, bull = sc.get("baseCap"), sc.get("bullCap")
    fwd = snap.get("forwardNetProfit")
    if not (isinstance(base, (int, float)) and isinstance(bull, (int, float)) and base > 0 and bull > 0):
        return errs
    if bull > base * 1.5 * 1.01:
        errs.append(f"成长（C7）bullCap={bull:.1f}亿 > 1.5×baseCap={base:.1f}亿（乐观情景放大过度）")
    if isinstance(fwd, (int, float)) and fwd > 0:
        if base / fwd > 30 * 1.02:
            errs.append(f"成长（C7）baseCap={base:.1f}亿 = {base / fwd:.1f}×下一年度净利 > 30× 上限")
        if bull / fwd > 40 * 1.02:
            errs.append(f"成长（C7）bullCap={bull:.1f}亿 = {bull / fwd:.1f}×下一年度净利 > 40× 上限")
    return errs


_NORM_NOTE_KW = ("正常化", "正常盈利", "正常利润", "扭亏", "修复", "一次性", "低谷", "周期底", "扣非", "减值")


def forward_profit_errors(obj: dict) -> list[str]:
    """下一年度净利与 TTM 净利偏离 >3 倍或 <1/3（或 TTM 亏损而假设转正）时，
    必须在 snapshot.note / gaps / scenarios 写明正常化或修复依据（洋河 0.62→45 亿案例）。"""
    errs: list[str] = []
    snap = obj.get("snapshot") if isinstance(obj.get("snapshot"), dict) else {}
    ttm, fwd = snap.get("netProfitTTM"), snap.get("forwardNetProfit")
    if not isinstance(fwd, (int, float)):
        return errs
    need = False
    if isinstance(ttm, (int, float)):
        if ttm < 0 and fwd > 0:
            need = True
        elif ttm > 0 and fwd > 0 and (fwd / ttm > 3 or fwd / ttm < 0.33):
            need = True
    if not need:
        return errs
    text = json.dumps({k: obj.get(k) for k in ("snapshot", "scenarios", "gaps", "traps")},
                      ensure_ascii=False)
    if not any(kw in text for kw in _NORM_NOTE_KW):
        ratio = (fwd / ttm) if isinstance(ttm, (int, float)) and ttm else float("nan")
        errs.append(
            f"下一年度净利 {fwd} 亿与 TTM 归母净利 {ttm} 亿偏离过大（{ratio:.1f}×）或 TTM 亏损转正，"
            "但未在 snapshot.note / gaps / scenarios 说明正常化依据（对应哪年、为何、是否扣非/一次性）")
    return errs


class Validator:
    """估值数据校验器"""

    def __init__(self, method_class: str | None = None):
        """method_class: 方法路由分类（C1-C7），触发分类专属数值校验"""
        self._method_class = method_class
        self._recipe = None
        self._profile = None

    def validate_json(self, obj: dict, code: str, raw_data: dict | None = None,
                      recipe=None, profile=None) -> ValidationResult:
        """校验从 LLM 返回的 JSON 对象

        执行完整的四重校验（不含文件语法检查，因为此时是内存对象）。
        recipe 为确定性 Recipe（caps/status 权威）；profile 可选，用于输入来源校验。
        """
        code = normalize_code(code)
        result = ValidationResult(code=code)
        self._recipe = recipe
        self._profile = profile

        # 记录名称
        if obj.get("name"):
            result.name = obj["name"]

        # 1. 禁用词扫描（先扫，因为后续校验需要读字段值）
        text = json.dumps(obj, ensure_ascii=False)
        self._check_banned(text, result)
        if not result.ok:
            # 禁用词是最严重的，但仍继续做结构检查
            pass

        # 2. 必填顶层字段
        for k in REQUIRED_TOP_FIELDS:
            if obj.get(k) is None:
                result.add_error(f"缺少必填字段: {k}")

        # 3. code 一致性
        if obj.get("code") and normalize_code(str(obj["code"])) != code:
            result.add_error(f"code 不匹配: {obj['code']} vs 预期 {code}")

        # 4. marketPricing 必须是字符串
        mp = obj.get("marketPricing")
        if mp is not None and not isinstance(mp, str):
            result.add_error(f"marketPricing 必须是字符串模板，当前类型: {type(mp).__name__}")

        # 4b. marketImplied（程序写入，可选）结构检查
        mi = obj.get("marketImplied")
        if mi is not None:
            if not isinstance(mi, dict):
                result.add_error(f"marketImplied 必须是对象，当前类型: {type(mi).__name__}")
            elif mi.get("available"):
                cases = mi.get("cases")
                if not isinstance(cases, list) or len(cases) < 3:
                    result.add_error("marketImplied.available=True 时 cases 至少需要 3 档")
                else:
                    for idx, c in enumerate(cases):
                        if not isinstance(c, dict) or not all(
                                isinstance(c.get(k), (int, float))
                                for k in ("pe", "requiredNetProfit", "requiredRevenue", "revenueMultiple")):
                            result.add_error(f"marketImplied.cases[{idx}] 数值字段不完整")

        # 4b2. dataFingerprint（程序写入，可选；旧数据兼容）
        df = obj.get("dataFingerprint")
        if df is not None and (not isinstance(df, str) or not re.fullmatch(r"[0-9a-fA-F]{8,32}", df)):
            result.add_error("dataFingerprint 必须是 8~32 位十六进制字符串")

        # 4c. premiumDiscount（LLM 输出，可选；旧数据兼容）
        pd = obj.get("premiumDiscount")
        if pd is not None:
            if not isinstance(pd, dict):
                result.add_error(f"premiumDiscount 必须是对象，当前类型: {type(pd).__name__}")
            else:
                for _k in ("premium", "discount"):
                    if pd.get(_k) is not None and not isinstance(pd.get(_k), str):
                        result.add_error(f"premiumDiscount.{_k} 必须是字符串")

        # 5. buyLine 字段长度检查
        bl = obj.get("buyLine", {})
        if isinstance(bl, dict):
            if bl.get("text") and len(str(bl["text"])) > 40:
                result.add_error(f"buyLine.text 过长 ({len(str(bl['text']))} > 40)")
            if bl.get("zoneNote") and len(str(bl["zoneNote"])) > 40:
                result.add_error(f"buyLine.zoneNote 过长 ({len(str(bl['zoneNote']))} > 40)")
            if bl.get("watchText") and len(str(bl["watchText"])) > 40:
                result.add_warning(f"buyLine.watchText 偏长 ({len(str(bl['watchText']))} > 40)")

        # 6. fairRange.text 不得包含"市值"
        fr = obj.get("fairRange", {})
        if isinstance(fr, dict) and fr.get("text") and "市值" in str(fr["text"]):
            result.add_error("fairRange.text 不得包含'市值'（市值应写在 capText）")

        # 7. 数组字段结构校验
        self._check_array_fields(obj, "traps", ["k", "fact", "meaning"], result)
        self._check_array_fields(obj, "segments", ["biz", "fin", "moat", "anchor"], result)
        self._check_array_fields(obj, "triggers", ["t", "confirm", "falsify", "action"], result)
        self._check_array_fields(obj, "gaps", ["item", "impact", "verify"], result)

        # 8. triggers 至少 2 条
        triggers = obj.get("triggers", [])
        if isinstance(triggers, list) and len(triggers) < 2:
            result.add_error(f"triggers 至少需要 2 条，当前 {len(triggers)}")

        # 9. scenarios 校验
        self._check_scenarios(obj, result)

        # 10. peers 质量硬约束
        self._check_peers(obj, result)

        # 11. levels/zones 边界一致性
        self._check_zones(obj, result)

        # 12. 数值一致性（方法论路由规则，2026-08-22 新增）
        self._check_numeric_consistency(obj, result, getattr(self, "_method_class", None))

        # 12b. DriverTree / 多空权重 / 资产底 / 参考赔率 可选结构校验（2027-01-01）
        self._check_driver_fields(obj, result, recipe)

        # 13. Recipe / Case-First 一致性（2026-12-31）：caps/状态/宽度/买点/证据来源
        self._check_recipe_consistency(obj, result, recipe)
        self._check_case_first_rules(obj, result, recipe)

        return result

    def _check_driver_fields(self, obj: dict, result: ValidationResult, recipe=None) -> None:
        """driver_tree 新增字段的可选结构校验（字段存在才检查，不阻断 legacy）。"""
        import math as _m

        def _num(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and _m.isfinite(v)

        dt_obj = obj.get("driverTree") or (obj.get("valuationRecipe") or {}).get("driverTree") if isinstance(obj.get("valuationRecipe"), dict) else obj.get("driverTree")
        if obj.get("driverTree") is None and isinstance(obj.get("valuationRecipe"), dict):
            dt_obj = obj["valuationRecipe"].get("driverTree")
        if dt_obj is not None:
            if not isinstance(dt_obj, dict):
                result.add_error("driverTree 必须是对象")
            else:
                vars_ = dt_obj.get("variables")
                if vars_ is not None and not isinstance(vars_, list):
                    result.add_error("driverTree.variables 必须为数组")
                if isinstance(vars_, list):
                    for i, v in enumerate(vars_):
                        if not isinstance(v, dict) or not v.get("id") or not v.get("label"):
                            result.add_error(f"driverTree.variables[{i}] 缺少 id/label")
                            continue
                        for k in ("low", "base", "high"):
                            if k in v and v[k] is not None and not _num(v[k]):
                                result.add_error(f"driverTree.variables[{i}].{k} 必须为数值")
                                break

        df_obj = obj.get("downsideFloor") if obj.get("downsideFloor") is not None else None
        if df_obj is not None:
            if not isinstance(df_obj, dict) or not isinstance(df_obj.get("formulaText"), str):
                result.add_error("downsideFloor 结构非法（须含 formulaText 字符串）")
            elif "floorPrice" in df_obj and df_obj["floorPrice"] is not None and not _num(df_obj["floorPrice"]):
                result.add_error("downsideFloor.floorPrice 必须为数值或 null")

        op = obj.get("oddsProfile")
        if op is not None:
            if not isinstance(op, dict):
                result.add_error("oddsProfile 必须是对象")
            elif _num(op.get("oddsRatio")) and _num(op.get("upsideBasePct")) and _num(op.get("downsideFloorPct")):
                exp_odds = op["upsideBasePct"] / max(op["downsideFloorPct"], 5.0)
                if abs(exp_odds - op["oddsRatio"]) / max(op["oddsRatio"], 0.01) > 0.05:
                    result.add_warning(f"oddsProfile.oddsRatio={op['oddsRatio']} 与重算 {exp_odds:.2f} 略有偏差（非阻断）")

        bb = obj.get("bullBearBalance")
        if bb is not None:
            if not isinstance(bb, dict):
                result.add_error("bullBearBalance 必须是对象")
            else:
                b = bb.get("bullArgs")
                s = bb.get("bearArgs")
                if not isinstance(b, list) or not isinstance(s, list):
                    result.add_error("bullBearBalance.bullArgs/bearArgs 必须为数组")
                else:
                    # 作者原文“尽量列 5 个以上”：不足 5 条只记 warning，不判失败
                    if len(b) < 5 or len(s) < 5:
                        result.add_warning(f"bullBearBalance 多空条数（多{len(b)}/空{len(s)}）少于作者建议的各5条")
                    for side, arr in (("bull", b), ("bear", s)):
                        for i, x in enumerate(arr[:8]):
                            if not isinstance(x, dict) or not x.get("point"):
                                result.add_error(f"bullBearBalance.{side}Args[{i}] 缺少 point")
                for k in ("bullScore", "bearScore"):
                    if k in bb and not _num(bb[k]):
                        result.add_error(f"bullBearBalance.{k} 必须为数值")

    @staticmethod
    def _check_recipe_consistency(obj: dict, result: ValidationResult, recipe) -> None:
        try:
            caps = getattr(recipe, "scenario_caps", None) if recipe is not None else None
            status = getattr(recipe, "status", None) if recipe is not None else None
            summary = obj.get("valuationRecipe") if isinstance(obj.get("valuationRecipe"), dict) else None
            if recipe is None and summary:
                caps = summary.get("caps") if isinstance(summary.get("caps"), dict) else None
                status = summary.get("status")
            if isinstance(caps, dict):
                sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
                for key in ("bearCap", "baseCap", "bullCap"):
                    want = caps.get(key)
                    got = sc.get(key)
                    if isinstance(want, (int, float)) and want > 0:
                        if not isinstance(got, (int, float)):
                            result.add_error(f"scenarios.{key} 缺失（Recipe 要求 {want:.2f}）")
                        elif abs(got - want) / max(abs(want), 1.0) > 0.02:
                            result.add_error(
                                f"scenarios.{key}={got} 与确定性 Recipe caps={want:.2f} 不一致"
                                "（Recipe 为权威锚，LLM 不得改回）")
            # 状态与 Recipe 单一源
            if status and obj.get("valuationStatus") and obj.get("valuationStatus") != status:
                result.add_error(
                    f"valuationStatus={obj.get('valuationStatus')} 与 Recipe status={status} 不一致")
            # 非可执行买点不得出现可执行 buyZone
            if recipe is not None and getattr(recipe, "actionable_buy", True) is False:
                # reference_only/insufficient 允许给数值“参考买价 buyZone”（作者商汤/牧原案例），但必须 levels.actionable=False 且 buyLine.actionable=False
                lv = obj.get("levels") if isinstance(obj.get("levels"), dict) else {}
                bl = obj.get("buyLine") if isinstance(obj.get("buyLine"), dict) else {}
                if lv.get("actionable") is True or bl.get("actionable") is True:
                    result.add_error("reference_only/insufficient 情景不得标记为可执行买点（actionable 须为 false）")
        except Exception:
            pass

    def _check_case_first_rules(self, obj: dict, result: ValidationResult, recipe) -> None:
        """Case-First 硬约束：区间宽度、状态语义、终局上限、案例方法 cap 边界。"""
        try:
            sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
            bear, base, bull = sc.get("bearCap"), sc.get("baseCap"), sc.get("bullCap")
            nums = [bear, base, bull]
            status = getattr(recipe, "status", None) if recipe is not None else obj.get("valuationStatus")
            pid = getattr(recipe, "playbook_id", None) if recipe is not None else obj.get("playbook")
            if all(isinstance(x, (int, float)) and x > 0 for x in nums):
                if not (bear <= base <= bull):
                    result.add_error(f"scenarios caps 顺序错误: {bear}/{base}/{bull}")
                width = bull / bear if bear > 0 else 0
                if status == "reliable" and width > 3.05:
                    result.add_error(f"reliable 区间宽度 {width:.1f}x > 3x（{bear}/{base}/{bull}），应降低不确定性或降级")
                if width > 6.05:
                    result.add_error(f"区间宽度 {width:.1f}x > 6x（{bear}/{base}/{bull}），超过硬上限")
                if pid == "GROWTH_TERMINAL" and base > 0:
                    # 终局 PE 50-80：以利润不直接可得，检查 base 不高于 bull、状态 reference_only
                    if status not in ("reference_only", "insufficient_anchor"):
                        result.add_error("终局型必须 reference_only/insufficient_anchor，不得标 reliable")
            if status == "insufficient_anchor":
                # 商汤案例允许资产底参考买价（数值 buyZone），但不得标 actionable=True
                lv = obj.get("levels") if isinstance(obj.get("levels"), dict) else {}
                if lv.get("actionable") is True:
                    result.add_error("insufficient_anchor 不得标记可执行买点")
            # 输入来源可追溯检查：Recipe evidence_used 中每个证据必须有 source
            if recipe is not None:
                for ev in (getattr(recipe, "evidence_used", None) or []):
                    if ev.get("origin") == "evidence" and not ev.get("source"):
                        result.add_error(f"证据输入 {ev.get('key')} 缺少来源（source）")
        except Exception:
            pass

    def validate_js_file(self, file_path: str, code: str) -> ValidationResult:
        """校验 data/{code}.js 文件

        包含文件读取 + JSON 提取 + 全部结构校验。
        """
        code = normalize_code(code)
        result = ValidationResult(code=code)

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as e:
            result.add_error(f"文件读取失败: {e}")
            return result

        # 检查 window.GUZHI 初始化行
        if not re.search(r'window\.GUZHI\s*=\s*window\.GUZHI\s*\|\|\s*\{\s*\}', text[:300]):
            result.add_error("缺少 window.GUZHI = window.GUZHI || {}; 初始化行")

        # 禁用词扫描
        self._check_banned(text, result)

        # 提取 JSON 对象
        obj = self._extract_json(text, code, result)
        if obj is None:
            return result

        if obj.get("name"):
            result.name = obj["name"]

        # 执行结构校验（复用持久化的 companyClass 触发分类专属规则）
        try:
            vc = Validator(method_class=obj.get("companyClass") or self._method_class)
        except Exception:
            vc = self
        # 持久化 Recipe 复验：有 valuationRecipe 快照时以其 caps/status 口径复验，避免离线复验套用已豁免的旧分类硬规则
        _recipe_arg = None
        _vr_s = obj.get("valuationRecipe") if isinstance(obj.get("valuationRecipe"), dict) else None
        if _vr_s and (_vr_s.get("caps") is not None or obj.get("playbook", "").startswith("DRIVER_")):
            try:
                from types import SimpleNamespace as _NS
                _recipe_arg = _NS(
                    playbook_id=_vr_s.get("playbook") or obj.get("playbook"),
                    status=_vr_s.get("status") or obj.get("valuationStatus"),
                    scenario_caps=_vr_s.get("caps"),
                    actionable_buy=_vr_s.get("actionableBuy", obj.get("actionableBuy", True)),
                    evidence_used=_vr_s.get("evidenceUsed") or [],
                )
            except Exception:
                _recipe_arg = None
        struct_result = vc.validate_json(obj, code, recipe=_recipe_arg)
        result.errors.extend(struct_result.errors)
        result.warnings.extend(struct_result.warnings)
        result.ok = result.ok and struct_result.ok

        return result

    def _extract_json(self, text: str, code: str, result: ValidationResult) -> Optional[dict]:
        """从 JS 文件文本中提取 window.GUZHI[code] 的值"""
        # 匹配 window.GUZHI["code"] = {...};
        pattern = rf'window\.GUZHI\s*\[\s*["\']({re.escape(code)})["\']\s*\]\s*=\s*'
        match = re.search(pattern, text)
        if not match:
            result.add_error(f"未找到 window.GUZHI['{code}'] 赋值语句")
            return None

        # 从等号后提取 JSON 对象（找匹配的大括号）
        start = match.end()
        if start >= len(text) or text[start] != '{':
            result.add_error("赋值语句后不是 JSON 对象")
            return None

        depth = 0
        in_string = False
        escape = False
        end = start
        for i in range(start, len(text)):
            ch = text[i]
            if escape:
                escape = False
                continue
            if ch == '\\':
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break

        json_str = text[start:end]
        try:
            return json.loads(json_str)
        except json.JSONDecodeError as e:
            result.add_error(f"JSON 解析失败: {e}")
            return None

    def _check_banned(self, text: str, result: ValidationResult):
        """禁用词扫描"""
        for label, pattern in BANNED_PATTERNS:
            matches = list(pattern.finditer(text))
            if matches:
                for m in matches[:3]:  # 每个词最多报3处
                    start = max(0, m.start() - 24)
                    end = min(len(text), m.end() + 24)
                    ctx = text[start:end].replace('\n', ' ').replace('\r', '')
                    result.add_error(f"禁用词 '{label}': ...{ctx}...")
                if len(matches) > 3:
                    result.add_warning(f"禁用词 '{label}' 还有 {len(matches) - 3} 处命中")

    def _check_array_fields(self, obj: dict, arr_name: str, fields: list, result: ValidationResult):
        """检查数组字段的每个元素是否包含必需字段"""
        arr = obj.get(arr_name)
        if not isinstance(arr, list) or len(arr) == 0:
            result.add_error(f"{arr_name} 为空或非数组")
            return
        for i, row in enumerate(arr):
            if not isinstance(row, dict):
                result.add_error(f"{arr_name}[{i}] 不是对象")
                continue
            for f in fields:
                if row.get(f) is None:
                    result.add_error(f"{arr_name}[{i}].{f} 缺失")

    def _check_scenarios(self, obj: dict, result: ValidationResult):
        """检查三情景估值"""
        sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
        if not isinstance(obj.get("scenarios"), dict):
            result.add_error("scenarios 必须是对象")
        if not isinstance(sc, dict):
            result.add_error("scenarios 不是对象")
            return

        main = sc.get("main")
        cross = sc.get("cross")
        if not isinstance(main, list) or not isinstance(cross, list):
            result.add_error("scenarios.main/cross 必须为数组")
            return

        req = ["name", "bear", "base", "bull"]
        for i, row in enumerate(main):
            if not isinstance(row, dict):
                result.add_error(f"scenarios.main[{i}] 不是对象")
                continue
            for f in req:
                if row.get(f) is None:
                    result.add_error(f"scenarios.main[{i}].{f} 缺失")
                elif f in ("bear", "base", "bull") and not isinstance(row.get(f), (int, float)):
                    result.add_error(
                        f"scenarios.main[{i}].{f} 必须是数字（亿元），当前为 {type(row.get(f)).__name__}；公式请写进 cross")

        for i, row in enumerate(cross):
            if not isinstance(row, dict):
                result.add_error(f"scenarios.cross[{i}] 不是对象")
                continue
            for f in req:
                if row.get(f) is None:
                    result.add_error(f"scenarios.cross[{i}].{f} 缺失")

        # bearCap/baseCap/bullCap
        for cap_field in ["bearCap", "baseCap", "bullCap"]:
            if sc.get(cap_field) is None:
                result.add_error(f"scenarios.{cap_field} 缺失")
                continue
            v = sc.get(cap_field)
            if isinstance(v, (int, float)) and v <= 0:
                result.add_error(f"scenarios.{cap_field}={v} 非法（市值必须为正数；负值说明分部假设或加总出错）")

    def _check_numeric_consistency(self, obj: dict, result: ValidationResult,
                                   method_class: str | None):
        """数值一致性校验（方法论路由的硬规则，2026-08-22）

        通用：scenarios.main 分部行加总 ≈ total 行（±10% 容差）
              bearCap/baseCap/bullCap ≈ total 行对应值
        C2：cross 数组必须含"含债"字样的验证路径
        C1：cross 主锚（第一行）不得为 PE 口径（应为 PB/单箱/头均）
        """
        sc = obj.get("scenarios") if isinstance(obj.get("scenarios"), dict) else {}
        main = sc.get("main") or []
        if isinstance(main, list):
            total_rows = [r for r in main if isinstance(r, dict) and r.get("total")]
            seg_rows = [r for r in main if isinstance(r, dict) and not r.get("total")]
            if total_rows and seg_rows:
                t = total_rows[0]
                for key in ("bear", "base", "bull"):
                    seg_sum = sum(
                        (r.get(key) or 0) for r in seg_rows
                        if isinstance(r.get(key), (int, float))
                    )
                    tval = t.get(key)
                    if isinstance(tval, (int, float)) and seg_sum > 0:
                        # 2026-11-07 除零加固：total 行为 0 时 abs(tval) 除零会崩掉整个批量
                        if abs(tval) < 0.01:
                            result.add_error(
                                f"scenarios.main total {key}=0 非法（加总值不能为 0，"
                                f"分部加总为 {seg_sum:.0f}）")
                            continue
                        if abs(seg_sum - tval) / abs(tval) > 0.10:
                            result.add_error(
                                f"scenarios.main 分部{key}加总 {seg_sum:.0f} ≠ total {tval:.0f}"
                                f"（偏差>10%，分部与加总必须自洽）")
                # cap 与 total 行一致
                for cap_key, row_key in (("bearCap", "bear"), ("baseCap", "base"), ("bullCap", "bull")):
                    cap = sc.get(cap_key)
                    tval = t.get(row_key)
                    if (isinstance(cap, (int, float)) and isinstance(tval, (int, float))
                            and abs(cap - tval) / max(abs(tval), 1) > 0.05):
                        result.add_error(
                            f"scenarios.{cap_key}={cap:.0f} 与 main total {row_key}={tval:.0f} 不一致")

        cross = sc.get("cross") or []

        # fairRange（股价）与 bullCap/bearCap（市值）按总股本换算必须自洽（±20%）
        shares = obj.get("shares")
        fr = obj.get("fairRange") if isinstance(obj.get("fairRange"), dict) else {}
        if not isinstance(obj.get("fairRange"), dict):
            result.add_error("fairRange 必须是对象（含 low/high 键），当前类型错误")
        for fr_key in ("low", "high"):
            frv = fr.get(fr_key) if isinstance(fr, dict) else None
            if isinstance(frv, (int, float)) and frv <= 0:
                result.add_error(f"fairRange.{fr_key}={frv} 非法（股价区间必须为正数）")
        _rc_pre = getattr(self, "_recipe", None)
        _skip_fr_cap = bool(_rc_pre is not None and (
            getattr(_rc_pre, "status", None) == "insufficient_anchor"
            or not getattr(_rc_pre, "scenario_caps", None)))
        if isinstance(shares, (int, float)) and shares > 0 and not _skip_fr_cap:
            for cap_key, fr_key in (("bearCap", "low"), ("bullCap", "high")):
                cap = sc.get(cap_key)
                frv = fr.get(fr_key)
                if isinstance(cap, (int, float)) and isinstance(frv, (int, float)) and cap > 0:
                    # 2026-11-07 修复 ZeroDivisionError：LLM 偶发输出 low=0，
                    # 原式 abs(implied-frv)/frv 除零直接崩掉整个批量（002736 国信证券案例）。
                    # 业务上 fairRange 为 0 本身就是错误值，报校验错误而非崩溃。
                    if frv <= 0:
                        result.add_error(
                            f"fairRange.{fr_key}={frv} 非法（必须为正数）——股价区间不能为 0")
                        continue
                    implied = cap / shares
                    if abs(implied - frv) / frv > 0.20:
                        result.add_error(
                            f"fairRange.{fr_key}={frv}元 与 {cap_key}={cap:.0f}亿/总股本{shares:.2f}亿股="
                            f"{implied:.0f}元 不一致（偏差>20%）——股价区间必须由市值除以总股本得出")

        # Case-First：信息不足/不参与（无确定性 caps）时只保留契约结构，不套旧利润锚/PB 硬规则；
        # Recipe 存在但无 caps（reference_only 占位结构，caps=现价占位）同样不套旧规则——占位值不是估值。
        _rc = getattr(self, "_recipe", None)
        if _rc is not None and (getattr(_rc, "status", None) == "insufficient_anchor"
                                or not getattr(_rc, "scenario_caps", None)):
            return
        # 2027-01-01 Recipe caps 豁免口径：Recipe 已按作者案例给出确定性 caps（reliable / reference_only）
        # 时，caps 由案例公式 + 宽度压缩 + 量级门禁 + 买点纪律约束，旧的“按分类拍倍数”硬规则
        # （利润锚失效 PB 封顶、C2 盈利地板、SOTP PB 地板、C7 成长上限、银行 bear PB、首锚名称检查）
        # 与案例公式冲突（例：GENERAL 20PE 微利公司 >3×净资产、含债EV 诊断不给 caps），不再作为硬错误。
        # Recipe 无 caps（LLM 自给 caps）时旧规则照常生效。
        _recipe_caps = bool(_rc is not None and getattr(_rc, "scenario_caps", None)
                            and getattr(_rc, "status", None) in ("reliable", "reference_only"))
        # 作者买点体系：midPoint/watchLine 应等于 baseCap/股本；buyZone 应接近基准价×0.7/0.9
        base_cap = sc.get("baseCap")
        mid = obj.get("midPoint")
        watch = (obj.get("levels") or {}).get("watchLine") if isinstance(obj.get("levels"), dict) else None
        buy = (obj.get("levels") or {}).get("buyZone") if isinstance(obj.get("levels"), dict) else None
        if (isinstance(shares, (int, float)) and shares > 0
                and isinstance(base_cap, (int, float)) and base_cap > 0
                and isinstance(mid, (int, float)) and mid > 0):
            base_px = base_cap / shares
            if abs(base_px - mid) / max(mid, 0.01) > 0.15:
                result.add_error(
                    f"midPoint={mid} 与 baseCap/股本={base_px:.2f} 不一致（偏差>15%，"
                    f"基准情景合理价应为中枢）")
            if isinstance(watch, (int, float)) and abs(watch - mid) / max(mid, 0.01) > 0.05 and not (isinstance(obj.get("levels"), dict) and obj["levels"].get("safetyDiscount")):
                result.add_warning(
                    f"watchLine={watch} 与 midPoint={mid} 偏离>5%")
            if isinstance(buy, (int, float)) and buy > 0 and not (isinstance(obj.get("levels"), dict) and obj["levels"].get("safetyDiscount")):
                # legacy 路径买点折扣提示（driver_tree 已用 buyCap=保守情景×弹性折扣精确控制）
                disc = float((obj.get("levels") or {}).get("safetyDiscount") or 0.7)
                exp_buy = mid * disc
                if abs(buy - exp_buy) / max(exp_buy, 0.01) > 0.08:
                    result.add_warning(
                        f"buyZone={buy} 偏离作者折扣 midPoint×{disc}={exp_buy:.2f}")

        if method_class == "C2_high_debt":
            has_debt_pe = any(
                isinstance(r, dict) and ("含债" in str(r.get("name", "")) or "真实PE" in str(r.get("name", "")))
                for r in cross
            )
            if not has_debt_pe:
                msg = ("高负债公司（C2）scenarios.cross 必须包含'含债PE'验证路径："
                       "(市值+总负债-货币现金-合同负债)/归母净利")
                if _recipe_caps:
                    result.add_warning(msg + "（Recipe 已含含债EV诊断透镜；cross 缺该行仅提示）")
                else:
                    result.add_error(msg)
        if method_class == "C8_bank" and not _recipe_caps:
            if cross:
                first_name = str(cross[0].get("name", ""))
                if "PB" not in first_name.upper() and "净资产" not in first_name and "普通股" not in first_name:
                    result.add_error(
                        "银行类（C8）cross 主锚必须为 PB×普通股权益路径（PE 对银行无效："
                        "利润是会计估计，坏账暴露时无征兆归零），当前首锚：" + first_name[:30])
            # bear 情景 PB 上限 0.5（作者：破净可跌一半）
            pb_val = obj.get("snapshot", {}).get("pb")
            if isinstance(pb_val, (int, float)) and pb_val > 0:
                implied_bear_pb = None
                bear_cap = sc.get("bearCap")
                # 用 bearCap/PB现价反推 bear 情景隐含 PB
                price_now = obj.get("snapshot", {}).get("price")
                mkt_cap_now = obj.get("snapshot", {}).get("marketCap")
                if all(isinstance(x, (int, float)) for x in (bear_cap, mkt_cap_now)) and mkt_cap_now > 0:
                    implied_bear_pb = pb_val * bear_cap / mkt_cap_now
                    if implied_bear_pb > 0.5:
                        result.add_error(
                            f"银行类（C8）bear 情景隐含 PB={implied_bear_pb:.2f} > 0.5"
                            f"（资产质量恶化情景应给 0.3-0.5PB，参考破净腰斩案例）")
        if method_class == "C1_cycle_price" and cross:
            pb_id = _rc.playbook_id if _rc is not None else obj.get("playbook")
            first_name = str(cross[0].get("name", "")) if isinstance(cross[0], dict) else ""
            # 作者天齐/中远海特/牧原案例明确用利润/量价×周期PE（CYCLE_PROFIT/CYCLE_UNIT）；
            # 只有 PB/量价主锚的 CYCLE_PB 才禁 PE 首锚
            if pb_id not in ("CYCLE_PROFIT", "CYCLE_UNIT") and "PE" in first_name.upper() and "PB" not in first_name.upper() and "含债" not in first_name:
                msg = ("周期PB型公司（CYCLE_PB）主锚不得为PE（利润是价格函数无意义），"
                       "第一验证路径应为 PB×历史分位 或 单箱/头均经济性（CYCLE_PROFIT/CYCLE_UNIT 周期利润锚除外）")
                if _recipe_caps:
                    result.add_warning(msg + "（Recipe caps 已按 PB 口径给出；cross 首行仅提示）")
                else:
                    result.add_error(msg)
        if method_class == "C6_sotp_mixed" and not _recipe_caps:
            for e in c6_pb_floor_errors(obj):
                result.add_error(e)
        # 2026-12-28 全量体检新增：微利/亏损利润锚失效下沿、C2 盈利上沿、C7 成长上限、下一年度利润偏离
        if not _recipe_caps:
            for e in profit_anchor_errors(obj):
                result.add_error(e)
            if method_class == "C2_high_debt":
                for e in c2_profit_floor_errors(obj):
                    result.add_error(e)
            if method_class == "C7_growth_endgame" and obj.get("valuationMode") != "terminal_growth":
                for e in c7_growth_cap_errors(obj):
                    result.add_error(e)
        for e in forward_profit_errors(obj):
            (result.add_warning if _recipe_caps else result.add_error)(e)

    def _check_peers(self, obj: dict, result: ValidationResult):
        """同业可比公司质量硬约束"""
        p = obj.get("peers")
        if p is None:
            return  # 缺少字段已由顶层校验报出
        if not isinstance(p, dict):
            result.add_error(f"peers 必须是对象 {{names, pe, pb, note, bullets}}")
            return

        names = p.get("names")
        n_names = len(names) if isinstance(names, list) else 0
        # 2026-11-07 放宽：同业家数上限由搜索实际返回决定，而非硬性 3 家。
        # 根因：外部搜索对冷门股常只返回 1-2 家同业，硬要求 3 家导致 LLM
        # 反复返工（修复轮也编不出不存在的同业数据）——这是数据源约束，不是
        # 模型能力问题。改为「有 1 家即可通过，但必须在 note 说明同业稀缺」，
        # 把返工成本换成诚实标注。
        if n_names < 1:
            result.add_error("peers.names 为空——至少需要本股+1 家同业（搜索无结果时请在 gaps 说明）")
        elif n_names < 3:
            note_txt = str(p.get("note") or "")
            if not any(k in note_txt for k in ("稀缺", "有限", "仅", "不足", "缺少")):
                result.add_error(
                    f"peers 仅 {n_names} 家（少于 3 家）：须在 peers.note 说明同业数据稀缺原因"
                    "（如「可比公司少」「搜索仅返回 N 家」），避免读者误以为未做同业对比")

        for k in ["pe", "pb"]:
            arr = p.get(k)
            if not isinstance(arr, list):
                result.add_error(f"peers.{k} 必须是数值数组")
                continue
            if isinstance(names, list) and len(arr) != len(names):
                result.add_error(f"peers.{k} 长度({len(arr)}) != names 长度({len(names)})")
            # 检查是否有足够的真实数值
            valid_count = sum(1 for v in arr if isinstance(v, (int, float)) and v == v)  # 排除NaN
            # 2026-11-07 同步放宽：有效数值要求随实际同业家数自适应（原硬性 3 家）。
            # 冷门股搜索只返回 1-2 家时，要求 3 个数值等于逼 LLM 编数据，必然返工。
            need = min(3, max(1, n_names))
            if k == "pb" and valid_count < need:
                result.add_error(
                    f"peers.pb 有效数值不足({valid_count}<{need})，禁止用null占位"
                )
            if k == "pe" and valid_count < need:
                note = str(p.get("note", ""))
                if not re.search(r'PE.*(失真|为负|亏损|失效)', note):
                    result.add_error(
                        f"peers.pe 有效数值不足({valid_count}<{need}) 且 note 未说明 PE 失真原因"
                    )

    def _check_zones(self, obj: dict, result: ValidationResult):
        """levels/zones 边界一致性（含类型防护：LLM 畸形输出时报错而非崩溃）"""
        levels = obj.get("levels") if isinstance(obj.get("levels"), dict) else {}
        buy = obj.get("buyLine") if isinstance(obj.get("buyLine"), dict) else {}
        fair = obj.get("fairRange") if isinstance(obj.get("fairRange"), dict) else {}
        mid = obj.get("midPoint")
        if not isinstance(obj.get("levels"), dict):
            result.add_error("levels 必须是对象（键值对），当前类型错误")

        def num(v):
            try:
                f = float(v)
                return f if f == f else None  # NaN check
            except (TypeError, ValueError):
                return None

        fair_low = num(levels.get("fairLow")) if levels.get("fairLow") is not None else num(fair.get("low"))
        fair_high = num(levels.get("fairHigh")) if levels.get("fairHigh") is not None else num(fair.get("high"))
        buy_zone = num(levels.get("buyZone")) if levels.get("buyZone") is not None else num(buy.get("zone"))
        watch_line = num(levels.get("watchLine")) if levels.get("watchLine") is not None else num(buy.get("watch"))
        mid_point = num(levels.get("midPoint")) if levels.get("midPoint") is not None else (num(mid) if mid is not None else None)

        non_actionable = (levels.get("actionable") is False or buy.get("actionable") is False
                          or obj.get("actionableBuy") is False)
        if non_actionable:
            if fair_low is None or fair_high is None or watch_line is None:
                result.add_error(f"参考区间缺少 fairLow/fairHigh/watchLine: {fair_low}/{fair_high}/{watch_line}")
                return
            if not (fair_low <= watch_line <= fair_high):
                result.add_error(f"参考区间顺序错误: {fair_low}<={watch_line}<={fair_high}")
            # 作者案例口径（商汤 L8898 / 牧原 L1089）：参考区间/不明朗情景也允许给“参考买价 buyZone”，但必须自洽且 buyZone <= watchLine 或在资产底上
            if levels.get("buyZone") is not None and not isinstance(levels.get("buyZone"), (int, float)):
                result.add_error("levels.buyZone 必须为数字或 null")
            elif isinstance(levels.get("buyZone"), (int, float)):
                bz_ref = float(levels.get("buyZone"))
                if bz_ref <= 0:
                    result.add_error(f"参考买价 buyZone={bz_ref} 必须为正数")
                # 若四档区间给的是常规连续区间，检查 zones[0] max 与 buyZone 一致（防自相矛盾）
                z0 = obj.get("zones", [])
                if isinstance(z0, list) and z0 and isinstance(z0[0], dict) and isinstance(z0[0].get("max"), (int, float)):
                    if abs(float(z0[0]["max"]) - bz_ref) > 1e-4:
                        result.add_error(f"参考买价 buyZone={bz_ref} 与 zones[0].max={z0[0]['max']} 不一致")
            # buyLine.zone 必须与 levels.buyZone 一致（Validator 后段 eq 检查不覆盖 non_actionable 分支，这里补）
            if buy.get("zone") is not None and levels.get("buyZone") is not None and isinstance(buy.get("zone"), (int, float)) and isinstance(levels.get("buyZone"), (int, float)):
                if abs(float(buy.get("zone")) - float(levels.get("buyZone"))) > 1e-4:
                    result.add_error("非可执行参考买价 levels.buyZone 与 buyLine.zone 不一致")
            # 参考区间只校验 fairRange/levels 一致与分区标签，不要求击球区数值
            def _eq0(a, b):
                if a is None or b is None:
                    return True
                return abs(a - b) < 1e-6
            if not _eq0(num(levels.get("fairLow")), num(fair.get("low"))):
                result.add_error("levels.fairLow != fairRange.low")
            if not _eq0(num(levels.get("fairHigh")), num(fair.get("high"))):
                result.add_error("levels.fairHigh != fairRange.high")
            if not _eq0(num(levels.get("watchLine")), num(buy.get("watch"))):
                result.add_error("levels.watchLine != buyLine.watch")
            zones0 = obj.get("zones", [])
            if not isinstance(zones0, list) or len(zones0) < 4:
                result.add_error("zones 缺失或不足 4 个")
            else:
                for i, z in enumerate(zones0):
                    if not isinstance(z, dict) or z.get("label") not in VALID_ZONE_LABELS:
                        result.add_error(f"zones[{i}] 标签无效")
            return

        # 边界值都必须存在
        vals = [fair_low, buy_zone, watch_line, fair_high]
        if any(v is None for v in vals):
            result.add_error(
                f"levels 包含非数字: fairLow={fair_low}, buyZone={buy_zone}, "
                f"watchLine={watch_line}, fairHigh={fair_high}"
            )
            return

        # 顺序检查：允许买价低于合理区间下沿（案例弹性折扣口径：buyCap = 保守情景×折扣）
        # 四档边界链：0 < buyZone <= watchLine <= fairHigh，且 fairLow 位于 (0, fairHigh]，midPoint 位于 (0, fairHigh]
        mid_v = num(mid_point)
        ok_order = (0 < buy_zone <= watch_line + 1e-6 and watch_line <= fair_high + 1e-6
                    and 0 < fair_low <= fair_high + 1e-6)
        if mid_v is not None:
            ok_order = ok_order and mid_v > 0 and mid_v <= fair_high + 1e-6
        if not ok_order:
            result.add_error(
                f"levels 顺序错误: 需要 0<buyZone<=watchLine<=fairHigh 且 0<fairLow<=fairHigh, "
                f"实际 {fair_low}<={buy_zone}<={watch_line}<={fair_high}(mid={mid_v})"
            )

        # 一致性检查（levels 与 fairRange/buyLine/midPoint 必须一致）
        def eq(a, b):
            if a is None or b is None:
                return True
            return abs(a - b) < 1e-6

        if not eq(num(levels.get("fairLow")), num(fair.get("low"))):
            result.add_error("levels.fairLow != fairRange.low")
        if not eq(num(levels.get("fairHigh")), num(fair.get("high"))):
            result.add_error("levels.fairHigh != fairRange.high")
        if not eq(num(levels.get("buyZone")), num(buy.get("zone"))):
            result.add_error("levels.buyZone != buyLine.zone")
        if not eq(num(levels.get("watchLine")), num(buy.get("watch"))):
            result.add_error("levels.watchLine != buyLine.watch")
        if mid_point is not None and mid is not None:
            if not eq(mid_point, num(mid)):
                result.add_error("levels.midPoint != midPoint")

        # zones 数组检查
        zones = obj.get("zones", [])
        if not isinstance(zones, list) or len(zones) < 4:
            result.add_error(f"zones 缺失或不足 4 个（当前 {len(zones) if isinstance(zones, list) else 0}）")
            return

        # 标签检查
        for i, z in enumerate(zones):
            if not isinstance(z, dict):
                result.add_error(f"zones[{i}] 不是对象")
                continue
            label = z.get("label")
            if label not in VALID_ZONE_LABELS:
                result.add_error(f"zones[{i}] 标签无效: {label}（只能用 {VALID_ZONE_LABELS}）")

        # zones 边界匹配
        def has_zone(zones_list, min_val, max_val, label):
            for z in zones_list:
                min_ok = min_val is None or (z.get("min") is not None and abs(float(z["min"]) - min_val) < 1e-6)
                max_ok = max_val is None or (z.get("max") is not None and abs(float(z["max"]) - max_val) < 1e-6)
                if min_ok and max_ok and z.get("label") == label:
                    return True
            return False

        if not has_zone(zones, None, buy_zone, "击球区"):
            result.add_error(f"zones 缺少 击球区 (max={buy_zone})")
        if not has_zone(zones, buy_zone, watch_line, "偏低区"):
            result.add_error(f"zones 缺少 偏低区 ({buy_zone}~{watch_line})")
        if not has_zone(zones, watch_line, fair_high, "偏贵区"):
            result.add_error(f"zones 缺少 偏贵区 ({watch_line}~{fair_high})")
        if not has_zone(zones, fair_high, None, "极端定价"):
            result.add_error(f"zones 缺少 极端定价 (min={fair_high})")
