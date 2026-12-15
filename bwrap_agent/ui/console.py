"""控制台输出：两个调色板实例 + 常用排版。

agent 与 CLI 都用这里，避免每个模块各建一个 Palette（非 tty 判定只做一次）。
"""

from __future__ import annotations

import sys

from .color import BOLD, DIM, GREEN, Palette

OUT = Palette(sys.stdout)
ERR = Palette(sys.stderr)


def paint(text, *codes) -> str:
    return OUT.paint(text, *codes)


def heartbeat(text: str) -> None:
    """stderr 上的即时进度（不污染 stdout 给管道用）。"""
    print(ERR.paint(text, DIM), file=sys.stderr, flush=True)


def heading(title: str) -> None:
    print(OUT.paint(f"\n{'=' * 72}\n{title}\n{'=' * 72}", GREEN + BOLD))


def rule(width: int = 72) -> None:
    print("=" * width)
