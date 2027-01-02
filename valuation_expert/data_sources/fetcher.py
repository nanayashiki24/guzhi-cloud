# -*- coding: utf-8 -*-
"""云端版 DataFetcher：与旧版 DataFetcher 同接口，数据源全部换成公网无鉴权

数据来源：
- 行情：主行情接口 → 备用行情接口
- 财务：公开财务数据接口（主要指标 + 四类资产负债表）
- 简况：公开公司资料接口 + 本地 industry_map（L1）
- 分红：公开分红数据接口
- 主营构成：公开深度数据接口（公司自身披露）
- 业绩预告/公司指引：公开公告数据（公司自身披露，非卖方预测）
- 同业：industry_peers（L3/L2/L1 + 概念 + 主营文本相似度），只用真实行情
- 不再使用卖方一致预期/机构评级/目标价

已删除（用户确认）：资金流向 / 十大股东 / 北向资金 / 近期研报 / 近期新闻。
"""
from __future__ import annotations

import json
import logging
import re
import statistics
from pathlib import Path
from typing import Optional

from ..utils import normalize_code, market_of, symbol_of, safe_float
from .common import make_session
from .dividend import fetch_dividend
from .f9 import fetch_segments, fetch_segment_detail
from .announcements import fetch_announcements
from .finance import fetch_finance, fetch_forecast, fetch_peer_summary
from .highlight import fetch_highlight
from .profile import fetch_profile
from .quote import QuoteClient
from .valuation_history import fetch_valuation_history, fetch_bond_yield

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[2]
_PEER_MAP_FILE = _ROOT / "data" / "seed" / "peer_mapping.json"


