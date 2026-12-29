"""文件读取、搜索与写入工具实现。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..runtime import spill
from ..runtime.atomic import write_bytes_atomically
from ..isolation.policy import Policy
from .constants import (
    GLOB_INLINE_CHARS, GLOB_LIMIT, GREP_COLLECT, GREP_PREFIX_BYTES,
    GREP_INLINE_CHARS, GREP_LIMIT, READ_LIMIT_DEFAULT, READ_LIMIT_MAX,
    READ_LINE_MAX, READ_MAX_BYTES, WRITE_LIMIT,
)
from .paths import (
    _denial_text_for_path, _format_size, _glob_matches,
    _iter_searchable_files,
)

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
    skipped_binary: int = 0
    skipped_unreadable: int = 0


def _collect_matches(policy: Policy, base: Path, rx: re.Pattern[str],
                     include: str | None) -> _Matches:
    out = _Matches([])
    for p in _iter_searchable_files(base, policy):
        rel = p.relative_to(base).as_posix()
        if include and not _glob_matches(rel, include):
            continue
        try:
            with p.open("rb") as handle:
                prefix = handle.read(GREP_PREFIX_BYTES)
            if b"\x00" in prefix:  # 二进制
                out.skipped_binary += 1
                continue
            with p.open("r", encoding="utf-8", errors="replace") as handle:
                out.scanned += 1
                for lineno, raw_line in enumerate(handle, 1):
                    line = raw_line.rstrip("\r\n")
                    if rx.search(line):
                        out.lines.append(f"{rel}:{lineno}: {line[:400]}")
                        if len(out.lines) >= GREP_COLLECT:
                            out.capped = True
                            return out
        except OSError:
            out.skipped_unreadable += 1
            continue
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
        (f"，已达到收集上限 {GREP_COLLECT}" if found.capped else "") + \
        (f"，跳过二进制 {found.skipped_binary} 个" if found.skipped_binary else "") + \
        (f"，无法读取 {found.skipped_unreadable} 个" if found.skipped_unreadable else "") + "]"
    if not found.lines:
        return head + "\n（无匹配）"
    shown = _take_lines(found.lines, GREP_INLINE_CHARS, GREP_LIMIT)
    if len(shown) == len(found.lines):
        return head + "\n" + "\n".join(shown)
    path = spill.save("\n".join(found.lines), kind="grep", note=f"{pattern} @ {base}")
    return (head + "\n" + "\n".join(shown) +
            f"\n[只显示前 {len(shown)} 条；收集到的 {len(found.lines)} 条已落盘："
            f"{spill.display_path(path)}（用 read_file offset/limit，或缩小 include/pattern）]")


def write_file(policy: Policy, path: str, content: str,
               append: bool = False) -> str:
    target = policy.resolve_path(path)
    if (msg := _denial_text_for_path(policy, target, "write")):
        return msg
    payload = str(content).encode("utf-8")
    if len(payload) > WRITE_LIMIT:
        return f"错误：内容 {len(payload)} 字节，超过上限 {WRITE_LIMIT} 字节"
    raw = payload
    if append:
        existing = b""
        if target.exists():
            if not target.is_file():
                return f"错误：{target} 不是文件"
            try:
                existing = target.read_bytes()
            except OSError as exc:
                return f"错误：读取失败：{exc}"
        raw = existing + payload
        if len(raw) > WRITE_LIMIT:
            return f"错误：追加后内容 {len(raw)} 字节，超过上限 {WRITE_LIMIT} 字节"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomically(target, raw)
    except OSError as exc:
        return f"错误：写入失败：{exc}"
    if append:
        return f"已追加 {len(payload)} 字节 → {target}（共 {len(raw)} 字节）"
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
