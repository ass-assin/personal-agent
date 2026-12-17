"""后台任务工具实现。"""

from __future__ import annotations

from ..runtime import jobs as jobs_mod
from ..isolation.policy import Policy

def job_start(policy: Policy, jobs: jobs_mod.JobRegistry, command: str) -> str:
    try:
        job = jobs.start(policy, command)
    except RuntimeError as exc:
        return f"错误：{exc}"
    return (f"[job {job.job_id} 已启动] pid={job.pid} 日志 {jobs.display(job.log_path)}\n"
            f"命令：{job.command[:200]}\n"
            f"用 job_poll(\"{job.job_id}\") 看输出，job_kill(\"{job.job_id}\") 终止；"
            "任务属于当前会话，跨 turn 继续运行，完成时会自动通知。")


def job_poll(policy: Policy, jobs: jobs_mod.JobRegistry, job_id: str = "",
             wait_seconds: float = 0) -> str:
    job_id = str(job_id or "").strip()
    if not job_id:
        return _render_jobs(jobs)
    job = jobs.get(job_id)
    if job is None:
        return f"错误：没有 job {job_id}（现有：{_job_ids(jobs) or '无'}）"
    if wait_seconds is None:
        wait_seconds = 0
    try:
        wait_seconds = float(wait_seconds)
    except (TypeError, ValueError):
        return "错误：wait_seconds 必须是数字（0-60 秒）"
    if wait_seconds < 0:
        return "错误：wait_seconds 不能是负数"
    if wait_seconds > 60:
        wait_seconds = 60.0
    if wait_seconds > 0:
        jobs.wait(job, wait_seconds)
    return jobs.poll(job)


def job_kill(policy: Policy, jobs: jobs_mod.JobRegistry, job_id: str) -> str:
    job = jobs.get(job_id)
    if job is None:
        return f"错误：没有 job {job_id}（现有：{_job_ids(jobs) or '无'}）"
    return jobs.kill(job)


def _job_ids(jobs: jobs_mod.JobRegistry) -> str:
    return ", ".join(job.job_id for job in jobs.all())


def _render_jobs(jobs: jobs_mod.JobRegistry) -> str:
    return jobs.render_jobs()
