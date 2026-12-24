# -*- coding: utf-8 -*-
"""LLM 连续失败熔断（2026-11-17，2026-12 长期运行加固）

问题：网关整站故障时，程序会持续无效重试。实测 11-17 上午 上游网关全挂，
     46 分钟内打了 1422 次 503、累积 393 个失败才被人工发现；
     下午 7864 抖动，5 小时只跑 54 只（31 次硬超时 × 900s 白等 4-5 小时）。

做法：进程内滑动窗口 + 连续失败计数。达到阈值 → 写 .batch_paused 并抛
     CircuitOpen 让批量任务尽早退出。

判定（任一满足）：
- 窗口内失败次数 >= GUZHI_LLM_BREAKER_THRESHOLD（默认 20）
- 连续失败次数 >= GUZHI_LLM_BREAKER_CONSECUTIVE（默认 6）
- 认证/权限类致命错误（fatal=True，例如账号 sign-in expired）立即熔断

窗口默认 10 分钟，可通过 GUZHI_LLM_BREAKER_WINDOW 调整。
LLMClient 在每次失败 attempt 上调用 record_failure（而不是一次请求只在
最后记一次），因此慢超时场景也能在有限时间内触发。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

_THRESHOLD = int(os.environ.get("GUZHI_LLM_BREAKER_THRESHOLD", "20"))
_CONSECUTIVE_THRESHOLD = int(os.environ.get("GUZHI_LLM_BREAKER_CONSECUTIVE", "6"))
_WINDOW_S = float(os.environ.get("GUZHI_LLM_BREAKER_WINDOW", "600"))
_MIN_INTERVAL = float(os.environ.get("GUZHI_LLM_BREAKER_MIN_INTERVAL", "1.0"))

_fail_times: list[float] = []
_consecutive = 0
_last_record = 0.0
_tripped = False


class CircuitOpen(RuntimeError):
    """熔断开路：批量任务应尽早退出，不要继续烧失败"""


def _pause_file() -> Path:
    env = os.environ.get("GUZHI_BREAKER_PAUSE_FILE", "").strip()
    if env:
        return Path(env)
    root = Path(__file__).resolve().parent.parent
    return root / ".batch_paused"


def _trip(msg: str) -> None:
    global _tripped
    _tripped = True
    try:
        p = _pause_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
            "处理上游后删除本文件并重启进程即可恢复。\n",
            encoding="utf-8")
    except Exception:
        pass
    raise CircuitOpen(msg)


def record_success() -> None:
    """成功即清空窗口与连续失败计数"""
    global _fail_times, _consecutive
    _fail_times = []
    _consecutive = 0


def record_failure(reason: str = "", fatal: bool = False) -> None:
    """记一次失败 attempt；达阈值则开路（写 .batch_paused + 抛 CircuitOpen）

    Args:
        reason: 脱敏后的错误描述
        fatal: 认证/权限/额度等致命错误；True 时立即开路，不再等阈值
    """
    global _fail_times, _last_record, _consecutive, _tripped

    if _tripped:
        raise CircuitOpen(f"LLM 熔断已触发（上一次失败: {reason[:160]}）")

    now = time.time()
    # 同一秒内重复记录只记一次，避免日志噪声放大；fatal 错误必须立即处理
    if not fatal and now - _last_record < _MIN_INTERVAL:
        return
    _last_record = now

    if fatal:
        _fail_times.append(now)
        _consecutive += 1
        msg = (f"LLM 认证/权限类致命错误，立即熔断。最后错误：{reason[:160]}")
        _trip(msg)
    _consecutive += 1
    _fail_times.append(now)
    cutoff = now - _WINDOW_S
    _fail_times = [t for t in _fail_times if t >= cutoff]

    if len(_fail_times) >= _THRESHOLD or _consecutive >= _CONSECUTIVE_THRESHOLD:
        msg = (f"LLM 连续失败熔断：{_WINDOW_S/60:.0f} 分钟内失败 "
               f"{len(_fail_times)} 次，连续失败 {_consecutive} 次 "
               f"（阈值 {_THRESHOLD}/{_CONSECUTIVE_THRESHOLD}）。"
               f"最后错误：{reason[:160]}")
        _trip(msg)


def is_tripped() -> bool:
    if _tripped:
        return True
    try:
        if _pause_file().exists():
            return True
    except Exception:
        pass
    return False


def reset() -> None:
    """测试/人工恢复用"""
    global _fail_times, _consecutive, _last_record, _tripped
    _fail_times = []
    _consecutive = 0
    _last_record = 0.0
    _tripped = False


def stats() -> dict:
    now = time.time()
    cutoff = now - _WINDOW_S
    recent = [t for t in _fail_times if t >= cutoff]
    return {"tripped": _tripped, "recent_failures": len(recent),
            "consecutive_failures": _consecutive,
            "threshold": _THRESHOLD, "consecutive_threshold": _CONSECUTIVE_THRESHOLD,
            "window_s": _WINDOW_S}
