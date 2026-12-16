"""终端交互底层：审批与 ask_user 共用的 tty 检查、超时读取和行缓冲处理。

这里只负责“安全地从终端读一行”，不决定回答的含义：

* 升权审批把结果解释成 y/N，失败按拒绝处理（fail-closed）；
* `ask_user` 把结果解析成选项/自由文本，失败返回 `unavailable`。

两个调用方共用读取实现，但各自的权限与安全边界保持独立。
"""

from __future__ import annotations

import select
import sys


def stream_is_tty(stream=None) -> bool:
    """流是否连接到交互终端；异常一律当作非交互（fail-closed）。"""
    stream = sys.stdin if stream is None else stream
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def ensure_line_buffered(*streams) -> None:
    """尽量启用行缓冲，避免非 tty 下提示语被块缓冲卡住。"""
    for stream in (streams or (sys.stdout, sys.stderr)):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, OSError, ValueError):
            pass


def read_line_with_timeout(
    prompt: str,
    *,
    timeout: float,
    stream=None,
) -> tuple[str | None, str]:
    """打印 prompt 并等一行输入，返回 `(文本, status)`。

    status:
      answered     读到一行，文本不含换行符
      timeout      超过 timeout 没有输入
      eof          输入流关闭
      unavailable  输入流不可读（例如 select/readline 失败）

    终端是规范模式：必须先按 Enter，readline 才拿得到这一行。
    """
    stream = sys.stdin if stream is None else stream
    ensure_line_buffered(sys.stdout)
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        ready, _, _ = select.select([stream], [], [], timeout)
    except (OSError, ValueError):
        return None, "unavailable"
    if not ready:
        return None, "timeout"
    try:
        line = stream.readline()
    except (OSError, ValueError):
        return None, "unavailable"
    if line == "" or line == b"":
        return None, "eof"
    if isinstance(line, bytes):
        line = line.decode("utf-8", errors="replace")
    return line.rstrip("\r\n"), "answered"
