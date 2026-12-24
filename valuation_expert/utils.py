"""通用工具函数

包含：股票代码前缀映射、格式化、时间戳等
"""

import re
from datetime import datetime


def normalize_code(code: str) -> str:
    """标准化股票代码为 6 位纯数字"""
    s = str(code).strip()
    # 去掉可能的 sh/sz 前缀
    s = re.sub(r'^(sh|sz|bj)', '', s, flags=re.IGNORECASE)
    # 补零到 6 位
    if re.match(r'^\d{1,6}$', s):
        s = s.zfill(6)
    return s


def market_of(code: str) -> str:
    """根据股票代码返回交易所前缀

    688/689/600/601/603/605 → sh（上海）
    000/001/002/003/300/301 → sz（深圳）
    8/4/92 开头 → bj（北京）
    """
    code = normalize_code(code)
    if re.match(r'^(688|689|600|601|603|605)', code):
        return "sh"
    if re.match(r'^(000|001|002|003|300|301)', code):
        return "sz"
    if re.match(r'^(8|4|92)', code):
        return "bj"
    # 兜底
    return "sh" if code.startswith("6") else "sz"


def symbol_of(code: str) -> str:
    """返回带交易所前缀的完整代码，如 sh601600"""
    return f"{market_of(code)}{normalize_code(code)}"


def now_iso_local() -> str:
    """返回本地时间 ISO 字符串 YYYY-MM-DDTHH:mm:ss"""
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def today_str() -> str:
    """返回今天的日期字符串"""
    return datetime.now().strftime("%Y-%m-%d")


def safe_float(val, default=None):
    """安全转换为 float"""
    try:
        f = float(val)
        if f != f:  # NaN
            return default
        return f
    except (TypeError, ValueError):
        return default


def fmt_num(n, decimals=2) -> str:
    """格式化数字，None 返回 '—'"""
    if n is None:
        return "—"
    try:
        f = float(n)
        if f != f:  # NaN
            return "—"
        return f"{f:.{decimals}f}"
    except (TypeError, ValueError):
        return "—"


def parse_stock_list(arg: str) -> list[str]:
    """从字符串解析股票代码列表

    支持：
    - 逗号分隔：300655, 688019
    - 文件路径：codes.txt（每行一个代码）
    """
    arg = arg.strip()
    # 尝试当作文件
    if arg.endswith('.txt') or arg.endswith('.json'):
        from pathlib import Path
        p = Path(arg)
        if p.exists():
            if arg.endswith('.json'):
                import json
                data = json.loads(p.read_text(encoding='utf-8'))
                if isinstance(data, list):
                    if all(isinstance(x, str) for x in data):
                        return [normalize_code(x) for x in data]
                    elif all(isinstance(x, dict) for x in data):
                        return [normalize_code(x.get('code', '')) for x in data]
                elif isinstance(data, dict) and isinstance(data.get('stocks'), list):
                    # pick_pool.py 的 pool_week.json 格式：{count, stocks: [{code,...}]}
                    return [normalize_code(x.get('code', '')) for x in data['stocks'] if isinstance(x, dict)]
            else:
                lines = p.read_text(encoding='utf-8').strip().split('\n')
                return [normalize_code(line.strip()) for line in lines if line.strip()]

    # 当作逗号分隔的代码列表
    parts = re.split(r'[，,\s]+', arg)
    return [normalize_code(p) for p in parts if p.strip()]


def atomic_write_text(path, text: str, encoding: str = "utf-8") -> None:
    """原子写入文本文件（同目录临时文件 + os.replace），避免中断留下半截文件。"""
    import os
    import tempfile
    from pathlib import Path

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
