import pytest

from valuation_expert import llm_breaker as b


def test_window_threshold_trips(monkeypatch, tmp_path):
    monkeypatch.setattr(b, "_THRESHOLD", 3)
    monkeypatch.setattr(b, "_CONSECUTIVE_THRESHOLD", 100)
    monkeypatch.setattr(b, "_MIN_INTERVAL", 0.0)
    b.reset()
    b.record_failure("e1")
    b.record_failure("e2")
    with pytest.raises(b.CircuitOpen):
        b.record_failure("e3")
    assert b.is_tripped()
    assert (tmp_path / ".batch_paused").exists()


def test_consecutive_threshold_trips(monkeypatch):
    monkeypatch.setattr(b, "_THRESHOLD", 100)
    monkeypatch.setattr(b, "_CONSECUTIVE_THRESHOLD", 2)
    monkeypatch.setattr(b, "_MIN_INTERVAL", 0.0)
    b.reset()
    b.record_failure("e1")
    with pytest.raises(b.CircuitOpen):
        b.record_failure("e2")


def test_success_resets_window(monkeypatch):
    monkeypatch.setattr(b, "_THRESHOLD", 100)
    monkeypatch.setattr(b, "_CONSECUTIVE_THRESHOLD", 2)
    monkeypatch.setattr(b, "_MIN_INTERVAL", 0.0)
    b.reset()
    b.record_failure("e1")
    b.record_success()
    b.record_failure("e1")  # consecutive resets -> not trip
    assert not b.is_tripped()


def test_fatal_trips_immediately(monkeypatch):
    monkeypatch.setattr(b, "_THRESHOLD", 100)
    monkeypatch.setattr(b, "_CONSECUTIVE_THRESHOLD", 100)
    b.reset()
    with pytest.raises(b.CircuitOpen):
        b.record_failure("sign-in has expired", fatal=True)
    assert b.is_tripped()
