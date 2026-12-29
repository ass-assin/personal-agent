"""性能与成本趋势：把 evals/history.jsonl 聚合成可比较的账本视图。

例子：
python3 -m evals.trends                          # 全部历史
python3 -m evals.trends --kind replay --last 8
python3 -m evals.trends --prefix security-
python3 -m evals.trends --json
AGENT_PRICE_IN=2 AGENT_PRICE_OUT=8 python3 -m evals.trends
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "evals" / "history.jsonl"
PRICE_IN = "AGENT_PRICE_IN"
PRICE_OUT = "AGENT_PRICE_OUT"


def load_history(path: Path) -> list[dict[str, Any]]:
    """读取账本；坏行（比如写到一半断电）跳过，不影响其他记录。"""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _items(record: dict[str, Any]) -> list[dict[str, Any]]:
    kind = record.get("kind")
    if kind == "eval":
        return list(record.get("runs") or [])
    if kind == "replay":
        return list(record.get("scenarios") or [])
    if kind == "prompt":
        return list(record.get("runs") or [])
    if kind == "fl":
        return list(record.get("runs") or [])
    return []


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def summarize_record(record: dict[str, Any], prefix: str | None = None,
                     price_in: float | None = None,
                     price_out: float | None = None) -> dict[str, Any] | None:
    """把一条历史记录压成一行指标；没有匹配项返回 None。"""
    kind = record.get("kind")
    if kind not in ("eval", "replay", "prompt", "fl"):
        return None
    items = _items(record)
    def item_name(item: dict[str, Any]) -> str:
        if item.get("id"):
            return str(item.get("id"))
        if kind == "fl":
            return f"{item.get('case') or ''}:{item.get('arm') or ''}"
        if kind == "prompt":
            return str(item.get("id") or item.get("case") or "")
        return str(item.get("case") or item.get("id") or "")

    if prefix:
        items = [item for item in items
                 if item_name(item).startswith(prefix)
                 or str(item.get("case") or "").startswith(prefix)]
    if not items:
        return None
    tokens_in = sum(_number(item.get("tokens_in")) for item in items)
    tokens_out = sum(_number(item.get("tokens_out")) for item in items)
    cost = None
    if price_in is not None and price_out is not None:
        cost = (tokens_in * price_in + tokens_out * price_out) / 1_000_000
    passed = sum(1 for item in items if item.get("pass"))
    return {
        "at": record.get("at") or "",
        "kind": kind,
        "cases": len(items),
        "passed": passed,
        "pass_rate": passed / len(items) if items else 0.0,
        "steps": sum(_number(item.get("steps")) for item in items),
        "tool_calls": sum(_number(item.get("tool_calls")) for item in items),
        "tokens_in": int(tokens_in),
        "tokens_out": int(tokens_out),
        "duration_s": round(sum(_number(item.get("duration_s")) for item in items), 2),
        "cost": cost,
        "ids": [item_name(item) for item in items],
    }


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _delta(current: float | None, baseline: float | None) -> float | None:
    if current is None or baseline in (None, 0):
        return None
    return (current - baseline) / baseline * 100.0


def build_report(records: list[dict[str, Any]], *, prefix: str | None = None,
                 kind: str = "all", price_in: float | None = None,
                 price_out: float | None = None, last: int | None = None,
                 baseline: int = 5) -> dict[str, Any]:
    rows = []
    for record in records:
        if kind != "all" and record.get("kind") != kind:
            continue
        summary = summarize_record(record, prefix, price_in, price_out)
        if summary is not None:
            rows.append(summary)
    if last is not None and last >= 0:
        rows = rows[-last:] if last else []

    metrics = ("pass_rate", "tokens_in", "tokens_out", "cost",
               "duration_s", "steps", "tool_calls")
    baseline_row = None
    deltas: dict[str, float | None] = {}
    if len(rows) >= 2:
        previous = rows[:-1][-baseline:] if baseline > 0 else []
        values = {name: [_number(row.get(name)) for row in previous
                         if row.get(name) is not None]
                  for name in metrics}
        baseline_row = {name: _median(values[name]) for name in metrics}
        latest = rows[-1]
        deltas = {name: _delta(latest.get(name), baseline_row.get(name))
                  for name in metrics}
    return {
        "history": str(HISTORY),
        "rows": rows,
        "latest": rows[-1] if rows else None,
        "baseline": baseline_row,
        "deltas": deltas,
        "prices": {"in": price_in, "out": price_out},
    }


def _fmt_number(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def format_report(report: dict[str, Any]) -> str:
    rows = report["rows"]
    if not rows:
        return "没有可报告的评测历史。"
    has_cost = any(row.get("cost") is not None for row in rows)
    lines = [
        "时间                 类型    用例  通过率   输入token  输出token"
        + ("   成本$" if has_cost else "   成本") +
        "  场景耗时s  步数  工具",
        "-" * (104 if has_cost else 98),
    ]
    for row in rows:
        cost = ("—" if row.get("cost") is None
                else f"{row['cost']:.4f}") if has_cost else "—"
        lines.append(
            f"{row['at']:<19} {row['kind']:<7} {row['cases']:>4} "
            f"{row['pass_rate'] * 100:>6.1f}% "
            f"{row['tokens_in']:>10} {row['tokens_out']:>10} "
            f"{cost:>8} {row['duration_s']:>9.2f} "
            f"{row['steps']:>5.0f} {row['tool_calls']:>5.0f}"
        )
    base = report.get("baseline")
    deltas = report.get("deltas") or {}
    if base:
        labels = {
            "pass_rate": "通过率", "tokens_in": "输入token",
            "tokens_out": "输出token", "cost": "成本", "duration_s": "耗时",
            "steps": "步数", "tool_calls": "工具调用",
        }
        parts = []
        for name in ("tokens_in", "tokens_out", "cost", "duration_s",
                     "steps", "tool_calls"):
            delta = deltas.get(name)
            if delta is not None:
                parts.append(f"{labels[name]} {delta:+.1f}%")
        if parts:
            lines.append("")
            lines.append("最近一次 vs 前几次中位数：" + "，".join(parts))
        if report["latest"].get("cost") is None and "成本" not in " ".join(parts):
            lines.append("未提供 --price-in/--price-out（或环境变量 "
                         f"{PRICE_IN}/{PRICE_OUT}），只统计 token，不估算成本。")
    return "\n".join(lines)


def _price(value: str | None, env_name: str) -> float | None:
    if value is None:
        value = os.environ.get(env_name)
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except ValueError as exc:
        raise SystemExit(f"{env_name} 不是数字：{value}") from exc
    if number < 0:
        raise SystemExit(f"{env_name} 不能为负数")
    return number


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评测性能与成本趋势")
    ap.add_argument("--history", type=Path, default=HISTORY,
                    help="账本文件（默认 evals/history.jsonl）")
    ap.add_argument("--kind", default="all",
                    choices=["all", "eval", "replay", "prompt", "fl"])
    ap.add_argument("--prefix", default=None, help="case/场景 id 前缀")
    ap.add_argument("--last", type=int, default=None,
                    help="只看最近 N 条匹配的记录（默认全部）")
    ap.add_argument("--baseline", type=int, default=5,
                    help="对比前 N 次的中位数（默认 5；0 关闭）")
    ap.add_argument("--price-in", default=None,
                    help=f"输入 $/百万 token（默认环境变量 {PRICE_IN}）")
    ap.add_argument("--price-out", default=None,
                    help=f"输出 $/百万 token（默认环境变量 {PRICE_OUT}）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    options = ap.parse_args(argv)
    if options.last is not None and options.last < 0:
        ap.error("--last 必须 >= 0")
    if options.baseline < 0:
        ap.error("--baseline 必须 >= 0")
    price_in = _price(options.price_in, PRICE_IN)
    price_out = _price(options.price_out, PRICE_OUT)
    report = build_report(
        load_history(options.history),
        prefix=options.prefix, kind=options.kind,
        price_in=price_in, price_out=price_out,
        last=options.last, baseline=options.baseline,
    )
    report["history"] = str(options.history)
    if options.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
