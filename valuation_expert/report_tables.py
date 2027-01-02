# -*- coding: utf-8 -*-
"""定期报告三张黄金经营表 0-LLM 本地解析（产销量表 / 控股子公司盈亏表 / 受限资产表）。

纯函数设计：输入纯文本（定期报告正文片段、分页拼接文本或经营数据公告正文），输出结构化 dict。
- parse_volume_price_table(text)：产量/销量/库存量行 + 单位换算 + 压货信号（库存同比-销量同比≥35pp 且库存/销量≥20%）；
- parse_subsidiary_table(text)：子公司名称/持股比例/营收/净利润（自动识别万元/元并归一到亿元，抓亏损子公司拖累）；
- parse_restricted_cash(text)：受限货币资金金额（归一到亿元，供扣减虚假可用现金）；
- parse_report_tables(text)：汇总入口并附带核心实现均价（分部收入÷销量）。
"""
from __future__ import annotations

import math
import re
from typing import Any, Optional


_NUM_RE = r"([-+]?\d[\d,]*(?:\.\d+)?)"


def _to_float(s: Any) -> Optional[float]:
    try:
        v = float(str(s).replace(",", "").strip())
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _money_to_yi(val: Optional[float], unit_str: str) -> Optional[float]:
    if val is None:
        return None
    u = str(unit_str or "")
    if "亿" in u:
        return round(val, 4)
    if "百万" in u:
        return round(val / 100.0, 4)
    if "千万" in u:
        return round(val / 10.0, 4)
    if "万" in u:
        return round(val / 10000.0, 4)
    if "千" in u:
        return round(val / 100000.0, 4)
    # 纯元
    return round(val / 1e8, 6)


def _clean_lines(text: str) -> list[str]:
    lines = []
    for ln in str(text or "").splitlines():
        ln = re.sub(r"[ \t\u3000]+", " ", ln).strip()
        if ln:
            lines.append(ln)
    return lines


def _detect_unit_for_col(header_lines: list[str], col_idx: int, col_tokens: list[str]) -> tuple[str, str]:
    """从表头或列 token 中识别某一列的单位与量纲（万元/元/万吨/吨/万头/万条/% 等）。"""
    joined_h = " ".join(header_lines)
    # 明确括号单位
    m_unit = re.search(r"[（(]([^（）()]{1,10})[)）]", col_tokens[col_idx] if col_idx < len(col_tokens) else "") or (
        re.finditer(r"[（(]([^（）()]{1,10})[)）]", joined_h)
    )
    if hasattr(m_unit, "group"):
        u = m_unit.group(1)
    else:
        u = ""
    return u, joined_h


_Q_UNIT_TOKENS = (
    "万千瓦时", "亿千瓦时", "千瓦时", "万度", "亿度",
    "万吨", "千吨", "吨", "万吨公里", "万米", "亿米", "米",
    "万头", "头", "万只", "只", "万辆", "辆", "万台", "台", "万套", "套",
    "万条", "条", "万片", "片", "万件", "件", "万个", "个", "万颗", "颗",
    "万平方米", "万平米", "平方米", "万间", "间", "万户", "户",
)


