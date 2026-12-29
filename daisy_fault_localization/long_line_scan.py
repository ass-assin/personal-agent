"""确定性提取日志长行中的结构化执行证据。

只读取 cleaned 日志，不修改日志。解析结果写入 output_dir/artifacts，
用于补充 agent 用 cut/head 摘要长行时容易丢失的字段。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask, TaskError


MARKERS = (
    "set_ansible_config result",
    "parse_result",
    "complete_success",
    "stdout_lines",
)
SELECT_KEYS = (
    "host",
    "hostname",
    "cmd",
    "command",
    "cmdline",
    "rc",
    "failed",
    "unreachable",
    "skipped",
    "changed",
    "stdout",
    "stderr",
    "stdout_lines",
    "msg",
)


def _find_balanced(text: str, start: int) -> str | None:
    """从 start 处的 '[' 或 '{' 开始，返回配对的字面量片段。"""
    stack: list[str] = []
    quote: str | None = None
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char in "[{":
            stack.append(char)
        elif char in "]}":
            if not stack:
                return None
            stack.pop()
            if not stack:
                return text[start : index + 1]
    return None


def _parse_literal(segment: str) -> Any:
    try:
        return json.loads(segment)
    except (ValueError, TypeError):
        pass
    try:
        return ast.literal_eval(segment)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None


def _parse_after_marker(line: str, marker: str) -> Any:
    marker_index = line.find(marker)
    if marker_index < 0:
        return None
    for offset, char in enumerate(line[marker_index + len(marker) :], start=marker_index + len(marker)):
        if char not in "[{":
            continue
        segment = _find_balanced(line, offset)
        if segment is None:
            continue
        parsed = _parse_literal(segment)
        if parsed is not None:
            return parsed
    return None


def _collect_command_records(
    value: Any,
    path: str = "",
    inherited_host: str | None = None,
    records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if records is None:
        records = []
    if isinstance(value, dict):
        host = value.get("host") or value.get("hostname") or inherited_host
        if any(key in value for key in ("stdout_lines", "cmd", "command", "rc")):
            record: dict[str, Any] = {
                "path": path or "/",
                "host": host,
            }
            for key in SELECT_KEYS:
                if key in value:
                    record[key] = value[key]
            lines = record.get("stdout_lines")
            if isinstance(lines, str):
                record["stdout_lines"] = lines.splitlines()
            elif isinstance(lines, list):
                record["stdout_lines"] = [str(item) for item in lines]
            records.append(record)
        for key, child in value.items():
            child_path = f"{path}/{key}" if path else str(key)
            _collect_command_records(child, child_path, host, records)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_path = f"{path}[{index}]" if path else f"[{index}]"
            _collect_command_records(child, child_path, inherited_host, records)
    return records


def _parse_line(line: str) -> tuple[str | None, list[dict[str, Any]]]:
    for marker in MARKERS:
        parsed = _parse_after_marker(line, marker)
        if parsed is None:
            continue
        records = _collect_command_records(parsed)
        if records:
            return marker, records
    return None, []


def _cell(value: object, limit: int | None = None) -> str:
    text = "" if value is None else str(value)
    if limit is not None and len(text) > limit:
        text = text[:limit] + "..."
    return text.replace("|", "\\|").replace("\n", " ")


def _stdout_text(record: dict[str, Any], max_lines: int) -> str:
    lines = record.get("stdout_lines")
    if not isinstance(lines, list):
        raw = record.get("stdout")
        lines = raw.splitlines() if isinstance(raw, str) else []
    shown = [str(item) for item in lines[:max_lines]]
    text = "<br>".join(shown)
    if len(lines) > max_lines:
        text += f"<br>...（共 {len(lines)} 行）"
    return _cell(text)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def scan_long_lines(
    task: AnalysisTask,
    *,
    output_path: Path | None = None,
    min_chars: int = 1024,
    max_records: int = 200,
    max_stdout_lines: int = 80,
) -> dict[str, Any]:
    """扫描 cleaned 日志中的长行，解析并输出执行证据。"""
    if min_chars < 1 or max_records < 1 or max_stdout_lines < 0:
        raise TaskError("long-line-scan 的 min-chars/max-records 必须为正，max-stdout-lines 不能为负")
    cleaned = task.logs_dir / "cleaned"
    if not cleaned.is_dir():
        raise TaskError(f"cleaned 日志目录不存在：{cleaned}")
    output = output_path or task.output_dir / "artifacts" / "long_line_evidence.json"
    markdown = output.with_suffix(".md")

    evidence: list[dict[str, Any]] = []
    warnings: list[str] = []
    lines_scanned = 0
    long_lines = 0
    truncated = False
    for path in sorted(item for item in cleaned.rglob("*") if item.is_file()):
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError as exc:
            warnings.append(f"无法读取 {path}：{exc}")
            continue
        with handle:
            for line_no, raw_line in enumerate(handle, start=1):
                lines_scanned += 1
                line = raw_line.rstrip("\n")
                if len(line) < min_chars:
                    continue
                long_lines += 1
                marker, records = _parse_line(line)
                if not records:
                    continue
                for record in records:
                    if len(evidence) >= max_records:
                        truncated = True
                        break
                    evidence.append({
                        "source": path.relative_to(task.logs_dir).as_posix(),
                        "line": line_no,
                        "line_chars": len(line),
                        "marker": marker,
                        **record,
                    })
                if truncated:
                    break
        if truncated:
            break

    payload = {
        "status": "ok",
        "issue_id": task.issue_id,
        "min_chars": min_chars,
        "lines_scanned": lines_scanned,
        "long_lines": long_lines,
        "record_count": len(evidence),
        "truncated": truncated,
        "records": evidence,
        "warnings": warnings,
    }
    _write_text(output, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    lines: list[str] = [
        "# Long-line structured evidence\n\n",
        f"- issue_id: {task.issue_id}\n",
        f"- 扫描行数: {lines_scanned}；长行数: {long_lines}；提取执行记录: {len(evidence)}\n",
        "- 说明：只解析长行中的结构化字段；完整 stdout_lines 见同目录 JSON。\n",
        "- 仅作为事实证据，不替代根因判断。\n\n",
    ]
    if not evidence:
        lines.append("未发现可解析的长行执行记录。\n")
    else:
        lines.append("| # | 来源 | 主机 | 命令 | rc | failed | unreachable | stdout 摘要 |\n")
        lines.append("|---|---|---|---|---|---|---|---|\n")
        for index, record in enumerate(evidence, start=1):
            lines.append(
                "| {index} | {source}:{line} | {host} | {cmd} | {rc} | {failed} | "
                "{unreachable} | {stdout} |\n".format(
                    index=index,
                    source=_cell(record.get("source")),
                    line=record.get("line"),
                    host=_cell(record.get("host")),
                    cmd=_cell(record.get("cmd") or record.get("command"), 300),
                    rc=_cell(record.get("rc")),
                    failed=_cell(record.get("failed")),
                    unreachable=_cell(record.get("unreachable")),
                    stdout=_stdout_text(record, max_stdout_lines),
                )
            )
    if truncated:
        lines.append(f"\n> 达到 max_records={max_records}，后续记录未写入。\n")
    if warnings:
        lines.append("\n## 读取限制\n\n")
        for warning in warnings:
            lines.append(f"- {warning}\n")
    _write_text(markdown, "".join(lines))

    return {
        "status": "ok",
        "json": str(output),
        "markdown": str(markdown),
        "records": len(evidence),
        "long_lines": long_lines,
        "truncated": truncated,
        "warnings": warnings,
    }
