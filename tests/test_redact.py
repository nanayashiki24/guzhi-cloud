from valuation_expert.redact import redact_text


def test_redact_generic_patterns(monkeypatch):
    fake_key = "sk-" + "verysecret123456"
    monkeypatch.setenv("GUZHI_LLM_API_KEY", fake_key)
    fake_bearer = "sk-" + "abcdefgh12345"
    t = ("Bearer " + fake_bearer + " api_key=supersecret123 "
         "host='secret.example.com' https://secret.example.com:8443/v1 "
         + fake_key)
    out = redact_text(t)
    assert "secret.example.com" not in out
    assert fake_bearer not in out
    assert "supersecret123" not in out
    assert fake_key not in out
    assert "<redacted>" in out


def test_redact_bare_ip(monkeypatch, tmp_path):
    # endpoints host IP 从本地 config.local.yaml 读取；此处直接验证给定 extra host 替换
    out = redact_text("connect to 10.20.30.40 failed", extra_secrets=("10.20.30.40",))
    assert "10.20.30.40" not in out
