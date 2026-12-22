"""logview 命令行入口、会话选择与搜索/导出。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import textwrap
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from bwrap_agent import config
from bwrap_agent.session import runlog, session
from bwrap_agent.ui.color import (
    BLUE, BOLD, CYAN, DIM, GRAY, GREEN, MAGENTA, Palette, RED, RESET, YELLOW,
)

from .constants import ARGS_PREVIEW, CONTENT_PREVIEW, WIDTH
from .highlight import _detect_color_mode, highlight_json
from .render import _color_for_kind, _detail_tool_result, render_event
from .stream import _emit_event_line, _follow, _iter_raw_event_lines, _event_matches_filters, _resync, _wait_for_file


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="彩色查看 JSONL 事件日志")
    ap.add_argument("path", nargs="?", default=str(config.LOG_DIR),
                    help="日志文件/目录，'-' 表示 stdin（默认 logs/）")
    ap.add_argument("--all", action="store_true",
                    help="显示该会话的所有 turn（默认只看最后一个；不跨会话，跨会话用 --session）")
    ap.add_argument("--session", metavar="N|路径", default="",
                    help="指定会话：序号（1 = 最近写入的那个，可用 --list 查）或会话文件")
    ap.add_argument("--list", action="store_true", help="列出所有会话（按最近写入排序）")
    ap.add_argument("--step", type=int, default=None, help="只看某一步")
    ap.add_argument("--kind", default="", help="只看这些事件类型，逗号分隔")
    ap.add_argument("--tail", type=int, default=0, help="只看最后 N 条事件")
    ap.add_argument("--grep", metavar="KEYWORD", default="",
                    help="跨会话搜索关键词（配合 --since/--until 按日期过滤）")
    ap.add_argument("--since", metavar="YYYY-MM-DD", default="",
                    help="只搜索/查看该日期之后写入的会话")
    ap.add_argument("--until", metavar="YYYY-MM-DD", default="",
                    help="只搜索/查看该日期之前写入的会话")
    ap.add_argument("-o", "--export", metavar="FILE", default="",
                    help="把会话导出为 Markdown（FILE 为 - 时写到 stdout）")
    ap.add_argument("-f", "--follow", action="store_true", help="跟随写入")
    ap.add_argument("--json", action="store_true",
                    help="保持原始 JSON 行不变，只做语法高亮（log 内容仍是 JSON）")
    ap.add_argument("--color", choices=["auto", "always", "never"], default="auto")
    ap.add_argument("--check", action="store_true",
                    help="校验事件链不变量（turn/end、step 配对、tool 配对、resumed_from）")
    return ap


def main(argv: list[str] | None = None) -> int:
    options = _build_parser().parse_args(argv)
    palette = Palette(sys.stdout, options.color if options.color != "auto" else _detect_color_mode())
    if options.list:
        return _show_list(options.path, palette)
    if options.grep:
        return _run_search(options, palette)
    if options.export:
        return _run_export(options, palette)
    path = None if options.path == "-" else _pick_session(options, Path(options.path))
    if options.check:
        return _show_check(str(path) if path is not None else options.path)
    if options.path == "-":
        for line in sys.stdin:
            _emit_event_line(line, palette, options)
        return 0
    if path.is_dir():
        runlog.refresh_latest(path)      # latest.jsonl 只是缓存，读之前顺手修正
    if options.follow:
        return _follow_target(path, palette, options)
    if options.json:
        return _show_json(path, palette, options)
    return _show_events(path, palette, options)


def _log_dir_of(path: Path) -> Path:
    """从一个文件/目录推出日志根（<log_dir>/sessions/...）。"""
    if path.is_dir():
        return path
    return runlog.log_dir_of_session(path) or path.parent


def _sessions_newest_first(log_dir: Path) -> list[Path]:
    sessions = runlog.list_sessions(log_dir)
    return sorted(sessions, key=lambda p: p.stat().st_mtime, reverse=True)


def _pick_session(options, path: Path) -> Path:
    """--session 选会话：1 = 最近写入的；也接受文件路径或目录。"""
    sel = (getattr(options, "session", "") or "").strip()
    if not sel:
        return path
    cand = Path(sel).expanduser()
    if cand.suffix == ".jsonl" or cand.is_file() or cand.is_dir():
        return cand
    try:
        idx = int(sel)
    except ValueError:
        raise SystemExit(f"--session 需要序号或会话文件路径，收到：{sel}")
    sessions = _sessions_newest_first(_log_dir_of(path))
    if not 1 <= idx <= len(sessions):
        raise SystemExit(f"--session {idx} 超出范围（共 {len(sessions)} 个会话），用 --list 查看。")
    return sessions[idx - 1]


def _parse_date_bound(value: str, label: str):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise SystemExit(f"{label} 日期格式应为 YYYY-MM-DD，收到：{value}") from exc


def _session_file_day(file: Path):
    return datetime.fromtimestamp(file.stat().st_mtime).date()


def _candidate_sessions(options) -> list[Path]:
    """搜索要遍历的会话文件：默认按最近写入倒序；--session 只搜指定会话。"""
    if options.path == "-":
        raise SystemExit("--grep / --export 不支持从 stdin 读取，请给日志目录或会话文件")
    base = Path(options.path)
    if (getattr(options, "session", "") or "").strip():
        return [_pick_session(options, base)]
    if base.is_file():
        return [base]
    if base.is_dir():
        files = _sessions_newest_first(base)
        if not files:
            files = sorted(base.glob("*.jsonl"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
        return files
    raise SystemExit(f"路径不存在：{base}")


def _run_search(options, palette: Palette) -> int:
    since = _parse_date_bound(options.since, "--since")
    until = _parse_date_bound(options.until, "--until")
    files = _candidate_sessions(options)
    total = 0
    for index, file in enumerate(files, 1):
        day = _session_file_day(file)
        if since is not None and day < since:
            continue
        if until is not None and day > until:
            continue
        hits = session.find_text(session.load(file), options.grep)
        for hit in hits:
            meta = [f"--session {index}", str(file),
                    f"turn={hit.get('turn')}", f"step={hit.get('step')}",
                    f"kind={hit.get('kind')}"]
            if hit.get("ts"):
                meta.append(str(hit["ts"]))
            print("  ".join(meta))
            print(palette.paint("  " + str(hit.get("snippet", "")), DIM))
            total += 1
    if not total:
        print(f"没有匹配 {options.grep!r} 的事件", file=sys.stderr)
        return 1
    return 0


def _run_export(options, palette: Palette) -> int:
    if options.path == "-":
        raise SystemExit("--export 不支持从 stdin 读取，请给日志目录或会话文件")
    path = _pick_session(options, Path(options.path))
    if path.is_dir():
        newest = runlog.newest_session(path)
        if newest is None:
            raise SystemExit(f"目录里没有会话文件：{path}")
        path = newest
    events = session.load(path)
    text = session.export_markdown(events, title=path.stem)
    if options.export == "-":
        sys.stdout.write(text)
    else:
        target = Path(options.export).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(palette.paint(f"已导出 {len(text)} 字符 → {target}", DIM))
    return 0


def _show_list(target: str, palette: Palette) -> int:
    """列出会话：序号、是否当前、时间、大小、轮数、路径。"""
    log_dir = Path(target)
    sessions = _sessions_newest_first(log_dir)
    if not sessions:
        print(f"目录里没有会话文件：{log_dir}", file=sys.stderr)
        return 2
    pointed = runlog.latest_link_target(log_dir)
    for i, file in enumerate(sessions, 1):
        mark = "*" if pointed is not None and file.resolve() == pointed.resolve() else " "
        stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(file.stat().st_mtime))
        size = f"{file.stat().st_size / 1024:.1f}K"
        print(f"{mark}{i:>2}. {stamp}  {size:>7}  {file}")
    print(palette.paint("（* = latest.jsonl 当前指向；--session N 可直接选）", DIM))
    return 0


def _show_check(target: str) -> int:
    events = session.load(Path(target))
    issues = session.validate_events(events)
    print(session.format_validation_report(issues))
    return 1 if any(i["severity"] == "error" for i in issues) else 0


def _follow_target(path: Path, palette: Palette, options) -> int:
    """目录跟随 = 跟“最近写入的父/根 agent 会话”，而不是只认 latest.jsonl 当时指向哪个。

    为什么不能只跟软链：`--resume` / `--log` 是往旧会话文件里追加，软链本来不会
    重指，于是 -f 一直停在旧会话上（这就是“怎么看不到刚才那次运行”的成因）。
    现在每轮 resync 一次（runlog.refresh_latest 把软链修到 mtime 最新的父/根
    agent 会话，子 agent 会话不参与），软链被原子替换 → inode 变化 → 切会话，
    追加进旧文件的新 turn 也能实时看到。
    """
    if not path.is_dir():
        return _follow(path, palette, options)
    if not (path / runlog.SESSIONS_SUBDIR).is_dir():     # 平铺目录：跟最新的单个文件
        flat = sorted(path.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        if flat:
            return _follow(flat[-1], palette, options)
    runlog.refresh_latest(path)                          # 先把软链修正到最近写入的会话
    link = path / runlog.LATEST_LINK
    return _follow(link, palette, options, wait=True,
                   resync=lambda: runlog.refresh_latest(path))


def _show_json(path: Path, palette: Palette, options) -> int:
    rows = list(_iter_raw_event_lines(path))
    if not options.all:
        start = max((i for i, (_, event) in enumerate(rows)
                     if event.get("kind") == "turn/start"), default=0)
        rows = rows[start:]
    rows = [(raw, event) for raw, event in rows if _event_matches_filters(event, options)]
    if options.tail:
        rows = rows[-options.tail:]
    for raw, _ in rows:
        print(highlight_json(raw, palette))
    return 0


def _show_events(path: Path, palette: Palette, options) -> int:
    events = session.load(path)
    if not options.all:
        events = session.last_turn(events)
    if not events:
        print(palette.paint("（没有事件）", DIM))
        return 0
    events = [event for event in events if _event_matches_filters(event, options)]
    if options.tail:
        events = events[-options.tail:]
    for event in events:
        print(render_event(event, palette))
    return 0
