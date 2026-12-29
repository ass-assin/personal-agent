"""日志采集与清洗的命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .models import LogCollectionCase, LogCollectionError
from .runner import collect_and_clean
from .summary import print_manifest_summary


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m log_collection",
        description="下载 daisy 节点日志并生成清洗后的故障日志目录；"
        "从一次性输入生成 case 请使用子命令 init-case",
    )
    parser.add_argument(
        "--case",
        required=True,
        help="输入 case JSON（issue_id、issue_info、env_type、ssh_env_info/ftp_env_info、output_dir）",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="覆盖 case JSON 中的 output_dir",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖输出目录中已有的 raw/delivery/cleaned/manifest.json",
    )
    return parser.parse_args(argv)


def _load_case(options: argparse.Namespace) -> LogCollectionCase:
    case_path = Path(options.case).expanduser().resolve()
    try:
        data: Any = json.loads(case_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LogCollectionError(f"无法读取 case 文件 {case_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LogCollectionError(f"case 文件不是合法 JSON: {exc}") from exc
    case = LogCollectionCase.from_dict(data, base_dir=case_path.parent)
    case.case_file = case_path
    if options.output_dir:
        case.output_dir = Path(options.output_dir).expanduser()
    if options.overwrite:
        case.overwrite = True
    return case


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "init-case":
        from .case_builder import run_init_case_cli

        return run_init_case_cli(arguments[1:])
    options = _parse_args(arguments)
    try:
        case = _load_case(options)
        manifest = collect_and_clean(case)
    except LogCollectionError as exc:
        print(f"[logs] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底
        print(f"[logs] 运行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print_manifest_summary(manifest)
    return 0 if manifest["status"] in ("success", "partial") else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
