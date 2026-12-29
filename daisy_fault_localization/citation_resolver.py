"""报告引用路径解析与归一化。

解析顺序：绝对路径 -> 显式前缀 -> 固定候选根目录 -> 唯一 basename。
只对唯一匹配做自动补齐；多候选返回 ambiguous，不猜测。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask


CITATION_RE = re.compile(
    r"(?<![A-Za-z0-9_./@-])"
    r"((?:(?:/?(?:[A-Za-z0-9_.@-]+/))*)[A-Za-z0-9_.@-]+"
    r"\.(?:log|py|md|ya?ml|json|sh|conf|ini|cfg|txt))"
    r":(\d+)(?:[\u2013-](\d+))?"
)
_ALLOWED_SUFFIXES = {
    ".log",
    ".py",
    ".md",
    ".yml",
    ".yaml",
    ".json",
    ".sh",
    ".conf",
    ".ini",
    ".cfg",
    ".txt",
}
_SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
}


@dataclass(frozen=True)
class CitationResolution:
    reference: str
    status: str
    path: Path | None = None
    candidates: tuple[Path, ...] = ()
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "resolved" and self.path is not None


class CitationIndex:
    """一次报告校验内复用的路径解析器与 basename 索引。"""

    def __init__(self, task: AnalysisTask) -> None:
        self.task = task
        self.repo_root = Path(__file__).resolve().parents[1]
        self._basename_index: dict[str, list[Path]] | None = None

    def _add_to_index(
        self, mapping: dict[str, list[Path]], path: Path
    ) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            return
        if not resolved.is_file():
            return
        mapping.setdefault(resolved.name, []).append(resolved)

    def _collect_code_explore_paths(self) -> list[Path]:
        paths: list[Path] = []
        artifact = self.task.output_dir / "artifacts" / "code_explore.json"
        if not artifact.is_file():
            return paths
        try:
            data = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return paths
        if not isinstance(data, dict):
            return paths

        def add(value: object) -> None:
            if isinstance(value, str) and value.strip():
                path = Path(value).expanduser()
                if not path.is_absolute():
                    text = value.strip()
                    for prefix, root in (
                        ("daisy_root/", self.task.daisy_root),
                        ("logs_dir/", self.task.logs_dir),
                        ("output_dir/", self.task.output_dir),
                        ("artifacts/", self.task.output_dir / "artifacts"),
                    ):
                        if text.startswith(prefix):
                            path = root / text[len(prefix):]
                            break
                    else:
                        path = self.task.daisy_root / path
                paths.append(path)

        for item in data.get("files", []):
            if isinstance(item, dict):
                add(item.get("path"))
        for chain in data.get("call_chains", []):
            if not isinstance(chain, dict):
                continue
            entry = chain.get("entry")
            if isinstance(entry, dict):
                add(entry.get("file"))
            for step in chain.get("steps", []):
                if isinstance(step, dict):
                    add(step.get("file"))
            for branch in chain.get("failure_branches", []):
                if isinstance(branch, dict):
                    add(branch.get("file"))
        return paths

    def _collect_trace_candidates(self) -> list[Path]:
        paths: list[Path] = []
        artifact = self.task.output_dir / "artifacts" / "trace_scan.json"
        if not artifact.is_file():
            return paths
        try:
            data = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return paths
        if not isinstance(data, dict):
            return paths
        for item in data.get("references", []):
            if not isinstance(item, dict):
                continue
            for candidate in item.get("candidates", []):
                if isinstance(candidate, str):
                    path = Path(candidate).expanduser()
                    if not path.is_absolute():
                        text = candidate.strip()
                        for prefix, root in (
                            ("daisy_root/", self.task.daisy_root),
                            ("logs_dir/", self.task.logs_dir),
                            ("output_dir/", self.task.output_dir),
                            ("artifacts/", self.task.output_dir / "artifacts"),
                        ):
                            if text.startswith(prefix):
                                path = root / text[len(prefix):]
                                break
                        else:
                            path = self.task.daisy_root / path
                    paths.append(path)
        return paths

    def _build_basename_index(self) -> dict[str, list[Path]]:
        if self._basename_index is not None:
            return self._basename_index
        mapping: dict[str, list[Path]] = {}
        for root in (self.task.output_dir, self.task.logs_dir):
            if root.is_dir():
                for path in root.rglob("*"):
                    if path.is_file():
                        self._add_to_index(mapping, path)

        for path in self._collect_code_explore_paths():
            self._add_to_index(mapping, path)
        for path in self._collect_trace_candidates():
            self._add_to_index(mapping, path)

        # 只有上面没有覆盖到的 basename 才需要依赖源码树全量索引。
        if self.task.daisy_root.is_dir():
            for dirpath, dirnames, filenames in os.walk(self.task.daisy_root):
                dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
                for filename in filenames:
                    path = Path(dirpath) / filename
                    if path.suffix.lower() not in _ALLOWED_SUFFIXES:
                        continue
                    self._add_to_index(mapping, path)

        self._basename_index = {
            name: sorted(set(values)) for name, values in mapping.items()
        }
        return self._basename_index

    def _direct_candidates(self, reference: str) -> list[Path]:
        raw = Path(reference)
        if raw.is_absolute():
            return [raw]
        candidates: list[Path] = []
        for prefix, root in (
            ("daisy_root/", self.task.daisy_root),
            ("logs_dir/", self.task.logs_dir),
            ("output_dir/", self.task.output_dir),
            ("artifacts/", self.task.output_dir / "artifacts"),
        ):
            if reference.startswith(prefix):
                candidates.append(root / reference[len(prefix):])
                break
        candidates.extend([
            self.task.output_dir / reference,
            self.task.output_dir / "artifacts" / reference,
            self.task.logs_dir / reference,
            self.task.daisy_root / reference,
            self.repo_root / reference,
        ])
        return candidates

    def resolve(self, reference: str) -> CitationResolution:
        raw = Path(reference)
        for candidate in self._direct_candidates(reference):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_file():
                return CitationResolution(reference, "resolved", resolved)
        if raw.is_absolute():
            return CitationResolution(
                reference, "missing", note="绝对路径文件不存在"
            )
        if "/" not in reference and "\\" not in reference:
            matches = self._build_basename_index().get(reference, [])
            if len(matches) == 1:
                return CitationResolution(reference, "resolved", matches[0])
            if len(matches) > 1:
                return CitationResolution(
                    reference,
                    "ambiguous",
                    candidates=tuple(matches),
                    note="找到多个同名文件，不能自动选择",
                )
        return CitationResolution(reference, "missing", note="未找到对应文件")


def canonicalize_citations(
    task: AnalysisTask,
    text: str,
    *,
    resolver: CitationIndex | None = None,
) -> str:
    """将可唯一解析的引用写成绝对路径，保留原有行号。"""
    index = resolver or CitationIndex(task)

    def replace(match: re.Match[str]) -> str:
        resolution = index.resolve(match.group(1))
        if not resolution.ok or resolution.path is None:
            return match.group(0)
        suffix = f":{match.group(2)}"
        if match.group(3):
            suffix += f"-{match.group(3)}"
        return f"{resolution.path}{suffix}"

    return CITATION_RE.sub(replace, text)


def find_citation_issues(
    task: AnalysisTask,
    text: str,
    *,
    resolver: CitationIndex | None = None,
) -> list[dict[str, Any]]:
    """返回所有不能唯一解析、行号越界或引用到空白行的报告引用。"""
    index = resolver or CitationIndex(task)
    issues: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int | None]] = set()
    for match in CITATION_RE.finditer(text):
        reference = match.group(1)
        start = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else None
        key = (reference, start, end)
        if key in seen:
            continue
        seen.add(key)
        resolution = index.resolve(reference)
        if not resolution.ok:
            issues.append({
                "reference": f"{reference}:{start}"
                + (f"-{end}" if end else ""),
                "status": resolution.status,
                "note": resolution.note,
                "candidates": [str(item) for item in resolution.candidates],
            })
            continue
        assert resolution.path is not None
        if start < 1 or (end is not None and (end < start or end < 1)):
            issues.append({
                "reference": f"{reference}:{start}"
                + (f"-{end}" if end else ""),
                "status": "invalid_line_range",
                "note": "引用行号必须是正整数，且结束行不能小于起始行",
                "candidates": [],
            })
            continue
        lines = _read_line_range(resolution.path, start, end)
        if lines is None:
            issues.append({
                "reference": f"{reference}:{start}"
                + (f"-{end}" if end else ""),
                "status": "read_error",
                "note": f"引用文件无法读取：{resolution.path}",
                "candidates": [],
            })
            continue
        last = end if end is not None else start
        missing = [line for line in range(start, last + 1) if line not in lines]
        if missing:
            issues.append({
                "reference": f"{reference}:{start}"
                + (f"-{end}" if end else ""),
                "status": "out_of_range",
                "note": (
                    f"引用行号超出文件范围（缺失第 {missing[0]} 行）："
                    f"{resolution.path}"
                ),
                "candidates": [],
            })
            continue
        if not any(lines[line].strip() for line in range(start, last + 1)):
            issues.append({
                "reference": f"{reference}:{start}"
                + (f"-{end}" if end else ""),
                "status": "empty_line",
                "note": f"引用行内容为空白：{resolution.path}",
                "candidates": [],
            })
    return issues


def _read_line_range(
    path: Path,
    start: int,
    end: int | None,
) -> dict[int, str] | None:
    """只读到 end 行为止，避免为巨大的日志文件建立全量行缓存。"""
    last = end if end is not None else start
    lines: dict[int, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, raw in enumerate(handle, 1):
                if line_number < start:
                    continue
                if line_number > last:
                    break
                lines[line_number] = raw.rstrip("\r\n")
                if line_number == last:
                    break
    except OSError:
        return None
    return lines


def collect_citation_evidence(
    task: AnalysisTask,
    text: str,
    *,
    resolver: CitationIndex | None = None,
    max_text_chars: int = 2000,
) -> dict[str, Any]:
    """收集每条引用的实际行文本，供 root 自检和 reviewer 做语义核对。"""
    index = resolver or CitationIndex(task)
    entries: list[dict[str, Any]] = []
    by_key: dict[tuple[str, int, int | None], dict[str, Any]] = {}
    token_re = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{1,}|\d+")
    for match in CITATION_RE.finditer(text):
        reference = match.group(1)
        start = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else None
        key = (reference, start, end)
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        if line_end == -1:
            line_end = len(text)
        claim_context = text[line_start:line_end].strip()[:800]
        if key in by_key:
            contexts = by_key[key].setdefault("claim_contexts", [])
            if claim_context and claim_context not in contexts:
                contexts.append(claim_context)
            continue
        resolution = index.resolve(reference)
        entry: dict[str, Any] = {
            "reference": f"{reference}:{start}" + (f"-{end}" if end else ""),
            "resolved": resolution.ok,
            "status": resolution.status,
            "note": resolution.note,
            "claim_contexts": [claim_context] if claim_context else [],
        }
        if resolution.ok and resolution.path is not None:
            entry["path"] = str(resolution.path)
            entry["start_line"] = start
            entry["end_line"] = end if end is not None else start
            lines = _read_line_range(resolution.path, start, end)
            if lines is None:
                entry["status"] = "read_error"
                entry["note"] = str(resolution.path)
            else:
                entry["status"] = "resolved"
                rendered = []
                budget = max_text_chars
                last = end if end is not None else start
                for line_number in range(start, last + 1):
                    if line_number not in lines:
                        entry["status"] = "out_of_range"
                        entry["missing_line"] = line_number
                        break
                    value = lines[line_number]
                    if budget >= 0:
                        clipped = value[:budget]
                        budget -= len(clipped)
                    else:
                        clipped = ""
                    rendered.append(
                        {"line": line_number, "text": clipped}
                    )
                entry["lines"] = rendered
        if isinstance(entry.get("lines"), list):
            source_text = "\n".join(
                str(item.get("text", ""))
                for item in entry["lines"]
                if isinstance(item, dict)
            )
            source_tokens = {
                token.lower() for token in token_re.findall(source_text)
            }
            claim_text = "\n".join(entry.get("claim_contexts", []))
            claim_tokens = {
                token.lower() for token in token_re.findall(claim_text)
            }
            overlap = sorted(source_tokens & claim_tokens)
            entry["semantic_check"] = {
                "overlap_tokens": overlap[:30],
                "needs_attention": not overlap,
                "note": (
                    "引用行与主张没有共同标识符/数字；请人工核对行内容是否真正支持主张"
                    if not overlap
                    else "存在共同标识符/数字，仍需结合上下文确认语义匹配"
                ),
            }
        entries.append(entry)
        by_key[key] = entry
    return {
        "citation_count": len(entries),
        "citations": entries,
    }
