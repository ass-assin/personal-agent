"""原子写文件：同目录临时文件 + fsync + rename。

放在独立模块里是为了让 `memory/` 之类的存储层也能用，而不必 import `core.tools`
（那会形成环）。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_bytes_atomically(target: Path, raw: bytes) -> None:
    """目标路径要么是旧内容，要么是完整新内容，不会出现「写了一半」。

    直接 `write_bytes()` 是「先截断再写」，进程在中间被杀会留下半截文件
    （`edit_file` 更糟：读—改—覆盖会丢原内容）。rename 在同文件系统内是原子的。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        # mkstemp 固定 0600；沿用目标文件原权限，新建文件给 0644
        try:
            mode = target.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
