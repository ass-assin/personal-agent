"""任务完成后的确定性运行记录、基线对比与轻量复盘。

顺序固定为：

1. 从 session/消耗记录收集 RunRecord；
2. 追加到按 task_type 分组的历史运行记录，并用历史数据计算基线；
3. 调用无工具、只读摘要的轻量复盘 Agent，生成严格 JSON；
4. 将 ``review.json`` 落盘并追加到全局 review 台账；
5. 确认复盘落盘后再按保留策略清理旧的运行态日志。

故障定界报告引用的业务证据日志不在清理范围内；这里只清理
``logs/{sessions,spill,jobs}`` 中按日期目录存放的 Agent 运行日志。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bwrap_agent import config
from bwrap_agent.commands import retention
from bwrap_agent.commands.consumption import (
    record_consumption,
    resolve_ledger_path,
)

SCHEMA_VERSION = 1
ENV_REVIEW_ENABLED = "BWRAP_REVIEW_ENABLED"
ENV_REVIEW_TIMEOUT = "BWRAP_REVIEW_TIMEOUT"
ENV_LOG_RETENTION_DAYS = "BWRAP_LOG_RETENTION_DAYS"
DEFAULT_REVIEW_TIMEOUT = 90.0
DEFAULT_LOG_RETENTION_DAYS = 4

BASELINE_METRICS = (
    "elapsed_s",
    "steps",
    "tool_calls",
    "tokens_in",
    "tokens_out",
    "review_elapsed_s",
    "review_rounds",
    "review_extensions",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path | str | None) -> dict | None:
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_jsonl(path: Path) -> list[dict]:
    records: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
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


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _replace_jsonl_record(path: Path, record: dict) -> None:
    """按 run_id 更新一条已落盘的记录（保留其余行顺序）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            records = _read_jsonl(path)
            replaced = False
            for index, item in enumerate(records):
                if item.get("run_id") == record.get("run_id"):
                    records[index] = record
                    replaced = True
                    break
            if not replaced:
                records.append(record)
            text = "".join(
                json.dumps(item, ensure_ascii=False) + "\n"
                for item in records
            )
            _write_atomic(path, text)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _state_paths(ledger_path: Path | str | None = None) -> dict[str, Path]:
    root = resolve_ledger_path(ledger_path).parent
    return {
        "runs": root / "task_runs.jsonl",
        "reviews": root / "task_reviews.jsonl",
        "reviews_md": root / "task_reviews.md",
    }


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_kind(kind: str) -> str:
    value = (kind or "").strip().lower().replace("_", "-")
    if value in ("fault-localization", "daisy-fault-localization", "daisy"):
        return "fault_localization"
    if value in ("fault-fix", "bug-fix", "faultfix"):
        return "bug_fix"
    return value.replace("-", "_") or "unknown"


def review_enabled() -> bool:
    value = os.environ.get(ENV_REVIEW_ENABLED, "1").strip().lower()
    return value not in ("0", "false", "no", "off")


def _review_timeout() -> float:
    try:
        value = float(os.environ.get(ENV_REVIEW_TIMEOUT, DEFAULT_REVIEW_TIMEOUT))
    except ValueError:
        return DEFAULT_REVIEW_TIMEOUT
    return max(5.0, min(value, 600.0))


def _retention_days() -> int:
    raw = os.environ.get(ENV_LOG_RETENTION_DAYS, "").strip()
    if not raw:
        return DEFAULT_LOG_RETENTION_DAYS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LOG_RETENTION_DAYS
    return max(1, value)


