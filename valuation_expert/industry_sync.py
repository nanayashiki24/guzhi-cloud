# -*- coding: utf-8 -*-
"""通达信一级行业映射在线同步（容器内可自动运行，不依赖通达信客户端）

原理（2026-11-12 验证）：
    `tdxhy.cfg` 是通达信客户端的行业配置文件，但它**托管在行情服务器上**，
    用 7709 协议的 `get_report_file("tdxhy.cfg", offset)` 可直接分块下载，
    无需安装/运行通达信客户端。

文件格式（每行一条，`|` 分隔）：
    0|000001|T1001|||X500102
    │  │      │        └─ 字段6：X + 2 位 = 一级行业代码（X50=银行）
    │  │      └─ 字段3：通达信内部行业代码
    │  └─ 股票代码
    └─ 市场（0=深，1=沪）

写入位置：优先 `nas/industry_map.json`（容器内 rw 挂载，可直接落盘）；
          PC 上同时写 `research/industry_map.json`（发布版）。
          容器内 research/ 是只读挂载，写入失败会静默跳过。

调用方：
    nas/scheduler.py 的月度自动刷新（label=industry-refresh）
    nas/web_admin.py 的手动动作 industry
    fetch_tdx_industry.py（PC 命令行）
"""
from __future__ import annotations

import json
import logging
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW_NAME = "tdxhy.cfg"

CHUNK = 30000
MAX_ROUNDS = 200
MIN_VALID_ENTRIES = 500      # 少于这个数视为下载异常，拒绝覆盖

# X 码 → 一级行业名（30 个，与 TDX 881 行业指数一一对应）
X_TO_NAME = {
    "X10": "煤炭", "X11": "石油", "X12": "化工", "X13": "钢铁",
    "X14": "有色", "X15": "建材", "X20": "农林牧渔", "X21": "食品饮料",
    "X22": "纺织服饰", "X23": "轻工制造", "X24": "家电", "X25": "商贸",
    "X26": "汽车", "X27": "医药医疗", "X30": "电力设备", "X31": "国防军工",
    "X32": "机械设备", "X40": "电子", "X41": "通信", "X42": "计算机",
    "X43": "传媒", "X50": "银行", "X51": "非银金融", "X52": "建筑",
    "X53": "房地产", "X60": "社会服务", "X61": "交通运输", "X62": "公用事业",
    "X63": "环保", "X99": "综合",
}


_logger = logging.getLogger(__name__)


def _log(msg: str) -> None:
    """统一走 logging（调度器/批量任务共用同一 handler），无 handler 时 print"""
    if _logger.handlers or logging.getLogger().handlers:
        _logger.info(msg)
    else:
        print(msg, flush=True)


def _import_tdx():
    from pytdx.hq import TdxHq_API  # noqa
    return TdxHq_API


def connect(timeout: float = 8.0):
    from .endpoints import get as _ep_get
    servers = _ep_get("tdx_hosts") or []
    if isinstance(servers, str):
        servers = [x.strip() for x in servers.split(",") if x.strip()]
    if not servers:
        _log("缺少数据源端点配置 tdx_hosts，无法同步行业映射")
        return None, None
    TdxHq_API = _import_tdx()
    for ip in servers:
        api = TdxHq_API()
        try:
            if api.connect(ip, 7709, time_out=timeout):
                return api, ip
        except Exception:
            continue
        try:
            api.disconnect()
        except Exception:
            pass
    return None, None


def download_cfg(api) -> bytes:
    """分块下载 tdxhy.cfg（服务器单块上限 30000 字节）"""
    buf = b""
    off = 0
    for _ in range(MAX_ROUNDS):
        r = api.get_report_file(RAW_NAME, off) or {}
        cs = int(r.get("chunksize") or 0)
        if cs <= 0:
            break
        buf += r.get("chunkdata") or b""
        off += cs
        if cs < CHUNK:
            break
    return buf


