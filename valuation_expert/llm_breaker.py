# -*- coding: utf-8 -*-
"""LLM 连续失败熔断（2026-11-17）

问题：网关整站故障时，程序会持续无效重试。实测 11-17 上午 上游网关 上游全挂，
     46 分钟内打了 1422 次 503、累积 393 个失败才被人工发现；
     下午 7864 抖动，5 小时只跑 54 只（31 次硬超时 × 900s 白等 4-5 小时）。

做法：进程内滑动窗口计数。连续/近窗失败达到阈值 → 写入 .batch_paused
     并抛 CircuitOpen 让批量任务尽早退出，避免烧掉整批。

判定：窗口 10 分钟内失败 ≥ N 次（默认 20）即开路。
      既覆盖「整站 503」也覆盖「高频零散 5xx/超时」。

恢复：熔断后写 .batch_paused，需要人工处理上游后删标记重启（与既有风控流程一致）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

_THRESHOLD = int(os.environ.get("GUZHI_LLM_BREAKER_THRESHOLD", "20"))
_WINDOW_S = float(os.environ.get("GUZHI_LLM_BREAKER_WINDOW", "600"))
_MIN_INTERVAL = 1.0        # 同秒多次失败只记一次，避免日志噪声放大计数

_fail_times: list[float] = []
_last_record = 0.0
_tripped = False


class CircuitOpen(RuntimeError):
    """熔断开路：批量任务应尽早退出，不要继续烧失败"""


def _pause_file() -> Path:
    root = Path(__file__).resolve().parent.parent
    return root / ".batch_paused"


def record_success() -> None:
    """成功即清空窗口（连续失败语义）"""
    global _fail_times, _tripped
    if _fail_times:
        _fail_times = []


def record_failure(reason: str = "") -> None:
    """记一次失败；达阈值则开路（写 .batch_paused + 抛 CircuitOpen）"""
    global _fail_times, _last_record, _tripped

    now = time.time()
    if now - _last_record < _MIN_INTERVAL:
        return
    _last_record = now

    _fail_times.append(now)
    cutoff = now - _WINDOW_S
    _fail_times = [t for t in _fail_times if t >= cutoff]

    if len(_fail_times) >= _THRESHOLD and not _tripped:
        _tripped = True
        msg = (f"LLM 连续失败熔断：{_WINDOW_S/60:.0f} 分钟内失败 "
               f"{len(_fail_times)} 次（阈值 {_THRESHOLD}）。最后错误：{reason[:160]}")
        try:
            p = _pause_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
                "处理上游后删除本文件并重启容器即可恢复。\n",
                encoding="utf-8")
        except Exception:
            pass
        raise CircuitOpen(msg)


def is_tripped() -> bool:
    return _tripped


def reset() -> None:
    """测试/人工恢复用"""
    global _fail_times, _tripped
    _fail_times = []
    _tripped = False


def stats() -> dict:
    now = time.time()
    cutoff = now - _WINDOW_S
    recent = [t for t in _fail_times if t >= cutoff]
    return {"tripped": _tripped, "recent_failures": len(recent),
            "threshold": _THRESHOLD, "window_s": _WINDOW_S}
