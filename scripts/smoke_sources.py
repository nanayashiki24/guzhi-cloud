# -*- coding: utf-8 -*-
"""数据源连通性冒烟测试（本地 + GitHub Actions 通用）

用法: python scripts/smoke_sources.py [--llm] [code...]
"""
from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from valuation_expert.data_sources import DataFetcher  # noqa: E402
from valuation_expert.data_sources import dividend, f9, finance, profile, quote  # noqa: E402

DEFAULT_CODES = ["600519", "002307"]


FAILS = 0


def _safe_err(e) -> str:
    from valuation_expert.redact import redact_text
    return f"{type(e).__name__}: {redact_text(e)[:200]}"


def timed(label, fn):
    global FAILS
    t0 = time.time()
    try:
        out = fn()
        dt = time.time() - t0
        ok = bool(out)
        print(f"[{'PASS' if ok else 'EMPTY'}] {label} ({dt:.2f}s)")
        return out
    except Exception as e:  # noqa: BLE001
        global FAILS
        FAILS += 1
        dt = time.time() - t0
        print(f"[FAIL] {label} ({dt:.2f}s): {_safe_err(e)}")
        return None
    if not ok:
        FAILS += 1


def main():
    global FAILS
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    codes = args or DEFAULT_CODES
    do_llm = "--llm" in sys.argv

    print("== 行情 / 财务 / 简况 / 分红 / 深度数据 ==")
    for code in codes:
        from valuation_expert.utils import market_of, symbol_of
        m = market_of(code)
        q = timed(f"{code} 主行情",
                  lambda: quote.QuoteClient(timeout=15).fetch_quote(code, m, symbol_of(code)))
        if q:
            print(f"      price={q.get('price')} name={q.get('name')} pe={q.get('pe_ttm')} "
                  f"pb={q.get('pb')} mcap={q.get('market_cap')} src={q.get('source')}")
        fin = timed(f"{code} 财务数据", lambda: finance.fetch_finance(code, m, 6))
        if fin:
            print(f"      income={len(fin.get('income', []))} periods, ttm={fin.get('ttm', {}).get('period')}, "
                  f"rev={fin.get('income', [{}])[0].get('revenue')}")
        prof = timed(f"{code} 公司简况", lambda: profile.fetch_profile(code, m))
        if prof:
            print(f"      name={prof.get('name')} industry={prof.get('industry')} "
                  f"listed={prof.get('listing_date')}")
        div = timed(f"{code} 分红", lambda: dividend.fetch_dividend(code))
        if div:
            print(f"      latest={div[0]}")
        seg = timed(f"{code} 主营构成", lambda: f9.fetch_segments(code))
        if seg:
            print(f"      {len(seg)} 条, e.g. {seg[0].get('item')} {seg[0].get('revenue')}亿 "
                  f"毛利率{seg[0].get('gross_margin')}")

    print("\n== DataFetcher.fetch_all 端到端 ==")
    f = DataFetcher(timeout=15)
    for code in codes:
        t0 = time.time()
        try:
            d = f.fetch_all(code)
            errs = f.validate_core_data(d)
            if errs:
                FAILS += 1
                print(f"[FAIL] {code} fetch_all 数据不完整: {'; '.join(errs)}")
                continue
            ctx = f.format_data_context(d)
            peers = f.fetch_peers(f.get_peer_codes(code, industry_hint=(d.get('profile') or {}).get('industry', '')))
            if not peers:
                FAILS += 1
                print(f"[FAIL] {code} 同业行情为空")
            else:
                print(f"[PASS] {code} fetch_all+peers ({time.time()-t0:.2f}s) "
                      f"context={len(ctx)}chars peers={len(peers)} "
                      f"segments={len(d.get('segments', []))}")
        except Exception as e:  # noqa: BLE001
            FAILS += 1
            print(f"[FAIL] {code} fetch_all: {_safe_err(e)}")

    if do_llm:
        print("\n== LLM 网关 ==")
        from valuation_expert.config import load_config
        cfg = load_config(ROOT)
        print(f"  model={cfg.llm.model} base_url={'已配置' if cfg.llm.base_url else '缺失'} "
              f"api_key={'已配置' if cfg.llm.api_key else '缺失'} "
              f"max_tokens={cfg.llm.max_tokens} timeout={cfg.llm.timeout}")
        if not (cfg.llm.base_url and cfg.llm.api_key and cfg.llm.model):
            FAILS += 1
            print("[FAIL] LLM 配置为空（检查 config.local.yaml / GUZHI_LLM_*）")
        else:
            from valuation_expert.llm_client import LLMClient
            t0 = time.time()
            try:
                # 验证真实 LLMClient 构造与请求路径（含 openai SDK 兼容性）
                cli = LLMClient(cfg.llm)
                chat = getattr(cli, "client", None)
                if chat is not None:
                    r = chat.chat.completions.create(
                        model=cfg.llm.model,
                        messages=[{"role": "user", "content": "只回复：OK"}],
                        max_tokens=16, temperature=0)
                    content = (((r.choices or [{}])[0].message.content) or "").strip()
                else:
                    content = ""
                if content:
                    print(f"[PASS] LLM ({time.time()-t0:.1f}s) 模型已配置，响应正常")
                else:
                    FAILS += 1
                    print(f"[FAIL] LLM 返回空内容 ({time.time()-t0:.1f}s)")
            except Exception as e:  # noqa: BLE001
                FAILS += 1
                print(f"[FAIL] LLM ({time.time()-t0:.1f}s): {_safe_err(e)}")


if __name__ == "__main__":
    main()
    if FAILS:
        raise SystemExit(1)
