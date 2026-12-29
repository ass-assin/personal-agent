"""确定性日志概览与片段提取。

概览只做统计（文件、行数、大小、首末时间），不做候选打分和窗口推断；
片段提取由 worker 显式给出文件、时间范围或行号范围。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask, TaskError


TIMESTAMP_RE = re.compile(
    r"(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)"
)
DEFAULT_MAX_LINES = 200
MAX_LINE_CHARS = 20000
SEARCH_LINE_CHARS = 2000
DEFAULT_MAX_MATCHES = 100


def _parse_time(value: str) -> datetime | None:
    text = value.strip().replace(",", ".")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _extract_time(line: str) -> tuple[datetime | None, str | None]:
    match = TIMESTAMP_RE.search(line)
    if not match:
        return None, None
    raw = match.group("ts")
    return _parse_time(raw), raw


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _manifest_summary(task: AnalysisTask) -> dict[str, Any]:
    path = task.logs_dir / "manifest.json"
    if not path.is_file():
        return {"path": str(path), "present": False}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"path": str(path), "present": True, "error": str(exc)}
    if not isinstance(raw, dict):
        return {"path": str(path), "present": True, "error": "manifest 顶层不是对象"}
    summary: dict[str, Any] = {"path": str(path), "present": True}
    for key in ("status", "master_node", "nodes", "time_range", "warnings", "errors"):
        if key in raw:
            summary[key] = raw[key]
    for key in ("cleaned_files", "raw_files", "delivery_files"):
        if isinstance(raw.get(key), list):
            summary[key + "_count"] = len(raw[key])
    return summary


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def scan_log_overview(
    task: AnalysisTask,
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """生成 cleaned 日志的轻量统计概览（不推断窗口、不选候选）。"""
    cleaned = task.logs_dir / "cleaned"
    if not cleaned.is_dir():
        raise TaskError(f"cleaned 日志目录不存在：{cleaned}")
    files: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_lines = 0
    total_bytes = 0
    for path in sorted(
        (item for item in cleaned.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(cleaned).as_posix(),
    ):
        size = path.stat().st_size
        lines = 0
        first_ts: datetime | None = None
        last_ts: datetime | None = None
        first_line = ""
        last_line = ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    lines += 1
                    line = raw.rstrip("\r\n")
                    if lines == 1:
                        first_line = line[:300]
                    last_line = line[:300]
                    parsed, _ = _extract_time(line)
                    if parsed is None:
                        continue
                    if first_ts is None or parsed < first_ts:
                        first_ts = parsed
                    if last_ts is None or parsed > last_ts:
                        last_ts = parsed
        except OSError as exc:
            warnings.append(f"无法读取日志概览文件 {path}：{exc}")
            continue
        total_lines += lines
        total_bytes += size
        files.append({
            "path": str(path),
            "relative_path": path.relative_to(task.logs_dir).as_posix(),
            "size_bytes": size,
            "line_count": lines,
            "first_timestamp": first_ts.isoformat(sep=" ") if first_ts else None,
            "last_timestamp": last_ts.isoformat(sep=" ") if last_ts else None,
            "first_line": first_line,
            "last_line": last_line,
        })
    payload = {
        "status": "ok",
        "logs_dir": str(task.logs_dir),
        "cleaned_dir": str(cleaned),
        "manifest": _manifest_summary(task),
        "files": files,
        "file_count": len(files),
        "total_lines": total_lines,
        "total_bytes": total_bytes,
        "warnings": warnings,
        "notes": [
            "只做确定性统计；时间窗口和候选日志由 worker 结合 issue_info 自行确定。",
            "非时间戳行的首末时间仅反映该文件中出现的最早/最晚时间。",
            "manifest.master_node 是采集时记录的主控；故障窗口实际主控可能不同，需结合节点 API 日志核对。",
        ],
    }
    output = output_path or task.output_dir / "artifacts" / "log_overview.json"
    _write_json(output, payload)
    markdown_path = output.with_suffix(".md")
    lines = [
        "# Log overview\n\n",
        f"- logs_dir: {task.logs_dir}\n",
        f"- cleaned_dir: {cleaned}\n",
        f"- files: {len(files)}; lines: {total_lines}; bytes: {total_bytes}\n",
        f"- manifest: {task.logs_dir / 'manifest.json'} "
        f"(master_node={_cell(payload['manifest'].get('master_node', '-'))})\n",
        "- 说明：仅统计，不做候选筛选、不做窗口推断。\n\n",
        "| 文件（相对 logs_dir） | 行数 | 大小 | 首时间 | 末时间 |\n",
        "|---|---:|---:|---|---|\n",
    ]
    for item in files:
        lines.append(
            f"| {_cell(item['relative_path'])} | {item['line_count']} | "
            f"{item['size_bytes']} | {_cell(item['first_timestamp'] or '-')} | "
            f"{_cell(item['last_timestamp'] or '-')} |\n"
        )
    if warnings:
        lines.append("\n## 限制\n\n")
        lines.extend(f"- {warning}\n" for warning in warnings)
    _write_text(markdown_path, "".join(lines))
    return {
        "status": "ok",
        "json_artifact": str(output),
        "markdown_artifact": str(markdown_path),
        "file_count": len(files),
        "total_lines": total_lines,
        "warnings": warnings,
    }


def _resolve_log_file(task: AnalysisTask, file: str) -> Path:
    raw = Path(file).expanduser()
    if raw.is_absolute():
        candidate = raw.resolve()
    else:
        text = file
        if text.startswith("logs_dir/"):
            text = text[len("logs_dir/"):]
        candidate = (task.logs_dir / text).resolve()
    if not candidate.is_file():
        if "/" not in file and "\\" not in file:
            matches = sorted(
                {
                    item.resolve()
                    for item in (task.logs_dir).rglob(file)
                    if item.is_file()
                }
            )
            if len(matches) == 1:
                candidate = matches[0]
            elif len(matches) > 1:
                raise TaskError(
                    "日志文件名存在多个候选：" + ", ".join(str(item) for item in matches)
                )
        if not candidate.is_file():
            raise TaskError(f"日志文件不存在：{file}")
    logs_root = task.logs_dir.resolve()
    try:
        candidate.relative_to(logs_root)
    except ValueError as exc:
        raise TaskError(f"只能读取 logs_dir 下的日志：{candidate}") from exc
    return candidate


def _search_log_files(task: AnalysisTask, *, file: str | None, scope: str) -> list[Path]:
    if file:
        return [_resolve_log_file(task, file)]
    if scope == "cleaned":
        base = task.logs_dir / "cleaned"
    elif scope == "raw":
        base = task.logs_dir / "raw"
    elif scope == "all":
        base = task.logs_dir
    else:
        raise TaskError(f"未知的日志搜索 scope：{scope}")
    if not base.is_dir():
        raise TaskError(f"日志目录不存在：{base}")
    return sorted(
        (item for item in base.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(task.logs_dir).as_posix(),
    )


def search_logs(
    task: AnalysisTask,
    *,
    pattern: str,
    file: str | None = None,
    scope: str = "cleaned",
    start_time: str | None = None,
    end_time: str | None = None,
    max_matches: int = DEFAULT_MAX_MATCHES,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """流式搜索日志，不限制文件大小；返回相对路径、行号、时间戳和原文。"""
    if not pattern:
        raise TaskError("log-search 需要非空 pattern")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise TaskError(f"log-search pattern 不是合法正则：{exc}") from exc
    if max_matches < 1:
        raise TaskError("max-matches 必须 >= 1")
    start_dt = _parse_time(start_time) if start_time else None
    end_dt = _parse_time(end_time) if end_time else None
    if start_time and start_dt is None:
        raise TaskError(f"无法解析 start-time：{start_time!r}")
    if end_time and end_dt is None:
        raise TaskError(f"无法解析 end-time：{end_time!r}")
    if start_dt and end_dt and end_dt < start_dt:
        raise TaskError("end-time 不能早于 start-time")

    files = _search_log_files(task, file=file, scope=scope)
    logs_root = task.logs_dir.resolve()
    time_filter = start_dt is not None or end_dt is not None
    matches: list[dict[str, Any]] = []
    searched_files = 0
    scanned_lines = 0
    skipped_binary = 0
    skipped_unreadable = 0
    truncated = False
    for path in files:
        try:
            with path.open("rb") as handle:
                if b"\x00" in handle.read(8192):
                    skipped_binary += 1
                    continue
            relative = path.relative_to(logs_root).as_posix()
            last_in_window = False
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                searched_files += 1
                for line_no, raw in enumerate(handle, 1):
                    scanned_lines += 1
                    text = raw.rstrip("\r\n")
                    parsed, raw_ts = _extract_time(text)
                    if time_filter:
                        if parsed is not None:
                            last_in_window = bool(
                                (start_dt is None or parsed >= start_dt)
                                and (end_dt is None or parsed <= end_dt)
                            )
                        in_window = last_in_window
                    else:
                        in_window = True
                    if not in_window or not rx.search(text):
                        continue
                    if len(matches) >= max_matches:
                        truncated = True
                        break
                    item: dict[str, Any] = {
                        "relative_path": relative,
                        "line": line_no,
                        "timestamp": raw_ts,
                        "text": text[:SEARCH_LINE_CHARS],
                    }
                    if len(text) > SEARCH_LINE_CHARS:
                        item["note"] = f"行内容超过 {SEARCH_LINE_CHARS} 字符，已截断"
                    matches.append(item)
        except OSError:
            skipped_unreadable += 1
        if truncated:
            break
    payload: dict[str, Any] = {
        "status": "ok",
        "pattern": pattern,
        "scope": "file" if file else scope,
        "file": file,
        "selection": {
            "start_time": start_time,
            "end_time": end_time,
            "max_matches": max_matches,
        },
        "searched_files": searched_files,
        "scanned_lines": scanned_lines,
        "skipped_binary": skipped_binary,
        "skipped_unreadable": skipped_unreadable,
        "returned": len(matches),
        "truncated": truncated,
        "matches": matches,
    }
    output = output_path or task.output_dir / "artifacts" / "log_search.json"
    _write_json(output, payload)
    result = dict(payload)
    result["json_artifact"] = str(output)
    return result


def slice_log(
    task: AnalysisTask,
    *,
    file: str,
    start_line: int | None = None,
    end_line: int | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    max_lines: int = DEFAULT_MAX_LINES,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """按精确行号或显式时间窗口读取日志片段，返回带行号原始文本。"""
    if start_line is None and end_line is None and not start_time and not end_time:
        raise TaskError("log-slice 至少需要行号范围或时间范围")
    if start_line is not None and start_line < 1:
        raise TaskError("start-line 必须 >= 1")
    if end_line is not None and end_line < 1:
        raise TaskError("end-line 必须 >= 1")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise TaskError("end-line 不能小于 start-line")
    if max_lines < 1:
        raise TaskError("max-lines 必须 >= 1")
    start_dt = _parse_time(start_time) if start_time else None
    end_dt = _parse_time(end_time) if end_time else None
    if start_time and start_dt is None:
        raise TaskError(f"无法解析 start-time：{start_time!r}")
    if end_time and end_dt is None:
        raise TaskError(f"无法解析 end-time：{end_time!r}")
    if start_dt and end_dt and end_dt < start_dt:
        raise TaskError("end-time 不能早于 start-time")

    path = _resolve_log_file(task, file)
    selected: list[dict[str, Any]] = []
    total_lines = 0
    truncated = False
    next_line: int | None = None
    last_in_window = False
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_no, raw in enumerate(handle, start=1):
            total_lines = line_no
            text = raw.rstrip("\r\n")
            parsed, raw_ts = _extract_time(text)
            in_line_range = (
                (start_line is None or line_no >= start_line)
                and (end_line is None or line_no <= end_line)
            )
            if start_dt is None and end_dt is None:
                selected_here = in_line_range
            elif parsed is not None:
                selected_here = (
                    (start_dt is None or parsed >= start_dt)
                    and (end_dt is None or parsed <= end_dt)
                    and in_line_range
                )
                last_in_window = selected_here
            else:
                selected_here = in_line_range and last_in_window
            if not selected_here:
                continue
            if len(selected) >= max_lines:
                truncated = True
                if next_line is None:
                    next_line = line_no
                continue
            if len(text) > MAX_LINE_CHARS:
                display = text[:MAX_LINE_CHARS]
                text_note: str | None = f"行内容超过 {MAX_LINE_CHARS} 字符，已截断"
            else:
                display = text
                text_note = None
            item: dict[str, Any] = {
                "line": line_no,
                "timestamp": raw_ts,
                "text": display,
            }
            if text_note:
                item["note"] = text_note
            selected.append(item)
    payload: dict[str, Any] = {
        "status": "ok",
        "file": str(path),
        "relative_path": path.relative_to(task.logs_dir.resolve()).as_posix(),
        "total_lines": total_lines,
        "selection": {
            "start_line": start_line,
            "end_line": end_line,
            "start_time": start_time,
            "end_time": end_time,
            "max_lines": max_lines,
        },
        "returned": len(selected),
        "truncated": truncated,
        "next_line": next_line,
        "lines": selected,
    }
    if output_path is not None:
        _write_json(output_path, payload)
    return payload
