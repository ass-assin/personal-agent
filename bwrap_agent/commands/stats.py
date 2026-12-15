"""会话统计：只读事件日志，不写任何东西。

回答两个问题：

1. 一共有哪些会话、每个会话多大、跑了几轮、最后怎么结束的；
2. 某个会话里每一轮用了几步、调了多少工具、失败几次、重试/审批几次、耗时多少。

设计约束：**纯读**。直接解析 JSONL 行，不依赖 `session.load()` 的恢复语义，
也不产生任何事件；日志缺字段、混入 legacy 事件都不会中断统计。

用法：

    python3 -m bwrap_agent.commands.stats                  # 列出最近的会话
    python3 -m bwrap_agent.commands.stats --limit 20
    python3 -m bwrap_agent.commands.stats --session 1      # 最近 1 个会话的每轮明细
    python3 -m bwrap_agent.commands.stats --session logs/sessions/2026-12-10/xxx.jsonl
    python3 -m bwrap_agent.commands.stats --json           # 机器可读
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    # 允许直接执行本文件（例如在 commands/ 目录下 python3 stats.py）。
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bwrap_agent import config
from bwrap_agent.session import runlog

# 与 session.session.WRITE_TOOLS 保持一致；这里刻意不 import session.session，
# 让统计模块只依赖文件格式，不依赖恢复逻辑。
WRITE_TOOLS = frozenset({"write_file", "edit_file", "run_shell"})


def _iter_events(path: Path) -> list[dict]:
    events = []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return events
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _as_number(event: dict, key: str, default=0):
    value = event.get(key)
    return value if isinstance(value, (int, float)) else default


def collect_turn_stats(events: list[dict]) -> list[dict]:
    """把事件切成 turn，返回每个 turn 的统计（按出现顺序）。"""
    turns: list[dict] = []
    current: dict | None = None
    for event in events:
        kind = event.get("kind")
        if kind == "turn/start":
            current = _empty_turn_row(event)
            current["turn"] = event.get("turn") or (len(turns) + 1)
            turns.append(current)
            continue
        if current is None:
            continue  # header / run_start / 不属于任何 turn 的诊断事件
        _accumulate_event(current, event)
    _mark_unclosed_turns(turns, events)
    return turns


def _empty_turn_row(event: dict) -> dict:
    return {
        "turn": event.get("turn"),
        "turn_id": event.get("turn_id") or "",
        "task": event.get("task") or "",
        "mode": event.get("mode") or "",
        "started_at": event.get("ts") or "",
        "ended_at": "",
        "reason": "",
        "steps": 0,
        "steps_run": 0,
        "tool_calls": 0,
        "tool_results": 0,
        "tool_errors": 0,
        "tool_aborted": 0,
        "writes": 0,
        "retries": 0,
        "approvals_asked": 0,
        "approvals_granted": 0,
        "approvals_denied": 0,
        "denials": 0,
        "denial_kinds": {},
        "escalations": {},
        "notices": 0,
        "compactions": 0,
        "compact_tokens": 0,   # 写摘要那次调用自己花掉的 token
        "batches": 0,
        "parallel_calls": 0,
        "elapsed_s": None,
        "n_messages": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "closed": False,
    }


def _accumulate_event(row: dict, event: dict) -> None:
    """把一个事件累加到当前 turn 的统计里。"""
    kind = event.get("kind")
    if kind in ("step/start", "step_start"):
        row["steps_run"] += 1
    elif kind == "step/end":
        row["steps"] = max(row["steps"], _as_number(event, "step"))
        row["n_messages"] = max(row["n_messages"], _as_number(event, "n_messages"))
    elif kind in ("tool/result", "tool_result"):
        _accumulate_tool_result(row, event)
    elif kind == "tool/call":
        row["tool_calls"] += 1
    elif kind == "llm_retry":
        row["retries"] += 1
    elif kind in ("approval/asked", "approval/decided"):
        _accumulate_approval(row, event)
    elif kind == "notice":
        row["notices"] += 1
    elif kind == "compaction":
        row["compactions"] += 1
        row["compact_tokens"] += _as_number(event, "summary_tokens")
    elif kind == "parallel_batch":
        row["batches"] += 1
        row["parallel_calls"] += _as_number(event, "size")
    elif kind == "llm_response":
        _accumulate_usage(row, event)
    elif kind == "turn/end":
        _accumulate_turn_end(row, event)


def _accumulate_tool_result(row: dict, event: dict) -> None:
    row["tool_results"] += 1
    if event.get("aborted"):
        # 中断占位：工具没失败，是我们没等到结果，别算进「错」
        row["tool_aborted"] += 1
    elif event.get("denial"):
        # 被拒是一次明确的结果（有单独的「拒」列），别混进「错」里
        pass
    elif event.get("ok") is False:
        row["tool_errors"] += 1
    if event.get("name") in WRITE_TOOLS:
        row["writes"] += 1
    _accumulate_denial(row, event)


def _accumulate_denial(row: dict, event: dict) -> None:
    """拒绝与升权分开计：被拒不等于失败，升权失败也不等于工具失败。"""
    kind = event.get("denial")
    if kind:
        row["denials"] += 1
        row["denial_kinds"][kind] = row["denial_kinds"].get(kind, 0) + 1
    escalation_kind = event.get("escalation")
    if escalation_kind:
        row["escalations"][escalation_kind] = row["escalations"].get(escalation_kind, 0) + 1


def _accumulate_approval(row: dict, event: dict) -> None:
    if event.get("kind") == "approval/asked":
        row["approvals_asked"] += 1
        return
    decision = event.get("decision") or ""
    if decision == "granted":
        row["approvals_granted"] += 1
    elif decision == "denied":
        row["approvals_denied"] += 1


def _accumulate_usage(row: dict, event: dict) -> None:
    usage = event.get("usage") or {}
    if isinstance(usage, dict):
        row["tokens_in"] += _as_number(usage, "prompt_tokens")
        row["tokens_out"] += _as_number(usage, "completion_tokens")


def _accumulate_turn_end(row: dict, event: dict) -> None:
    row["ended_at"] = event.get("ts") or ""
    row["reason"] = event.get("reason") or ""
    row["steps"] = max(row["steps"], _as_number(event, "steps"))
    if _as_number(event, "steps_run"):
        row["steps_run"] = max(row["steps_run"], _as_number(event, "steps_run"))
    elapsed = event.get("elapsed_s")
    row["elapsed_s"] = elapsed if isinstance(elapsed, (int, float)) else None
    row["closed"] = True


def _mark_unclosed_turns(turns: list[dict], events: list[dict]) -> None:
    """没有 turn/end 的 turn 是「进行中/没收口」：用最后一条事件的时间兜底。"""
    last_ts = ""
    for event in events:
        if event.get("ts"):
            last_ts = event["ts"]
    for row in turns:
        if not row["closed"]:
            row["ended_at"] = last_ts
            row["reason"] = row["reason"] or "未收口"


def collect_session_stats(path: Path) -> dict:
    events = _iter_events(path)
    turns = collect_turn_stats(events)
    header = next((event for event in events if event.get("kind") == "session/start"), {})
    first_ts = events[0].get("ts", "") if events else ""
    last_ts = events[-1].get("ts", "") if events else ""
    return {
        "session_id": header.get("session_id") or path.stem,
        "path": str(path),
        "size_bytes": path.stat().st_size if path.exists() else 0,
        "mtime": path.stat().st_mtime_ns if path.exists() else 0,
        "started_at": first_ts,
        "ended_at": last_ts,
        "events": len(events),
        "turns": turns,
        "turns_count": len(turns),
        "steps": sum(t["steps_run"] for t in turns),
        "tool_calls": sum(t["tool_calls"] for t in turns),
        "tool_results": sum(t["tool_results"] for t in turns),
        "tool_errors": sum(t["tool_errors"] for t in turns),
        "tool_aborted": sum(t["tool_aborted"] for t in turns),
        "retries": sum(t["retries"] for t in turns),
        "approvals": sum(t["approvals_asked"] for t in turns),
        "denials": sum(t["denials"] for t in turns),
        "denial_kinds": _merge_counts(t["denial_kinds"] for t in turns),
        "escalations": _merge_counts(t["escalations"] for t in turns),
        "compactions": sum(t["compactions"] for t in turns),
        "compact_tokens": sum(t["compact_tokens"] for t in turns),
        "batches": sum(t["batches"] for t in turns),
        "parallel_calls": sum(t["parallel_calls"] for t in turns),
        "elapsed_s": sum(t["elapsed_s"] or 0 for t in turns),
        "reason": turns[-1]["reason"] if turns else ("" if events else "空文件"),
        "open": bool(turns) and not turns[-1]["closed"],
        "tokens_in": sum(t["tokens_in"] for t in turns),
        "tokens_out": sum(t["tokens_out"] for t in turns),
    }


def _merge_counts(rows) -> dict[str, int]:
    merged: dict[str, int] = {}
    for row in rows:
        for key, value in row.items():
            merged[key] = merged.get(key, 0) + value
    return merged


def collect_session_rows(log_dir: Path | str) -> list[dict]:
    """按时间倒序返回目录下所有会话的统计。目录不存在时返回空列表。"""
    log_dir = Path(log_dir)
    if not log_dir.exists():
        return []
    rows = [collect_session_stats(p) for p in runlog.list_sessions(log_dir)]
    rows.sort(key=lambda r: (r["ended_at"], r["mtime"], r["path"]), reverse=True)
    return rows


def _clip_line(text: str, width: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= width:
        return text
    return text[: max(1, width - 1)] + "…"


def _format_elapsed(seconds) -> str:
    if not seconds:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}K"
    return f"{size / 1024 / 1024:.1f}M"


def format_sessions(rows: list[dict], *, limit: int | None = None) -> str:
    if not rows:
        return "（没有会话）"
    if limit:
        rows = rows[:limit]
    lines = []
    for row in rows:
        flag = ""
        if row["open"]:
            flag = " [未收口]"
        elif row["reason"] not in ("completed", ""):
            flag = f" [{row['reason']}]"
        tools = row["tool_calls"] or row["tool_results"]
        lines.append(
            f"{row['session_id']}  {row['turns_count']}轮 {row['steps']}步 "
            f"{tools}工具 {row['tool_errors']}错 {row['retries']}重试 "
            f"{row['approvals']}审批 {_format_elapsed(row['elapsed_s'])} "
            f"{_format_size(row['size_bytes'])}{flag}"
        )
        lines.append(f"    {row['path']}")
    return "\n".join(lines)


def format_turns(row: dict) -> str:
    lines = [
        f"会话：{row['session_id']}",
        f"文件：{row['path']}  （{_format_size(row['size_bytes'])}，{row['events']} 条事件）",
        f"时间：{row['started_at']} → {row['ended_at']}   结束原因：{row['reason']}"
        + ("（未收口）" if row["open"] else ""),
    ]
    if not row["turns"]:
        lines.append("（没有 turn 事件）")
        return "\n".join(lines)
    header = (
        f"  {'#':>2}  {'任务':<28} {'步':>3} {'工具':>4} {'错':>3} "
        f"{'重试':>3} {'审批':>3} {'拒':>3} {'压缩':>3} {'并发':>3} {'耗时':>7}  结束"
    )
    lines.append(header)
    for t in row["turns"]:
        task = _clip_line(t["task"], 28)
        reason = t["reason"] or "未收口"
        lines.append(
            f"  {t['turn']:>2}  {task:<28} {t['steps_run']:>3} {t['tool_calls']:>4} "
            f"{t['tool_errors']:>3} {t['retries']:>3} {t['approvals_asked']:>3} "
            f"{t['denials']:>3} {t['compactions']:>3} {t['batches']:>3} "
            f"{_format_elapsed(t['elapsed_s']):>7}  {reason}"
        )
    for line in _format_denial_lines(row):
        lines.append(line)
    if row["parallel_calls"]:
        lines.append(f"  并发：{row['batches']} 批 / {row['parallel_calls']} 个调用")
    if row["tool_aborted"]:
        lines.append(f"  中断占位：{row['tool_aborted']} 条 tool/result 是中断时补的")
    if row["compact_tokens"]:
        lines.append(
            f"  压缩：{row['compactions']} 次，写摘要花掉 {row['compact_tokens']:,} tokens")
    if row["tokens_in"]:
        lines.append(f"  token：入 {row['tokens_in']:,} / 出 {row['tokens_out']:,}")
    return "\n".join(lines)


def _format_denial_lines(row: dict) -> list[str]:
    """拒绝来源与升权结果分开列：一眼看出是 fence 拦住还是内核拦住。"""
    lines = []
    if row["denials"]:
        parts = " / ".join(f"{k} {v}" for k, v in sorted(row["denial_kinds"].items()))
        lines.append(f"  拒绝：{row['denials']} 次（{parts}）")
    if row["escalations"]:
        parts = " / ".join(f"{k} {v}" for k, v in sorted(row["escalations"].items()))
        lines.append(f"  升权：{parts}")
    return lines


def _resolve_session_path(log_dir: Path, target: str) -> Path:
    path = Path(target)
    if path.exists() and path.is_file():
        return path
    if path.exists() and path.is_dir():
        return runlog.latest_session(path) or (_ for _ in ()).throw(FileNotFoundError(target))
    if target.isdigit():
        sessions = runlog.list_sessions(log_dir)
        index = int(target)
        if 1 <= index <= len(sessions):
            return sessions[-index]
        raise FileNotFoundError(f"没有第 {target} 近的会话（共 {len(sessions)} 个）")
    raise FileNotFoundError(f"找不到会话：{target}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="stats", description="会话与 turn 统计（只读日志，不产生任何事件）"
    )
    parser.add_argument("--log-dir", default=str(config.LOG_DIR),
                        help="日志根目录（默认项目根目录下的 logs）")
    parser.add_argument(
        "--session",
        default=None,
        metavar="N|路径",
        help="1 = 最近一个会话；也可给 .jsonl 路径或目录",
    )
    parser.add_argument("--limit", type=int, default=10, help="列表最多显示几个（默认 10）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    log_dir = Path(args.log_dir)

    if args.session:
        try:
            path = _resolve_session_path(log_dir, args.session)
        except FileNotFoundError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        row = collect_session_stats(path)
        print(json.dumps(row, ensure_ascii=False, indent=2) if args.json else format_turns(row))
        return 0

    rows = collect_session_rows(log_dir)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print(f"（{log_dir} 下没有会话文件）")
        return 0
    print(format_sessions(rows, limit=args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
