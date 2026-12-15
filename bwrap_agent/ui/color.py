"""最小的 ANSI 颜色工具（无依赖）：非 tty / NO_COLOR / TERM=dumb 时自动关闭。

约定沿用常见日志配色：
    ERROR 红、WARN 黄、SUCCESS 绿、INFO 青/蓝、DEBUG/时间戳 灰、强调加粗。
"""

import os
import sys

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"
GRAY = "\033[90m"


def supports_color(stream=None, mode: str = "auto") -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    # 显式 FORCE_COLOR 优先于 NO_COLOR：本机环境里 NO_COLOR=1 是全局设置的，
    # 想在终端里看颜色就用 FORCE_COLOR=1 覆盖它（--color=always 同样有效）。
    if os.environ.get("FORCE_COLOR", "") not in ("", "0"):
        return True
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "") == "dumb":
        return False
    stream = stream or sys.stdout
    try:
        return bool(stream.isatty())
    except Exception:
        return False


class Palette:
    """paint(text, *codes)：关闭时返回原文，开启时包一层转义序列。"""

    def __init__(self, stream=None, mode: str = "auto"):
        self.on = supports_color(stream, mode)

    def paint(self, text, *codes) -> str:
        if not self.on or not codes:
            return text
        return "".join(codes) + str(text) + RESET

    def __call__(self, text, *codes) -> str:
        return self.paint(text, *codes)