def parse_volume_price_table(text: str, max_rows: int = 8) -> list[dict]:
    """解析产销量情况表（兼容年报《产销量情况分析表》与季度经营数据公告表格）。"""
    lines = _clean_lines(text)
    out: list[dict] = []
    for i, ln in enumerate(lines):
        win = " ".join(lines[max(0, i - 1):min(len(lines), i + 2)])
        if not (("产量" in win or "生产量" in win) and ("销量" in win or "销售量" in win) and ("生产量" in win or "销售量" in win or "库存" in win or "产量（" in win or "产量(" in win)):
            continue
        hdr_win = " ".join(lines[i:min(len(lines), i + 3)])
        units_in_hdr = re.findall(r"[（(]([^（）()]{1,12})[)）]", hdr_win)
        q_unit_hdr = next((u for u in units_in_hdr if any(w in u for w in ("吨", "头", "条", "辆", "台", "P", "GW", "件", "公斤", "万", "千瓦时")) and "元" not in u), "")
        if not q_unit_hdr and "单位" in hdr_win:
            m_uh = re.search(r"单位[：:]\s*([\u4e00-\u9fa5A-Za-z0-9]{1,8})", hdr_win)
            if m_uh and m_uh.group(1) != "单位":
                q_unit_hdr = m_uh.group(1)

        for j in range(i + 1, min(len(lines), i + 14)):
            dl = lines[j]
            if any(w in dl for w in ("注：", "注:", "说明", "同比增减", "变动原因", "产销量情况")):
                if "主要产品" in dl or "产品名称" in dl:
                    continue
                continue
            if re.search(r"第[一二三四五六七八九十]+节|^\d+\s*/\s*\d+", dl):
                continue
            num_matches = list(re.finditer(r"[-+]?\d[\d,]*\.?\d*", dl))
            clean_vals = []
            for m in num_matches:
                raw_s = m.group(0)
                # 前导序号“1、”“（1）”“①”跳过
                pre2 = dl[max(0, m.start() - 2):m.start()]
                if m.end() < len(dl) and dl[m.end()] == "、" and m.start() < 8:
                    continue
                if ("（" in pre2 or "(" in pre2) and m.end() < len(dl) and dl[m.end()] in "）)":
                    continue
                if len(raw_s) == 4 and raw_s.startswith(("19", "20")) and ("年" in dl[m.end():m.end() + 1] or not pre2.strip()):
                    continue
                clean_vals.append((m.start(), m.end(), _to_float(raw_s), "%" in dl[m.end():m.end() + 2]))
            all_vals = [x for x in clean_vals if x[2] is not None]
            if len(all_vals) < 2:
                continue

            # 行级单位识别：名称与首个数字之间的“万千瓦时/万吨/吨...”优先于表头缺省
            name_raw = dl[:all_vals[0][0]].strip()
            row_unit = ""
            for tok in _Q_UNIT_TOKENS:
                if name_raw.endswith(tok) or (tok in name_raw[-7:] and len(name_raw) >= len(tok)):
                    idx_u = name_raw.rfind(tok)
                    if idx_u >= len(name_raw) - len(tok) - 2:
                        row_unit = tok
                        name_raw = name_raw[:idx_u].strip()
                        break
            q_unit = row_unit or q_unit_hdr or "吨"

            # 同比/库存列区分：剔除括号%列后，按表头是否含“库存”与数值幅度判断
            non_inline_pct = [x for x in all_vals if not x[3]]
            inline_pcts = [x[2] for x in all_vals if x[3]]
            hdr_has_yoy = ("同比" in hdr_win or "增减" in hdr_win)
            hdr_has_inv = ("库存" in hdr_win)
            prod_v = non_inline_pct[0][2]
            sales_v = non_inline_pct[1][2]
            inv_v = None
            sales_yoy = None
            inv_yoy = None

            rest = non_inline_pct[2:]
            if inline_pcts:
                pct_pool = inline_pcts + [x[2] for x in rest]
                if len(pct_pool) >= 2:
                    sales_yoy = pct_pool[1] if "生产量比上年" in hdr_win or "产量比上年" in hdr_win or len(pct_pool) >= 3 else pct_pool[0]
                    if hdr_has_yoy and len(pct_pool) >= 3 and ("销售量比上年" in hdr_win or "销量比上年" in hdr_win or len(pct_pool) >= 3):
                        # 三同比列：产量/销量/库存
                        sales_yoy = pct_pool[1] if len(pct_pool) >= 3 else pct_pool[0]
                    if hdr_has_inv and len(pct_pool) >= 3:
                        inv_yoy = pct_pool[2]
                    # 若 rest 存在非%数字且属于前3个量列（产量/销量/库存）
                    if hdr_has_inv and len(non_inline_pct) >= 3 and abs(non_inline_pct[2][2]) > 100:
                        inv_v = non_inline_pct[2][2]
            else:
                if hdr_has_inv and hdr_has_yoy:
                    if len(rest) >= 4:
                        # 产销存 + 3 同比
                        inv_v = rest[0][2]
                        prod_yoy_v = rest[1][2]
                        sales_yoy = rest[2][2]
                        inv_yoy = rest[3][2]
                    elif len(rest) == 3 and all(abs(x[2]) < 200 for x in rest) and abs(prod_v) > 100 and abs(sales_v) > 100 and abs(rest[0][2]) < abs(prod_v) * 0.1:
                        # 产销 + 3 同比（库存列为空）
                        sales_yoy = rest[1][2]
                        inv_yoy = rest[2][2]
                    elif len(rest) == 3:
                        inv_v = rest[0][2]
                        sales_yoy = rest[1][2]
                        inv_yoy = rest[2][2]
                    elif len(rest) == 2:
                        # 两个尾数：若第 1 个像同比（绝对值较小且与第 2 个同量级）且无库存列数值，按产量/销量同比处理
                        if all(abs(x[2]) < 200 for x in rest) and (abs(prod_v) > 1000 or abs(rest[0][2]) < 100):
                            sales_yoy = rest[1][2]
                        else:
                            inv_v = rest[0][2]
                            sales_yoy = rest[1][2]
                    elif len(rest) == 1:
                        if abs(rest[0][2]) < 100 and abs(sales_v) > 100:
                            sales_yoy = rest[0][2]
                        else:
                            inv_v = rest[0][2]
                elif hdr_has_inv:
                    if rest:
                        inv_v = rest[0][2]
                elif hdr_has_yoy:
                    if len(rest) >= 2:
                        sales_yoy = rest[1][2]
                    elif len(rest) == 1:
                        sales_yoy = rest[0][2]

            # 赛轮式无括号带收入列（产量、销量、收入）：hdr 无库存且无同比，第 3 数为收入不是库存，保持 inv_v=None
            name_clean = re.sub(r"^[\d\.\、\s（）()]+", "", name_raw).strip()
            name_clean = re.sub(r"^(?:其中[:：]?|其中之?)", "", name_clean).strip()
            name_clean = re.sub(r"(合计|总计)$", "", name_clean).strip()
            if len(name_clean) < 2 or len(name_clean) > 24 or any(w in name_clean for w in ("产品名称", "主要产品", "行业名称", "单位")):
                continue
            pileup = False
            if sales_v and inv_v is not None and sales_v > 0 and inv_v > 0:
                inv_ratio = inv_v / sales_v
                if (inv_yoy is not None and sales_yoy is not None and (inv_yoy - sales_yoy) >= 35.0 and inv_ratio >= 0.20) or (inv_ratio >= 0.35):
                    pileup = True
            scale_to_base = 1e4 if "万" in q_unit else (1.0 if q_unit else 1e4)
            if "亿" in q_unit:
                scale_to_base = 1e8
            out.append({
                "item": name_clean[:16], "raw_unit": q_unit,
                "production": prod_v, "sales": sales_v, "inventory": inv_v,
                "sales_yoy_pct": sales_yoy, "inventory_yoy_pct": inv_yoy,
                "inventory_to_sales_ratio": round(inv_v / sales_v, 3) if (sales_v and inv_v is not None and inv_v > 0) else None,
                "inventory_pileup_flag": pileup,
                "sales_in_yi_base_units": round(sales_v * scale_to_base / 1e8, 6) if sales_v else None,
            })
            if len(out) >= max_rows:
                break
        if len(out) >= max_rows:
            break
    seen, dedup = set(), []
    for x in out:
        if x["item"] not in seen:
            seen.add(x["item"])
            dedup.append(x)
    return dedup


