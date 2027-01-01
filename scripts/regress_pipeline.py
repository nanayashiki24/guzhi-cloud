#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线管线回归：真实底座 fetch → 画像 → 规则路由 → Recipe → 伪 LLM（回显 Recipe caps）→ 预校正/买点/校验。

目的：在不消耗 LLM 额度的情况下，复现“云端校验失败”类问题（validator 旧规则 vs Recipe caps、
旧锚双写、占位结构被覆盖、单位错配等），并验证修复后 41 只失败股能走通。

用法：
  python scripts/regress_pipeline.py --codes 000026,000050            # 指定代码
  python scripts/regress_pipeline.py --codes-file failed.txt          # 从文件读
  可选：--template output/data/002475.js（伪 LLM 输出模板，默认取 output/data 下任一文件）
        --raw-cache output/cache/raw（底座数据本地缓存，24h 内复用，避免重复打数据源）
        --no-fetch（只用缓存；缺缓存的代码跳过）

注意：伪 LLM 故意 cross 首行不带“含债/PB”字样、buyZone 用 0.9 折、levels 略越界，
以验证 validator 豁免、透镜行补全、买点纪律与预校正都能把它们拉回一致。
输出写到临时目录，不触碰 output/data 线上产物。
"""
from __future__ import annotations

import argparse
import ast
import copy
import json
import logging
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from valuation_expert.config import load_config  # noqa: E402
from valuation_expert.batch_runner import ValuationEngine  # noqa: E402

FAILED_41 = [
    "000027", "000050", "000060", "000063", "000151", "000155", "000301", "000422", "000501", "000505",
    "000537", "000543", "000544", "000703", "000708", "000728", "000755", "000776", "000777", "001202",
    "001221", "001278", "001289", "002001", "002057", "002066", "002068", "002077", "002139", "002142",
    "002145", "002362", "002432", "002440", "002456", "002459", "002469", "002493", "002522", "002541",
    "002600", "002642", "002648",
]
EXTRA = ["000026", "000050"]


def load_template(path: Path | None) -> dict:
    if path is None:
        cands = sorted((ROOT / "output" / "data").glob("*.js")) if (ROOT / "output" / "data").exists() else []
        if not cands:
            raise SystemExit("找不到模板：请用 --template 指定一个 output/data/*.js")
        path = cands[0]
    s = path.read_text(encoding="utf-8")
    k = s.index('window.GUZHI["')
    i, j = s.index("{", k), s.rindex("}")
    return json.loads(s[i:j + 1])


def market_of(code: str) -> str:
    return "sh" if code.startswith(("6", "9", "5")) else ("bj" if code.startswith(("4", "8")) else "sz")


class RawCacheFetcher:
    """包装真实 DataFetcher：fetch_all 结果落盘缓存（24h），其余方法原样转发。"""

    def __init__(self, inner, cache_dir: Path, allow_fetch: bool = True):
        self._inner = inner
        self._dir = cache_dir
        self._allow = allow_fetch
        self.hits = 0
        self.misses = 0

    def fetch_all(self, code: str) -> dict:
        f = self._dir / f"{code}.json"
        if f.exists() and time.time() - f.stat().st_mtime < 24 * 3600:
            self.hits += 1
            return json.loads(f.read_text(encoding="utf-8"))
        if not self._allow:
            raise RuntimeError(f"no-fetch 模式且无缓存: {code}")
        self.misses += 1
        raw = self._inner.fetch_all(code)
        self._dir.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return raw

    def __getattr__(self, name):
        return getattr(self._inner, name)


class EchoLLM:
    """伪 LLM：从 user prompt 里读 Recipe caps，按模板生成一份“结构合法但略带瑕疵”的 JSON。"""

    def __init__(self, template: dict):
        self.template = template
        self.calls = 0
        self.code = ""

    @staticmethod
    def _recipe_caps(user: str) -> dict | None:
        m = re.search(r"- caps: (\{.*?\})\n", user, re.S)
        if not m:
            return None
        try:
            return ast.literal_eval(m.group(1))
        except Exception:
            return None

    def chat_json(self, system: str, user: str, **kw):
        self.calls += 1
        caps = self._recipe_caps(user)
        d = copy.deepcopy(self.template)
        # 代码由 harness 在调用前设置（self.code）；名称/股本从底座缓存读取（模拟真实 LLM 抄数）
        code = str(getattr(self, "code", "") or d.get("code"))
        d["code"] = code
        d["market"] = market_of(str(code))
        d["symbol"] = d["market"] + str(code)
        raw = {}
        if getattr(self, "fetcher", None) is not None:
            try:
                raw = self.fetcher.fetch_all(code) or {}
            except Exception:
                raw = {}
        q = raw.get("quote") or {}
        if isinstance(q.get("total_shares"), (int, float)) and q["total_shares"] > 0:
            d["shares"] = q["total_shares"]
        if raw.get("name"):
            d["name"] = raw["name"]
        snap = d.get("snapshot") if isinstance(d.get("snapshot"), dict) else {}
        snap["price"] = q.get("price")
        snap["marketCap"] = q.get("market_cap")
        sc = d.setdefault("scenarios", {})
        if caps and all(isinstance(caps.get(k), (int, float)) for k in ("bearCap", "baseCap", "bullCap")):
            bear, base, bull = caps["bearCap"], caps["baseCap"], caps["bullCap"]
            shares = d.get("shares") or 1.0
            rows = [{"name": "主透镜情景", "bear": round(bear * 0.6, 2), "base": round(base * 0.6, 2), "bull": round(bull * 0.6, 2)},
                    {"name": "辅助情景", "bear": round(bear * 0.4, 2), "base": round(base * 0.4, 2), "bull": round(bull * 0.4, 2)},
                    {"name": "归母口径加总", "bear": bear, "base": base, "bull": bull, "total": True}]
            sc["main"] = rows
            # 故意不带“含债/PB”首锚、buyZone 用 0.9 折、buyLine 文本略长，验证豁免/补行/买点纪律
            sc["cross"] = [
                {"name": "利润×PE 数量表", "bear": f"PE {round(bear / max(base, 0.01) * 10, 1)}×",
                 "base": f"PE {round(base / max(base, 0.01) * 10, 1)}×", "bull": f"PE {round(bull / max(base, 0.01) * 10, 1)}×"},
                {"name": "同业 PE 中位数交叉", "bear": "15×", "base": "18×", "bull": "22×"},
            ]
            lo, hi, mid = round(bear / shares, 2), round(bull / shares, 2), round(base / shares, 2)
            sc.update({"bearCap": bear, "baseCap": base, "bullCap": bull})
            d["fairRange"] = {"low": lo, "high": hi, "text": f"{lo} ~ {hi} 元", "capText": f"对应市值 {bear} ~ {bull} 亿元",
                              "lowCap": bear, "highCap": bull}
            d["midPoint"] = mid
            d["levels"] = {"fairLow": lo, "fairHigh": hi, "buyZone": round(mid * 0.9, 2), "watchLine": mid, "midPoint": mid}
            d["buyLine"] = {"zone": round(mid * 0.9, 2), "watch": mid, "text": f"≤ {round(mid * 0.9, 2)} 元",
                            "watchText": f"≤ {mid} 元进入偏低区", "zoneNote": "参考"}
            z = d.get("zones") or []
            if len(z) == 4:
                for zz, (mn, mx) in zip(z, [(0, round(mid * 0.9, 2)), (round(mid * 0.9, 2), mid), (mid, hi), (hi, 9999)]):
                    zz["min"], zz["max"] = mn, mx
        return d

    def chat(self, *a, **k):  # 路由/搜索等其它调用一律不走真模型
        raise RuntimeError("EchoLLM 不支持 chat()；请关闭 llm_route / search_supplement")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="")
    ap.add_argument("--codes-file", default="")
    ap.add_argument("--template", default="")
    ap.add_argument("--raw-cache", default=str(ROOT / "output" / "cache" / "raw"))
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--all-failed", action="store_true", help="41 只失败股 + 飞亚达 + 深天马")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    codes: list[str] = []
    if args.codes:
        codes += [c.strip() for c in args.codes.split(",") if c.strip()]
    if args.codes_file:
        codes += [l.strip() for l in Path(args.codes_file).read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.all_failed:
        codes += FAILED_41 + EXTRA
    codes = list(dict.fromkeys(codes))
    if not codes:
        ap.error("请提供 --codes / --codes-file / --all-failed")

    template = load_template(Path(args.template) if args.template else None)
    cfg = load_config(ROOT)
    tmp_out = Path(tempfile.mkdtemp(prefix="guzhi_regress_"))
    cfg.output.dir = str(tmp_out)
    cfg.search_supplement = False
    cfg.method_routing.llm_route = False
    engine = ValuationEngine(cfg)
    engine.fetcher = RawCacheFetcher(engine.fetcher, Path(args.raw_cache), allow_fetch=not args.no_fetch)
    engine.llm = EchoLLM(template)
    engine.llm.fetcher = engine.fetcher

    rows, failed = [], []
    for code in codes:
        t0 = time.time()
        engine.llm.code = code
        try:
            ok, data, errs = engine.value_single(code, auto_fix=False, prep=None)
        except Exception as e:  # noqa: BLE001
            ok, data, errs = False, {}, [f"EXC {type(e).__name__}: {e}"]
        sc = (data or {}).get("scenarios") or {}
        lv = (data or {}).get("levels") or {}
        row = {
            "code": code, "name": (data or {}).get("name", ""), "ok": ok,
            "playbook": (data or {}).get("playbook"), "status": (data or {}).get("valuationStatus"),
            "actionable": (data or {}).get("actionableBuy"),
            "caps": [sc.get("bearCap"), sc.get("baseCap"), sc.get("bullCap")],
            "buy": lv.get("buyZone"), "mid": lv.get("midPoint"),
            "errors": [str(e)[:160] for e in (errs or [])][:4], "s": round(time.time() - t0, 1),
        }
        rows.append(row)
        if not ok:
            failed.append(row)
        print(f"{'OK ' if ok else 'ERR'} {code} {row['name'][:6]:6s} pb={str(row['playbook']):16s} "
              f"status={str(row['status']):18s} actionable={row['actionable']} caps={row['caps']} "
              f"buy={row['buy']} mid={row['mid']} {row['s']}s"
              + (f" | {'; '.join(row['errors'])}" if row["errors"] else ""))
    print(f"\n== {len(rows) - len(failed)}/{len(rows)} 通过；raw 缓存 hits={engine.fetcher.hits} misses={engine.fetcher.misses}; "
          f"输出目录 {tmp_out}")
    for r in failed:
        print("  FAIL", r["code"], r["name"], r["playbook"], r["status"], "|", " || ".join(r["errors"]))
    (tmp_out / "regress_summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
