"""事件流读取、过滤与跟随。"""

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

from .highlight import highlight_json
from .render import render_event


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
    resync 每轮调用一次（目录模式用来把 latest.jsonl 重指到最近写入的父/根
    agent 会话，子 agent 会话不参与）：软链被替换后下面的 inode 检查会自动切过去。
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
