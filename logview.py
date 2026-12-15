#!/usr/bin/env python3
"""兼容入口：等价于 `python3 -m bwrap_agent.commands.logview`。"""

import os
import sys

from bwrap_agent.commands.logview import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        # `| head` 提前关管道时安静退出，别甩 traceback
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(0)
