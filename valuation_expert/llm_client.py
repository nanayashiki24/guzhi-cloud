"""LLM 客户端模块

支持 OpenAI 兼容 API（v1/chat/completions），
可自定义 base_url / api_key / model / 推理强度。

长期运行保护：
- 区分致命错误（401/403、账号过期、无效 key、额度）与临时错误（超时/5xx/连接）
- 致命错误不重试，并立即触发熔断
- 临时错误有限重试，退避带随机抖动
- OpenAI SDK 内部重试关闭，统一由本客户端控制次数
- 硬看门狗超时后重建客户端，避免泄漏连接/线程
"""

import json
import random
import re
import threading
import time
import logging
from datetime import datetime
from typing import Optional

from openai import OpenAI

from .config import LLMConfig

logger = logging.getLogger(__name__)

# 防止底层 HTTP 日志把网关地址/请求 URL 打到公开的 Actions 日志里
for _lib in ("httpx", "httpx2", "httpcore", "openai", "urllib3"):
    logging.getLogger(_lib).setLevel(logging.WARNING)


class LLMError(RuntimeError):
    """LLM 调用失败的基类，保留错误分类供批量任务处理。"""

    def __init__(self, message: str, *, kind: str = "unknown",
                 retryable: bool = False, fatal: bool = False, status=None):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.fatal = fatal
        self.status = status


class LLMAuthError(LLMError):
    """认证/权限/额度类错误：重试无意义，需人工处理账号。"""

    def __init__(self, message: str, *, status=None):
        super().__init__(message, kind="auth", retryable=False, fatal=True, status=status)


class LLMTransientError(LLMError):
    """超时/5xx/连接类错误：已按策略重试后仍失败。"""

    def __init__(self, message: str, *, kind: str = "transient", status=None):
        super().__init__(message, kind=kind, retryable=True, fatal=False, status=status)


class LLMRequestError(LLMError):
    """请求参数/协议类错误：当前请求不宜重试。"""

    def __init__(self, message: str, *, kind: str = "request", status=None):
        super().__init__(message, kind=kind, retryable=False, fatal=False, status=status)


_MODEL_MISSING_PATTERNS = (
    "model_not_found", "model not found", "unknown provider",
    "does not exist", "no such model", "model_not_available",
)
_FATAL_PATTERNS = (
    "sign-in has expired", "sign-in expired", "sign in has expired",
    "invalid api key", "invalid_api_key", "incorrect api key",
    "unauthorized", "permission_error", "permission denied",
    "forbidden", "account deactivated", "account suspended",
    "insufficient_quota", "insufficient quota", "quota exceeded",
    "billing hard limit", "billing_not_active",
)


def _error_status(exc: Exception):
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    try:
        return int(status) if status is not None else None
    except Exception:  # noqa: BLE001
        return None


def classify_llm_error(exc: Exception) -> dict:
    """将异常归类为 {kind, retryable, fatal, status}。"""
    if isinstance(exc, LLMError):
        return {"kind": exc.kind, "retryable": exc.retryable,
                "fatal": exc.fatal, "status": exc.status}

    status = _error_status(exc)
    text = str(exc).lower()
    cls_name = type(exc).__name__.lower()

    if any(p in text for p in _MODEL_MISSING_PATTERNS):
        return {"kind": "model_missing", "retryable": False, "fatal": False, "status": status}

    if status in (401, 403) or any(p in text for p in _FATAL_PATTERNS):
        return {"kind": "auth", "retryable": False, "fatal": True, "status": status}

    if "cooldown" in text or status == 429 or "rate limit" in text or "too many requests" in text:
        # insufficient_quota 已在上面作为 fatal 拦截；这里剩余是可恢复限流
        return {"kind": "rate_limit", "retryable": True, "fatal": False, "status": status}

    if (isinstance(exc, TimeoutError) or "timeout" in cls_name or "timeout" in text
            or "timed out" in text or "硬超时" in text or status in (408, 504)):
        return {"kind": "timeout", "retryable": True, "fatal": False, "status": status}

    if ("connection" in cls_name or "connect" in cls_name
            or "connection" in text or "connection reset" in text):
        return {"kind": "connection", "retryable": True, "fatal": False, "status": status}

    if status is not None and status >= 500:
        return {"kind": "server", "retryable": True, "fatal": False, "status": status}

    if status is not None and 400 <= status < 500:
        return {"kind": "request", "retryable": False, "fatal": False, "status": status}

    if "返回空内容" in text or "empty content" in text:
        return {"kind": "response", "retryable": True, "fatal": False, "status": status}

    # 未知异常保守重试有限次数；熔断器会阻止无限烧请求
    return {"kind": "unknown", "retryable": True, "fatal": False, "status": status}


