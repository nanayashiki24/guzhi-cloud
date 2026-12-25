import json

import pytest

from valuation_expert import llm_breaker as b
from valuation_expert.config import LLMConfig
from valuation_expert.llm_client import (LLMClient, LLMTransientError,
                                         classify_llm_error, LLMAuthError)


def _cli(**kw):
    cfg = LLMConfig(base_url="https://example.invalid/v1", api_key="sk-test-secret",
                    model=kw.pop("model", "m1"), timeout=1, max_retries=kw.pop("max_retries", 1),
                    fallback_models=kw.pop("fallback_models", None))
    return LLMClient(cfg)


def _high_breaker(monkeypatch):
    monkeypatch.setattr(b, "_THRESHOLD", 100)
    monkeypatch.setattr(b, "_CONSECUTIVE_THRESHOLD", 100)
    monkeypatch.setattr(b, "_MIN_INTERVAL", 0.0)


def test_error_classification():
    class E(Exception):
        def __init__(self, msg, status):
            super().__init__(msg)
            self.status_code = status
    assert classify_llm_error(E("x", 401))["kind"] == "auth"
    assert classify_llm_error(E("x", 503))["retryable"] is True
    assert classify_llm_error(RuntimeError("sign-in has expired"))["fatal"] is True
    assert classify_llm_error(RuntimeError("model_not_found"))["kind"] == "model_missing"


def test_transient_timeout_retries_then_raises(monkeypatch):
    _high_breaker(monkeypatch)
    cli = _cli(max_retries=2)
    calls = []
    monkeypatch.setattr(cli, "_call_with_watchdog", lambda kwargs: (_ for _ in ()).throw(TimeoutError("timed out")))
    monkeypatch.setattr(cli, "_sleep", lambda s: None)
    with pytest.raises(LLMTransientError) as ei:
        cli.chat("s", "u")
    assert ei.value.kind == "timeout"


def test_auth_failure_does_not_retry_and_trips(monkeypatch):
    cli = _cli(max_retries=3)
    calls = []
    def fake(kwargs):
        calls.append(kwargs["model"])
        raise RuntimeError("HTTP 401 invalid api key")
    monkeypatch.setattr(cli, "_call_with_watchdog", fake)
    monkeypatch.setattr(cli, "_sleep", lambda s: None)
    with pytest.raises(b.CircuitOpen):
        cli.chat("s", "u")
    assert calls == ["m1"]
    assert b.is_tripped()


def test_model_missing_fallback(monkeypatch):
    _high_breaker(monkeypatch)
    cli = _cli(fallback_models=["m2"], max_retries=1)
    calls = []
    def fake(kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "m1":
            raise RuntimeError("model_not_found")
        return '{"ok": true}'
    monkeypatch.setattr(cli, "_call_with_watchdog", fake)
    monkeypatch.setattr(cli, "_sleep", lambda s: None)
    out = cli.chat_json("s", "u")
    assert out == {"ok": True}
    assert calls == ["m1", "m2"]


def test_chat_json_rejects_non_dict(monkeypatch):
    _high_breaker(monkeypatch)
    cli = _cli()
    monkeypatch.setattr(cli, "chat", lambda *a, **k: '["not","dict"]')
    with pytest.raises(ValueError):
        cli.chat_json("s", "u")


def test_chat_json_extracts_code_block(monkeypatch):
    _high_breaker(monkeypatch)
    cli = _cli()
    monkeypatch.setattr(cli, "chat", lambda *a, **k: 'reasoning\n```json\n{"a": 1}\n```')
    assert cli.chat_json("s", "u") == {"a": 1}


def test_min_interval_pacing(monkeypatch):
    _high_breaker(monkeypatch)
    cli = _cli()
    cli._min_interval = 0.05
    sleeps = []
    monkeypatch.setattr(cli, "_sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(cli, "_call_with_watchdog", lambda kwargs: "ok")
    assert cli.chat("s", "u") == "ok"
    assert cli.chat("s", "u") == "ok"
    assert len(sleeps) == 1 and 0.04 <= sleeps[0] <= 0.2


def test_auth_does_not_try_fallback(monkeypatch):
    cli = _cli(fallback_models=["m2"], max_retries=2)
    calls = []

    def fake(kwargs):
        calls.append(kwargs["model"])
        raise RuntimeError("sign-in has expired")

    monkeypatch.setattr(cli, "_call_with_watchdog", fake)
    monkeypatch.setattr(cli, "_sleep", lambda s: None)
    with pytest.raises(b.CircuitOpen):
        cli.chat("s", "u")
    assert calls == ["m1"]


def test_openai_sdk_internal_retries_disabled(monkeypatch):
    import valuation_expert.llm_client as m
    captured = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(m, "OpenAI", FakeOpenAI)
    cli = _cli(max_retries=3)
    cli._make_client()
    assert captured["max_retries"] == 0
    assert captured["base_url"] == "https://example.invalid/v1"
