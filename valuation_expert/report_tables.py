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
    if "万" in u:
        return round(val / 10000.0, 4)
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


def parse_volume_price_table(text: str, max_rows: int = 8) -> list[dict]:
    """解析产销量情况表（兼容年报《产销量情况分析表》与季度经营数据公告表格）。"""
    lines = _clean_lines(text)
    out: list[dict] = []
    for i, ln in enumerate(lines):
        # 找表头行：同一行或相邻两行含“产量”和“销量”，且含“库存”或“单位”
        win = " ".join(lines[max(0, i - 1):min(len(lines), i + 2)])
        if not ("产量" in win and "销量" in win and ("生产量" in win or "销售量" in win or "库存" in win or "产量（" in win or "产量(" in win)):
            continue
        # 提取表头中每一列的单位（产量单位与销量单位）
        hdr_win = " ".join(lines[i:i + 3])
        # 括号单位列表（按出现顺序对应产量/销量/库存/收入）
        units_in_hdr = re.findall(r"[（(]([^（）()]{1,12})[)）]", hdr_win)
        q_unit = next((u for u in units_in_hdr if any(w in u for w in ("吨", "头", "条", "辆", "台", "P", "GW", "件", "公斤", "万")) and "元" not in u), "吨")
        # 数据行：接下来 1~8 行内寻找“名称 + 2~4 个连续数字”的行
        for j in range(i + 1, min(len(lines), i + 12)):
            dl = lines[j]
            # 跳过说明/表头/小标题
            if any(w in dl for w in ("注：", "注:", "说明", "同比增减", "变动原因")):
                continue
            nums = re.findall(_NUM_RE + r"(?![%\w])", dl)
            # 更稳的数字提取：去掉前导文字中的产品型号数字干扰（取最后连续的数字串段）
            num_matches = list(re.finditer(r"[-+]?\d[\d,]*\.?\d*", dl))
            # 过滤“20xx年”年份
            clean_vals = []
            for m in num_matches:
                raw_s = m.group(0)
                pre = dl[max(0, m.start() - 2):m.start()]
                if len(raw_s) == 4 and raw_s.startswith(("19", "20")) and ("年" in dl[m.end():m.end() + 1] or not pre.strip()):
                    continue
                # 排除紧跟“%”的同比百分比（单独记录同比）
                clean_vals.append((m.start(), m.end(), _to_float(raw_s), "%" in dl[m.end():m.end() + 2]))
            all_nums_raw = [x for x in clean_vals if x[2] is not None]
            # 判断数字是否带有 % 后缀或表头明确为“同比”百分比列
            raw_pct_flags = []
            for idx_n, x in enumerate(all_nums_raw):
                has_inline_pct = bool(x[3])
                # 若前面第 1 个数字后紧跟 % 或括号%（如 12.0%），或表头声明了同比(%) 且位置≥第4个数字
                after_seg = dl[x[1]:x[1] + 3]
                if has_inline_pct or "%" in after_seg:
                    raw_pct_flags.append(True)
                elif len(all_nums_raw) >= 6 and idx_n >= 3 and ("同比" in hdr_win or "增减" in hdr_win):
                    # 标准 6 列：产量 销量 库存 产量同比 销量同比 库存同比
                    raw_pct_flags.append(True)
                else:
                    raw_pct_flags.append(False)
            numeric_only = [x for x, flg in zip(all_nums_raw, raw_pct_flags) if not flg]
            pct_vals = [x for x, flg in zip(all_nums_raw, raw_pct_flags) if flg]
            if len(numeric_only) < 2:
                continue
            name_raw = dl[:numeric_only[0][0]].strip()
            name_clean = re.sub(r"^[\d\.\、\s]+", "", name_raw)
            name_clean = re.sub(r"(合计|总计)$", "", name_clean).strip()
            if len(name_clean) < 2 or len(name_clean) > 20 or any(w in name_clean for w in ("产品名称", "主要产品", "行业名称")):
                continue
            prod_v = numeric_only[0][2]
            sales_v = numeric_only[1][2]
            inv_v = None
            hdr_has_inv = "库存" in hdr_win
            if hdr_has_inv and len(numeric_only) >= 3:
                inv_v = numeric_only[2][2]
            sales_yoy = pct_vals[1][2] if len(pct_vals) >= 2 else (pct_vals[0][2] if pct_vals else None)
            inv_yoy = pct_vals[2][2] if len(pct_vals) >= 3 else None
            pileup = False
            if sales_v and inv_v is not None and sales_v > 0:
                inv_ratio = inv_v / sales_v
                if (inv_yoy is not None and sales_yoy is not None and (inv_yoy - sales_yoy) >= 35.0 and inv_ratio >= 0.20) or (inv_ratio >= 0.35):
                    pileup = True
            # 单位归一到亿（吨/头/条）方便计算均价
            scale_to_base = 1e4 if "万" in q_unit else (1.0 if q_unit else 1e4)
            if "亿" in q_unit:
                scale_to_base = 1e8
            out.append({
                "item": name_clean[:16], "raw_unit": q_unit,
                "production": prod_v, "sales": sales_v, "inventory": inv_v,
                "sales_yoy_pct": sales_yoy, "inventory_yoy_pct": inv_yoy,
                "inventory_to_sales_ratio": round(inv_v / sales_v, 3) if (sales_v and inv_v is not None) else None,
                "inventory_pileup_flag": pileup,
                "sales_in_yi_base_units": round(sales_v * scale_to_base / 1e8, 6) if sales_v else None,
            })
            if len(out) >= max_rows:
                return out
    # 去重同名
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
        raw_nums = [_to_float(x.group(0)) for x in re.finditer(r"[-+]?\d[\d,]*\.\d+|[-+]?\d[\d,]{2,}", after_clean)]
        raw_nums = [x for x in raw_nums if x is not None]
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


def parse_report_tables(text: str) -> dict:
    """统一解析入口：返回三表结构化结果 + 派生信号。"""
    vp = parse_volume_price_table(text)
    sub = parse_subsidiary_table(text)
    rc = parse_restricted_cash(text) or {}
    pileup_names = [x["item"] for x in vp if x.get("inventory_pileup_flag")]
    return {
        "volume_price": vp,
        "inventory_pileup_items": pileup_names,
        "inventory_pileup_flag": bool(pileup_names),
        **sub,
        "restricted_cash_yi": rc.get("restricted_cash_yi"),
        "restricted_cash_quote": rc.get("quote"),
    }
