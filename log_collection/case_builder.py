"""从一次性输入解析并生成 log_collection case 文件。

支持以下输入方式：
  * CLI 字段参数（如 --tcf-scene、--ip、--issue-description）；
  * 标准输入或 --input 文件；
  * key: value / key=value 的文本；
  * 扁平或带 env 分组的 JSON。

生成的 case 文件默认写到 work/<issue_id>/faults/case.json，权限 600。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .feature_logs import match_features
from .models import LogCollectionCase, LogCollectionError
from .runner import collect_and_clean
from .summary import print_manifest_summary

_DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_WORK_DIR = Path("work")
_DEFAULT_ISSUE_FAULTS_SUBDIR = "faults"
_ISSUE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_AUTO_ISSUE_PREFIX = "DEMO"

_NAMED_FIELD_OPTIONS = (
    ("--issue-id", "issue_id"),
    ("--env-type", "env_type"),
    ("--tcf-scene", "tcf_scene"),
    ("--issue-involved-function", "issue_involved_function"),
    ("--issue-description", "issue_description"),
    ("--ip", "ip"),
    ("--port", "port"),
    ("--username", "username"),
    ("--password", "password"),
    ("--root-password", "root_password"),
    ("--private-key-path", "private_key_path"),
    ("--private-key-password", "private_key_password"),
    ("--jump-ip", "jump_ip"),
    ("--jump-port", "jump_port"),
    ("--jump-username", "jump_username"),
    ("--jump-password", "jump_password"),
    ("--controller-ips", "controller_ips"),
    ("--log-directories", "log_directories"),
    ("--timeout", "timeout"),
    ("--daisyseed-ip", "daisyseed_ip"),
    ("--url", "url"),
    ("--ftp-address", "ftp_address"),
    ("--verify-tls", "verify_tls"),
    ("--max-depth", "max_depth"),
    ("--max-workers", "max_workers"),
)

_TOP_LEVEL_FIELDS = {
    "issue_id": "str",
    "env_type": "str",
    "output_dir": "str",
    "version_dir": "str",
    "overwrite": "bool",
    "max_workers": "int",
}

_ISSUE_FIELD_ALIASES = {
    "tcf_scene": "tcf_scene",
    "scene": "tcf_scene",
    "issue_involved_function": "issue_involved_function",
    "involved_function": "issue_involved_function",
    "function": "issue_involved_function",
    "issue_description": "issue_description",
    "description": "issue_description",
}

_SSH_FIELD_ALIASES = {
    "ip": "ip",
    "port": "port",
    "username": "username",
    "password": "password",
    "root_password": "root_password",
    "private_key_path": "private_key_path",
    "private_key_password": "private_key_password",
    "jump_ip": "jump_ip",
    "jump_port": "jump_port",
    "jump_username": "jump_username",
    "jump_password": "jump_password",
    "controller_ips": "controller_ips",
    "log_directories": "log_directories",
    "use_sudo": "use_sudo",
    "timeout": "timeout",
    "daisyseed_ip": "daisyseed_ip",
}

_HTTP_FIELD_ALIASES = {
    "url": "url",
    "ftp_address": "url",
    "address": "url",
    "username": "username",
    "password": "password",
    "timeout": "timeout",
    "verify_tls": "verify_tls",
    "max_depth": "max_depth",
}

_SSH_BOOL_FIELDS = {"use_sudo"}
_SSH_INT_FIELDS = {"port", "jump_port", "timeout"}
_SSH_LIST_FIELDS = {"controller_ips", "log_directories"}
_HTTP_BOOL_FIELDS = {"verify_tls"}
_HTTP_INT_FIELDS = {"timeout", "max_depth"}


@dataclass
class PreparedLogCollectionCase:
    """生成并校验后的 case 及其路径。"""

    case: LogCollectionCase
    case_path: Path
    warnings: list[str]


def _strip_outer_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _flatten_mapping(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flattened: dict[str, Any] = {}
    for raw_key, value in data.items():
        key = str(raw_key).strip()
        if not key:
            continue
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, Mapping):
            flattened.update(_flatten_mapping(value, full_key))
        else:
            flattened[full_key] = value
    return flattened


def _parse_input_to_flat_fields(input_text: str) -> dict[str, Any]:
    text = input_text.lstrip("\ufeff")
    stripped = text.strip()
    if not stripped:
        raise LogCollectionError("输入为空")
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise LogCollectionError(f"输入 JSON 不合法: {exc}") from exc
        if not isinstance(data, dict):
            raise LogCollectionError("输入 JSON 顶层必须是对象")
        return _flatten_mapping(data)
    fields: dict[str, Any] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        colon_pos = line.find(":")
        equal_pos = line.find("=")
        positions = [pos for pos in (colon_pos, equal_pos) if pos >= 0]
        if not positions:
            raise LogCollectionError(
                f"第 {line_number} 行无法解析，应为 key: value 或 key=value: {line[:80]}"
            )
        separator_pos = min(positions)
        key = line[:separator_pos].strip()
        if not key:
            raise LogCollectionError(f"第 {line_number} 行缺少字段名")
        value = _strip_outer_quotes(line[separator_pos + 1 :].strip())
        fields[key] = value
    return fields


def _split_section_key(raw_key: str) -> tuple[str | None, str]:
    lowered = raw_key.strip().lower()
    section_prefixes = (
        ("ssh_env_info.", "ssh"),
        ("ssh.", "ssh"),
        ("http_env_info.", "http"),
        ("ftp_env_info.", "http"),
        ("http.", "http"),
        ("issue_info.", "issue_info"),
    )
    for prefix, section in section_prefixes:
        if lowered.startswith(prefix):
            return section, lowered[len(prefix) :]
    return None, lowered


def _coerce_text(value: Any, field_name: str) -> str:
    if isinstance(value, (dict, list)):
        raise LogCollectionError(f"字段 {field_name} 必须是字符串")
    if value is None:
        return ""
    return _strip_outer_quotes(str(value)).strip()


def _coerce_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    text = _coerce_text(value, field_name).lower()
    if text in ("true", "1", "yes", "y", "on"):
        return True
    if text in ("false", "0", "no", "n", "off"):
        return False
    raise LogCollectionError(f"字段 {field_name} 必须是布尔值 true/false")


def _coerce_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise LogCollectionError(f"字段 {field_name} 必须是整数")
    if isinstance(value, int):
        return value
    text = _coerce_text(value, field_name)
    try:
        return int(text)
    except ValueError as exc:
        raise LogCollectionError(f"字段 {field_name} 必须是整数") from exc


def _coerce_list(value: Any, field_name: str) -> list[str]:
    if isinstance(value, list):
        return [_coerce_text(item, field_name) for item in value if _coerce_text(item, field_name)]
    if isinstance(value, dict):
        raise LogCollectionError(f"字段 {field_name} 必须是列表")
    text = _coerce_text(value, field_name)
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    parts = re.split(r"[,，\n]", text)
    return [_strip_outer_quotes(part).strip() for part in parts if part.strip()]


def _convert_typed_value(value: Any, value_type: str, field_name: str) -> Any:
    if value_type == "int":
        return _coerce_int(value, field_name)
    if value_type == "bool":
        return _coerce_bool(value, field_name)
    if value_type == "list":
        return _coerce_list(value, field_name)
    return _coerce_text(value, field_name)


def _apply_default_ssh_jump_host(ssh_info: dict[str, Any]) -> None:
    """未显式提供跳板机时，默认使用用户提供的入口 IP 作为跳板机。"""

    ssh_ip = str(ssh_info.get("ip") or "").strip()
    jump_ip = str(ssh_info.get("jump_ip") or "").strip()
    if ssh_ip and not jump_ip:
        ssh_info["jump_ip"] = ssh_ip


def _build_case_data_from_flat_fields(
    flat_fields: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    issue_info: dict[str, Any] = {}
    ssh_info: dict[str, Any] = {}
    http_info: dict[str, Any] = {}
    top_values: dict[str, Any] = {}

    explicit_env_type = ""
    for raw_key, raw_value in flat_fields.items():
        section, name = _split_section_key(raw_key)
        if section is None and name == "env_type" and str(raw_value).strip():
            explicit_env_type = str(raw_value).strip().lower()

    if explicit_env_type:
        if explicit_env_type in ("ftp", "http", "https", "web"):
            env_type = "http"
        elif explicit_env_type == "ssh":
            env_type = "ssh"
        else:
            raise LogCollectionError("env_type 只支持 ssh 或 ftp/http")
    else:
        has_http_fields = any(
            _split_section_key(raw_key)[0] == "http"
            or _split_section_key(raw_key)[1] in ("url", "ftp_address", "address", "verify_tls", "max_depth")
            for raw_key in flat_fields
        )
        env_type = "http" if has_http_fields else "ssh"

    for raw_key, raw_value in flat_fields.items():
        section, name = _split_section_key(raw_key)
        if section == "issue_info":
            field = _ISSUE_FIELD_ALIASES.get(name)
            if field is None:
                warnings.append(f"忽略未知输入字段: {raw_key}")
                continue
            issue_info[field] = _coerce_text(raw_value, raw_key)
            continue
        if section == "ssh":
            field = _SSH_FIELD_ALIASES.get(name)
            if field is None:
                warnings.append(f"忽略未知输入字段: {raw_key}")
                continue
            if env_type != "ssh":
                warnings.append(f"当前 env_type={env_type}，忽略 SSH 字段: {raw_key}")
                continue
            value_type = (
                "bool"
                if field in _SSH_BOOL_FIELDS
                else "int"
                if field in _SSH_INT_FIELDS
                else "list"
                if field in _SSH_LIST_FIELDS
                else "str"
            )
            ssh_info[field] = _convert_typed_value(raw_value, value_type, raw_key)
            continue
        if section == "http":
            field = _HTTP_FIELD_ALIASES.get(name)
            if field is None:
                warnings.append(f"忽略未知输入字段: {raw_key}")
                continue
            if env_type != "http":
                warnings.append(f"当前 env_type={env_type}，忽略 HTTP 字段: {raw_key}")
                continue
            value_type = (
                "bool"
                if field in _HTTP_BOOL_FIELDS
                else "int"
                if field in _HTTP_INT_FIELDS
                else "str"
            )
            http_info[field] = _convert_typed_value(raw_value, value_type, raw_key)
            continue

        if name in _TOP_LEVEL_FIELDS:
            field_type = _TOP_LEVEL_FIELDS[name]
            if name == "env_type":
                continue
            top_values[name] = _convert_typed_value(raw_value, field_type, raw_key)
            continue
        if name in _ISSUE_FIELD_ALIASES:
            issue_info[_ISSUE_FIELD_ALIASES[name]] = _coerce_text(raw_value, raw_key)
            continue

        if name in ("username", "password", "timeout"):
            if env_type == "ssh":
                value_type = "int" if name == "timeout" else "str"
                ssh_info[name] = _convert_typed_value(raw_value, value_type, raw_key)
            else:
                value_type = "int" if name == "timeout" else "str"
                http_info[name] = _convert_typed_value(raw_value, value_type, raw_key)
            continue
        if name in _HTTP_FIELD_ALIASES and name in ("url", "ftp_address", "address", "verify_tls", "max_depth"):
            if env_type != "http":
                warnings.append(f"当前 env_type={env_type}，忽略 HTTP 字段: {raw_key}")
                continue
            field = _HTTP_FIELD_ALIASES[name]
            value_type = (
                "bool"
                if field in _HTTP_BOOL_FIELDS
                else "int"
                if field in _HTTP_INT_FIELDS
                else "str"
            )
            http_info[field] = _convert_typed_value(raw_value, value_type, raw_key)
            continue
        if name in _SSH_FIELD_ALIASES:
            if env_type != "ssh":
                warnings.append(f"当前 env_type={env_type}，忽略 SSH 字段: {raw_key}")
                continue
            field = _SSH_FIELD_ALIASES[name]
            value_type = (
                "bool"
                if field in _SSH_BOOL_FIELDS
                else "int"
                if field in _SSH_INT_FIELDS
                else "list"
                if field in _SSH_LIST_FIELDS
                else "str"
            )
            ssh_info[field] = _convert_typed_value(raw_value, value_type, raw_key)
            continue
        warnings.append(f"忽略未知输入字段: {raw_key}")

    if env_type == "ssh":
        _apply_default_ssh_jump_host(ssh_info)

    case_data: dict[str, Any] = {}
    if top_values.get("issue_id"):
        case_data["issue_id"] = top_values["issue_id"]
    if issue_info:
        case_data["issue_info"] = issue_info
    case_data["env_type"] = env_type
    if env_type == "ssh":
        if ssh_info:
            case_data["ssh_env_info"] = ssh_info
    else:
        if http_info:
            case_data["http_env_info"] = http_info
    if top_values.get("output_dir"):
        case_data["output_dir"] = top_values["output_dir"]
    for key in ("version_dir", "overwrite", "max_workers"):
        if key in top_values:
            case_data[key] = top_values[key]
    return case_data, warnings


def _normalize_issue_id(issue_id: str) -> str:
    text = str(issue_id).strip()
    if not _ISSUE_ID_PATTERN.fullmatch(text) or ".." in text:
        raise LogCollectionError(
            "issue_id 只能包含字母、数字、点、下划线和连字符，且长度不超过 64"
        )
    return text


def _generate_next_issue_id(work_dir: Path) -> str:
    highest = 0
    pattern = re.compile(rf"^{re.escape(_AUTO_ISSUE_PREFIX)}-(\d+)$")
    if work_dir.is_dir():
        try:
            entries = list(work_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            match = pattern.fullmatch(entry.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return f"{_AUTO_ISSUE_PREFIX}-{highest + 1:03d}"


def _write_case_file(case_path: Path, case_data: Mapping[str, Any]) -> None:
    case_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(case_data, ensure_ascii=False, indent=2) + "\n"
    try:
        fd = os.open(case_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise LogCollectionError(
            f"case 文件已存在: {case_path}；请更换 issue_id 或 --case-file"
        ) from exc
    except OSError as exc:
        raise LogCollectionError(f"无法写入 case 文件 {case_path}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(case_path, 0o600)
        except OSError:
            pass
    except Exception as exc:
        try:
            case_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise LogCollectionError(f"写入 case 文件失败 {case_path}: {exc}") from exc


def _resolve_path_under_project(project_root: Path, raw_path: str | Path) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = project_root / path
    return path.resolve()


def _build_validated_case(
    case_data: Mapping[str, Any], case_path: Path
) -> LogCollectionCase:
    case = LogCollectionCase.from_dict(case_data, base_dir=case_path.parent)
    case.case_file = case_path
    return case


def prepare_log_collection_case_from_input(
    input_text: str,
    *,
    project_root: Path | None = None,
    case_file: Path | str | None = None,
    output_dir_override: Path | str | None = None,
) -> PreparedLogCollectionCase:
    """解析一次性输入、校验并生成 600 权限的 case 文件。"""

    root = (project_root or _DEFAULT_PROJECT_ROOT).expanduser().resolve()
    flat_fields = _parse_input_to_flat_fields(input_text)
    case_data, warnings = _build_case_data_from_flat_fields(flat_fields)

    explicit_case_file: Path | None = None
    if case_file is not None:
        explicit_case_file = _resolve_path_under_project(root, case_file)
    work_dir = root / _DEFAULT_WORK_DIR

    raw_issue_id = str(case_data.get("issue_id", "")).strip()
    auto_generated = not raw_issue_id
    if raw_issue_id:
        issue_id = _normalize_issue_id(raw_issue_id)
    else:
        issue_id = _generate_next_issue_id(work_dir)
    case_data["issue_id"] = issue_id

    explicit_output_dir = output_dir_override is not None or bool(case_data.get("output_dir"))
    if output_dir_override is not None:
        output_dir = _resolve_path_under_project(root, output_dir_override)
    elif case_data.get("output_dir"):
        output_dir = _resolve_path_under_project(root, str(case_data["output_dir"]))
    else:
        output_dir = work_dir / issue_id / _DEFAULT_ISSUE_FAULTS_SUBDIR
    case_data["output_dir"] = str(output_dir)
    case_path = explicit_case_file or (output_dir / "case.json")

    case = _build_validated_case(case_data, case_path)
    if case.env_type == "ssh" and case.ssh_env_info is not None:
        ssh_info = case.ssh_env_info
        if ssh_info.daisyseed_ip:
            warnings.append("当前版本不单独采集 daisyseed，daisyseed_ip 会被跳过")
    if not match_features(case.issue_info.search_text):
        warnings.append(
            "issue_info 未匹配到故障特征，将使用默认策略只采集 daisylog/daisy/api.log*"
        )

    if case_path.exists():
        if auto_generated and explicit_case_file is None and not explicit_output_dir:
            for _ in range(100):
                issue_id = _generate_next_issue_id(work_dir)
                case_data["issue_id"] = issue_id
                output_dir = work_dir / issue_id / _DEFAULT_ISSUE_FAULTS_SUBDIR
                case_data["output_dir"] = str(output_dir)
                case_path = output_dir / "case.json"
                if not case_path.exists():
                    break
            else:
                raise LogCollectionError("无法生成不冲突的 issue_id，请显式指定 issue_id")
            case = _build_validated_case(case_data, case_path)
        else:
            raise LogCollectionError(
                f"case 文件已存在: {case_path}；请更换 issue_id、--case-file 或 --output-dir"
            )

    _write_case_file(case_path, case_data)
    return PreparedLogCollectionCase(case=case, case_path=case_path, warnings=warnings)


def run_init_case_cli(
    argv: list[str] | None = None,
    *,
    project_root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m log_collection init-case",
        description="从一次性输入生成 case 文件（权限 600）",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="可选：文本/JSON 输入文件路径；填 - 表示从标准输入读取；不提供时使用字段参数或标准输入",
    )
    parser.add_argument(
        "--case-file",
        default=None,
        help="指定 case 输出路径；默认 <output_dir>/case.json",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="指定日志输出目录；默认 work/<issue_id>/faults",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="生成 case 后立即执行日志采集",
    )
    parser.add_argument(
        "--field",
        dest="extra_fields",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="补充任意字段，格式 KEY=VALUE 或 KEY:VALUE，可重复",
    )
    for option_name, destination in _NAMED_FIELD_OPTIONS:
        parser.add_argument(option_name, dest=destination, default=None)
    options = parser.parse_args(argv)
    try:
        flat_fields: dict[str, Any] = {}
        if options.input:
            if options.input == "-":
                input_text = sys.stdin.read()
            else:
                input_path = Path(options.input).expanduser()
                input_text = input_path.read_text(encoding="utf-8")
            flat_fields.update(_parse_input_to_flat_fields(input_text))
        for raw_field in options.extra_fields:
            key, separator, value = raw_field.partition("=")
            if not separator:
                key, separator, value = raw_field.partition(":")
            key = key.strip()
            if not separator or not key:
                raise LogCollectionError(
                    "--field 格式应为 KEY=VALUE 或 KEY:VALUE，例如 --field use_sudo=false"
                )
            flat_fields[key] = _strip_outer_quotes(value.strip())
        for _, destination in _NAMED_FIELD_OPTIONS:
            value = getattr(options, destination)
            if value is not None:
                flat_fields[destination] = value
        if not flat_fields:
            if not options.input and not sys.stdin.isatty():
                input_text = sys.stdin.read()
                if input_text.strip():
                    flat_fields.update(_parse_input_to_flat_fields(input_text))
            if not flat_fields:
                raise LogCollectionError(
                    "未提供输入：请使用字段参数（如 --tcf-scene/--ip/--issue-description）、"
                    "--input 或标准输入"
                )
        prepared = prepare_log_collection_case_from_input(
            json.dumps(flat_fields, ensure_ascii=False),
            project_root=project_root,
            case_file=options.case_file,
            output_dir_override=options.output_dir,
        )
    except OSError as exc:
        print(f"[logs] 无法读取输入: {exc}", file=sys.stderr)
        return 2
    except LogCollectionError as exc:
        print(f"[logs] {exc}", file=sys.stderr)
        return 2

    print(f"[logs] case={prepared.case_path}")
    for warning in prepared.warnings:
        print(f"[logs] warning: {warning}", file=sys.stderr)

    if not options.run:
        print(
            f"[logs] issue_id={prepared.case.issue_id} "
            f"env_type={prepared.case.env_type} "
            f"output_dir={prepared.case.output_dir}"
        )
        print(
            "[logs] 下一步: python3 -m log_collection --case "
            f"{shlex.quote(str(prepared.case_path))}"
        )
        return 0

    try:
        manifest = collect_and_clean(prepared.case)
    except LogCollectionError as exc:
        print(f"[logs] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底
        print(f"[logs] 运行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print_manifest_summary(manifest)
    return 0 if manifest["status"] in ("success", "partial") else 1
