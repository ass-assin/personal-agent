"""后台任务工具实现。"""

from __future__ import annotations

from .. import jobs as jobs_mod
from ..policy import Policy

def job_start(policy: Policy, jobs: jobs_mod.JobRegistry, command: str) -> str:
    try:
        job = jobs.start(policy, command)
    except RuntimeError as exc:
        return f"错误：{exc}"
    return (f"[job {job.job_id} 已启动] pid={job.pid} 日志 {jobs.display(job.log_path)}\n"
            f"命令：{job.command[:200]}\n"
            f"用 job_poll(\"{job.job_id}\") 看输出，job_kill(\"{job.job_id}\") 终止；"
            "本 turn 结束时它会被自动清理。")


def job_poll(policy: Policy, jobs: jobs_mod.JobRegistry, job_id: str = "") -> str:
    job_id = str(job_id or "").strip()
    if not job_id:
        return _render_jobs(jobs)
    job = jobs.get(job_id)
    if job is None:
        return f"错误：没有 job {job_id}（现有：{_job_ids(jobs) or '无'}）"
    return jobs.poll(job)


def job_kill(policy: Policy, jobs: jobs_mod.JobRegistry, job_id: str) -> str:
    job = jobs.get(job_id)
    if job is None:
        return f"错误：没有 job {job_id}（现有：{_job_ids(jobs) or '无'}）"
    return jobs.kill(job)


def _job_ids(jobs: jobs_mod.JobRegistry) -> str:
    return ", ".join(job.job_id for job in jobs.all())


def _render_jobs(jobs: jobs_mod.JobRegistry) -> str:
    items = jobs.all()
    if not items:
        return "[后台任务] 没有任务。用 job_start 起一条命令。"
    running = sum(1 for job in items if job.running)
    lines = [f"[后台任务 {len(items)} 个：{running} 运行中 / {len(items) - running} 已退出]"]
    for job in items:
        state = "运行中" if job.running else f"退出码 {job.exit_code}"
        lines.append(f"  {job.job_id}  {state:<10} {job.elapsed():5.1f}s  "
                     f"{jobs.display(job.log_path)}  {job.command[:60]}")
    return "\n".join(lines)
