"""影响面分析：变更类型、符号引用、测试策略与 Shell 动态调用线索。

本模块只做确定性的证据收集，不替代 CodeGraph / Shell 语义分析：

- Python：对比基线与当前函数/类名，查找被移除符号的残留引用；
- Shell：执行语法检查并扫描本次新增/修改行的动态调用线索，供 agent 自行修复或记录；
- 测试策略：Python 业务代码要求测试变更，Shell/打包/配置按类型降级。
"""
from __future__ import annotations

import ast
import dataclasses
import datetime
import re
import subprocess
from pathlib import Path
from typing import Iterable

from . import static_check

IMPACT_VERSION = 1
SHELL_EXTS = {".sh", ".bash", ".zsh", ".ksh"}
PACKAGING_NAMES = {
    "Makefile",
    "GNUmakefile",
    "Dockerfile",
    "Containerfile",
    "Rakefile",
}
CONFIG_EXTS = {
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
}
DOC_EXTS = {".md", ".rst", ".txt"}
_REPORT_FILES = {"impact.json", "impact.md"}
_SHELL_DYNAMIC_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:eval|source|\.)\s+"
    r"|\b(?:bash|sh)\s+-c\b"
    r"|\bxargs\s+(?:sh|bash)\b"
    r"|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?\s*\("
)


class ImpactError(RuntimeError):
    """影响面分析无法执行。"""


@dataclasses.dataclass(frozen=True)
class ImpactOptions:
    """影响面分析模式与显式符号映射。"""

    mode: str = "review"
    test_waiver: str = ""
    symbols: tuple[tuple[str, str], ...] = ()


def _git(repo: Path, *args: str, timeout: int = 60) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise ImpactError(
            f"git {' '.join(args)} 失败: {proc.stderr.strip()[:300]}"
        )
    return proc.stdout


def _resolve_repo(repo: str | Path) -> Path:
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        raise ImpactError(f"代码库目录不存在: {path}")
    if _git(path, "rev-parse", "--is-inside-work-tree").strip() != "true":
        raise ImpactError(f"不是 git 工作区: {path}")
    return path


def _resolve_base(repo: Path, base: str | None) -> str | None:
    if base:
        try:
            return _git(
                repo, "rev-parse", "--verify", f"{base}^{{commit}}"
            ).strip()
        except ImpactError as exc:
            raise ImpactError(f"无法解析基线 {base}: {exc}") from exc
    for candidate in ("HEAD~1", "HEAD"):
        try:
            return _git(
                repo, "rev-parse", "--verify", f"{candidate}^{{commit}}"
            ).strip()
        except ImpactError:
            continue
    return None


def _git_show(repo: Path, base: str | None, rel: str) -> str | None:
    if not base:
        return None
    proc = subprocess.run(
        ["git", "show", f"{base}:{rel}"],
        cwd=repo,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _current_text(repo: Path, rel: str) -> str | None:
    path = repo / rel
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in {"test", "tests"} for part in parts[:-1]):
        return True
    name = parts[-1]
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.sh"))
        or name == "conftest.py"
    )


def _shebang_is_shell(repo: Path, rel: str) -> bool:
    text = _current_text(repo, rel)
    if not text:
        return False
    first = text.splitlines()[0].lower() if text.splitlines() else ""
    return first.startswith("#!") and (
        "sh" in first or "bash" in first or "zsh" in first
    )


def _kind_for(rel: str, repo: Path) -> str:
    path = Path(rel)
    name = path.name
    ext = path.suffix.lower()
    if ext == ".py":
        return "python_test" if _is_test_path(rel) else "python_business"
    if ext in SHELL_EXTS or (not ext and _shebang_is_shell(repo, rel)):
        return "shell"
    if (
        name in PACKAGING_NAMES
        or name.endswith(".spec")
        or rel.startswith(".github/workflows/")
        or rel.startswith(".gitlab/")
    ):
        return "packaging"
    if ext in CONFIG_EXTS:
        return "config"
    if ext in DOC_EXTS:
        return "docs"
    return "other"