def parse_subsidiary_table(text: str, max_rows: int = 10) -> dict:
    """解析《主要控股参股公司分析》表：提取子公司持股/营收/净利，并还原亏损子公司对合并归母的拖累。"""
    lines = _clean_lines(text)
    subs: list[dict] = []
    start_idx = None
    for i, ln in enumerate(lines):
        if "主要控股参股公司" in ln or ("子公司名称" in ln and ("净利润" in ln or "营业收入" in ln)):
            start_idx = i
            break
    search_lines = lines[start_idx:start_idx + 60] if start_idx is not None else lines
    # 先识别表格默认单位（万元/元/亿元）
    ctx_hdr = " ".join(search_lines[:12])
    money_unit = "万元" if "万元" in ctx_hdr else ("元" if re.search(r"单位[：:]\s*元", ctx_hdr) else "亿元")
    for i, ln in enumerate(search_lines):
        # 公司名通常含“公司”或“有限/集团”
        m_co = re.search(r"([\u4e00-\u9fa5A-Za-z0-9（）()]{4,32}?(?:有限公司|股份有限公司|集团|公司|LLC|Inc\.))", ln)
        if not m_co:
            continue
        nm = m_co.group(1)
        if any(w in nm for w in ("本公司", "上市公司", "母公司")):
            continue
        # 提取本行及拼接下一行（PDF 文本常把同一公司行拆成两行）的数字
        joined_row = ln + " " + (search_lines[i + 1] if i + 1 < len(search_lines) else "")
        after_name = joined_row[m_co.end():]
        # 百分比持股比例
        pct_m = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", after_name)
        hold_pct = _to_float(pct_m.group(1)) if pct_m else None
        # 剥离带%的比率后剩余数字（注册资本、总资产、净资产、营业收入、营业利润、净利润）
        after_clean = re.sub(r"[-+]?\d[\d,]*\.?\d*\s*%", " ", after_name)
        # 去除“元/万元”文字后抽数
        raw_nums = []
        for _m in re.finditer(r"[-+]?\d[\d,]*\.\d+|[-+]?\d[\d,]{2,}", after_clean):
            _val = _to_float(_m.group(0))
            if _val is None:
                continue
            _tail = after_clean[_m.end():_m.end() + 1]
            if _tail in ("年", "月", "日") and 1990 <= _val <= 2035 and abs(_val - round(_val)) < 1e-9:
                continue
            raw_nums.append(_val)
        if len(raw_nums) < 2:
            continue
        # 标准列顺序：注册资本, 总资产, 净资产, 营业收入, 营业利润, 净利润（或 注册资本, 总资产, 净资产, 净利润）
        rev_yi = np_yi = None
        # 看原行是否每格带“万元”标注
        if "万元" in after_name or "元" in after_name:
            cells = re.findall(r"([-+]?\d[\d,]*\.?\d+)\s*(亿元|万元|万|元)", after_name)
            vals_yi = [_money_to_yi(_to_float(c[0]), c[1]) for c in cells]
            vals_yi = [v for v in vals_yi if v is not None]
        else:
            vals_yi = [_money_to_yi(v, money_unit) for v in raw_nums]
        vals_yi = [v for v in vals_yi if v is not None]
        if not vals_yi:
            continue
        if len(vals_yi) >= 6:
            rev_yi, np_yi = vals_yi[3], vals_yi[5]
        elif len(vals_yi) == 5:
            rev_yi, np_yi = vals_yi[2], vals_yi[4]
        elif len(vals_yi) == 4:
            rev_yi, np_yi = vals_yi[1], vals_yi[3]
        elif len(vals_yi) == 3:
            rev_yi, np_yi = vals_yi[0], vals_yi[2]
        else:
            np_yi = vals_yi[-1]
        # 合理性过滤：子公司营收/净利不应离谱（单个超 10 万亿视为解析错位）
        if np_yi is not None and abs(np_yi) > 50000:
            continue
        if rev_yi is not None and abs(rev_yi) > 200000:
            continue
        if hold_pct is None and rev_yi is not None and np_yi is not None:
            if (1990 <= abs(rev_yi) <= 2035 and abs(rev_yi) == int(abs(rev_yi))
                    and 1990 <= abs(np_yi) <= 2035 and abs(np_yi) == int(abs(np_yi))):
                continue
        subs.append({
            "name": nm[:24], "holding_pct": hold_pct, "revenue_yi": rev_yi, "net_profit_yi": round(np_yi, 3) if np_yi is not None else None,
        })
        if len(subs) >= max_rows:
            break
    # 汇总亏损子公司拖累（负净利×持股比例，未披露持股按 80% 归属折算）
    loss_drag = 0.0
    loss_items = []
    for s in subs:
        np_v = s.get("net_profit_yi")
        if np_v is not None and np_v < 0:
            own = (s.get("holding_pct") / 100.0) if s.get("holding_pct") else 0.8
            loss_drag += np_v * own
            loss_items.append({"name": s["name"], "net_profit_yi": np_v, "parent_drag_yi": round(np_v * own, 3)})
    loss_drag = round(loss_drag, 3)
    bridge_items = []
    if loss_drag < -0.5 and loss_items:
        bridge_items.append({
            "id": "b_sub_loss", "label": "亏损子公司权益拖累", "low": round(loss_drag * 0.8, 3), "base": loss_drag, "high": round(loss_drag * 1.2, 3),
            "sign": -1, "source_type": "assumption",
        })
    return {"subsidiaries": subs, "loss_drag_parent_yi": loss_drag, "loss_subsidiaries": loss_items, "bridge_items": bridge_items}


