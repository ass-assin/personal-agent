"""通用引用扫描：把日志/产物中提到的外部文件映射为仓库候选。

这是候选发现工具，不是必读清单。它不判断业务相关性，也不要求读取 playbook；
后续 worker 只追踪与当前故障链相关的候选。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask, TaskError


REF_EXTENSIONS = (
    "py|sh|ya?ml|json|conf|ini|xml|j2|service|timer|env|cfg|properties|toml"
)
REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"((?:/?(?:[A-Za-z0-9_.-]+/)+)?[A-Za-z0-9_.-]+\.(?:"
    + REF_EXTENSIONS
    + r"))"
    r"(?![A-Za-z0-9_./-])"
)
DEFAULT_SOURCES = (
    "log_key_facts.md",
    "log_analysis_report.md",
    "long_line_evidence.md",
    "code_analysis.md",
)
SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
}
SKIP_REF_NAMES = {
    "manifest.json",
    "artifact_check.json",
    "long_line_evidence.json",
    "trace_scan.json",
    "git_scan.json",
}


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _source_paths(task: AnalysisTask, explicit: list[str] | None) -> list[Path]:
    if explicit:
        paths = []
        for item in explicit:
            path = Path(item).expanduser()
            if not path.is_absolute():
                path = (task.output_dir / path) if not path.exists() else path
            path = path.resolve()
            if path.is_file():
                paths.append(path)
        if not paths:
            raise TaskError("trace-scan 指定的 source 均不存在")
        return paths
    artifacts = task.output_dir / "artifacts"
    return [
        artifacts / name
        for name in DEFAULT_SOURCES
        if (artifacts / name).is_file()
    ]


def _extract_references(sources: list[Path]) -> dict[str, dict[str, Any]]:
    references: dict[str, dict[str, Any]] = {}
    for source in sources:
        try:
            text = source.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            for match in REF_RE.finditer(line):
                start = match.start(1)
                before = line[max(0, start - 12) : start]
                if "://" in before:
                    continue
                ref = match.group(1).strip("`'\"()[]{}<>.,;")
                if not ref or "..." in ref or "/../" in ref or ref.startswith("../"):
                    continue
                if Path(ref).name in SKIP_REF_NAMES:
                    continue
                entry = references.setdefault(
                    ref,
                    {
                        "reference": ref,
                        "kind": (
                            "absolute"
                            if ref.startswith("/")
                            else "relative"
                            if "/" in ref
                            else "bare"
                        ),
                        "sources": [],
                    },
                )
                location = f"{source.name}:{line_no}"
                if location not in entry["sources"] and len(entry["sources"]) < 12:
                    entry["sources"].append(location)
    return references


def _basename_index(
    root: Path,
    wanted: set[str],
    *,
    max_candidates: int,
) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    if not wanted:
        return index
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for filename in filenames:
            if filename not in wanted:
                continue
            relative = (Path(dirpath) / filename).relative_to(root).as_posix()
            bucket = index.setdefault(filename, [])
            if relative not in bucket and len(bucket) < max_candidates:
                bucket.append(relative)
    for bucket in index.values():
        bucket.sort()
    return index


def _resolve(
    root: Path,
    ref: str,
    index: dict[str, list[str]],
    *,
    max_candidates: int,
) -> tuple[str, list[str], str]:
    exact: str | None = None
    if ref.startswith("/"):
        candidate = Path(ref)
        if candidate.is_file():
            try:
                exact = candidate.resolve().relative_to(root).as_posix()
            except ValueError:
                exact = None
    elif "/" in ref:
        candidate = (root / ref).resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            exact = candidate.relative_to(root).as_posix()
    if exact:
        return "found", [exact], "exact"
    candidates = index.get(Path(ref).name, [])[:max_candidates]
    if len(candidates) == 1:
        note = (
            "绝对路径未落在仓库内，按 basename 匹配"
            if ref.startswith("/")
            else "按 basename 匹配"
        )
        return "found", candidates, note
    if len(candidates) > 1:
        return "ambiguous", candidates, "basename 多个候选，需按路径/上下文判断"
    return "not_found", [], "仓库内未找到同名候选"


def scan_trace_references(
    task: AnalysisTask,
    *,
    source_paths: list[str] | None = None,
    output_path: Path | None = None,
    max_candidates: int = 10,
) -> dict[str, Any]:
    """扫描产物中的外部文件引用并输出候选表。"""
    if max_candidates < 1:
        raise TaskError("trace-scan 的 max-candidates 必须为正整数")
    sources = _source_paths(task, source_paths)
    if not sources:
        raise TaskError(
            "没有可扫描的产物；请先完成 log-worker 生成 log_analysis_report.md，"
            "或通过 --source 指定产物"
        )
    references = _extract_references(sources)
    wanted = {Path(ref).name for ref in references}
    index = _basename_index(task.daisy_root, wanted, max_candidates=max_candidates)
    records: list[dict[str, Any]] = []
    counts = {"found": 0, "ambiguous": 0, "not_found": 0}
    for ref in sorted(references):
        entry = references[ref]
        status, candidates, note = _resolve(
            task.daisy_root, ref, index, max_candidates=max_candidates
        )
        counts[status] += 1
        entry.update({
            "status": status,
            "candidates": candidates,
            "note": note,
        })
        records.append(entry)

    output = output_path or task.output_dir / "artifacts" / "trace_scan.json"
    markdown = output.with_suffix(".md")
    payload = {
        "status": "ok",
        "issue_id": task.issue_id,
        "daisy_root": str(task.daisy_root),
        "sources": [str(source) for source in sources],
        "summary": counts,
        "references": records,
    }
    _write_text(output, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    lines: list[str] = [
        "# Trace scan candidates\n\n",
        f"- issue_id: {task.issue_id}\n",
        f"- 扫描来源: {', '.join(source.name for source in sources)}\n",
        f"- 候选统计: found={counts['found']}, ambiguous={counts['ambiguous']}, "
        f"not_found={counts['not_found']}\n",
        "- 说明：这里只发现日志/产物提到的文件；**不是必读清单**。\n",
        "- 只追踪与当前故障操作链相关的候选；无关候选无需读取，也不需要逐条展开 playbook。\n\n",
        "| 引用 | 出现位置 | 状态 | 仓库候选 | 备注 |\n",
        "|---|---|---|---|---|\n",
    ]
    for record in records:
        candidates = "<br>".join(
            f"`{_cell(candidate)}`" for candidate in record["candidates"]
        ) or "-"
        lines.append(
            f"| `{_cell(record['reference'])}` | {_cell(', '.join(record['sources']))} | "
            f"{record['status']} | {candidates} | {_cell(record['note'])} |\n"
        )
    if not records:
        lines.append("\n未发现可解析的文件引用；这不代表问题没有外部依赖，请结合日志判断。\n")
    _write_text(markdown, "".join(lines))

    return {
        "status": "ok",
        "json": str(output),
        "markdown": str(markdown),
        "summary": counts,
        "references": len(records),
    }
