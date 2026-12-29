"""增量静态检查：diff 范围 + AST 规则 + flake8 + mypy。

检查只看本次变更涉及的文件/函数，基线已有问题通过基线输出做多重集相减，
不要求修改与本次修复无关的历史代码。
"""
from __future__ import annotations

import ast
import collections
import dataclasses
import datetime
import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKER_VERSION = 1
MAX_ARGS = 5
MAX_LINE_LENGTH = 88

_MYPY_RE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+)(?::(?P<col>\d+))?: "
    r"(?P<level>error|warning|note): (?P<message>.*)$"
)
_FLAKE8_RE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+):(?P<col>\d+): "
    r"(?P<code>[A-Z]+\d+) (?P<message>.*)$"
)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")
_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(?P<path>.+?)(?:\t.*)?$")


class StaticCheckError(RuntimeError):
    """静态检查无法执行（如 git 基线非法、工具异常）。"""


@dataclasses.dataclass(frozen=True)
class CheckOptions:
    """检查开关与阈值。"""

    use_mypy: bool = True
    use_flake8: bool = True
    baseline: bool = True
    include_tests: bool = False
    max_args: int = MAX_ARGS
    max_line_length: int = MAX_LINE_LENGTH
    timeout: int = 300


@dataclasses.dataclass
class StaticIssue:
    """单条静态检查问题。"""

    source: str
    path: str
    line: int
    code: str
    message: str

    def as_dict(self) -> dict[str, object]:
        """转为可 JSON 序列化的结构。"""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class FunctionScope:
    """函数在源文件中的行范围。"""

    name: str
    start: int
    end: int
    node: ast.FunctionDef | ast.AsyncFunctionDef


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
        raise StaticCheckError(
            f"git {' '.join(args)} 失败: {proc.stderr.strip()[:300]}"
        )
    return proc.stdout


def _resolve_repo(repo: str | Path) -> Path:
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        raise StaticCheckError(f"代码库目录不存在: {path}")
    try:
        inside = _git(path, "rev-parse", "--is-inside-work-tree").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise StaticCheckError(f"不是 git 代码库: {path}: {exc}") from exc
    if inside != "true":
        raise StaticCheckError(f"不是 git 工作区: {path}")
    return path


def _resolve_base(repo: Path, base: str | None) -> str | None:
    if base:
        try:
            return _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
        except StaticCheckError as exc:
            raise StaticCheckError(f"无法解析基线 {base}: {exc}") from exc
    for candidate in ("HEAD~1", "HEAD"):
        try:
            return _git(
                repo, "rev-parse", "--verify", f"{candidate}^{{commit}}"
            ).strip()
        except StaticCheckError:
            continue
    return None