def parse_restricted_cash(text: str) -> Optional[dict]:
    """从受限资产段落提取受限货币资金/保证金金额（亿元）。"""
    s = str(text or "")
    idx = s.find("所有权或使用权受到限制的资产")
    if idx < 0:
        idx = s.find("受限资产")
    if idx < 0:
        idx = s.find("使用受限")
    if idx < 0:
        return None
    seg = s[idx:idx + 1800]
    _hdr_u = "万元" if "万元" in seg[:400] else ("亿元" if "亿元" in seg[:400] else "元")
    m = re.search(r"(?:货币资金|保证金|定期存款)[^\n]{0,40}?" + _NUM_RE + r"\s*(亿元|万元|元)?", seg)
    if m:
        v = _money_to_yi(_to_float(m.group(1)), m.group(2) or _hdr_u)
        if v is not None and v >= 0:
            return {"restricted_cash_yi": v, "quote": seg[max(0, m.start()):m.end() + 10].strip()[:90]}
    return None




# ===========================================================================
# V4.2 六锚 0-LLM 本地直抽：锚点 4 客户/供应商集中度、锚点 5 订单、锚点 6 产能与月度简报
# ===========================================================================
_MONEY_UNITS = r"(亿元|万元|百万元|元|亿美元|万美元|亿港元|万港元)"


