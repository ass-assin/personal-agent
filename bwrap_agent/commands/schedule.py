"""定时任务命令行入口：管理任务表、手动 tick 与启动 daemon。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .. import config
from ..core.isolation.policy import build_policy
from ..scheduler.runtime import SchedulerAlreadyRunning, SchedulerRuntime
from ..scheduler.store import SchedulerStore


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _load_json(value: str, label: str) -> Any:
    text = value
    if value.startswith("@"):
        path = Path(value[1:]).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"读取 {label} 文件失败：{exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} 不是合法 JSON：{exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bwrap_agent schedule",
                                     description="管理定时任务")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="列出定时任务")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("view", help="查看一个任务及最近历史")
    p.add_argument("schedule_id")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("create", help="创建定时任务")
    p.add_argument("--title", required=True)
    p.add_argument("--prompt", required=True)
    p.add_argument("--schedule", required=True,
                   help="计划 JSON 或 @文件，如 '{\"kind\":\"every\",\"every_seconds\":3600}'")
    p.add_argument("--target", choices=["session", "new", "new_once"], default="session")
    p.add_argument("--session-id", default=None,
                   help="target=session 时的目标会话（默认当前会话）")
    p.add_argument("--runner", choices=["fault_fix", "agent"], default="fault_fix")
    p.add_argument("--task-mode", choices=["generic", "investigate", "fix"], default="fix")
    p.add_argument("--max-steps", type=int, default=None,
                   help="每 turn 最大步数，0 不限")
    p.add_argument("--max-rounds", type=int, default=3,
                   help="fault_fix 最大总轮数（含首次）")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("edit", help="修改定时任务")
    p.add_argument("schedule_id")
    p.add_argument("--expected-updated-at", required=True,
                   help="schedule view 返回的最新 updated_at")
    p.add_argument("--title", default=None)
    p.add_argument("--prompt", default=None)
    p.add_argument("--schedule", default=None, help="计划 JSON 或 @文件")
    p.add_argument("--target", choices=["session", "new", "new_once"], default=None)
    p.add_argument("--session-id", default=None)
    p.add_argument("--runner", choices=["fault_fix", "agent"], default=None)
    p.add_argument("--task-mode", choices=["generic", "investigate", "fix"], default=None)
    p.add_argument("--max-steps", type=int, default=None)
    p.add_argument("--max-rounds", type=int, default=None)
    enabled = p.add_mutually_exclusive_group()
    enabled.add_argument("--enable", dest="enabled", action="store_true")
    enabled.add_argument("--disable", dest="enabled", action="store_false")
    p.set_defaults(enabled=None)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("enable", help="启用任务")
    p.add_argument("schedule_id")
    p = sub.add_parser("disable", help="停用任务")
    p.add_argument("schedule_id")

    p = sub.add_parser("delete", help="删除任务")
    p.add_argument("schedule_id")
    p.add_argument("--expected-updated-at", default=None)

    p = sub.add_parser("tick", help="立即检查并执行一次到期任务")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-mcp", action="store_true")
    p.add_argument("--mcp-config", default=None)
    p.add_argument("--mode", default="workspace-write",
                   choices=["read-only", "workspace-write", "danger-full-access"])

    p = sub.add_parser("run", help="启动定时任务 daemon（前台）")
    p.add_argument("--interval", type=float, default=5.0, help="轮询间隔秒数（默认 5）")
    p.add_argument("--max-iterations", type=int, default=None,
                   help="最多轮询次数（测试/调试用）")
    p.add_argument("--no-mcp", action="store_true")
    p.add_argument("--mcp-config", default=None)
    p.add_argument("--mode", default="workspace-write",
                   choices=["read-only", "workspace-write", "danger-full-access"])
    return parser


def _runtime_from_args(args: argparse.Namespace) -> SchedulerRuntime:
    return SchedulerRuntime(
        policy=build_policy(args.mode),
        verbose=True,
        mcp_config=getattr(args, "mcp_config", None),
        no_mcp=bool(getattr(args, "no_mcp", False)),
    )


def _fmt_task_row(task: dict) -> str:
    state = "on" if task.get("enabled") else "off"
    nxt = task.get("next_run_at") or "-"
    last = task.get("last_status") or "-"
    target = task.get("target") or "session"
    sid = task.get("session_id") or "-"
    return (
        f"{task.get('schedule_id')}  [{state}]  {task.get('title')}  "
        f"target={target}:{sid}  next={nxt}  last={last}"
    )


def main(argv: list[str] | None = None) -> int:
    config.load_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    store = SchedulerStore()
    try:
        if args.command == "list":
            tasks = store.list_tasks()
            if args.json:
                _print_json({"tasks": tasks, "count": len(tasks)})
            else:
                print(f"定时任务：{len(tasks)}")
                for task in tasks:
                    print(_fmt_task_row(task))
            return 0
        if args.command == "view":
            task = store.get(args.schedule_id)
            if task is None:
                print(f"错误：没有这个 schedule_id：{args.schedule_id}", file=sys.stderr)
                return 2
            history = [h for h in store.history(limit=200)
                       if h.get("schedule_id") == args.schedule_id][-20:]
            if args.json:
                _print_json({"task": task, "history": history})
            else:
                print(json.dumps(task, ensure_ascii=False, indent=2))
                if history:
                    print("最近历史：")
                    for entry in history:
                        print(json.dumps(entry, ensure_ascii=False))
            return 0
        if args.command == "create":
            schedule = _load_json(args.schedule, "schedule")
            session_id = args.session_id
            if args.target == "session" and not session_id:
                print("错误：target=session 时必须提供 --session-id", file=sys.stderr)
                return 2
            task = store.create(
                title=args.title,
                prompt=args.prompt,
                schedule=schedule,
                target=args.target,
                session_id=session_id,
                runner=args.runner,
                task_mode=args.task_mode,
                max_steps=config.MAX_STEPS if args.max_steps is None else args.max_steps,
                max_rounds=args.max_rounds,
            )
            _print_json({"task": task})
            return 0
        if args.command == "edit":
            changes: dict[str, Any] = {}
            if args.title is not None:
                changes["title"] = args.title
            if args.prompt is not None:
                changes["prompt"] = args.prompt
            if args.schedule is not None:
                changes["schedule"] = _load_json(args.schedule, "schedule")
            if args.target is not None:
                changes["target"] = args.target
            if args.session_id is not None:
                changes["session_id"] = args.session_id
            if args.enabled is not None:
                changes["enabled"] = args.enabled
            if args.runner is not None:
                changes["runner"] = args.runner
            if args.task_mode is not None:
                changes["task_mode"] = args.task_mode
            if args.max_steps is not None:
                changes["max_steps"] = args.max_steps
            if args.max_rounds is not None:
                changes["max_rounds"] = args.max_rounds
            if not changes:
                print("错误：至少提供一个要修改的字段", file=sys.stderr)
                return 2
            task = store.update(
                args.schedule_id,
                expected_updated_at=args.expected_updated_at,
                **changes,
            )
            _print_json({"task": task})
            return 0
        if args.command in ("enable", "disable"):
            task = store.get(args.schedule_id)
            if task is None:
                print(f"错误：没有这个 schedule_id：{args.schedule_id}", file=sys.stderr)
                return 2
            updated = store.update(
                args.schedule_id,
                expected_updated_at=task["updated_at"],
                enabled=(args.command == "enable"),
            )
            _print_json({"task": updated})
            return 0
        if args.command == "delete":
            removed = store.delete(
                args.schedule_id,
                expected_updated_at=args.expected_updated_at,
            )
            _print_json({"deleted": removed})
            return 0
        if args.command == "tick":
            runtime = _runtime_from_args(args)
            results = runtime.tick()
            if args.json:
                _print_json(results)
            elif not results:
                print("没有到期任务")
            return 0
        if args.command == "run":
            runtime = _runtime_from_args(args)
            return runtime.run_forever(
                poll_seconds=args.interval,
                max_iterations=args.max_iterations,
            )
    except SchedulerAlreadyRunning as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