# 2027-01-01：进程级共享限流/并发闸门（按 base_url 或 shared_rate_group 键）。
# 修复此前主分析 self.llm、路由 _router_llm_client、每次临时新建的 research 实例各有独立 Semaphore/_last_start，
# 3 套 client 互不节流、并发冲击同一网关的问题。测试可通过 config.shared_rate_group 指定独立键隔离。
_SHARED_GATES: dict = {}
_SHARED_GATES_LOCK = threading.Lock()


class _GateState:
    def __init__(self, mc: int):
        self.sem = threading.Semaphore(mc) if mc > 0 else None
        self.rate_lock = threading.Lock()
        self.last_start = 0.0
        # 取更严（更大）的并发限制/最小间隔：由 group 首次建立后共享，但 min_interval 取各实例最大值在 _pace 内动态读取


def _get_shared_gate(key: str, mc: int) -> _GateState:
    with _SHARED_GATES_LOCK:
        g = _SHARED_GATES.get(key)
        if g is None:
            g = _GateState(mc)
            _SHARED_GATES[key] = g
        return g


class LLMClient:
    """OpenAI 兼容 API 客户端"""

    def __init__(self, config: LLMConfig):
        self.config = config
        self._dead_models: dict = {}
        try:
            self._min_interval = max(0.0, float(getattr(config, "min_interval_seconds", 0) or 0))
        except Exception:  # noqa: BLE001
            self._min_interval = 0.0
        try:
            _mc = int(getattr(config, "max_concurrency", 0) or 0)
        except Exception:  # noqa: BLE001
            _mc = 0
        _grp = str(getattr(config, "shared_rate_group", "") or getattr(config, "base_url", "") or "default")
        _gate = _get_shared_gate(_grp, _mc)
        self._sem = _gate.sem
        self._rate_lock = _gate.rate_lock
        self._gate = _gate
        self.client = self._make_client()
        logger.info(f"LLM 客户端初始化: model={config.model}（base_url 已配置）")

    def _build_timeout(self):
        hard = float(self.config.timeout or 240)
        # SDK read timeout 略小于硬看门狗，让 httpx 正常抛出超时；
        # 硬看门狗仍作为“假死连接”的最后防线。
        margin = min(10.0, max(1.0, hard * 0.1))
        read = max(0.2, hard - margin)
        connect = min(15.0, max(0.5, hard))
        write = min(30.0, max(0.5, hard))
        pool = min(15.0, max(0.5, hard))
        try:
            # 优先用 openai SDK 自身导出的 Timeout（3.x 起底层改用 httpx2，
            # 直接传 httpx.Timeout 会因类型不匹配报错）
            from openai import Timeout as _OpenAITimeout
            return _OpenAITimeout(read=read, connect=connect, write=write, pool=pool)
        except Exception:  # noqa: BLE001
            try:
                import httpx
                return httpx.Timeout(timeout=None, read=read, connect=connect,
                                     write=write, pool=pool)
            except Exception:  # noqa: BLE001
                return hard

    def _make_client(self) -> OpenAI:
        # 关闭 SDK 内部重试，统一由本客户端按错误类型控制次数，
        # 避免“3 次外层 × 3 次 SDK 内层”放大成 9 倍请求。
        return OpenAI(
            base_url=self.config.base_url,
            api_key=self.config.api_key,
            timeout=self._build_timeout(),
            max_retries=0,
        )

    def _rebuild_client(self) -> None:
        old = getattr(self, "client", None)
        try:
            self.client = self._make_client()
        except Exception:  # noqa: BLE001
            self.client = old  # 保留旧对象，至少不让后续直接属性错误
            return
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass

    def _sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def _pace(self) -> None:
        """按 min_interval_seconds 串行化请求开始时间并加少量抖动，避免突发。"""
        if self._min_interval <= 0:
            return
        with self._rate_lock:
            now = time.monotonic()
            last_start = getattr(self._gate, "last_start", 0.0)
            wait = self._min_interval - (now - last_start)
            if last_start and wait > 0:
                self._sleep(wait + random.uniform(0, min(1.0, self._min_interval * 0.25)))
            self._gate.last_start = time.monotonic()

    def _schedule_pick(self, hour: Optional[int] = None) -> tuple[str, dict]:
        """模型时段调度（hy4 仅北京时间夜间免费，2026-09-11）。

        每个请求实时判定当前窗口（长跑批跨昼夜自动切换，无需重启），
        返回 (主模型, 窗口参数覆盖)。调度未启用时返回 (config.model, {})。
        容器 TZ=Asia/Shanghai、PC 同为北京时间，localtime 即北京时间。
        """
        sched = getattr(self.config, "model_schedule", None) or {}
        if not sched.get("enabled"):
            return self.config.model, {}
        h = datetime.now().hour if hour is None else hour
        start = int(sched.get("night_start_hour", 23))
        end = int(sched.get("night_end_hour", 7))
        # start > end 为跨午夜窗口（如 23→7）；否则为当日窗口
        night = (h >= start or h < end) if start > end else (start <= h < end)
        model = sched.get("night_model" if night else "daytime_model") or self.config.model
        params = dict(sched.get("night_params" if night else "daytime_params") or {})
        if model != getattr(self, "_last_sched_model", None):
            self._last_sched_model = model
            logger.info(f"模型时段调度：进入{'夜间' if night else '白天'}窗口，主模型 → {model}")
        return model, params

    def _redact(self, text) -> str:
        from .redact import redact_text
        return redact_text(text, extra_secrets=(self.config.base_url, self.config.api_key))

    def _mark_dead(self, model_name: str, ttl: int = 300) -> None:
        self._dead_models[model_name] = time.time() + ttl

    def _record_failure(self, reason: str, fatal: bool = False) -> None:
        """记录一次失败 attempt；CircuitOpen 直接向上抛出。"""
        try:
            from .llm_breaker import record_failure
            record_failure(reason, fatal=fatal)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "CircuitOpen":
                raise

    def _call_with_watchdog(self, kwargs: dict) -> str:
        """执行一次 SDK 调用，并用守护线程做硬看门狗。"""
        _box = {}

        def _worker():
            try:
                _box["resp"] = self.client.chat.completions.create(**kwargs)
            except Exception as _e:  # noqa: BLE001
                _box["err"] = _e

        _t = threading.Thread(target=_worker, daemon=True, name="llm-call")
        _t.start()
        _t.join(timeout=float(self.config.timeout))
        if _t.is_alive():
            # 假死连接：放弃本次尝试并重建客户端，避免旧连接池继续被复用
            self._rebuild_client()
            raise TimeoutError(
                f"LLM 调用硬超时 {self.config.timeout}s（连接假死，放弃本次尝试）")
        if "err" in _box:
            raise _box["err"]
        response = _box.get("resp")
        if response is None:
            raise RuntimeError("LLM 未返回响应对象")
        try:
            choice = response.choices[0]
            content = choice.message.content
            finish_reason = getattr(choice, "finish_reason", None)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"LLM 响应结构异常: {type(e).__name__}") from e
        if not content:
            raise ValueError("LLM 返回空内容")
        if finish_reason == "length":
            raise ValueError("LLM 返回内容被 max_tokens 截断（finish_reason=length）")
        return content

    @staticmethod
    def _cooldown_seconds(err_str: str) -> int:
        reset_s = 60
        m = re.search(r"reset_seconds.{0,3}(\d+)", err_str)
        if m:
            reset_s = min(int(m.group(1)) + 5, 180)
        return reset_s

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> str:
        """发送聊天请求，返回文本响应。

        Raises:
            CircuitOpen: 熔断触发（需停止批量任务）
            LLMAuthError: 认证/权限/额度错误（不应重试）
            LLMRequestError: 请求参数错误（不应重试）
            LLMTransientError: 临时错误在重试耗尽后仍失败
        """
        temp = temperature if temperature is not None else self.config.temperature
        max_tok = max_tokens if max_tokens is not None else self.config.max_tokens

        # 熔断已触发（本进程或 .batch_paused 标记）时直接拒绝新请求，
        # 避免同波次其他线程/修复轮继续打上游。
        try:
            from .llm_breaker import is_tripped as _is_tripped, CircuitOpen as _CircuitOpen
            if _is_tripped():
                raise _CircuitOpen("LLM 熔断已触发（.batch_paused 或本次运行已开路），停止新请求")
        except Exception as _be:
            if type(_be).__name__ == "CircuitOpen":
                raise

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        # 模型时段调度（hy4 仅夜间免费）：本请求的主模型与窗口参数
        sched_model, sched_params = self._schedule_pick()

        # 构建 extra_body（推理强度参数，窗口覆盖优先；兼容 OpenAI / DeepSeek / vLLM 等）
        extra_body = {}
        effort = reasoning_effort if reasoning_effort is not None else sched_params.get("reasoning_effort", self.config.reasoning_effort)
        if effort:
            extra_body["reasoning_effort"] = effort

        # 模型失效自动降级链（网关 preview 模型会下线，2026-09-02 hy4 实证）
        fallbacks = list(getattr(self.config, "fallback_models", None) or [])
        candidates = [sched_model] + [m for m in fallbacks if m != sched_model]
        # 实例级失效缓存（TTL 300s）：降级过的模型 5 分钟内跳过，
        # 到期自动重试——既不粘死也不每请求撞 400
        now_ts = time.time()
        alive = [m for m in candidates if self._dead_models.get(m, 0) < now_ts]
        if not alive:
            alive = [candidates[0]]  # 全冷却则强制重试主模型（可能已恢复）
        candidates = alive

        max_attempts = max(1, int(self.config.max_retries or 1))
        cooldown_waits = 0
        max_cooldown_waits = 2

        for ci, model_name in enumerate(candidates):
            is_last_candidate = ci == len(candidates) - 1
            attempt = 1
            while attempt <= max_attempts:
                try:
                    from .llm_breaker import is_tripped as _is_tripped2, CircuitOpen as _CO2
                    if _is_tripped2():
                        raise _CO2("LLM 熔断已触发，停止后续尝试")
                except Exception as _be2:
                    if type(_be2).__name__ == "CircuitOpen":
                        raise
                logger.debug(f"LLM 请求 model={model_name} attempt {attempt}/{max_attempts}")
                kwargs = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": temp,
                    "max_tokens": max_tok,
                }
                if extra_body:
                    kwargs["extra_body"] = extra_body

                _slot = False
                try:
                    if self._sem is not None:
                        self._sem.acquire()
                        _slot = True
                    self._pace()
                    content = self._call_with_watchdog(kwargs)
                except Exception as e:  # noqa: BLE001
                    if _slot and self._sem is not None:
                        self._sem.release()
                        _slot = False
                    if type(e).__name__ == "CircuitOpen":
                        raise
                    info = classify_llm_error(e)
                    err_str = str(e)
                    reason = self._redact(e)[:240]
                    logger.debug(f"LLM 错误分类: kind={info['kind']} status={info['status']} "
                                 f"retryable={info['retryable']} fatal={info['fatal']}")

                    # 只有模型下线才切换备用模型；认证/权限错误直接熔断，
                    # 因为同一网关下换模型通常共用同一账号池，重试无意义且放大风控压力
                    if info["kind"] == "model_missing" and not is_last_candidate:
                        self._mark_dead(model_name)
                        logger.warning(f"LLM 模型 {model_name} 不可用（{info['kind']}，"
                                       f"缓存失效300s），降级到 {candidates[ci + 1]}")
                        break

                    if info["fatal"]:
                        logger.error(f"LLM 致命错误（不重试）: {reason}")
                        self._record_failure(reason, fatal=True)
                        raise LLMAuthError(
                            f"LLM 认证/权限错误（不重试）: {reason}",
                            status=info["status"])

                    if not info["retryable"]:
                        logger.error(f"LLM 请求错误（不重试）: {reason}")
                        self._record_failure(reason)
                        raise LLMRequestError(
                            f"LLM 请求错误（不重试）: {reason}",
                            kind=info["kind"], status=info["status"])

                    if info["kind"] == "rate_limit" and cooldown_waits < max_cooldown_waits:
                        cooldown_waits += 1
                        wait_s = self._cooldown_seconds(err_str)
                        logger.warning(f"LLM 凭证冷却，等 {wait_s}s 后重试（{cooldown_waits}/"
                                       f"{max_cooldown_waits}）")
                        self._sleep(wait_s)
                        continue

                    # 每次失败 attempt 都计入熔断器（慢超时也能在有限请求内触发）
                    self._record_failure(reason)
                    logger.warning(f"LLM 请求失败 attempt {attempt}/{max_attempts}"
                                   f"（{info['kind']}）: {reason}")

                    if attempt < max_attempts:
                        wait = min(2 ** attempt, 30) + random.uniform(0, 1.0)
                        logger.info(f"等待 {wait:.1f}s 后重试...")
                        self._sleep(wait)
                        attempt += 1
                        continue

                    raise LLMTransientError(
                        f"LLM 请求在 {max_attempts} 次重试后全部失败: {reason}",
                        kind=info["kind"], status=info["status"])
                else:
                    if _slot and self._sem is not None:
                        self._sem.release()
                        _slot = False
                    logger.info(f"LLM 响应成功，长度={len(content)} 字符")
                    # 2026-12-29：chat() 成功同样清零熔断连续失败计数（原只有 chat_json 重置）
                    try:
                        from .llm_breaker import record_success as _record_success
                        _record_success()
                    except Exception:
                        pass
                    return content

        # 所有候选模型都不可用（理论上最后候选会抛错，这里兜底）
        raise LLMTransientError("LLM 所有候选模型均不可用")

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> dict:
        """发送聊天请求并解析 JSON 响应

        自动从 Markdown 代码块中提取 JSON。
        """
        raw = self.chat(system_prompt, user_prompt, temperature=temperature, reasoning_effort=reasoning_effort, max_tokens=max_tokens)

        obj = None
        # 尝试直接解析
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            pass

        # 尝试从 ```json ... ``` 代码块提取
        if obj is None:
            patterns = [
                r'```json\s*\n(.*?)\n\s*```',
                r'```\s*\n(.*?)\n\s*```',
            ]
            for pat in patterns:
                match = re.search(pat, raw, re.DOTALL)
                if match:
                    try:
                        obj = json.loads(match.group(1))
                        break
                    except json.JSONDecodeError:
                        continue

        # 尝试找到第一个 { 和最后一个 }
        if obj is None:
            first = raw.find('{')
            last = raw.rfind('}')
            if first >= 0 and last > first:
                try:
                    obj = json.loads(raw[first:last + 1])
                except json.JSONDecodeError:
                    pass

        # 兜底：推理 token 挤占 max_tokens 导致 JSON 尾部截断时，回退到最近完整闭合位置并补齐括号
        if not isinstance(obj, dict):
            try:
                obj = _repair_truncated_json_obj(raw)
            except Exception:
                obj = None

        if not isinstance(obj, dict):
            raw_preview = self._redact(raw[:200])
            self._record_failure(f"LLM 返回非法 JSON/非对象: {raw_preview}")
            raise ValueError(
                f"无法从 LLM 响应中解析 JSON 对象。响应前500字符: {raw_preview}"
            )

        try:
            from .llm_breaker import record_success
            record_success()
        except Exception:  # noqa: BLE001
            pass
        return obj


