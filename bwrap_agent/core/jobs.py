"""后台任务：起一条命令、写日志文件、按需 poll。

为什么需要这一步：`run_shell` 是同步的，默认 20 秒就杀。编译、跑全量测试、
`tail -f` 这类命令只能「等」，而 agent 的一步被它整个卡住——模型没有别的办法，
只能把超时调大或者干脆放弃。

三条设计决定：

* **进程组**：`start_new_session=True`，job 自成一个会话/进程组，`kill` 用
  `killpg` 一锅端（bwrap + 内部 bash + 孙子进程一起收）。
* **日志文件**：stdout/stderr 直接重定向到 `logs/jobs/<日期>/<时分秒>-<id>.log`，
  不经过内存缓冲。agent 进程死了，文件还在，可以事后再看。
* **poll 是增量读**：按字节偏移只交「上次之后的新内容」。不重复喂模型，
  也不丢中间段；一次 poll 的上限由 `POLL_MAX_CHARS` 控制。

生命周期：bwrap 本身带 `--die-with-parent`，agent 退出时 job 跟着死（不留孤儿）。
一轮结束时 `JobRegistry.close()` 也会把还活着的 job 收掉——后台任务活在**一轮之内**，
跨轮要接着跑得自己重新起（这是刻意的：跨轮常驻需要服务化，见 ROADMAP）。
"""

from __future__ import annotations

import itertools
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import config
from . import sandbox
from .policy import Policy

POLL_MAX_CHARS = 6000          # 一次 poll 最多交给模型多少字符
KILL_GRACE_SECONDS = 3.0       # SIGTERM 之后等这么久再 SIGKILL
MAX_JOBS = 8                   # 同时活着的后台任务上限（防止模型开一堆）


@dataclass
class Job:
    """一个后台任务。字段都是只读快照 + 递增的 poll 偏移。"""

    job_id: str
    command: str
    log_path: Path
    proc: subprocess.Popen
    started_at: float = field(default_factory=time.monotonic)
    offset: int = 0            # 已经交给模型的字节位置
    exit_code: int | None = None
    killed: bool = False

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def running(self) -> bool:
        if self.exit_code is not None:
            return False
        code = self.proc.poll()
        if code is None:
            return True
        self.exit_code = code
        return False

    def elapsed(self) -> float:
        return time.monotonic() - self.started_at