def parse_cfg(raw: bytes) -> dict[str, dict]:
    """→ {code6: {"industry": 一级行业名, "tdx_l3": 三级行业码}}

    字段3 是通达信三级行业码（T1203 / T020406），产品级分组用它；
    字段6 前 3 位是 X 一级行业码（X40 / X12），作为兜底分组。
    """
    txt = raw.decode("utf-8", errors="ignore")
    out: dict[str, dict] = {}
    unknown: Counter = Counter()
    for line in txt.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 6:
            continue
        code = parts[1].strip()
        if len(code) != 6 or not code.isdigit():
            continue
        name = X_TO_NAME.get(parts[5].strip()[:3])
        if not name:
            unknown[parts[5].strip()[:3]] += 1
            continue
        # 2026-11-15：字段6 是完整的通达信三级码（X520201 = X52 建筑 /
        # X5202 基础建设 / X520201 基建工程），与 F9 的 tdxhy_L1/L2/L3 标签一致。
        # 之前只截前 3 位（X52）→ 用一级行业选同业，导致「路桥施工配铝模板」。
        xfull = parts[5].strip()
        out[code] = {
            "industry": name,                        # L1 行业名（30 个）
            "tdx_l1": xfull[:3],                     # X52
            "tdx_l2": xfull[:5] if len(xfull) >= 5 else xfull,   # X5202
            "tdx_l3": xfull if len(xfull) >= 5 else None,        # X520201（最细）
        }
    if unknown:
        _log(f"未知 X 码 {len(unknown)} 种（{sum(unknown.values())} 行），样例 "
             f"{unknown.most_common(3)}")
    return out


def _pool_meta() -> tuple[dict, dict]:
    """从固定池取 名称/市值（用于同业市值相近选样）"""
    names, mcap = {}, {}
    p = ROOT / "data" / "seed" / "pool_week.json"
    if not p.exists():
        import os
        env = os.environ.get("GUZHI_OUTPUT_DIR", "").strip()
        if env:
            p = Path(env) / "data" / "pool_week.json"
    if not p.exists():
        p = Path(r"Z:\100.项目\guzhi-nas-output\data\pool_week.json")
    if p.exists():
        try:
            pool = json.loads(p.read_text(encoding="utf-8"))
            for s in pool.get("stocks", []):
                names[s["code"]] = s.get("name")
                mcap[s["code"]] = s.get("market_cap_yi")
        except Exception:
            pass
    return names, mcap


def build_map(ind_of: dict[str, dict]) -> dict:
    names, mcap = _pool_meta()
    out = {}
    for c, v in ind_of.items():
        out[c] = {
            "industry": v.get("industry"),
            "tdx_l1": v.get("tdx_l1"),
            "tdx_l2": v.get("tdx_l2"),
            "tdx_l3": v.get("tdx_l3"),
            "name": names.get(c),
            "mcap": mcap.get(c),
        }
    return out


def _write_targets() -> list[Path]:
    """可写落盘位置：nas/ 优先（容器 rw）；research/ 仅 PC 可写"""
    return [ROOT / "data" / "seed" / "industry_map.json"]


def _atomic_write(path: Path, text: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        return True
    except Exception as e:
        _log(f"写入失败 {path}: {e}")
        return False


def refresh(dry_run: bool = False, verbose: bool = True) -> dict:
    """执行一次同步。返回 {ok, entries, industries, written, pool_coverage}"""
    stats = {"ok": False, "entries": 0, "industries": 0,
             "written": [], "pool_coverage": "0/0", "source_ip": ""}
    api, ip = connect()
    if api is None:
        _log("所有行情服务器均不可达，保留现有映射")
        return stats
    stats["source_ip"] = ip
    try:
        raw = download_cfg(api)
    finally:
        try:
            api.disconnect()
        except Exception:
            pass

    if len(raw) < 10000:
        _log(f"下载内容异常（{len(raw)} 字节），保留现有映射")
        return stats

    ind_of = parse_cfg(raw)
    if len(ind_of) < MIN_VALID_ENTRIES:
        _log(f"解析结果过少（{len(ind_of)} 条），保留现有映射")
        return stats

    m = build_map(ind_of)
    names, _ = _pool_meta()
    covered = sum(1 for c in names if m.get(c, {}).get("industry"))
    dist = Counter(v["industry"] for v in m.values() if v.get("industry"))

    stats.update(ok=True, entries=len(m), industries=len(dist),
                 pool_coverage=f"{covered}/{len(names)}")

    if verbose:
        _log(f"{ip} → {len(raw):,}B, {len(m)} 只有行业, {len(dist)} 个行业, "
             f"池内覆盖 {stats['pool_coverage']}")

    if dry_run:
        return stats

    text = json.dumps(m, ensure_ascii=False, indent=0)
    for p in _write_targets():
        if _atomic_write(p, text):
            stats["written"].append(str(p))
    # 原始文件留档（尽力而为）
    try:
        (ROOT / "data" / "seed" / RAW_NAME).write_bytes(raw)
    except Exception:
        pass
    return stats


if __name__ == "__main__":
    r = refresh(dry_run="--dry-run" in sys.argv)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    sys.exit(0 if r["ok"] else 1)
