"""LLM 客户端模块

支持 OpenAI 兼容 API（v1/chat/completions），
可自定义 base_url / api_key / model / 推理强度。
"""

import json
import re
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


class LLMClient:
    """OpenAI 兼容 API 客户端"""

    def __init__(self, config: LLMConfig):
        self.config = config
        try:
            # 优先用 openai SDK 自身导出的 Timeout（3.x 起底层改用 httpx2，
            # 直接传 httpx.Timeout 会因类型不匹配报错）
            from openai import Timeout as _OpenAITimeout
            _timeout = _OpenAITimeout(config.timeout, connect=15.0)
        except Exception:  # noqa: BLE001
            try:
                import httpx
                _timeout = httpx.Timeout(config.timeout, connect=15.0)
            except Exception:  # noqa: BLE001
                _timeout = config.timeout
        self.client = OpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout=_timeout,
            max_retries=config.max_retries,
        )
        logger.info(f"LLM 客户端初始化: model={config.model}（base_url 已配置）")

    def _schedule_pick(self, hour: Optional[int] = None) -> tuple[str, dict]:
        """模型时段调度：hy4 仅北京时间夜间免费（2026-09-11）。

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

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        """发送聊天请求，返回文本响应

        Args:
            system_prompt: 系统提示词
            user_prompt: 用户消息
            temperature: 覆盖默认温度
            max_tokens: 覆盖默认最大 token

        Returns:
            LLM 返回的文本内容

        Raises:
            Exception: 所有重试失败后抛出
        """
        temp = temperature if temperature is not None else self.config.temperature
        max_tok = max_tokens if max_tokens is not None else self.config.max_tokens

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        # 模型时段调度（hy4 仅夜间免费）：本请求的主模型与窗口参数
        sched_model, sched_params = self._schedule_pick()

        # 构建 extra_body（推理强度参数，窗口覆盖优先；兼容 OpenAI / DeepSeek / vLLM 等）
        extra_body = {}
        effort = sched_params.get("reasoning_effort", self.config.reasoning_effort)
        if effort:
            extra_body["reasoning_effort"] = effort

        # 模型失效自动降级链（网关 preview 模型会下线，2026-09-02 hy4 实证）
        fallbacks = list(getattr(self.config, "fallback_models", None) or [])
        candidates = [sched_model] + [m for m in fallbacks if m != sched_model]
        # 实例级失效缓存（TTL 300s，CPA 建议）：降级过的模型 5 分钟内跳过，
        # 到期自动重试——既不粘死也不每请求撞 400
        now_ts = time.time()
        dead = getattr(self, "_dead_models", {})
        alive = [m for m in candidates if dead.get(m, 0) < now_ts]
        if not alive:
            alive = [candidates[0]]  # 全冷却则强制重试主模型（可能已恢复）
        candidates = alive
        model_idx = 0

        last_error = None
        for attempt in range(1, self.config.max_retries + 1):
            try:
                logger.debug(f"LLM 请求 attempt {attempt}/{self.config.max_retries}")
                kwargs = {
                    "model": candidates[model_idx],
                    "messages": messages,
                    "temperature": temp,
                    "max_tokens": max_tok,
                }
                if extra_body:
                    kwargs["extra_body"] = extra_body

                # 2026-11-05 硬看门狗：httpx 的 read timeout 对“假死连接”（TCP 层
                # 无数据无 RST）不生效，实测让批量卡死 10 小时。改用守护线程执行
                # + join 硬超时：超时即放弃该次尝试进入下一轮重试，绝不死等。
                import threading as _th
                _box = {}

                def _worker():
                    try:
                        _box['resp'] = self.client.chat.completions.create(**kwargs)
                    except Exception as _e:
                        _box['err'] = _e

                _t = _th.Thread(target=_worker, daemon=True, name='llm-call')
                _t.start()
                _t.join(timeout=self.config.timeout)  # 硬性上限
                if _t.is_alive():
                    raise TimeoutError(
                        f'LLM 调用硬超时 {self.config.timeout}s（连接假死，放弃本次尝试）')
                if 'err' in _box:
                    raise _box['err']
                response = _box['resp']

                content = response.choices[0].message.content
                if not content:
                    raise ValueError("LLM 返回空内容")

                logger.info(f"LLM 响应成功，长度={len(content)} 字符")
                # 2026-11-17 熔断：成功即清空失败窗口（连续失败语义）
                try:
                    from .llm_breaker import record_success
                    record_success()
                except Exception:
                    pass
                return content

            except Exception as e:
                last_error = e
                err_str = str(e)
                # 模型下线/供应商认证失效自动降级
                if ("model_not_found" in err_str or "unknown provider" in err_str
                        or "does not exist" in err_str or "auth_unavailable" in err_str)                         and model_idx < len(candidates) - 1:
                    dead_model = candidates[model_idx]
                    model_idx += 1
                    if not hasattr(self, "_dead_models"):
                        self._dead_models = {}
                    self._dead_models[dead_model] = time.time() + 300  # 5分钟TTL
                    logger.warning(f"LLM 模型 {dead_model} 不可用（缓存失效300s），降级到 {candidates[model_idx]}")
                    continue
                # 凭证冷却（429 model_cooldown）：按 reset_seconds 等待，不烧重试次数
                if "model_cooldown" in err_str or ("429" in err_str and "cooling down" in err_str):
                    reset_s = 60
                    import re as _re
                    m = _re.search(r"reset_seconds.{0,3}(\d+)", err_str)
                    if m:
                        reset_s = min(int(m.group(1)) + 5, 180)
                    logger.warning(f"LLM 凭证冷却，等 {reset_s}s 后重试（不计入重试次数）")
                    time.sleep(reset_s)
                    attempt -= 1  # 冷却等待不算失败
                    continue
                logger.warning(f"LLM 请求失败 attempt {attempt}: {self._redact(e)}")
                if attempt < self.config.max_retries:
                    wait = min(2 ** attempt, 30)
                    logger.info(f"等待 {wait}s 后重试...")
                    time.sleep(wait)

        # 2026-11-17 熔断：本次请求最终失败，计入连续失败窗口。
        # 达阈值会写 nas/.batch_paused 并抛 CircuitOpen；批量任务应尽早退出，
        # 避免像 11-17 上游网关 全挂那样空转 46 分钟打 1422 次 503。
        try:
            from .llm_breaker import record_failure
            record_failure(self._redact(last_error)[:200])
        except Exception as _be:
            if type(_be).__name__ == "CircuitOpen":
                raise
        raise Exception(
            f"LLM 请求在 {self.config.max_retries} 次重试后全部失败: {self._redact(last_error)}"
        )

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
    ) -> dict:
        """发送聊天请求并解析 JSON 响应

        自动从 Markdown 代码块中提取 JSON。
        """
        raw = self.chat(system_prompt, user_prompt, temperature=temperature)

        # 尝试直接解析
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass

        # 尝试从 ```json ... ``` 代码块提取
        import re
        patterns = [
            r'```json\s*\n(.*?)\n\s*```',
            r'```\s*\n(.*?)\n\s*```',
        ]
        for pat in patterns:
            match = re.search(pat, raw, re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(1))
                except json.JSONDecodeError:
                    continue

        # 尝试找到第一个 { 和最后一个 }
        first = raw.find('{')
        last = raw.rfind('}')
        if first >= 0 and last > first:
            try:
                return json.loads(raw[first:last + 1])
            except json.JSONDecodeError:
                pass

        raise ValueError(
            f"无法从 LLM 响应中解析 JSON。响应前500字符: {raw[:500]}"
        )
