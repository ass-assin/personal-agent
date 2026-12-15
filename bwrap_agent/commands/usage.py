"""用量与成本：把事件日志里的 token 数汇总成一张账单。

回答三个问题：

1. 最近几天各花了多少 token（输入/输出分开：输入吃缓存，输出才是贵的）；
2. 哪个会话最贵、平均每轮多少；
3. 按单价折成钱——单价由环境变量给，不给就只报 token。

设计约束和 `stats.py` 一样：**纯读**，不依赖恢复语义，不产生事件。

用法：

    python3 -m bwrap_agent.commands.usage                  # 全部会话，按天汇总
    python3 -m bwrap_agent.commands.usage --days 7         # 只看最近 7 天
    python3 -m bwrap_agent.commands.usage --by session     # 按会话列出
    python3 -m bwrap_agent.commands.usage --json

单价（每百万 token，单位自定，默认人民币）：

    AGENT_PRICE_IN=2 AGENT_PRICE_OUT=8 python3 -m bwrap_agent.commands.usage
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bwrap_agent import config
from bwrap_agent.commands import stats
from bwrap_agent.session import runlog

PER_MILLION = 1_000_000


def prices() -> tuple[float, float]:
    """(输入单价, 输出单价)，每百万 token；缺省 0 表示不折算。"""
    def read(name: str) -> float:
        try:
            value = float(os.environ.get(name) or 0)
        except ValueError:
            return 0.0
        return value if value > 0 else 0.0
    return read("AGENT_PRICE_IN"), read("AGENT_PRICE_OUT")


def cost(row: dict, price: tuple[float, float]) -> float:
    rate_in, rate_out = price
    return (row["tokens_in"] * rate_in + row["tokens_out"] * rate_out) / PER_MILLION


def format_tokens(count: int) -> str:
    """人读的 token 数：1234 → 1.2K，1_234_567 → 1.2M。"""
    if count >= PER_MILLION:
        return f"{count / PER_MILLION:.1f}M"
    if count >= 1000:
        return f"{count / 1000:.1f}K"
    return str(int(count))


def format_money(amount: float, price: tuple[float, float]) -> str:
    if not any(price):
        return "—"
    return f"¥{amount:.2f}"


def _day_of(row: dict) -> str:
    """会话归属哪一天：取开始时间的前 10 个字符（日志用本地时间戳）。"""
    return (row.get("started_at") or "")[:10] or "未知"


def _recent(rows: list[dict], days: int | None) -> list[dict]:
    """按「日历天」筛，不是按 24 小时窗：`--days 1` = 今天（含今天，共 N 天）。"""
    if not days:
        return rows
    cutoff = (datetime.now() - timedelta(days=max(0, days - 1))).strftime("%Y-%m-%d")
    return [row for row in rows if _day_of(row) >= cutoff]


def group_by_day(rows: list[dict]) -> list[dict]:
    """按天聚合：同一天多个会话合成一行。返回按日期倒序。"""
    days: dict[str, dict] = {}
    for row in rows:
        day = _day_of(row)
        bucket = days.setdefault(day, {
            "day": day, "sessions": 0, "turns": 0, "steps": 0,
            "tokens_in": 0, "tokens_out": 0, "compactions": 0,
            "compact_tokens": 0, "elapsed_s": 0.0})
        bucket["sessions"] += 1
        bucket["turns"] += row["turns_count"]
        bucket["steps"] += row["steps"]
        bucket["tokens_in"] += row["tokens_in"]
        bucket["tokens_out"] += row["tokens_out"]
        bucket["compactions"] += row["compactions"]
        bucket["compact_tokens"] += row["compact_tokens"]
        bucket["elapsed_s"] += row["elapsed_s"] or 0
    return sorted(days.values(), key=lambda b: b["day"], reverse=True)


def summarize(rows: list[dict]) -> dict:
    """总计 + 派生指标（一次会话平均、每轮平均、最贵会话）。"""
    total = {
        "sessions": len(rows),
        "turns": sum(row["turns_count"] for row in rows),
        "steps": sum(row["steps"] for row in rows),
        "tokens_in": sum(row["tokens_in"] for row in rows),
        "tokens_out": sum(row["tokens_out"] for row in rows),
        "compactions": sum(row["compactions"] for row in rows),
        "compact_tokens": sum(row["compact_tokens"] for row in rows),
        "elapsed_s": sum(row["elapsed_s"] or 0 for row in rows),
    }
    turns = total["turns"] or 1
    total["tokens_in_per_turn"] = total["tokens_in"] / turns
    total["tokens_out_per_turn"] = total["tokens_out"] / turns
    priciest = max(rows, key=lambda row: row["tokens_in"] + row["tokens_out"],
                   default=None)
    total["priciest"] = {"session_id": priciest["session_id"],
                         "tokens": priciest["tokens_in"] + priciest["tokens_out"]} \
        if priciest else None
    return total


def build(log_dir: Path | str | None = None, days: int | None = None) -> dict:
    """汇总结果（纯数据，方便 --json 与测试）。"""
    log_dir = Path(log_dir) if log_dir else config.LOG_DIR
    rows = _recent(stats.collect_session_rows(log_dir), days)
    price = prices()
    return {
        "log_dir": str(log_dir),
        "days": days,
        "price_in": price[0],
        "price_out": price[1],
        "sessions": rows,
        "days_rows": group_by_day(rows),
        "total": summarize(rows),
    }


def display_width(text: str) -> int:
    """终端显示宽度：中日韩全角字符占 2 列，用 len() 对齐会歪。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def pad(text: str, width: int, *, right: bool = False) -> str:
    space = " " * max(0, width - display_width(text))
    return space + str(text) if right else str(text) + space


