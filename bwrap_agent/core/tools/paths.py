"""路径 fence、glob 编译与文件遍历工具。"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

from ..isolation import escalation
from ..isolation.policy import Denial, Policy
from .constants import SKIP_DIRS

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