def _repair_truncated_json_obj(raw: str):
    """对因 max_tokens 截断的 JSON 对象做保守闭合修复：
    从最后一个完整的 `}` 或 `]` 位置向前回退，闭合未闭合的字符串与括号栈，最多尝试 40 个切点。
    若修复结果含 business_units 则直接返回。
    """
    if not raw or "{" not in raw:
        return None
    s = raw[raw.find("{"):]
    cut_positions = [m.start() + 1 for m in re.finditer(r"[}\]]", s)]
    cut_positions.reverse()
    for pos in cut_positions[:60]:
        frag = s[:pos]
        stack = []
        in_str = False
        esc = False
        for ch in frag:
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch in "{[":
                    stack.append(ch)
                elif ch in "}]":
                    if stack:
                        stack.pop()
        tail = ('"' if in_str else "") + "".join("}" if c == "{" else "]" for c in reversed(stack))
        cand = frag + tail
        try:
            obj = json.loads(cand)
            # 解构器蓝图含 business_units；主文定性 JSON 含 traps/segments/marketPricing/weighing 等字段，同样允许截断修复
            if isinstance(obj, dict) and (obj.get("business_units") or obj.get("traps") or obj.get("segments") or obj.get("marketPricing") or obj.get("weighing")):
                return obj
        except Exception:
            continue
    return None
