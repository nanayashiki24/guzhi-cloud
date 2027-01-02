# -*- coding: utf-8 -*-
"""公开仓库卫生防回流测试（跟踪文件不得出现笔名、隐私路径、私有网关/密钥特征）。"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 用 \u 转义拼目标串，确保本测试文件自身不含明文笔名
_PEN_NAME_FULL = "\u96f7\u96e8\u5b63\u8282"
_PEN_NAME_SHORT = "\u96f7\u96e8"

# 私有/敏感特征（公开仓库允许腾讯 qt.gtimg.cn、新浪 hq.sinajs.cn 与 CDN/GitHub 公开域名）
_PRIVATE_PATTERNS = [
    re.compile(r"\b" + "come" + r"24\b", re.I),
    re.compile(r"C:\\\\Users\\\\", re.I),
    re.compile(r"/c/Users/[a-zA-Z0-9]+"),
    re.compile(r"\.serv00\.", re.I),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
]


def _tracked_text_files() -> list[Path]:
    try:
        out = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=str(ROOT), text=True, timeout=15)
    except Exception:
        return []
    res = []
    for rel in out.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        p = ROOT / rel
        if not p.exists() or p.is_dir():
            continue
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".woff", ".woff2", ".ico"):
            continue
        res.append(p)
    return res


def test_no_pen_name_or_personal_paths_in_tracked_files():
    bad = []
    for p in _tracked_text_files():
        try:
            s = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if _PEN_NAME_FULL in s or _PEN_NAME_SHORT in s:
            bad.append((str(p.relative_to(ROOT)), "pen_name"))
        for pat in _PRIVATE_PATTERNS:
            if pat.search(s):
                bad.append((str(p.relative_to(ROOT)), pat.pattern[:30]))
    assert not bad, f"仓库卫生检查发现敏感内容: {bad[:15]}"


def test_new_engine_modules_have_no_hardcoded_external_urls():
    # 新增核心模块内不允许硬编码任何 http:// / https:// 链接（端点一律走 endpoints/env）
    for rel in (
        "valuation_expert/deconstructor.py", "valuation_expert/forensics.py",
        "valuation_expert/formula_engine.py", "valuation_expert/assumption_auditor.py",
        "valuation_expert/dynamic_evidence.py", "valuation_expert/driver_pipeline.py",
        "valuation_expert/thesis_tracker.py", "valuation_expert/text_sanitize.py",
        "valuation_expert/raw_dossier.py", "valuation_expert/verified_evidence.py",
        "valuation_expert/feature_investigator.py", "valuation_expert/model_synthesizer.py",
        "valuation_expert/case_retriever.py", "valuation_expert/case_library.py",
        "valuation_expert/data_sources/announcements.py", "valuation_expert/report_tables.py",
    ):
        s = (ROOT / rel).read_text(encoding="utf-8")
        m = re.findall(r"https?://[a-zA-Z0-9.]+", s)
        # 注释/示例中的 https:// 也不允许出现在新模块（保持全模块零 URL）
        assert not m, (rel, m)
