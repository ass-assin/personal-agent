#!/usr/bin/env python3
"""兼容入口：等价于 `python3 -m bwrap_agent`。"""

from bwrap_agent.app.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
