# -*- coding: utf-8 -*-
"""日志/错误文本脱敏：去掉 URL、主机名、API Key、端点配置等敏感信息

用于公开仓库的 GitHub Actions 日志（日志对外可见），覆盖 requests/openai
异常里可能出现的主机名（含 host='xxx' 和 'Connection to xxx timed out'）。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

_SECRET_ENVS = (
    "GUZHI_LLM_BASE_URL", "GUZHI_LLM_API_KEY", "GUZHI_ENDPOINTS_JSON",
    "GUZHI_NOTIFY_WEBHOOK", "GUZHI_NOTIFY_CHAT_ID", "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID", "GH_TOKEN", "GITHUB_TOKEN",
)


def _collect_hosts(obj, out: set) -> None:
    if isinstance(obj, str):
        if "://" in obj:
            try:
                h = urlparse(obj).hostname
                if h:
                    out.add(h)
            except Exception:
                pass
        elif re.match(r"^(?:[A-Za-z0-9.\-]+\.[A-Za-z]{2,}|\d{1,3}(?:\.\d{1,3}){3})$", obj):
            out.add(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_hosts(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_hosts(v, out)


def _known_hosts() -> set:
    hosts: set = set()
    base = os.environ.get("GUZHI_LLM_BASE_URL", "").strip()
    if base:
        try:
            h = urlparse(base).hostname
            if h:
                hosts.add(h)
        except Exception:
            pass
    ep = os.environ.get("GUZHI_ENDPOINTS_JSON", "").strip()
    if ep:
        try:
            _collect_hosts(json.loads(ep), hosts)
        except Exception:
            pass
    # 本地开发：从 ignored 的 config.local.yaml 补充（CI 上不存在）
    try:
        p = Path(__file__).resolve().parent.parent / "config.local.yaml"
        if p.exists():
            import yaml
            y = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            _collect_hosts(y.get("endpoints") or {}, hosts)
            llm = y.get("llm") or {}
            if llm.get("base_url"):
                _collect_hosts(llm["base_url"], hosts)
    except Exception:
        pass
    return hosts


def redact_text(text, extra_secrets=()) -> str:
    t = str(text)
    for k in _SECRET_ENVS:
        v = os.environ.get(k, "")
        if v:
            t = t.replace(v, "<redacted>")
    for s in extra_secrets:
        if s:
            t = t.replace(str(s), "<redacted>")
    # 本地 ignored 配置中的 LLM key 也不应出现在日志（CI 不存在该文件）
    try:
        p = Path(__file__).resolve().parent.parent / "config.local.yaml"
        if p.exists():
            import yaml
            y = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            k = (y.get("llm") or {}).get("api_key")
            if k:
                t = t.replace(str(k), "<redacted>")
    except Exception:
        pass

    hosts = _known_hosts()
    # 从异常文本里的 host='xxx' / "xxx" 再捕获一遍主机名
    for m in re.finditer(r"host\s*=\s*['\"]([^'\"]+)['\"]", t):
        hosts.add(m.group(1))
    for h in sorted(hosts, key=len, reverse=True):
        if h and len(h) >= 4:
            t = t.replace(h, "<host>")
    t = re.sub(r"host\s*=\s*['\"][^'\"]+['\"]", "host='<host>'", t)
    t = re.sub(r"https?://[^\s'\"<>]+", "<url>", t)
    t = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._\-]{6,}", "Bearer <redacted>", t)
    t = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "<redacted>", t)
    t = re.sub(r"(?i)(api[_-]?key|token|secret)\s*[=:]\s*['\"]?[A-Za-z0-9._-]{8,}", r"\1=<redacted>", t)
    return t
