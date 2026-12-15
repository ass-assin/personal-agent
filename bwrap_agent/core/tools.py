"""文件工具 —— 进程内 fence（代码判定），不走内核。

bash 的隔离由内核给；而 `read_file` 这类工具是 agent 进程自己 `open()`，
内核管不到（实测：agent 进程可以读 2643 字节的 ~/.ssh/id_rsa，bwrap 子进程
读不到同一路径）。所以每个工具在动手前必须先问 `Policy.check_path()`。

每个工具 = 一段 schema + 一段实现 + 一个权限位：

    read_file / glob / grep   → "read"
    write_file / edit_file    → "write"
    run_shell                 → "exec"（交给 sandbox.py，内核强制）
    web_search / web_fetch    → "net"（进程内 HTTP，见 web.py）

三条纪律：

1. **先 canonical_path 再判定**（Policy.check 内部做），否则 `work/link -> ~/.ssh`
   这种软链会绕过 root 判定；
2. **判定和实现用同一个路径**：`target = policy.resolve_path(path)`，判定通过后
   只操作 target，不再让模型给第二次路径；
3. **glob/grep 里每个候选文件都要过 check("read")**，不能只检查起点；
4. **进工具之前先按 schema 校验参数**（`schema.find_argument_violations`）：类型不对、
   缺必填、空路径都在问人之前被拒，否则 `write_file content=42` 会被 `str()`
   悄悄写成 "42"，空路径还会让 fence 整个跳过。
"""

from __future__ import annotations

import inspect
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

from . import escalation, jobs as jobs_mod, sandbox, schema, spill, web
from .. import config, skills as skills_mod
from ..memory.store import MemoryStore
from .atomic import write_bytes_atomically
from .policy import Denial, Policy

# ---------------------------------------------------------------------------
# 上限（超限时截断并如实告知，模型才知道还有没看到的）
# ---------------------------------------------------------------------------

READ_LIMIT_DEFAULT = 2000
READ_LIMIT_MAX = 2000
READ_LINE_MAX = 4000
READ_MAX_BYTES = 50_000  # 单次读取的字节上限（2000 行 × 4000 字符最坏能到 8 MB）
WRITE_LIMIT = 1_048_576  # 1 MiB
GLOB_LIMIT = 100
GREP_LIMIT = 250
GREP_COLLECT = 2000
GREP_INLINE_CHARS = 5200  # 命中太多时内联只给这么多字符（<6000，免得再被 spill 一次）
GLOB_INLINE_CHARS = 5200
TODO_MAX_ITEMS = 20
TODO_MAX_CHARS = 200
TODO_STATUSES = ("pending", "in_progress", "completed")      # 真正收集多少条（超过 GREP_LIMIT 的部分走 spill 落盘）
GREP_FILE_LIMIT = 2_097_152  # 2 MiB 以上不搜
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}

# ---------------------------------------------------------------------------
# 工具清单（schema 是给模型的合同）
# ---------------------------------------------------------------------------

