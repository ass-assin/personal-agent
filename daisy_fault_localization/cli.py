"""daisy_fault_localization 命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .artifact_check import check_artifacts, normalize_worker_status
from .branches import (
    extend_review_budget,
    list_branches,
    propose_hypothesis_branch,
)
from .evidence_check import verify_evidence
from .git_scan import scan_git_history
from .log_tools import scan_log_overview, search_logs, slice_log
from .long_line_scan import scan_long_lines
from .report_builder import (
    build_draft_template,
    build_report_from_draft,
    preflight_report_draft,
)
from .report_validation import validate_report_file
from .tasks import AnalysisTask, TaskError
from .trace_scan import scan_trace_references
from .validation import validate_workflow
from .workflow import finalize_workflow, next_workflow, prepare_workspace
from .state import load_state


DEFAULT_DAISY_ROOT = Path.home() / "code-for-dev" / "daisy"


def _resolve_daisy_root(value: str | None) -> Path:
    if value and value.strip():
        return Path(value).expanduser()
    configured = os.environ.get("DAISY_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_DAISY_ROOT


def _load_issue_info(args: argparse.Namespace) -> Any:
    if args.issue_info_json:
        try:
            return json.loads(args.issue_info_json)
        except json.JSONDecodeError as exc:
            raise TaskError(f"--issue-info-json 不是合法 JSON：{exc}") from exc
    try:
        return json.loads(Path(args.issue_info_file).expanduser().read_text(encoding="utf-8"))
    except OSError as exc:
        raise TaskError(f"无法读取 issue-info 文件：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise TaskError(f"issue-info 文件不是合法 JSON：{exc}") from exc


def _prepare(args: argparse.Namespace) -> int:
    if not args.issue_id and not args.issue_root:
        raise TaskError("prepare 需要 --issue-id 或 --issue-root")
    if args.issue_root:
        issue_root = Path(args.issue_root).expanduser()
        issue_id = args.issue_id or issue_root.name
    else:
        issue_root = Path("work") / args.issue_id
        issue_id = args.issue_id
    logs_dir = (
        Path(args.logs_dir).expanduser()
        if args.logs_dir
        else issue_root / "faults"
    )
    output_dir = (
        Path(args.output_dir).expanduser()
        if args.output_dir
        else issue_root / "analysis"
    )
    task = AnalysisTask.from_values(
        issue_id=issue_id,
        daisy_root=str(_resolve_daisy_root(args.daisy_root)),
        logs_dir=str(logs_dir),
        output_dir=str(output_dir),
        issue_info=_load_issue_info(args),
    )
    summary = prepare_workspace(task)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _git_scan(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    code_files = Path(args.code_files).expanduser().resolve() if args.code_files else None
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = scan_git_history(
        task,
        code_files_path=code_files,
        output_path=output,
        max_files=args.max_files,
        max_commits=args.max_commits,
        max_diff_lines=args.max_diff_lines,
        max_bytes=args.max_bytes,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _validate_report(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task) if args.task else None
    if args.report:
        report = Path(args.report).expanduser().resolve()
    elif task is not None:
        report = task.output_dir / "report.json"
    else:
        raise TaskError("validate-report 需要 --task 或 --report")
    if args.artifacts:
        artifacts = Path(args.artifacts).expanduser().resolve()
    elif task is not None:
        artifacts = task.output_dir / "artifacts"
    else:
        artifacts = None
    result = validate_report_file(
        report,
        artifacts_dir=artifacts,
        require_artifacts=args.require_artifacts,
        allow_partial=args.allow_partial,
    )
    for warning in result.warnings:
        print(f"[fault-localization] warning: {warning}", file=sys.stderr)
    if not result.valid:
        for error in result.errors:
            print(f"[fault-localization] invalid: {error}", file=sys.stderr)
        return 2
    print(
        f"[fault-localization] valid report: {report} "
        f"component={result.component} confidence={result.confidence}"
    )
    return 0


def _build_report(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    summary = build_report_from_draft(
        task,
        draft_path=args.input,
        output_path=args.output,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _preflight_draft(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    summary = preflight_report_draft(
        task,
        draft_path=args.input,
        write=not args.check,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _draft_template(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = build_draft_template(
        task,
        component=args.component,
        output_path=output,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _long_line_scan(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = scan_long_lines(
        task,
        output_path=output,
        min_chars=args.min_chars,
        max_records=args.max_records,
        max_stdout_lines=args.max_stdout_lines,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _log_overview(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = scan_log_overview(task, output_path=output)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _log_slice(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = slice_log(
        task,
        file=args.file,
        start_line=args.start_line,
        end_line=args.end_line,
        start_time=args.start_time,
        end_time=args.end_time,
        max_lines=args.max_lines,
        output_path=output,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _log_search(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = search_logs(
        task,
        pattern=args.pattern,
        file=args.file,
        scope=args.scope,
        start_time=args.start_time,
        end_time=args.end_time,
        max_matches=args.max_matches,
        output_path=output,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _trace_scan(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = scan_trace_references(
        task,
        source_paths=args.source,
        output_path=output,
        max_candidates=args.max_candidates,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _verify_evidence(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    report = Path(args.report).expanduser().resolve() if args.report else None
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = verify_evidence(
        task,
        report_path=report,
        output_path=output,
    )
    for warning in summary.get("warnings", []):
        print(f"[fault-localization] warning: {warning}", file=sys.stderr)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.strict and summary.get("warnings"):
        return 2
    return 0


def _check_artifacts(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    statuses: dict[str, str] = {}
    for item in args.worker_status or []:
        if "=" not in item:
            raise TaskError(f"--worker-status 需要 role=status 形式：{item!r}")
        role, value = item.split("=", 1)
        if role not in ("kb", "log-key-facts", "log", "code-explore", "code-read", "git"):
            raise TaskError(f"--worker-status 角色未知：{role}")
        statuses[role] = normalize_worker_status(value)
    notes: dict[str, str] = {}
    for item in args.worker_note or []:
        if "=" not in item:
            raise TaskError(f"--worker-note 需要 role=note 形式：{item!r}")
        role, value = item.split("=", 1)
        if role not in ("kb", "log-key-facts", "log", "code-explore", "code-read", "git"):
            raise TaskError(f"--worker-note 角色未知：{role}")
        if not value.strip():
            raise TaskError(f"--worker-note 备注不能为空：{item!r}")
        notes[role] = value.strip()
    output = Path(args.output).expanduser().resolve() if args.output else None
    summary = check_artifacts(
        task,
        roles=args.role,
        worker_statuses=statuses,
        worker_notes=notes,
        allow_partial=args.allow_partial,
        output_path=output,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if (
        args.required
        and summary.get("status") == "attention"
    ):
        return 2
    if (
        args.required
        and summary.get("status") == "partial"
        and not args.allow_partial
    ):
        return 2
    return 0


def _parse_worker_updates(
    args: argparse.Namespace,
) -> tuple[dict[str, str], dict[str, str]]:
    statuses: dict[str, str] = {}
    for item in args.worker_status or []:
        if "=" not in item:
            raise TaskError(f"--worker-status 需要 role=status 形式：{item!r}")
        role, value = item.split("=", 1)
        if role not in ("kb", "log-key-facts", "log", "code-explore", "code-read", "git"):
            raise TaskError(f"--worker-status 角色未知：{role}")
        statuses[role] = normalize_worker_status(value)
    notes: dict[str, str] = {}
    for item in args.worker_note or []:
        if "=" not in item:
            raise TaskError(f"--worker-note 需要 role=note 形式：{item!r}")
        role, value = item.split("=", 1)
        if role not in ("kb", "log-key-facts", "log", "code-explore", "code-read", "git"):
            raise TaskError(f"--worker-note 角色未知：{role}")
        if not value.strip():
            raise TaskError(f"--worker-note 备注不能为空：{item!r}")
        notes[role] = value.strip()
    return statuses, notes


def _validate(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    statuses, notes = _parse_worker_updates(args)
    summary = validate_workflow(
        task,
        roles=args.role,
        worker_statuses=statuses,
        worker_notes=notes,
        allow_partial=True if args.allow_partial else None,
        component=args.component,
        report_path=args.report,
        require_report=args.require_report,
        strict_evidence=args.strict_evidence,
        source="validate",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["status"] == "blocking":
        return 2
    if args.required and summary["status"] == "attention":
        return 2
    return 0


def _next(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    summary = next_workflow(
        task,
        component=args.component,
        allow_partial=True if args.allow_partial else None,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 2 if summary.get("status") == "blocked" else 0


def _advance_roles(
    task: AnalysisTask,
    explicit: list[str] | None,
) -> list[str]:
    if explicit:
        return list(explicit)
    artifacts = task.output_dir / "artifacts"
    roles = ["kb", "log"]
    if (artifacts / "log_key_facts.md").is_file():
        roles.append("log-key-facts")
    if (artifacts / "code_explore.json").is_file() or (
        artifacts / "code_analysis.md"
    ).is_file():
        roles.append("code-explore")
    state = load_state(task)
    if state.get("component") == "Daisy组件":
        if (artifacts / "code_files.md").is_file():
            roles.append("code-read")
        if (artifacts / "git_history_analysis.md").is_file():
            roles.append("git")
    return roles


def _advance(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    statuses, notes = _parse_worker_updates(args)
    validation = validate_workflow(
        task,
        roles=_advance_roles(task, args.role),
        worker_statuses=statuses,
        worker_notes=notes,
        allow_partial=True if args.allow_partial else None,
        component=args.component,
        report_path=args.report,
        require_report=args.require_report,
        strict_evidence=args.strict_evidence,
        source="advance",
    )
    if validation["status"] == "blocking":
        print(
            json.dumps(
                {"status": "blocking", "validation": validation},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    summary = next_workflow(
        task,
        component=args.component,
        allow_partial=True if args.allow_partial else None,
    )
    print(
        json.dumps(
            {"validation": validation, "next": summary},
            ensure_ascii=False,
            indent=2,
        )
    )
    if args.required and validation["status"] == "attention":
        return 2
    return 2 if summary.get("status") == "blocked" else 0


def _finalize(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    summary = finalize_workflow(
        task,
        component=args.component,
        allow_partial=True if args.allow_partial else None,
        draft_path=args.input,
        report_path=args.report,
        strict_evidence=args.strict_evidence,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary.get("status") != "blocking":
        session_log = (
            getattr(args, "session_log", None)
            or os.environ.get("BWRAP_SESSION_LOG", "").strip()
            or None
        )
        if session_log:
            consumption_record = None
            extra = {
                "report": summary.get("report"),
                "phase": summary.get("phase"),
                "attention": len(summary.get("attention") or []),
                "blocking": len(summary.get("blocking") or []),
            }
            try:
                from bwrap_agent.commands.consumption import record_consumption

                title = (
                    str(task.issue_info.get("issue_description")
                        or task.issue_info.get("tcf_scene")
                        or "")
                    .strip()
                    .replace("\n", " ")[:160]
                )
                consumption_record = record_consumption(
                    session_log,
                    kind="fault-localization",
                    task_id=task.issue_id,
                    title=title,
                    status=str(summary.get("status") or "completed"),
                    output_dir=task.output_dir,
                    extra=extra,
                    ledger_path=getattr(args, "ledger", None),
                )
            except Exception as exc:  # 消耗记录不能破坏定界收口
                print(f"warning: 记录消耗台账失败：{exc}", file=sys.stderr)
            if consumption_record is not None:
                try:
                    from bwrap_agent.commands.task_review import (
                        review_enabled,
                        review_task_completion,
                    )

                    if review_enabled():
                        review_task_completion(
                            consumption_record,
                            kind="fault-localization",
                            task_id=task.issue_id,
                            title=title,
                            status=str(summary.get("status") or "completed"),
                            output_dir=task.output_dir,
                            extra=extra,
                            ledger_path=getattr(args, "ledger", None),
                        )
                except Exception as exc:  # 复盘不能破坏定界收口
                    print(f"warning: 生成任务复盘失败：{exc}", file=sys.stderr)
    return 2 if summary.get("status") == "blocking" else 0


def _branch_propose(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    summary = propose_hypothesis_branch(task, args.input)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _branch_list(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    print(
        json.dumps(
            {"branches": list_branches(task)},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _review_extend(args: argparse.Namespace) -> int:
    task = AnalysisTask.load(args.task)
    summary = extend_review_budget(task, confirm=args.confirm)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 2 if summary.get("status") == "blocked" else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m daisy_fault_localization",
        description="daisy 故障定界的外部确定性工作流工具（不修改 bwrap_agent）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare", help="校验任务并生成固定 prompts、spawn_plan")
    prepare.add_argument("--issue-id", default=None)
    prepare.add_argument(
        "--daisy-root",
        default=None,
        help="daisy 源码根目录；默认 $DAISY_ROOT，否则 ~/code-for-dev/daisy",
    )
    prepare.add_argument(
        "--issue-root",
        default=None,
        help="问题大目录，如 work/DEMO-005；子目录使用 faults/ 和 analysis/",
    )
    prepare.add_argument(
        "--logs-dir",
        default=None,
        help="日志目录；默认 <issue-root>/faults，未提供 issue-root 时为 work/<issue_id>/faults",
    )
    prepare.add_argument(
        "--output-dir",
        default=None,
        help="分析输出目录；默认 <issue-root>/analysis",
    )
    info = prepare.add_mutually_exclusive_group(required=True)
    info.add_argument("--issue-info-json")
    info.add_argument("--issue-info-file")
    prepare.set_defaults(func=_prepare)

    git_scan = sub.add_parser("git-scan", help="从 code_files.md 生成受限 git 历史证据")
    git_scan.add_argument("--task", required=True)
    git_scan.add_argument("--code-files", default=None)
    git_scan.add_argument("--output", default=None)
    git_scan.add_argument("--max-files", type=int, default=5)
    git_scan.add_argument("--max-commits", type=int, default=5)
    git_scan.add_argument("--max-diff-lines", type=int, default=80)
    git_scan.add_argument("--max-bytes", type=int, default=65536)
    git_scan.set_defaults(func=_git_scan)

    next_cmd = sub.add_parser(
        "next",
        help="根据持久化状态输出下一步确定性动作",
    )
    next_cmd.add_argument("--task", required=True)
    next_cmd.add_argument("--component", default=None)
    next_cmd.add_argument(
        "--allow-partial",
        action="store_true",
        help="持久化允许 partial 降级继续",
    )
    next_cmd.set_defaults(func=_next)

    advance = sub.add_parser(
        "advance",
        help="合并校验与下一步动作：validate 通过后直接返回 next 结果",
    )
    advance.add_argument("--task", required=True)
    advance.add_argument("--role", action="append", default=None)
    advance.add_argument(
        "--worker-status",
        action="append",
        default=None,
        metavar="ROLE=STATUS",
    )
    advance.add_argument(
        "--worker-note",
        action="append",
        default=None,
        metavar="ROLE=NOTE",
    )
    advance.add_argument("--allow-partial", action="store_true")
    advance.add_argument("--component", default=None)
    advance.add_argument("--report", default=None)
    advance.add_argument("--require-report", action="store_true")
    advance.add_argument("--strict-evidence", action="store_true")
    advance.add_argument(
        "--required",
        action="store_true",
        help="validation 为 attention 时返回非零退出码",
    )
    advance.set_defaults(func=_advance)

    validate_flow = sub.add_parser(
        "validate",
        help="统一校验 artifacts、报告证据，输出 ok/attention/blocking",
    )
    validate_flow.add_argument("--task", required=True)
    validate_flow.add_argument("--role", action="append", default=None)
    validate_flow.add_argument(
        "--worker-status",
        action="append",
        default=None,
        metavar="ROLE=STATUS",
    )
    validate_flow.add_argument(
        "--worker-note",
        action="append",
        default=None,
        metavar="ROLE=NOTE",
    )
    validate_flow.add_argument("--allow-partial", action="store_true")
    validate_flow.add_argument("--component", default=None)
    validate_flow.add_argument("--report", default=None)
    validate_flow.add_argument("--require-report", action="store_true")
    validate_flow.add_argument("--strict-evidence", action="store_true")
    validate_flow.add_argument(
        "--required",
        action="store_true",
        help="attention 时也返回非零退出码",
    )
    validate_flow.set_defaults(func=_validate)

    finalize_cmd = sub.add_parser(
        "finalize",
        help="一次完成产物校验、报告生成、报告校验与证据复核",
    )
    finalize_cmd.add_argument("--task", required=True)
    finalize_cmd.add_argument("--component", default=None)
    finalize_cmd.add_argument("--allow-partial", action="store_true")
    finalize_cmd.add_argument("--input", default=None, help="report_draft.json")
    finalize_cmd.add_argument("--report", default=None, help="report.json")
    finalize_cmd.add_argument("--strict-evidence", action="store_true")
    finalize_cmd.add_argument(
        "--session-log",
        default=None,
        help="根会话日志路径；省略时读取环境变量 BWRAP_SESSION_LOG",
    )
    finalize_cmd.add_argument(
        "--ledger",
        default=None,
        help="全局消耗台账 JSONL 路径（默认 work/usage_ledger.jsonl）",
    )
    finalize_cmd.set_defaults(func=_finalize)

    branch_cmd = sub.add_parser(
        "branch",
        help="受控动态分支：root 提交计划，controller 校验并执行",
    )
    branch_sub = branch_cmd.add_subparsers(
        dest="branch_command", required=True
    )
    branch_propose = branch_sub.add_parser(
        "propose",
        help="提交 hypothesis 分支计划并生成受控分支",
    )
    branch_propose.add_argument("--task", required=True)
    branch_propose.add_argument("--input", required=True, help="branch_plan.json")
    branch_propose.set_defaults(func=_branch_propose)
    branch_list_cmd = branch_sub.add_parser(
        "list",
        help="查看当前任务的分支状态",
    )
    branch_list_cmd.add_argument("--task", required=True)
    branch_list_cmd.set_defaults(func=_branch_list)

    review_extend = sub.add_parser(
        "review-extend",
        help="人工确认后扩容 review 预算，并在当前草案上原地续审",
    )
    review_extend.add_argument("--task", required=True)
    review_extend.add_argument(
        "--confirm",
        action="store_true",
        help="确认对当前 report_draft 追加一次审核",
    )
    review_extend.set_defaults(func=_review_extend)

    validate = sub.add_parser("validate-report", help="校验五指山兼容报告")
    validate.add_argument("--task", default=None)
    validate.add_argument("--report", default=None)
    validate.add_argument("--artifacts", default=None)
    validate.add_argument("--require-artifacts", action="store_true")
    validate.add_argument(
        "--allow-partial",
        action="store_true",
        help="与 --require-artifacts 一起使用时允许 artifact_check 的 partial 状态",
    )
    validate.set_defaults(func=_validate_report)

    build_report = sub.add_parser(
        "build-report", help="从结构化 draft 确定性生成五指山兼容 report.json"
    )
    build_report.add_argument("--task", required=True)
    build_report.add_argument("--input", required=True, help="report_draft.json 路径")
    build_report.add_argument("--output", default=None)
    build_report.set_defaults(func=_build_report)

    preflight = sub.add_parser(
        "preflight-draft",
        help="送审前确定性校验 report_draft 并规范化引用路径",
    )
    preflight.add_argument("--task", required=True)
    preflight.add_argument("--input", default=None, help="report_draft.json 路径")
    preflight.add_argument("--check", action="store_true", help="只检查，不写回规范化结果")
    preflight.set_defaults(func=_preflight_draft)

    draft_template = sub.add_parser(
        "draft-template",
        help="从现有产物组装可编辑的 report_draft 模板（预填证据引用）",
    )
    draft_template.add_argument("--task", required=True)
    draft_template.add_argument("--component", default=None)
    draft_template.add_argument("--output", default=None)
    draft_template.set_defaults(func=_draft_template)

    long_line = sub.add_parser(
        "long-line-scan", help="解析日志长行并输出结构化执行证据"
    )
    long_line.add_argument("--task", required=True)
    long_line.add_argument("--output", default=None)
    long_line.add_argument("--min-chars", type=int, default=1024)
    long_line.add_argument("--max-records", type=int, default=200)
    long_line.add_argument("--max-stdout-lines", type=int, default=80)
    long_line.set_defaults(func=_long_line_scan)

    log_overview = sub.add_parser(
        "log-overview", help="生成 cleaned 日志的文件/大小/行数/首末时间概览"
    )
    log_overview.add_argument("--task", required=True)
    log_overview.add_argument("--output", default=None)
    log_overview.set_defaults(func=_log_overview)

    log_slice = sub.add_parser(
        "log-slice", help="按行号或显式时间范围提取带行号的日志片段"
    )
    log_slice.add_argument("--task", required=True)
    log_slice.add_argument("--file", required=True, help="logs_dir 下的日志路径或唯一 basename")
    log_slice.add_argument("--start-line", type=int, default=None)
    log_slice.add_argument("--end-line", type=int, default=None)
    log_slice.add_argument("--start-time", default=None)
    log_slice.add_argument("--end-time", default=None)
    log_slice.add_argument("--max-lines", type=int, default=200)
    log_slice.add_argument("--output", default=None)
    log_slice.set_defaults(func=_log_slice)

    log_search = sub.add_parser(
        "log-search",
        help="流式搜索日志关键词/错误/时间窗，不限制文件大小，返回相对路径和行号",
    )
    log_search.add_argument("--task", required=True)
    log_search.add_argument("--pattern", required=True, help="Python 正则表达式")
    log_search.add_argument("--file", default=None, help="只搜索指定日志文件")
    log_search.add_argument(
        "--scope",
        choices=("cleaned", "raw", "all"),
        default="cleaned",
        help="未指定 --file 时搜索范围为 cleaned/raw/all",
    )
    log_search.add_argument("--start-time", default=None)
    log_search.add_argument("--end-time", default=None)
    log_search.add_argument("--max-matches", type=int, default=100)
    log_search.add_argument("--output", default=None)
    log_search.set_defaults(func=_log_search)

    trace = sub.add_parser(
        "trace-scan", help="从产物提取外部文件引用并生成仓库候选"
    )
    trace.add_argument("--task", required=True)
    trace.add_argument("--source", action="append", default=None)
    trace.add_argument("--output", default=None)
    trace.add_argument("--max-candidates", type=int, default=10)
    trace.set_defaults(func=_trace_scan)

    evidence = sub.add_parser(
        "verify-evidence", help="root 的轻量引用/冲突事实复核"
    )
    evidence.add_argument("--task", required=True)
    evidence.add_argument("--report", default=None)
    evidence.add_argument("--output", default=None)
    evidence.add_argument("--strict", action="store_true")
    evidence.set_defaults(func=_verify_evidence)

    artifact_check = sub.add_parser(
        "check-artifacts",
        help="检查 worker 产物、KB 已读标记及 code_explore 结构",
    )
    artifact_check.add_argument("--task", required=True)
    artifact_check.add_argument("--role", action="append", default=None)
    artifact_check.add_argument(
        "--worker-status",
        action="append",
        default=None,
        metavar="ROLE=STATUS",
        help="worker 执行状态：running/completed/failed/timeout/error；"
        "失败/超时历史会持久化并触发 partial",
    )
    artifact_check.add_argument(
        "--worker-note",
        action="append",
        default=None,
        metavar="ROLE=NOTE",
        help="记录 worker 状态备注（如恢复原因），与 --worker-status 一起使用",
    )
    artifact_check.add_argument("--output", default=None)
    artifact_check.add_argument(
        "--required",
        action="store_true",
        help="被检查产物存在问题时返回非零退出码",
    )
    artifact_check.add_argument(
        "--allow-partial",
        action="store_true",
        help="与 --required 一起使用时允许 partial 降级继续；否则 partial 返回非零",
    )
    artifact_check.set_defaults(func=_check_artifacts)
    return parser


def main(argv: list[str] | None = None) -> int:
    options = _build_parser().parse_args(argv)
    try:
        return options.func(options)
    except TaskError as exc:
        print(f"[fault-localization] {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[fault-localization] 运行失败：{exc}", file=sys.stderr)
        return 1
