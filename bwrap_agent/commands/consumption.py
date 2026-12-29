"""消耗台账：把一次任务的会话统计汇总成可读文件和 JSON 明细。

任务完成时由 Daisy ``finalize`` 或 fault-fix runner 调用。输入是根会话
JSONL 日志；模块会按 ``session/start.root_id`` 找到同根的所有子会话，
汇总每个角色/会话的步数、工具调用、耗时、token、预算和结束状态。

用法::

    python3 -m bwrap_agent.commands.consumption record \
        --kind fault-localization --task-id ISSUE-1 \
        --session-log logs/sessions/run.jsonl --output-dir work/ISSUE-1
    python3 -m bwrap_agent.commands.consumption show
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from collections import Counter, OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bwrap_agent import config
from bwrap_agent.commands import stats

SCHEMA_VERSION = 1
ENV_SESSION_LOG = "BWRAP_SESSION_LOG"
ENV_LEDGER = "BWRAP_USAGE_LEDGER"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iter_events(path: Path) -> list[dict]:
    return stats._iter_events(path)


def _read_header(path: Path) -> dict | None:
    """只读会话开头，找到 session/start 头，不把整个日志读进内存。"""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(50), fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("kind") == "session/start":
                    return event
    except OSError:
        return None
    return None


def _resolve_root_id(header: dict | None, path: Path) -> str:
    if not header:
        return path.stem
    return str(header.get("root_id") or header.get("session_id") or path.stem)


def discover_root_sessions(root_log: Path | str) -> list[Path]:
    """返回与根日志同 ``root_id`` 的所有会话日志（含根自身）。"""
    root = Path(root_log).expanduser()
    if not root.is_file():
        raise FileNotFoundError(f"根会话日志不存在：{root}")
    try:
        root = root.resolve()
    except OSError:
        pass
    header = _read_header(root)
    root_id = _resolve_root_id(header, root)
    candidates: set[Path] = {root}
    search_dirs: list[Path] = []
    for directory in (root.parent, Path(config.LOG_DIR) / "sessions"):
        try:
            directory = directory.resolve()
        except OSError:
            directory = directory.absolute()
        if directory not in search_dirs:
            search_dirs.append(directory)
    seen_dirs: set[Path] = set()
    for directory in search_dirs:
        if directory in seen_dirs or not directory.is_dir():
            continue
        seen_dirs.add(directory)
        try:
            paths = list(directory.rglob("*.jsonl"))
        except OSError:
            continue
        for path in paths:
            if path in candidates:
                continue
            child_header = _read_header(path)
            if not child_header:
                continue
            child_root = (
                child_header.get("root_id")
                or child_header.get("session_id")
                or child_header.get("agent_id")
            )
            if child_root == root_id:
                try:
                    candidates.add(path.resolve())
                except OSError:
                    candidates.add(path)
    return sorted(candidates, key=lambda p: (str(p) != str(root), p.as_posix()))


def _session_budget(events: list[dict]) -> dict[str, Any]:
    """汇总本会话各 turn 的预算。

    worker 可能被 root 续跑（多个 turn），每个 turn 有独立预算；把同会话
    各 turn 的预算相加，才能和 ``stats`` 的累计步数/耗时对齐。
    """
    turn_budgets: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for event in events:
        kind = event.get("kind")
        if kind == "turn/start":
            current = {"max_steps": None, "max_seconds": None}
            value = event.get("max_steps")
            if isinstance(value, int) and not isinstance(value, bool):
                current["max_steps"] = value
            turn_budgets.append(current)
        elif kind == "run_start":
            value = event.get("max_steps")
            if isinstance(value, int) and not isinstance(value, bool):
                if current is None:
                    current = {"max_steps": None, "max_seconds": None}
                    turn_budgets.append(current)
                current["max_steps"] = value
            value = event.get("max_seconds")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if current is None:
                    current = {"max_steps": None, "max_seconds": None}
                    turn_budgets.append(current)
                current["max_seconds"] = float(value)
        elif kind == "turn/end":
            current = None
    max_steps_values = [
        b["max_steps"] for b in turn_budgets if b.get("max_steps") is not None
    ]
    max_seconds_values = [
        b["max_seconds"] for b in turn_budgets
        if b.get("max_seconds") is not None
    ]
    return {
        "max_steps": sum(max_steps_values) if max_steps_values else None,
        "max_seconds": sum(max_seconds_values) if max_seconds_values else None,
    }


def _session_summary(path: Path) -> dict[str, Any]:
    row = stats.collect_session_stats(path)
    events = _iter_events(path)
    header = next(
        (event for event in events if event.get("kind") == "session/start"),
        {},
    )
    role = (
        header.get("name")
        or header.get("preset")
        or ("root" if not header.get("depth") else "worker")
    )
    budget = _session_budget(events)
    row["role"] = str(role)
    row["session_id"] = header.get("session_id") or row.get("session_id") or path.stem
    row["agent_id"] = header.get("agent_id")
    row["parent_id"] = header.get("parent_id")
    row["root_id"] = header.get("root_id")
    row["preset"] = header.get("preset")
    row["depth"] = header.get("depth")
    row["budget"] = budget
    row["open"] = bool(row.get("open"))
    row["end_reason"] = row.get("reason") or ("未收口" if row["open"] else "")
    row["budget_end"] = _format_budget_end(row)
    return row


def build_consumption_record(
    root_log: Path | str,
    *,
    kind: str,
    task_id: str,
    title: str = "",
    status: str = "",
    output_dir: Path | str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """解析根会话及所有子会话，构建一个任务的消耗记录。"""
    root_path = Path(root_log).expanduser().resolve()
    paths = discover_root_sessions(root_path)
    sessions = [_session_summary(path) for path in paths]
    # 根放最前，其余按开始时间排序
    root_session = next(
        (s for s in sessions if Path(s["path"]) == root_path),
        sessions[0] if sessions else None,
    )
    sessions.sort(
        key=lambda s: (
            Path(s["path"]) != root_path,
            s.get("started_at") or "",
            s.get("path") or "",
        )
    )
    role_groups: OrderedDict[str, list[dict]] = OrderedDict()
    for session in sessions:
        role_groups.setdefault(session["role"], []).append(session)
    roles: list[dict[str, Any]] = []
    for role, items in role_groups.items():
        budgets = sorted({
            (
                session["budget"].get("max_steps"),
                session["budget"].get("max_seconds"),
            )
            for session in items
        }, key=lambda value: (value[0] is None, value[0] or 0,
                              value[1] is None, value[1] or 0))
        roles.append({
            "role": role,
            "session_count": len(items),
            "steps": sum(int(s.get("steps") or 0) for s in items),
            "tool_calls": sum(int(s.get("tool_calls") or 0) for s in items),
            "elapsed_s": round(sum(float(s.get("elapsed_s") or 0) for s in items), 3),
            "tokens_in": sum(int(s.get("tokens_in") or 0) for s in items),
            "tokens_out": sum(int(s.get("tokens_out") or 0) for s in items),
            "compact_tokens": sum(int(s.get("compact_tokens") or 0) for s in items),
            "budgets": [
                {"max_steps": steps, "max_seconds": seconds}
                for steps, seconds in budgets
            ],
            "end_reasons": dict(Counter(
                s.get("end_reason") or "unknown" for s in items
            )),
            "sessions": [s.get("session_id") for s in items],
        })
    totals = {
        "sessions": len(sessions),
        "steps": sum(int(s.get("steps") or 0) for s in sessions),
        "tool_calls": sum(int(s.get("tool_calls") or 0) for s in sessions),
        "elapsed_s": round(sum(float(s.get("elapsed_s") or 0) for s in sessions), 3),
        "wall_elapsed_s": round(float(root_session.get("elapsed_s") or 0), 3)
        if root_session else 0.0,
        "tokens_in": sum(int(s.get("tokens_in") or 0) for s in sessions),
        "tokens_out": sum(int(s.get("tokens_out") or 0) for s in sessions),
        "compact_tokens": sum(int(s.get("compact_tokens") or 0) for s in sessions),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "recorded_at": _now(),
        "kind": kind,
        "task_id": task_id,
        "title": title,
        "status": status,
        "output_dir": str(Path(output_dir).expanduser()) if output_dir else None,
        "root_log": str(root_path),
        "root_session_id": root_session.get("session_id") if root_session else None,
        "sessions": sessions,
        "roles": roles,
        "totals": totals,
        "extra": extra or {},
    }


def _fmt_seconds(value: Any) -> str:
    if value is None:
        return "-"
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(seconds, 60)
    return f"{int(minutes)}m{remainder:.0f}s"


def _format_budget(budget: dict[str, Any]) -> str:
    steps = budget.get("max_steps")
    seconds = budget.get("max_seconds")
    step_text = f"{steps}步" if steps is not None else "步数不限"
    sec_text = _fmt_seconds(seconds) if seconds is not None else "时长不限"
    return f"{step_text}/{sec_text}"


def _format_budget_end(session: dict[str, Any]) -> str:
    budget = session.get("budget") or {}
    steps = session.get("steps") or 0
    max_steps = budget.get("max_steps")
    elapsed = _fmt_seconds(session.get("elapsed_s"))
    max_seconds = budget.get("max_seconds")
    parts = [
        f"{steps}/{max_steps}步" if max_steps is not None else f"{steps}步",
        f"{elapsed}/{_fmt_seconds(max_seconds)}"
        if max_seconds is not None else elapsed,
    ]
    reason = session.get("end_reason") or "unknown"
    parts.append(f"结束={reason}")
    if session.get("open"):
        parts.append("未收口")
    return "，".join(parts)


def _cell(value: Any) -> str:
    return str(value if value is not None else "-").replace("|", "\\|").replace("\n", " ")


def render_markdown(records: Iterable[dict[str, Any]]) -> str:
    lines: list[str] = []
    for record in records:
        totals = record.get("totals") or {}
        lines.append(
            f"## {record.get('recorded_at', '-')} · "
            f"{record.get('kind', '-')} · {record.get('task_id', '-')} "
            f"{record.get('status', '')}".rstrip()
        )
        if record.get("title"):
            lines.append(f"- 标题：{_cell(record['title'])}")
        lines.append(
            f"- 根会话：`{record.get('root_session_id') or '-'}`；"
            f"日志：`{record.get('root_log') or '-'}`"
        )
        lines.append(
            f"- 总步数：{totals.get('steps', 0)}；工具调用：{totals.get('tool_calls', 0)}；"
            f"token：输入 {totals.get('tokens_in', 0)} / 输出 {totals.get('tokens_out', 0)}"
            f"；压缩摘要 token：{totals.get('compact_tokens', 0)}"
        )
        lines.append(
            f"- 总耗时：根会话 {_fmt_seconds(totals.get('wall_elapsed_s'))}"
            f"（父子合计 {_fmt_seconds(totals.get('elapsed_s'))}，"
            "并行/等待会重叠）"
        )
        lines.append("")
        lines.append("| 角色 | Session 数 | 步数 | 工具调用 | 耗时 | 输入 token | 输出 token | 预算/结束 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
        for role in record.get("roles") or []:
            budget_text = "；".join(
                _format_budget(b) for b in role.get("budgets") or []
            ) or "-"
            ends = "，".join(
                f"{reason}×{count}"
                for reason, count in (role.get("end_reasons") or {}).items()
            )
            effect = " / ".join(x for x in (budget_text, ends) if x)
            lines.append(
                "| " + " | ".join(_cell(x) for x in (
                    role.get("role"),
                    role.get("session_count"),
                    role.get("steps"),
                    role.get("tool_calls"),
                    _fmt_seconds(role.get("elapsed_s")),
                    role.get("tokens_in"),
                    role.get("tokens_out"),
                    effect,
                )) + " |"
            )
        lines.append("")
        lines.append("### 会话明细")
        for session in record.get("sessions") or []:
            lines.append(
                f"- **{_cell(session.get('role'))}** `{_cell(session.get('session_id'))}`"
                f"（{_cell(session.get('preset') or '-')}）："
                f"{_cell(session.get('budget_end'))}；"
                f"日志 `{_cell(session.get('path'))}`"
            )
        extra = record.get("extra") or {}
        if extra.get("report"):
            lines.append(f"- 报告：`{_cell(extra['report'])}`")
        if extra.get("reason"):
            lines.append(f"- 终态原因：{_cell(extra['reason'])}")
        lines.append("")
    if not lines:
        return "# bwrap 任务消耗台账\n\n（暂无记录）\n"
    return "# bwrap 任务消耗台账\n\n" + "\n".join(lines).rstrip() + "\n"


def resolve_ledger_path(explicit: Path | str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    configured = os.environ.get(ENV_LEDGER, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(config.WORK_DIR) / "usage_ledger.jsonl"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_records(ledger: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        lines = ledger.read_text(encoding="utf-8").splitlines()
    except OSError:
        return records
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def record_consumption(
    root_log: Path | str,
    *,
    kind: str,
    task_id: str,
    title: str = "",
    status: str = "",
    output_dir: Path | str | None = None,
    extra: dict[str, Any] | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """构建记录、写 per-task 明细，并追加到全局 JSONL/Markdown 台账。"""
    record = build_consumption_record(
        root_log,
        kind=kind,
        task_id=task_id,
        title=title,
        status=status,
        output_dir=output_dir,
        extra=extra,
    )
    if output_dir:
        out = Path(output_dir).expanduser()
        _write_atomic(
            out / "consumption.json",
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        )
    ledger = resolve_ledger_path(ledger_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ledger.with_name(ledger.name + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        records = _read_records(ledger)
        markdown_path = ledger.with_suffix(".md")
        _write_atomic(markdown_path, render_markdown(records))
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return record


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m bwrap_agent.commands.consumption",
        description="汇总并记录 bwrap 任务的消耗（会话/角色/token/预算）",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser("record", help="记录一个已完成任务的消耗")
    record.add_argument("--kind", required=True)
    record.add_argument("--task-id", required=True)
    record.add_argument("--session-log", required=True)
    record.add_argument("--title", default="")
    record.add_argument("--status", default="")
    record.add_argument("--output-dir", default=None)
    record.add_argument("--ledger", default=None)
    record.add_argument("--extra-json", default=None)
    show = sub.add_parser("show", help="显示消耗台账")
    show.add_argument("--ledger", default=None)
    show.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "record":
        extra = json.loads(args.extra_json) if args.extra_json else None
        record = record_consumption(
            args.session_log,
            kind=args.kind,
            task_id=args.task_id,
            title=args.title,
            status=args.status,
            output_dir=args.output_dir,
            extra=extra if isinstance(extra, dict) else None,
            ledger_path=args.ledger,
        )
        print(json.dumps({
            "ok": True,
            "task_id": record["task_id"],
            "ledger": str(resolve_ledger_path(args.ledger)),
            "markdown": str(resolve_ledger_path(args.ledger).with_suffix(".md")),
            "totals": record["totals"],
        }, ensure_ascii=False, indent=2))
        return 0
    ledger = resolve_ledger_path(args.ledger)
    records = _read_records(ledger)
    if args.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(records), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
