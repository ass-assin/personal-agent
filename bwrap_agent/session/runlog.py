"""会话事件日志的落盘层：一 session 一文件 + 原子创建 header + 追加 + fsync。

v2.3 起不再有「固定 agent.log + 1MB 轮转」。一次运行创建一个会话文件，按天
分目录（控制单目录文件数，删除也按天整目录删）：

    logs/latest.jsonl -> sessions/2026-12-10/20261210T113045-4f2a.jsonl  （指向最近写入的会话）
    logs/sessions/2026-12-10/20261210T113045-4f2a.jsonl
    ├── 第一行：session/start header（session_id / 创建时间 / schema / pid）
    ├── turn/start … turn/end （第一条用户请求与它的全部步骤）
    └── turn/start … turn/end （--resume 续跑的 turn，resumed_from 指向上一轮）

这样做的三个理由（对应第一阶段改造的 2、3 项）：

1. **一 session 一文件**：恢复时只读一个文件，不再需要跨归档文件拼事件链；
   `--resume` 选文件 = 选会话，语义清晰。
2. **原子创建 header**：先写临时文件并 fsync，再 `os.link()` 到目标名。
   链接是原子的：要么没有这个文件，要么第一行就是完整 header；不会出现
   「文件存在但没有 header」的半成品。
3. **追加即持久**：每条事件 append 后 flush + fsync；崩溃最多丢最后一条写坏
   的行（load() 会跳过），不会把整段会话写没。

`RunLog(path)` 仍保留「直接打开/新建裸文件」的用法（老日志、测试、迁移脚本）；
新会话请用 `RunLog.create(log_dir)`，恢复请用 `RunLog.open(path)`（会加
单写者文件锁，防止两个进程同时往一个会话里写）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

SCHEMA_VERSION = 2        # 事件 schema 版本；v 缺失的旧日志不再兼容
MAX_FIELD_CHARS = 2000          # 单个长字段（content/result）落盘上限
SCHEMA_NAME = "bwrap-agent.event-log"
SESSIONS_SUBDIR = "sessions"
LATEST_LINK = "latest.jsonl"   # 指向最新会话文件的相对符号链（原子替换）

try:
    import fcntl
except ImportError:       # pragma: no cover - 非 POSIX 平台
    fcntl = None


class SessionBusyError(RuntimeError):
    """同一个会话文件正被另一个进程持有写锁。"""


def new_session_id() -> str:
    """会话 id 同时是文件名：时间戳 + 随机后缀，排序即创建顺序。"""
    return time.strftime("%Y%m%dT%H%M%S-") + os.urandom(2).hex()


def _truncate_field(text: str, limit: int = MAX_FIELD_CHARS) -> str:
    text = text if isinstance(text, str) else str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[截断 {len(text) - limit} 字符]"


def _to_json_line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, default=str) + "\n"


class RunLog:
    """写 JSONL；path=None 时只记内存（测试用）。"""

    def __init__(self, path: Path | str | None = None, *,
                 version: int = SCHEMA_VERSION, fsync: bool = True):
        self.path = Path(path) if path else None
        self.version = version
        self.fsync = fsync
        self.records: list[dict] = []
        self._fh = None
        self.session_id: str | None = None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a", encoding="utf-8")
            self._lock()

    # -- 创建 / 打开 -------------------------------------------------------
    @classmethod
    def create(cls, log_dir: Path | str, *, session_id: str | None = None,
               fsync: bool = True) -> "RunLog":
        """在 <log_dir>/sessions/ 下原子创建一个新会话文件并写 header。"""
        log_dir = Path(log_dir)
        day = time.strftime("%Y-%m-%d")
        sdir = log_dir / SESSIONS_SUBDIR / day
        sdir.mkdir(parents=True, exist_ok=True)
        for _ in range(20):
            sid = session_id or new_session_id()
            path = sdir / f"{sid}.jsonl"
            header = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "v": SCHEMA_VERSION,
                "kind": "session/start",
                "session_id": sid,
                "schema": SCHEMA_NAME,
                "pid": os.getpid(),
            }
            tmp = sdir / f".{sid}.tmp-{os.getpid()}"
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(_to_json_line(header))
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(tmp, path)   # 原子：目标已存在则 FileExistsError
            except FileExistsError:
                tmp.unlink(missing_ok=True)
                if session_id:      # 指定了 id 还冲突，只能报错
                    raise
                continue
            tmp.unlink(missing_ok=True)
            _update_latest(log_dir, path)
            log = cls(path, fsync=fsync)
            log.session_id = sid
            return log
        raise RuntimeError("创建会话文件失败：20 次 id 冲突")

    @classmethod
    def create_at(cls, path: Path | str, *, fsync: bool = True) -> "RunLog":
        """在指定路径原子创建会话文件（--log 显式指定路径时用）。"""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        sid = path.stem
        header = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "v": SCHEMA_VERSION,
            "kind": "session/start",
            "session_id": sid,
            "schema": SCHEMA_NAME,
            "pid": os.getpid(),
        }
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(_to_json_line(header))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            tmp.unlink(missing_ok=True)
            raise FileExistsError(f"会话文件已存在：{path}（续跑请用 --resume）")
        tmp.unlink(missing_ok=True)
        _touch_latest(path)
        log = cls(path, fsync=fsync)
        log.session_id = sid
        return log

    @classmethod
    def open(cls, path: Path | str, *, fsync: bool = True) -> "RunLog":
        """打开已有会话继续追加。"""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)
        log = cls(path, fsync=fsync)
        sid = _read_header(path)
        _touch_latest(path)
        log.session_id = sid
        return log

    # -- 写 ----------------------------------------------------------------
    def _lock(self):
        if fcntl is None or not self._fh:
            return
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._fh.close()
            self._fh = None
            raise SessionBusyError(
                f"会话文件正被另一个进程写入：{self.path}（{exc}）") from exc

    def append(self, record: dict):
        """原样追加一条事件（恢复时补的合成事件也走这里）。"""
        record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
        record.setdefault("v", self.version)
        self.records.append(record)
        if not self._fh:
            return
        self._fh.write(_to_json_line(record))
        self._fh.flush()
        if self.fsync:
            os.fsync(self._fh.fileno())

    def append_many(self, records: list[dict]):
        for record in records:
            self.append(record)
        return records

    def event(self, kind: str, *, truncate: bool = True, **fields):
        """truncate=False 供 session 的结构事件用：内容必须原样落盘，才能续跑。"""
        record = {"kind": kind}
        for key, value in fields.items():
            if truncate and key in ("content", "result", "answer", "args", "raw"):
                value = _truncate_field(value)
            record[key] = value
        self.append(record)

    def close(self):
        if self._fh:
            try:
                if fcntl is not None:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _read_header(path: Path) -> str | None:
    """读第一行 header；没有返回 None。"""
    with path.open("r", encoding="utf-8") as fh:
        first = fh.readline()
    try:
        record = json.loads(first)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(record, dict) and record.get("kind") == "session/start":
        return record.get("session_id")
    return None


def _update_latest(log_dir: Path, session_path: Path) -> None:
    """原子地把 <log_dir>/latest.jsonl 指向最新会话（先建临时链再 os.replace）。"""
    link = log_dir / LATEST_LINK
    tmp = log_dir / f".{LATEST_LINK}.tmp-{os.getpid()}"
    try:
        tmp.unlink(missing_ok=True)
        os.symlink(os.path.relpath(session_path, log_dir), tmp)
        os.replace(tmp, link)
    except OSError:      # 文件系统不支持符号链时静默降级，不影响日志本身
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def list_sessions(log_dir: Path | str) -> list[Path]:
    """按创建时间（文件名）从旧到新列出会话文件（sessions/<日期>/*.jsonl）。"""
    sdir = Path(log_dir) / SESSIONS_SUBDIR
    if not sdir.is_dir():
        return []
    files = list(sdir.glob("*/*.jsonl"))
    return sorted(files, key=lambda p: p.name)


