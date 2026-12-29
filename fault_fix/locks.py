"""Per-ticket execution locks shared by the fault-fix workflow and runner.

The lock file lives in a sibling ``.locks`` directory instead of inside the
case directory: ``prepare_ticket`` must not create a case directory when the
ticket is blocked before case creation.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

LOCK_DIR_NAME = ".locks"


class TicketBusy(RuntimeError):
    """Raised when another process or thread is already working on a ticket."""


@dataclass
class _Held:
    fh: object
    depth: int
    owner: int


_guard = threading.Lock()
_held: dict[Path, _Held] = {}


def lock_path(case_dir: str | Path) -> Path:
    case_dir = Path(case_dir).resolve()
    return case_dir.parent / LOCK_DIR_NAME / (case_dir.name + ".lock")


def _release_nested(key: Path, owner: int) -> None:
    held = None
    with _guard:
        entry = _held.get(key)
        if entry is not None and entry.owner == owner:
            entry.depth -= 1
            if entry.depth == 0:
                held = _held.pop(key)
    if held is not None:
        try:
            fcntl.flock(held.fh.fileno(), fcntl.LOCK_UN)
        finally:
            held.fh.close()


@contextlib.contextmanager
def ticket_lock(case_dir: str | Path, *, blocking: bool = False) -> Iterator[None]:
    """Hold the per-ticket lock (non-blocking by default).

    The same thread may re-enter within the same case directory; a lock held
    by another thread in this process or by another process raises
    ``TicketBusy`` immediately unless ``blocking=True``.
    """
    key = Path(case_dir).resolve()
    owner = threading.get_ident()
    with _guard:
        entry = _held.get(key)
        nested = entry is not None and entry.owner == owner
        if nested:
            entry.depth += 1
    if nested:
        try:
            yield
        finally:
            _release_nested(key, owner)
        return

    path = lock_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+", encoding="utf-8")
    registered = False
    try:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(fh.fileno(), flags)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise TicketBusy(
                    f"工单正在被其他进程处理（锁文件：{path}，pid={os.getpid()}）"
                ) from exc
            raise
        with _guard:
            if key in _held:
                raise TicketBusy(f"工单正在被其他线程处理（锁文件：{path}）")
            _held[key] = _Held(fh=fh, depth=1, owner=owner)
            registered = True
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"pid={os.getpid()} thread={owner}\n")
            fh.flush()
        except OSError:
            # Lock is already held; failing to write diagnostic metadata must
            # not make the caller think it owns an unheld lock.
            pass
        try:
            yield
        finally:
            if registered:
                with _guard:
                    _held.pop(key, None)
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()
            else:
                fh.close()
    finally:
        if not registered and not fh.closed:
            fh.close()