def _sentence_around(text: str, start: int, end: int, max_len: int = 100) -> str:
    s = str(text or "")
    a = max(s.rfind("。", 0, start) + 1, s.rfind("\n", 0, start) + 1, 0)
    b = s.find("。", end)
    b = len(s) if b < 0 else b + 1
    seg = re.sub(r"\s+", " ", s[a:b]).strip()
    if len(seg) > max_len:
        seg = re.sub(r"\s+", " ", s[max(0, start - 18):end + 40]).strip()[:max_len]
    return seg


def _first_pct(text: str, patterns: list[str]) -> tuple[Optional[float], str]:
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            v = _to_float(m.group(1))
            if v is not None and 0 <= v <= 100:
                return round(v, 2), _sentence_around(text, m.start(), m.end())
    return None, ""


def parse_customer_supplier_concentration(text: str) -> dict:
    """锚点4：直抽前五名客户/供应商集中度（定期报告《主要销售客户和主要供应商情况》）。

    注意：PDF 文本抽取常把“前五名客户...占年度销售总额比例”与“0.45%”拆在两行，
    必须先压平空白（
 → 空格）并剔除“其中…关联方…X%”子句，避免关联方 0.00% 抢占总占比。
    """
    s_raw = str(text or "")
    out = {
        "top5_customer_pct": None, "top1_customer_pct": None,
        "related_party_customer_pct": None, "top5_supplier_pct": None,
        "verbatim_quote": "",
    }
    if not s_raw:
        return out
    s = re.sub(r"\s+", " ", s_raw).strip()
    s_no_rel = re.sub(r"其中[^。；]{0,60}?关联方[^。；]{0,80}?%", "", s)
    s_no_rel = re.sub(r"关联方(?:销售|采购)(?:额|金额)[^。；]{0,50}?%", "", s_no_rel)
    t5, q5 = _first_pct(s_no_rel, [
        r"前[五5]名客户(?:合计)?(?:销售|销售金)(?:额|金额)?[^。；]{0,80}?占(?:年度|本期)?销售总额(?:的)?(?:比例|比重)?[^0-9]{0,16}?(\d{1,3}(?:\.\d+)?)\s*%",
        r"前[五5]名客户[^。；]{0,100}?占(?:年度|本期)?销售总额[^0-9]{0,16}?(\d{1,3}(?:\.\d+)?)\s*%",
        r"前[五5]名客户销售额[^。；]{0,80}?(\d{1,3}(?:\.\d+)?)\s*%",
    ])
    out["top5_customer_pct"] = t5
    if t5 is not None:
        out["verbatim_quote"] = q5
    if "第一大客户" in s or "第一名客户" in s or "第一大销售客户" in s:
        t1, q1 = _first_pct(s, [
            r"(?:第一大客户|第一名客户|第一大销售客户)[^。；]{0,80}?(?:销售额|销售金额|占)[^。；]{0,60}?(\d{1,3}(?:\.\d+)?)\s*%",
            r"(?:第一大客户|第一名客户)[^。；]{0,80}?(\d{1,3}(?:\.\d+)?)\s*%",
        ])
        out["top1_customer_pct"] = t1
    if "关联方" in s:
        rel, qr = _first_pct(s, [
            r"前[五5]名客户[^。；]{0,60}?关联方[^。；]{0,80}?占(?:年度|本期)?销售总额(?:的)?(?:比例)?[^0-9]{0,16}?(\d{1,3}(?:\.\d+)?)\s*%",
            r"关联方销售额[^。；]{0,70}?占(?:年度|本期)?销售总额[^0-9]{0,16}?(\d{1,3}(?:\.\d+)?)\s*%",
        ])
        out["related_party_customer_pct"] = rel
    s_no_rel_sup = re.sub(r"其中[^。；]{0,60}?关联方[^。；]{0,80}?%", "", s)
    s_no_rel_sup = re.sub(r"关联方(?:采购额|采购金额)[^。；]{0,50}?%", "", s_no_rel_sup)
    sup, qs = _first_pct(s_no_rel_sup, [
        r"前[五5]名供应商(?:合计)?(?:采购|采购金)(?:额|金额)?[^。；]{0,80}?占(?:年度|本期)?采购总额(?:的)?(?:比例|比重)?[^0-9]{0,16}?(\d{1,3}(?:\.\d+)?)\s*%",
        r"前[五5]名供应商[^。；]{0,100}?占(?:年度|本期)?采购总额[^0-9]{0,16}?(\d{1,3}(?:\.\d+)?)\s*%",
        r"前[五5]名供应商采购额?[^。；]{0,80}?(\d{1,3}(?:\.\d+)?)\s*%",
    ])
    out["top5_supplier_pct"] = sup
    if out["verbatim_quote"] and qs and "供应商" in qs and "top5_supplier_pct" not in out["verbatim_quote"]:
        # 保留客户原句优先；若客户原句为空则用供应商原句
        pass
    if not out["verbatim_quote"] and qs:
        out["verbatim_quote"] = qs
    return out


