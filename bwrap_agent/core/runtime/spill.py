"""大输出落盘（spill）：结果太长时不把中间那段扔掉，而是写文件 + 回一个指针。

为什么要它：`read_file` / `grep` / `run_shell` / MCP 工具都有输出上限，超了就
截断——模型拿到「前半段 + 已截断」，中间那些行它永远看不到，我们也说不清它
漏了什么。spill 把全文留在盘上，模型需要时用 `read_file` 分页读回来。

规则：

* 文本 <= `SPILL_INLINE_CHARS`：原样返回，一个字节都不写；
* 超过：全文写 ``logs/spill/<日期>/<时刻>-<pid>-<序号>.txt``，返回
  「头 + 指针 + 尾」。指针是项目根下的相对路径，模型用 `read_file` 直接读。

落盘目录在 `logs/` 下：它本来就在策略的只读可见根（项目根）里，所以读它不需要
额外授权；清理交给 `commands/retention.py`（按日期目录，与 sessions 同规则）。
"""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime
from pathlib import Path

from ... import config
from .atomic import write_bytes_atomically

HEAD_CHARS = 3600
TAIL_CHARS = 1200
MAX_BYTES = 8 * 1024 * 1024   # 单份 spill 最多留 8 MiB，再大就只留前面这段

_lock = threading.Lock()
_seq = itertools.count(1)


def root() -> Path:
    """spill 根目录：`<LOG_DIR>/spill`。"""
    return Path(config.LOG_DIR) / "spill"


def _next_path(kind: str, now: datetime) -> Path:
    """当天目录下的新文件名；同一秒多次落盘靠序号区分。"""
    day = root() / now.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    while True:
        n = next(_seq)
        name = f"{now.strftime('%H%M%S')}-{n:04d}-{kind}.txt"
        path = day / name
        if not path.exists():
            return path


def display_path(path: Path) -> str:
    """能短则短：项目根下的给相对路径（模型的分页读取也是按这个基准）。"""
    try:
        return path.relative_to(config.PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def save(text: str, *, kind: str = "tool", note: str = "") -> Path:
    """把全文写到盘上，返回文件路径。超过 `MAX_BYTES` 时只保留前一段。"""
    raw = text.encode("utf-8", errors="replace")
    clipped = len(raw) > MAX_BYTES
    if clipped:
        raw = raw[:MAX_BYTES]
        text = raw.decode("utf-8", errors="ignore")
    now = datetime.now()
    with _lock:
        path = _next_path(kind, now)
    header = (
        f"[spill] kind={kind} at={now.isoformat(timespec='seconds')} "
        f"chars={len(text)} note={note or '-'}\n"
    )
    if clipped:
        header += f"[spill] 原文超过 {MAX_BYTES} 字节，本文件只保留前 {MAX_BYTES} 字节\n"
    write_bytes_atomically(path, (header + text).encode("utf-8", errors="replace"))
    return path


def _retrieval_hint(text: str, path: Path, kind: str) -> str:
    """告诉模型「这份全文该怎么读」——只给路径它就会去按行读单行 JSON。"""
    shown = display_path(path)
    if kind in ("tool", "net") and _single_line_json(text):
        return (f"提示：这是单行 JSON，别用 read_file 按行读；用 "
                f'python3 -c "import json;d=json.load(open(\'{shown}\'));print(list(d))" '
                f"看字段、grep -o 取字段值，或直接写 python3 解析。")
    if kind == "shell":
        return "提示：需要细节就在该文件里 grep 关键字，或 read_file 配 offset/limit 分页。"
    return "提示：用 read_file 配 offset/limit 分页读。"


def _single_line_json(text: str) -> bool:
    """整份几乎只有一行、且以 {/[ 开头：压缩成一行的 JSON。"""
    head = text.lstrip()[:1]
    if head not in "{[":
        return False
    return text.count("\n") <= 1


def render(text: str, *, kind: str = "tool", note: str = "") -> str:
    """够短就原样返回；太长就落盘，返回「头 + 指针 + 尾」。"""
    if len(text) <= config.SPILL_INLINE_CHARS:
        return text
    path = save(text, kind=kind, note=note)
    omitted = len(text) - HEAD_CHARS - TAIL_CHARS
    pointer = (
        f"\n...（中间 {omitted} 字符没有展开，全文 {len(text)} 字符已落盘："
        f"{display_path(path)}）\n"
        f"{_retrieval_hint(text, path, kind)}\n"
    )
    return text[:HEAD_CHARS] + pointer + text[-TAIL_CHARS:]


if __name__ == "__main__":
    print(render("x" * 100, kind="demo"))
    print(render("行\n" * 5000, kind="demo", note="5000 行"))
