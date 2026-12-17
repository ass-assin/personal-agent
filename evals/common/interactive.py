"""伪终端驱动的交互式评测辅助（L1/L2 共用）。"""

from __future__ import annotations

import os
import pty
import select
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable


def run_interactive(cmd: list[str], *, cwd: Path, env: dict[str, str],
                    lines: list[str], out_path: Path,
                    timeout: float = 120.0,
                    extra_inputs: list[tuple[Callable[[], bool], str]] | None = None,
                    ) -> tuple[int | None, bool]:
    """在伪终端里驱动 `--chat` 交互模式，按提示符逐个喂输入行。

    ``extra_inputs`` 是 (就绪判断, 输入行) 列表：每轮检查一次，判断为真时
    立即写入一行，不消耗 ``lines`` 的提示符计数。用于在 turn 运行中注入输入
    （例如 steer），或由假模型请求到达后同步触发。
    """
    master, slave = pty.openpty()
    timed_out = False
    raw = bytearray()
    pending_extra = list(extra_inputs or [])
    out_fh = out_path.open("wb")
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
        close_fds=True, start_new_session=True,
    )
    os.close(slave)
    sent = 0
    deadline = time.monotonic() + timeout
    prompt = "\u203a".encode("utf-8")
    try:
        while proc.poll() is None and time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    chunk = b""
                if chunk:
                    raw.extend(chunk)
                    out_fh.write(chunk)
                    out_fh.flush()
            while sent < len(lines) and raw.count(prompt) > sent:
                os.write(master, (lines[sent] + "\n").encode("utf-8"))
                sent += 1
            if pending_extra:
                remaining = []
                for ready, line in pending_extra:
                    if ready():
                        os.write(master, (line + "\n").encode("utf-8"))
                    else:
                        remaining.append((ready, line))
                pending_extra = remaining
        if proc.poll() is None:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10)
        else:
            proc.wait(timeout=10)
        # 收掉子进程退出前还留在伪终端里的输出
        while True:
            ready, _, _ = select.select([master], [], [], 0.05)
            if not ready:
                break
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            raw.extend(chunk)
            out_fh.write(chunk)
            out_fh.flush()
    finally:
        out_fh.close()
        try:
            os.close(master)
        except OSError:
            pass
    return proc.returncode, timed_out