_RAW_SPECS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取一个文本文件，返回带行号的内容。offset 从 1 开始，limit 默认 2000 行。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1,
                        "description": "文件路径，相对路径以工作目录为基准",
                    },
                    "offset": {"type": "integer", "minimum": 1, "description": "起始行号（1-based，默认 1）"},
                    "limit": {"type": "integer", "minimum": 1, "description": "最多读取行数（默认 2000）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "按 glob 模式列出文件（语义与 ripgrep 一致：* 不跨目录、** 匹配零或多层、不含 / 的模式只比文件名、支持 {a,b} 与 [abc]，不列符号链接）。返回相对路径、大小和修改时间。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "pattern": {"type": "string", "minLength": 1, "description": "如 *.py、**/*.md"},
                    "path": {"type": "string", "minLength": 1, "description": "搜索起点目录，默认当前工作目录"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "用正则搜索文件内容，返回 文件:行号: 文本。跳过二进制文件与大于 2MB 的文件。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "pattern": {"type": "string", "minLength": 1, "description": "Python 正则表达式"},
                    "path": {"type": "string", "minLength": 1, "description": "搜索起点目录，默认当前工作目录"},
                    "include": {"type": "string", "minLength": 1, "description": "文件名过滤，glob 语义同 glob 工具，如 *.py"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入（覆盖）一个文件，自动创建父目录。上限 1MiB。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {"type": "string", "minLength": 1, "description": "目标路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "把文件里的 old_string 替换成 new_string。除 replace_all 外，old_string 必须在文件中恰好出现一次。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {"type": "string", "minLength": 1, "description": "文件路径"},
                    "old_string": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要替换的原文本（含足够上下文以保证唯一）",
                    },
                    "new_string": {"type": "string", "description": "替换后的文本"},
                    "replace_all": {"type": "boolean", "description": "是否替换全部出现处（默认 false）"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "在 bubblewrap 沙箱里执行一条 bash 命令；只有策略允许的目录可写。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "command": {"type": "string", "minLength": 1, "description": "完整 shell 命令"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "用必应搜索互联网，返回标题、URL 与摘要。传 1-5 条互补的查询；"
                "要正文再用 web_fetch 打开具体 URL。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "查询词，1-5 条（短关键词比长句有效）",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "最多返回几条（默认 8，上限 20）",
                    },
                },
                "required": ["queries"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": (
                "抓取一个网页并转成纯文本。只支持 http/https；默认禁止内网与本机地址；"
                "不支持需要登录或 JS 渲染的页面。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "url": {"type": "string", "minLength": 1, "description": "要抓取的完整 URL"},
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "从正文第几个字符开始（默认 0；被截断时按提示传）",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "本次最多返回多少字符（默认 20000）",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_add",
            "description": (
                "把一条值得跨会话记住的结论追加到长期记忆（memory/MEMORY.md）。"
                "一句话写清「结论 + 原因」；只记长期有效的偏好/决策/坑，不记临时状态。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要记住的内容（一句话，最多 2000 字符）",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skill",
            "description": (
                "Load the full instructions for a skill. Call it before acting on a task "
                "that names or clearly matches a skill in the session skill catalog."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要加载的技能名（目录中的精确名称）",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": (
                "记录/更新本轮的待办清单（整份替换，不是追加）。多步任务在动手前先列一遍，"
                "每完成一项就更新状态：模型自己看得到进度，人也看得出你打算怎么做。"
                "最多 20 项，每项内容不能重复，默认同时只能有一项 in_progress。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "description": "完整的新清单（旧清单被整体替换）",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "content": {"type": "string", "minLength": 1,
                                            "description": "一项要做什么，一句话"},
                                "status": {"type": "string",
                                           "enum": ["pending", "in_progress", "completed"]},
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["items"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_start",
            "description": (
                "在沙箱里后台起一条命令（自成进程组，输出写日志文件），立刻返回 job id。"
                "适合编译、跑测试、长时间脚本这类会超过 run_shell 超时的命令。"
                "启动后先用 job_poll 看进展；不需要了就 job_kill。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "command": {"type": "string", "minLength": 1,
                                "description": "要执行的 bash 命令（不含超时控制，它一直在后台跑）"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_poll",
            "description": (
                "读取后台任务「上次之后的新输出」并报告状态（运行中/已退出+退出码）。"
                "不给 job_id 时列出全部后台任务。输出按字节增量读，不会重复喂同一段。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_id": {"type": "string",
                               "description": "job_start 返回的 id（如 j1）；省略则列出全部"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_kill",
            "description": ("终止一个后台任务：先 SIGTERM 整个进程组，3 秒不退再 SIGKILL。"
                            "已经退出的任务会原样报告退出码。"),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_id": {"type": "string", "minLength": 1, "description": "要终止的 job id"},
                },
                "required": ["job_id"],
            },
        },
    },
]

_SPECS_BY_NAME: dict[str, dict] = {s["function"]["name"]: s for s in _RAW_SPECS}


# ---------------------------------------------------------------------------
# 内部小工具
# ---------------------------------------------------------------------------


def _denial_text_for_path(policy: Policy, path: Path | str, action: str) -> str | None:
    """判定并渲染拒绝文案；None 表示放行。"""
    d: Denial | None = policy.check_path(path, action)  # type: ignore[arg-type]
    return None if d is None else escalation.render_denial(d, policy.mode)


def _format_size(n: int) -> str:
    for unit in ("B", "K", "M"):
        if n < 1024 or unit == "M":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}M"


def _component_regex(part: str) -> str:
    """把单个路径段翻成正则：`*` 与 `?` 都不跨 `/`。"""
    out: list[str] = []
    i = 0
    n = len(part)
    while i < n:
        ch = part[i]
        if ch == "*":
            while i < n and part[i] == "*":     # 段内的 ** 与 * 等价
                i += 1
            out.append("[^/]*")
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "\\" and i + 1 < n:            # \* 表示字面的星号
            out.append(re.escape(part[i + 1]))
            i += 2
            continue
        if ch == "[":
            j = i + 1
            if j < n and part[j] in "!^":
                j += 1
            if j < n and part[j] == "]":
                j += 1
            while j < n and part[j] != "]":
                j += 1
            if j >= n:                          # 没有闭合的 [，按字面处理
                out.append(re.escape("["))
                i += 1
                continue
            body = part[i + 1 : j]
            if body[:1] in ("!", "^"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j + 1
            continue
        if ch == "{":
            alts, i = _brace_alts(part, i)
            if alts is None:                    # 没有闭合的 {，按字面处理
                out.append(re.escape("{"))
                i += 1
                continue
            out.append("(?:" + "|".join(_component_regex(a) for a in alts) + ")")
            continue
        out.append(re.escape(ch))
        i += 1
    return "".join(out) or "[^/]*"


def _brace_alts(part: str, start: int) -> tuple[list[str] | None, int]:
    """从 ``part[start] == '{'`` 开始取花括号分支，支持嵌套与转义。

    返回 ``(各分支的原文, '}' 之后的索引)``；没有闭合的 ``}`` 时返回 ``(None, start)``。
    """
    depth = 0
    alts: list[str] = []
    buf: list[str] = []
    i = start
    while i < len(part):
        ch = part[i]
        if ch == "\\" and i + 1 < len(part):
            buf.append(part[i : i + 2])
            i += 2
            continue
        if ch == "{":
            depth += 1
            if depth > 1:
                buf.append(ch)
            i += 1
            continue
        if ch == "}":
            depth -= 1
            i += 1
            if depth == 0:
                alts.append("".join(buf))
                return alts, i
            buf.append(ch)
            continue
        if ch == "," and depth == 1:
            alts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    return None, start


def _segments_regex(parts: list[str]) -> str:
    """按 ripgrep/globset 的规则拼接整条路径正则。

    ``**`` 只有独占一段时才特殊：它匹配**零或多层**目录，所以
    ``**/*.md`` 既匹配 ``a.md`` 也匹配 ``x/y/a.md``；``a/**/b`` 匹配
    ``a/b``、``a/x/b``、``a/x/y/b``。段内的 ``a**b`` 退化成 ``a*b``。
    """
    if not parts:
        return ""
    head, rest = parts[0], parts[1:]
    if head == "**":
        if not rest:
            return ".*"                          # 末尾的 ** 吞掉剩余全部
        return "(?:[^/]+/)*" + _segments_regex(rest)
    if not rest:
        return _component_regex(head)
    return _component_regex(head) + "/" + _segments_regex(rest)


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> tuple[re.Pattern[str], bool]:
    """把 glob 模式编译成 (正则, 是否只比文件名)。

    与 ripgrep 的 ``--glob`` 同义：不含 ``/`` 的模式只比**文件名**（任意层级），
    含 ``/`` 的模式从搜索根开始整条匹配（``src/*.py`` 不匹配 ``x/src/a.py``），
    开头 ``/`` 显式锚定根、结尾 ``/`` 只表示目录（这里只列文件，等价于去掉）。
    """
    pat = pattern.strip()
    if not pat:
        raise ValueError("pattern 不能为空")
    pat = pat.lstrip("/")
    basename_only = "/" not in pat
    if not pat or pat.endswith("/"):
        # 空模式或结尾 `/` 在 ripgrep 里都表示「只匹配目录」；本工具只列文件，恒不命中
        return re.compile(r"(?!)"), basename_only
    parts = [p for p in pat.split("/") if p]
    if not parts:
        parts = ["**"]
    body = _segments_regex(parts)
    return re.compile("(?s)^" + body + r"\Z"), basename_only


def _glob_matches(rel: str, pattern: str) -> bool:
    """``rel`` 是相对搜索根的 POSIX 路径。"""
    try:
        regex, basename_only = _glob_regex(pattern)
    except (re.error, ValueError):
        return False
    return bool(regex.match(rel.rsplit("/", 1)[-1] if basename_only else rel))


def _iter_searchable_files(base: Path, policy: Policy):
    """遍历 base：跳过软链与噪音目录；每个文件都过 read 判定。

    软链**连列都不列**（和 ripgrep 默认一致：`rg --files` 不输出软链，加 `-L` 才有），
    所以 ``glob`` 的结果里不会出现指向沙箱外的入口。
    """
    for root, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs
            if d not in SKIP_DIRS
            and not (Path(root) / d).is_symlink()
            and policy.check_path(Path(root) / d, "read") is None
        )
        for name in sorted(files):
            p = Path(root) / name
            if p.is_symlink():
                continue
            if policy.check_path(p, "read") is None:
                yield p


# ---------------------------------------------------------------------------
# 六个实现
# ---------------------------------------------------------------------------


@dataclass
class _Window:
    """一次读取的窗口：总行数、要显示的行、是否被字节上限截断。"""

    total: int
    lines: list[tuple[int, str]]
    cut_by_bytes: bool
    cut_lines: int = 0


def _shown_line(text: str, full: int) -> str:
    """单行超过上限时截断，并把「本行还有多少」写给模型看（否则它以为是全文）。"""
    if full <= READ_LINE_MAX:
        return text
    return f"{text[:READ_LINE_MAX]}…（本行共 {full} 字符，已截断到 {READ_LINE_MAX}）"


def _drain_line(fh, head_len: int) -> int:
    """读完被截断那一行的剩余部分并数长度（不保留），返回整行字符数。"""
    total = head_len
    while True:
        rest = fh.readline(65536)
        if rest == "":
            return total
        total += len(rest)
        if rest.endswith("\n"):
            return total - 1


def _read_window(path: Path, start: int, limit: int) -> _Window:
    """流式读 [start, start+limit) 行，同时数总行数；超大单行只留开头。

    用 `readline(READ_LINE_MAX + 2)` 而不是 `for line in fh`：后者遇到一条没有
    换行的巨型单行（压缩成一行的 JSON 就是）会把整行读进内存。
    """
    total = 0
    end = start + limit - 1
    taken: list[tuple[int, str]] = []
    used = 0
    cut = False
    cut_lines = 0
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        while True:
            line = fh.readline(READ_LINE_MAX + 2)
            if line == "":
                break
            total += 1
            full = 0
            if len(line) > READ_LINE_MAX and not line.endswith("\n"):
                full = _drain_line(fh, len(line))
            if cut or total < start or total > end:
                continue
            text = line.rstrip("\n").rstrip("\r")
            shown = _shown_line(text, full or len(text))
            if "…（本行共" in shown:
                cut_lines += 1
            taken.append((total, shown))
            used += len(text.encode("utf-8", errors="replace")) + 1
            cut = used > READ_MAX_BYTES
    return _Window(total, taken, cut, cut_lines)


def _read_tail(window: _Window) -> str:
    """页脚：永远告诉模型下一步用哪个 offset；有行被截断时额外说明怎么取剩余部分。"""
    last = window.lines[-1][0]
    if window.cut_by_bytes:
        tail = f"[本次读取已达 {READ_MAX_BYTES} 字节上限；用 offset={last + 1} 继续]"
    elif last >= window.total:
        tail = f"[已到文件末尾，共 {window.total} 行]"
    else:
        tail = f"[还有 {window.total - last} 行未显示；用 offset={last + 1} 继续]"
    if window.cut_lines:
        tail += (f"\n[有 {window.cut_lines} 行超过 {READ_LINE_MAX} 字符被截断；"
                 f"余下部分用 grep -o 或 python3 取（offset 只能翻行，不能翻列）]")
    return tail


def read_file(policy: Policy, path: str, offset: int = 1, limit: int = READ_LIMIT_DEFAULT) -> str:
    target = policy.resolve_path(path)
    if (msg := _denial_text_for_path(policy, target, "read")):
        return msg
    if not target.is_file():
        return f"错误：{target} 不是文件或不存在"
    start = max(1, int(offset))
    n = min(max(1, int(limit)), READ_LIMIT_MAX)
    try:
        window = _read_window(target, start, n)
    except OSError as exc:
        return f"错误：读取失败：{exc}"
    if window.total == 0:
        return f"[file: {target} 共 0 行（空文件）]"
    if start > window.total:
        return f"[file: {target} 共 {window.total} 行] 起始行 {start} 超出范围（用 offset=1 从头读）"
    first, last = window.lines[0][0], window.lines[-1][0]
    body = "\n".join(f"{no:6d}\t{text}" for no, text in window.lines)
    return f"[file: {target} 共 {window.total} 行，显示 {first}-{last}]\n{body}\n{_read_tail(window)}"


def _take_lines(lines: list[str], budget: int, max_lines: int) -> list[str]:
    """按「行数 + 字符预算」取前若干行：至少 1 行，绝不内联整份。"""
    taken: list[str] = []
    used = 0
    for line in lines:
        if len(taken) >= max_lines:
            break
        if taken and used + len(line) + 1 > budget:
            break
        taken.append(line)
        used += len(line) + 1
    return taken


def glob(policy: Policy, pattern: str, path: str = ".") -> str:
    base = policy.resolve_path(path)
    if (msg := _denial_text_for_path(policy, base, "read")):
        return msg
    if not base.is_dir():
        return f"错误：{base} 不是目录"
    if pattern.strip().endswith("/"):
        return ("错误：模式以 / 结尾表示「只匹配目录」，本工具只列文件；"
                "去掉结尾的 /，或用 ** 匹配目录下的内容（如 src/**）")

    hits: list[tuple[float, str, int]] = []
    for p in _iter_searchable_files(base, policy):
        rel = p.relative_to(base).as_posix()
        if _glob_matches(rel, pattern):
            try:
                st = p.stat()
            except OSError:
                continue
            hits.append((st.st_mtime, rel, st.st_size))
    hits.sort(key=lambda h: -h[0])
    if not hits:
        return f"[无匹配] pattern={pattern} base={base}"
    rows = [f"{_format_size(size):>6}  {rel}" for _, rel, size in hits]
    shown = _take_lines(rows, GLOB_INLINE_CHARS, GLOB_LIMIT)
    head = f"[glob: {pattern} @ {base} 命中 {len(rows)} 个（按修改时间倒序）"
    if len(shown) == len(rows):
        return head + "]\n" + "\n".join(shown)
    path = spill.save("\n".join(rows), kind="glob", note=f"{pattern} @ {base}")
    return (head + f"，只显示前 {len(shown)} 个；全部 {len(rows)} 个已落盘："
            f"{spill.display_path(path)}（用 read_file offset/limit 读）]\n" + "\n".join(shown))


@dataclass
class _Matches:
    """grep 的收集结果。"""

    lines: list[str]
    scanned: int = 0
    capped: bool = False


def _collect_matches(policy: Policy, base: Path, rx: re.Pattern[str],
                     include: str | None) -> _Matches:
    out = _Matches([])
    for p in _iter_searchable_files(base, policy):
        rel = p.relative_to(base).as_posix()
        if include and not _glob_matches(rel, include):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_size > GREP_FILE_LIMIT:
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:  # 二进制
            continue
        out.scanned += 1
        text = raw.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                out.lines.append(f"{rel}:{lineno}: {line[:400]}")
                if len(out.lines) >= GREP_COLLECT:
                    out.capped = True
                    return out
    return out


def grep(policy: Policy, pattern: str, path: str = ".", include: str | None = None) -> str:
    base = policy.resolve_path(path)
    if (msg := _denial_text_for_path(policy, base, "read")):
        return msg
    if not base.is_dir():
        return f"错误：{base} 不是目录"
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        return f"错误：正则非法：{exc}"

    found = _collect_matches(policy, base, rx, include)
    head = f"[grep: {pattern} @ {base} 扫描 {found.scanned} 个文件，命中 {len(found.lines)} 条" + \
        (f"，已达到收集上限 {GREP_COLLECT}" if found.capped else "") + "]"
    if not found.lines:
        return head + "\n（无匹配）"
    shown = _take_lines(found.lines, GREP_INLINE_CHARS, GREP_LIMIT)
    if len(shown) == len(found.lines):
        return head + "\n" + "\n".join(shown)
    path = spill.save("\n".join(found.lines), kind="grep", note=f"{pattern} @ {base}")
    return (head + "\n" + "\n".join(shown) +
            f"\n[只显示前 {len(shown)} 条；收集到的 {len(found.lines)} 条已落盘："
            f"{spill.display_path(path)}（用 read_file offset/limit，或缩小 include/pattern）]")


def write_file(policy: Policy, path: str, content: str) -> str:
    target = policy.resolve_path(path)
    if (msg := _denial_text_for_path(policy, target, "write")):
        return msg
    data = str(content)
    raw = data.encode("utf-8")
    if len(raw) > WRITE_LIMIT:
        return f"错误：内容 {len(raw)} 字节，超过上限 {WRITE_LIMIT} 字节"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomically(target, raw)
    except OSError as exc:
        return f"错误：写入失败：{exc}"
    return f"已写入 {len(raw)} 字节 → {target}"


def edit_file(
    policy: Policy,
    path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
) -> str:
    target = policy.resolve_path(path)
    if (msg := _denial_text_for_path(policy, target, "write")):
        return msg
    if not target.is_file():
        return f"错误：{target} 不是文件或不存在"
    if not old_string:
        return "错误：old_string 不能为空"
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        return f"错误：读取失败：{exc}"

    count = text.count(old_string)
    if count == 0:
        return "错误：文件里找不到 old_string（内容需逐字符匹配，注意缩进）"
    if count > 1 and not replace_all:
        return f"错误：old_string 出现 {count} 次；请加更多上下文使其唯一，或设 replace_all=true"
    new_text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    if len(new_text.encode("utf-8")) > WRITE_LIMIT:
        return f"错误：编辑后超过上限 {WRITE_LIMIT} 字节"
    try:
        write_bytes_atomically(target, new_text.encode("utf-8"))
    except OSError as exc:
        return f"错误：写入失败：{exc}"
    n = count if replace_all else 1
    return f"已替换 {n} 处 → {target}"


def job_start(policy: Policy, jobs: jobs_mod.JobRegistry, command: str) -> str:
    try:
        job = jobs.start(policy, command)
    except RuntimeError as exc:
        return f"错误：{exc}"
    return (f"[job {job.job_id} 已启动] pid={job.pid} 日志 {jobs.display(job.log_path)}\n"
            f"命令：{job.command[:200]}\n"
            f"用 job_poll(\"{job.job_id}\") 看输出，job_kill(\"{job.job_id}\") 终止；"
            "本 turn 结束时它会被自动清理。")


def job_poll(policy: Policy, jobs: jobs_mod.JobRegistry, job_id: str = "") -> str:
    job_id = str(job_id or "").strip()
    if not job_id:
        return _render_jobs(jobs)
    job = jobs.get(job_id)
    if job is None:
        return f"错误：没有 job {job_id}（现有：{_job_ids(jobs) or '无'}）"
    return jobs.poll(job)


def job_kill(policy: Policy, jobs: jobs_mod.JobRegistry, job_id: str) -> str:
    job = jobs.get(job_id)
    if job is None:
        return f"错误：没有 job {job_id}（现有：{_job_ids(jobs) or '无'}）"
    return jobs.kill(job)


def _job_ids(jobs: jobs_mod.JobRegistry) -> str:
    return ", ".join(job.job_id for job in jobs.all())


def _render_jobs(jobs: jobs_mod.JobRegistry) -> str:
    items = jobs.all()
    if not items:
        return "[后台任务] 没有任务。用 job_start 起一条命令。"
    running = sum(1 for job in items if job.running)
    lines = [f"[后台任务 {len(items)} 个：{running} 运行中 / {len(items) - running} 已退出]"]
    for job in items:
        state = "运行中" if job.running else f"退出码 {job.exit_code}"
        lines.append(f"  {job.job_id}  {state:<10} {job.elapsed():5.1f}s  "
                     f"{jobs.display(job.log_path)}  {job.command[:60]}")
    return "\n".join(lines)


def todo_write(policy: Policy, state: dict, items: list) -> str:
    """整份替换本轮待办。状态挂在 TurnRunner 上（`state`），不落盘。"""
    if not isinstance(items, list) or not items:
        return "错误：items 必须是非空数组"
    if len(items) > TODO_MAX_ITEMS:
        return f"错误：清单最多 {TODO_MAX_ITEMS} 项，先合并同类的"
    clean: list[dict] = []
    seen: dict[str, int] = {}
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            return f"错误：第 {i} 项不是对象（要 {{content, status}}）"
        content = str(item.get("content") or "").strip()
        status = str(item.get("status") or "")
        if not content:
            return f"错误：第 {i} 项没有 content"
        if len(content) > TODO_MAX_CHARS:
            return f"错误：第 {i} 项太长（最多 {TODO_MAX_CHARS} 字符）"
        if status not in TODO_STATUSES:
            return f"错误：第 {i} 项 status 只能是 {'/'.join(TODO_STATUSES)}"
        first = seen.get(content)
        if first is not None:
            return (f"错误：第 {i} 项与第 {first} 项内容相同"
                    "（每项要能区分，否则进度没法数）")
        seen[content] = i
        clean.append({"content": content, "status": status})
    running = [i for i, item in enumerate(clean, 1) if item["status"] == "in_progress"]
    if len(running) > 1 and not config.TODO_ALLOW_PARALLEL:
        return (f"错误：同时只能有一项 in_progress，你现在标了第 "
                f"{'/'.join(str(i) for i in running)} 项")
    state["todos"] = clean
    return render_todos(clean)


def render_todos(items: list[dict]) -> str:
    """给人看的清单：`[x] 完成 / [~] 进行中 / [ ] 待办`。"""
    marks = {"completed": "x", "in_progress": "~", "pending": " "}
    done = sum(1 for item in items if item["status"] == "completed")
    running = sum(1 for item in items if item["status"] == "in_progress")
    lines = [f"[计划 {done}/{len(items)} 完成]"]
    for i, item in enumerate(items, 1):
        lines.append(f"[{marks[item['status']]}] {i}. {item['content']}")
    lines.append(f"待办 {len(items) - done - running} / 进行中 {running} / 已完成 {done}")
    return "\n".join(lines)


def memory_add(policy: Policy, text: str) -> str:
    """把一条结论追加到 `memory/MEMORY.md`（受同一个 fence 约束）。"""
    body = " ".join(str(text).split())
    if not body:
        return "错误：记忆内容为空"
    target = policy.memory_path()
    if (msg := _denial_text_for_path(policy, target, "write")):
        return msg
    try:
        entry, total = MemoryStore(target).remember(body)
    except (OSError, ValueError) as exc:
        return f"错误：写入长期记忆失败：{exc}"
    return (f"已记住（共 {total} 条）：{body}\n"
            f"下次运行开始时会自动出现在上下文里；要改或删，直接编辑 {target}。")


def skill_load(policy: Policy, skills: skills_mod.SkillRegistry, name: str) -> str:
    """加载一个模型可见技能的完整正文（技能目录由 TurnRunner / run_tool 注入）。"""
    return skills.load_for_model(name, policy=policy)


def run_shell(policy: Policy, command: str) -> str:
    """跑一条 bash 命令。内核拒绝写时，把「只读文件系统」翻译成可升权的拒绝。

    这是唯一一处「执行完才知道被拒」的地方：fence 在进程内，能在动手前判定；
    而 shell 的写由内核拦，我们只能看结果。所以拒绝发生在这次调用里，升权
    发生在模型带着 sandbox_permissions 重试**同一条命令**时。
    """
    # 剩余墙钟不多时，单条命令的超时也要跟着缩：否则一次 20s 的 shell 能把
    # 预算冲出去；缩到 1s 以下没意义（连启动都来不及），所以有下限。
    left = policy.time_left()
    timeout = None if left is None else max(1.0, min(left, sandbox.DEFAULT_TIMEOUT))
    result = sandbox.run_command(command, policy=policy, timeout=timeout)
    if result.denial == "kernel":
        return escalation.render_kernel_denial(result.command, result.output, policy.mode)
    return spill.render(result.as_text(full=True), kind="shell", note=command[:60])


def web_search(policy: Policy, queries: list[str] | str, max_results: int = 8) -> str:
    try:
        sources, errors = web.search_many(queries, limit=int(max_results))
    except web.WebError as exc:
        return f"错误：网页搜索失败（{exc.code}）：{exc.message}"
    lines = [web.EXTERNAL_NOTICE, ""]
    if not sources:
        lines.append("[web_search: 没有结果]")
    else:
        lines.append(f"[web_search: {len(sources)} 条结果]")
        for i, src in enumerate(sources, 1):
            lines.append(f"{i}. {src.title}")
            lines.append(f"   {src.url}")
            if src.snippet:
                lines.append(f"   {src.snippet}")
        lines.append("")
        lines.append("引用时请用 markdown 链接，例如 [标题](URL)。")
    if errors:
        lines.append("部分查询失败：" + "；".join(errors))
    return "\n".join(lines)


def web_fetch(policy: Policy, url: str, offset: int = 0, max_chars: int = web.MAX_TEXT_CHARS) -> str:
    try:
        page = web.fetch_page(url, offset=int(offset), max_chars=int(max_chars))
    except web.WebError as exc:
        return f"错误：抓取失败（{exc.code}）：{exc.message}"
    head = f"[web_fetch: {page.url} HTTP {page.status}"
    if page.title:
        head += f" 标题「{page.title}」"
    head += f" 本次 {len(page.text)} 字符{'（已截断）' if page.truncated else ''}]"
    notes = "".join(f"\n[{note}]" for note in page.notes)
    return f"{web.EXTERNAL_NOTICE}\n{head}{notes}\n\n{page.text}"


# ---------------------------------------------------------------------------
# 工具声明：schema + 权限位 + 实现 + 并发策略都在同一个对象上
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    """一个工具的全部声明。

    并发默认**关着**：`concurrency_safe()` 返回 False，模型一次发多个调用时
    它就是一段屏障（前一段先落地、它单独跑、然后才继续）。忘记声明只会让
    工具变慢，不会让它和别的调用抢同一个文件——fail-closed 是默认值。
    """

    name: str
    permission: str
    impl: Callable[..., str]
    spec: dict
    # 实现要拿本轮状态（目前只有 todo_write）：调用形状变成 impl(policy, state, **args)
    needs_state: bool = False
    # 实现要拿后台任务表（job_*）：调用形状变成 impl(policy, jobs, **args)
    needs_jobs: bool = False
    # 实现要拿技能注册表（skill）：调用形状变成 impl(policy, skills, **args)
    needs_skills: bool = False

    def concurrency_safe(self, args: dict) -> bool:
        """这个工具 + 这组参数能否与相邻调用同时跑。默认：不能。"""
        return False


class ReadOnlyTool(Tool):
    """只读、无副作用（对应 DSH 的 `isConcurrencySafe: () => true`）。

    「声明可以」只是允许，真正并发还要过 `may_run_concurrently()` 的策略与升权检查：
    只读也可能被 fence 拒，而被拒的调用要去问真人，问人必须独占终端。
    """

    def concurrency_safe(self, args: dict) -> bool:
        return True


def _register_tool(cls: type[Tool], name: str, permission: str,
          impl: Callable[..., str], *, needs_state: bool = False,
          needs_jobs: bool = False, needs_skills: bool = False) -> Tool:
    """按名字取 schema 合同，声明里只写「类别 + 权限 + 实现」。"""
    return cls(name, permission, impl, _SPECS_BY_NAME[name],
               needs_state=needs_state, needs_jobs=needs_jobs,
               needs_skills=needs_skills)


TOOL_REGISTRY: dict[str, Tool] = {tool.name: tool for tool in (
    _register_tool(ReadOnlyTool, "read_file", "read", read_file),
    _register_tool(ReadOnlyTool, "glob", "read", glob),
    _register_tool(ReadOnlyTool, "grep", "read", grep),
    _register_tool(Tool, "write_file", "write", write_file),
    _register_tool(Tool, "edit_file", "write", edit_file),
    _register_tool(Tool, "run_shell", "exec", run_shell),
    _register_tool(ReadOnlyTool, "web_search", "net", web_search),
    _register_tool(ReadOnlyTool, "web_fetch", "net", web_fetch),
    _register_tool(Tool, "memory_add", "write", memory_add),
    _register_tool(ReadOnlyTool, "skill", "read", skill_load, needs_skills=True),
    # 待办是会话状态，不是文件写入：放在 read 档，read-only 模式也能用
    _register_tool(Tool, "todo_write", "read", todo_write, needs_state=True),
    _register_tool(Tool, "job_start", "exec", job_start, needs_jobs=True),
    _register_tool(Tool, "job_poll", "exec", job_poll, needs_jobs=True),
    _register_tool(Tool, "job_kill", "exec", job_kill, needs_jobs=True),
)}

# 派生视图：给模型看的 schema 清单、权限位表（两者都由 TOOL_REGISTRY 决定）
TOOL_SPECS: list[dict] = [tool.spec for tool in TOOL_REGISTRY.values()]
TOOL_PERMISSIONS: dict[str, str] = {name: tool.permission for name, tool in TOOL_REGISTRY.items()}


def register_tool(tool: Tool) -> None:
    """动态注册一个工具（MCP 用）。新工具追加在末尾：顺序稳定，前缀才好复用。"""
    TOOL_REGISTRY[tool.name] = tool
    TOOL_PERMISSIONS[tool.name] = tool.permission
    if all(s["function"]["name"] != tool.name for s in TOOL_SPECS):
        TOOL_SPECS.append(tool.spec)


def unregister_tool(name: str) -> None:
    """摘掉一个动态工具；不存在的名字当作成功（close 可能被调用两次）。"""
    TOOL_REGISTRY.pop(name, None)
    TOOL_PERMISSIONS.pop(name, None)
    TOOL_SPECS[:] = [s for s in TOOL_SPECS if s["function"]["name"] != name]


def may_run_concurrently(name: str, args: dict, policy: Policy) -> bool:
    """这个调用能否和相邻调用并发执行。

    四关：参数本身合法、工具自己声明可以（默认不可以）、模型没申请升权、
    当前策略下不会被拒。最后一关最容易被忽略：被拒的调用要去问真人，而审批
    必须独占终端，两个 input() 同时弹会把提示符弄花，所以它只能单独跑。

    参数不合法也单独跑，是为了不占并发位：模型连发三个坏调用时，它们应该
    各自立刻拿到「参数不合法」而不是排队等一个只读工具跑完。
    """
    tool = TOOL_REGISTRY.get(name)
    if tool is None or args.get("sandbox_permissions") is not None:
        return False
    try:
        if _schema_error_text(tool, args) is not None:
            return False
        if not tool.concurrency_safe(args):
            return False
        return _path_denial_of_call(name, args, policy) is None
    except Exception:
        return False


def specs_for_granted(granted: frozenset[str]) -> list[dict]:
    """只把已授予权限的工具暴露给模型（未授予的连 schema 都不给）。"""
    return [s for s in TOOL_SPECS if TOOL_PERMISSIONS[s["function"]["name"]] in granted]


# ---------------------------------------------------------------------------
# 统一入口：判定 →（可选）升权 → 执行
# ---------------------------------------------------------------------------


def run_tool(
    name: str,
    args: dict,
    policy: Policy,
    *,
    approve: Callable[[escalation.EscalationRequest], bool] = escalation.ask_for_approval,
    state: dict | None = None,
    jobs: jobs_mod.JobRegistry | None = None,
    skills: skills_mod.SkillRegistry | None = None,
) -> str:
    """执行一次工具调用，返回给模型看的文本。永不抛异常。"""
    tool = TOOL_REGISTRY.get(name)
    if tool is None:
        return f"错误：未知工具 {name}"
    impl = tool.impl

    args = dict(args or {})
    # 升权字段不是工具参数，取出后从参数里删掉
    requested = args.pop("sandbox_permissions", None)
    justification = args.pop("justification", None)

    # 参数先校验：给错了就直接报错，不要浪费一次人工批准，也不要让空路径跳过 fence
    if (error := _schema_error_text(tool, args)):
        return error

    try:
        decision = _authorize_tool_call(name, args, policy, requested, justification, approve)
    except (KeyError, ValueError) as exc:  # 防线：校验与判定不同步时也不许放行
        return f"错误：参数不合法：{exc}"
    if decision.policy is None:
        return decision.refusal
    injected = {}
    if tool.needs_state:
        injected["state"] = state if state is not None else {}
    if tool.needs_jobs:
        if jobs is None:
            # 没有任务表就不许起后台进程：否则没人 close()，孤儿进程会留下来
            return "错误：后台任务只在 agent 的一轮里可用（这里没有任务表）"
        injected["jobs"] = jobs
    if tool.needs_skills:
        injected["skills"] = (
            skills if skills is not None else skills_mod.SkillRegistry(decision.policy))
    text = decision.prefix + _call_implementation(impl, decision.policy, args, **injected)
    # 兜底：任何工具（含 MCP）返回太长都落盘，而不是把中间悄悄扔掉
    return spill.render(text, kind="tool", note=name)


@dataclass(frozen=True)
class _Decision:
    """判定结果：用哪个策略执行、执行前先说一句什么、或者干脆不执行。"""

    policy: Policy | None
    refusal: str = ""   # policy 为 None 时回给模型的文本
    prefix: str = ""    # 正常执行时拼在结果前面的一句话


def _authorize_tool_call(name: str, args: dict, policy: Policy, requested, justification,
          approve: Callable) -> _Decision:
    """判定层：fence →（可选）升权 → 决定用哪个策略执行。

    三种「被拒」和一种「主动要求」都在这里分流：
    
    - 没被拒但带了升权字段 → shell 走「请求驱动」升权（内核拒绝发生在执行中，
    - 被拒且没带升权字段 → 拒绝文案（带升权提示）；
    - 被拒且带了升权字段 → 校验 + 问人，批准则本次放宽；
    
      我们无从先验判断，只能由模型带着请求重试）；其余工具明说「没生效」。
    """
    denial = _path_denial_of_call(name, args, policy)
    if denial is None:
        return _no_denial_decision(name, args, policy, requested, justification, approve)
    if requested is None:
        return _Decision(None, escalation.render_denial(denial, policy.mode))
    return _request_escalation(name, denial, policy, requested, justification, approve)


def _no_denial_decision(name: str, args: dict, policy: Policy, requested,
          justification, approve: Callable) -> _Decision:
    """没被 fence 拒时，升权字段该怎么处理。

    shell 的拒绝由内核在执行中给出，fence 看不见，所以只要带了请求就得当真：
    问人、批准后以更宽模式跑这一条命令。
    """
    if requested is None:
        if justification:  # 只给 justification 是协议用错：说清「没生效」而不是静默
            notice = escalation.render_escalation_ignored(
                name, policy.mode, stray_justification=True)
            return _Decision(policy, prefix=notice + "\n")
        return _Decision(policy)
    if TOOL_PERMISSIONS[name] != "exec":
        notice = escalation.render_escalation_ignored(name, policy.mode)
        return _Decision(policy, prefix=notice + "\n")
    denial = Denial(
        "requested",
        "模型要求以更宽的模式执行一条 shell 命令（bash 的写由内核拦，"
        "fence 无法预先判定）。",
        _shell_subject(args),
    )
    return _request_escalation(name, denial, policy, requested, justification, approve)


def _shell_subject(args: dict) -> str:
    """升权弹窗里显示的「对象」：命令首行，截断到 120 字符。"""
    raw = args.get("command")
    text = " ".join(str(raw).split()) if raw is not None else ""
    if not text:
        return "(空命令)"
    return text[:120] + ("…" if len(text) > 120 else "")


def _path_denial_of_call(name: str, args: dict, policy: Policy) -> Denial | None:
    """两层判定：工具级授予集 → 路径级 fence。"""
    permission = TOOL_PERMISSIONS[name]
    # 第 1 层：这个模式根本不给这类工具
    if permission not in policy.permissions():
        return Denial(
            "permission",
            f"当前模式 {policy.mode} 未授予 {permission} 权限，工具 {name} 不可用。",
            f"{permission} 权限（{name}）",
        )
    # 第 2 层：路径级 fence
    target = _target_path_of_call(name, args, policy)
    action = "read" if permission == "read" else "write"
    return policy.check_path(target, action) if target is not None else None


def _request_escalation(name: str, denial: Denial, policy: Policy, requested,
              justification, approve: Callable) -> _Decision:
    """模型主动申请升权：校验 → 问人 → 只对本次调用放宽。"""
    try:
        to_mode = escalation.resolve_target_mode(policy.mode, requested, justification)
    except ValueError as exc:
        return _Decision(None, f"[sandbox: escalation invalid] {exc}\n"
                               f"{escalation.render_denial(denial, policy.mode)}")
    if (escalation.shell_needs_extra_confirm(name, to_mode)
            and not escalation.shell_danger_allowed()):
        return _Decision(None, escalation.render_danger_blocked(name, to_mode))
    req = escalation.EscalationRequest(
        tool=name,
        subject=denial.subject,
        from_mode=policy.mode,
        to_mode=to_mode,
        justification=str(justification).strip(),
    )
    if not approve(req):
        return _Decision(None, _denied_text(denial, policy.mode, to_mode))
    wider = policy.with_mode(to_mode)
    if TOOL_PERMISSIONS[name] not in wider.permissions():
        return _Decision(None, f"[sandbox: tool not granted] 即使 {to_mode} 也未授予 "
                               f"{TOOL_PERMISSIONS[name]} 权限")
    # 记号同时给模型、终端和日志：模型要知道「这次真的放宽了」，日志要能统计。
    # 只印这一行（不再另 print 一次），否则终端上会出现两句一样的授权提示。
    return _Decision(wider, prefix=f"[sandbox: escalation granted] {name} "
                                   f"以 {to_mode} 执行一次（仅本次）\n")


def _denied_text(denial: Denial, mode: str, to_mode: str) -> str:
    """人拒绝了这次升权：告诉模型别再撞同一面墙。"""
    return (
        f"[sandbox: escalation denied] 用户拒绝了这次升权（{mode} → {to_mode}）。\n"
        f"{denial.detail}\n"
        "请换一个在允许范围内的做法，或直接向用户说明需要什么；不要用同一条命令反复重试。"
    )


def _call_implementation(impl: Callable, policy: Policy, args: dict, **injected) -> str:
    """执行工具实现；任何异常都变成文本回给模型，不打断 agent 循环。"""
    try:
        return impl(policy, **injected, **args)
    except TypeError as exc:
        return f"错误：参数不匹配：{exc}"
    except Exception as exc:
        return f"错误：{type(exc).__name__}: {exc}"


def _schema_error_text(tool: Tool, args: dict) -> str | None:
    """参数校验：先按 schema 判类型与取值，再按实现签名兜一层。

    签名这一层是防「schema 与实现不同步」的：schema 说有三个参数、实现改了
    两个，模型照着 schema 调用就会在这里得到一句人话，而不是 TypeError。
    两步都发生在升权之前，避免「批准了才发现参数是错的」。
    """
    parameters = tool.spec["function"]["parameters"]
    problems = schema.find_argument_violations(parameters, args)
    if problems:
        return schema.format_argument_error(tool.name, problems)
    return _signature_error_text(tool.impl, args,
                                 needs_state=tool.needs_state,
                                 needs_jobs=tool.needs_jobs,
                                 needs_skills=tool.needs_skills)


def _signature_error_text(impl: Callable, args: dict, *,
                          needs_state: bool = False,
                          needs_jobs: bool = False,
                          needs_skills: bool = False) -> str | None:
    """试绑定实现签名：缺参/多参返回错误文案，否则 None。"""
    # 前面几个占位是 policy / state / jobs，模型不该也不需要在参数里给
    placeholders: tuple = (None,)
    if needs_state:
        placeholders += (None,)
    if needs_jobs:
        placeholders += (None,)
    if needs_skills:
        placeholders += (None,)
    try:
        inspect.signature(impl).bind(*placeholders, **args)
    except TypeError as exc:
        return f"错误：参数不匹配：{exc}"
    return None


_PATH_ARGUMENTS = {
    # 工具名 → (参数名, 没给参数时的默认值)；默认值为 None 表示必填
    "read_file": ("path", None),
    "glob": ("path", "."),
    "grep": ("path", "."),
    "write_file": ("path", None),
    "edit_file": ("path", None),
}


def _target_path_of_call(name: str, args: dict, policy: Policy) -> Path | None:
    """取出本次调用要碰的路径；shell 与网络工具没有文件目标，返回 None。

    空路径必须在这里拒掉：`policy.resolve_path("")` 会落回 cwd，而旧版对空串返回
    None —— fence 被整个跳过，错误文案还顺带把绝对路径泄给模型。schema 的
    `minLength: 1` 已在 `_schema_error_text` 里拦了一道，这里是第二道：两边
    不同步时宁可抛错，也不静默放行。
    """
    entry = _PATH_ARGUMENTS.get(name)
    if entry is None:
        return None
    key, default = entry
    raw = args.get(key, default)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f'参数 "{key}" 必须是非空字符串')
    return policy.resolve_path(raw)


if __name__ == "__main__":
    # 离线自检：不碰 LLM，直接验证 fence
    from .policy import build_policy

    root = Path(__file__).resolve().parents[2]
    p = build_policy("workspace-write", ro=[str(root)])
    print(p.describe())
    print("--- 可写目录写文件 ---")
    print(run_tool("write_file", {"path": "work/_selftest.txt", "content": "hello"}, p))
    print("--- 读回来 ---")
    print(run_tool("read_file", {"path": "work/_selftest.txt"}, p)[:200])
    print("--- 写项目源码（应拒）---")
    print(run_tool("write_file", {"path": "bwrap_agent/core/sandbox.py", "content": "x"}, p)[:120])
    print("--- 读家目录密钥（应拒）---")
    print(run_tool("read_file", {"path": "~/.ssh/id_rsa"}, p)[:160])
    print("--- glob ---")
    print(run_tool("glob", {"pattern": "*.py"}, p).splitlines()[0])