def _norm_path(path: str, repo: Path) -> str:
    raw = path.replace("\\", "/")
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            raw = str(candidate.resolve().relative_to(repo))
        except (OSError, ValueError):
            raw = str(candidate)
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _is_test_path(rel_path: str) -> bool:
    """默认排除测试代码，避免历史测试风格造成修复噪音。"""
    parts = Path(rel_path).parts
    if any(part in {"test", "tests"} for part in parts[:-1]):
        return True
    name = parts[-1]
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted((max(1, s), max(s, e)) for s, e in ranges)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _parse_diff(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """解析统一 diff 的新文件行号范围。"""
    result: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        file_match = _FILE_RE.match(line)
        if file_match:
            current = file_match.group("path")
            if current == "/dev/null":
                current = None
            else:
                result.setdefault(current, [])
            continue
        if current is None:
            continue
        hunk = _HUNK_RE.match(line)
        if not hunk:
            continue
        start = int(hunk.group("start"))
        count = int(hunk.group("count") or 1)
        if count > 0:
            result[current].append((start, start + count - 1))
    return {path: _merge_ranges(items) for path, items in result.items() if items}


def changed_ranges(
    repo: str | Path,
    base: str | None = None,
    *,
    pathspecs: tuple[str, ...] | None = ("*.py",),
) -> dict[str, list[tuple[int, int]]]:
    """返回本次变更文件的新增行范围（含未跟踪文件）。

    ``pathspecs`` 缺省只返回 Python 文件；传 ``None`` 返回全部变更文件，
    供 Shell 影响面检查按新增行过滤旧代码。
    """
    repo_path = _resolve_repo(repo)
    base_commit = _resolve_base(repo_path, base)
    if base_commit:
        diff_args = [
            "diff",
            "-U0",
            "--no-color",
            "--no-ext-diff",
            "--diff-filter=AMR",
            base_commit,
            "--",
        ]
        if pathspecs is not None:
            diff_args.extend(pathspecs)
        diff = _git(repo_path, *diff_args)
    else:
        diff = ""
    result = dict(_parse_diff(diff))
    untracked_args = [
        "ls-files",
        "--others",
        "--exclude-standard",
        "--",
    ]
    if pathspecs is not None:
        untracked_args.extend(pathspecs)
    untracked = _git(repo_path, *untracked_args).splitlines()
    for rel in untracked:
        path = repo_path / rel
        if not path.is_file():
            continue
        try:
            line_count = len(path.read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            line_count = 1
        result[rel] = _merge_ranges(result.get(rel, []) + [(1, max(1, line_count))])
    return dict(sorted(result.items()))


def patch_hash(repo: str | Path, base: str | None = None) -> str:
    """计算当前工作区相对基线的补丁摘要，用于判断检查结果是否过期。"""
    repo_path = _resolve_repo(repo)
    base_commit = _resolve_base(repo_path, base)
    parts: list[bytes] = []
    if base_commit:
        parts.append(
            _git(
                repo_path,
                "diff",
                "--binary",
                "--no-ext-diff",
                base_commit,
                "--",
            ).encode("utf-8", errors="replace")
        )
    untracked = _git(
        repo_path,
        "ls-files",
        "--others",
        "--exclude-standard",
    ).splitlines()
    for rel in sorted(untracked):
        path = repo_path / rel
        if path.is_file():
            parts.append(b"?? " + rel.encode("utf-8") + b"\0")
            parts.append(path.read_bytes())
    return hashlib.sha256(b"\n".join(parts)).hexdigest()


def _function_scopes(
    tree: ast.AST,
) -> list[FunctionScope]:
    scopes: list[FunctionScope] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decorators = [item.lineno for item in node.decorator_list]
            start = min([node.lineno, *decorators])
            end = getattr(node, "end_lineno", None) or node.lineno
            scopes.append(FunctionScope(node.name, start, end, node))
    return sorted(scopes, key=lambda item: (item.start, -item.end))


def _intersects(ranges: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(left <= end and right >= start for left, right in ranges)


def expand_ranges(
    ranges: list[tuple[int, int]],
    scopes: list[FunctionScope],
) -> list[tuple[int, int]]:
    """把命中的函数整体纳入检查范围，避免只看被改动的一行。"""
    expanded = list(ranges)
    for scope in scopes:
        if _intersects(ranges, scope.start, scope.end):
            expanded.append((scope.start, scope.end))
    return _merge_ranges(expanded)


def _arg_nodes(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.arg]:
    args = node.args
    nodes = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
    if args.vararg:
        nodes.append(args.vararg)
    if args.kwarg:
        nodes.append(args.kwarg)
    return nodes


def _check_scope(
    scope: FunctionScope,
    rel_path: str,
    max_args: int,
) -> list[StaticIssue]:
    node = scope.node
    issues: list[StaticIssue] = []
    nodes = _arg_nodes(node)
    if len(nodes) > max_args:
        issues.append(
            StaticIssue(
                "ast",
                rel_path,
                node.lineno,
                "ARG001",
                f"函数 {node.name} 参数数量 {len(nodes)} 超过 {max_args}",
            )
        )
    for index, arg in enumerate(nodes):
        if index == 0 and arg.arg in ("self", "cls"):
            continue
        if arg.annotation is None:
            issues.append(
                StaticIssue(
                    "ast",
                    rel_path,
                    getattr(arg, "lineno", node.lineno),
                    "ANN001",
                    f"函数 {node.name} 参数 {arg.arg} 缺少类型注解",
                )
            )
    if node.returns is None:
        issues.append(
            StaticIssue(
                "ast",
                rel_path,
                node.lineno,
                "ANN201",
                f"函数 {node.name} 缺少返回类型注解",
            )
        )
    return issues


def _python_issues(
    repo: Path,
    rel_path: str,
    ranges: list[tuple[int, int]],
    options: CheckOptions,
) -> tuple[list[StaticIssue], list[tuple[int, int]]]:
    path = repo / rel_path
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return (
            [
                StaticIssue(
                    "ast",
                    rel_path,
                    1,
                    "PARSE001",
                    f"读取源码失败: {exc}",
                )
            ],
            ranges,
        )
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return (
            [
                StaticIssue(
                    "ast",
                    rel_path,
                    exc.lineno or 1,
                    "SYN001",
                    f"语法错误: {exc.msg}",
                )
            ],
            ranges,
        )
    scopes = _function_scopes(tree)
    expanded = expand_ranges(ranges, scopes)
    issues: list[StaticIssue] = []
    for scope in scopes:
        if _intersects(expanded, scope.start, scope.end):
            issues.extend(_check_scope(scope, rel_path, options.max_args))
    return issues, expanded


def _exec_tool(
    cmd: list[str],
    repo: Path,
    *,
    input_text: str | None = None,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=repo,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise StaticCheckError(f"工具不存在: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise StaticCheckError(f"工具执行超时: {' '.join(cmd)}") from exc


def _tool_cmd(executable: str, module: str) -> list[str]:
    found = shutil.which(executable)
    if found:
        return [found]
    if importlib.util.find_spec(module) is None:
        raise StaticCheckError(
            f"工具不存在: {executable}（未安装，且当前解释器无法导入 {module}）"
        )
    return [sys.executable, "-m", module]


def _parse_flake8(output: str, repo: Path) -> list[StaticIssue]:
    issues: list[StaticIssue] = []
    for raw in output.splitlines():
        match = _FLAKE8_RE.match(raw)
        if not match:
            continue
        issues.append(
            StaticIssue(
                "flake8",
                _norm_path(match.group("path"), repo),
                int(match.group("line")),
                match.group("code"),
                match.group("message").strip(),
            )
        )
    return issues


def _filter_ranges(
    issues: list[StaticIssue],
    expanded: dict[str, list[tuple[int, int]]],
) -> list[StaticIssue]:
    result: list[StaticIssue] = []
    for issue in issues:
        ranges = expanded.get(issue.path)
        if ranges and _intersects(ranges, issue.line, issue.line):
            result.append(issue)
    return result


def _run_flake8(
    repo: Path,
    files: list[str],
    expanded: dict[str, list[tuple[int, int]]],
    options: CheckOptions,
) -> list[StaticIssue]:
    cmd = _tool_cmd("flake8", "flake8") + [
        "--max-line-length",
        str(options.max_line_length),
        "--format",
        "%(path)s:%(row)d:%(col)d: %(code)s %(text)s",
        *files,
    ]
    proc = _exec_tool(cmd, repo, timeout=options.timeout)
    if proc.returncode not in (0, 1):
        raise StaticCheckError(f"flake8 执行失败: {proc.stderr.strip()[:300]}")
    return _filter_ranges(_parse_flake8(proc.stdout + proc.stderr, repo), expanded)


def _git_show(repo: Path, base: str, rel_path: str) -> str | None:
    try:
        return _git(repo, "show", f"{base}:{rel_path}")
    except StaticCheckError:
        return None


def _flake8_baseline(
    repo: Path,
    files: list[str],
    base: str,
    options: CheckOptions,
) -> collections.Counter[tuple[str, str, str]]:
    counter: collections.Counter[tuple[str, str, str]] = collections.Counter()
    command_prefix = _tool_cmd("flake8", "flake8") + [
        "--stdin-display-name",
        "",
        "--max-line-length",
        str(options.max_line_length),
        "--format",
        "%(path)s:%(row)d:%(col)d: %(code)s %(text)s",
        "-",
    ]
    for rel in files:
        content = _git_show(repo, base, rel)
        if content is None:
            continue
        command = list(command_prefix)
        command[command.index("--stdin-display-name") + 1] = rel
        proc = _exec_tool(
            command,
            repo,
            input_text=content,
            timeout=options.timeout,
        )
        if proc.returncode not in (0, 1):
            raise StaticCheckError(f"flake8 基线执行失败: {proc.stderr.strip()[:300]}")
        for issue in _parse_flake8(proc.stdout + proc.stderr, repo):
            counter[(issue.path, issue.code, issue.message)] += 1
    return counter


def _parse_mypy(output: str, repo: Path) -> list[StaticIssue]:
    issues: list[StaticIssue] = []
    for raw in output.splitlines():
        match = _MYPY_RE.match(raw)
        if not match or match.group("level") == "note":
            continue
        message = match.group("message").strip()
        code = match.group("level")
        if message.endswith("]") and " [" in message:
            message, code = message.rsplit(" [", 1)
            code = code[:-1].strip() or code
        issues.append(
            StaticIssue(
                "mypy",
                _norm_path(match.group("path"), repo),
                int(match.group("line")),
                code,
                message.strip(),
            )
        )
    return issues


def _mypy_config(repo: Path) -> Path | None:
    """优先使用仓库根目录的 mypy.cfg。"""
    candidates = [repo]
    try:
        top = _git(repo, "rev-parse", "--show-toplevel").strip()
        if top and Path(top) != repo:
            candidates.append(Path(top))
    except StaticCheckError:
        pass
    for directory in candidates:
        config = directory / "mypy.cfg"
        if config.is_file():
            return config
    return None


def _mypy_command(
    repo: Path,
    files: list[str],
    shadow: dict[str, str] | None = None,
) -> list[str]:
    cmd = _tool_cmd("mypy", "mypy") + [
        "--no-pretty",
        "--show-error-codes",
        "--no-error-summary",
        "--namespace-packages",
        "--explicit-package-bases",
    ]
    config = _mypy_config(repo)
    if config is not None:
        cmd.extend(["--config-file", str(config)])
    if shadow:
        for rel, shadow_path in shadow.items():
            cmd.extend(["--shadow-file", rel, shadow_path])
    return cmd + files


def _run_mypy(
    repo: Path,
    files: list[str],
    expanded: dict[str, list[tuple[int, int]]],
    base: str | None,
    options: CheckOptions,
) -> tuple[list[StaticIssue], list[StaticIssue]]:
    proc = _exec_tool(_mypy_command(repo, files), repo, timeout=options.timeout)
    if proc.returncode not in (0, 1):
        raise StaticCheckError(f"mypy 执行失败: {proc.stderr.strip()[:300]}")
    current = _filter_ranges(
        _parse_mypy(proc.stdout + proc.stderr, repo),
        expanded,
    )
    if not options.baseline or not base:
        return current, []
    with tempfile.TemporaryDirectory(prefix="fault-fix-mypy-") as tmp:
        shadow: dict[str, str] = {}
        for rel in files:
            content = _git_show(repo, base, rel)
            if content is None:
                continue
            shadow_path = Path(tmp) / rel
            shadow_path.parent.mkdir(parents=True, exist_ok=True)
            shadow_path.write_text(content, encoding="utf-8")
            shadow[rel] = str(shadow_path)
        if not shadow:
            return current, []
        baseline_proc = _exec_tool(
            _mypy_command(repo, files, shadow),
            repo,
            timeout=options.timeout,
        )
    if baseline_proc.returncode not in (0, 1):
        raise StaticCheckError(
            f"mypy 基线执行失败: {baseline_proc.stderr.strip()[:300]}"
        )
    counter: collections.Counter[tuple[str, str, str]] = collections.Counter()
    for issue in _parse_mypy(baseline_proc.stdout + baseline_proc.stderr, repo):
        counter[(issue.path, issue.code, issue.message)] += 1
    blocking: list[StaticIssue] = []
    carried: list[StaticIssue] = []
    for issue in current:
        key = (issue.path, issue.code, issue.message)
        if counter[key] > 0:
            counter[key] -= 1
            carried.append(issue)
        else:
            blocking.append(issue)
    return blocking, carried


def run_checker(
    repo: str | Path,
    base: str | None = None,
    options: CheckOptions | None = None,
) -> dict:
    """执行增量静态检查，返回可落盘的 JSON 结果。"""
    opts = options or CheckOptions()
    repo_path = _resolve_repo(repo)
    base_commit = _resolve_base(repo_path, base)
    changed = changed_ranges(repo_path, base_commit)
    files = sorted(
        path
        for path in changed
        if (repo_path / path).is_file()
        and (opts.include_tests or not _is_test_path(path))
    )
    blocking: list[StaticIssue] = []
    carried: list[StaticIssue] = []
    expanded: dict[str, list[tuple[int, int]]] = {}
    for rel_path in files:
        issues, file_expanded = _python_issues(
            repo_path,
            rel_path,
            changed[rel_path],
            opts,
        )
        blocking.extend(issues)
        expanded[rel_path] = file_expanded
    try:
        if opts.use_flake8 and files:
            flake8_issues = _run_flake8(repo_path, files, expanded, opts)
            if opts.baseline and base_commit:
                baseline_counter = _flake8_baseline(
                    repo_path,
                    files,
                    base_commit,
                    opts,
                )
                for issue in flake8_issues:
                    key = (issue.path, issue.code, issue.message)
                    if baseline_counter[key] > 0:
                        baseline_counter[key] -= 1
                        carried.append(issue)
                    else:
                        blocking.append(issue)
            else:
                blocking.extend(flake8_issues)
        if opts.use_mypy and files:
            mypy_blocking, mypy_carried = _run_mypy(
                repo_path,
                files,
                expanded,
                base_commit,
                opts,
            )
            blocking.extend(mypy_blocking)
            carried.extend(mypy_carried)
    except StaticCheckError as exc:
        blocking.append(StaticIssue("tool", "", 0, "TOOL001", str(exc)))
    return {
        "version": CHECKER_VERSION,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds"
        ),
        "repo": str(repo_path),
        "base": base_commit,
        "patch_hash": patch_hash(repo_path, base_commit),
        "changed_files": files,
        "ok": not blocking,
        "issues": [issue.as_dict() for issue in blocking],
        "carried": [issue.as_dict() for issue in carried],
        "summary": {
            "changed_files": len(files),
            "blocking": len(blocking),
            "carried": len(carried),
        },
        "checks": [
            "syntax",
            "arg_count",
            "type_annotations",
            "flake8",
            "mypy",
        ],
    }
