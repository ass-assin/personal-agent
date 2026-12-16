"""JSON 语法高亮与配色模式检测。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import textwrap
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from bwrap_agent import config
from bwrap_agent.session import runlog, session
from bwrap_agent.ui.color import (
    BLUE, BOLD, CYAN, DIM, GRAY, GREEN, MAGENTA, Palette, RED, RESET, YELLOW,
)


def _detect_color_mode() -> str:
    """查看器面向人：终端里、或带 COLORTERM 的终端模拟器里，默认直接上色。

    （本环境 NO_COLOR=1 是全局注入的，它不该让一个「专门用来看颜色」的工具变灰；
    想关就用 --color=never。）
    """
    import os
    if sys.stdout.isatty() or os.environ.get("COLORTERM"):
        return "always"
    return "auto"


# 这些字段是"大段正文"（tool 结果、最终回答），高亮成绿色会满屏发绿，改用终端默认色
PLAIN_TEXT_KEYS = {"content"}

_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')


def highlight_json(line: str, palette: Palette) -> str:
    """给一行 JSON 做语法高亮：key 青、字符串绿、数字黄、true/false/null 品红、结构灰。

    注意：只加转义、不改一个字——`strip_ansi(输出) == 原始行`，所以日志仍是合法 JSON。
    """
    out: list[str] = []
    pos = 0
    current_key = None
    for m in _JSON_TOKEN.finditer(line):
        out.append(palette.paint(line[pos:m.start()], DIM))
        token = m.group(0)
        if token.startswith('"'):
            if line[m.end():m.end() + 1] == ":":
                current_key = token[1:-1]
                color: str | None = CYAN
            else:
                color = None if current_key in PLAIN_TEXT_KEYS else GREEN
        elif token in ("true", "false", "null"):
            color = MAGENTA
        else:
            color = YELLOW
        out.append(palette.paint(token, color) if color else token)
        pos = m.end()
    out.append(palette.paint(line[pos:], DIM))
    return "".join(out)