def _workflow_metrics(state: dict | None) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {
            "review_rounds": 0,
            "review_extensions": 0,
            "review_blocking": 0,
            "review_attention": 0,
            "review_findings": 0,
        }
    branches = state.get("branches") or []
    reviews = [
        branch for branch in branches
        if isinstance(branch, dict)
        and (
            branch.get("type") == "review"
            or str(branch.get("branch_id") or "").startswith("review-")
        )
    ]
    blocking = sum(
        len(branch.get("blocking_findings") or [])
        for branch in reviews
    )
    attention = sum(
        len(branch.get("attention_findings") or [])
        for branch in reviews
    )
    findings = sum(_int(branch.get("findings_count")) for branch in reviews)
    return {
        "review_rounds": len(reviews),
        "review_extensions": len(state.get("review_extensions") or []),
        "review_blocking": blocking,
        "review_attention": attention,
        "review_findings": findings,
    }


def _outcome_for(task_type: str, status: str, attention: int) -> tuple[str, str]:
    value = (status or "").strip().lower()
    if task_type == "bug_fix":
        if value in ("passed", "success", "submitted", "already_submitted", "already_merged"):
            outcome = "success"
            tier = "success_with_attention" if attention else "success"
            return outcome, tier
        if value in ("waiting_human", "wait_human"):
            return "waiting_human", "waiting_human"
        if value in ("blocked", "block"):
            return "blocked", "blocked"
        if value in ("failed", "fail", "error"):
            return "failed", "failed"
        return value or "unknown", value or "unknown"
    if value in ("ok", "success", "completed", "attention", "done"):
        tier = "success_with_attention" if attention or value == "attention" else "success"
        return "success", tier
    if value in ("blocking", "blocked"):
        return "blocked", "blocked"
    if value in ("failed", "fail", "error"):
        return "failed", "failed"
    if value in ("waiting_human", "wait_human"):
        return "waiting_human", "waiting_human"
    return value or "unknown", value or "unknown"


def _anomalies(consumption: dict, extra: dict, workflow: dict[str, Any]) -> list[str]:
    tags: set[str] = set()
    for session in consumption.get("sessions") or []:
        if not isinstance(session, dict):
            continue
        reason = str(session.get("end_reason") or "").lower()
        if session.get("open"):
            tags.add("open_session")
        if any(word in reason for word in ("budget", "timeout", "max-tokens", "max_tokens")):
            tags.add("budget_or_timeout")
        if reason in ("aborted", "error"):
            tags.add(reason)
        if "give_up" in reason:
            tags.add("force_closed")
    if workflow.get("review_extensions"):
        tags.add("review_extended")
    if workflow.get("review_blocking"):
        tags.add("review_rework")
    if workflow.get("review_attention"):
        tags.add("review_attention")
    if extra.get("last_turn_reason") in ("step_budget_exhausted", "turn_timeout", "max-tokens"):
        tags.add("budget_or_timeout")
    if extra.get("last_test") is False:
        tags.add("test_failed")
    if extra.get("degraded"):
        tags.add("degraded")
    return sorted(tags)


