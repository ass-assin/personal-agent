"""按天清理旧会话日志。

会话文件布局：``logs/sessions/<日期>/<session_id>.jsonl``。
本模块只认日期目录，要求目录名严格是 ``YYYY-MM-DD``，其它文件一概不碰。
默认是干跑（dry-run）：只报告将删除什么，确认后加 ``--delete``。

用法::

    python3 -m bwrap_agent.commands.retention --days 30            # 干跑
    python3 -m bwrap_agent.commands.retention --days 30 --delete   # 真删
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


def plan_cleanup(log_dir, *, days: int, now: datetime | None = None) -> list[Path]:
    """返回早于 ``days`` 天的日期目录（按日期升序）。"""
    if days < 1:
        raise ValueError("--days 必须大于等于 1")
    root = Path(log_dir) / "sessions"
    if not root.is_dir():
        return []
    cutoff = (now or datetime.now()).date() - timedelta(days=days)
    out: list[Path] = []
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


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="python3 -m bwrap_agent.commands.retention",
        description="按天清理旧会话日志（默认干跑）",
    )
    p.add_argument("--log-dir", default=str(config.LOG_DIR),
                   help="日志目录（默认项目根目录下的 logs）")
    p.add_argument("--days", type=int, default=30, help="保留最近多少天（默认 30）")
    p.add_argument("--delete", action="store_true", help="真正删除；不加则只打印")
    options = p.parse_args(argv)

    try:
        dirs = plan_cleanup(options.log_dir, days=options.days)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2
    if not dirs:
        print(f"没有需要清理的会话目录（保留最近 {options.days} 天）")
        return 0

    files, size = stats_cleanup(dirs)
    print(f"将清理 {len(dirs)} 个日期目录、{files} 个文件、{size / 1024:.1f} KB：")
    for d in dirs:
        print(f"  {d}")
    if not options.delete:
        print("（dry-run 干跑，未删除；确认后加 --delete）")
        return 0
    removed = apply_cleanup(dirs, log_dir=options.log_dir)
    print(f"已删除 {removed} 个目录")
    return 0


if __name__ == "__main__":
    sys.exit(main())