def _find_amount_yi(text: str, pats: list[str]) -> tuple[Optional[float], str]:
    for pat in pats:
        for m in re.finditer(pat, text):
            val = _to_float(m.group(1))
            if val is None:
                continue
            # 排除“2026 年”式年份误匹配：纯4位年份且无千分位/小数，且后面紧跟“年”
            raw_num = m.group(1)
            tail = text[m.end(1):m.end(1) + 2]
            if 1990 <= val <= 2035 and val == int(val) and "," not in raw_num and "." not in raw_num and "年" in tail:
                continue
            if m.group(2) in ("亿美元", "万美元", "亿港元", "万港元"):
                continue
            yi = _money_to_yi(val, m.group(2))
            if yi is None or yi <= 0 or yi > 100000:
                continue
            return round(yi, 3), _sentence_around(text, m.start(), m.end())
    return None, ""


def parse_backlog_and_orders(text: str, anns: Optional[list] = None) -> dict:
    """锚点5：在手/新签订单额 + 履约周期提示（定期报告 MD&A + 重大合同/中标公告）。"""
    s = str(text or "")
    out = {"backlog_yi": None, "new_orders_yi": None, "delivery_cycle_hint": "", "verbatim_quote": ""}
    if anns:
        for a in (anns or []):
            if isinstance(a, dict) and a.get("text"):
                s += "\n" + str(a.get("text"))
                s += "\n" + str(a.get("title") or "")
    if not s:
        return out
    bl, qbl = _find_amount_yi(s, [
        r"(?:期末)?(?:在手订单|在手合同|尚未履行的履约义务|尚未履行完毕的合同|待履行合同)(?:金额|总额|余额|合计|规模)?(?:为|约|达|：|:)?\s*([0-9][0-9,.]*)\s*" + _MONEY_UNITS,
    ])
    no, qno = _find_amount_yi(s, [
        r"(?:报告期内?|本期|本年)?(?:新签订单|新签合同额|新签合同金额|新签订单金额|新增订单)(?:金额|总额|合计)?(?:为|约|达|：|:)?\s*([0-9][0-9,.]*)\s*" + _MONEY_UNITS,
        r"(?:中标|签订|签署)[^。；\n]{0,30}?(?:项目|合同|协议)[^。；\n]{0,30}?(?:金额|价款|总价|规模)?(?:为|约|达|：|:)?\s*([0-9][0-9,.]*)\s*(亿元|万元|百万元)",
    ])
    out["backlog_yi"], out["new_orders_yi"] = bl, no
    # 清理 verbatim_quote 中的多句拼接（截到首个句号，优先保留含已抽数值的人民币句子）
    def _clean_q(q: str) -> str:
        if not q:
            return ""
        parts = [x.strip() for x in re.split(r"[。\n]", q) if x.strip()]
        for _p_txt in parts:
            if ("订单" in _p_txt or "合同" in _p_txt) and "美元" not in _p_txt and "港元" not in _p_txt and re.search(r"\d", _p_txt):
                return _p_txt[:140]
        return (parts[0] if parts else q)[:140]
    out["verbatim_quote"] = _clean_q(qbl) or _clean_q(qno)
    for m in re.finditer(r"(在手订单|新签订单|新签合同|尚未履行)[^。；\n]{0,140}", s):
        seg = m.group(0)
        if any(w in seg for w in ("预计", "计划", "履约", "交付", "确认", "完成")):
            out["delivery_cycle_hint"] = seg[:100]
            if not out["verbatim_quote"]:
                out["verbatim_quote"] = seg[:100]
            break
    return out


