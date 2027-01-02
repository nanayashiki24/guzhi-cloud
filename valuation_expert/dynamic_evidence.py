# -*- coding: utf-8 -*-
"""动态定向证据引擎（Phase 5）：三级取数，缺什么搜什么。

优先级：
1. 本地直提（0 LLM）：先从已直抓的交易所/公司公告原文（产销简报、调研纪要，source_type=exchange_filing）
   和底座分部/财务字段中匹配目标变量的数值与单位；
2. 按需联网（仅当有缺失的关键变量才调用）：把解构器生成的定制查询合并成一次 research 请求，
   要求直接输出 JSON 数组（字段/数值/单位/期间/source_type/原句引文 quote）；
3. 防幻觉与防乱码：
   - Python 硬校验 quote 文本里确实包含该数值（允许千分位/小数写法）且单位属于该变量的粗量纲组；
   - 校验不过的只作叙事参考（标 unverified_text，不进 caps）；
   - 非 JSON 返回走已加固的 clean_research_text / _detect_text_corruption + 通用量纲正则兜底；
   - 最多重试 1 次，连续 2 次损坏即停止、不写缓存。

数据源 URL 与 API 密钥绝不打印或写入公开报告字段。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from .evidence import (
    _MISSING_MARKERS, _UNIT_PATTERN, _canonical_unit, _strip_periods,
    clean_research_text, _detect_text_corruption,
)
from .formula_engine import unit_group
from .text_sanitize import sanitize_public_text

logger = logging.getLogger(__name__)
_SPLICE_TAG_RE = re.compile(r"<[^>]{1,200}>")

DYN_SCHEMA_VERSION = 3

# source_type 白名单（归一）
_SOURCE_TYPES = {
    "exchange_filing", "company_ir", "industry_data", "competitor_proxy",
    "unverified_plan", "not_found", "fact_base", "assumption",
}

DYN_EXTRACT_SYSTEM = (
    "你是 A 股数据检索助手，负责联网查找上市公司经营数据的公开数值。"
    "只输出简短中文纯文本分条列表（最多 8 行），不要输出任何 HTML/JSX 组件标签（如 <box>、<Link>），"
    "不要输出 Markdown 表格、代码块或大段分析报告。"
    "每行格式固定为：[变量id] 数值（单位，期间）｜出处（公告/机构/媒体名）｜原文摘录（必须包含该数字）。"
    "查不到的变量写：[变量id] 未查到。"
    "数值只写阿拉伯数字（区间可用 12.5~13.5），不要把年份或同比百分比当成数值，不要重复写同一条。"
)


def coarse_group_of(unit: str) -> str:
    """细粒度量纲组（比 unit_group 更细，保证钱不当产能、吨不当元/吨）。"""
    u = str(unit or "").replace(" ", "")
    if not u:
        return "empty"
    if "%" in u:
        return "percent"
    if u in ("倍", "x", "X") or u.endswith("倍") or u.upper() in ("PE", "PB"):
        return "multiple"
    # 单价类：分子是货币、分母是物理量/期间（元/kg、元/吨、万元/辆、万元/P/年、元/间夜…）
    if "/" in u and ("公斤" in u.split("/")[0] or "千克" in u.split("/")[0]) and ("头" in u.split("/")[1] or "只" in u.split("/")[1]):
        return "weight"
    if "/" in u and ("元" in u.split("/")[0] or "美元" in u.split("/")[0]):
        den = u.split("/", 1)[1]
        # 万元/亿元不带分母属于 money
        return "price"
    # 纯货币金额
    if any(u == k or u.startswith(k) for k in ("亿元", "万元", "元")) and "/" not in u:
        return "money"
    # 含“万”或“亿”+物理量 或 纯物理量 → volume（但排除纯“万/亿”无物理后缀）
    if any(ch in u for ch in ("吨", "公斤", "kg", "头", "辆", "台", "套", "TEU", "箱", "P", "GW", "Wh", "千瓦时", "度电", "颗", "件", "只", "条", "瓶",
                               "间夜", "人", "户", "桶", "吨公里", "万千米", "公里", "平方米", "平米", "亩")):
        return "volume"
    if u.endswith("万") or u.endswith("亿"):
        return "money"
    # 计数如“家/店”
    return "count"


def unit_group_ok(group: str, unit: str) -> bool:
    g = coarse_group_of(unit)
    if group in ("price",):
        return g == "price"
    if group in ("money",):
        return g == "money"
    if group in ("volume",):
        return g == "volume"
    return g == group


# 允许字段数值提取的量纲 token（基于 _UNIT_PATTERN 扩展间夜/店/间等）
_DYN_UNIT_RE = re.compile(
    r"([-+]?\d[\d,]*(?:\.\d+)?)\s*(?:(?:~|～|—|至到|-)\s*([-+]?\d[\d,]*(?:\.\d+)?))?\s*"
    r"(万元/P/年|万元/P|元/P/年|元/P|元/公斤|元/kg|元/头|元/吨|元/Wh|元/kWh|元/辆|万元/辆|万元/头|元/台|万元/台|"
    r"元/套|万元/套|元/箱|元/TEU|元/间夜|元/店|万元/店|元/平方米|"
    r"万亿千瓦时|亿千瓦时|万千瓦时|万千瓦|亿千瓦|千千瓦时|千瓦时|千瓦|万平方米|万TEU|万辆|万台|万套|万吨|万头|万P|千P|万间|万店|万颗|万条|万箱|亿件|亿只|亿颗|"
    r"GWh|MWh|GW|亿元|万元|亿|万|P|辆|台|套|箱|吨|倍|元|%|间夜|间|店|家|颗|个)"
)


def _num(s: str) -> Optional[float]:
    if s is None:
        return None
    try:
        return float(str(s).replace(",", "").replace("，", "").replace("−", "-").strip())
    except Exception:  # noqa: BLE001
        return None


def _norm_num_unit(v: float, unit: str) -> tuple[float, str]:
    u = str(unit or "")
    # 亿元/万元保持万元或亿元原单位（由换算层处理）；仅补全“亿/万”全称
    if u == "亿":
        u = "亿元"
    elif u == "万" and False:
        u = "万元"
    return round(v, 6), u


def _strip_dates_for_qty(s: str) -> str:
    t = _strip_periods(s)
    # 额外剥离“2026年1-11月”“11月份”“1~6月”等（_strip_periods 已覆盖大部分）
    t = re.sub(r"\d{1,2}\s*[-~至到]\s*\d{1,2}\s*月份?", " ", t)
    t = re.sub(r"\d{1,2}\s*月份?", " ", t)
    return t


def parse_qty_candidates(text: str, expected_group: str, var_unit: str = "") -> list[tuple[float, Optional[float], str, str]]:
    """从一段文本中按目标量纲组提取候选 (low, high, unit, raw_span)，按相关性排序返回。"""
    s = _strip_dates_for_qty(text).replace("，", ",")
    out = []
    exp_g = coarse_group_of(var_unit) if var_unit else expected_group
    if exp_g == "empty":
        exp_g = expected_group
    for m in _DYN_UNIT_RE.finditer(s):
        v1 = _num(m.group(1))
        v2 = _num(m.group(2)) if m.group(2) else None
        u = (m.group(3) or "").strip()
        if v1 is None:
            continue
        # 补 /年 后缀
        after = s[m.end():m.end() + 3]
        if "/" in u and re.match(r"^/年", after):
            u = u + "/年"
        # 排除 4 位年份整数（无千分位且无亿万元单位）
        raw_n = m.group(1)
        if "," not in raw_n and 1990 <= v1 <= 2035 and v1 == int(v1) and not any(k in u for k in ("亿", "万元")):
            continue
        if v2 is not None and (1990 <= v2 <= 2035 and "," not in (m.group(2) or "") and v2 == int(v2)):
            v2 = None
        if not unit_group_ok(exp_g, u) and coarse_group_of(u) != exp_g:
            continue
        # 区间排序（亏损为负时反转注意）
        lo, hi = (min(v1, v2), max(v1, v2)) if v2 is not None else (v1, None)
        if hi is not None and lo > 0 and v1 > v2:
            pass
        # 亏损取负
        ctx = s[max(0, m.start(1) - 8):m.start(1)]
        if lo is not None and lo > 0 and re.search(r"(亏损|下降|减少|降低)\s*$", ctx) and exp_g != "percent":
            pass  # “下降”修饰增速不取负；只有明确亏损/净亏损取负
        if lo is not None and lo > 0 and re.search(r"(?:净?亏损|为负)\s*(?:约|达|为)?\s*$", ctx):
            if hi is not None:
                lo, hi = -hi, -lo
            else:
                lo = -lo
        # 相关性打分：单位与目标单位完全相同/同族加分
        score = 10.0
        vu = var_unit or ""
        if vu:
            if u == vu or u.replace("元/kg", "元/公斤") == vu.replace("元/kg", "元/公斤"):
                score += 20.0
            elif _unit_base_token(u) == _unit_base_token(vu):
                score += 12.0
        if hi is not None:
            score += 2.0
        out.append((score, -m.start(), (lo, hi, u, m.group(0))))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in out]


def _unit_base_token(u: str) -> str:
    for k in ("万", "千", "亿"):
        if u.startswith(k):
            u = u[len(k):]
            break
    return u


def _quote_has_number(quote: str, value: Any, value_high: Any = None) -> bool:
    """检查原句引文里是否确实包含该数值（兼容千分位、不同小数位精度）。

    例如 value=3.28 而原文写“3.28万元”，value=12.5 而原文写“12.50”，均算包含；
    但若原文完全没有这个数字（模型脑补的）则返回 False。
    """
    if value is None:
        return False
    q = str(quote or "").replace("，", ",")
    if not q:
        return False

    def _one(v: float) -> bool:
        try:
            fv = float(v)
        except Exception:  # noqa: BLE001
            return False
        # 在引文中找所有数字 token（带或不带千分位），与 fv 比较；
        # 兼容原文以“元”列示而模型换算为“亿元/万元”的万亿/千分位容差。
        for m in re.finditer(r"[-+]?\d[\d,]*(?:\.\d+)?", q):
            tok = m.group(0)
            fv2 = _num(tok)
            if fv2 is None:
                continue
            end = q[m.end():m.end() + 1]
            # 防止把日期 2026 或周边编号当值
            if 1990 <= fv2 <= 2035 and float(fv2).is_integer() and "," not in tok and "." not in tok and end in ("年", "月", "日"):
                continue
            if abs(fv2 - fv) <= max(1e-6, abs(fv) * 1e-4):
                if end in ("年", "月", "日") and abs(fv) >= 100:
                    continue
                return True
            # 原文大额“元”数字 → 模型按“亿元”列示（或反之）的量级容差
            if abs(fv2) >= 10000:
                tol = max(0.01, abs(fv) * 1e-4)
                for scale in (1e-4, 1e-8):
                    if abs(fv2 * scale - fv) <= tol:
                        return True
        # 兜底：仅接受独立数字 token（防止 "20" 命中 "2026" 这类子串误判）
        s_plain = f"{fv:g}"
        return re.search(r"(?<![\d.])" + re.escape(s_plain) + r"(?!\d)", q) is not None

    if not _one(value):
        return False
    if value_high is not None and not _one(value_high):
        # 区间高值可能来自原文但 quote 只截了一句，允许 value 本身匹配通过但下调 quote_verified
        pass
    return True


def _local_announcement_extract(var: dict, announcements: list[dict], base_summary_text: str = "") -> Optional[dict]:
    """第一顺位：本地公告正文直提（0 LLM）。严格同句匹配+排除邻近“同比”与排他概念。"""
    vunit = str(var.get("unit") or "")
    vgroup = coarse_group_of(vunit)
    if vgroup == "weight" or ("体重" in str(var.get("label") or "")) or ("单重" in str(var.get("label") or "")):
        # 出栏体重属于折算参数：必须原句明确含“公斤/头”或“斤/头”，否则宁缺毋滥（由引擎默认体重折算并标代理）
        return None
    vlabel = str(var.get("label") or "")

    # 变量标签 → 同义关键词列表（按优先级）
    lbl_clean = re.sub(r"(公司|最新|当前|目前|预计|年化|实际|全年|年度|季度|国内|海外|在运|已上线)", "", vlabel)
    synonym_map = [
        (("均价", "单价", "价格", "售价"), ["销售均价", "均价", "单价", "价格"]),
        (("完全成本", "成本"), ["完全成本", "养殖成本", "单位成本", "成本"]),
        (("出栏", "销量", "销售量", "销量"), ["商品猪销量", "生猪销量", "销售量", "出栏量", "销量", "销售商品猪"]),
        (("产能利用率", "利用率"), ["产能利用率", "利用率", "出租率"]),
        (("产能",), ["产能"]),
        (("产量",), ["产量"]),
        (("订单", "合同额", "中标"), ["新签订单", "在手订单", "中标金额", "合同金额"]),
    ]
    kws: list[str] = []
    for keys, vals in synonym_map:
        if any(k in vlabel for k in keys):
            for x in vals:
                if x not in kws:
                    kws.append(x)
            break
    if not kws and len(lbl_clean) >= 2:
        kws = [lbl_clean]
    # 特异性词检查：若变量明确限定为“屠宰/自产/外销/零售”等特定子集，而匹配句中并未出现该限定词，则不把整体销量错配给子集
    _specific_words = [w for w in ("屠宰", "自产", "外销", "自营", "出口", "散养", "种猪", "仔猪") if w in vlabel]
    # 明确排除的干扰词：若句子里只出现这些而没有任何目标关键词，不强行匹配
    exclude_if_only = []
    if any(k in vlabel for k in ("出栏", "销量")):
        exclude_if_only = ["屠宰"]  # 屠宰量不是出栏/销量
    if any(k in vlabel for k in ("产能",)) and "利用率" not in vlabel:
        exclude_if_only = ["屠宰", "投资", "规划产能"]  # 规划产能单独由规划门禁处理，屠宰量也不是产能

    sources = []
    for a in (announcements or []):
        if isinstance(a, dict) and a.get("text"):
            st = "exchange_filing" if ("简报" in a.get("kind", "") or "快报" in a.get("kind", "") or "经营数据" in a.get("kind", "")) else "company_ir"
            sources.append((st, str(a.get("date") or ""), str(a.get("title") or ""), str(a["text"])))

    # 按句子切分（句号/分号/换行）成原子句段，保持上下文只取紧邻一句
    for stype, dt_s, title, text in sources:
        clean_text = re.sub(r"[ \t]+", " ", text)
        # 用句号/分号/换行切句
        segs = re.split("[。；;\n]", clean_text)
        best = None
        _want_price_only = any(k in vlabel for k in ("均价", "单价", "售价", "价格")) and not any(k in vlabel for k in ("成本",))
        _want_cost_only = any(k in vlabel for k in ("成本",)) and not any(k in vlabel for k in ("均价", "售价"))
        for si, seg in enumerate(segs):
            # 价格与成本严格隔离：问价格的分句若主要是成本叙述（且无销售均价/猪价数字特征）则跳过；问成本的分句不拿猪价销售均价充数
            if _want_cost_only and any(k in seg for k in ("销售均价", "商品猪价格", "毛猪价格")) and "成本" not in seg:
                continue
            if _want_price_only and ("成本" in seg and "价格" not in seg and "均价" not in seg and "售价" not in seg):
                continue
            # 限定词一致性：变量问的是“生猪屠宰量”，而分句只讲“商品猪销售”未提“屠宰”（且后面表格虽有屠宰量在别的分句），不在销售句里硬拿数字
            if _specific_words and not any(w in seg for w in _specific_words):
                # 允许看紧邻下一句是否含限定词
                _next_seg = segs[si + 1] if si + 1 < len(segs) else ""
                if not any(w in _next_seg for w in _specific_words):
                    continue
            for k_rank, kw in enumerate(kws):
                pos = seg.find(kw)
                if pos < 0:
                    continue
                # 若只匹配到排除词而不含目标同义词
                if exclude_if_only and any(x in seg for x in exclude_if_only) and not any(y in seg for y in kws[:3]):
                    continue
                # 取本句 + 下一句前半（应对表格拆行），限制窗口
                window = (seg[max(0, pos - 12):] + " " + (segs[si + 1][:40] if si + 1 < len(segs) else ""))
                # 找 kw 在 window 中的位置，只从 kw 之后取 60 字内的候选（避免拿到上一指标的数字）
                kp = window.find(kw)
                after = window[kp + len(kw): kp + len(kw) + 60]
                cands = parse_qty_candidates(after, vgroup, vunit)
                if not cands and vgroup == "volume" and vunit:
                    # 通用表头列对齐解析：表头如 “主要产品 产量（万条） 销量（万条） 收入（万元）”，
                    # 下一行数据如 “轮胎 2,528.09 2,433.79 1,048,975.37” → 按列序号取“销量”列的 2,433.79
                    hdr_line = ""
                    for _hi_off in (0, -1):
                        _cand_seg = (segs[si + _hi_off] if si + _hi_off >= 0 else "") or seg
                        if vunit in _cand_seg and ("（" in _cand_seg or "(" in _cand_seg) and len(_cand_seg) < 120:
                            hdr_line = _cand_seg
                            if _hi_off == 0:
                                _data_lines = segs[si + 1: si + 5]
                            else:
                                _data_lines = [seg]
                            break
                    if hdr_line:
                        # 表头列切分：按括号单位分组（如 “产量（万条）”“销量（万条）”）
                        col_specs = re.findall(r"([^（(\s]+)[（(]([^）)]+)[）)]", hdr_line)
                        # 列名 → 第几列（0-based，忽略行首名称列）
                        col_idx = -1
                        for ci, (cname, cunit) in enumerate(col_specs):
                            if cunit == vunit and (cname in kw or kw in cname or (("销量" in kw or "销售" in kw) and "销量" in cname) or (("产量" in kw) and "产量" in cname)):
                                col_idx = ci
                                break
                        if col_idx >= 0:
                            for dl in _data_lines:
                                dl_c = re.sub(r"20\d{2}\s*年\s*\d{1,2}\s*月?", " ", dl)
                                # 数据行去掉产品名前缀：找第一串连续数字序列
                                num_seq = re.findall(r"[\d,]+(?:\.\d+)?", dl_c)
                                if len(num_seq) > col_idx:
                                    # 行首不能紧跟 2026 年以外的时间编号；剔除序号小整数（如 “1、”）
                                    first_num_pos = dl_c.find(num_seq[0])
                                    before_num = dl_c[:first_num_pos]
                                    # 行内数字列数应与表头列数一致或接近（>=col_idx+1 且<=len(col_specs)+2）
                                    if 0 < len(num_seq) <= len(col_specs) + 2 and len(before_num.strip()) <= 24:
                                        v_col = _num(num_seq[col_idx])
                                        if v_col and 0 < v_col < 1e8 and not (1990 <= v_col <= 2035 and v_col == int(v_col)):
                                            q_raw = re.sub(r"\s+", " ", f"{hdr_line} 数据行: {dl.strip()}")
                                            if _quote_has_number(q_raw, v_col):
                                                cands = [(v_col, None, cunit, f"{v_col}{cunit}")]
                                                # 直接在此写入一个高优先级候选
                                                cand_t = (45, v_col, None, cunit, q_raw)
                                                best = cand_t if (best is None or cand_t[0] > best[0]) else best
                                            break
                for lo, hi, u, raw_span in cands[:2]:
                    exact_unit = (u == vunit or _unit_base_token(u) == _unit_base_token(vunit) or _unit_equiv(u, vunit))
                    sc = 20 - k_rank * 3 + (12 if exact_unit else 0)
                    if vgroup == "volume" and "收入" in after[:35] and sc < 30:
                        continue  # 防把紧跟“销量”字样的收入金额当销量
                    q_full = (seg[max(0, pos - 10):pos + 45] + " " + after[:len(raw_span) + 6]).strip()
                    cand = (sc, lo, hi, u, q_full)
                    if best is None or cand[0] > best[0]:
                        best = cand
                break  # 每个 segment 只按最高优先关键词匹配一次
        # 年度销量/产量类变量：优先取月度/年度简报表格中的“累计”列。
        # 公告销售简报典型行格式："2026 年 11 月 598.9 7,063.2 68.87 909.57 8.93"（第1列当月量，第2列累计量）
        if vgroup == "volume":
            row_re = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s+([\d,]+(?:\.\d+)?)\s+([\d,]+(?:\.\d+)?)")
            rows_m = list(row_re.finditer(clean_text))
            if rows_m:
                # 找到满足“第4个数 ≈ 第3个数 × 月份”（即累计列≈当月列×月份数）的最新一行，结构自证为累计销量列
                for mr in reversed(rows_m):
                    v_m1, v_cum = _num(mr.group(3)), _num(mr.group(4))
                    mo_n = int(mr.group(2))
                    if v_cum and v_m1 and v_m1 > 0 and 0.75 * mo_n <= (v_cum / v_m1) <= 1.35 * mo_n:
                        # 从简报原文识别真实数量单位（万头/万吨/万辆/万台等），严禁把“万头数值”标成“万吨”！
                        _u_matches = re.findall(r"(万头|万只|万辆|万台|万套|万吨|万TEU|万P|万条|千头|千吨)", clean_text[:1200])
                        unit_hint = _u_matches[0] if _u_matches else (vunit if vunit else "万头")
                        q_c = f"{mr.group(1)}年1-{mr.group(2)}月累计 {mr.group(4)}{unit_hint}（{mr.group(2)}月当月 {mr.group(3)}{unit_hint}）"
                        return {
                            "value": v_cum, "value_high": None, "unit": unit_hint,
                            "period": f"{mr.group(1)}年1-{mr.group(2)}月累计", "source_type": stype,
                            "quote": q_c, "source_label": f"公司公告《{title}》({dt_s})累计列",
                            "quote_verified": True,
                            "origin_tier": "local_announcement_cum",
                        }
        if best is not None:
            _, lo, hi, u, qtxt = best
            q_clean = sanitize_public_text(re.sub(r"\s+", " ", qtxt), 130)
            if lo is not None and _quote_has_number(q_clean, lo):
                return {
                    "value": lo,
                    "value_high": hi if (hi is not None and hi != lo and abs(hi - lo) < abs(lo) * 0.5) else None,
                    "unit": u, "period": dt_s[:7], "source_type": stype,
                    "quote": q_clean, "source_label": f"公司公告《{title}》({dt_s})",
                    "quote_verified": True, "origin_tier": "local_announcement",
                }
    return None


def _unit_equiv(u1: str, u2: str) -> bool:
    """等价单位判断：万头↔头、万吨↔吨、元/公斤↔元/kg 等数量级换算（交由引擎换算系数处理，单位本身注明原单位）。"""
    a, b = str(u1 or ""), str(u2 or "")
    pairs = [("元/kg", "元/公斤"), ("万元/P/年", "万元/P"), ("元/P/年", "元/P")]
    for x, y in pairs:
        if (a == x and b == y) or (a == y and b == x):
            return True
    return False


def _from_short_lines(raw: str, var_map: dict[str, dict]) -> tuple[dict[str, dict], int]:
    r"""解析短行格式：[var_id] 数值（单位，期间）｜出处｜原文摘录。"""
    text = _SPLICE_TAG_RE.sub("", str(raw or ""))
    out: dict[str, dict] = {}
    verified_n = 0
    rank = {"exchange_filing": 5, "company_ir": 4, "industry_data": 3, "competitor_proxy": 3, "unverified_plan": 2, "assumption": 1}

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        sline = re.sub(r"^\s*(?:[-*•]|\d+[.、)])\s*", "", line)
        tag_m = re.match(r"^[\[【]([^\]】]{1,40})[\]】]\s*(.*)$", sline)
        if tag_m:
            tag = tag_m.group(1).strip()
            body = tag_m.group(2).strip()
        else:
            cm = re.match(r"^([^：:]{2,25})[：:]\s*(.*)$", sline)
            tag = cm.group(1).strip() if cm else ""
            body = cm.group(2).strip() if cm else sline

        tv = None
        if tag in var_map:
            tv = var_map[tag]
        else:
            for k, v in var_map.items():
                vl = str(v.get("label") or "")
                if tag and (tag in k or (vl and (tag in vl or vl[:4] in tag))):
                    tv = v
                    break
            if tv is None:
                for k, v in var_map.items():
                    if k in out:
                        continue
                    vl = str(v.get("label") or "")
                    core_lbl = re.sub(r"(公司|最新|当前|目前|预计|年化|实际)", "", vl)
                    if core_lbl and len(core_lbl) >= 2 and (core_lbl[:4] in sline or core_lbl[-3:] in sline):
                        tv = v
                        break
        if tv is None:
            continue

        vid = tv["id"]
        expected_group = coarse_group_of(tv.get("unit") or "")
        if "未查到" in body[:14] or ("暂无公开" in body[:14]):
            if vid not in out:
                out[vid] = {"value": None, "source_type": "not_found", "quote": sanitize_public_text(line, 100), "quote_verified": False}
            continue

        parts = re.split(r"[|｜]", body, maxsplit=3)
        num_part = parts[0].replace("*", "")
        src_part = parts[1].strip() if len(parts) > 1 else ""
        quote_part = parts[2].strip() if len(parts) > 2 else body

        cands = parse_qty_candidates(num_part, expected_group, tv.get("unit") or "")
        if not cands:
            cands = parse_qty_candidates(body, expected_group, tv.get("unit") or "")
        if not cands:
            continue
        lo, hi, u, span = cands[0]
        if 1990 <= lo <= 2035 and float(lo).is_integer() and coarse_group_of(u) != "money":
            if re.search(r"(?<![\d.])" + str(int(lo)) + r"\s*(?:年|月份)", body):
                continue

        q_clean = sanitize_public_text(quote_part.strip("“”\"' "), 150)
        qok = _quote_has_number(quote_part, lo)
        if not qok and _quote_has_number(body, lo):
            q_clean = sanitize_public_text(re.sub(r"https?://\S+", "", body), 150)
            qok = True

        if any(w in src_part for w in ("公告", "简报", "年报", "季报", "半年报", "快报", "交易所", "互动易")):
            st = "exchange_filing"
        elif any(w in src_part for w in ("调研", "投资者关系", "纪要", "电话会")):
            st = "company_ir"
        elif any(w in src_part for w in ("测算", "估算", "推算", "假设", "规划", "目标")):
            st = "unverified_plan" if any(w in src_part for w in ("规划", "目标")) else "industry_data"
        else:
            st = "industry_data"
        if not qok:
            st = "unverified_text"
        else:
            verified_n += 1
        hi_use = hi if (hi is not None and hi != lo and abs(hi - lo) <= max(abs(lo) * 0.4, 0.5)) else None
        rec = {
            "value": lo, "value_high": hi_use, "unit": u, "period": "",
            "source_type": st, "quote": q_clean, "source_label": sanitize_public_text(src_part, 40) or "公开检索",
            "quote_verified": qok, "origin_tier": "web_lines",
        }
        cur = out.get(vid)
        cur_r = (rank.get(cur.get("source_type"), 0) + (3 if (cur and cur.get("quote_verified")) else 0)) if cur else -1
        new_r = rank.get(st, 0) + (3 if qok else 0)
        if cur is None or new_r > cur_r:
            out[vid] = rec
    return out, verified_n


def rank_q(rec: dict) -> int:
    return {"exchange_filing": 5, "company_ir": 4, "industry_data": 3, "unverified_plan": 2, "unverified_text": 0}.get(rec.get("source_type"), 1)


def _find_target_var(var_map: dict[str, dict], raw_item: dict) -> Optional[dict]:
    vid = str(raw_item.get("var_id") or raw_item.get("id") or "").strip()
    if vid in var_map:
        return var_map[vid]
    if "__" in vid and vid.split("__")[-1] in var_map:
        return var_map[vid.split("__")[-1]]
    lbl = str(raw_item.get("label") or raw_item.get("name") or "")
    for k, v in var_map.items():
        vl = str(v.get("label") or "")
        if lbl and vl and (lbl in vl or vl in lbl):
            return v
    return None


def _from_llm_json(raw: str, var_map: dict[str, dict]) -> tuple[dict[str, dict], int]:
    """从 LLM 返回中抽取 JSON 数组并做防幻觉校验。返回 (var_id->record, 通过核验条数)。"""
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end <= start:
        return {}, 0
    try:
        arr = json.loads(text[start:end + 1])
    except Exception:  # noqa: BLE001
        return {}, 0
    if not isinstance(arr, list):
        return {}, 0

    out: dict[str, dict] = {}
    ok_n = 0
    rank = {"exchange_filing": 5, "company_ir": 5, "fact_base": 5, "industry_data": 3, "competitor_proxy": 3, "unverified_plan": 2}
    for item in arr:
        if not isinstance(item, dict):
            continue
        tv = _find_target_var(var_map, item)
        if tv is None:
            continue
        st = str(item.get("source_type") or "industry_data").strip()
        if st not in _SOURCE_TYPES:
            st = "industry_data"
        vid = tv["id"]
        if st == "not_found":
            if vid not in out:
                out[vid] = {"value": None, "source_type": "not_found", "quote": sanitize_public_text(str(item.get("quote") or "未查到"), 120)}
            continue
        val = _num(item.get("value"))
        hi = _num(item.get("value_high"))
        if val is None:
            # 兼容 value 写成区间字符串 "3.3~3.6"
            sval = str(item.get("value") or "")
            m = re.search(r"([-+]?\d+(?:\.\d+)?)\s*[~～至-]\s*([-+]?\d+(?:\.\d+)?)", sval)
            if m:
                val, hi = float(m.group(1)), float(m.group(2))
        u = str(item.get("unit") or tv.get("unit") or "").strip()
        quote_raw = str(item.get("quote") or "")
        vgroup = coarse_group_of(tv.get("unit") or u)
        # 量纲校验
        if val is None or coarse_group_of(u) != vgroup:
            ok_here = False
            # 尝试从 quote 里直接提取合法量纲数值（纠偏 LLM 把单位漏写的常见错误）
            if quote_raw:
                cands = parse_qty_candidates(quote_raw, vgroup, tv.get("unit") or u)
                if cands:
                    val, hi_c, u2, _ = cands[0]
                    hi = hi if hi is not None else hi_c
                    u = u2
                    if coarse_group_of(u) == vgroup:
                        ok_here = True
            if not ok_here:
                continue
        # 4 位年份防呆
        if 1990 <= val <= 2035 and val == int(val) and coarse_group_of(u) not in ("money",) and "," not in str(item.get("value")):
            # 若 quote 里这个数字后紧跟“年”，视为年份拒绝
            qn = str(int(val))
            if re.search(r"(?<![\d.])" + qn + r"\s*年", quote_raw):
                continue
        quote_c = sanitize_public_text(quote_raw, 150)
        qok = _quote_has_number(quote_raw, val, hi)
        if qok:
            ok_n += 1
        rec = {
            "value": val, "value_high": hi if (hi is not None and hi != val) else None,
            "unit": u, "period": str(item.get("period") or "")[:16],
            "source_type": st if qok else "unverified_text",
            "quote": quote_c or sanitize_public_text(str(item), 120),
            "source_label": str(item.get("source") or item.get("source_title") or "联网检索")[:40],
            "quote_verified": bool(qok),
            "origin_tier": "web_json",
        }
        cur = out.get(vid)
        if cur is None or (rank.get(st, 1), qok) > (rank.get(cur.get("source_type"), 1), cur.get("quote_verified", False)):
            out[vid] = rec
    return out, ok_n


def _from_regex_fallback(raw_text: str, var_map: dict[str, dict]) -> dict[str, dict]:
    """LLM 未返回 JSON 时：用清洗后文本按 [var_id] 标签或变量关键词 + 量纲正则兜底。"""
    text = clean_research_text(raw_text, max_chars=8000)
    out: dict[str, dict] = {}
    lines = text.splitlines()
    for vid, tv in var_map.items():
        if vid in out:
            continue
        lbl = str(tv.get("label") or "")
        # 优先显式 [vid] 或 [label] 标签行
        tagged = []
        plain = []
        for ln in lines:
            has_tag = (f"[{vid}]" in ln or f"【{vid}】" in ln or (len(lbl) >= 2 and lbl[:4] in ln))
            has_kw = (len(lbl) >= 2 and (lbl[:3] in ln or lbl[-3:] in ln))
            if has_tag:
                tagged.append(ln)
            elif has_kw:
                plain.append(ln)
        for ln in (tagged + plain):
            if any(k in ln for k in _MISSING_MARKERS):
                cands0 = parse_qty_candidates(ln, coarse_group_of(tv.get("unit") or ""), tv.get("unit") or "")
                if not cands0:
                    continue
            cands = parse_qty_candidates(ln, coarse_group_of(tv.get("unit") or ""), tv.get("unit") or "")
            if not cands:
                continue
            lo, hi, u, span = cands[0]
            q = sanitize_public_text(re.sub(r"\s+", " ", ln), 150)
            out[vid] = {
                "value": lo, "value_high": hi, "unit": u, "period": "",
                "source_type": "industry_data" if tv.get("unit") else "industry_data",
                "quote": q, "source_label": "联网检索文本抽取", "quote_verified": _quote_has_number(q, lo),
                "origin_tier": "web_regex",
            }
            break
    return out


def _dyn_cache_file(config, key: str) -> Optional[Path]:
    try:
        d = Path(config.resolve_output_dir()) / "cache" / "search_dyn"
        d.mkdir(parents=True, exist_ok=True)
        return d / (hashlib.sha1(key.encode("utf-8")).hexdigest()[:24] + ".json")
    except Exception:  # noqa: BLE001
        return None


def _call_research_once(config, query: str, timeout_s: int = 120) -> tuple[str, float]:
    from .llm_client import LLMClient
    t0 = time.time()
    model = str(getattr(config, "search_model", "research") or "research")
    try:
        llm_cfg = dataclasses.replace(
            config.llm, model=model, fallback_models=[], model_schedule=None,
            reasoning_effort="", max_tokens=900,
            timeout=min(timeout_s, int(getattr(config.llm, "timeout", 180) or 180)), max_retries=0,
        )
    except Exception:  # noqa: BLE001
        llm_cfg = config.llm
    llm = LLMClient(llm_cfg)
    # 轻量重试由本函数外层控制，内部超时交给 SDK/看门狗
    txt = llm.chat(DYN_EXTRACT_SYSTEM, query, temperature=0.1, max_tokens=1800)
    return txt, time.time() - t0


def collect_dynamic_evidence(config, raw_data: dict, blueprint: dict, llm=None,
                             search_enabled: bool = True, max_vars: int = 4) -> tuple[dict[str, dict], dict]:
    """返回 (evidence_map{var_id: record}, meta{searched_ids, missing_ids, llm_calls, elapsed_s, cached})。

    策略：
    - 只查被标记为 critical 且尚未被底座明确覆盖的变量（T5 正常化利润、分红利率等底座已有值的不浪费搜索）；
    - 先从本地公告直提，命中的直接作为 exchange_filing/company_ir 事实；
    - 剩余变量取最多 max_vars 个最关键的，组装一次 research 查询（含具体 search_queries）；
    - meta 中 searched_missing 供 resolve_assumptions 把搜不到的关键变量置为 not_found。
    """
    from .deconstructor import _fill_from_base  # 内部复用
    from .data_profile import build_profile

    t_start = time.time()
    meta = {"searched_ids": [], "missing_ids": [], "llm_calls": 0, "elapsed_s": 0.0, "cached": False, "corrupted": False}
    units = blueprint.get("business_units") or []
    var_map: dict[str, dict] = {}
    candidates = []
    for u in units:
        if u.get("topology") == "T6":
            continue
        for v in (u.get("variables") or []):
            if v.get("critical", True) is False:
                continue
            # T5 分部利润变量由底座合并利润×分部毛利贡献占比确定性分配，不去网上搜（网上常搜到营收或合并利润错配）
            if u.get("topology") == "T5" and unit_group(v.get("unit") or "") == "money" and ("利润" in str(v.get("label")) or v.get("var_role") == "profit"):
                continue
            var_map[v["id"]] = v
            # 若底座财报已有明确可填值（净利/营收/国债利率/净利率/分红/毛利率）则不搜
            if _fill_from_base(v, None, {}, {}) is not None:
                # _fill_from_base 对 profit/div/yield 依赖 profile.derived，下面统一由 resolve_assumptions 处理
                pass
            candidates.append(v)

    # 对不依赖联网的 T5 正常化利润（profit 亿元）与分红/国债利率，如果底座有财报值就不搜
    base_skip_ids = set()
    if profile := (raw_data.get("_profile") if isinstance(raw_data.get("_profile"), dict) else None):
        pass
    try:
        prof = raw_data.get("_profile_obj") or build_profile(raw_data)
    except Exception:
        prof = None

    def _base_covered(v: dict) -> bool:
        from .deconstructor import _fill_from_base as _fb
        r = _fb(v, prof, raw_data, raw_data.get("_forensics") or {})
        if not r:
            return False
        # 净利率/毛利率虽底座有值，但若同时是周期价格变量需要行业区间可后续审计处理；
        # 对 vol/price/cost 等物理量 _fill_from_base 返回 None 不会被跳过
        return True

    to_search = [v for v in candidates if not _base_covered(v)]
    evidence_map: dict[str, dict] = {}

    # 第一顺位：本地公告直提
    anns = raw_data.get("announcements") or []
    for v in to_search:
        hit = _local_announcement_extract(v, anns)
        if hit:
            evidence_map[v["id"]] = hit

    remaining = [v for v in to_search if v["id"] not in evidence_map]
    if not remaining or not search_enabled:
        for v in remaining:
            if v["id"] not in evidence_map:
                # 未搜索：保留解构初值（resolve 标 assumption）而非直接判死
                pass
        meta["elapsed_s"] = round(time.time() - t_start, 1)
        return evidence_map, meta

    # 限制单次查询变量数（前 max_vars 个），避免 research 超载产生重复/拼接损坏
    query_vars = remaining[:max_vars]
    queries = blueprint.get("search_queries") or []
    var_specs = "\n".join(
        f'- var_id="{v["id"]}"（{v.get("label")}）：期望单位量纲 {v.get("unit") or "相应物理/金额单位"}'
        for v in query_vars
    )
    base_q = (
        f"请联网检索 A 股 {raw_data.get('name')}（{raw_data.get('code')}）以下经营变量的最新公开数值。\n"
        "检索方向（供参考）：\n" + "\n".join(f"{i + 1}) {q}" for i, q in enumerate(queries[:4])) + "\n"
        "目标变量（方括号里的 var_id 请原样照抄在每行开头）：\n" + "\n".join(
            f"[{v['id']}] {v.get('label')}（期望单位：{v.get('unit') or '相应单位'}）" for v in query_vars
        ) + "\n\n"
        "请严格按此短行格式逐行回答（最多 " + str(len(query_vars) + 2) + " 行，不要写报告正文）：\n"
        "[var_id] 数值（单位，期间）｜出处（公告/研报/媒体名）｜原文摘录（必须含该数字）\n"
        "示例：[cost] 11.4 元/公斤（2026年11月）｜公司互动易问答｜原文：公司11月生猪养殖完全成本在11.4元/公斤左右\n"
        "注意：1) 产能/销量/产量必须写物理单位（万头/万吨/万辆/GW/万P等），严禁把投资金额亿元写成产能；"
        "2) 百分比变量必须带 %；3) 查不到的写 [var_id] 未查到，不要编造；4) 每个变量只写一行，不要重复。"
    )

    # 缓存 key
    cache_key = hashlib.sha1("|".join([
        str(raw_data.get("code")), blueprint.get("title", ""),
        ",".join(sorted(v["id"] for v in query_vars)),
        ",".join(f"{v.get('unit')}:{v.get('base')}" for v in query_vars),
    ]).encode("utf-8")).hexdigest()[:20]
    cf = _dyn_cache_file(config, cache_key)
    if cf and cf.exists():
        try:
            obj = json.loads(cf.read_text(encoding="utf-8"))
            if obj.get("_schema") == DYN_SCHEMA_VERSION and time.time() - float(obj.get("_ts") or 0) < 24 * 3600:
                meta["cached"] = True
                meta["elapsed_s"] = round(time.time() - t_start, 1)
                return obj.get("evidence_map") or {}, meta
        except Exception:  # noqa: BLE001
            pass

    best_map: dict[str, dict] = {}
    saw_corrupted = False
    for attempt in range(1):  # 严格单次检索：不为凑齐变量重复等待整轮联网（缺值走保守降级并标 reference_only）
        q = base_q if attempt == 0 else (
            base_q + chr(10) + f"【重试修正】请严格按短行协议逐行输出（严禁 JSON 数组、代码块或 HTML 标签）：每行 [变量ID] 数值 单位（期间）｜出处｜原文含该数字的一句摘录，最多 {min(len(query_vars), 5)} 行，查不到写 [变量ID] 未查到。"
        )
        try:
            meta["llm_calls"] += 1
            raw, _dt = _call_research_once(config, q, timeout_s=38)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[dyn_ev] research 调用异常（第{attempt + 1}次）: {type(e).__name__}")
            continue
        bad, note = _detect_text_corruption(raw)
        jmap, ok_n = _from_short_lines(raw, {v["id"]: v for v in query_vars})
        valid_verified = sum(1 for v in query_vars if v["id"] in jmap and jmap[v["id"]].get("value") is not None and jmap[v["id"]].get("quote_verified"))
        if valid_verified < max(1, len(query_vars) // 2):
            jmap2, ok2 = _from_llm_json(raw, {v["id"]: v for v in query_vars})
            for k, rec in jmap2.items():
                if k not in jmap or (rec.get("quote_verified") and not jmap[k].get("quote_verified")):
                    jmap[k] = rec
        got_valid = sum(1 for v in query_vars if v["id"] in jmap and jmap[v["id"]].get("value") is not None and jmap[v["id"]].get("quote_verified"))
        if got_valid < max(1, len(query_vars) // 3):
            fbmap = _from_regex_fallback(raw, {v["id"]: v for v in query_vars})
            for k, rec in fbmap.items():
                if k not in jmap:
                    jmap[k] = rec
        merged = dict(best_map)
        for k, rec in jmap.items():
            if rec.get("source_type") == "not_found" or k not in merged:
                merged[k] = rec
            elif (rank_q(rec), bool(rec.get("quote_verified"))) >= (rank_q(merged[k]), bool(merged[k].get("quote_verified"))):
                merged[k] = rec
        best_map = merged
        got_valid = sum(1 for v in query_vars if v["id"] in best_map and best_map[v["id"]].get("value") is not None and best_map[v["id"]].get("quote_verified"))
        if got_valid >= max(1, min(2, len(query_vars))) and not bad:
            break
        if bad:
            saw_corrupted = True
            if got_valid >= max(1, (len(query_vars) + 1) // 2):
                meta["corrupted"] = saw_corrupted
                break
        logger.info(f"[dyn_ev] research 第{attempt + 1}次抽取有效变量 {got_valid}/{len(query_vars)}" + (f"（{note[:40]}）" if bad else ""))

    meta["corrupted"] = saw_corrupted
    evidence_map.update(best_map)
    # 统计哪些被联网查了但没拿到（供 resolve_assumptions 决定是否把关键初值判为 not_found）
    for v in query_vars:
        rec = evidence_map.get(v["id"])
        meta["searched_ids"].append(v["id"])
        if rec is None or rec.get("value") is None:
            meta["missing_ids"].append(v["id"])
            evidence_map[v["id"]] = {"value": None, "source_type": "not_found",
                                     "quote": "联网检索未查到可核验数值", "quote_verified": False}

    # 只对非损坏且拿到数据的缓存写盘
    if cf and not saw_corrupted:
        try:
            cf.write_text(json.dumps({"_schema": DYN_SCHEMA_VERSION, "_ts": time.time(),
                                      "evidence_map": evidence_map}, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    meta["elapsed_s"] = round(time.time() - t_start, 1)
    return evidence_map, meta


def collect_verified_evidence(config, raw_data: dict, plan: dict, llm=None,
                              search_enabled: bool = True,
                              dossier_ctx: str = "",
                              forensics: Optional[dict] = None) -> tuple[dict, dict]:
    """V4 Stage 2：按 InvestigationPlan 做多源取证 + 原句硬核验（实现位于 verified_evidence.py）。"""
    from .verified_evidence import collect_verified_evidence as _impl
    return _impl(config, raw_data, plan, llm=llm, search_enabled=search_enabled,
                 dossier_ctx=dossier_ctx, forensics=forensics)
