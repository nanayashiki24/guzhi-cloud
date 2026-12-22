#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""月度参考数据刷新：industry_map（行业映射，仅行业分类；不使用卖方预测数据）

用法: python scripts/sync_ref.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from valuation_expert import industry_sync  # noqa: E402


def main() -> int:
    try:
        r = industry_sync.refresh()
    except Exception as e:  # noqa: BLE001
        print(f"[industry] 失败: {e}")
        return 1
    print(f"[industry] ok={r.get('ok')} entries={r.get('entries')} "
          f"industries={r.get('industries')} pool={r.get('pool_coverage')}")
    print(json.dumps(r, ensure_ascii=False)[:600])
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