def parse_capacity_and_monthly_brief(text: str, anns: Optional[list] = None) -> dict:
    """锚点6：设计/在建产能、产能利用率 + 月度经营简报物理量价直抽。"""
    s = str(text or "")
    out = {
        "design_capacity": None, "design_capacity_unit": "",
        "capacity_utilization_pct": None,
        "under_construction_capacity": None, "under_construction_unit": "",
        "monthly_brief": {},
        "verbatim_quote": "",
    }
    if s:
        m = re.search(r"(?:设计产能|设计生产能力|核定产能)(?:为|约|达|：|:)?\s*([0-9][0-9,.]*)\s*([^\s，。；、:：()（）]{0,10})", s)
        if m:
            out["design_capacity"] = _to_float(m.group(1))
            out["design_capacity_unit"] = m.group(2)
            out["verbatim_quote"] = _sentence_around(s, m.start(), m.end())
        mu = re.search(r"产能利用率(?:为|约|达|：|:)?\s*([0-9]{1,3}(?:\.[0-9]+)?)\s*%", s)
        if mu:
            out["capacity_utilization_pct"] = _to_float(mu.group(1))
            if not out["verbatim_quote"]:
                out["verbatim_quote"] = _sentence_around(s, mu.start(), mu.end())
        mc = re.search(r"(?:在建产能|在建规模|在建工程产能)(?:为|约|达|：|:)?\s*([0-9][0-9,.]*)\s*([^\s，。；、:：()（）]{0,10})", s)
        if mc:
            out["under_construction_capacity"] = _to_float(mc.group(1))
            out["under_construction_unit"] = mc.group(2)
            if not out["verbatim_quote"]:
                out["verbatim_quote"] = _sentence_around(s, mc.start(), mc.end())

    cands = []
    if anns:
        for a in anns:
            if not isinstance(a, dict) or not a.get("text"):
                continue
            tt = str(a.get("title") or "") + " " + str(a.get("kind") or "")
            if any(k in tt for k in ("销售简报", "产销快报", "产销数据", "主要经营数据", "月度经营", "经营数据")):
                cands.append((str(a.get("date") or ""), tt, str(a.get("text") or "")))
    if not cands and s and any(k in s for k in ("销售简报", "产销快报", "月度经营", "本月", "月份，公司")):
        cands.append(("", "", s))
    if cands:
        cands.sort(key=lambda x: x[0], reverse=True)
        dt_s, title_s, body = cands[0]
        vol_units = r"(万头|万吨|万辆|万台|万套|万P|千P|GW|GWh|MWh|亿千瓦时|万千瓦时|万千瓦|亿度|万度|吨|辆|台|套|万TEU|TEU|万间|万片|亿片|万颗|万条|万箱)"
        mv = re.search(r"(?:销售|销量|产量|发电量|上网电量|完成|实现|出栏)[^0-9。；\n]{0,28}?([0-9][0-9,.]*)\s*" + vol_units, body)
        mp = re.search(r"(?:销售均价|平均售价|平均价格|平均上网电价|结算电价|销售价格|均价)[^0-9]{0,12}?([0-9][0-9,.]*)\s*(元/公斤|元/kg|元/吨|元/辆|元/台|元/度|元/千瓦时|元/Wh|元/P/年|元/P)", body)
        mcum = re.search(r"(?:累计|1\s*[-—~至]\s*\d{1,2}\s*月)[^0-9。；\n]{0,18}?([0-9][0-9,.]*)\s*" + vol_units, body)
        per_m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", title_s or body)
        period = f"{per_m.group(1)}年{per_m.group(2)}月" if per_m else (dt_s[:7] if dt_s else "")
        brief = {}
        if mv:
            brief["volume"] = _to_float(mv.group(1))
            brief["volume_unit"] = mv.group(2)
        if mp:
            brief["avg_price"] = _to_float(mp.group(1))
            brief["price_unit"] = mp.group(2)
        if mcum:
            brief["cumulative_volume"] = _to_float(mcum.group(1))
            brief["cumulative_volume_unit"] = mcum.group(2)
        if brief:
            brief["period"] = period
            brief["verbatim_quote"] = _sentence_around(body, (mv or mp or mcum).start(), (mv or mp or mcum).end(), 110)
            out["monthly_brief"] = brief
            if not out["verbatim_quote"]:
                out["verbatim_quote"] = brief["verbatim_quote"]
    return out