def latest_session(log_dir: Path | str) -> Path | None:
    """最近**写入**的会话（按文件 mtime）。

    刻意不用「名字最大的那个」：`--resume` / `--log` 都往旧文件里追加，那时
    「最近写的」不是「最后创建的」。--resume 1 与 logview 默认都取这一个。
    """
    return newest_session(log_dir)


def newest_session(log_dir: Path | str) -> Path | None:
    """按 mtime 找最近写入的会话（latest_session 的实现）。"""
    sessions = list_sessions(log_dir)
    if not sessions:
        return None
    # 用 options + 文件名做稳定排序：同一秒内的两次追加靠名字（创建时间）决胜负
    return max(sessions, key=lambda p: (p.stat().st_mtime_ns, p.name))


def latest_link_target(log_dir: Path | str) -> Path | None:
    """latest.jsonl 当前指向的会话；没有软链/链失效时返回 None。"""
    link = Path(log_dir) / LATEST_LINK
    if not link.is_symlink():
        return None
    try:
        target = Path(os.path.realpath(link))
    except OSError:
        return None
    return target if target.is_file() else None


def log_dir_of_session(session_path: Path | str) -> Path | None:
    """会话文件所属的日志根（<log_dir>/sessions/<日期>/<id>.jsonl）；不在该布局下返回 None。"""
    path = Path(session_path)
    day = path.resolve().parent
    if day.parent.name != SESSIONS_SUBDIR:
        return None
    return day.parent.parent


def refresh_latest(log_dir: Path | str) -> Path | None:
    """把 latest.jsonl 重指到最近写入的会话（已正确则不动）；返回该会话。"""
    log_dir = Path(log_dir)
    newest = newest_session(log_dir)
    if newest is None:
        return None
    pointed = latest_link_target(log_dir)
    if pointed is None or pointed.resolve() != newest.resolve():
        _update_latest(log_dir, newest)
    return newest


def _touch_latest(session_path: Path) -> None:
    """会话被打开/显式创建后，让 latest.jsonl 跟上（只对 sessions/<日期>/ 布局生效）。"""
    path = Path(session_path).resolve()
    log_dir = log_dir_of_session(path)
    if log_dir is not None:
        _update_latest(log_dir, path)
