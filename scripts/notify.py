#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""失败/状态通知：把消息发到可选 Webhook（未配置则安静跳过）

环境变量：
  GUZHI_NOTIFY_WEBHOOK   webhook URL（GitHub Secret，可选）
  GUZHI_NOTIFY_CHAT_ID   Telegram chat id（可选，仅 Telegram 用）
  GITHUB_WORKFLOW / GITHUB_REPOSITORY / GITHUB_RUN_ID / GITHUB_SERVER_URL
  NOTIFY_STATUS / NOTIFY_MESSAGE / REVALUE_RESULT / DAILY_RESULT（可选）
"""
from __future__ import annotations

import json
import os
import sys

import requests


def _text() -> str:
    wf = os.environ.get("GITHUB_WORKFLOW", "workflow")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    rid = os.environ.get("GITHUB_RUN_ID", "")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    status = os.environ.get("NOTIFY_STATUS", "failure")
    msg = os.environ.get("NOTIFY_MESSAGE", "").strip()
    parts = [f"[估值专家] {wf} {status}"]
    if repo and rid:
        parts.append(f"{repo} run {rid}")
        parts.append(f"{server}/{repo}/actions/runs/{rid}")
    extra = []
    if os.environ.get("REVALUE_RESULT"):
        extra.append(f"shards={os.environ['REVALUE_RESULT']}")
    if os.environ.get("DAILY_RESULT"):
        extra.append(f"daily={os.environ['DAILY_RESULT']}")
    if extra:
        parts.append(" ".join(extra))
    if msg:
        parts.append(msg[:500])
    return "\n".join(parts)


def main() -> int:
    url = os.environ.get("GUZHI_NOTIFY_WEBHOOK", "").strip()
    if not url:
        print("[notify] 未配置 GUZHI_NOTIFY_WEBHOOK，跳过通知")
        return 0
    text = _text()
    s = requests.Session()
    s.trust_env = False
    try:
        if "open.feishu.cn" in url or "open.larksuite.com" in url:
            payload = {"msg_type": "text", "content": {"text": text}}
            r = s.post(url, json=payload, timeout=15)
        elif "api.telegram.org" in url:
            chat = os.environ.get("GUZHI_NOTIFY_CHAT_ID", "").strip()
            r = s.post(url, json={"chat_id": chat, "text": text}, timeout=15)
        else:
            r = s.post(url, json={"text": text, "title": "估值专家",
                                  "status": os.environ.get("NOTIFY_STATUS", "failure")},
                       timeout=15)
        print(f"[notify] sent HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        # 不打印 URL / 响应体，避免 webhook 泄漏
        print(f"[notify] 发送失败: {type(e).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