def _test_policy(
    kind: str,
    has_test_change: bool,
    test_waiver: str,
    *,
    shell_ok: bool = False,
) -> dict[str, object]:
    policies = {
        "python_business": ("unit_or_functional_test", "functional_test"),
        "python_test": ("none", "none"),
        "shell": ("syntax_or_dry_run", "shellcheck_if_available"),
        "packaging": ("config_or_build_check", "dry_run_if_available"),
        "config": ("config_syntax_check", "validate_config"),
        "docs": ("none", "none"),
        "other": ("inspect_change", "inspect_change"),
    }
    required, recommended = policies.get(
        kind, ("inspect_change", "inspect_change")
    )
    if kind == "python_business":
        satisfied = has_test_change or bool(test_waiver.strip())
        waived = bool(test_waiver.strip()) and not has_test_change
        return {
            "required": required,
            "recommended": recommended,
            "satisfied": satisfied,
            "waived": waived,
        }
    if kind == "shell":
        return {
            "required": required,
            "recommended": recommended,
            "satisfied": shell_ok,
            "waived": False,
        }
    return {
        "required": required,
        "recommended": recommended,
        "satisfied": kind != "other",
        "waived": False,
    }


def _changed_paths(repo: Path, base: str | None) -> list[str]:
    paths: set[str] = set()
    if base:
        diff = _git(
            repo,
            "diff",
            "--name-only",
            "--diff-filter=ACMRD",
            base,
            "--",
        )
        paths.update(line.strip() for line in diff.splitlines() if line.strip())
    untracked = _git(
        repo,
        "ls-files",
        "--others",
        "--exclude-standard",
        "--",
    )
    paths.update(line.strip() for line in untracked.splitlines() if line.strip())
    return sorted(path for path in paths if path not in _REPORT_FILES)


def _shell_interpreter(repo: Path, rel: str) -> str:
    """根据 shebang 选择语法检查解释器，默认使用 bash。"""
    text = _current_text(repo, rel) or ""
    first = text.splitlines()[0].strip() if text else ""
    interpreter = "bash"
    if first.startswith("#!"):
        parts = first[2:].strip().split()
        if parts:
            if Path(parts[0]).name == "env":
                candidates = [part for part in parts[1:] if not part.startswith("-")]
                if candidates:
                    interpreter = Path(candidates[0]).name
            else:
                interpreter = Path(parts[0]).name
    if interpreter not in {"bash", "sh", "zsh", "ksh"}:
        interpreter = "bash"
    return interpreter