class JobRegistry:
    """一轮之内的后台任务表。**不是线程安全的**（工具在主线程串行调用）。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else Path(config.LOG_DIR) / "jobs"
        self._jobs: dict[str, Job] = {}
        self._job_counter = itertools.count(1)
        self._file_counter = itertools.count(1)
        self._lock = threading.Lock()

    # -- 查询 ----------------------------------------------------------
    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id.strip().lower())

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    def active(self) -> list[Job]:
        return [job for job in self._jobs.values() if job.running]

    def display(self, path: Path) -> str:
        """给模型看的日志路径（能相对项目根就相对）。"""
        return _display(path)

    # -- 启动 ----------------------------------------------------------
    def start(self, policy: Policy, command: str, *, network: bool = True) -> Job:
        """在沙箱里起一条后台命令。失败抛 RuntimeError（由工具层转成文本）。"""
        command = str(command).strip()
        if not command:
            raise RuntimeError("命令为空")
        if len(self.active()) >= MAX_JOBS:
            raise RuntimeError(
                f"已有 {len(self.active())} 个后台任务在跑（上限 {MAX_JOBS}）；"
                "先 job_poll 收结果或 job_kill 掉不用的")
        if not sandbox.bwrap_available():
            raise RuntimeError("沙箱不可用（找不到 bubblewrap），后台任务被拒绝（fail-closed）")
        log_path = self._log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(log_path, "wb")
        try:
            proc = subprocess.Popen(
                sandbox.build_bwrap_argv(policy, command, network=network),
                cwd=str(policy.cwd),
                stdout=handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=sandbox._filtered_env(),
            )
        except (OSError, ValueError) as exc:
            handle.close()
            raise RuntimeError(f"启动失败：{exc}") from exc
        # 父进程这边立刻关掉句柄：文件由子进程持有，我们按路径读
        handle.close()
        job = Job(job_id=f"j{next(self._job_counter)}", command=command,
                  log_path=log_path, proc=proc)
        self._jobs[job.job_id] = job
        return job

    # -- poll ----------------------------------------------------------
    def poll(self, job: Job, *, max_bytes: int = POLL_MAX_CHARS) -> str:
        """读取「上次 poll 之后」的新输出，附一行状态。

        按**字节**读、按字节推进偏移：不做「解码后再截断」，否则多字节字符
        被切开时偏移量会错位（表现为重复输出或跳过一段）。
        """
        fresh, size = self._read_since(job, max_bytes)
        status = self._status_line(job)
        if not fresh:
            return f"{status}\n（本次没有新输出）"
        tail = "" if job.offset >= size else "\n（还有更多输出，继续 job_poll 往下读）"
        return f"{status}\n{fresh}{tail}"

    def _read_since(self, job: Job, max_bytes: int) -> tuple[str, int]:
        """从 `job.offset` 往后读至多 `max_bytes` 字节。返回 (解码文本, 文件总字节)。"""
        try:
            size = job.log_path.stat().st_size
            with open(job.log_path, "rb") as handle:
                handle.seek(job.offset)
                chunk = handle.read(max(1, max_bytes))
        except OSError:
            return "", job.offset
        job.offset += len(chunk)
        return chunk.decode("utf-8", errors="replace"), size

    def _status_line(self, job: Job) -> str:
        state = "运行中" if job.running else f"已退出（退出码 {job.exit_code}）"
        if job.killed:
            state += "，被 kill"
        size = job.log_path.stat().st_size if job.log_path.exists() else 0
        return (f"[job {job.job_id} {state} {job.elapsed():.1f}s] "
                f"日志 {_display(job.log_path)}（{size} 字节，已读 {job.offset}）")

    # -- kill ----------------------------------------------------------
    def kill(self, job: Job) -> str:
        if not job.running:
            return f"[job {job.job_id} 已退出（退出码 {job.exit_code}），无需清理]"
        try:
            os.killpg(job.pid, signal.SIGTERM)
        except OSError as exc:
            return f"[job {job.job_id} 发送 SIGTERM 失败：{exc}]"
        deadline = time.monotonic() + KILL_GRACE_SECONDS
        while time.monotonic() < deadline:
            if job.proc.poll() is not None:
                break
            time.sleep(0.05)
        else:
            try:
                os.killpg(job.pid, signal.SIGKILL)
            except OSError:
                pass
            job.proc.wait(timeout=5)
        job.exit_code = job.proc.poll()
        job.killed = True
        return (f"[job {job.job_id} 已终止] 退出码 {job.exit_code}；"
                f"最后输出：{_display(job.log_path)}")

    # -- 一轮结束 ------------------------------------------------------
    def close(self) -> None:
        """收掉本轮还活着的 job（killpg，不留孤儿）。"""
        for job in list(self._jobs.values()):
            if job.running:
                try:
                    os.killpg(job.pid, signal.SIGKILL)
                except OSError:
                    pass
                job.killed = True
                try:
                    # SIGKILL 之后必须 wait 回收，否则 poll() 还是 None，
                    # 调用方会以为任务还活着
                    job.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                job.exit_code = job.proc.poll()

    # -- 内部 ----------------------------------------------------------
    def _log_path(self) -> Path:
        day = time.strftime("%Y-%m-%d")
        stamp = time.strftime("%H%M%S")
        with self._lock:
            index = next(self._file_counter)
        return self.root / day / f"{stamp}-{index:04d}.log"


def _display(path: Path) -> str:
    """日志路径：能相对项目根就相对（模型读起来短）。"""
    try:
        return str(Path(path).resolve().relative_to(config.PROJECT_ROOT))
    except (ValueError, OSError):
        return str(path)
