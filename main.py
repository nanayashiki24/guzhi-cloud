#!/usr/bin/env python
"""估值专家 - 独立 Python 估值系统 CLI

用法:
  # 单只估值
  python main.py 601600
  python main.py --code 300655

  # 批量估值
  python main.py 601600,300655,688019
  python main.py --batch codes.txt

  # 恢复中断的批量
  python main.py --resume 20260810-123456

  # 自定义 LLM 参数
  python main.py 601600 --base-url <llm-base-url> --model <model> --api-key <key>

  # 列出现有估值
  python main.py --list

  # 本地预览
  python main.py --serve

  # 校验已有数据
  python main.py --validate 601600
  python main.py --validate-all
"""

import argparse
import json
import sys
import logging
import webbrowser
from pathlib import Path
from http.server import HTTPServer, SimpleHTTPRequestHandler
from functools import partial

from valuation_expert.config import load_config
from valuation_expert.utils import normalize_code, parse_stock_list, market_of
from valuation_expert.batch_runner import BatchRunner
from valuation_expert.validator import Validator
from valuation_expert.output_manager import OutputManager


def _redact_record(record: logging.LogRecord) -> bool:
    """公开仓库的 Actions 日志可见：统一脱敏 URL、主机名与 Key"""
    try:
        from valuation_expert.redact import redact_text
        record.msg = redact_text(record.getMessage())
        record.args = None
    except Exception:
        pass
    return True


