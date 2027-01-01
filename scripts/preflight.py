#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上线前预检：数据源 + LLM 最小请求；失败则阻止后续 shard 启动

用法: python scripts/preflight.py [--skip-llm] [--code 600519]
输出自动脱敏（不打印任何 URL/Key/端点配置）。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _safe(text) -> str:
    from valuation_expert.redact import redact_text
    return redact_text(text)[:300]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--llm-only", action="store_true")
    ap.add_argument("--code", default="600519")
    ap.add_argument("--llm-timeout", type=float, default=40.0)
    ap.add_argument("--llm-attempts", type=int, default=3)
    ap.add_argument("--llm-rounds", type=int, default=1, help="整轮探测次数（网关抖动等待重试）")
    ap.add_argument("--llm-round-wait", type=float, default=0.0, help="两轮之间的等待秒数")
    ap.add_argument("--llm-non-fatal", action="store_true",
                    help="LLM 预检失败只告警不退出非零（prepare 阶段用：交给各 shard 预检重试/熔断，避免整轮任务被网关抖动打断）")
    args = ap.parse_args()

    ok = True
    if not args.llm_only:
        try:
            from valuation_expert.data_sources import DataFetcher
            f = DataFetcher(timeout=15)
            d = f.fetch_all(args.code)
            if not (d.get("quote") or {}).get("price"):
                raise RuntimeError("行情价格缺失")
            if len((d.get("finance") or {}).get("income") or []) < 2:
                raise RuntimeError("财务数据不足")
            if not (d.get("profile") or {}).get("industry"):
                raise RuntimeError("公司简况缺失")
            print(f"[PASS] 数据源预检 {args.code} "
                  f"price={(d['quote'] or {}).get('price')} "
                  f"finance={len((d.get('finance') or {}).get('income') or [])} "
                  f"segments={len(d.get('segments') or [])} "
                  f"forecast={len(d.get('forecast') or [])}")
        except Exception as e:  # noqa: BLE001
            print(f"[FAIL] 数据源预检: {_safe(type(e).__name__ + ': ' + str(e))}")
            ok = False

    if not args.skip_llm:
        try:
            from valuation_expert.config import load_config
            import requests as _rq
            cfg = load_config(ROOT)
            if not (cfg.llm.base_url and cfg.llm.api_key and cfg.llm.model):
                raise RuntimeError("LLM 配置缺失（检查 Secrets）")
            s = _rq.Session()
            s.trust_env = False
            models = [cfg.llm.model] + [m for m in (cfg.llm.fallback_models or []) if m != cfg.llm.model]
            last_err = None

            def _probe_models():
                """逐个候选模型各试 llm_attempts 次；全部失败返回最后一个异常。"""
                _last = None
                for model in models:
                    try:
                        for _attempt in range(max(1, args.llm_attempts)):
                            try:
                                resp = s.post(
                                    cfg.llm.base_url.rstrip("/") + "/chat/completions",
                                    headers={"Authorization": f"Bearer {cfg.llm.api_key}",
                                             "Content-Type": "application/json"},
                                    json={"model": model,
                                          "messages": [{"role": "user", "content": "只回复：OK"}],
                                          "max_tokens": 8, "temperature": 0},
                                    timeout=args.llm_timeout)
                                if resp.status_code != 200:
                                    raise RuntimeError(f"HTTP {resp.status_code}")
                                body = resp.json()
                                content = (((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                                if not str(content).strip():
                                    raise RuntimeError("LLM 返回空内容")
                                print(f"[PASS] LLM 预检（模型已配置，响应正常，第 {models.index(model)+1} 个候选）")
                                return None
                            except Exception as me:  # noqa: BLE001
                                _last = me
                                if _attempt < max(1, args.llm_attempts) - 1:
                                    # 退避重试：网关偶发 30s 级连接超时时，给后面几次尝试留出恢复时间
                                    time.sleep(3 * (_attempt + 1))
                    except Exception as me:  # noqa: BLE001
                        _last = me
                return _last

            # 2027-01-01：网关抖动（ConnectTimeout）不应让整个分片 100 只直接放弃；多轮等待重试
            rounds = max(1, int(args.llm_rounds))
            for _r in range(rounds):
                last_err = _probe_models()
                if last_err is None:
                    break
                if _r < rounds - 1:
                    print(f"[WAIT] LLM 预检第 {_r + 1} 轮失败（{type(last_err).__name__}），"
                          f"{args.llm_round_wait:.0f}s 后重试")
                    time.sleep(max(0.0, float(args.llm_round_wait)))
            if last_err is not None:
                raise last_err
            # 2026-12-31：research 搜索模型单独预检（联网搜索启用时；不打印地址/密钥）
            if getattr(cfg, "search_supplement", False):
                sm = str(getattr(cfg, "search_model", "research") or "research").strip()
                try:
                    r2 = s.post(
                        cfg.llm.base_url.rstrip("/") + "/chat/completions",
                        headers={"Authorization": f"Bearer {cfg.llm.api_key}",
                                 "Content-Type": "application/json"},
                        json={"model": sm,
                              "messages": [{"role": "user", "content": "只回复：OK"}],
                              "max_tokens": 8, "temperature": 0},
                        timeout=args.llm_timeout)
                    if r2.status_code != 200:
                        raise RuntimeError(f"HTTP {r2.status_code}")
                    b2 = r2.json()
                    c2 = (((b2.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                    if not str(c2).strip():
                        raise RuntimeError("research 返回空内容")
                    print("[PASS] research 搜索模型预检（响应正常）")
                except Exception as re_err:  # noqa: BLE001
                    print(f"[FAIL] research 搜索模型预检: {_safe(type(re_err).__name__ + ': ' + str(re_err))}")
                    ok = False
        except Exception as e:  # noqa: BLE001
            print(f"[FAIL] LLM 预检: {_safe(type(e).__name__ + ': ' + str(e))}")
            ok = False

    if not ok and args.llm_non_fatal and not args.llm_only:
        # 数据源预检已通过、仅 LLM 未通过：按非致命处理（shard 级预检仍会等待重试并写重试标记）
        print("PREFLIGHT OK（LLM 预检未通过但按非致命处理：交由各 shard 预检等待重试/熔断）")
        return 0
    print("PREFLIGHT OK" if ok else "PREFLIGHT FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
