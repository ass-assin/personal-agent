"""后台任务：起一条命令、写日志文件、按需 poll，并由拥有者统一回收。

生命周期设计（参考 DSH `dsh-jobs`）：

* **拥有者**：`JobRegistry` 归 session / runtime 所有，而不是单个 turn；turn 结束
  不会杀死后台任务。显式 `job_kill`、session/registry `close()`、TTL 到期或
  进程正常退出时统一回收。
* **进程组**：`start_new_session=True`，job 自成一个会话/进程组，`kill` 用
  `killpg` 一锅端（bwrap + 内部 bash + 孙子进程一起收）。
* **持久化 manifest**：每个 registry 在 `root/manifests/<owner-id>.json` 写入
  运行中任务的 pid/pgid/starttime/日志路径等。进程崩溃后，同一 session 的下一个
  registry 会扫描 manifest：校验 `/proc/<pid>/stat` 的 starttime 确认没有被 PID
  复用，同 session 存活的 job 被收养；owner 已死的其他 session 孤儿任务按
  starttime 校验后回收，manifest 随处理或 `close()` 清理。正常退出由
  `atexit` / `close()` 回收。
* **结束通知**：watcher 线程检测任务结束并放入通知队列；模型在下一步边界收到
  输出，交互空闲时由 Chat 唤醒新一轮，不要求模型用 sleep/poll 空转。
* **日志文件**：stdout/stderr 直接重定向到 `root/<日期>/<时分秒>-<id>.log`，
  不经过内存缓冲；poll 按字节偏移增量读取，不重复喂模型。
"""

from __future__ import annotations

import atexit
import itertools
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ... import config
from ..interaction.inbox import InboxMessage
from ..isolation import sandbox
from ..isolation.policy import Policy

POLL_MAX_CHARS = 6000          # 一次 poll / 通知最多交给模型多少字符
KILL_GRACE_SECONDS = 3.0       # SIGTERM 之后等这么久再 SIGKILL
MAX_JOBS = 8                   # 同时活着的后台任务上限（防止模型开一堆）
WATCH_INTERVAL = 0.2           # watcher 检测退出的周期
MANIFEST_VERSION = 1


