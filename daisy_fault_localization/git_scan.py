"""固定 git 历史证据提取。

该脚本只读 daisy_root，并通过 subprocess 调用 git（不经过 agent 的 shell 工具）
生成受限的历史证据文件，避免 root/worker 自行拼接 git 命令导致范围漂移。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask, TaskError


ANALYZED_FILES_RE = re.compile(r"ANALYZED_FILES\s*[:=]\s*(.+)")
GIT_TIMEOUT = 20


def parse_analyzed_files(text: str) -> list[str] | None:
    """从 code_files.md 中提取最后一条 ANALYZED_FILES 记录。"""
    matches = ANALYZED_FILES_RE.findall(text)
    if not matches:
        return None
    raw = matches[-1].strip().strip("`").strip()
    raw = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", raw).strip()
    parts = re.split(r"[,\n，]", raw)
    files: list[str] = []
    for part in parts:
        item = part.strip().strip("`").strip().strip("\"'").strip()
        item = re.sub(r"^[-*]\s+", "", item).strip()
        item = item.rstrip("。；;")
        if item and item not in files:
            files.append(item)
    return files


def _run_git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            ["git", "-C", str(root), *args],
            returncode=124,
            stdout="",
            stderr=f"git 超时（>{GIT_TIMEOUT}s）",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            ["git", "-C", str(root), *args],
            returncode=127,
            stdout="",
            stderr=f"无法执行 git：{exc}",
        )


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _resolve_source_files(
    task: AnalysisTask,
    entries: list[str],
    *,
    max_files: int,
) -> tuple[list[tuple[str, Path]], list[str], list[str]]:
    selected: list[tuple[str, Path]] = []
    warnings: list[str] = []
    notes: list[str] = []
    for entry in entries:
        if len(selected) >= max_files:
            notes.append(f"达到 max_files={max_files}，忽略后续文件：{entry}")
            break
        raw_path = Path(entry)
        if raw_path.is_absolute():
            notes.append(f"跳过绝对路径：{entry}")
            continue
        if ".." in raw_path.parts:
            notes.append(f"跳过含 '..' 的路径：{entry}")
            continue
        resolved = (task.daisy_root / raw_path).resolve()
        if not resolved.is_relative_to(task.daisy_root):
            notes.append(f"跳过越出 daisy_root 的路径：{entry}")
            continue
        if not resolved.is_file():
            notes.append(f"文件不存在：{entry}")
            continue
        rel = resolved.relative_to(task.daisy_root).as_posix()
        selected.append((rel, resolved))
    return selected, notes, warnings


def scan_git_history(
    task: AnalysisTask,
    *,
    code_files_path: Path | None = None,
    output_path: Path | None = None,
    max_files: int = 5,
    max_commits: int = 5,
    max_diff_lines: int = 80,
    max_bytes: int = 65536,
) -> dict[str, Any]:
    """生成 git_history_raw.md；返回不含大段正文的摘要。"""
    if min(max_files, max_commits, max_diff_lines, max_bytes) <= 0:
        raise TaskError("git-scan 的 max_* 参数必须为正整数")
    code_files = code_files_path or task.output_dir / "artifacts" / "code_files.md"
    output = output_path or task.output_dir / "artifacts" / "git_history_raw.md"
    try:
        code_text = code_files.read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskError(f"无法读取代码文件产物 {code_files}：{exc}") from exc
    entries = parse_analyzed_files(code_text)
    if entries is None:
        raise TaskError(
            f"{code_files} 中缺少 `ANALYZED_FILES: 路径1, 路径2` 行，"
            "请先由 build_code_files 从 code_explore.json 生成 code_files.md"
        )
    selected, notes, warnings = _resolve_source_files(
        task, entries, max_files=max_files
    )

    lines: list[str] = []
    total = 0
    truncated = False
    budget = max(1024, max_bytes - 256)

    def add(text: str) -> bool:
        nonlocal total, truncated
        data = text.encode("utf-8")
        if total + len(data) > budget:
            truncated = True
            return False
        lines.append(text)
        total += len(data)
        return True

    add(f"# Git history raw evidence\n\n")
    add(f"- issue_id: {task.issue_id}\n")
    add(f"- daisy_root: {task.daisy_root}\n")
    add(f"- code_files: {code_files}\n")
    add(f"- 参数: max_files={max_files}, max_commits={max_commits}, "
        f"max_diff_lines={max_diff_lines}, max_bytes={max_bytes}\n")
    if notes:
        add("\n## 输入文件处理记录\n")
        for note in notes:
            add(f"- {note}\n")
    if not selected:
        warnings.append("没有可检查的有效源码文件")
        add("\n## 限制\n\n没有可检查的有效源码文件。\n")
        _write_text(output, "".join(lines))
        return {
            "status": "no_files",
            "output": str(output),
            "files": [],
            "warnings": warnings,
            "notes": notes,
            "truncated": truncated,
        }

    check = _run_git(task.daisy_root, ["rev-parse", "--is-inside-work-tree"])
    if check.returncode != 0 or check.stdout.strip() != "true":
        detail = (check.stderr or check.stdout).strip() or f"exit={check.returncode}"
        add("\n## 限制\n\n")
        add(f"daisy_root 不是可读取的 Git 工作区：{detail}\n")
        _write_text(output, "".join(lines))
        return {
            "status": "not_git",
            "output": str(output),
            "files": [rel for rel, _ in selected],
            "warnings": warnings + [f"daisy_root 不是可读取的 Git 工作区：{detail}"],
            "notes": notes,
            "truncated": truncated,
        }

    for rel, _resolved in selected:
        if truncated:
            break
        add(f"\n## 文件 `{rel}`\n")
        log_args = [
            "log",
            "--format=%H%x1f%ai%x1f%an%x1f%s",
            "-n",
            str(max_commits),
            "--all",
            "--",
            rel,
        ]
        result = _run_git(task.daisy_root, log_args)
        if result.returncode != 0:
            err = (result.stderr or result.stdout).strip()
            warnings.append(f"{rel}: git log 失败：{err}")
            add(f"\n> git log 失败：{err}\n")
            continue
        commits: list[tuple[str, str, str, str]] = []
        for line in result.stdout.splitlines():
            fields = line.split("\x1f", 3)
            if len(fields) == 4 and fields[0].strip():
                commits.append(tuple(field.strip() for field in fields))  # type: ignore[arg-type]
        if not commits:
            add("\n最近没有可用的提交记录。\n")
            continue
        add("\n### 最近提交\n\n")
        add("| 提交 | 日期 | 作者 | 说明 |\n|---|---|---|---|\n")
        for commit, date, author, subject in commits:
            add(f"| `{commit}` | {_cell(date)} | {_cell(author)} | {_cell(subject)} |\n")
        for commit, date, author, subject in commits:
            if truncated:
                break
            add(f"\n### 提交 `{commit}`\n\n")
            add(f"- 日期：{date}\n- 作者：{author}\n- 说明：{subject}\n\n")
            numstat = _run_git(
                task.daisy_root,
                ["show", "--format=", "--numstat", "--no-color", commit, "--", rel],
            )
            add("#### 变更统计（numstat）\n\n")
            if numstat.returncode == 0 and numstat.stdout.strip():
                add("```text\n" + numstat.stdout.rstrip() + "\n```\n")
            else:
                err = (numstat.stderr or numstat.stdout).strip()
                add("（无 numstat 输出" + (f"：{err}" if err else "") + "）\n")
            diff = _run_git(
                task.daisy_root,
                [
                    "show",
                    "--format=",
                    "--unified=1",
                    "--no-ext-diff",
                    "--no-color",
                    commit,
                    "--",
                    rel,
                ],
            )
            add("#### 实际 diff（unified=1）\n\n")
            if diff.returncode != 0:
                err = (diff.stderr or diff.stdout).strip()
                warnings.append(f"{rel}@{commit[:12]}: git show 失败：{err}")
                add(f"> git show 失败：{err}\n\n")
                continue
            diff_lines = diff.stdout.splitlines()
            if len(diff_lines) > max_diff_lines:
                add("````diff\n" + "\n".join(diff_lines[:max_diff_lines]) + "\n````\n")
                add(f"\n> diff 已截断：显示前 {max_diff_lines} 行，共 {len(diff_lines)} 行。\n\n")
            elif diff_lines:
                add("````diff\n" + "\n".join(diff_lines) + "\n````\n\n")
            else:
                add("（git show 未产生 diff）\n\n")

    if truncated:
        warnings.append(f"证据达到 max_bytes={max_bytes} 上限，已截断")
        add(
            f"\n## 输出限制\n\n证据文件达到 max_bytes={max_bytes} 上限，"
            "后续文件或 diff 已截断。\n"
        )
    _write_text(output, "".join(lines))
    return {
        "status": "truncated" if truncated else "ok",
        "output": str(output),
        "files": [rel for rel, _ in selected],
        "warnings": warnings,
        "notes": notes,
        "truncated": truncated,
    }
