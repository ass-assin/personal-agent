"""彩色事件查看器：把 JSONL 事件渲染成「一行一条、带颜色」的可读日志。

为什么需要它：日志是给机器恢复历史用的 JSONL，直接 `cat` 不好看；这个工具只做
一层渲染，不改日志本身——`--resume` 仍然读原始 JSONL。

用法：

    python3 logview.py                     # 最近一个 turn（logs/ 下最新会话）
    python3 logview.py logs/sessions/20261210T103000-a1b2.jsonl   # 指定会话文件
    python3 logview.py --all               # 不止最后一个 turn
    python3 logview.py --session 2         # 第 2 个会话（1 = 最近写入的那个）
    python3 logview.py --step 4            # 只看第 4 步
    python3 logview.py --kind tool/result,turn/end
    python3 logview.py -f                  # 跟随写入（换到更新的会话时自动切）
    tail -n 40 logs/sessions/*.jsonl | python3 logview.py -   # 从 stdin 读
    python3 logview.py --json          # 保持原始 JSON 行，只做语法高亮

配色沿用常见日志约定：ERROR 红、WARN 黄、SUCCESS 绿、INFO 青/蓝、
时间戳与框架字段 灰、FATAL/最终回答 加粗。颜色自动跟随 tty（`NO_COLOR`
或 `--color=never` 关闭，管道里想看就用 `--color=always`）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import textwrap
from collections.abc import Callable
from pathlib import Path

if __package__ in (None, ""):
    # 允许直接执行本文件（例如在 commands/ 目录下 python3 logview.py）。
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bwrap_agent import config
from bwrap_agent.session import runlog, session
from bwrap_agent.ui.color import (
    BLUE,
    BOLD,
    CYAN,
    DIM,
    GRAY,
    GREEN,
    MAGENTA,
    Palette,
    RED,
    RESET,
    YELLOW,
)

WIDTH = 100
CONTENT_PREVIEW = 160
ARGS_PREVIEW = 60


def _color_for_kind(event: dict) -> str:
    kind = event.get("kind", "")
    if kind == "turn/end":
        return {"completed": GREEN, "aborted": YELLOW,
                "give_up": MAGENTA, "error": RED}.get(event.get("reason"), YELLOW)
    if kind == "step/end":
        return {"completed": GREEN, "aborted": YELLOW, "error": RED}.get(
            event.get("outcome"), YELLOW)
    if kind == "tool/result":
        if event.get("invalid"):
            return YELLOW
        return GREEN if event.get("ok", True) else RED
    if kind == "final_answer":
        return GREEN + BOLD
    if kind == "fatal":
        return RED + BOLD
    if kind in ("assistant",):
        return BLUE
    if kind in ("turn/start", "step/start", "resume", "session/start"):
        return CYAN
    if kind == "tool/call":
        return CYAN
    if kind in ("instructions_baseline", "instructions_refresh",
                "memory_baseline", "memory_refresh", "memory_write"):
        return CYAN
    if kind == "tool/intent":
        return CYAN
    if kind == "tool/verify":
        return {"applied": GREEN, "not-applied": GRAY}.get(event.get("verdict"), YELLOW)
    if kind in ("approval/asked", "approval/decided"):
        return YELLOW
    if kind in ("llm_retry", "tool_args_invalid", "step_budget_exhausted",
                "give_up", "interrupted", "notice",
                "budget_warning", "repeat_warning",
                "retry_warning", "invalid_args_warning",
                "time_warning", "turn_timeout"):
        return YELLOW
    if kind in ("parallel_batch", "todo"):
        return CYAN
    if kind in ("breaker", "turn_stuck"):
        return MAGENTA
    return DIM


def _wrap_text(text: str, palette: Palette, indent: str = " " * 14) -> list[str]:
    text = " ".join(str(text).split())
    if not text:
        return []
    lines = textwrap.wrap(text, width=WIDTH - len(indent)) or [text]
    return [indent + line for line in lines]


def _preview_content(text: str, palette: Palette, color: str = "") -> list[str]:
    text = str(text)
    first, *rest = text.splitlines() or [""]
    if len(first) > CONTENT_PREVIEW:
        first = first[:CONTENT_PREVIEW] + "…"
    out = [palette.paint(" " * 14 + first.strip(), color) if color else
           " " * 14 + first.strip()]
    for line in rest[:2]:
        out.append(" " * 18 + line.strip()[:CONTENT_PREVIEW])
    if len(rest) > 2:
        out.append(" " * 18 + f"…（共 {len(text)} 字符）")
    return out


# 每种事件一行详情：拆成小函数，`_detail` 只做查表
def _detail_session(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"session={event.get('session_id', '')} schema={event.get('schema', '')} "
        f"pid={event.get('pid', '')}", DIM)]


def _detail_turn_start(event: dict, palette: Palette) -> list[str]:
    head = palette.paint(
        f"turn={event.get('turn')} tid={event.get('turn_id') or ''} mode={event.get('mode', '')} "
        f"max_steps={event.get('max_steps', '')}", DIM)
    src = event.get("resumed_from")
    if src:
        head += palette.paint(f" resumed_from={src}", DIM)
    return [head] + _wrap_text(event.get("task") or "", palette)


def _detail_assistant(event: dict, palette: Palette) -> list[str]:
    msg = event.get("message") or {}
    if not msg and event.get("content"):
        # 早期 v1 日志把 content/tool_calls 放在事件顶层，没有 message 字段
        msg = {"content": event.get("content"), "tool_calls": event.get("tool_calls") or []}
    calls = [_summarize_call(call) for call in msg.get("tool_calls") or []]
    out = [palette.paint("→ " + ", ".join(calls), YELLOW)] if calls else []
    content = (msg.get("content") or "").strip()
    if content:
        out += _wrap_text(content, palette)
    return out or [palette.paint("（空）", DIM)]


def _summarize_call(call: dict) -> str:
    fn = call.get("function") or {}
    arguments = " ".join(str(fn.get("arguments") or "").split())
    if len(arguments) > ARGS_PREVIEW:
        arguments = arguments[:ARGS_PREVIEW] + "…"
    return f"{fn.get('name', '?')}({arguments})"


def _detail_tool_result(event: dict, palette: Palette) -> list[str]:
    ok = event.get("ok", True)
    head = f"{event.get('name', '')}  " + (palette.paint("✓", GREEN) if ok else palette.paint("✗", RED))
    if event.get("elapsed_s") is not None:
        head += palette.paint(f" {event['elapsed_s']}s", DIM)
    if event.get("aborted"):
        # 中断占位：不是工具失败，是「没等到结果」，看日志的人要能一眼分开
        head += palette.paint(f"  中断({event['aborted']})", YELLOW)
    if event.get("denial"):
        # 被拒 ≠ 失败：标出是谁拦的（fence 判定 / 内核 / 模式未授予）
        head += palette.paint(f"  被拒({event['denial']})", YELLOW)
    if event.get("escalation"):
        color = GREEN if event["escalation"] == "granted" else YELLOW
        head += palette.paint(f"  升权({event['escalation']})", color)
    return [head] + _preview_content(event.get("content") or "", palette, "" if ok else RED)


def _detail_notice(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("content") or "", palette, " " * 20)


def _detail_step_start(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"step={event.get('step')} n_messages={event.get('n_messages')}", DIM)]


def _detail_step_end(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"step={event.get('step')} outcome={event.get('outcome')} "
        f"calls={event.get('tool_calls', 0)} results={event.get('tool_results', 0)} "
        f"elapsed={event.get('elapsed_s')}s", DIM)]


def _detail_tool_call(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"{event.get('name', '')} {event.get('subject', '')} "
        f"args_chars={event.get('args_chars', 0)}", DIM)]


def _detail_approval(event: dict, palette: Palette) -> list[str]:
    if event.get("kind") == "approval/decided":
        return [palette.paint(f"{event.get('decision', '')} {event.get('tool', '')} "
                          f"{event.get('from_mode', '')} → {event.get('to_mode', '')}", DIM)]
    return [palette.paint(f"{event.get('tool', '')} {event.get('from_mode', '')} → "
                      f"{event.get('to_mode', '')} {event.get('subject', '')}", DIM)]


def _detail_compaction(event: dict, palette: Palette) -> list[str]:
    start, end = event.get("start_index"), event.get("end_index")
    span = f" msgs={start}..{end}" if start is not None else ""
    tail = ""
    if event.get("forced"):
        tail += " forced=1"          # 溢出强折（每轮最多 1 次）
    if event.get("summary_tokens"):
        tail += f" summary={event['summary_tokens']}"   # 写摘要自己花掉多少
    return [palette.paint(
        f"at_step={event.get('at_step')} dropped={event.get('dropped')}{span} "
        f"before={event.get('before_tokens')} after={event.get('after_tokens')} "
        f"keep={event.get('keep_steps')} source={event.get('source')}{tail}", DIM)]


def _detail_compaction_skipped(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"at_step={event.get('at_step')} dropped={event.get('dropped')} "
        f"net_gain={event.get('net_gain')} reason={event.get('reason')} "
        f"summary_chars={event.get('summary_chars')}", DIM)]


def _detail_final_answer(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("answer") or "", palette, " " * 14)


def _detail_turn_end(event: dict, palette: Palette) -> list[str]:
    extra = " ".join(f"{k}={v}" for k, v in event.items()
                     if k not in ("ts", "kind", "reason", "turn_id", "v"))
    return [palette.paint(f"{event.get('reason', '')} {extra}".strip(), DIM)]


def _detail_resume(event: dict, palette: Palette) -> list[str]:
    return [f"n_messages={event.get('n_messages')} mode={event.get('mode', '')}"]


def _detail_run_start(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"mode={event.get('mode', '')} tools={len(event.get('tools') or [])} "
        f"max_steps={event.get('max_steps')} resumed={event.get('resumed', False)}", DIM)]


def _detail_llm_retry(event: dict, palette: Palette) -> list[str]:
    return [f"attempt={event.get('attempt')} {event.get('error', '')}"]


def _detail_note(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("note") or event.get("options") or "", palette, " " * 20)


def _detail_llm_response(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"attempt={event.get('attempt')} {event.get('elapsed_s')}s "
                      f"finish={event.get('finish_reason')}", DIM)]


def _detail_failure(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("error") or event.get("reason") or "", palette, " " * 14)


def _detail_budget_warning(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"max_steps={event.get('max_steps')} left={event.get('left')}", DIM)]


def _detail_time_warning(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"剩余 {event.get('left_s')}s / 预算 {event.get('max_seconds')}s", DIM)]


def _detail_todo(event: dict, palette: Palette) -> list[str]:
    lines = [line for line in str(event.get("rendered") or "").splitlines() if line]
    return [palette.paint(line, CYAN) for line in lines[:21]]


def _detail_stuck(event: dict, palette: Palette) -> list[str]:
    return [f"tool={event.get('tool')} repeats={event.get('repeats')}"]


def _detail_mcp_loaded(event: dict, palette: Palette) -> list[str]:
    names = ", ".join(event.get("tools") or [])
    source = event.get("source") or "model"
    return [palette.paint(f"{event.get('server')} +{event.get('count')} 个工具"
                          f"（{source}）：{names}", DIM)]


def _detail_tool_intent(event: dict, palette: Palette) -> list[str]:
    before = event.get("before_sha256") or ("不存在" if event.get("before_absent") else "?")
    after = event.get("after_sha256") or "?"
    return [palette.paint(
        f"{event.get('name', '')} {event.get('path', '')} "
        f"{before[:8]}→{after[:8]}（{event.get('before_bytes', 0)}→"
        f"{event.get('after_bytes', 0)} 字节）", DIM)]


def _detail_tool_verify(event: dict, palette: Palette) -> list[str]:
    return [f"{event.get('verdict', '')} {event.get('content', '')}"]


def _detail_instructions(event: dict, palette: Palette) -> list[str]:
    files = ", ".join(event.get("files") or []) or "（无）"
    changed = event.get("changed")
    prefix = f"更新 {', '.join(changed)}；" if changed else ""
    extra = []
    if event.get("dropped"):
        extra.append(f"省略 {event.get('dropped')} 个")
    if event.get("truncated"):
        extra.append("已截断")
    tail = f"（{'，'.join(extra)}）" if extra else ""
    return [palette.paint(f"{prefix}{files} {event.get('bytes', 0)} 字节{tail}", DIM)]


def _detail_memory(event: dict, palette: Palette) -> list[str]:
    if event.get("kind") == "memory_write":
        return [palette.paint(str(event.get("text", "")), DIM)]
    extra = f"，省略 {event.get('dropped')} 条" if event.get("dropped") else ""
    return [palette.paint(
        f"{event.get('entries', 0)} 条 {event.get('bytes', 0)} 字节{extra}", DIM)]


def _detail_parallel_batch(event: dict, palette: Palette) -> list[str]:
    names = ", ".join(event.get("tools") or [])
    return [palette.paint(f"{event.get('size')} 个并发 {event.get('elapsed_s')}s: {names}", DIM)]


_DETAIL_RENDERERS = {
    "session/start": _detail_session,
    "turn/start": _detail_turn_start,
    "assistant": _detail_assistant,
    "tool/result": _detail_tool_result,
    "notice": _detail_notice,
    "step/start": _detail_step_start,
    "step_start": _detail_step_start,
    "step/end": _detail_step_end,
    "tool/call": _detail_tool_call,
    "approval/asked": _detail_approval,
    "approval/decided": _detail_approval,
    "compaction": _detail_compaction,
    "compaction_skipped": _detail_compaction_skipped,
    "final_answer": _detail_final_answer,
    "turn/end": _detail_turn_end,
    "resume": _detail_resume,
    "run_start": _detail_run_start,
    "llm_retry": _detail_llm_retry,
    "llm_response": _detail_llm_response,
    "breaker": _detail_note,
    "tool_args_invalid": _detail_note,
    "fatal": _detail_failure,
    "interrupted": _detail_failure,
    "give_up": _detail_failure,
    "budget_warning": _detail_budget_warning,
    "repeat_warning": _detail_stuck,
    "retry_warning": _detail_stuck,
    "invalid_args_warning": _detail_stuck,
    "turn_stuck": _detail_stuck,
    "time_warning": _detail_time_warning,
    "turn_timeout": _detail_time_warning,
    "todo": _detail_todo,
    "parallel_batch": _detail_parallel_batch,
    "mcp_loaded": _detail_mcp_loaded,
    "instructions_baseline": _detail_instructions,
    "instructions_refresh": _detail_instructions,
    "memory_baseline": _detail_memory,
    "memory_refresh": _detail_memory,
    "memory_write": _detail_memory,
    "tool/intent": _detail_tool_intent,
    "tool/verify": _detail_tool_verify,
}


def _render_detail(event: dict, palette: Palette) -> list[str]:
    handler = _DETAIL_RENDERERS.get(event.get("kind", ""))
    if handler is not None:
        return handler(event, palette)
    rest = {k: v for k, v in event.items() if k not in ("ts", "kind", "v")}
    return [palette.paint(" ".join(f"{k}={v}" for k, v in rest.items()), DIM)]


def render_event(event: dict, palette: Palette) -> str:
    ts = str(event.get("ts", "")).split("T")[-1]
    kind = event.get("kind", "?")
    stamp = palette.paint(ts, DIM)
    label = palette.paint(kind.ljust(20), _color_for_kind(event))
    detail = _render_detail(event, palette)
    if not detail:
        return f"{stamp}  {label}"
    head = f"{stamp}  {label} {detail[0]}"
    return head + ("\n" + "\n".join(detail[1:]) if len(detail) > 1 else "")


def _detect_color_mode() -> str:
    """查看器面向人：终端里、或带 COLORTERM 的终端模拟器里，默认直接上色。

    （本环境 NO_COLOR=1 是全局注入的，它不该让一个「专门用来看颜色」的工具变灰；
    想关就用 --color=never。）
    """
    import os
    if sys.stdout.isatty() or os.environ.get("COLORTERM"):
        return "always"
    return "auto"


# 这些字段是"大段正文"（tool 结果、最终回答），高亮成绿色会满屏发绿，改用终端默认色
PLAIN_TEXT_KEYS = {"content"}

_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')


def highlight_json(line: str, palette: Palette) -> str:
    """给一行 JSON 做语法高亮：key 青、字符串绿、数字黄、true/false/null 品红、结构灰。

    注意：只加转义、不改一个字——`strip_ansi(输出) == 原始行`，所以日志仍是合法 JSON。
    """
    out: list[str] = []
    pos = 0
    current_key = None
    for m in _JSON_TOKEN.finditer(line):
        out.append(palette.paint(line[pos:m.start()], DIM))
        token = m.group(0)
        if token.startswith('"'):
            if line[m.end():m.end() + 1] == ":":
                current_key = token[1:-1]
                color: str | None = CYAN
            else:
                color = None if current_key in PLAIN_TEXT_KEYS else GREEN
        elif token in ("true", "false", "null"):
            color = MAGENTA
        else:
            color = YELLOW
        out.append(palette.paint(token, color) if color else token)
        pos = m.end()
    out.append(palette.paint(line[pos:], DIM))
    return "".join(out)


def _iter_raw_event_lines(path: Path):
    """按 session.load 相同的顺序产出 (原始行, 解析后的事件)。"""
    if path.is_dir():
        newest = runlog.newest_session(path)
        if newest is None:
            raise SystemExit(f"目录里没有会话文件：{path}")
        files = [newest]
    else:
        files = [path]
    for file in files:
        with file.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.rstrip("\n").strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    yield raw, event


def _event_matches_filters(event: dict, options) -> bool:
    if options.step is not None and event.get("step") != options.step:
        return False
    if options.kind:
        kinds = {k.strip() for k in options.kind.split(",") if k.strip()}
        if event.get("kind") not in kinds:
            return False
    return True


def _wait_for_file(path: Path, palette: Palette, resync) -> None:
    print(palette.paint(f"── 等待新会话文件：{path}（Ctrl+C 退出）──", DIM), flush=True)
    while not path.exists():
        _resync(resync)
        time.sleep(0.3)


def _resync(resync: Callable[[], object] | None) -> None:
    if resync is None:
        return
    try:
        resync()
    except OSError:      # 写软链失败不影响继续跟随旧目标
        pass


def _follow(path: Path, palette: Palette, options, *, wait: bool = False,
            resync: Callable[[], object] | None = None) -> int:
    """跟随一个文件；path 是软链时，软链被原子替换就自动切到新会话。

    wait=True 用于“目录 / 最新会话”模式：文件还没出现就先等，出现后从开头读。
    resync 每轮调用一次（目录模式用来把 latest.jsonl 重指到最近写入的会话）：
    软链被替换后下面的 inode 检查会自动切过去。
    """
    if not path.exists():
        if not wait:
            print(f"日志不存在：{path}", file=sys.stderr)
            return 2
        _wait_for_file(path, palette, resync)
        options = argparse.Namespace(**{**vars(options), "all": True})

    target = path.resolve() if path.is_symlink() else path
    print(palette.paint(
        f"── 跟随 {path}（当前会话：{target}；Ctrl+C 退出；--all 从文件开头读）──",
        DIM), flush=True)
    pos = 0 if options.all else path.stat().st_size
    buf = ""
    inode = None
    try:
        while True:
            _resync(resync)
            try:
                st = path.stat()
            except FileNotFoundError:  # 软链指向的目标还没出现
                time.sleep(0.3)
                continue
            if inode is not None and (st.st_ino != inode or st.st_size < pos):
                new_target = path.resolve() if path.is_symlink() else path
                print(palette.paint(f"── 新会话：{new_target} ──", DIM), flush=True)
                pos, buf = 0, ""
            inode = st.st_ino
            if st.st_size > pos:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(pos)
                    chunk = fh.read()
                    pos = fh.tell()
                buf += chunk
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    _emit_event_line(line, palette, options)
                sys.stdout.flush()
            time.sleep(0.3)
    except KeyboardInterrupt:
        return 0


def _emit_event_line(line: str, palette: Palette, options) -> None:
    line = line.strip()
    if not line:
        return
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        print(palette.paint(line, DIM))
        return
    if isinstance(event, dict) and _event_matches_filters(event, options):
        print(highlight_json(line, palette) if options.json else render_event(event, palette),
              flush=True)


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
    """目录跟随 = 跟“最近写入的会话”，而不是只认 latest.jsonl 当时指向哪个。

    为什么不能只跟软链：`--resume` / `--log` 是往旧会话文件里追加，软链本来不会
    重指，于是 -f 一直停在旧会话上（这就是“怎么看不到刚才那次运行”的成因）。
    现在每轮 resync 一次（runlog.refresh_latest 把软链修到 mtime 最新的会话），
    软链被原子替换 → inode 变化 → 切会话，追加进旧文件的新 turn 也能实时看到。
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


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        # 被 `| head` 断开时安静退出，别甩 traceback
        import os
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(0)
