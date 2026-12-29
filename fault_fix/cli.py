#!/usr/bin/env python3.11
"""故障修改工作流 CLI。

  python3.11 -m fault_fix.cli scan
  python3.11 -m fault_fix.cli scan --ticket TCF-6658637
  python3.11 -m fault_fix.cli prepare TCF-6658637 --page-id 066f...
  python3.11 -m fault_fix.cli submit TCF-6658637 --repo /path/to/worktree \
      --branch dev7.0 --confirm
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys

from . import ispace, rdc, repair_state, runner, static_check, workflow

TZ8 = datetime.timezone(datetime.timedelta(hours=8))


def _dump(obj, pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(obj, ensure_ascii=False))


def cmd_scan(args) -> int:
    space_id = args.space_id or ispace.DEFAULT_SPACE_ID
    states = tuple(s.strip() for s in args.states.split(",") if s.strip())
    tickets = []
    if args.ticket:
        tickets = [(args.ticket, None)]
    else:
        try:
            candidates = rdc.query_my_candidates(states=states, role=args.role)
        except Exception as e:
            _dump(
                {
                    "generated_at": workflow._now(),
                    "ok": False,
                    "decision": "manual_evidence_review",
                    "error": str(e),
                    "summary": {"error": 1},
                },
                args.pretty,
            )
            return 2
        tickets = [
            (c["id"], c) for c in candidates[:max(1, int(args.limit))]
        ]
    items = []
    summary: dict[str, int] = {}
    for ticket, candidate in tickets:
        try:
            work_item = rdc.get_work_item(ticket)
            res = workflow.evaluate_ticket(
                ticket,
                work_item=work_item,
                space_id=space_id,
                max_pages=args.max_pages,
                states=states,
                window_days=args.window_days,
            )
        except Exception as e:
            res = {
                "ticket": {
                    "id": ticket,
                    "title": (candidate or {}).get("title", ""),
                    "state": (candidate or {}).get("state", ""),
                },
                "decision": "error",
                "eligible": False,
                "reason": f"执行异常: {type(e).__name__}: {str(e)[:200]}",
            }
        items.append(res)
        d = res.get("decision") or "error"
        summary[d] = summary.get(d, 0) + 1
    out = {
        "generated_at": workflow._now(),
        "ok": True,
        "space_id": space_id,
        "states": list(states),
        "role": args.role,
        "summary": summary,
        "items": items,
    }
    _dump(out, args.pretty)
    return 0


def cmd_run(args) -> int:
    try:
        states = tuple(
            s.strip() for s in str(args.states).split(",") if s.strip()
        )
        result = runner.run_once(
            tickets=args.tickets or None,
            limit=args.limit,
            states=states,
            role=args.role,
            space_id=args.space_id,
            page_id=args.page_id,
            max_pages=args.max_pages,
            repo=args.repo,
            base_branch=args.base_branch,
            worktree_path=args.worktree_path,
            fetch=not args.no_fetch,
            remote=args.remote,
            mode=args.mode,
            max_steps=args.max_steps,
            max_seconds=args.max_seconds,
            max_resume_rounds=args.max_resume_rounds,
            force=args.force,
            mcp_config=args.mcp_config,
        )
        _dump(result, args.pretty)
        return 0 if result.get("ok") else 1
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_prepare(args) -> int:
    try:
        out = workflow.prepare_ticket(
            args.ticket,
            space_id=args.space_id or ispace.DEFAULT_SPACE_ID,
            page_id=args.page_id,
            max_pages=args.max_pages,
            repo=args.repo,
            base_branch=args.base_branch,
            worktree_path=args.worktree_path,
            fetch=not args.no_fetch,
            remote=args.remote,
            reuse_existing=args.reuse_existing,
        )
        _dump(out, args.pretty)
        return 0 if out.get("prepared") else 1
    except Exception as e:
        _dump(
            {"prepared": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_reset(args) -> int:
    try:
        out = workflow.reset_ticket(
            args.ticket,
            repo=args.repo,
            base_commit=args.base_commit,
            clear_artifacts=args.clear_artifacts,
            fetch=not args.no_fetch,
            remote=args.remote,
        )
        _dump(out, args.pretty)
        return 0
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_submit(args) -> int:
    try:
        case = workflow.load_case(args.ticket)
        wt = case.get("worktree") or {}
        repo = args.repo or wt.get("worktree")
        branch = (
            args.branch
            or wt.get("target_branch")
            or wt.get("base_branch")
            or wt.get("branch")
        )
        if not repo:
            raise RuntimeError("缺少 --repo，且 case 中没有 worktree 信息")
        if not branch:
            raise RuntimeError("缺少 --branch，且 case 中没有分支信息")
        title = args.title
        summary = None
        if args.summary or args.summary_file:
            lines: list[str] = []
            for value in args.summary or []:
                lines.extend(value.splitlines())
            if args.summary_file:
                from pathlib import Path
                lines.extend(Path(args.summary_file).expanduser().read_text(encoding="utf-8").splitlines())
            summary = lines
        known_issues = None
        if args.known_issues or args.known_issues_file:
            issue_lines: list[str] = []
            for value in args.known_issues or []:
                issue_lines.extend(value.splitlines())
            if args.known_issues_file:
                from pathlib import Path
                issue_lines.extend(
                    Path(args.known_issues_file)
                    .expanduser()
                    .read_text(encoding="utf-8")
                    .splitlines()
                )
            known_issues = issue_lines
        out = workflow.submit_ticket(
            args.ticket,
            repo=repo,
            branch=branch,
            title=title,
            remote=args.remote,
            message=args.message,
            summary=summary,
            activity_id=args.activity_id,
            confirm=args.confirm,
            recheck=not args.no_recheck,
            known_issues=known_issues,
        )
        _dump(out, args.pretty)
        return 0 if out.get("ok") else 1
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_state_show(args) -> int:
    try:
        d = workflow.case_dir(args.ticket)
        _dump(
            {
                "ok": True,
                "state": repair_state.load_state(d),
                "attempts": repair_state.load_attempts(d),
            },
            args.pretty,
        )
        return 0
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_state_init(args) -> int:
    try:
        worktree = None
        try:
            worktree = (workflow.load_case(args.ticket) or {}).get("worktree")
        except RuntimeError:
            pass
        state = repair_state.init_state(
            workflow.case_dir(args.ticket),
            args.ticket,
            worktree=worktree,
            max_attempts=args.max_attempts,
            reset=args.reset,
        )
        _dump({"ok": True, "state": state}, args.pretty)
        return 0
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_state_transition(args) -> int:
    try:
        kwargs: dict[str, object] = {}
        if args.patch_step:
            kwargs["patch_step"] = args.patch_step
        state = repair_state.transition(
            workflow.case_dir(args.ticket),
            args.phase,
            reason=args.reason,
            next_action=args.next_action,
            **kwargs,
        )
        _dump({"ok": True, "state": state}, args.pretty)
        return 0
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_state_step(args) -> int:
    try:
        state = repair_state.set_patch_step(
            workflow.case_dir(args.ticket),
            args.step,
        )
        _dump({"ok": True, "state": state}, args.pretty)
        return 0
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_state_attempt(args) -> int:
    try:
        test = None
        if args.test_cmd is not None or args.exit_code is not None:
            test = {}
            if args.test_cmd is not None:
                test["command"] = args.test_cmd
            if args.exit_code is not None:
                test["exit_code"] = args.exit_code
        d = workflow.case_dir(args.ticket)
        record = repair_state.record_attempt(
            d,
            outcome=args.outcome,
            test=test,
            patch_hash=args.patch_hash,
            failure_signature=args.failure_signature,
            note=args.note,
            next_action=args.next_action,
        )
        _dump(
            {"ok": True, "record": record, "state": repair_state.load_state(d)},
            args.pretty,
        )
        return 0
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def cmd_check(args) -> int:
    try:
        options = static_check.CheckOptions(
            use_mypy=not args.no_mypy,
            use_flake8=not args.no_flake8,
            baseline=not args.no_baseline,
            include_tests=args.include_tests,
            max_args=args.max_args,
            max_line_length=args.max_line_length,
            timeout=args.timeout,
        )
        out = workflow.check_ticket(
            args.ticket,
            repo=args.repo,
            base_commit=args.base_commit,
            test_cmd=args.test_cmd,
            options=options,
            symbols=_parse_symbol_args(args.symbol),
            test_waiver=args.test_waiver,
        )
        _dump(out, args.pretty)
        return 0 if out.get("ok") else 1
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def _parse_symbol_args(values) -> list[tuple[str, str]]:
    symbols: list[tuple[str, str]] = []
    for raw in values or []:
        old, sep, new = str(raw).partition("=")
        old = old.strip()
        if not old:
            raise ValueError(f"符号映射不能为空: {raw!r}")
        symbols.append((old, new.strip() if sep else ""))
    return symbols


def cmd_impact(args) -> int:
    try:
        out = workflow.impact_ticket(
            args.ticket,
            repo=args.repo,
            base_commit=args.base_commit,
            mode=args.mode,
            symbols=_parse_symbol_args(args.symbol),
            test_waiver=args.test_waiver,
        )
        _dump(out, args.pretty)
        return 0 if args.mode == "plan" or out.get("ok") else 1
    except Exception as e:
        _dump(
            {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"},
            args.pretty,
        )
        return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="故障修改（RDC + 五指山 + Gerrit）工作流")
    sub = p.add_subparsers(dest="cmd")

    scan = sub.add_parser("scan", help="扫描我名下待处理故障单并给出是否可修改的结论")
    scan.add_argument("--ticket", help="只评估指定故障单")
    scan.add_argument("--states", default="实施中,待审核")
    scan.add_argument("--role", choices=("all", "locator", "owner"), default="all")
    scan.add_argument("--limit", type=int, default=20)
    scan.add_argument("--space-id", default=ispace.DEFAULT_SPACE_ID)
    scan.add_argument("--max-pages", type=int, default=5)
    scan.add_argument("--window-days", type=int, default=ispace.DEFAULT_WINDOW_DAYS)
    scan.add_argument("--pretty", action="store_true")
    scan.set_defaults(func=cmd_scan)

    run = sub.add_parser(
        "run",
        help="执行自动修复 runner：prepare/锁/agent fix/session 续跑/状态记录",
    )
    run.add_argument(
        "--once", action="store_true",
        help="只执行一轮扫描并退出（当前实现仅支持单轮，供 cron 调用）",
    )
    run.add_argument(
        "--ticket", action="append", dest="tickets",
        help="指定故障单（可重复；不指定则自动发现）",
    )
    run.add_argument(
        "--limit", type=int, default=1,
        help="自动发现时本轮最多处理工单数（默认 1）",
    )
    run.add_argument(
        "--states", default=",".join(rdc.STATES),
        help="自动发现的状态过滤，逗号分隔",
    )
    run.add_argument("--role", choices=("all", "locator", "owner"), default="all")
    run.add_argument("--space-id", default=ispace.DEFAULT_SPACE_ID)
    run.add_argument("--page-id", help="人工指定五指山页面 ID")
    run.add_argument("--max-pages", type=int, default=5)
    run.add_argument("--repo", help="首次创建隔离 worktree 的代码库路径")
    run.add_argument("--base-branch", help="首次创建 worktree 的基线分支")
    run.add_argument("--worktree-path", help="worktree 目录")
    run.add_argument("--no-fetch", action="store_true", help="跳过远端基线拉取")
    run.add_argument("--remote", default="origin")
    run.add_argument("--mode", default="workspace-write")
    run.add_argument("--max-steps", type=int, default=100)
    run.add_argument("--max-seconds", type=float, default=1800)
    run.add_argument(
        "--max-resume-rounds", type=int, default=3,
        help="首轮之后最多续跑轮数（默认 3）",
    )
    run.add_argument("--mcp-config", default=None)
    run.add_argument(
        "--force", action="store_true",
        help="忽略已有最终 runner 状态并重跑（仍受 repair_state 终态约束）",
    )
    run.add_argument("--pretty", action="store_true")
    run.set_defaults(func=cmd_run)

    prep = sub.add_parser("prepare", help="评估门禁并生成 case/context，可选创建隔离 worktree")
    prep.add_argument("ticket")
    prep.add_argument("--page-id", help="人工指定的五指山页面 ID（未自动匹配时使用）")
    prep.add_argument("--space-id", default=ispace.DEFAULT_SPACE_ID)
    prep.add_argument("--max-pages", type=int, default=5)
    prep.add_argument("--repo", help="用于创建隔离 worktree 的代码库路径")
    prep.add_argument("--base-branch", help="worktree 基线分支")
    prep.add_argument(
        "--worktree-path",
        help="worktree 目录（默认 work/fault-fix/<单号>/repo）",
    )
    prep.add_argument("--no-fetch", action="store_true", help="跳过远端基线拉取")
    prep.add_argument("--remote", default="origin", help="基线远端（默认 origin）")
    prep.add_argument(
        "--reuse-existing", action="store_true",
        help="复用已有有效 worktree 且不重置工作区/不清理运行产物",
    )
    prep.add_argument("--pretty", action="store_true")
    prep.set_defaults(func=cmd_prepare)

    reset = sub.add_parser("reset", help="把目标 worktree 重置到基线并清理未跟踪文件")
    reset.add_argument("ticket")
    reset.add_argument("--repo", help="要重置的 worktree（缺省取 case.worktree）")
    reset.add_argument("--base-commit", "--base", dest="base_commit")
    reset.add_argument("--no-fetch", action="store_true", help="跳过远端基线拉取")
    reset.add_argument("--remote", default="origin", help="基线远端（默认 origin）")
    reset.add_argument(
        "--clear-artifacts", action="store_true",
        help="同时清理 analysis/fix_notes/impact/static_check/state/attempts 并重置状态",
    )
    reset.add_argument("--pretty", action="store_true")
    reset.set_defaults(func=cmd_reset)

    submit = sub.add_parser("submit", help="提交到 Gerrit refs/for/<branch>（需 --confirm）")
    submit.add_argument("ticket")
    submit.add_argument("--repo", help="已修改并提交的工作区/隔离 worktree（缺省取 case.worktree）")
    submit.add_argument(
        "--branch",
        help="目标分支（缺省取 case.worktree.target_branch/base_branch）",
    )
    submit.add_argument("--remote", default="origin")
    submit.add_argument("--title", default=None)
    submit.add_argument(
        "--activity-id", "--commit-ticket", dest="activity_id",
        help="关联变更活动号（chgActivity）；缺省从代码查证结果自动解析，多个时必填",
    )
    submit.add_argument("--message")
    submit.add_argument(
        "--summary", action="append",
        help="修改思路条目，可重复；每条不超过 50 字（缺省读取 case 目录 fix_notes.md）",
    )
    submit.add_argument("--summary-file", help="修改思路文件，每行一条、每条不超过 50 字")
    submit.add_argument(
        "--known-issues", action="append",
        help="需要附在提交信息末尾的已发现问题，可重复（缺省读取 case 目录 known_issues.md）",
    )
    submit.add_argument(
        "--known-issues-file",
        help="已发现问题文件，每行一条，附在提交信息末尾",
    )
    submit.add_argument("--confirm", action="store_true")
    submit.add_argument("--no-recheck", action="store_true", help="跳过提交前门禁复检（不建议）")
    submit.add_argument("--pretty", action="store_true")
    submit.set_defaults(func=cmd_submit)

    impact_parser = sub.add_parser(
        "impact",
        help="运行影响面分析（plan/review），写入 impact.json/impact.md",
    )
    impact_parser.add_argument("ticket")
    impact_parser.add_argument("--repo", help="已修改的 worktree（缺省取 case.worktree）")
    impact_parser.add_argument(
        "--base-commit", "--base", dest="base_commit",
        help="比较基线（缺省取 case/state 的 base_commit）",
    )
    impact_parser.add_argument(
        "--mode", choices=("plan", "review"), default="review",
        help="plan 只记录影响计划；review 启用阻断门禁",
    )
    impact_parser.add_argument(
        "--symbol", action="append",
        help="显式改名/删除映射 OLD=NEW 或 OLD，可重复",
    )
    impact_parser.add_argument(
        "--test-waiver",
        help="Python 业务代码无测试变更时的自检说明（写入记录，不要求人工复核）",
    )
    impact_parser.add_argument("--pretty", action="store_true")
    impact_parser.set_defaults(func=cmd_impact)

    check = sub.add_parser(
        "check",
        help="运行增量静态检查和影响面 review（可选附加测试命令）",
    )
    check.add_argument("ticket")
    check.add_argument("--repo", help="已修改的 worktree（缺省取 case.worktree）")
    check.add_argument(
        "--base-commit", "--base", dest="base_commit",
        help="比较基线（缺省取 case/state 的 base_commit）",
    )
    check.add_argument("--test-cmd", help="额外执行的测试命令")
    check.add_argument(
        "--symbol", action="append",
        help="显式改名/删除映射 OLD=NEW 或 OLD，可重复",
    )
    check.add_argument(
        "--test-waiver",
        help="Python 业务代码无测试变更时的自检说明（写入记录，不要求人工复核）",
    )
    check.add_argument("--no-mypy", action="store_true")
    check.add_argument("--no-flake8", action="store_true")
    check.add_argument("--no-baseline", action="store_true")
    check.add_argument("--include-tests", action="store_true", help="同时检查测试文件")
    check.add_argument("--max-args", type=int, default=static_check.MAX_ARGS)
    check.add_argument(
        "--max-line-length", type=int, default=static_check.MAX_LINE_LENGTH
    )
    check.add_argument("--timeout", type=int, default=300)
    check.add_argument("--pretty", action="store_true")
    check.set_defaults(func=cmd_check)

    state = sub.add_parser("state", help="P0 任务状态：查看、迁移阶段、记录尝试")
    state_sub = state.add_subparsers(dest="state_cmd")

    state_show = state_sub.add_parser(
        "show", help="查看 repair_state.json 和 attempts.jsonl"
    )
    state_show.add_argument("ticket")
    state_show.add_argument("--pretty", action="store_true")
    state_show.set_defaults(func=cmd_state_show)

    state_init = state_sub.add_parser("init", help="为已有 case 初始化状态（prepare 会自动做）")
    state_init.add_argument("ticket")
    state_init.add_argument("--max-attempts", type=int, default=3)
    state_init.add_argument("--reset", action="store_true", help="重置状态和 attempts.jsonl")
    state_init.add_argument("--pretty", action="store_true")
    state_init.set_defaults(func=cmd_state_init)

    state_transition = state_sub.add_parser("transition", help="按状态机迁移阶段")
    state_transition.add_argument("ticket")
    state_transition.add_argument("phase", choices=repair_state.PHASES)
    state_transition.add_argument("--reason", help="迁移原因；进入 blocked 必填")
    state_transition.add_argument("--next-action", default=None)
    state_transition.add_argument("--patch-step", choices=repair_state.PATCH_STEPS)
    state_transition.add_argument("--pretty", action="store_true")
    state_transition.set_defaults(func=cmd_state_transition)

    state_step = state_sub.add_parser("step", help="设置 patching 子步骤 functional/cleanup")
    state_step.add_argument("ticket")
    state_step.add_argument("step", choices=repair_state.PATCH_STEPS)
    state_step.add_argument("--pretty", action="store_true")
    state_step.set_defaults(func=cmd_state_step)

    state_attempt = state_sub.add_parser("attempt", help="记录一次修复/测试尝试")
    state_attempt.add_argument("ticket")
    state_attempt.add_argument(
        "--outcome", required=True, choices=repair_state.ATTEMPT_OUTCOMES
    )
    state_attempt.add_argument("--test-cmd", default=None)
    state_attempt.add_argument("--exit-code", type=int, default=None)
    state_attempt.add_argument("--patch-hash", default=None)
    state_attempt.add_argument("--failure-signature", default=None)
    state_attempt.add_argument("--note", default="")
    state_attempt.add_argument("--next-action", default=None)
    state_attempt.add_argument("--pretty", action="store_true")
    state_attempt.set_defaults(func=cmd_state_attempt)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
