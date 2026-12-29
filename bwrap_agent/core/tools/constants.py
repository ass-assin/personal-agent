"""工具实现共享的预算、上限与忽略目录常量。"""

from __future__ import annotations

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
GREP_PREFIX_BYTES = 8192  # 只读取前缀做二进制判定，不限制文本文件大小
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}