class DataFetcher:
    """A 股金融数据获取器（云端版）"""

    _A_SHARE_RE = re.compile(r"^(60|68|00|30|43|83|87)\d{4}$")

    def __init__(self, timeout: int = 15):
        self.timeout = timeout
        self.session = make_session(timeout)
        self.quotes = QuoteClient(timeout)
        self._peer_mapping: Optional[dict] = None

    # ================================================================
    #  实时行情
    # ================================================================

    def fetch_quote(self, code: str) -> dict:
        code = normalize_code(code)
        return self.quotes.fetch_quote(code, market_of(code), symbol_of(code))

    # ================================================================
    #  同业可比公司
    # ================================================================

    @property
    def peer_mapping(self) -> dict:
        if self._peer_mapping is None:
            try:
                self._peer_mapping = json.loads(_PEER_MAP_FILE.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                logger.debug(f"peer_mapping.json 读取失败: {e}")
                self._peer_mapping = {}
        return self._peer_mapping

    def get_peer_codes(self, code: str, industry_hint: str = "", market_cap: float | None = None) -> list[str]:
        """同业代码列表：硬编码映射（加行业校验）→ 行业映射推导"""
        code = normalize_code(code)
        if code in self.peer_mapping:
            mapped = list(self.peer_mapping[code])
            try:
                from ..industry_peers import industry_of, peers_for
                my_ind = industry_of(code) or (industry_hint or "")
                if my_ind:
                    same = [p for p in mapped
                            if (industry_of(p) or my_ind) == my_ind]
                    dropped = [p for p in mapped if p not in same]
                    if dropped:
                        logger.info(f"[{code}] 硬编码同业剔除异行业 {len(dropped)} 个: {dropped}")
                    if len(same) >= 2:
                        return same[:5]
                    fill = [p for p in peers_for(code, industry_hint=my_ind,
                                                 limit=5 - len(same), market_cap=market_cap)
                            if p not in same]
                    merged = (same + fill)[:5]
                    if merged:
                        logger.info(f"[{code}] 同业 = 硬编码同行业 {len(same)} + 行业补齐 {len(fill)}")
                        return merged
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[{code}] 硬编码同业校验失败，原样使用: {e}")
            return mapped

        try:
            from ..industry_peers import peers_for, load_map
            peers = list(peers_for(code, industry_hint=industry_hint or "", market_cap=market_cap) or [])
            # 大市值龙头同业去微盘化：只在同三级/二级行业内选市值达标的真实头部同行（杜绝 2000 亿伊利对标 14 亿牧场）
            if isinstance(market_cap, (int, float)) and market_cap >= 300.0:
                m = load_map() or {}
                _me_m = m.get(code) or {}
                _t3_m, _t2_m = str(_me_m.get("tdx_l3") or ""), str(_me_m.get("tdx_l2") or "")
                _same_t3 = [c for c, v in m.items() if c != code and isinstance(v, dict) and _t3_m and v.get("tdx_l3") == _t3_m]
                _same_t2 = [c for c, v in m.items() if c != code and isinstance(v, dict) and _t2_m and v.get("tdx_l2") == _t2_m]
                _pool_scope = _same_t3 or _same_t2 or [c for c in m.keys() if c != code]
                try:
                    q_rows = self.fetch_peers(_pool_scope[:36])
                    _qual_t3, _qual_t2 = [], []
                    for q in q_rows or []:
                        if not isinstance(q, dict):
                            continue
                        qc = str(q.get("code") or "")
                        mc_q = q.get("market_cap")
                        if qc and qc != code and isinstance(mc_q, (int, float)) and mc_q >= market_cap * 0.04:
                            if _same_t3 and qc in _same_t3:
                                _qual_t3.append((mc_q, qc))
                            if _t2_m and qc in _same_t2:
                                _qual_t2.append((mc_q, qc))
                    _chosen_pool = _qual_t3 if len(_qual_t3) >= 3 else (_qual_t2 if len(_qual_t2) >= 3 else [])
                    if _chosen_pool:
                        _chosen_pool.sort(key=lambda x: -x[0])
                        _sorted_codes = [qc for _, qc in _chosen_pool]
                        # 兼顾业务匹配：原推导中合格的放前面，其余按市值大小排
                        _ordered = [c for c in peers if c in _sorted_codes] + [c for c in _sorted_codes if c not in peers]
                        if len(_ordered) >= 3:
                            peers = _ordered[:5]
                            logger.info(f"[{code}] 龙头同业按同子行业实时市值去微盘，选样: {peers}")
                except Exception as e_q:
                    logger.debug(f"[{code}] 实时同业市值过滤异常: {e_q}")
            if peers:
                logger.info(f"[{code}] 同业映射表未覆盖，按行业推导 {len(peers)} 家: {peers}")
                return peers
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 行业同业推导失败: {e}")
        return []

    def fetch_peers(self, peer_codes: list[str]) -> list[dict]:
        """同业可比公司行情（并行获取，仅真实行情，不含卖方预测）"""
        from concurrent.futures import ThreadPoolExecutor
        codes = []
        for code in peer_codes:
            code = normalize_code(code)
            if not self._A_SHARE_RE.match(code):
                logger.debug(f"同业剔除（非A股代码）: {code}")
                continue
            codes.append(code)

        def _quote(c: str):
            try:
                q = QuoteClient(self.timeout).fetch_quote(c, market_of(c), symbol_of(c))
                if not (q and q.get("price")):
                    return c, q, {}
                try:
                    fin = fetch_peer_summary(c, market_of(c), session=make_session(self.timeout))
                except Exception:
                    fin = {}
                return c, q, fin
            except Exception:
                return c, {}, {}

        if not codes:
            return []
        with ThreadPoolExecutor(max_workers=min(5, len(codes))) as ex:
            quoted = list(ex.map(_quote, codes))

        results = []
        for code, q, fin in quoted:
            if not (q and q.get("price")):
                continue
            _pe, _pb = q.get("pe_ttm"), q.get("pb")
            if not any(isinstance(x, (int, float)) and x > 0 for x in (_pe, _pb)):
                logger.info(f"同业剔除（无PE/PB读数）: {code} {q.get('name')}")
                continue
            _nm = str(q.get("name") or "")
            if any(k in _nm for k in ("指数", "ETF", "基金")):
                logger.info(f"同业剔除（名称疑似指数）: {code} {_nm}")
                continue
            results.append({
                "code": code,
                "name": q.get("name", ""),
                "price": q.get("price"),
                "pe_ttm": q.get("pe_ttm"),
                "pb": q.get("pb"),
                "market_cap": q.get("market_cap"),
                "source": q.get("source"),
                "financial": fin or {},
            })
        return results

    def format_peers_context(self, peers: list[dict], code: str = "") -> str:
        """格式化同业真实行情（TTM 口径；不含卖方预测/评级）

        本股在页面 peers 中会作为参照列出，但同业中位数统计必须排除本股，
        且偶数样本使用标准中位数（两中间值平均），避免和模型复算结果矛盾。
        """
        if not peers:
            return "(同业数据获取失败)"
        self_code = normalize_code(code) if code else ""
        sample = [p for p in peers if isinstance(p, dict)
                  and (not self_code or normalize_code(str(p.get("code") or "")) != self_code)]
        if not sample:
            sample = list(peers)
        lines = []
        pes = [p.get("pe_ttm") for p in sample
               if isinstance(p.get("pe_ttm"), (int, float)) and p.get("pe_ttm") > 0]
        pbs = [p.get("pb") for p in sample
               if isinstance(p.get("pb"), (int, float)) and p.get("pb") > 0]
        if pes or pbs:
            bits = []
            if pes:
                neg = len(sample) - len(pes)
                bits.append(f"有效PE样本 {len(pes)} 家（不含本股；仅统计正PE"
                            + (f"，另有 {neg} 家亏损/负PE未计入" if neg > 0 else "")
                            + f"），PE(TTM) 中位数 {float(statistics.median(pes)):.2f} 倍")
            if pbs:
                bits.append(f"PB有效样本 {len(pbs)} 家（不含本股），"
                            f"PB 中位数 {float(statistics.median(pbs)):.2f} 倍")
            lines.append("  【同业TTM基准】" + "，".join(bits))
        for p in sample:
            parts = [
                f"现价 {p.get('price', '?')} 元",
                f"PE(TTM) {p.get('pe_ttm', '?')}",
                f"PB {p.get('pb', '?')}",
                f"市值 {p.get('market_cap', '?')} 亿",
            ]
            lines.append(f"  {p['name']}({p['code']}): " + ", ".join(parts))
            fin = p.get("financial") or {}
            if isinstance(fin, dict) and fin:
                fparts = []
                if fin.get("period"):
                    fparts.append(f"报告期 {fin.get('period')}")
                if fin.get("revenue") is not None:
                    fparts.append(f"营收 {fin.get('revenue')} 亿")
                if fin.get("net_profit") is not None:
                    fparts.append(f"归母净利 {fin.get('net_profit')} 亿")
                for key, label in (("revenue_yoy", "营收同比"), ("net_profit_yoy", "净利同比"),
                                   ("roe", "ROE"), ("gross_margin", "毛利率"),
                                   ("debt_ratio", "资产负债率")):
                    v = fin.get(key)
                    if isinstance(v, (int, float)):
                        fparts.append(f"{label} {v:.1f}%")
                if fparts:
                    lines.append("    财务: " + "，".join(fparts))
        return "\n".join(lines)

    def validate_core_data(self, data: dict) -> list[str]:
        """核心数据完整性门禁：缺失时不要调用 LLM，直接失败进重试队列。"""
        errs: list[str] = []
        q = data.get("quote") if isinstance(data, dict) else {}
        q = q if isinstance(q, dict) else {}
        price = q.get("price")
        if not isinstance(price, (int, float)) or price <= 0:
            errs.append("行情价格缺失")
        fin = data.get("finance") if isinstance(data, dict) else {}
        fin = fin if isinstance(fin, dict) else {}
        income = fin.get("income") if isinstance(fin.get("income"), list) else []
        if len(income) < 2:
            errs.append(f"财务期数不足({len(income)})")
        prof = data.get("profile") if isinstance(data, dict) else {}
        prof = prof if isinstance(prof, dict) else {}
        if not str(prof.get("industry") or "").strip():
            errs.append("行业/公司简况缺失")
        return errs

    # ================================================================
    #  综合获取
    # ================================================================

    def fetch_all(self, code: str, include_announcements: bool = True) -> dict:
        code = normalize_code(code)
        market = market_of(code)
        logger.info(f"开始获取 {code} 的底座数据 (云端公网源)...")

        data = {
            "code": code,
            "market": market,
            "symbol": symbol_of(code),
            "quote": {},
            "finance": {},
            "profile": {},
            "dividend": [],
            "segments": [],
            "forecast": [],
            "valuation_history": {},
            "macro": {},
            "highlight": {},
        }

        # 六个数据源相互独立：并行拉取（每个任务独立 session，避免 Session 线程安全问题）
        from concurrent.futures import ThreadPoolExecutor

        def _sess():
            return make_session(self.timeout)

        tasks = {
            "quote": lambda: self.fetch_quote(code),
            "profile": lambda: fetch_profile(code, market, _sess()),
            "finance": lambda: fetch_finance(code, market, num_periods=10, session=_sess()),
            "dividend": lambda: fetch_dividend(code, session=_sess()),
            "segments": lambda: fetch_segments(code),
            "forecast": lambda: fetch_forecast(code, market, session=_sess()),
            "valuation_history": lambda: fetch_valuation_history(code, market, _sess()),
            "macro": lambda: fetch_bond_yield(_sess()),
            "highlight": lambda: fetch_highlight(code, _sess()),
        }
        if include_announcements:
            tasks["announcements"] = lambda: fetch_announcements(code)
        defaults = {"quote": {}, "profile": {}, "finance": {},
                    "dividend": [], "segments": [], "forecast": [],
                    "valuation_history": {}, "macro": {}, "highlight": {}, "announcements": []}
        fetch_errors: dict = {}
        import time
        deadline = time.time() + 45
        ex = ThreadPoolExecutor(max_workers=9)
        try:
            futs = {k: ex.submit(fn) for k, fn in tasks.items()}
            for k, fut in futs.items():
                try:
                    data[k] = fut.result(timeout=max(0.1, deadline - time.time()))
                except Exception as e:  # noqa: BLE001
                    fetch_errors[k] = type(e).__name__
                    logger.warning(f"[{code}] 数据源 {k} 获取失败: {type(e).__name__}")
                    data[k] = defaults[k]
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        try:
            data["segment_detail"] = fetch_segment_detail(code)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{code}] 分部演进解析失败: {type(e).__name__}")
            data["segment_detail"] = {"segment_history": [], "region_segments": []}
        data["_fetch_errors"] = fetch_errors

        data["name"] = (data["quote"].get("name")
                        or data["profile"].get("name")
                        or "")

        logger.info(
            f"数据获取完成 {code}: price={data['quote'].get('price')}, "
            f"name={data.get('name', '?')}, "
            f"industry={data.get('profile', {}).get('industry', '?')}, "
            f"segments={len(data['segments'])}, finance={len(data['finance'].get('income', []))}, "
            f"div={len(data['dividend'])}, forecast={len(data.get('forecast') or [])}")
        return data

    # ================================================================
    #  LLM 上下文格式化
    # ================================================================

    def format_data_context(self, data: dict) -> str:
        lines = []
        q = data.get("quote", {})
        p = data.get("profile", {})
        f = data.get("finance", {})
        div = data.get("dividend", [])

        code = data.get("code", "")
        name = data.get("name") or q.get("name") or p.get("name") or "未知"

        lines.append(f"=== {name}({code}) 底座数据 ===")
        lines.append("")

        # 行情
        lines.append("【实时行情】")
        if q:
            lines.append(f"  当前价格: {q.get('price', 'N/A')} 元")
            lines.append(f"  总市值: {q.get('market_cap', 'N/A')} 亿元")
            lines.append(f"  总股本: {q.get('total_shares', 'N/A')} 亿股")
            lines.append(f"  PE(TTM): {q.get('pe_ttm', 'N/A')}")
            lines.append(f"  PB: {q.get('pb', 'N/A')}")
            lines.append(f"  52周最高: {q.get('high52', 'N/A')} 元")
            lines.append(f"  52周最低: {q.get('low52', 'N/A')} 元")
            lines.append(f"  涨跌幅: {q.get('change_pct', 'N/A')}%")
            lines.append(f"  数据来源: {q.get('source', 'N/A')}")
            if not q.get("price"):
                lines.append("  ⚠️ 价格字段缺失（行情源未返回）：现价/市值/PB 均不可用，"
                             "严禁在输出中给出现价、市值、PB 的具体数字，"
                             "必须在 gaps 里用「实时行情缺失」条目说明并给出验证路径")
        else:
            lines.append("  (行情数据获取失败)")
            lines.append("  ⚠️ 全部行情源失败：严禁编造现价/市值/PB；必须在 gaps 里"
                         "明确标注「实时行情缺失，现价与估值锚仅作待验证占位、不构成买点」")
        lines.append("")

        # 公司简况
        lines.append("【公司简况】")
        if p:
            lines.append(f"  行业: {p.get('industry', 'N/A')}")
            lines.append(f"  主营业务: {p.get('main_business', 'N/A')[:500] if p.get('main_business') else 'N/A'}")
            lines.append(f"  上市时间: {p.get('listing_date', 'N/A')}")
            if p.get("total_shares"):
                lines.append(f"  总股本(简况): {p.get('total_shares')} 亿股")
            if p.get("market_cap"):
                lines.append(f"  总市值(简况): {p.get('market_cap')} 亿元")
            if p.get("sectors"):
                lines.append(f"  板块: {', '.join(p['sectors'][:5])}")
        else:
            lines.append("  (公司简况获取失败)")
        lines.append("")

        # 同花顺看点（公司特点，替代概念列表：概念很多不相关，看点是公司自身的特点）
        hl = data.get("highlight") or {}
        if hl:
            lines.append("【同花顺看点（公司特点，可用于护城河/溢价归因与行业判断）】")
            if hl.get("describe"):
                lines.append(f"  看点: {hl.get('describe')}")
            if hl.get("base_business"):
                lines.append(f"  主营: {hl.get('base_business')}")
            if hl.get("industry_l3"):
                lines.append(f"  申万三级行业: {'、'.join(hl.get('industry_l3') or [])}")
            if hl.get("concept_top"):
                lines.append(f"  最相关概念（仅 1 个，作参考不作依据）: {'、'.join(hl.get('concept_top') or [])}")
            if hl.get("business_nature"):
                lines.append(f"  公司性质: {hl.get('business_nature')}")
            lines.append("")

        # 财务报表
        lines.append("【财务报表（近期）】")
        income = f.get("income", [])[:4]
        if income:
            lines.append("  利润表（亿元）:")
            for inc in income:
                gm_v = inc.get("gross_margin")
                gm = f", 毛利率{gm_v:.1f}%" if isinstance(gm_v, (int, float)) else ""
                if inc.get("net_profit_yoy") is not None:
                    yoy = (f"(+{inc['net_profit_yoy']:.1f}%)" if inc['net_profit_yoy'] >= 0
                           else f"({inc['net_profit_yoy']:.1f}%)")
                else:
                    yoy = ""
                deduct = f", 扣非 {inc['deduct_profit']:.1f}" if inc.get('deduct_profit') else ""
                lines.append(f"    {inc.get('period', '?')}: "
                             f"营收 {inc.get('revenue', '?')}, "
                             f"归母净利 {inc.get('net_profit', '?')}{yoy}{deduct}, "
                             f"EPS {inc.get('eps', '?')}{gm}")
        else:
            lines.append("  (利润表数据缺失)")

        balance = f.get("balance", [])
        if balance:
            lines.append("  资产负债表（亿元）:")
            for b in balance:
                extra = ""
                if b.get("monetary_funds") is not None:
                    extra += f", 货币资金 {b.get('monetary_funds')}"
                if b.get("contract_liab") is not None:
                    extra += f", 合同负债 {b.get('contract_liab')}"
                if b.get("other_equity_tool") is not None:
                    extra += f", 其他权益工具 {b.get('other_equity_tool')}"
                for key, label in (("accounts_rece", "应收账款"), ("notes_receivables", "应收票据"),
                                   ("receivables_financing", "应收款项融资"), ("inventory", "存货"),
                                   ("cip", "在建工程"), ("fixed_asset", "固定资产"),
                                   ("goodwill", "商誉"), ("intangible_asset", "无形资产"),
                                   ("long_equity_invest", "长期股权投资"), ("trading_fin_assets", "交易性金融资产/理财"),
                                   ("short_loan", "短期借款"), ("long_loan", "长期借款"),
                                   ("bond_payable", "应付债券"), ("lease_liab", "租赁负债"),
                                   ("current_liab_1y", "一年内到期非流动负债"),
                                   ("accounts_payable", "应付账款")):
                    if b.get(key) is not None:
                        extra += f", {label} {b.get(key)}"
                lines.append(f"    {b.get('period', '?')}: "
                             f"总资产 {b.get('total_assets', '?')}, "
                             f"归母净资产 {b.get('parent_equity', '?')}, "
                             f"少数股东权益 {b.get('minority_equity', '?')}, "
                             f"资产负债率 {b.get('debt_ratio', '?')}%{extra}")

        cashflow = f.get("cashflow", [])
        if cashflow:
            lines.append("  现金流:")
            for c in cashflow:
                extra_cf = ""
                if c.get("capex") is not None:
                    extra_cf += f", 资本开支 {c.get('capex')}"
                if c.get("fcf") is not None:
                    extra_cf += f", 自由现金流 {c.get('fcf')}"
                lines.append(f"    {c.get('period', '?')}: 经营现金流 {c.get('ocf', '?')}{extra_cf}")

        ttm = f.get("ttm", {})
        if ttm:
            lines.append(f"  TTM({ttm.get('period', '?')}): 净利 {ttm.get('net_profit', '?')} 亿, "
                         f"营收 {ttm.get('revenue', '?')} 亿, "
                         f"EPS {ttm.get('eps', '?')}, "
                         f"OCF {ttm.get('ocf', '?')} 亿")

        annual = f.get("annual") or []
        if annual:
            lines.append("  年度历史（近10年，亿元）:")
            for a in annual:
                lines.append(
                    f"    {str(a.get('period', '?'))[:4]}: 营收 {a.get('revenue', '?')}, "
                    f"归母净利 {a.get('net_profit', '?')}, 扣非 {a.get('deduct_profit', '?')}, "
                    f"毛利率 {a.get('gross_margin', '?')}%, ROE {a.get('roe', '?')}%, "
                    f"经营现金流 {a.get('ocf', '?')}, 资本开支 {a.get('capex', '?')}, "
                    f"自由现金流 {a.get('fcf', '?')}, ROIC {a.get('roic', '—')}%, "
                    f"总股本 {a.get('total_shares', '—')}亿股, 资产负债率 {a.get('debt_ratio', '?')}%")

        quarterly = f.get("quarterly") or []
        if quarterly:
            lines.append("  真实单季运行率（单季差分口径，亿元；毛利率为单季毛利÷单季营收）:")
            for qq in quarterly[:8]:
                def _pc(v, sign=False):
                    if not isinstance(v, (int, float)):
                        return "—"
                    return f"{'+' if sign and v >= 0 else ''}{v:.1f}%"
                lines.append(
                    f"    {qq.get('quarter', '?')}: 营收 {qq.get('revenue', '?')}（同比{_pc(qq.get('revenue_yoy_q'), True)}，"
                    f"环比{_pc(qq.get('revenue_qoq'), True)}），归母 {qq.get('net_profit', '?')}，扣非 {qq.get('deduct_profit', '?')}"
                    f"（扣非同比{_pc(qq.get('deduct_yoy_q'), True)}），单季毛利率 {qq.get('gross_margin', '?')}%"
                    + ("" if qq.get("gross_margin_source") != "ytd_fallback" else "（累计口径回退）")
                    + f"，OCF {qq.get('ocf', '?')}，FCF {qq.get('fcf', '?')}")
            lq = quarterly[0]
            if isinstance(lq.get("net_profit"), (int, float)) and isinstance(lq.get("revenue"), (int, float)):
                lines.append(
                    f"    最新单季年化参考: 营收 {round(lq['revenue']*4, 4)} 亿, "
                    f"归母净利 {round(lq['net_profit']*4, 4)} 亿"
                    f"（{lq.get('quarter')}单季×4，仅作运行率参考，不构成全年预测）")
        pextra = f.get("profit_extra") or []
        if pextra:
            e0 = pextra[0]
            lines.append(f"  利润表补充（{e0.get('period')}累计）: 投资收益 {e0.get('invest_income', '—')} 亿"
                         f"（其中对联营合营 {e0.get('invest_joint_income', '—')} 亿，参股不并表），"
                         f"少数股东损益 {e0.get('minority_profit', '—')} 亿")
        seg_det = data.get("segment_detail") or {}
        sh = seg_det.get("segment_history") or []
        if sh:
            lines.append("  分部演进与毛利贡献（谁才是真赚钱引擎）:")
            for h in sh[:3]:
                rows = h.get("items") or []
                desc_s = "；".join(
                    f"{x['item']}: 收入{x.get('revenue')}亿(占{x.get('revenue_pct')}%，同比{x.get('revenue_yoy') if x.get('revenue_yoy') is not None else '—'}%)"
                    f"毛利贡献{x.get('gross_profit_pct') if x.get('gross_profit_pct') is not None else '—'}%"
                    f"毛利率{x.get('gross_margin') if x.get('gross_margin') is not None else '—'}%"
                    for x in rows[:6])
                lines.append(f"    {h.get('period')}（按{h.get('kind')}）: {desc_s}")
        regs = seg_det.get("region_segments") or []
        if regs:
            lines.append("  境内外/地区分部（最新期）: " + "；".join(
                f"{r['item']}: 收入{r.get('revenue')}亿(占{r.get('revenue_pct')}%，同比{r.get('revenue_yoy') if r.get('revenue_yoy') is not None else '—'}%，毛利率{r.get('gross_margin') if r.get('gross_margin') is not None else '—'}%)"
                for r in regs[:5]))
        anns = data.get("announcements") or []
        if anns:
            lines.append("【近180天官方公告摘录（公司公告直抓，一手经营数据）】")
            for a in anns[:4]:
                txt = (a.get("text") or "").replace("\n", " ")[:1200]
                lines.append(f"  - [{a.get('date')}] {a.get('title')}: {txt}")
        lines.append("")

        forecast = data.get("forecast") or []
        if forecast:
            lines.append("【业绩预告 / 公司指引（公司公告口径，非卖方预测）】")
            for x in forecast[:6]:
                lo, hi = x.get("amount_lower"), x.get("amount_upper")
                if lo is not None and hi is not None and abs((hi or 0) - (lo or 0)) > 1e-9:
                    amt = f"{lo} ~ {hi} 亿"
                elif lo is not None:
                    amt = f"{lo} 亿"
                else:
                    amt = "金额未列明"
                lines.append(
                    f"  {x.get('notice_date', '?')} 公告（报告期 {x.get('report_date', '?')}，"
                    f"{x.get('type', '')}）: {x.get('finance', '')} 预计 {amt}；{x.get('content', '')}")
            lines.append("")

        # 主营构成
        segments = data.get("segments", [])
        lines.append("【主营构成（分部数据）】")
        if segments:
            lines.append("  ⚠️ 以下是公司各业务分部的收入/成本/毛利率数据，是 SOTP 分部估值的核心依据：")
            for seg in segments:
                gm_v = seg.get("gross_margin")
                gm_str = f", 毛利率 {gm_v:.1f}%" if isinstance(gm_v, (int, float)) else ""
                pct_v = seg.get("revenue_pct")
                pct_str = f", 占比 {pct_v:.1f}%" if isinstance(pct_v, (int, float)) else ""
                cost_v, gp_v = seg.get("cost"), seg.get("gross_profit")
                cost_str = (f", 成本 {cost_v} 亿" if isinstance(cost_v, (int, float)) else "") + \
                           (f", 毛利额 {gp_v} 亿" if isinstance(gp_v, (int, float)) else "")
                lines.append(f"    {seg.get('category', '?')} - {seg.get('item', '?')}: "
                             f"收入 {seg.get('revenue', '?')} 亿{pct_str}{gm_str}{cost_str}")
            if segments[0].get("period"):
                lines.append(f"    (数据报告期: {segments[0]['period']})")
        else:
            lines.append("  (主营构成数据获取失败：不得基于行业常识编造分部数字；请在 gaps 中标注分部数据缺失，segments 按可验证信息列示或说明缺失)")
        lines.append("")

        # 分红
        lines.append("【分红历史】")
        if div:
            for d in div[:5]:
                lines.append(f"  {d.get('date', '?')}: "
                             f"每10股派 {d.get('cash_div_per_10', '?')} 元 ({d.get('progress', '?')})"
                             + (f", 除息日 {d.get('ex_date')}" if d.get('ex_date') else ""))
        else:
            lines.append("  (无分红记录或获取失败)")
        lines.append("")

        # 历史估值分位（公开估值分析接口，通常可回溯至 2018 年）
        hist = data.get("valuation_history") or {}
        if hist:
            lines.append("【历史估值分位】")
            lines.append(f"  样本区间: {hist.get('period_start', '?')} ~ {hist.get('period_end', '?')} "
                         f"（{hist.get('trading_days', '?')} 个交易日，来源: 公开估值分析数据）")
            if hist.get("short_history"):
                lines.append(f"  ⚠️ {hist.get('note') or '样本不足 1 年，历史分位不具长期统计意义'}；"
                             "不得把上市以来短样本分位当作长期估值中枢或周期高低位依据，需在 gaps 说明。")
            for label, key in (("PE(TTM)", "pe_ttm"), ("PB(MRQ)", "pb_mrq"), ("PS(TTM)", "ps_ttm")):
                h = hist.get(key) or {}
                if not h:
                    continue
                pct = h.get("percentile")
                pct_s = f"，当前分位 {pct}%" if pct is not None else ""
                lines.append(
                    f"  {label}: 当前 {h.get('current', '?')}，历史中位数 {h.get('median', '?')}，"
                    f"P10 {h.get('p10', '?')}/P90 {h.get('p90', '?')}，"
                    f"区间 {h.get('min', '?')} ~ {h.get('max', '?')}{pct_s}")
            lines.append("")

        # 宏观利率（C4 类债锚必需）
        macro = data.get("macro") or {}
        if macro:
            lines.append("【宏观利率】")
            lines.append(f"  中国10年期国债收益率: {macro.get('yield_10y', '?')}% "
                         f"（日期 {macro.get('date', '?')}，来源: 公开宏观数据）")
            lines.append("")

        # 现价隐含要求（反向推导，作者寒武纪式；只作概率推演）
        try:
            from ..anchors import compute_market_implied
            mi = compute_market_implied(data)
            if mi:
                lines.append("【现价隐含要求（反向推导，仅作概率推演，不是预测）】")
                lines.append(
                    f"  现价 {mi.get('price', '?')} 元、市值 {mi.get('marketCap', '?')} 亿；"
                    f"TTM 归母净利 {mi.get('ttmNetProfit', '?')} 亿、TTM 营收 {mi.get('ttmRevenue', '?')} 亿、"
                    f"TTM 净利率 {mi.get('ttmNetMargin', '?')}%")
                if mi.get("available"):
                    for c in mi.get("cases") or []:
                        lines.append(
                            f"  {c.get('pe')}x PE → 需要归母净利 {c.get('requiredNetProfit')} 亿、"
                            f"需要营收 {c.get('requiredRevenue')} 亿（TTM 营收的 {c.get('revenueMultiple')} 倍）")
                lines.append(f"  说明：{mi.get('note') or '仅作概率推演'}。分析时须结合公司指引、分部、产能/客户与行业阶段"
                             "判断能否落地；要区分线性外推与指数级/非线性变化，没有证据的写入 gaps。")
                lines.append("")
        except Exception:
            pass

        # 市赚率诊断（语料收录口径：PR = PE(TTM)/ROE(TTM)，PR≈1 为合理）
        try:
            ttm_np = (f.get("ttm") or {}).get("net_profit")
            eq = None
            for b in (f.get("balance") or []):
                if isinstance(b.get("parent_equity"), (int, float)):
                    eq = b.get("parent_equity")
                    break
            pe = q.get("pe_ttm")
            if isinstance(ttm_np, (int, float)) and isinstance(eq, (int, float)) and eq > 0:
                roe_v = round(ttm_np / eq * 100, 2)
                if isinstance(pe, (int, float)) and pe > 0 and roe_v > 0:
                    lines.append("【市赚率诊断（语料收录口径，作交叉参考）】")
                    lines.append(f"  ROE(TTM) = {roe_v}%；PE(TTM) = {pe}；市赚率 PR = PE/ROE = {round(pe / roe_v, 1)}"
                                 "（PR≈1 为合理，>1 偏高，仅作诊断，不单独作为结论）")
                    lines.append("")
        except Exception:
            pass

        # 数据源缺口（采集失败要显式暴露，不能静默）
        errs = data.get("_fetch_errors") or {}
        if errs:
            lines.append("【数据源缺口】")
            lines.append("  以下底座数据源本次获取失败：" +
                         "、".join(f"{k}({v})" for k, v in errs.items()) +
                         "；相关结论须写入 gaps 并在 verify 中说明验证路径。")
            lines.append("")
        return "\n".join(lines)
