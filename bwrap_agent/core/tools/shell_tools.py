"""shell 执行工具。"""

from __future__ import annotations

from pathlib import Path

from ..isolation import escalation, sandbox
from ..runtime import jobs as jobs_mod, spill
from ..isolation.policy import Policy


def run_shell(policy: Policy, command: str, *,
              shell_jobs: jobs_mod.JobRegistry | None = None,
              session_env: dict[str, str] | None = None) -> str:
    """跑一条 bash 命令。内核拒绝写时，把「只读文件系统」翻译成可升权的拒绝。

    这是唯一一处「执行完才知道被拒」的地方：fence 在进程内，能在动手前判定；
    而 shell 的写由内核拦，我们只能看结果。所以拒绝发生在这次调用里，升权
    发生在模型带着 sandbox_permissions 重试**同一条命令**时。

    有 JobRegistry 时，超时不再杀进程，而是把它转成后台 job 返回 job id，
    后续由 job_poll / 完成通知收取输出；没有任务表（直接调用或单测）时保持
    原来的同步超时行为。
    """
    # 剩余墙钟不多时，单条命令的超时也要跟着缩：否则一次 20s 的 shell 能把
    # 预算冲出去；缩到 1s 以下没意义（连启动都来不及），所以有下限。
    left = policy.time_left()
    timeout = None if left is None else max(1.0, min(left, sandbox.DEFAULT_TIMEOUT))
    if shell_jobs is None:
        result = sandbox.run_command(
            command, policy=policy, timeout=timeout, extra_env=session_env)
        return _render_shell_result(result, policy)
    try:
        log_path = shell_jobs.allocate_log_path()
    except (RuntimeError, OSError):
        # 任务表不可用时不阻塞普通命令，退回旧行为；超时会由沙箱 killpg。
        result = sandbox.run_command(
            command, policy=policy, timeout=timeout, extra_env=session_env)
        return _render_shell_result(result, policy)

    started = sandbox.start_command(
        command, policy=policy, log_path=log_path, extra_env=session_env)
    if isinstance(started, sandbox.CommandResult):
        _unlink_best_effort(log_path)
        return _render_shell_result(started, policy)

    effective_timeout = sandbox.DEFAULT_TIMEOUT if timeout is None else timeout
    try:
        result = sandbox.wait_command(
            started, timeout=effective_timeout, policy=policy)
    except BaseException:
        _unlink_best_effort(log_path)
        raise
    if result is not None:
        _unlink_best_effort(log_path)
        return _render_shell_result(result, policy)

    # 超时：不杀进程，交接给会话的 JobRegistry。
    try:
        job = shell_jobs.attach(
            command, started.proc, log_path, started_at=started.started_at)
    except (RuntimeError, OSError) as exc:
        sandbox.stop_started_command(started)
        _unlink_best_effort(log_path)
        return (f"错误：命令运行超过 {effective_timeout:.1f}s，"
                f"且无法转入后台：{exc}")
    return (
        f"[job {job.job_id} 已在后台继续] 命令运行超过 {effective_timeout:.1f}s，"
        f"进程仍在运行（pid={job.pid}），已自动转入后台，不会随本轮结束终止。\n"
        f"命令：{job.command[:200]}\n"
        f"日志：{shell_jobs.display(job.log_path)}\n"
        f"用 job_poll(\"{job.job_id}\", wait_seconds=…) 查看输出，"
        f"或等待任务完成通知；job_kill(\"{job.job_id}\") 可终止。"
    )


def _render_shell_result(result: sandbox.CommandResult, policy: Policy) -> str:
    if result.denial == "kernel":
        return escalation.render_kernel_denial(result.command, result.output, policy.mode)
    return spill.render(result.as_text(full=True), kind="shell",
                        note=result.command[:60])


def _unlink_best_effort(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