def _proc_starttime(pid: int) -> str | None:
    """读取 Linux /proc/<pid>/stat 的 starttime（第 22 个字段）。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        # comm 字段可能含空格/括号；从最后一个 ')' 后面开始切更稳
        rest = raw.rsplit(")", 1)[1].split()
        return rest[19] if len(rest) > 19 else None
    except (IndexError, ValueError):
        return None


def _pid_alive(pid: int, starttime: str | None) -> bool:
    """校验 pid 仍存活且 starttime 未变，避免把复用了 PID 的别的进程当成 job。"""
    if pid <= 0 or not starttime:
        return False
    current = _proc_starttime(pid)
    if current is None:
        return False
    return current == str(starttime)


def _trim_incomplete_utf8(data: bytes) -> bytes:
    """去掉末尾不完整的 UTF-8 码点，返回可安全解码并推进 offset 的前缀。"""
    if not data:
        return data
    n = len(data)
    for back in range(1, min(4, n) + 1):
        byte = data[n - back]
        if byte & 0xC0 == 0x80:
            continue  # continuation byte，继续往前找 lead
        if byte < 0x80:
            return data
        if byte & 0xE0 == 0xC0:
            need = 2
        elif byte & 0xF0 == 0xE0:
            need = 3
        elif byte & 0xF8 == 0xF0:
            need = 4
        else:
            return data
        return data[:-back] if back < need else data
    return data


def _as_int(value: Any, default: int = 0) -> int:
    """宽松把 manifest 字段转成 int；缺失或非法时用 default。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """宽松把 manifest 字段转成 float；缺失或非法时用 default。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Job:
    """一个后台任务。字段都是只读快照 + 递增的 poll 偏移。"""

    job_id: str
    command: str
    log_path: Path
    proc: subprocess.Popen | None = None
    started_at: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.time)
    offset: int = 0            # 已经交给模型的字节位置
    exit_code: int | None = None
    killed: bool = False
    kill_reason: str | None = None
    pid: int = 0
    pgid: int | None = None
    starttime: str | None = None
    settled: bool = False
    settled_at: float | None = None
    notified: bool = False
    adopted: bool = False
    session_id: str = ""
    owner_agent_id: str = ""

    def __post_init__(self) -> None:
        if not self.pid:
            if self.proc is not None:
                self.pid = self.proc.pid
            elif self.pgid:
                self.pid = self.pgid
        if self.pgid is None:
            self.pgid = self.pid

    @property
    def running(self) -> bool:
        if self.settled or self.exit_code is not None:
            return False
        if self.proc is not None:
            code = self.proc.poll()
            if code is None:
                return True
            self.exit_code = code
            self.settled = True
            self.settled_at = time.time()
            return False
        if _pid_alive(self.pid, self.starttime):
            return True
        self.settled = True
        self.settled_at = time.time()
        return False

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)


class JobRegistry:
    """会话/运行时的后台任务表；线程安全，支持跨 turn 存活与 manifest 恢复。"""

    def __init__(self, root: Path | None = None, *, ttl_seconds: float | None = None,
                 session_id: str = "", owner_id: str | None = None,
                 agent_id: str = ""):
        self.root = Path(root) if root else Path(config.LOG_DIR) / "jobs"
        self.ttl_seconds = float(
            config.JOB_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        )
        self.session_id = str(session_id or "")
        self.agent_id = str(agent_id or "")
        self.owner_id = owner_id or uuid.uuid4().hex
        self._owner_pid = os.getpid()
        self._owner_start = _proc_starttime(self._owner_pid)
        self._manifest_dir = self.root / "manifests"
        self._manifest_path = self._manifest_dir / f"{self.owner_id}.json"
        self._jobs: dict[str, Job] = {}
        self._job_counter = itertools.count(1)
        self._file_counter = itertools.count(1)
        self._lock = threading.RLock()
        self._pending_notices: list[str] = []
        self._closed = False
        self._watcher: threading.Thread | None = None
        self._watcher_stop = threading.Event()
        self._atexit = self._atexit_close
        atexit.register(self._atexit)
        self._recover()

    # -- 查询 ----------------------------------------------------------
    def _owns_locked(self, job: Job) -> bool:
        """空 owner 仅用于兼容旧 registry/job；双方都有 owner 时必须一致。"""
        if not job.owner_agent_id or not self.agent_id:
            return True
        return job.owner_agent_id == self.agent_id

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(str(job_id).strip().lower())
            if job is None or not self._owns_locked(job):
                return None
            return job

    def all(self) -> list[Job]:
        with self._lock:
            return [job for job in self._jobs.values() if self._owns_locked(job)]

    def active(self) -> list[Job]:
        with self._lock:
            self._refresh_all_locked()
            return [job for job in self._jobs.values()
                    if self._owns_locked(job) and job.running]

    def display(self, path: Path) -> str:
        """给模型看的日志路径（能相对项目根就相对）。"""
        return _display(path)

    # -- 启动 ----------------------------------------------------------
    def allocate_log_path(self) -> Path:
        """为即将由 run_shell 启动、超时后才可能转入后台的进程预留日志路径。"""
        with self._lock:
            self._check_open_locked()
            path = self._log_path_locked()
            path.parent.mkdir(parents=True, exist_ok=True)
            return path

    def attach(self, command: str, proc: subprocess.Popen, log_path: Path, *,
               started_at: float | None = None) -> Job:
        """接管一个已经在运行的子进程（run_shell 超时自动转后台的路径）。"""
        command = str(command).strip()
        with self._lock:
            self._check_open_locked()
            self._refresh_all_locked()
            if len([job for job in self._jobs.values() if job.running]) >= MAX_JOBS:
                raise RuntimeError(
                    f"已有 {MAX_JOBS} 个后台任务上限；"
                    "先 job_poll 收结果或 job_kill 掉不用的")
            called = next(self._job_counter)
            job_id = f"j{called}"
            while job_id in self._jobs:
                called = next(self._job_counter)
                job_id = f"j{called}"
            job = Job(
                job_id=job_id,
                command=command,
                log_path=Path(log_path),
                proc=proc,
                started_at=started_at if started_at is not None else time.monotonic(),
                pid=proc.pid,
                pgid=proc.pid,
                starttime=_proc_starttime(proc.pid),
                session_id=self.session_id,
                owner_agent_id=self.agent_id,
            )
            self._jobs[job.job_id] = job
            self._write_manifest_locked()
            self._ensure_watcher_locked()
            return job

    def start(self, policy: Policy, command: str, *, network: bool = True) -> Job:
        """在沙箱里起一条后台命令。失败抛 RuntimeError（由工具层转成文本）。"""
        command = str(command).strip()
        if not command:
            raise RuntimeError("命令为空")
        with self._lock:
            self._check_open_locked()
            self._refresh_all_locked()
            if len([job for job in self._jobs.values() if job.running]) >= MAX_JOBS:
                raise RuntimeError(
                    f"已有 {MAX_JOBS} 个后台任务上限；"
                    "先 job_poll 收结果或 job_kill 掉不用的")
            if not sandbox.bwrap_available():
                raise RuntimeError("沙箱不可用（找不到 bubblewrap），后台任务被拒绝（fail-closed）")
            log_path = self._log_path_locked()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(log_path, "wb")
            try:
                proc = subprocess.Popen(
                    sandbox.build_bwrap_argv(
                        policy, command, network=network, die_with_parent=False
                    ),
                    cwd=str(policy.cwd),
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    env=sandbox._filtered_env(),
                )
            except (OSError, ValueError) as exc:
                handle.close()
                try:
                    log_path.unlink()
                except OSError:
                    pass
                raise RuntimeError(f"启动失败：{exc}") from exc
            # 父进程这边立刻关掉句柄：文件由子进程持有，我们按路径读
            handle.close()
            called = next(self._job_counter)
            job_id = f"j{called}"
            # 极端情况下与收养的 id 冲突时继续往后取号
            while job_id in self._jobs:
                called = next(self._job_counter)
                job_id = f"j{called}"
            job = Job(
                job_id=job_id,
                command=command,
                log_path=log_path,
                proc=proc,
                pid=proc.pid,
                pgid=proc.pid,
                starttime=_proc_starttime(proc.pid),
                session_id=self.session_id,
                owner_agent_id=self.agent_id,
            )
            self._jobs[job.job_id] = job
            self._write_manifest_locked()
            self._ensure_watcher_locked()
            return job

    # -- poll / wait ---------------------------------------------------
    def wait(self, job: Job, timeout: float = 0.0) -> bool:
        """等待 job 结束；返回是否已结束。timeout<=0 表示不等待。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                self._require_owned_locked(job)
                self._refresh_job_locked(job)
                if not job.running:
                    return True
            if timeout <= 0 or time.monotonic() >= deadline:
                return False
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    def poll(self, job: Job, *, max_bytes: int = POLL_MAX_CHARS) -> str:
        """读取「上次 poll 之后」的新输出，附一行状态。

        按**字节**读、按字节推进偏移：不做「解码后再截断」，否则多字节字符
        被切开时偏移量会错位（表现为重复输出或跳过一段）。
        """
        with self._lock:
            self._require_owned_locked(job)
            self._refresh_job_locked(job)
            # 模型已经 poll 到退出状态，视为已消费完成信息，避免重复通知。
            if job.settled and not job.notified:
                job.notified = True
                self._remove_pending_locked(job.job_id)
                self._write_manifest_locked()
            before = job.offset
            fresh, size = self._read_since_locked(job, max_bytes)
            if job.offset != before:
                # poll 会推进消费偏移；崩溃恢复依赖这个偏移避免重复投喂。
                self._write_manifest_locked()
            status = self._status_line_locked(job)
        if not fresh:
            return f"{status}\n（本次没有新输出）"
        tail = "" if job.offset >= size else "\n（还有更多输出，继续 job_poll 往下读）"
        return f"{status}\n{fresh}{tail}"

    def _read_since_locked(self, job: Job, max_bytes: int) -> tuple[str, int]:
        """从 `job.offset` 往后读至多 `max_bytes` 字节。返回 (解码文本, 文件总字节)。

        按字节推进偏移，但绝不把末尾的多字节 UTF-8 字符切成两半：先回退到
        最后一个完整码点，剩余字节留给下一次 poll。
        """
        try:
            size = job.log_path.stat().st_size
            with open(job.log_path, "rb") as handle:
                handle.seek(job.offset)
                chunk = handle.read(max(4, max_bytes))
        except OSError:
            return "", job.offset
        chunk = _trim_incomplete_utf8(chunk)
        job.offset += len(chunk)
        return chunk.decode("utf-8", errors="replace"), size

    def _status_line_locked(self, job: Job) -> str:
        state = "运行中" if job.running else self._exit_state(job)
        if job.killed:
            state += "，被 kill"
        size = job.log_path.stat().st_size if job.log_path.exists() else 0
        return (f"[job {job.job_id} {state} {job.elapsed():.1f}s] "
                f"日志 {_display(job.log_path)}（{size} 字节，已读 {job.offset}）")

    @staticmethod
    def _exit_state(job: Job) -> str:
        if job.exit_code is not None:
            return f"已退出（退出码 {job.exit_code}）"
        return "已退出（退出码未知）"

    # -- 完成通知 ------------------------------------------------------
    def drain_notifications(self) -> list[dict[str, Any]]:
        """取出并消费已完成任务的通知（含增量输出），供下一步注入模型。"""
        with self._lock:
            self._sweep_locked()
            job_ids = list(self._pending_notices)
            self._pending_notices.clear()
            notes: list[dict[str, Any]] = []
            for job_id in job_ids:
                job = self._jobs.get(job_id)
                if job is None or job.notified:
                    continue
                fresh, size = self._read_since_locked(job, POLL_MAX_CHARS)
                job.notified = True
                notes.append({
                    "job_id": job.job_id,
                    "command": job.command,
                    "exit_code": job.exit_code,
                    "killed": job.killed,
                    "kill_reason": job.kill_reason,
                    "elapsed_s": round(job.elapsed(), 1),
                    "log_path": str(job.log_path),
                    "display_log": _display(job.log_path),
                    "output": fresh,
                    "more": job.offset < size,
                    "adopted": job.adopted,
                })
            if notes:
                self._write_manifest_locked()
            return notes

    # -- kill ----------------------------------------------------------
    def kill(self, job: Job) -> str:
        with self._lock:
            self._require_owned_locked(job)
            # 自然退出
            self._refresh_job_locked(job)
            if not job.running:
                job.notified = True
                self._remove_pending_locked(job.job_id)
                self._write_manifest_locked()
                return f"[job {job.job_id} {self._exit_state(job)}，无需清理]"
            job.killed = True
            job.kill_reason = "user"
            self._remove_pending_locked(job.job_id)
            try:
                os.killpg(job.pgid or job.pid, signal.SIGTERM)
            except OSError as exc:
                # 进程可能刚好退出
                self._refresh_job_locked(job)
                if job.running:
                    return f"[job {job.job_id} 发送 SIGTERM 失败：{exc}]"
            if not self._wait_exit_locked(job, time.monotonic() + KILL_GRACE_SECONDS):
                try:
                    os.killpg(job.pgid or job.pid, signal.SIGKILL)
                except OSError:
                    pass
                self._wait_exit_locked(job, time.monotonic() + 5.0)
            if job.proc is not None:
                try:
                    job.exit_code = job.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    job.exit_code = job.proc.poll()
            job.settled = True
            if job.settled_at is None:
                job.settled_at = time.time()
            job.notified = True
            self._write_manifest_locked()
            code = "未知" if job.exit_code is None else str(job.exit_code)
            return (f"[job {job.job_id} 已终止] 退出码 {code}；"
                    f"最后输出：{_display(job.log_path)}")

    # -- 清理 ----------------------------------------------------------
    def close(self) -> None:
        """关闭 registry（session 结束/进程退出）：回收所有 task 与 manifest。"""
        watcher = None
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._watcher_stop.set()
            for job in list(self._jobs.values()):
                self._refresh_job_locked(job)
                if job.running:
                    try:
                        os.killpg(job.pgid or job.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    job.killed = True
                    if job.proc is not None:
                        try:
                            job.proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                        job.exit_code = job.proc.poll()
                    self._wait_exit_locked(job, time.monotonic() + 1.0)
                job.settled = True
                if job.settled_at is None:
                    job.settled_at = time.time()
                job.notified = True
            self._jobs.clear()
            self._pending_notices.clear()
            try:
                self._manifest_path.unlink()
            except OSError:
                pass
            watcher = self._watcher
            self._watcher = None
        try:
            atexit.unregister(self._atexit)
        except Exception:
            pass
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(timeout=1.0)

    def sweep(self) -> None:
        """公开的维护入口：刷新状态并执行 TTL 清理（也供 watcher 调用）。"""
        with self._lock:
            self._sweep_locked()

    def render_jobs(self) -> str:
        with self._lock:
            self._refresh_all_locked()
            items = [job for job in self._jobs.values()
                     if self._owns_locked(job)]
            if not items:
                return "[后台任务] 没有任务。用 job_start 起一条命令。"
            running = sum(1 for job in items if job.running)
            lines = [f"[后台任务 {len(items)} 个：{running} 运行中 / {len(items) - running} 已退出]"]
            for job in items:
                state = "运行中" if job.running else self._exit_state(job)
                lines.append(
                    f"  {job.job_id}  {state:<14} {job.elapsed():5.1f}s  "
                    f"{_display(job.log_path)}  {job.command[:60]}"
                )
            return "\n".join(lines)

    # -- 内部：状态与 manifest ----------------------------------------
    def _check_open_locked(self) -> None:
        if self._closed:
            raise RuntimeError("后台任务表已关闭")

    def _require_owned_locked(self, job: Job) -> None:
        if not self._owns_locked(job):
            raise RuntimeError(
                f"job {job.job_id} 属于 agent {job.owner_agent_id}，"
                f"不属于当前 agent {self.agent_id}")

    def _refresh_job_locked(self, job: Job) -> None:
        # 自然退出的任务，加入通知列表
        before = (job.settled, job.exit_code, job.settled_at)
        job.running
        changed = before != (job.settled, job.exit_code, job.settled_at)
        if job.settled and job.settled_at is None:
            job.settled_at = time.time()
            changed = True
        if (job.settled and not job.killed and not job.notified
                and job.job_id not in self._pending_notices):
            self._pending_notices.append(job.job_id)
            changed = True
        if changed:
            self._write_manifest_locked()

    def _refresh_all_locked(self) -> None:
        # 所有自然退出的任务，加入通知列表
        for job in list(self._jobs.values()):
            self._refresh_job_locked(job)

    def _sweep_locked(self) -> None:
        """周期性维护：刷新状态、按 TTL 强杀超时任务、清理过期任务与日志。"""
        self._refresh_all_locked()
        if self.ttl_seconds <= 0:
            # 未启用 TTL，只做通知队列清理
            self._prune_missing_locked()
            return
        now = time.time()
        for job in list(self._jobs.values()):
            if job.running:
                # 运行超过 TTL：整组 SIGKILL 并补发通知
                if now - job.created_at >= self.ttl_seconds:
                    job.killed = True
                    job.kill_reason = "ttl"
                    self._remove_pending_locked(job.job_id)
                    try:
                        os.killpg(job.pgid or job.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    if job.proc is not None:
                        try:
                            job.proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                        job.exit_code = job.proc.poll()
                    self._wait_exit_locked(job, time.monotonic() + 1.0)
                    job.settled = True
                    job.settled_at = time.time()
                    # TTL 终止也要通知模型/用户，不能静默丢任务。
                    if not job.notified:
                        self._pending_notices.append(job.job_id)
                    self._write_manifest_locked()
            elif (job.settled and job.settled_at is not None
                  and now - job.settled_at >= self.ttl_seconds):
                # 已结束且超过 TTL：删日志并移出任务表
                try:
                    job.log_path.unlink()
                except OSError:
                    pass
                self._jobs.pop(job.job_id, None)
                self._remove_pending_locked(job.job_id)
                self._write_manifest_locked()
        self._prune_missing_locked()

    def _prune_missing_locked(self) -> None:
        # 清理通知队列中已不存在的 job_id
        for job_id in list(self._pending_notices):
            if job_id not in self._jobs:
                self._pending_notices.remove(job_id)

    def _remove_pending_locked(self, job_id: str) -> None:
        while job_id in self._pending_notices:
            self._pending_notices.remove(job_id)

    def _wait_exit_locked(self, job: Job, deadline: float) -> bool:
        while time.monotonic() < deadline:
            if not job.running:
                return True
            time.sleep(0.05)
        return not job.running

    def _log_path_locked(self) -> Path:
        day = time.strftime("%Y-%m-%d")
        stamp = time.strftime("%H%M%S")
        while True:
            index = next(self._file_counter)
            path = self.root / day / f"{stamp}-{index:04d}.log"
            if not path.exists():
                return path

    def _recover(self) -> None:
        """启动时扫描 manifest：同 session 存活任务收养；死 owner 的孤儿任务回收。"""
        if not self._manifest_dir.is_dir():
            return
        for path in sorted(self._manifest_dir.glob("*.json")):
            if path == self._manifest_path:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._unlink_best_effort(path)
                continue
            owner = data.get("owner") or {}
            owner_pid = _as_int(owner.get("pid"))
            owner_start = owner.get("starttime")
            if owner_pid > 0 and _pid_alive(owner_pid, owner_start):
                # 另一个仍在运行的 registry 拥有这些 job
                continue
            manifest_session = str(owner.get("session_id") or "")
            same_session = bool(manifest_session) and manifest_session == self.session_id
            manifest_agent = str(
                owner.get("agent_id") or owner.get("owner_agent_id") or "")
            same_agent = (
                not manifest_agent or not self.agent_id
                or manifest_agent == self.agent_id
            )
            same_owner = same_session and same_agent
            adopted = (self._adopt_manifest_jobs(
                data, manifest_session, manifest_agent)
                if same_owner else [])
            if not same_owner:
                self._reap_dead_owner_jobs(data)
            self._unlink_best_effort(path)
            if adopted:
                with self._lock:
                    self._sync_counter_locked()
                    self._write_manifest_locked()
                    self._ensure_watcher_locked()
                    for job in adopted:
                        if not _pid_alive(job.pid, job.starttime):
                            self._refresh_job_locked(job)

    def _adopt_manifest_jobs(self, data: dict,
                             manifest_session: str,
                             manifest_agent: str = "") -> list[Job]:
        adopted: list[Job] = []
        for entry in data.get("jobs") or []:
            if not isinstance(entry, dict) or entry.get("settled"):
                continue
            job_id = str(entry.get("job_id") or "")
            pid = _as_int(entry.get("pid"))
            pgid = _as_int(entry.get("pgid")) or pid
            starttime = entry.get("starttime")
            if (not job_id or pid <= 0 or not starttime
                    or not _pid_alive(pid, starttime)):
                continue
            entry_session = str(entry.get("session_id") or manifest_session)
            if not entry_session or entry_session != self.session_id:
                continue
            entry_owner = str(
                entry.get("owner_agent_id") or entry.get("agent_id") or "")
            if entry_owner and self.agent_id and entry_owner != self.agent_id:
                continue
            created_at = _as_float(entry.get("created_at"), time.time())
            offset = _as_int(entry.get("offset"))
            log_text = entry.get("log_path") or ""
            if not log_text:
                continue
            with self._lock:
                if any(job.pid == pid and job.starttime == starttime
                       for job in self._jobs.values()):
                    continue
                job = Job(
                    job_id=job_id,
                    command=str(entry.get("command") or ""),
                    log_path=Path(log_text),
                    proc=None,
                    started_at=time.monotonic() - max(0.0, time.time() - created_at),
                    created_at=created_at,
                    offset=offset,
                    pid=pid,
                    pgid=pgid,
                    starttime=str(starttime),
                    adopted=True,
                    session_id=entry_session,
                    owner_agent_id=entry_owner or self.agent_id or manifest_agent,
                )
                self._jobs[job_id] = job
                adopted.append(job)
        return adopted

    def _reap_dead_owner_jobs(self, data: dict) -> None:
        """owner 已死、又不是本 session 的 manifest：按 starttime 校验后回收孤儿。"""
        for entry in data.get("jobs") or []:
            if not isinstance(entry, dict) or entry.get("settled"):
                continue
            pid = _as_int(entry.get("pid"))
            pgid = _as_int(entry.get("pgid")) or pid
            starttime = entry.get("starttime")
            if pid <= 0 or not starttime or pid == os.getpid():
                continue
            if not _pid_alive(pid, starttime):
                continue
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    @staticmethod
    def _unlink_best_effort(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def _sync_counter_locked(self) -> None:
        highest = 0
        for job_id in self._jobs:
            match = re.fullmatch(r"j(\d+)", job_id)
            if match:
                highest = max(highest, int(match.group(1)))
        self._job_counter = itertools.count(highest + 1)

    def _write_manifest_locked(self) -> None:
        try:
            self._manifest_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        if not self._jobs:
            try:
                self._manifest_path.unlink()
            except OSError:
                pass
            return
        entries = [
            {
                "job_id": job.job_id,
                "command": job.command,
                "pid": job.pid,
                "pgid": job.pgid,
                "starttime": job.starttime,
                "log_path": str(job.log_path),
                "created_at": job.created_at,
                "offset": job.offset,
                "exit_code": job.exit_code,
                "killed": job.killed,
                "settled": job.settled,
                "session_id": job.session_id,
                "owner_agent_id": job.owner_agent_id,
            }
            for job in self._jobs.values()
        ]
        payload = {
            "version": MANIFEST_VERSION,
            "owner": {
                "id": self.owner_id,
                "pid": self._owner_pid,
                "starttime": self._owner_start,
                "session_id": self.session_id,
                "agent_id": self.agent_id,
            },
            "jobs": entries,
            "updated_at": time.time(),
        }
        tmp = self._manifest_path.with_name(
            f".{self._manifest_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._manifest_path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _ensure_watcher_locked(self) -> None:
        if self._closed or (self._watcher is not None and self._watcher.is_alive()):
            return
        self._watcher_stop.clear()
        self._watcher = threading.Thread(
            target=self._watch_loop, name="job-watcher", daemon=True
        )
        self._watcher.start()

    def _watch_loop(self) -> None:
        while not self._watcher_stop.wait(WATCH_INTERVAL):
            try:
                self.sweep()
            except Exception:
                # watcher 不应把宿主线程打死；下一轮继续
                pass

    def _atexit_close(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def format_notification(note: dict[str, Any]) -> str:
    """把一条完成通知整理成模型可读文本。"""
    job_id = str(note.get("job_id") or "")
    if note.get("killed"):
        state = ("已终止（超过 TTL）"
                 if note.get("kill_reason") == "ttl" else "已终止")
    else:
        state = "已完成"
    code = note.get("exit_code")
    code_text = f"退出码 {code}" if code is not None else "退出码未知"
    elapsed = note.get("elapsed_s")
    elapsed_text = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "-"
    lines = [
        f"[后台任务 {job_id} {state}] {code_text}，耗时 {elapsed_text}，"
        f"日志 {note.get('display_log') or note.get('log_path') or '-'}",
    ]
    command = str(note.get("command") or "").strip()
    if command:
        lines.append(f"命令：{command[:200]}")
    output = str(note.get("output") or "")
    if output:
        lines.append(f"输出：\n{output}")
    else:
        lines.append("输出：（无新输出）")
    if note.get("more"):
        lines.append(f"（还有更多输出，继续 job_poll(\"{job_id}\") 读取）")
    return "\n".join(lines)


def job_notification_message(note: dict[str, Any]) -> InboxMessage:
    """把完成通知转成统一 InboxMessage：文本给人看，metadata 供恢复与调度。"""
    metadata = {
        "job_id": note.get("job_id"),
        "command": note.get("command"),
        "exit_code": note.get("exit_code"),
        "killed": note.get("killed", False),
        "kill_reason": note.get("kill_reason"),
        "elapsed_s": note.get("elapsed_s"),
        "log_path": note.get("log_path"),
        "display_log": note.get("display_log"),
        "more": note.get("more", False),
        "adopted": note.get("adopted", False),
    }
    return InboxMessage(
        text=format_notification(note),
        kind="notice",
        sender="jobs",
        source_type="job",
        metadata=metadata,
    )


def _display(path: Path) -> str:
    """日志路径：能相对项目根就相对（模型读起来短）。"""
    try:
        return str(Path(path).resolve().relative_to(config.PROJECT_ROOT))
    except (ValueError, OSError):
        return str(path)