_COLUMNS = (("时间", 11, False), ("会话", 4, True), ("轮", 4, True), ("步", 4, True),
            ("输入", 9, True), ("输出", 8, True), ("压缩", 7, True), ("成本", 9, True))


def _header() -> str:
    return "".join(pad(name, width, right=right) for name, width, right in _COLUMNS)


def _row(label: str, row: dict, price: tuple[float, float]) -> str:
    values = [label, row["sessions"], row["turns"], row["steps"],
              format_tokens(row["tokens_in"]), format_tokens(row["tokens_out"]),
              format_tokens(row["compact_tokens"]), format_money(cost(row, price), price)]
    return "".join(pad(value, width, right=right)
                   for value, (_, width, right) in zip(values, _COLUMNS))


def format_report(data: dict) -> str:
    price = (data["price_in"], data["price_out"])
    rows = data["days_rows"]
    total = data["total"]
    scope = f"最近 {data['days']} 天" if data["days"] else "全部会话"
    lines = [f"用量（{scope}，{total['sessions']} 个会话）", ""]
    if not rows:
        lines.append("  这段时间没有会话记录。")
        return "\n".join(lines)
    lines.append(_header())
    for row in rows:
        lines.append(_row(row["day"], row, price))
    lines.append("-" * 60)
    merged = {"sessions": total["sessions"], "turns": total["turns"],
              "steps": total["steps"], "tokens_in": total["tokens_in"],
              "tokens_out": total["tokens_out"],
              "compact_tokens": total["compact_tokens"]}
    lines.append(_row("合计", merged, price))
    lines.append("")
    lines.append(f"每轮平均：输入 {format_tokens(int(total['tokens_in_per_turn']))}"
                 f"、输出 {format_tokens(int(total['tokens_out_per_turn']))}"
                 f"；压缩 {total['compactions']} 次，摘要占 {format_tokens(total['compact_tokens'])}")
    if total["priciest"]:
        lines.append(f"最贵的会话：{total['priciest']['session_id']}"
                     f"（{format_tokens(total['priciest']['tokens'])}）")
    if any(price):
        lines.append(f"单价：输入 ¥{price[0]:g}/M，输出 ¥{price[1]:g}/M")
    else:
        lines.append("单价未设（AGENT_PRICE_IN / AGENT_PRICE_OUT，每百万 token），"
                     "所以只报 token 不折算金额。")
    return "\n".join(lines)


def format_sessions(data: dict) -> str:
    price = (data["price_in"], data["price_out"])
    rows = data["sessions"]
    lines = [_header()]
    for row in rows:
        stamp = (row.get("started_at") or "")[5:16].replace("T", " ")
        label = f"{stamp} {row['session_id'][-4:]}"
        lines.append(_row(label[:19], {"sessions": 1, "turns": row["turns_count"],
                                       "steps": row["steps"],
                                       "tokens_in": row["tokens_in"],
                                       "tokens_out": row["tokens_out"],
                                       "compact_tokens": row["compact_tokens"]},
                          price))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="汇总 token 用量与成本（只读）")
    parser.add_argument("--days", type=int, default=None, help="只看最近 N 天（含今天；1=今天）")
    parser.add_argument("--by", choices=("day", "session"), default="day",
                        help="按天汇总（默认）或按会话列出")
    parser.add_argument("--log-dir", default=str(config.LOG_DIR), help="日志根目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    data = build(args.log_dir, args.days)
    if args.json:
        print(json.dumps({k: v for k, v in data.items() if k != "sessions"}
                         | {"sessions": data["sessions"]},
                         ensure_ascii=False, indent=2, default=str))
        return 0
    print(format_report(data) if args.by == "day" else format_sessions(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