def merge_report_tables(base: Optional[dict], extra: Optional[dict]) -> dict:
    """合并两次 parse_report_tables 结果（保留非空优先）。"""
    out = dict(base or {})
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            merged = dict(out[k])
            for kk, vv in v.items():
                if merged.get(kk) in (None, "", [], {}) and vv not in (None, "", [], {}):
                    merged[kk] = vv
            out[k] = merged
        elif isinstance(v, list) and isinstance(out.get(k), list):
            seen = {str(x) for x in out[k]}
            for x in v:
                if str(x) not in seen:
                    out[k].append(x)
                    seen.add(str(x))
        elif out.get(k) in (None, "", [], {}) and v not in (None, "", [], {}):
            out[k] = v
    return out


def parse_report_tables(text: str, anns: Optional[list] = None) -> dict:
    """统一解析入口（V4.2 六锚）：三表 + 客户/供应商集中度 + 在手/新签订单 + 产能/月度简报。"""
    vp = parse_volume_price_table(text)
    sub = parse_subsidiary_table(text)
    rc = parse_restricted_cash(text) or {}
    cust = parse_customer_supplier_concentration(text)
    orders = parse_backlog_and_orders(text, anns=anns)
    capm = parse_capacity_and_monthly_brief(text, anns=anns)
    pileup_names = [x["item"] for x in vp if x.get("inventory_pileup_flag")]
    return {
        "volume_price": vp,
        "inventory_pileup_items": pileup_names,
        "inventory_pileup_flag": bool(pileup_names),
        **sub,
        "restricted_cash_yi": rc.get("restricted_cash_yi"),
        "restricted_cash_quote": rc.get("quote"),
        "customer_supplier": cust,
        "backlog_orders": orders,
        "capacity_monthly": capm,
    }