def setup_logging(verbose: bool = False):
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    for name in ("httpx", "httpx2", "httpcore", "openai", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    for h in logging.getLogger().handlers:
        h.addFilter(_redact_record)


def cmd_valuate(args, config):
    """执行估值"""
    codes = parse_stock_list(args.codes) if args.codes else []

    if args.resume and not codes:
        # --resume 不带代码：目标代码从 run 文件读取
        import json as _json
        run_file = config.resolve_runs_dir() / f"{args.resume}.json"
        if not run_file.exists():
            print(f"错误: 找不到 run 文件 {run_file}")
            sys.exit(1)
        run = _json.loads(run_file.read_text(encoding="utf-8"))
        codes = run.get("targetCodes", [])
        if not codes:
            print(f"错误: run 文件无 targetCodes: {run_file}")
            sys.exit(1)

    if not codes:
        print("错误: 未识别到有效的股票代码")
        sys.exit(1)

    print(f"目标代码: {', '.join(codes)}")
    print(f"LLM: model={config.llm.model}（base_url 已配置，不打印）")
    print(f"输出目录: {config.resolve_output_dir()}")
    print()

    runner = BatchRunner(config)

    if args.resume:
        success = runner.run_batch(codes, resume_run_id=args.resume)
    elif len(codes) == 1:
        success = runner.run_single(codes[0])
    else:
        success = runner.run_batch(codes, label=args.label)

    sys.exit(0 if success else 1)


def cmd_list(args, config):
    """列出现有估值"""
    output = OutputManager(config.resolve_output_dir(), config.resolve_assets_dir())
    manifest_path = output.data_dir / "manifest.js"

    if not manifest_path.exists():
        print("暂无估值数据。请先运行估值。")
        return

    items = output._load_manifest()
    print(f"共有 {len(items)} 个标的:\n")
    for item in items:
        if isinstance(item, dict):
            code = item.get("code", "?")
            name = item.get("name", "?")
            market = item.get("market", "")
            print(f"  {code}  {name}  ({market})")
        elif isinstance(item, str):
            print(f"  {item}")

    print(f"\n查看: index.html")
    print(f"单只: guzhi.html?stock=代码")
    print(f"扫描: scan.html")


def cmd_serve(args, config):
    """启动本地预览服务器"""
    output_dir = config.resolve_output_dir()
    port = args.port or 8080

    if not output_dir.exists():
        print(f"输出目录不存在: {output_dir}")
        print("请先运行估值生成数据。")
        sys.exit(1)

    handler = partial(SimpleHTTPRequestHandler, directory=str(output_dir))
    server = HTTPServer(("127.0.0.1", port), handler)

    url = f"http://localhost:{port}/index.html"
    print(f"预览服务启动: {url}")
    print(f"目录: {output_dir}")
    print(f"按 Ctrl+C 停止")

    try:
        webbrowser.open(url)
    except Exception:
        pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
        server.shutdown()


def cmd_validate(args, config):
    """校验已有数据"""
    validator = Validator()
    output = OutputManager(config.resolve_output_dir(), config.resolve_assets_dir())

    if args.validate_all:
        # 校验所有 data/*.js
        data_dir = output.data_dir
        files = sorted(data_dir.glob("[0-9]" * 6 + ".js"))
        if not files:
            print("暂无数据文件")
            return

        pass_count = 0
        fail_count = 0
        for f in files:
            code = f.stem
            result = validator.validate_js_file(str(f), code)
            if result.ok:
                print(f"  [PASS] {code} {result.name or ''}")
                pass_count += 1
            else:
                print(f"  [FAIL] {code} {result.name or ''}")
                for e in result.errors[:3]:
                    print(f"         - {e}")
                fail_count += 1

        print(f"\n总计: {pass_count} 通过, {fail_count} 失败")
        sys.exit(0 if fail_count == 0 else 1)

    else:
        code = normalize_code(args.validate)
        file_path = output.data_dir / f"{code}.js"

        if not file_path.exists():
            print(f"文件不存在: {file_path}")
            sys.exit(1)

        result = validator.validate_js_file(str(file_path), code)

        if result.ok:
            print(f"✓ [PASS] {code} {result.name or ''}")
        else:
            print(f"✗ [FAIL] {code} {result.name or ''}")
            for e in result.errors:
                print(f"  - {e}")
            for w in result.warnings:
                print(f"  ⚠ {w}")
        sys.exit(0 if result.ok else 1)


def cmd_scan(args, config):
    """生成扫描索引"""
    output = OutputManager(config.resolve_output_dir(), config.resolve_assets_dir())
    output.generate_scan_index()
    print(f"扫描索引已生成: {output.data_dir / 'scan-index.js'}")


def main():
    parser = argparse.ArgumentParser(
        description="估值专家 - 独立 Python 估值系统",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python main.py 601600                        # 单只估值
  python main.py 601600,300655,688019          # 批量估值
  python main.py --batch codes.txt             # 从文件批量
  python main.py --model gpt-4 601600          # 指定模型
  python main.py --list                        # 列出现有估值
  python main.py --serve                       # 启动预览
  python main.py --validate 601600             # 校验单只
  python main.py --validate-all                # 校验全部
        """,
    )

    # 估值参数
    parser.add_argument("codes", nargs="?", help="股票代码（逗号分隔）或文件路径")
    parser.add_argument("--batch", help="批量文件路径（txt/json）")
    parser.add_argument("--resume", help="恢复中断的批量（run ID）")
    parser.add_argument("--label", default="", help="批量标识")

    # LLM 参数覆盖
    parser.add_argument("--base-url", help="LLM API base URL")
    parser.add_argument("--api-key", help="LLM API key")
    parser.add_argument("--model", help="模型名称")
    parser.add_argument("--reasoning-effort", choices=["low", "medium", "high"], help="推理强度")
    parser.add_argument("--temperature", type=float, help="温度")
    parser.add_argument("--max-tokens", type=int, help="最大输出 token")

    # 输出参数覆盖
    parser.add_argument("--output-dir", help="输出目录")
    parser.add_argument("--catalyst-file", help="催化事实文件（JSON {code: text} 或纯文本），注入终局反推情景法")
    parser.add_argument("--search-supplement", action="store_true",
                        help="终局反推/微利股用 research 模型联网搜索近期公开信息（无 catalyst-file 时）")

    # 其他命令
    parser.add_argument("--list", action="store_true", help="列出现有估值")
    parser.add_argument("--serve", action="store_true", help="启动本地预览服务")
    parser.add_argument("--port", type=int, default=8080, help="预览服务端口")
    parser.add_argument("--validate", help="校验单只数据")
    parser.add_argument("--validate-all", action="store_true", help="校验所有数据")
    parser.add_argument("--scan", action="store_true", help="生成扫描索引")

    parser.add_argument("-v", "--verbose", action="store_true", help="详细日志")

    args = parser.parse_args()
    setup_logging(args.verbose)

    # 加载配置
    config = load_config()

    # 应用命令行覆盖
    if args.base_url:
        config.llm.base_url = args.base_url
    if args.api_key:
        config.llm.api_key = args.api_key
    if args.model:
        config.llm.model = args.model
    if args.reasoning_effort:
        config.llm.reasoning_effort = args.reasoning_effort
    if args.temperature is not None:
        config.llm.temperature = args.temperature
    if args.max_tokens:
        config.llm.max_tokens = args.max_tokens
    if args.output_dir:
        config.output.dir = args.output_dir
    if args.catalyst_file:
        from valuation_expert.utils import normalize_code as _norm_code
        raw_text = Path(args.catalyst_file).read_text(encoding="utf-8").strip()
        try:
            obj = json.loads(raw_text)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            config.catalyst_notes = {
                (str(k) if str(k) == "_default" else _norm_code(str(k))): str(v)
                for k, v in obj.items()
            }
        elif raw_text:
            config.catalyst_notes = {"_default": raw_text}
    if args.search_supplement:
        config.search_supplement = True

    # 处理 batch 文件
    if args.batch:
        args.codes = args.batch

    # 分发命令
    if args.list:
        cmd_list(args, config)
    elif args.serve:
        cmd_serve(args, config)
    elif args.validate:
        cmd_validate(args, config)
    elif args.validate_all:
        cmd_validate(args, config)
    elif args.scan:
        cmd_scan(args, config)
    elif args.resume:
        # --resume 恢复中断的批量（run 文件里带完整 targetCodes）
        cmd_valuate(args, config)
    elif args.codes:
        cmd_valuate(args, config)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
