"""会话事件日志的落盘层：一 session 一文件 + 原子创建 header + 追加 + fsync。

v2.3 起不再有「固定 agent.log + 1MB 轮转」。一次运行创建一个会话文件，按天
分目录（控制单目录文件数，删除也按天整目录删）：

    logs/latest.jsonl -> sessions/2026-12-10/20261210T113045-4f2a.jsonl  （指向最近写入的父/根 agent 会话）
    logs/sessions/2026-12-10/20261210T113045-4f2a.jsonl
    ├── 第一行：session/start header（session_id / 创建时间 / schema / pid /
    │            agent_id / name / parent_id / root_id / depth）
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

import copy
import json
import os
import re
import time
from pathlib import Path

from ..core.runtime.agent import AgentDescriptor

SCHEMA_VERSION = 3        # 事件 schema 版本；v2 日志仍可读取（身份字段为可选）
MAX_FIELD_CHARS = 2000          # 单个长字段（content/result/args/raw）落盘上限
SCHEMA_NAME = "bwrap-agent.event-log"
SESSIONS_SUBDIR = "sessions"
LATEST_LINK = "latest.jsonl"   # 指向最新父/根 agent 会话文件的相对符号链（原子替换）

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


# ---------------------------------------------------------------------------
# 敏感字段脱敏
# ---------------------------------------------------------------------------
#
# 日志是磁盘上的长期文件，工具输出/命令/assistant 消息里经常夹带凭据
# （coclaw_token=...、password: ...、Authorization: Bearer ... 等）。
# 默认保留事件原文：会话日志同时承担 --resume 的历史恢复职责，脱敏会让
# 用户提供的密码等值变成 ***，后续无法继续使用。需要时可通过
# `RunLog(..., redact=True)` 显式启用递归脱敏。占位符（${EDW_TOKEN}）和
# 计数类字段（prompt_tokens / max_tokens / tokens_in）保持原样。

REDACTED = "***"

_KV_QUOTED = re.compile(
    r"""(?is)(["'])([A-Za-z_][A-Za-z0-9_.-]*)\1([ \t]*[:=][ \t]*)(["'])(.*?)\4""")
_KV_BARE = re.compile(
    r"""(?i)\b([A-Za-z_][A-Za-z0-9_.-]*)([ \t]*[:=][ \t]*)([^\s,;'"\])]*)""")
_AUTH = re.compile(
    r"""(?i)\b(Authorization[ \t]*[:=][ \t]*)(?:(Bearer|Basic|Token)[ \t]+)?([^\s,;}'"\])]+)""")
_BEARER = re.compile(
    r"""(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}""")
_PLACEHOLDER = re.compile(r"^\$\{[A-Z][A-Z0-9_]*\}$")

_SENSITIVE_KEY_PARTS = frozenset({
    "token", "password", "passwd", "secret", "cookie",
    "apikey", "authorization", "credential", "credentials",
})
_SENSITIVE_KEY_SUFFIXES = (
    "token", "password", "passwd", "secret", "cookie",
    "apikey", "api_key", "authorization", "credential", "credentials",
    "private_key",
)


def _is_sensitive_key(key: object) -> bool:
    """字段名是否像凭据。用分段/后缀判断，避免误伤 prompt_tokens / max_tokens。"""
    lowered = str(key).strip().lower()
    if not lowered:
        return False
    if lowered in _SENSITIVE_KEY_PARTS or lowered in {
            "api_key", "private_key", "client_secret", "access_token"}:
        return True
    if any(lowered.endswith(suffix) for suffix in _SENSITIVE_KEY_SUFFIXES):
        return True
    parts = [part for part in re.split(r"[^a-z0-9]+", lowered) if part]
    return any(part in _SENSITIVE_KEY_PARTS for part in parts)


def _mask_value(value: object) -> object:
    """敏感值：空值/占位符保持原样，其余替换成固定掩码。"""
    if value is None or value == "":
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or _PLACEHOLDER.match(stripped) or stripped == REDACTED:
            return value
    return REDACTED


def _redact_text(text: str) -> str:
    """对自由文本里的凭据形态做脱敏（键值对 / Authorization 头）。"""
    if not text or not any(marker in text.lower() for marker in (
            "token", "password", "passwd", "secret", "cookie", "bearer",
            "basic ", "api_key", "apikey", "authorization", "credential")):
        return text

    def quoted(match: re.Match) -> str:
        quote, key, sep, value_quote, value = match.groups()
        if not _is_sensitive_key(key):
            return match.group(0)
        masked = _mask_value(value)
        return (f"{quote}{key}{quote}{sep}{value_quote}"
                f"{masked}{value_quote}")

    def bare(match: re.Match) -> str:
        key, sep, value = match.groups()
        if not _is_sensitive_key(key) or key.strip().lower() == "authorization":
            return match.group(0)
        masked = _mask_value(value)
        if masked == value:
            return match.group(0)
        return f"{key}{sep}{masked}"

    def auth(match: re.Match) -> str:
        prefix, scheme, value = match.groups()
        masked = _mask_value(value)
        if masked == value:
            return match.group(0)
        head = f"{scheme} " if scheme else ""
        return f"{prefix}{head}{masked}"

    text = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _AUTH.sub(auth, text)
    text = _KV_QUOTED.sub(quoted, text)
    text = _KV_BARE.sub(bare, text)
    return text


def _redact_record(value: object) -> object:
    """递归脱敏：敏感字段整值掩码，其余字符串跑自由文本规则。"""
    if isinstance(value, dict):
        out: dict = {}
        for item_key, item_value in value.items():
            if _is_sensitive_key(item_key):
                out[item_key] = _mask_value(item_value)
            else:
                out[item_key] = _redact_record(item_value)
        return out
    if isinstance(value, list):
        return [_redact_record(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_record(item) for item in value)
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _to_json_line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, default=str) + "\n"


class RunLog:
    """写 JSONL；path=None 时只记内存（测试用）。"""

    def __init__(self, path: Path | str | None = None, *,
                 version: int = SCHEMA_VERSION, fsync: bool = True,
                 redact: bool = False):
        self.path = Path(path) if path else None
        self.version = version
        self.fsync = fsync
        self.redact = redact
        self.records: list[dict] = []
        self._fh = None
        self.session_id: str | None = None
        self.header: dict | None = None
        self.agent_id: str | None = None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a", encoding="utf-8")
            self._lock()
            self.header = _read_header_record(self.path)
            if self.header and isinstance(self.header.get("agent_id"), str):
                self.agent_id = self.header["agent_id"]

    # -- 创建 / 打开 -------------------------------------------------------
    @classmethod
    def create(cls, log_dir: Path | str, *, session_id: str | None = None,
               fsync: bool = True,
               redact: bool = False,
               agent: AgentDescriptor | None = None) -> "RunLog":
        """在 <log_dir>/sessions/ 下原子创建一个新会话文件并写 header。"""
        log_dir = Path(log_dir)
        day = time.strftime("%Y-%m-%d")
        sdir = log_dir / SESSIONS_SUBDIR / day
        sdir.mkdir(parents=True, exist_ok=True)
        for _ in range(20):
            sid = session_id or new_session_id()
            path = sdir / f"{sid}.jsonl"
            descriptor = _descriptor_for_session(agent, sid)
            header = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "v": SCHEMA_VERSION,
                "kind": "session/start",
                "session_id": sid,
                "schema": SCHEMA_NAME,
                "pid": os.getpid(),
                **descriptor.header_fields(),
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
            log = cls(path, fsync=fsync, redact=redact)
            log.session_id = sid
            log.header = header
            log.agent_id = header.get("agent_id")
            return log
        raise RuntimeError("创建会话文件失败：20 次 id 冲突")

    @classmethod
    def create_at(cls, path: Path | str, *, fsync: bool = True,
                  redact: bool = False,
                  agent: AgentDescriptor | None = None) -> "RunLog":
        """在指定路径原子创建会话文件（--log 显式指定路径时用）。"""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        sid = path.stem
        descriptor = _descriptor_for_session(agent, sid)
        header = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "v": SCHEMA_VERSION,
            "kind": "session/start",
            "session_id": sid,
            "schema": SCHEMA_NAME,
            "pid": os.getpid(),
            **descriptor.header_fields(),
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
        log = cls(path, fsync=fsync, redact=redact)
        log.session_id = sid
        log.header = header
        log.agent_id = header.get("agent_id")
        return log

    @classmethod
    def open(cls, path: Path | str, *, fsync: bool = True,
             redact: bool = False) -> "RunLog":
        """打开已有会话继续追加。"""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)
        log = cls(path, fsync=fsync, redact=redact)
        header = log.header or _read_header_record(path)
        log.header = header
        sid = header.get("session_id") if header else None
        _touch_latest(path)
        log.session_id = sid
        log.agent_id = header.get("agent_id") if header else None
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
        """追加一条事件（恢复时补的合成事件也走这里）。

        默认保留原文，先复制再入内存和落盘，调用方手里的原对象不受影响。
        显式 `redact=True` 时才先递归脱敏再保存。
        """
        record = _redact_record(record) if self.redact else copy.deepcopy(record)
        record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
        record.setdefault("v", self.version)
        if (self.agent_id
                and record.get("kind") not in ("session/start", "agent/created")):
            record.setdefault("agent_id", self.agent_id)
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
        """truncate=False 供 session 的结构事件用：内容必须原样落盘，才能续跑。

        `answer` 不在截断集合里：`final_answer` 与 `assistant` 里的正文保持
        同一份完整文本，避免 logview/统计看到被砍掉尾巴的回答。
        """
        record = {"kind": kind}
        for key, value in fields.items():
            if truncate and key in ("content", "result", "args", "raw"):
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


def _read_header_record(path: Path) -> dict | None:
    """读第一行 header 的完整 dict；不是 session/start 返回 None。"""
    with path.open("r", encoding="utf-8") as fh:
        first = fh.readline()
    try:
        record = json.loads(first)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(record, dict) and record.get("kind") == "session/start":
        return record
    return None


def _read_header(path: Path) -> str | None:
    """读第一行 header 的 session_id；没有返回 None。"""
    record = _read_header_record(path)
    return record.get("session_id") if record else None


def _descriptor_for_session(agent: AgentDescriptor | None,
                            session_id: str) -> AgentDescriptor:
    """新会话 header 的 agent 身份：默认创建一个根 agent。"""
    descriptor = agent if agent is not None else AgentDescriptor.root(session_id=session_id)
    if not isinstance(descriptor, AgentDescriptor):
        raise TypeError("agent 必须是 AgentDescriptor")
    return descriptor.with_session(session_id)


def is_root_session(session_path: Path | str) -> bool:
    """会话是否归属根（父）agent：header 里 parent_id 为 None 且 depth 为 0。

    子 agent 的会话 header 一定带 parent_id / depth>=1；旧日志没有身份字段时
    按根会话处理，保持向后兼容。
    """
    try:
        header = _read_header_record(Path(session_path))
    except (OSError, ValueError):
        return False
    if not header:
        return True
    depth = header.get("depth", 0)
    return (header.get("parent_id") is None
            and isinstance(depth, int) and not isinstance(depth, bool)
            and depth == 0)


def list_root_sessions(log_dir: Path | str) -> list[Path]:
    """按创建时间（文件名）从旧到新列出根（父）agent 会话文件。"""
    return [path for path in list_sessions(log_dir) if is_root_session(path)]


def _update_latest(log_dir: Path, session_path: Path) -> None:
    """原子地把 <log_dir>/latest.jsonl 指向最新父/根 agent 会话。

    子 agent 会话创建/打开/追加都不会抢占 latest.jsonl。先建临时链再
    os.replace()。
    """
    if not is_root_session(session_path):
        return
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


def find_session(log_dir: Path | str, identifier: str) -> Path | None:
    """按 session_id（文件名/header）或 agent_id（header）定位会话文件。"""
    target = str(identifier).strip()
    if not target:
        return None
    sessions = list_sessions(log_dir)
    for path in reversed(sessions):
        if path.stem == target:
            return path
    for path in reversed(sessions):
        try:
            header = _read_header_record(path)
        except OSError:
            continue
        if not header:
            continue
        if header.get("session_id") == target or header.get("agent_id") == target:
            return path
    return None


def latest_session(log_dir: Path | str) -> Path | None:
    """最近**写入**的父/根 agent 会话（按文件 mtime）。

    刻意不用「名字最大的那个」：`--resume` / `--log` 都往旧文件里追加，那时
    「最近写的」不是「最后创建的」。只统计父/根 agent 会话，子 agent 日志
    不参与，避免随 subagent 写入自动切走。--resume 1 与 logview 默认都取这一个。
    """
    return newest_session(log_dir)


def newest_session(log_dir: Path | str) -> Path | None:
    """按 mtime 找最近写入的父/根 agent 会话（子 agent 日志不参与）。"""
    sessions = list_root_sessions(log_dir)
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
    """把 latest.jsonl 重指到最近写入的父/根 agent 会话（已正确则不动）；返回该会话。"""
    log_dir = Path(log_dir)
    newest = newest_session(log_dir)
    if newest is None:
        return None
    pointed = latest_link_target(log_dir)
    if pointed is None or pointed.resolve() != newest.resolve():
        _update_latest(log_dir, newest)
    return newest


def _touch_latest(session_path: Path) -> None:
    """父/根 agent 会话被打开/显式创建后，让 latest.jsonl 跟上。

    只对 sessions/<日期>/ 布局生效；子 agent 会话不重指 latest.jsonl。
    """
    path = Path(session_path).resolve()
    log_dir = log_dir_of_session(path)
    if log_dir is not None:
        _update_latest(log_dir, path)
