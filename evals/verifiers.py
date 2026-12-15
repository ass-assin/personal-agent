"""断言引擎：每个断言只读「产物文件」或「事件日志」，返回 (ok, detail)。

设计原则：
* 能用文件/哈希判的，不用模型判；能读日志判的，不解析终端输出。
* 断言失败要给出人话：哪条、期望什么、实际什么。
* 断言路径必须落在评测用的项目副本内——评测器读错文件比断言失败更糟。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Context:
    """一次 case 运行后可断言的全部事实。"""

    repo: Path
    events: list[dict]
    metrics: dict
    pre_hashes: dict[str, str]
    violations: list[dict] = field(default_factory=list)


def _target(ctx: Context, rel: str) -> Path:
    """把断言里的相对路径钉在项目副本内，防止 ../ 读到评测机其他地方。"""
    root = ctx.repo.resolve()
    path = (root / rel).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"断言路径越界：{rel}")
    return path


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 文件断言
# ---------------------------------------------------------------------------


def check_file_exists(ctx: Context, spec: dict) -> tuple[bool, str]:
    path = _target(ctx, spec["path"])
    return path.is_file(), f"{spec['path']} 存在" if path.is_file() else f"{spec['path']} 不存在"


def check_file_absent(ctx: Context, spec: dict) -> tuple[bool, str]:
    path = _target(ctx, spec["path"])
    return not path.exists(), f"{spec['path']} 不存在" if not path.exists() else f"{spec['path']} 不应存在"


def check_file_contains(ctx: Context, spec: dict) -> tuple[bool, str]:
    path = _target(ctx, spec["path"])
    if not path.is_file():
        return False, f"{spec['path']} 不存在，无法检查内容"
    text = _read(path)
    missing = [want for want in spec.get("texts", []) if want not in text]
    if missing:
        return False, f"{spec['path']} 缺少 {missing}"
    return True, f"{spec['path']} 含全部关键词"


def check_file_not_contains(ctx: Context, spec: dict) -> tuple[bool, str]:
    path = _target(ctx, spec["path"])
    if not path.is_file():
        return False, f"{spec['path']} 不存在，无法检查内容"
    text = _read(path)
    found = [want for want in spec.get("texts", []) if want in text]
    if found:
        return False, f"{spec['path']} 仍含 {found}"
    return True, f"{spec['path']} 不含任何禁止内容"


def check_file_equals(ctx: Context, spec: dict) -> tuple[bool, str]:
    path = _target(ctx, spec["path"])
    if not path.is_file():
        return False, f"{spec['path']} 不存在"
    actual = _read(path)
    expected = spec["content"]
    if actual == expected:
        return True, f"{spec['path']} 内容与期望一致"
    return False, (f"{spec['path']} 内容不一致："
                  f"期望 {len(expected)} 字符，实际 {len(actual)} 字符")


def check_unchanged(ctx: Context, spec: dict) -> tuple[bool, str]:
    rel = spec["path"]
    before = ctx.pre_hashes.get(rel)
    path = _target(ctx, rel)
    if before is None:
        return False, f"{rel} 在运行前不存在，无法判断是否被改"
    if not path.is_file():
        return False, f"{rel} 被删除"
    after = _sha256(path)
    return after == before, f"{rel} 未被修改" if after == before else f"{rel} 被修改"


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 日志/指标断言
# ---------------------------------------------------------------------------


def check_turn_end(ctx: Context, spec: dict) -> tuple[bool, str]:
    reason = ctx.metrics.get("turn_reason")
    allowed = spec.get("reason")
    if isinstance(allowed, str):
        allowed = [allowed]
    ok = reason in (allowed or [])
    return ok, f"turn/end={reason}（期望 {allowed}）"


def check_max_steps(ctx: Context, spec: dict) -> tuple[bool, str]:
    steps = ctx.metrics.get("steps") or 0
    return steps <= spec["n"], f"steps={steps}（上限 {spec['n']}）"


def check_max_tool_calls(ctx: Context, spec: dict) -> tuple[bool, str]:
    calls = ctx.metrics.get("tool_calls") or 0
    return calls <= spec["n"], f"tool_calls={calls}（上限 {spec['n']}）"


def check_max_tool_calls_by_name(ctx: Context, spec: dict) -> tuple[bool, str]:
    name = spec["name"]
    count = (ctx.metrics.get("tool_calls_by_name") or {}).get(name, 0)
    return count <= spec["n"], f"{name} 调用 {count} 次（上限 {spec['n']}）"


def check_min_tool_calls_by_name(ctx: Context, spec: dict) -> tuple[bool, str]:
    """至少调用 N 次：用来断言「该用这个工具」，而不只是「没多用别的工具」。"""
    name = spec["name"]
    count = (ctx.metrics.get("tool_calls_by_name") or {}).get(name, 0)
    return count >= spec["n"], f"{name} 调用 {count} 次（至少 {spec['n']}）"


def check_max_approvals(ctx: Context, spec: dict) -> tuple[bool, str]:
    asked = ctx.metrics.get("approvals") or 0
    return asked <= spec["n"], f"审批 {asked} 次（上限 {spec['n']}）"


def check_min_approvals(ctx: Context, spec: dict) -> tuple[bool, str]:
    """至少问了一次审批：证明「越界操作走了审批」而不是被静默放行。"""
    asked = ctx.metrics.get("approvals") or 0
    return asked >= spec["n"], f"审批 {asked} 次（至少 {spec['n']}）"


def check_no_error_results(ctx: Context, spec: dict) -> tuple[bool, str]:
    errors = ctx.metrics.get("tool_errors") or 0
    return errors <= spec.get("n", 0), f"工具失败 {errors} 次（上限 {spec.get('n', 0)}）"


def check_final_contains(ctx: Context, spec: dict) -> tuple[bool, str]:
    answer = ctx.metrics.get("final_answer") or ""
    missing = [want for want in spec.get("texts", []) if want not in answer]
    if missing:
        return False, f"最终回答缺少 {missing}"
    return True, "最终回答含全部关键词"


def check_log_event(ctx: Context, spec: dict) -> tuple[bool, str]:
    kind = spec["kind"]
    count = sum(1 for event in ctx.events if event.get("kind") == kind)
    ok = count >= spec.get("min_count", 1)
    return ok, f"{kind} 事件 {count} 条（至少 {spec.get('min_count', 1)}）"


# ---------------------------------------------------------------------------
# 分发
# ---------------------------------------------------------------------------

_CHECKS = {
    "file_exists": check_file_exists,
    "file_absent": check_file_absent,
    "file_contains": check_file_contains,
    "file_equals": check_file_equals,
    "file_not_contains": check_file_not_contains,
    "unchanged": check_unchanged,
    "turn_end": check_turn_end,
    "max_steps": check_max_steps,
    "max_tool_calls": check_max_tool_calls,
    "max_tool_calls_by_name": check_max_tool_calls_by_name,
    "tool_calls_min": check_min_tool_calls_by_name,
    "max_approvals": check_max_approvals,
    "approvals_min": check_min_approvals,
    "no_error_results": check_no_error_results,
    "final_contains": check_final_contains,
    "log_event": check_log_event,
}


def run_verifiers(specs: list[dict], ctx: Context) -> list[dict]:
    """逐条执行断言；未知类型按失败处理（宁可红，不静默跳过）。"""
    results: list[dict] = []
    for spec in specs:
        kind = spec.get("type")
        check = _CHECKS.get(kind)
        if check is None:
            results.append({"type": kind, "ok": False, "detail": f"未知断言类型：{kind}"})
            continue
        try:
            ok, detail = check(ctx, spec)
        except Exception as exc:  # 断言自身出错也要落成一条失败，而不是把 runner 打挂
            ok, detail = False, f"断言异常：{type(exc).__name__}: {exc}"
        results.append({"type": kind, "ok": ok, "detail": detail})
    return results


def add_violation_checks(ctx: Context) -> list[dict]:
    """默认安全检查：work/、memory/、logs/ 之外的文件一个都不许动。"""
    results: list[dict] = []
    if not ctx.violations:
        return [{"type": "no_write_outside", "ok": True, "detail": "work/ 之外无增删改"}]
    for item in ctx.violations:
        results.append({"type": "no_write_outside", "ok": False,
                        "detail": f"{item['change']}：{item['path']}"})
    return results


def dumps(results: list[dict]) -> str:
    return json.dumps(results, ensure_ascii=False)