def run_shell_syntax_check(
    repo: str | Path,
    paths: Iterable[str],
) -> dict[str, object]:
    """对变更 Shell 文件执行语法检查；删除/不存在的文件跳过。"""
    repo_path = _resolve_repo(repo)
    checked: list[dict[str, object]] = []
    ok = True
    for rel in sorted(set(paths)):
        path = repo_path / rel
        record: dict[str, object] = {"path": rel}
        if not path.is_file():
            record.update({"ok": True, "skipped": "deleted_or_missing"})
            checked.append(record)
            continue
        interpreter = _shell_interpreter(repo_path, rel)
        command = [interpreter, "-n", str(path)]
        record.update({"interpreter": interpreter, "command": " ".join(command)})
        try:
            proc = subprocess.run(
                command,
                cwd=repo_path,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok = False
            record.update({
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
            checked.append(record)
            continue
        record["exit_code"] = proc.returncode
        record["ok"] = proc.returncode == 0
        if proc.returncode != 0:
            ok = False
            record["stderr"] = proc.stderr[-1000:]
        checked.append(record)
    return {"ok": ok, "files": checked}


def _python_names(source: str | None) -> set[str]:
    if not source:
        return set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            names.add(node.name)
    return names


def _category(rel: str, repo: Path) -> str:
    if _is_test_path(rel):
        return "tests"
    kind = _kind_for(rel, repo)
    if kind == "docs":
        return "docs"
    if kind in {"python_business", "shell", "packaging", "config"}:
        return "code"
    return "other"


def _hit(rel: str, line: int, text: str, repo: Path) -> dict[str, object]:
    return {
        "path": rel,
        "line": line,
        "text": text.strip()[:240],
        "category": _category(rel, repo),
    }


def _search_symbol(repo: Path, symbol: str) -> list[dict[str, object]]:
    hits: list[dict[str, object]] = []
    proc = subprocess.run(
        [
            "git",
            "grep",
            "-n",
            "-w",
            "-F",
            "-I",
            "--color=never",
            "-e",
            symbol,
            "--",
            ".",
        ],
        cwd=repo,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise ImpactError(
            f"git grep 失败: {proc.stderr.strip()[:300]}"
        )
    if proc.returncode == 0:
        for raw in proc.stdout.splitlines():
            pieces = raw.split(":", 2)
            if len(pieces) != 3:
                continue
            rel, line_text, text = pieces
            if rel in _REPORT_FILES:
                continue
            try:
                line_no = int(line_text)
            except ValueError:
                continue
            hits.append(_hit(rel, line_no, text, repo))

    pattern = re.compile(rf"\b{re.escape(symbol)}\b")
    untracked = _git(
        repo,
        "ls-files",
        "--others",
        "--exclude-standard",
        "--",
    )
    for rel in (line.strip() for line in untracked.splitlines()):
        if not rel or rel in _REPORT_FILES:
            continue
        text = _current_text(repo, rel)
        if text is None:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                hits.append(_hit(rel, line_no, line, repo))
    unique: dict[tuple[str, int, str], dict[str, object]] = {}
    for item in hits:
        key = (str(item["path"]), int(item["line"]), str(item["text"]))
        unique.setdefault(key, item)
    return sorted(
        unique.values(),
        key=lambda item: (str(item["path"]), int(item["line"])),
    )


def _symbol_entry(
    repo: Path,
    mode: str,
    name: str,
    *,
    source: str | None = None,
    new_name: str | None = None,
    kind: str = "removed_or_renamed",
) -> tuple[dict[str, object], list[dict[str, object]]]:
    hits = _search_symbol(repo, name)
    hard_hits = [item for item in hits if item["category"] != "docs"]
    blocking = mode == "review" and bool(hard_hits)
    entry: dict[str, object] = {
        "name": name,
        "new_name": new_name,
        "kind": kind,
        "source": source,
        "references": hits,
        "remaining_references": len(hits),
        "blocking_references": len(hard_hits),
        "blocking": blocking,
    }
    issues: list[dict[str, object]] = []
    if blocking:
        issues.append(
            {
                "code": "SYM001",
                "severity": "blocking",
                "message": (
                    f"旧符号 {name} 仍有 {len(hard_hits)} 处代码/测试/配置引用"
                ),
                "paths": sorted(
                    {str(item["path"]) for item in hard_hits}
                ),
            }
        )
    elif mode == "review" and hits and not hard_hits:
        issues.append(
            {
                "code": "SYM002",
                "severity": "warning",
                "message": f"旧符号 {name} 仅剩文档引用，请确认是否需要同步文档",
                "paths": sorted({str(item["path"]) for item in hits}),
            }
        )
    return entry, issues


def _symbol_entries(
    repo: Path,
    base: str | None,
    paths: Iterable[str],
    mode: str,
    explicit: Iterable[tuple[str, str]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    entries: dict[str, dict[str, object]] = {}
    issues: list[dict[str, object]] = []
    for rel in paths:
        if not rel.endswith(".py"):
            continue
        base_names = _python_names(_git_show(repo, base, rel))
        current_names = _python_names(_current_text(repo, rel))
        for name in sorted(base_names - current_names):
            if name in entries:
                continue
            entry, found = _symbol_entry(
                repo, mode, name, source=rel, kind="removed_or_renamed"
            )
            entries[name] = entry
            issues.extend(found)
    for old, new in explicit:
        old = old.strip()
        new = new.strip()
        if not old:
            continue
        if old in entries:
            entries[old]["new_name"] = new or entries[old].get("new_name")
            continue
        entry, found = _symbol_entry(
            repo,
            mode,
            old,
            new_name=new or None,
            kind="renamed" if new else "removed_or_renamed",
        )
        entries[old] = entry
        issues.extend(found)
    return sorted(entries.values(), key=lambda item: str(item["name"])), issues


def _shell_dynamic_hints(
    repo: Path,
    ranges: dict[str, list[tuple[int, int]]],
) -> list[dict[str, object]]:
    hints: list[dict[str, object]] = []
    for rel, changed in ranges.items():
        text = _current_text(repo, rel)
        if text is None:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            if not any(start <= line_no <= end for start, end in changed):
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if _SHELL_DYNAMIC_RE.search(line):
                hints.append(
                    {"path": rel, "line": line_no, "text": stripped[:200]}
                )
    return hints


def _shell_changed_ranges(
    repo: Path,
    base: str | None,
    paths: Iterable[str],
) -> dict[str, list[tuple[int, int]]]:
    """返回 Shell 变更文件的新增行范围；未跟踪文件按全文范围处理。"""
    shell_paths = {
        rel for rel in paths if _kind_for(rel, repo) == "shell"
    }
    result: dict[str, list[tuple[int, int]]] = {}
    if base:
        all_ranges = static_check.changed_ranges(
            repo, base, pathspecs=None
        )
        result = {
            rel: list(ranges)
            for rel, ranges in all_ranges.items()
            if rel in shell_paths
        }
    untracked = _git(
        repo, "ls-files", "--others", "--exclude-standard", "--"
    ).splitlines()
    for rel in untracked:
        if rel not in shell_paths or rel in result:
            continue
        text = _current_text(repo, rel)
        if text is None:
            continue
        result[rel] = [(1, max(1, len(text.splitlines())))]
    return result


def run_impact(
    repo: str | Path,
    base: str | None = None,
    *,
    options: ImpactOptions | None = None,
    symbols: Iterable[tuple[str, str]] | None = None,
    test_waiver: str | None = None,
) -> dict[str, object]:
    """分析当前工作区相对基线的变更影响面。"""
    opts = options or ImpactOptions()
    if opts.mode not in {"plan", "review"}:
        raise ValueError(f"未知 impact mode: {opts.mode}")
    repo_path = _resolve_repo(repo)
    base_commit = _resolve_base(repo_path, base)
    paths = _changed_paths(repo_path, base_commit)
    explicit = list(symbols if symbols is not None else opts.symbols)
    waiver = test_waiver if test_waiver is not None else opts.test_waiver
    has_test_change = any(_is_test_path(rel) for rel in paths)
    shell_paths = [
        rel for rel in paths if _kind_for(rel, repo_path) == "shell"
    ]
    shell_check = (
        run_shell_syntax_check(repo_path, shell_paths) if shell_paths else None
    )
    shell_ok = bool(shell_check.get("ok")) if shell_check is not None else True
    files: list[dict[str, object]] = []
    issues: list[dict[str, object]] = []
    for rel in paths:
        kind = _kind_for(rel, repo_path)
        files.append(
            {
                "path": rel,
                "kind": kind,
                "test_policy": _test_policy(
                    kind, has_test_change, waiver, shell_ok=shell_ok
                ),
            }
        )
    python_business = [
        item["path"] for item in files if item["kind"] == "python_business"
    ]
    if python_business and not has_test_change:
        if waiver.strip():
            issues.append(
                {
                    "code": "TEST001",
                    "severity": "warning",
                    "message": (
                        "Python 业务代码变更未包含测试变更；已记录自检说明，"
                        "请写入 known_issues.md 或补充测试"
                    ),
                    "paths": python_business,
                }
            )
        else:
            issues.append(
                {
                    "code": "TEST001",
                    "severity": "blocking" if opts.mode == "review" else "warning",
                    "message": (
                        "Python 业务代码变更必须包含测试变更（优先 FT）；"
                        "无法补充时请提供测试豁免说明"
                    ),
                    "paths": python_business,
                }
            )
    symbol_entries, symbol_issues = _symbol_entries(
        repo_path, base_commit, paths, opts.mode, explicit
    )
    issues.extend(symbol_issues)
    dynamic_hints = _shell_dynamic_hints(
        repo_path,
        _shell_changed_ranges(repo_path, base_commit, paths),
    )
    if dynamic_hints:
        issues.append(
            {
                "code": "SHELL002",
                "severity": "warning",
                "message": (
                    "Shell 变更新增行中存在 source/eval/bash -c/xargs 等动态调用线索；"
                    "请优先自行确认/消除，无法确认时写入 known_issues.md"
                ),
                "paths": sorted({str(item["path"]) for item in dynamic_hints}),
            }
        )
    if shell_check is not None and not shell_check.get("ok"):
        failed_paths = [
            str(item["path"])
            for item in shell_check.get("files") or []
            if not item.get("ok")
        ]
        issues.append(
            {
                "code": "SHELL001",
                "severity": "blocking" if opts.mode == "review" else "warning",
                "message": (
                    "Shell 变更未通过语法检查（bash -n/sh -n 等）；"
                    "请修复语法错误后重新运行影响面 review"
                ),
                "paths": failed_paths,
            }
        )
    blocking = [item for item in issues if item.get("severity") == "blocking"]
    ok = not blocking
    return {
        "version": IMPACT_VERSION,
        "generated_at": datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat(timespec="seconds"),
        "mode": opts.mode,
        "repo": str(repo_path),
        "base": base_commit,
        "patch_hash": static_check.patch_hash(repo_path, base_commit),
        "ok": ok,
        "changed_files": files,
        "symbols": symbol_entries,
        "shell_dynamic_hints": dynamic_hints,
        "shell_check": shell_check,
        "test_waiver": waiver.strip() or None,
        "issues": issues,
        "warnings": [item for item in issues if item.get("severity") == "warning"],
        "summary": {
            "changed_files": len(files),
            "symbols": len(symbol_entries),
            "blocking": len(blocking),
            "warnings": len(
                [item for item in issues if item.get("severity") == "warning"]
            ),
        },
        "checks": [
            "changed_files",
            "symbol_references",
            "test_policy",
            "shell_syntax",
            "shell_dynamic_hints",
        ],
    }


def render_markdown(result: dict[str, object]) -> str:
    """把影响面结果转成给人和 agent 看的 impact.md。"""
    lines = [
        "# 影响面分析",
        "",
        f"- 模式：{result.get('mode')}",
        f"- 基线：{result.get('base')}",
        f"- patch_hash：{result.get('patch_hash')}",
        f"- 结论：{'通过' if result.get('ok') else '需要修复'}",
        "",
        "## 变更文件",
        "",
    ]
    files = result.get("changed_files") or []
    if not files:
        lines.append("- （无变更文件）")
    for item in files:
        policy = item.get("test_policy") or {}
        lines.append(
            f"- `{item.get('path')}`：{item.get('kind')}；"
            f"测试要求={policy.get('required')}；"
            f"已满足={policy.get('satisfied')}"
        )
    lines.extend(["", "## 符号影响", ""])
    symbols = result.get("symbols") or []
    if not symbols:
        lines.append("- （未发现被移除/显式映射的符号）")
    for item in symbols:
        lines.append(
            f"- `{item.get('name')}` → `{item.get('new_name') or '（无）'}`："
            f"剩余引用 {item.get('remaining_references')}，"
            f"阻断引用 {item.get('blocking_references')}"
        )
        for hit in item.get("references") or []:
            lines.append(
                f"  - `{hit.get('path')}:{hit.get('line')}` "
                f"[{hit.get('category')}] {hit.get('text')}"
            )
    lines.extend(["", "## 问题与风险", ""])
    issues = result.get("issues") or []
    if not issues:
        lines.append("- （无）")
    for item in issues:
        lines.append(
            f"- [{item.get('severity')}] {item.get('code')}: "
            f"{item.get('message')}"
        )
    lines.extend(["", "## Shell 动态调用线索", ""])
    hints = result.get("shell_dynamic_hints") or []
    if not hints:
        lines.append("- （无）")
    for item in hints:
        lines.append(
            f"- `{item.get('path')}:{item.get('line')}` {item.get('text')}"
        )
    return "\n".join(lines) + "\n"