def build_run_record(
    consumption: dict | None,
    *,
    kind: str,
    task_id: str,
    title: str = "",
    status: str = "",
    output_dir: Path | str | None = None,
    artifacts_dir: Path | str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一次任务的消耗、产物和 review 状态归一成 RunRecord。"""
    consumption = consumption or {}
    extra = extra or {}
    task_type = normalize_kind(kind)
    out = Path(output_dir).expanduser() if output_dir else None
    artifacts = Path(artifacts_dir).expanduser() if artifacts_dir else (
        out / "artifacts" if out else None
    )
    workflow = _workflow_metrics(
        _read_json(artifacts / "workflow_state.json") if artifacts else None
    )
    if task_type == "bug_fix":
        repair = _read_json(out / "repair_state.json") if out else None
        if repair:
            workflow["review_blocking"] = 0
            workflow["review_attention"] = 0
            extra = {
                **extra,
                "repair_phase": repair.get("phase"),
                "repair_next_action": repair.get("next_action"),
                "repair_attempt": repair.get("attempt"),
                "last_test": repair.get("last_test"),
            }
    roles = consumption.get("roles") or []
    sessions = consumption.get("sessions") or []
    review_roles = [
        role for role in roles
        if isinstance(role, dict) and "review" in str(role.get("role") or "").lower()
    ]
    review_elapsed = sum(_num(role.get("elapsed_s")) or 0.0 for role in review_roles)
    totals = consumption.get("totals") or {}
    attention = max(
        _int(workflow.get("review_attention")),
        _int(extra.get("attention")),
    )
    blocking = max(
        _int(workflow.get("review_blocking")),
        _int(extra.get("blocking")),
    )
    outcome, tier = _outcome_for(task_type, status, attention)
    metrics = {
        "elapsed_s": round(_num(totals.get("wall_elapsed_s")) or 0.0, 3),
        "elapsed_sum_s": round(_num(totals.get("elapsed_s")) or 0.0, 3),
        "steps": _int(totals.get("steps")),
        "tool_calls": _int(totals.get("tool_calls")),
        "sessions": _int(totals.get("sessions")),
        "tokens_in": _int(totals.get("tokens_in")),
        "tokens_out": _int(totals.get("tokens_out")),
        "compact_tokens": _int(totals.get("compact_tokens")),
        "review_elapsed_s": round(review_elapsed, 3),
        "review_rounds": _int(workflow.get("review_rounds")),
        "review_extensions": _int(workflow.get("review_extensions")),
        "review_blocking": blocking,
        "review_attention": attention,
        "review_findings": _int(workflow.get("review_findings")),
    }
    run_id = f"{task_type}:{task_id}:{time.time_ns()}"
    record_extra = dict(extra)
    record_extra.pop("attention", None)
    record_extra.pop("blocking", None)
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "recorded_at": _now(),
        "task_type": task_type,
        "kind": kind,
        "task_id": task_id,
        "title": title,
        "status": status,
        "outcome": outcome,
        "quality": {
            "tier": tier,
            "outcome": outcome,
            "review_blocking": blocking,
            "review_attention": attention,
            "human_accepted": extra.get("human_accepted"),
        },
        "metrics": metrics,
        "roles": roles,
        "anomalies": _anomalies(consumption, extra, {
            **workflow,
            "review_extensions": metrics["review_extensions"],
            "review_blocking": blocking,
            "review_attention": attention,
        }),
        "artifacts": {
            "output_dir": str(out) if out else None,
            "workflow_state": str(artifacts / "workflow_state.json") if artifacts else None,
            "report": extra.get("report"),
            "consumption": str(out / "consumption.json") if out else None,
        },
        "root_log": consumption.get("root_log"),
        "root_session_id": consumption.get("root_session_id"),
        "extra": record_extra,
        "sessions_count": len(sessions),
    }


def _p90(values: list[float]) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(0.9 * len(ordered)) - 1)
    return ordered[index]


def compute_baseline(
    history: list[dict],
    run_record: dict,
) -> dict[str, Any]:
    """按 task_type（优先同质量层）计算历史 best/worst/avg/median/P90。"""
    task_type = run_record.get("task_type")
    outcome = run_record.get("outcome")
    tier = (run_record.get("quality") or {}).get("tier")

    def same(predicate) -> list[dict]:
        return [
            item for item in history
            if item.get("task_type") == task_type and predicate(item)
        ]

    candidates = same(lambda x: (x.get("quality") or {}).get("tier") == tier)
    scope = "same_task_type_and_quality"
    if not candidates:
        candidates = same(lambda x: x.get("outcome") == outcome)
        scope = "same_task_type_and_outcome"
    if not candidates:
        candidates = same(lambda x: True)
        scope = "same_task_type"
    current_metrics = run_record.get("metrics") or {}
    metrics: dict[str, Any] = {}
    for name in BASELINE_METRICS:
        values: list[float] = []
        for item in candidates:
            value = _num((item.get("metrics") or {}).get(name))
            if value is not None:
                values.append(value)
        if not values:
            continue
        current = _num(current_metrics.get(name))
        average = sum(values) / len(values)
        delta_pct = None
        if current is not None and average != 0:
            delta_pct = round((current - average) / abs(average) * 100, 1)
        metrics[name] = {
            "current": current,
            "best": min(values),
            "worst": max(values),
            "average": round(average, 3),
            "median": round(statistics.median(values), 3),
            "p90": round(_p90(values), 3),
            "delta_pct": delta_pct,
        }
    return {
        "scope": scope if candidates else "no_history",
        "sample_count": len(candidates),
        "metrics": metrics,
        "note": (
            "best/worst 按指标数值最小/最大统计（这些成本指标越低越好）；"
            "小样本同时看 sample_count 与 median/P90。"
        ),
    }


def _review_messages(run_record: dict, baseline: dict) -> list[dict[str, str]]:
    system = (
        "你是 bwrap 任务的轻量复盘 Agent。你只读取调用方给出的运行摘要，不得调用工具、"
        "不得修改任何文件、不得编造输入中没有的日志或事件。\n"
        "请输出严格 JSON 对象，不要 Markdown 代码块，字段为：\n"
        "{\n"
        '  "findings": [{"tag": "问题标签", "severity": "high|medium|low", '
        '"reason": "基于输入的解释", "evidence": ["会话ID/指标/产物路径"], '
        '"architecture_cause": "架构原因"}],\n'
        '  "improvement_suggestions": [{"target": "模块/流程", '
        '"priority": "high|medium|low", "suggestion": "可执行建议"}]\n'
        "}\n"
        "findings 最多 5 条。若没有异常，findings 和 improvement_suggestions 返回空数组。"
        "不能把推测写成确定事实。"
    )
    payload = {
        "run_record": {
            "task_type": run_record.get("task_type"),
            "task_id": run_record.get("task_id"),
            "outcome": run_record.get("outcome"),
            "quality": run_record.get("quality"),
            "metrics": run_record.get("metrics"),
            "roles": run_record.get("roles"),
            "anomalies": run_record.get("anomalies"),
            "extra": run_record.get("extra"),
        },
        "baseline_comparison": baseline,
    }
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": "请复盘以下任务运行摘要：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)[:24000],
        },
    ]


def _complete_review(messages: list[dict[str, str]], timeout: float) -> tuple[str, dict]:
    from bwrap_agent import llm

    usage: dict[str, Any] = {}
    finish: dict[str, Any] = {}
    message = llm.complete(
        messages,
        log=None,
        usage_out=usage,
        finish_out=finish,
        timeout=timeout,
        stream=False,
    )
    return str(message.get("content") or ""), usage


def _parse_review_response(text: str) -> dict[str, Any]:
    content = (text or "").strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[-1]
        if content.rstrip().endswith("```"):
            content = content.rstrip()[:-3].rstrip()
    start = content.find("{")
    if start < 0:
        raise ValueError("复盘 Agent 没有返回 JSON 对象")
    data, _ = json.JSONDecoder().raw_decode(content[start:])
    if not isinstance(data, dict):
        raise ValueError("复盘 Agent 返回值不是 JSON 对象")
    findings = data.get("findings")
    suggestions = data.get("improvement_suggestions")
    findings = [item for item in findings if isinstance(item, dict)] \
        if isinstance(findings, list) else []
    suggestions = [item for item in suggestions if isinstance(item, dict)] \
        if isinstance(suggestions, list) else []
    return {
        "findings": findings[:5],
        "improvement_suggestions": suggestions[:5],
    }


def _fallback_review(run_record: dict, baseline: dict) -> tuple[list[dict], list[dict]]:
    findings: list[dict] = []
    suggestions: list[dict] = []
    for tag in run_record.get("anomalies") or []:
        findings.append({
            "tag": tag,
            "severity": "medium",
            "reason": f"运行摘要中出现异常：{tag}",
            "evidence": [
                f"run_id={run_record.get('run_id')}",
                f"metrics={run_record.get('metrics')}",
            ],
            "architecture_cause": "确定性采集发现异常，轻量复盘 Agent 未给出解释。",
        })
    metric_suggestions = {
        "elapsed_s": "分析阶段耗时与等待时间占比，减少重复扫描和串行等待。",
        "steps": "检查 root 是否重复验证或偏离 next 状态机。",
        "tool_calls": "合并重复工具调用，优先使用摘要与证据索引。",
        "review_elapsed_s": "缩小 review 范围，复用上一轮已验证证据。",
        "review_rounds": "限制不必要的 review 轮次，前移确定性校验。",
        "review_extensions": "检查 review 通过后再次修改 draft 的原因。",
    }
    for name, item in (baseline.get("metrics") or {}).items():
        delta = item.get("delta_pct")
        if delta is not None and delta > 30 and name in metric_suggestions:
            findings.append({
                "tag": f"above_baseline:{name}",
                "severity": "medium",
                "reason": f"{name} 比历史平均值高 {delta}%",
                "evidence": [f"baseline_scope={baseline.get('scope')}",
                             f"avg={item.get('average')}", f"current={item.get('current')}"],
                "architecture_cause": "历史基线对比自动发现偏差。",
            })
            suggestions.append({
                "target": name,
                "priority": "medium",
                "suggestion": metric_suggestions[name],
            })
    return findings[:5], suggestions[:5]


def cleanup_old_logs(
    log_dir: Path | str | None = None,
    *,
    days: int | None = None,
) -> dict[str, Any]:
    """按日期目录清理旧 Agent 运行日志，不触碰故障证据日志。"""
    target = Path(log_dir).expanduser() if log_dir else Path(config.LOG_DIR)
    keep_days = _retention_days() if days is None else max(1, int(days))
    dirs = retention.plan_cleanup(target, days=keep_days)
    files, size = retention.stats_cleanup(dirs)
    removed = retention.apply_cleanup(dirs, log_dir=target)
    return {
        "enabled": True,
        "log_dir": str(target),
        "days": keep_days,
        "removed_dirs": removed,
        "files": files,
        "bytes": size,
        "planned_dirs": [str(d) for d in dirs],
    }


def review_task_completion(
    consumption: dict | None,
    *,
    kind: str,
    task_id: str,
    title: str = "",
    status: str = "",
    output_dir: Path | str | None = None,
    artifacts_dir: Path | str | None = None,
    extra: dict[str, Any] | None = None,
    ledger_path: Path | str | None = None,
    run_agent: bool = True,
    cleanup: bool = True,
    log_dir: Path | str | None = None,
    completer: Callable[[list[dict[str, str]], float], tuple[str, dict]] | None = None,
) -> dict[str, Any]:
    """记录一次任务运行、生成基线对比和复盘，并在落盘后清理旧日志。"""
    record = build_run_record(
        consumption,
        kind=kind,
        task_id=task_id,
        title=title,
        status=status,
        output_dir=output_dir,
        artifacts_dir=artifacts_dir,
        extra=extra,
    )
    paths = _state_paths(ledger_path)
    prior_runs = _read_jsonl(paths["runs"])
    baseline = compute_baseline(prior_runs, record)
    out = Path(output_dir).expanduser() if output_dir else None
    if out:
        _write_atomic(
            out / "run_record.json",
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        )
    _append_jsonl(paths["runs"], record)
    messages = _review_messages(record, baseline)
    agent: dict[str, Any] = {
        "enabled": bool(run_agent),
        "ran": False,
        "model": os.environ.get("COMPLETION_MODEL") or None,
        "usage": {},
        "elapsed_s": None,
        "error": None,
    }
    findings: list[dict] = []
    suggestions: list[dict] = []
    if run_agent:
        started = time.monotonic()
        try:
            call = completer or _complete_review
            text, usage = call(messages, _review_timeout())
            parsed = _parse_review_response(text)
            findings = parsed["findings"]
            suggestions = parsed["improvement_suggestions"]
            agent["ran"] = True
            agent["usage"] = usage if isinstance(usage, dict) else {}
        except Exception as exc:
            agent["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        agent["elapsed_s"] = round(time.monotonic() - started, 3)
    if not agent["ran"]:
        findings, suggestions = _fallback_review(record, baseline)
    review = {
        "schema_version": SCHEMA_VERSION,
        "recorded_at": _now(),
        "task_type": record["task_type"],
        "task_id": record["task_id"],
        "outcome": record["outcome"],
        "run_id": record["run_id"],
        "run_record_path": str(out / "run_record.json") if out else None,
        "consumption_path": str(out / "consumption.json") if out else None,
        "metrics": record["metrics"],
        "quality": record["quality"],
        "anomalies": record["anomalies"],
        "baseline_comparison": baseline,
        "findings": findings,
        "improvement_suggestions": suggestions,
        "agent": agent,
        "cleanup": {"enabled": bool(cleanup), "pending": bool(cleanup)},
    }
    if out:
        _write_atomic(
            out / "review.json",
            json.dumps(review, ensure_ascii=False, indent=2) + "\n",
        )
    # 先把复盘记录（含自动清理前的状态）完整落盘，再做任何删除。
    _append_jsonl(paths["reviews"], review)
    _write_atomic(
        paths["reviews_md"],
        render_reviews_markdown(_read_jsonl(paths["reviews"])),
    )
    if out and not (out / "review.json").is_file():
        raise RuntimeError("review.json 落盘校验失败，跳过旧日志清理")
    cleanup_result: dict[str, Any]
    if cleanup:
        try:
            cleanup_result = cleanup_old_logs(log_dir=log_dir)
        except Exception as exc:
            cleanup_result = {"enabled": True, "error": f"{type(exc).__name__}: {exc}"}
    else:
        cleanup_result = {"enabled": False}
    review["cleanup"] = cleanup_result
    if out:
        _write_atomic(
            out / "review.json",
            json.dumps(review, ensure_ascii=False, indent=2) + "\n",
        )
    _replace_jsonl_record(paths["reviews"], review)
    _write_atomic(paths["reviews_md"], render_reviews_markdown(_read_jsonl(paths["reviews"])))
    return review


def _fmt_seconds(value: Any) -> str:
    number = _num(value)
    if number is None:
        return "-"
    if number < 60:
        return f"{number:.1f}s"
    minutes, seconds = divmod(number, 60)
    return f"{int(minutes)}m{seconds:.0f}s"


def render_reviews_markdown(records: list[dict]) -> str:
    lines = ["# bwrap 任务复盘", ""]
    if not records:
        return lines[0] + "\n\n（暂无记录）\n"
    for review in records:
        metrics = review.get("metrics") or {}
        quality = review.get("quality") or {}
        baseline = review.get("baseline_comparison") or {}
        lines.append(
            f"## {review.get('recorded_at', '-')} · {review.get('task_type', '-')} · "
            f"{review.get('task_id', '-')} · {review.get('outcome', '-')}"
        )
        lines.append(
            f"- 质量层级：{quality.get('tier', '-')}；基线："
            f"{baseline.get('scope', '-')}（样本 {baseline.get('sample_count', 0)}）"
        )
        lines.append(
            f"- 指标：耗时 {_fmt_seconds(metrics.get('elapsed_s'))}；步数 {metrics.get('steps', 0)}；"
            f"工具 {metrics.get('tool_calls', 0)}；token {metrics.get('tokens_in', 0)}/"
            f"{metrics.get('tokens_out', 0)}；review {_fmt_seconds(metrics.get('review_elapsed_s'))}"
            f"（{metrics.get('review_rounds', 0)} 轮，extend {metrics.get('review_extensions', 0)} 次）"
        )
        if review.get("agent"):
            agent = review["agent"]
            state = "已运行" if agent.get("ran") else "未运行"
            lines.append(
                f"- 复盘 Agent：{state}；{agent.get('error') or '无错误'}"
            )
        findings = review.get("findings") or []
        if findings:
            lines.append("- 发现：")
            for item in findings:
                lines.append(
                    f"  - [{item.get('severity', '-')}] {item.get('tag', '-')}："
                    f"{item.get('reason', '-')}"
                )
        else:
            lines.append("- 发现：无")
        suggestions = review.get("improvement_suggestions") or []
        if suggestions:
            lines.append("- 建议：")
            for item in suggestions:
                lines.append(
                    f"  - [{item.get('priority', '-')}] {item.get('target', '-')}："
                    f"{item.get('suggestion', '-')}"
                )
        cleanup = review.get("cleanup") or {}
        if cleanup.get("pending"):
            lines.append("- 日志清理：待执行（复盘记录已先落盘）")
        elif cleanup.get("enabled"):
            lines.append(
                f"- 日志清理：保留 {cleanup.get('days')} 天，"
                f"删除 {cleanup.get('removed_dirs', 0)} 个日期目录 "
                f"（{cleanup.get('files', 0)} 个文件，{cleanup.get('bytes', 0)} 字节）"
                + (f"；错误：{cleanup['error']}" if cleanup.get("error") else "")
            )
        else:
            lines.append("- 日志清理：未执行")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m bwrap_agent.commands.task_review",
        description="记录任务运行、基线对比并生成轻量复盘",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    review = sub.add_parser("review", help="记录并复盘一个已完成任务")
    review.add_argument("--kind", required=True)
    review.add_argument("--task-id", required=True)
    review.add_argument("--session-log", required=True)
    review.add_argument("--title", default="")
    review.add_argument("--status", default="")
    review.add_argument("--output-dir", default=None)
    review.add_argument("--ledger", default=None)
    review.add_argument("--extra-json", default=None)
    review.add_argument("--no-agent", action="store_true")
    review.add_argument("--no-cleanup", action="store_true")
    show = sub.add_parser("show", help="显示复盘台账")
    show.add_argument("--ledger", default=None)
    show.add_argument("--json", action="store_true")
    baseline = sub.add_parser("baseline", help="显示某任务类型的历史基线")
    baseline.add_argument("--kind", required=True)
    baseline.add_argument("--ledger", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "review":
        extra = json.loads(args.extra_json) if args.extra_json else {}
        extra = extra if isinstance(extra, dict) else {}
        try:
            consumption = record_consumption(
                args.session_log,
                kind=args.kind,
                task_id=args.task_id,
                title=args.title,
                status=args.status,
                output_dir=args.output_dir,
                extra=extra,
                ledger_path=args.ledger,
            )
        except Exception as exc:
            print(f"消耗记录失败：{exc}", file=sys.stderr)
            return 2
        review = review_task_completion(
            consumption,
            kind=args.kind,
            task_id=args.task_id,
            title=args.title,
            status=args.status,
            output_dir=args.output_dir,
            extra=extra,
            ledger_path=args.ledger,
            run_agent=not args.no_agent,
            cleanup=not args.no_cleanup,
        )
        print(json.dumps({
            "ok": True,
            "task_id": review["task_id"],
            "task_type": review["task_type"],
            "outcome": review["outcome"],
            "baseline_scope": review["baseline_comparison"].get("scope"),
            "findings": len(review.get("findings") or []),
            "review_path": str(
                Path(args.output_dir).expanduser() / "review.json"
            ) if args.output_dir else None,
        }, ensure_ascii=False, indent=2))
        return 0
    paths = _state_paths(args.ledger)
    if args.command == "show":
        records = _read_jsonl(paths["reviews"])
        if args.json:
            print(json.dumps(records, ensure_ascii=False, indent=2))
        else:
            print(render_reviews_markdown(records), end="")
        return 0
    if args.command == "baseline":
        task_type = normalize_kind(args.kind)
        records = [
            item for item in _read_jsonl(paths["runs"])
            if item.get("task_type") == task_type
        ]
        print(json.dumps({
            "task_type": task_type,
            "sample_count": len(records),
            "outcomes": dict(Counter(item.get("outcome") for item in records)),
        }, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
