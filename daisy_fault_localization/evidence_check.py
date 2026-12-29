"""root 的轻量事实复核：检查引用、冲突提示和未解决候选。

该工具只产生提醒，不重新分析根因，也不改变报告结论。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .citation_resolver import (
    CITATION_RE,
    CitationIndex,
    canonicalize_citations,
)
from .tasks import AnalysisTask, TaskError


NEGATIVE_MARKERS = (
    "不在本仓库",
    "未在本仓库",
    "仓库中没有",
    "仓库中不存在",
    "仓库未包含",
    "未找到",
    "无法获取",
)
READ_DOCS_RE = re.compile(r"READ_DOCS\s*[:：]\s*(\d+)")
CONCLUSION_LIMIT_MARKERS = (
    "无法确认",
    "无法核对",
    "不可核",
    "信息不足",
    "未读取",
    "遗漏",
    "外部脚本",
)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _cell(value: object, limit: int | None = None) -> str:
    text = "" if value is None else str(value)
    if limit is not None and len(text) > limit:
        text = text[:limit] + "..."
    return text.replace("|", "\\|").replace("\n", " ")


def _line_count(path: Path, cache: dict[Path, int | None]) -> int | None:
    if path in cache:
        return cache[path]
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            count = sum(1 for _ in handle)
    except OSError:
        count = None
    cache[path] = count
    return count


def _append_health_warnings(
    task: AnalysisTask,
    report_text: str,
    warnings: list[str],
    notes: list[str],
) -> None:
    """提示降级/产物缺失/结论范围风险，不修改结论。"""
    artifacts = task.output_dir / "artifacts"
    kb_path = artifacts / "knowledge_summary.md"
    if not kb_path.is_file():
        warnings.append("知识库产物缺失（knowledge_summary.md）；需在报告中记录降级")
    else:
        try:
            kb_text = kb_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            notes.append(f"无法读取知识库产物：{exc}")
        else:
            match = READ_DOCS_RE.search(kb_text)
            if not match:
                warnings.append(
                    "知识库产物缺少 READ_DOCS 标记，无法确认已读取正文"
                )
            elif int(match.group(1)) <= 0:
                warnings.append("知识库产物 READ_DOCS=0，未读取任何正文")

    log_path = artifacts / "log_analysis_report.md"
    if not log_path.is_file() or log_path.stat().st_size == 0:
        warnings.append("日志分析产物缺失或为空；需在报告中记录降级")

    check_path = artifacts / "artifact_check.json"
    if check_path.is_file():
        try:
            check_data = json.loads(check_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            notes.append(f"artifact_check.json 无法读取：{exc}")
        else:
            if isinstance(check_data, dict):
                for issue in check_data.get("issues", []):
                    warnings.append(f"artifact check 问题：{issue}")
                for item in check_data.get("files", []):
                    if (
                        isinstance(item, dict)
                        and item.get("status") == "partial"
                    ):
                        warnings.append(
                            f"{item.get('role')} worker 失败但产物被按 partial 复用；"
                            "报告需说明降级"
                        )

    if "非故障" in report_text:
        if any(marker in report_text for marker in CONCLUSION_LIMIT_MARKERS):
            warnings.append(
                "报告出现“非故障”同时包含信息不足/未读取/外部脚本等限制；"
                "请确认结论只覆盖实际证据范围，不要把“未发现失败”写成“用户所指操作正常”"
            )
        if any(marker in report_text for marker in CONCLUSION_LIMIT_MARKERS) is False:
            notes.append(
                "报告结论为“非故障”且未看到降级/不可核限制；请复核是否存在未覆盖范围"
            )

    trace_path = artifacts / "trace_scan.json"
    if trace_path.is_file() and "非故障" in report_text:
        try:
            trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            trace_data = None
        if isinstance(trace_data, dict):
            references = trace_data.get("references", [])
            if any(
                isinstance(item, dict) and item.get("status") == "not_found"
                for item in references
            ) and "不可核" not in report_text:
                warnings.append(
                    "存在 trace 未找到的外部文件，但报告未说明不可核范围"
                )


def verify_evidence(
    task: AnalysisTask,
    *,
    report_path: Path | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """核对报告中的 path:line 引用，并与 trace-scan 候选做轻量冲突检查。"""
    report = report_path or task.output_dir / "report.json"
    if not report.is_file():
        raise TaskError(f"report 不存在：{report}")
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"无法读取 report {report}：{exc}") from exc
    if not isinstance(data, dict):
        raise TaskError("report 顶层必须是 JSON 对象")
    sections = [
        str(data.get("Conclusion", "")),
        str(data.get("Process", "")),
    ]
    report_text = "\n".join(sections)

    warnings: list[str] = []
    notes: list[str] = []
    _append_health_warnings(task, report_text, warnings, notes)
    resolver = CitationIndex(task)
    citations: list[dict[str, Any]] = []
    line_cache: dict[Path, int | None] = {}
    seen_citations: set[tuple[str, int, int | None]] = set()
    for match in CITATION_RE.finditer(report_text):
        reference = match.group(1)
        start = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else None
        key = (reference, start, end)
        if key in seen_citations:
            continue
        seen_citations.add(key)
        resolution = resolver.resolve(reference)
        resolved = resolution.path
        if resolved is None:
            if resolution.status == "ambiguous":
                warning = (
                    f"引用文件名存在多个候选：{reference}:{start}；"
                    + ", ".join(str(item) for item in resolution.candidates)
                )
            else:
                warning = f"引用文件未找到：{reference}:{start}"
            warnings.append(warning)
            citations.append({
                "reference": f"{reference}:{start}",
                "status": resolution.status,
                "note": warning,
            })
            continue
        if not Path(reference).is_absolute():
            warnings.append(
                f"引用路径不是绝对路径：{reference}:{start}；"
                "报告引用统一使用绝对路径"
            )
        count = _line_count(resolved, line_cache)
        if count is not None and (start < 1 or start > count or (end and end > count)):
            warning = (
                f"引用行号超出范围：{reference}:{start}"
                + (f"-{end}" if end else "")
                + f"（文件共 {count} 行）"
            )
            warnings.append(warning)
            citations.append({
                "reference": f"{reference}:{start}",
                "status": "out_of_range",
                "note": warning,
            })
        else:
            citations.append({
                "reference": f"{reference}:{start}",
                "status": "ok",
                "note": str(resolved),
            })

    trace_path = task.output_dir / "artifacts" / "trace_scan.json"
    trace_references: list[dict[str, Any]] = []
    if trace_path.is_file():
        try:
            trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
            if isinstance(trace_data, dict) and isinstance(trace_data.get("references"), list):
                trace_references = [
                    item for item in trace_data["references"] if isinstance(item, dict)
                ]
        except (OSError, json.JSONDecodeError) as exc:
            notes.append(f"trace_scan.json 无法读取，未做候选冲突检查：{exc}")
    else:
        notes.append("trace_scan.json 未生成，未做候选冲突检查")

    def _has_basename(text: str, basename: str) -> bool:
        return re.search(
            rf"(?<![A-Za-z0-9_.@-]){re.escape(basename)}(?![A-Za-z0-9_.@-])",
            text,
        ) is not None

    def _segments(line: str) -> list[str]:
        return [item for item in re.split(r"[；;。]", line) if item.strip()]

    conflicts: list[dict[str, Any]] = []
    seen_conflicts: set[tuple[str, str]] = set()
    for reference in trace_references:
        if reference.get("status") != "found":
            continue
        basename = Path(str(reference.get("reference", ""))).name
        if not basename:
            continue
        for line in report_text.splitlines():
            for segment in _segments(line):
                if not _has_basename(segment, basename):
                    continue
                if not any(marker in segment for marker in NEGATIVE_MARKERS):
                    continue
                key = (basename, segment.strip())
                if key in seen_conflicts:
                    continue
                seen_conflicts.add(key)
                conflicts.append({
                    "basename": basename,
                    "candidates": reference.get("candidates", []),
                    "report_line": segment.strip()[:500],
                })
                warnings.append(
                    f"报告存在否定表述，但 trace-scan 在仓库发现候选：{basename} "
                    f"-> {', '.join(str(item) for item in reference.get('candidates', []))}"
                )
    unresolved = [
        {
            "reference": item.get("reference"),
            "status": item.get("status"),
            "note": item.get("note"),
        }
        for item in trace_references
        if item.get("status") in {"not_found", "ambiguous"}
    ]

    output = output_path or task.output_dir / "artifacts" / "evidence_verification.md"
    lines: list[str] = [
        "# Evidence verification\n\n",
        f"- report: {report}\n",
        f"- 引用检查: {len(citations)} 条；提醒: {len(warnings)} 条\n",
        "- 说明：只做事实一致性提示，不替代 root 的根因判断，也不自动改变结论。\n\n",
        "## 引用检查\n\n",
    ]
    if citations:
        lines.append("| 引用 | 结果 | 说明 |\n|---|---|---|\n")
        for item in citations:
            lines.append(
                f"| `{_cell(item['reference'])}` | {item['status']} | "
                f"{_cell(item['note'], 300)} |\n"
            )
    else:
        lines.append("报告未发现 `path:line` 形式的引用。\n")
    lines.append("\n## 否定表述与 trace 候选冲突\n\n")
    if conflicts:
        for item in conflicts:
            lines.append(
                f"- `{item['basename']}` 在报告中是否定表述，但仓库候选为："
                f"{', '.join(f'`{c}`' for c in item['candidates'])}；"
                f"报告行：{_cell(item['report_line'], 300)}\n"
            )
    else:
        lines.append("未发现冲突。\n")
    lines.append("\n## trace-scan 未解决候选（仅提示）\n\n")
    if unresolved:
        for item in unresolved:
            lines.append(
                f"- `{item['reference']}`：{item['status']}；{_cell(item['note'])}"
                "（只需判断是否与当前故障链相关）\n"
            )
    else:
        lines.append("无。\n")
    if warnings:
        lines.append("\n## 复核提醒\n\n")
        for warning in warnings:
            lines.append(f"- {warning}\n")
    if notes:
        lines.append("\n## 限制\n\n")
        for note in notes:
            lines.append(f"- {note}\n")
    _write_text(output, "".join(lines))

    return {
        "status": "warnings" if warnings else "ok",
        "output": str(output),
        "citations": len(citations),
        "conflicts": len(conflicts),
        "unresolved": len(unresolved),
        "warnings": warnings,
        "notes": notes,
    }
