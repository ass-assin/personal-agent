"""从 code_explore.json 确定性抽取 core 函数源码，生成 code_files.md。

替代原来的 code-read worker：不再让第二个读码 agent 重新检索/通读源码，
只把 code-explore 已定位的 files/symbols 与 call_chains 的 file/line/symbol
固化为可引用的源码证据。抽取失败/缺失如实记录，不编造内容。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask, TaskError


MAX_ANALYZED_FILES = 5
MIN_SNIPPET_LINES = 10
MAX_SNIPPET_LINES = 240
CONTEXT_RADIUS = 10


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _resolve(task: AnalysisTask, raw: str) -> tuple[str, Path] | None:
    rel = Path(str(raw).strip())
    if rel.is_absolute() or ".." in rel.parts:
        return None
    resolved = (task.daisy_root / rel).resolve()
    if not resolved.is_relative_to(task.daisy_root):
        return None
    return resolved.relative_to(task.daisy_root).as_posix(), resolved


def _symbol_block(
    lines: list[str],
    symbol: str,
    line_number: int | None = None,
) -> tuple[str, int, int] | None:
    """按符号名/行号定位定义块，返回 (源码文本, 起始行, 结束行)。"""
    name = symbol.strip()
    if name:
        # 支持 类.方法 / self.method 之类的尾段匹配。
        short = re.split(r"[.:]", name)[-1] or name
        pattern = re.compile(
            rf"^\s*(?:async\s+def|def|class)\s+{re.escape(short)}\b"
        )
        matches = [
            (idx, text)
            for idx, text in enumerate(lines)
            if pattern.search(text)
        ]
        if line_number and len(matches) > 1:
            matches.sort(key=lambda item: abs(item[0] + 1 - line_number))
        if matches:
            start_idx = matches[0][0]
            indent = len(lines[start_idx]) - len(lines[start_idx].lstrip(" "))
            end_idx = start_idx
            for idx in range(start_idx + 1, len(lines)):
                text = lines[idx]
                stripped = text.strip()
                if not stripped or stripped.startswith("#"):
                    end_idx = idx
                    continue
                current_indent = len(text) - len(text.lstrip(" "))
                if current_indent <= indent:
                    break
                end_idx = idx
            return "\n".join(lines[start_idx : end_idx + 1]), start_idx + 1, end_idx + 1
    if line_number and 1 <= line_number <= len(lines):
        start = max(1, line_number - CONTEXT_RADIUS)
        end = min(len(lines), line_number + CONTEXT_RADIUS)
        return "\n".join(lines[start - 1 : end]), start, end
    return None


def _collect(data: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def add(raw_path: str, *, symbol: str = "", line: int | None = None, chain_status: str = "") -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        key = raw_path.strip()
        if key not in entries:
            entries[key] = {"symbols": [], "positions": [], "score": 0, "statuses": []}
            order.append(key)
        entry = entries[key]
        if symbol and symbol not in entry["symbols"]:
            entry["symbols"].append(symbol)
        if line is not None:
            entry["positions"].append({"line": line, "symbol": symbol})
        if chain_status:
            entry["statuses"].append(chain_status)
            entry["score"] += 3 if chain_status == "executed" else 1 if chain_status == "reference" else 0

    files = data.get("files")
    if isinstance(files, list):
        for index, item in enumerate(files):
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if isinstance(path, str):
                add(path)
                # files 顺序体现探索相关度
                entries[path.strip()]["score"] += max(0, 3 - index)
            symbols = item.get("symbols")
            if isinstance(path, str) and isinstance(symbols, list):
                for symbol in symbols:
                    if isinstance(symbol, str) and symbol.strip():
                        add(path, symbol=symbol.strip())
    chains = data.get("call_chains")
    if isinstance(chains, list):
        for chain in chains:
            if not isinstance(chain, dict):
                continue
            status = str(chain.get("status") or "")
            entry = chain.get("entry")
            if isinstance(entry, dict):
                add(
                    str(entry.get("file") or ""),
                    symbol=str(entry.get("symbol") or ""),
                    line=entry.get("line") if isinstance(entry.get("line"), int) else None,
                    chain_status=status,
                )
            steps = chain.get("steps")
            if isinstance(steps, list):
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    add(
                        str(step.get("file") or ""),
                        symbol=str(step.get("symbol") or ""),
                        line=step.get("line") if isinstance(step.get("line"), int) else None,
                        chain_status=status,
                    )
    return entries, order


def render_code_files(task: AnalysisTask, data: dict[str, Any]) -> str:
    entries, order = _collect(data)
    ranked = sorted(
        order,
        key=lambda key: (-entries[key]["score"], order.index(key)),
    )
    out: list[str] = [
        "# Code files (deterministic extract from code_explore.json)\n\n",
        f"- daisy_root: {task.daisy_root}\n",
        "- 来源: artifacts/code_explore.json（由脚本抽取，无 code-read worker）\n",
        f"- 候选取前 {MAX_ANALYZED_FILES} 个最相关文件（按 call_chains 状态与 files 顺序）\n\n",
    ]
    analyzed: list[str] = []
    missing: list[str] = []
    for rel_raw in ranked:
        entry = entries[rel_raw]
        resolved = _resolve(task, rel_raw)
        if resolved is None:
            out.append(f"## {rel_raw}\n\n- 跳过：非法或越出 daisy_root 的路径\n\n")
            missing.append(f"{rel_raw}（非法路径）")
            continue
        rel, path = resolved
        if len(analyzed) >= MAX_ANALYZED_FILES:
            out.append(f"## {rel}\n\n- 未展开：超出 ANALYZED_FILES 前 {MAX_ANALYZED_FILES} 个\n\n")
            continue
        if not path.is_file():
            out.append(f"## {rel}\n\n- 文件不存在（未找到）：{path}\n\n")
            missing.append(rel)
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            out.append(f"## {rel}\n\n- 读取失败：{exc}\n\n")
            missing.append(rel)
            continue
        analyzed.append(rel)
        out.append(f"## {rel}\n\n")
        out.append(f"- 总行数: {len(lines)}\n")
        out.append(f"- 命中符号: {', '.join(entry['symbols']) or '(无)'}\n\n")
        emitted: set[tuple[int, int]] = set()
        wanted: list[tuple[str, int | None]] = []
        for position in entry["positions"]:
            wanted.append((position.get("symbol") or "", position.get("line")))
        for symbol in entry["symbols"]:
            wanted.append((symbol, None))
        for symbol, line_number in wanted:
            block = _symbol_block(lines, symbol, line_number)
            if block is None:
                label = symbol or f"line {line_number}"
                out.append(f"- 未定位到符号/行号：{label}\n")
                continue
            snippet, start, end = block
            key = (start, end)
            if key in emitted:
                continue
            emitted.add(key)
            if end - start + 1 < MIN_SNIPPET_LINES and line_number:
                # 上下文不足时扩展到最小行数。
                start = max(1, start - (MIN_SNIPPET_LINES - (end - start + 1)))
                end = min(len(lines), start + MIN_SNIPPET_LINES - 1)
                snippet = "\n".join(lines[start - 1 : end])
            if end - start + 1 > MAX_SNIPPET_LINES:
                end = start + MAX_SNIPPET_LINES - 1
                snippet = "\n".join(lines[start - 1 : end])
            label = symbol or f"line {line_number}"
            out.append(f"### {label} (L{start}-L{end})\n\n")
            out.append("```\n")
            out.append(snippet)
            out.append("\n```\n\n")
        if not emitted:
            out.append("- 未抽取到任何源码片段（符号/行号均未命中）\n\n")
    if not ranked:
        out.append("- code_explore.json 的 files/call_chains 未提供任何文件\n\n")
    if missing:
        out.append("\n## 未找到/跳过的文件\n\n")
        for item in missing:
            out.append(f"- {item}\n")
    out.append(
        "\nANALYZED_FILES: "
        + (", ".join(analyzed) if analyzed else "(none)")
        + "\n"
    )
    return "".join(out)


def build_code_files(
    task: AnalysisTask,
    *,
    code_explore_path: Path | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """读取 code_explore.json 并写出 code_files.md；返回摘要。"""
    artifacts = task.output_dir / "artifacts"
    structured = code_explore_path or artifacts / "code_explore.json"
    output = output_path or artifacts / "code_files.md"
    try:
        data = json.loads(structured.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"无法读取 code_explore.json {structured}：{exc}") from exc
    if not isinstance(data, dict):
        raise TaskError(f"code_explore.json 顶层必须是对象：{structured}")
    text = render_code_files(task, data)
    _write_text(output, text)
    analyzed_line = [
        line for line in text.splitlines() if line.startswith("ANALYZED_FILES:")
    ]
    files: list[str] = []
    if analyzed_line:
        raw = analyzed_line[-1].split(":", 1)[1].strip()
        if raw and raw != "(none)":
            files = [item.strip() for item in raw.split(",") if item.strip()]
    return {
        "status": "ok" if files else "no_files",
        "source": str(structured),
        "output": str(output),
        "files": files,
    }
