"""按天清理旧运行态日志。

`logs/` 下三类产物都是 ``<类别>/<YYYY-MM-DD>/<文件>`` 的日期目录布局，同一套规则
即可覆盖：

* ``sessions/``：会话事件流 ``<session_id>.jsonl``；
* ``spill/``：大输出落盘 ``<时分秒>-<序号>-<kind>.txt``；
* ``jobs/``：后台任务 stdout/stderr ``<时分秒>-<序号>.log``。

本模块只认日期目录，要求目录名严格是 ``YYYY-MM-DD``，其它文件一概不碰。
默认是干跑（dry-run）：只报告将删除什么，确认后加 ``--delete``。

用法::

    python3 -m bwrap_agent.commands.retention               # 干跑（默认保留 4 天）
    python3 -m bwrap_agent.commands.retention --delete      # 真删
    python3 -m bwrap_agent.commands.retention --days 7 --delete
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from bwrap_agent import config

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 参与清理的类别；顺序决定输出顺序。
CATEGORIES = ("sessions", "spill", "jobs")

DEFAULT_DAYS = 4


def plan_cleanup(log_dir, *, days: int = DEFAULT_DAYS,
                 now: datetime | None = None) -> list[Path]:
    """返回早于 ``days`` 天的日期目录（按类别、日期升序）。"""
    if days < 1:
        raise ValueError("--days 必须大于等于 1")

    cutoff = (now or datetime.now()).date() - timedelta(days=days)
    out: list[Path] = []
    for category in CATEGORIES:
        root = Path(log_dir) / category
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            if not d.is_dir() or not DAY_RE.match(d.name):
                continue
            try:
                day = date.fromisoformat(d.name)
            except ValueError:
                continue
            if day < cutoff:
                out.append(d)
    return out


def stats_cleanup(dirs: list[Path]) -> tuple[int, int]:
    """(文件数, 总字节数)。"""
    files = 0
    size = 0
    for d in dirs:
        for f in d.iterdir():
            if f.is_file() and not f.is_symlink():
                files += 1
                size += f.stat().st_size
    return files, size


def apply_cleanup(dirs: list[Path], *, log_dir=None) -> int:
    """删除目录；log_dir 给定时顺手清理指向已删目录的 latest 软链。"""
    removed = 0
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            removed += 1
    if log_dir is not None:
        link = Path(log_dir) / "latest.jsonl"
        try:
            if link.is_symlink() and not link.exists():
                link.unlink()
        except OSError:
            pass
    return removed


def _describe(path: Path, log_dir: Path) -> str:
    try:
        return path.relative_to(log_dir).as_posix()
    except ValueError:
        return str(path)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="python3 -m bwrap_agent.commands.retention",
        description="按天清理旧运行态日志（sessions/spill/jobs，默认干跑）",
    )
    p.add_argument("--log-dir", default=str(config.LOG_DIR),
                   help="日志目录（默认项目根目录下的 logs）")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"保留最近多少天（默认 {DEFAULT_DAYS}）")
    p.add_argument("--delete", action="store_true", help="真正删除；不加则只打印")
    options = p.parse_args(argv)

    try:
        dirs = plan_cleanup(options.log_dir, days=options.days)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2
    if not dirs:
        print(f"没有需要清理的日志目录（保留最近 {options.days} 天）")
        return 0

    log_dir = Path(options.log_dir)
    files, size = stats_cleanup(dirs)
    print(f"将清理 {len(dirs)} 个日期目录、{files} 个文件、{size / 1024:.1f} KB：")
    for d in dirs:
        print(f"  {_describe(d, log_dir)}")
    if not options.delete:
        print("（dry-run 干跑，未删除；确认后加 --delete）")
        return 0
    removed = apply_cleanup(dirs, log_dir=options.log_dir)
    print(f"已删除 {removed} 个目录")
    return 0


if __name__ == "__main__":
    sys.exit(main())
