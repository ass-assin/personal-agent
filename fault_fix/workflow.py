"""故障修改主流程门禁：RDC → 代码查证 → 五指山人工结论 → case / 提交 Git 门禁。"""
from __future__ import annotations

import contextlib
import datetime
import json
import re
import subprocess
from pathlib import Path

from . import evidence as evidence_mod
from . import git_ops
from . import impact
from . import ispace
from .locks import ticket_lock
from . import rdc
from . import repair_state
from . import static_check

ROOT = Path(__file__).resolve().parents[1]
WORK_ROOT = ROOT / "work" / "fault-fix"
AUDIT_FILE = WORK_ROOT / "audit.jsonl"
TZ8 = datetime.timezone(datetime.timedelta(hours=8))


def _now() -> str:
    return datetime.datetime.now(TZ8).isoformat(timespec="seconds")


def _audit(event: dict) -> None:
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": _now(), **event}
        with AUDIT_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _safe_page_fields(page: dict) -> dict:
    fields = dict(page.get("fields", {}) or {})
    if not ispace.ai_reference_allowed(page):
        for name in ispace.AI_FIELDS:
            fields.pop(name, None)
    return fields


def public_page(page: dict) -> dict:
    human = page.get("human_conclusion", "")
    return {
        "id": page.get("id"),
        "space_id": page.get("space_id"),
        "title": page.get("title"),
        "url": page.get("url"),
        "create_date": page.get("create_date"),
        "update_by": page.get("update_by"),
        "update_date": page.get("update_date"),
        "fields": _safe_page_fields(page),
        "human_conclusion": human,
        "has_human_conclusion": bool(page.get("has_human_conclusion")),
        "human_conclusion_clear": ispace.human_conclusion_is_clear(human),
        "ai_localization_success": ispace.ai_localization_succeeded(page),
        "ai_reference_allowed": ispace.ai_reference_allowed(page),
    }


def _page_info(page: dict, match: dict | None = None) -> dict:
    info = ispace.page_summary(page)
    info["fields"] = _safe_page_fields(page)
    if match is not None:
        info["match"] = match
    return info


def evaluate_ticket(ticket: str | None = None, *, work_item: dict | None = None,
                    space_id: str = ispace.DEFAULT_SPACE_ID,
                    page_id: str | None = None, max_pages: int = 5,
                    states=rdc.STATES, window_days: int = ispace.DEFAULT_WINDOW_DAYS,
                    use_evidence_retry: bool = True) -> dict:
    if work_item is None:
        if not ticket:
            raise RuntimeError("缺少故障单号")
        work_item = rdc.get_work_item(ticket)
    ticket = work_item.get("id") or ticket
    result = {
        "ticket": {
            "id": ticket,
            "title": work_item.get("title", ""),
            "state": work_item.get("state", ""),
            "major_type": work_item.get("major_type", ""),
            "creator": work_item.get("creator", ""),
            "discoverer": work_item.get("discoverer", ""),
            "created": work_item.get("created", ""),
            "assigned_to": work_item.get("assigned_to", ""),
            "bug_confirmer": work_item.get("bug_confirmer", ""),
        },
        "decision": "",
        "eligible": False,
        "reason": "",
    }

    if rdc.is_skipped_state(work_item, states):
        result["decision"] = "skipped_state"
        result["reason"] = f"状态「{work_item.get('state')}」不在允许范围 {','.join(states)}"
        return result
    if rdc.is_skipped_category(work_item):
        result["decision"] = "skipped_category"
        result["reason"] = "待审核且变更大类为优化，不属于故障修改"
        return result

    ev = (
        evidence_mod.collect_evidence_with_retry(ticket)
        if use_evidence_retry
        else evidence_mod.collect_evidence(ticket)
    )
    result["evidence"] = ev
    if ev.get("anomaly"):
        result["decision"] = "manual_evidence_review"
        result["reason"] = (
            f"代码提交查证异常（已尝试 {ev.get('attempts', 1)} 次），转人工处理: "
            f"{ev.get('anomaly')}"
        )
        return result
    if ev.get("state") != "no_commit":
        result["decision"] = (
            "already_submitted"
            if ev.get("state") == "submitted_pending_merge"
            else "already_merged"
        )
        result["reason"] = f"已有有效代码提交（{ev.get('suggest_text')}），不重复修改"
        return result

    isp = {"space_id": space_id, "coarse_candidates": [], "matched_pages": []}
    result["ispace"] = isp

    if page_id:
        page = ispace.fetch_page(page_id, space_id=space_id)
        isp["page_id"] = page.get("id") or page_id
        isp["selected_page"] = public_page(page)
        isp["human_conclusion"] = page.get("human_conclusion", "")
        isp["match"] = {"selected_by": "manual"}
        if not page.get("has_human_conclusion"):
            result["decision"] = "no_human_conclusion"
            result["reason"] = "人工选定页面没有「人工确认最终结论」"
            return result
        result["decision"] = "ready"
        result["eligible"] = True
        result["reason"] = "人工选定页面且有「人工确认最终结论」"
        return result

    coarse = ispace.search_pages_for_ticket(
        work_item, space_id=space_id, window_days=window_days
    )
    isp["coarse_candidates"] = [ispace.page_summary(p) for p in coarse]
    if not coarse:
        result["decision"] = "no_ispace_page"
        result["reason"] = "未找到创建人/发现人标题匹配或标题/描述关键词候选且创建时间窗口内的五指山页面"
        return result

    fetch_errors = []
    fetched = []
    for summary in coarse[:max(1, int(max_pages))]:
        try:
            page = ispace.fetch_page(summary["id"], space_id=space_id)
        except Exception as e:
            fetch_errors.append({"id": summary["id"], "error": str(e)[:200]})
            continue
        match = ispace.match_page(page, work_item)
        page["_match"] = match
        fetched.append(page)
        info = _page_info(page, match)
        if match["is_match"]:
            isp["matched_pages"].append(info)
    if fetch_errors:
        isp["fetch_errors"] = fetch_errors
    if not fetched:
        result["decision"] = "manual_ispace_review"
        result["reason"] = "五指山页面详情读取失败（已重试），转人工处理"
        return result

    matched = [p for p in fetched if p.get("_match", {}).get("is_match")]
    with_conclusion = [p for p in matched if p.get("has_human_conclusion")]
    if len(with_conclusion) == 1:
        page = with_conclusion[0]
        isp["page_id"] = page.get("id")
        isp["selected_page"] = public_page(page)
        isp["human_conclusion"] = page.get("human_conclusion", "")
        isp["match"] = page.get("_match", {})
        result["decision"] = "ready"
        result["eligible"] = True
        result["reason"] = "强匹配五指山页面且有「人工确认最终结论」"
        return result
    if len(with_conclusion) > 1:
        result["decision"] = "needs_page_selection"
        isp["candidates_with_conclusion"] = [ispace.page_summary(p) for p in with_conclusion]
        result["reason"] = "多个强匹配五指山页面都有人工确认最终结论，需人工指定页面"
        return result
    if matched:
        result["decision"] = "no_human_conclusion"
        result["reason"] = "强匹配五指山页面的「人工确认最终结论」为空或占位值"
        return result
    result["decision"] = "needs_page_selection"
    isp["candidates_with_conclusion"] = [
        ispace.page_summary(p) for p in fetched if p.get("has_human_conclusion")
    ]
    result["reason"] = "未找到基础描述强匹配页面，展示粗匹配结果供人工选择"
    return result


def case_dir(ticket: str) -> Path:
    safe = "".join(ch for ch in ticket if ch.isalnum() or ch in "-_.") or "unknown"
    return WORK_ROOT / safe


def write_case(result: dict, *, repo: str | None = None,
               base_branch: str | None = None) -> dict:
    if not result.get("eligible") or result.get("decision") != "ready":
        raise RuntimeError(f"门禁未通过，不能生成 case: {result.get('decision')}")
    ev = result.get("evidence") or {}
    isp = result.get("ispace") or {}
    page = isp.get("selected_page") or {}
    if not page.get("has_human_conclusion") or ev.get("state") != "no_commit":
        raise RuntimeError("case 门禁数据不完整（缺少人工结论或查证不为 no_commit）")
    ticket = result["ticket"]
    activity_ids = evidence_mod.activity_ids(ev)
    commit_ticket = activity_ids[0] if len(activity_ids) == 1 else None
    human_conclusion = isp.get("human_conclusion", "")
    human_clear = ispace.human_conclusion_is_clear(human_conclusion)
    ai_success = ispace.ai_localization_succeeded(page)
    ai_reference = bool(
        page.get("has_human_conclusion")
        and not human_clear
        and ai_success
    )
    d = case_dir(ticket["id"])
    d.mkdir(parents=True, exist_ok=True)
    case = {
        "version": 1,
        "created_at": _now(),
        "decision": "ready",
        "ticket": ticket,
        "evidence": {
            "state": ev.get("state"),
            "scope": ev.get("scope"),
            "matched": ev.get("matched", []),
            "ignored": ev.get("ignored", []),
            "related_ids": ev.get("related_ids", []),
            "related_links": ev.get("related_links", []),
            "attempts": ev.get("attempts"),
        },
        "commit_ticket": commit_ticket,
        "activity_ids": activity_ids,
        "ispace": {
            "space_id": isp.get("space_id"),
            "page_id": isp.get("page_id") or page.get("id"),
            "selected_page": page,
            "human_conclusion": isp.get("human_conclusion", ""),
            "human_conclusion_clear": human_clear,
            "ai_localization_success": ai_success,
            "ai_reference_used": ai_reference,
            "match": isp.get("match", {}),
        },
        "gates": {
            "state_ok": True,
            "category_ok": True,
            "code_not_submitted": ev.get("state") == "no_commit",
            "human_conclusion": bool(page.get("has_human_conclusion")),
            "human_conclusion_clear": human_clear,
            "ai_reference_used": ai_reference,
        },
        "repo": repo,
        "base_branch": base_branch,
    }
    (d / "case.json").write_text(
        json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    repair_state.init_state(d, ticket["id"], max_attempts=3)
    context_lines = [
        f"# {ticket['id']} {ticket.get('title', '')}",
        "",
        "## 门禁",
        "- 状态/类别：通过",
        "- 代码查证：no_commit（NEW/MERGED 才计已提交；ABANDONED 不计）",
        f"- 创建人/发现人：{ticket.get('creator', '')} / {ticket.get('discoverer', '')}",
        (
            f"- 提交单号：变更活动 {commit_ticket}（commit 第一行使用该号，不使用故障单 {ticket['id']}）"
            if commit_ticket else
            (
                f"- 提交单号：检测到多个变更活动 {', '.join(activity_ids)}，submit 需用 --activity-id 指定"
                if activity_ids else
                f"- 提交单号：未查到关联变更活动（chgActivity），submit 会拒绝使用变更请求号 {ticket['id']}"
            )
        ),
        f"- 五指山页面：{page.get('title', '')}",
        f"- 页面链接：{page.get('url', '')}",
        "",
        "## 人工确认最终结论",
        isp.get("human_conclusion", "") or "（空）",
        "",
    ]
    if ai_reference:
        fields = page.get("fields", {}) or {}
        context_lines += [
            "## 五指山 AI 参考（人工结论不明确，仅作补位参考）",
            "> 人工确认最终结论仍是最终依据。以下 AI 定界结论和定界过程只用于补充根因与代码线索，必须用代码和日志验证，不得直接当作人工确认结论。",
            "",
            f"### {ispace.AI_CONCLUSION_FIELD}",
            fields.get(ispace.AI_CONCLUSION_FIELD, "") or "（空）",
            "",
            f"### {ispace.AI_DETAIL_FIELD}",
            fields.get(ispace.AI_DETAIL_FIELD, "") or "（空）",
            "",
        ]
    elif human_clear:
        context_lines += [
            "## 根因依据规则",
            "- 人工确认最终结论明确。只根据故障单描述和人工结论定位/修改，不查看、不引用五指山 AI 定界结论或分析过程。",
            "",
        ]
    else:
        context_lines += [
            "## 根因依据规则",
            "- 人工确认最终结论不明确，且五指山 AI 定位未成功；不引用五指山 AI 分析。",
            "",
        ]
    context_lines += [
        "## 修改与交付要求",
        "- 人工确认最终结论是最终依据；若人工结论不明确且启用了五指山 AI 参考，可用 AI 结论/过程辅助定位，但必须用代码、日志和测试验证。",
        "- 禁止直接复用已有修复提交、补丁或 Gerrit 历史变更；从干净基线自行阅读代码、日志和复现路径，形成根因假设后再改代码。",
        "- 在隔离 worktree/分支内做最小改动，运行相关测试或构建并记录结果。",
        (
            "- 把定位过程写入 case 目录的 analysis.md（复现、证据、根因、候选方案对比"
            "与修复思路）；候选方案至少比较 2 种可行修复，逐项写明选择理由及被排除"
            "方案和原因，不能只写最终方案。"
        ),
        "- 把提交说明的修改思路写入 case 目录的 fix_notes.md，每行一条、每条不超过 50 字；submit 会自动转成 commit body。",
        (
            "- 把未能修复或其他需要记录的问题写入 case 目录的 known_issues.md"
            "（每行一条）；submit 会附在提交信息末尾的“发现的问题”段。"
            "Python/Shell checker 失败先自行修复，暂不要求人工复核。"
        ),
        "- 提交到 Gerrit refs/for/<branch> 评审；不直接推主干、不自动合并、不改故障单状态。",
        "",
        "## 任务状态（P0）",
        f"- 状态文件：{repair_state.STATE_FILE}；尝试记录：{repair_state.ATTEMPTS_FILE}",
        (
            "- 阶段：prepared → analyzing → impact → patching → testing → "
            "review → (passed | repairing → patching) → passed → submitting → "
            "submitted；异常进入 blocked，处理后可恢复到原阶段"
        ),
        (
            "- patching 子步骤：functional（修故障）→ cleanup（只修本次 diff "
            "新增静态问题）；子步骤用 state step 设置"
        ),
        (
            f"- 影响面 plan：python3.11 -m fault_fix.cli impact {ticket['id']} "
            f"--mode plan；review：python3.11 -m fault_fix.cli impact "
            f"{ticket['id']} --mode review --pretty"
        ),
        (
            "- 断点恢复：重新进入 session 时先读取 repair_state.json、"
            "attempts.jsonl 和 analysis.md，从当前 phase 的 next_action 继续，"
            "不重复已完成步骤"
        ),
        f"- 更新阶段：python3.11 -m fault_fix.cli state transition {ticket['id']} <阶段> --reason <原因>",
        f"- 切换子步骤：python3.11 -m fault_fix.cli state step {ticket['id']} functional|cleanup",
        (
            f"- 静态检查与影响面 review：python3.11 -m fault_fix.cli check "
            f"{ticket['id']} --test-cmd '<测试命令>' --pretty；结果写入 "
            "static_check.json、impact.json/impact.md"
        ),
        (
            f"- 记录尝试：python3.11 -m fault_fix.cli state attempt "
            f"{ticket['id']} --outcome failed --test-cmd '...' --exit-code 1 "
            "--failure-signature '...'"
        ),
        "",
    ]
    context = "\n".join(context_lines)
    (d / "context.md").write_text(context, encoding="utf-8")
    _audit({
        "event": "prepared",
        "ticket": ticket["id"],
        "decision": "ready",
        "page_id": case["ispace"]["page_id"],
        "code_state": ev.get("state"),
        "activity_id": commit_ticket,
    })
    return case


def prepare_ticket(ticket: str, *, space_id: str = ispace.DEFAULT_SPACE_ID,
                   page_id: str | None = None, max_pages: int = 5,
                   repo: str | None = None, base_branch: str | None = None,
                   worktree_path: str | None = None,
                   fetch: bool = True, remote: str = "origin",
                   reuse_existing: bool = False) -> dict:
    with ticket_lock(case_dir(ticket)):
        return _prepare_ticket_locked(
            ticket, space_id=space_id, page_id=page_id, max_pages=max_pages,
            repo=repo, base_branch=base_branch, worktree_path=worktree_path,
            fetch=fetch, remote=remote, reuse_existing=reuse_existing,
        )


def _prepare_ticket_locked(ticket: str, *, space_id: str = ispace.DEFAULT_SPACE_ID,
                           page_id: str | None = None, max_pages: int = 5,
                           repo: str | None = None, base_branch: str | None = None,
                           worktree_path: str | None = None,
                           fetch: bool = True, remote: str = "origin",
                           reuse_existing: bool = False) -> dict:
    d = case_dir(ticket)
    existing_wt: dict = {}
    if reuse_existing:
        try:
            existing_case = load_case(ticket)
            candidate = dict(existing_case.get("worktree") or {})
        except (RuntimeError, OSError, json.JSONDecodeError):
            candidate = {}
        if candidate.get("worktree"):
            try:
                git_ops.verify_repo(str(candidate["worktree"]))
            except Exception:
                candidate = {}
        existing_wt = candidate
    result = evaluate_ticket(
        ticket, space_id=space_id, page_id=page_id, max_pages=max_pages
    )
    if not result.get("eligible"):
        _audit({
            "event": "prepare_blocked",
            "ticket": ticket,
            "decision": result.get("decision"),
            "reason": result.get("reason"),
        })
        return {"prepared": False, "evaluation": result}
    case = write_case(result, repo=repo, base_branch=base_branch)
    out = {"prepared": True, "evaluation": result, "case": case}
    if reuse_existing and existing_wt:
        case["worktree"] = existing_wt
        (d / "case.json").write_text(
            json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        repair_state.set_worktree(d, existing_wt)
        _append_worktree_context(
            d, existing_wt, reset=False, reused_without_reset=True
        )
        out["worktree"] = existing_wt
        out["case"] = case
    elif repo and base_branch:
        wt = git_ops.prepare_worktree(
            repo, ticket, base_branch, path=worktree_path,
            fetch=fetch, remote=remote,
        )
        path = d / "case.json"
        case["worktree"] = wt
        path.write_text(json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8")
        did_reset = bool(wt.get("reused") or wt.get("branch_reused"))
        if did_reset:
            _clear_run_artifacts(d)
            repair_state.init_state(
                d, ticket, worktree=wt, max_attempts=3, reset=True
            )
        else:
            repair_state.set_worktree(d, wt)
        _append_worktree_context(d, wt, reset=did_reset)
        out["worktree"] = wt
        out["case"] = case
    return out


def _append_worktree_context(d: Path, wt: dict, *, reset: bool,
                             reused_without_reset: bool = False) -> None:
    with (d / "context.md").open("a", encoding="utf-8") as fh:
        fh.write("\n## 隔离工作区\n")
        fh.write(f"- worktree：{wt.get('worktree')}\n")
        fh.write(f"- 本地分支：{wt.get('branch')}\n")
        fh.write(f"- Gerrit 目标分支：{wt.get('target_branch')}\n")
        fh.write(f"- 基线：{wt.get('base_ref')}\n")
        fh.write(f"- 基线提交：{wt.get('base_commit')}\n")
        if reset:
            fh.write(
                f"- 本次已自动重置到基线 {wt.get('base_commit')}，"
                "并清理上次运行的 analysis/fix_notes/impact/state/attempts。\n"
            )
        elif reused_without_reset:
            fh.write(
                "- 复用已有 worktree，未重置工作区，未清理 analysis/fix_notes/"
                "impact/state/attempts，请在此基础上继续分析。\n"
            )
        fh.write("- 必须从此基线自行定位和实现，禁止复用已有修复补丁或提交。\n")
        fh.write("\n## 知识库检索\n")
        fh.write(
            f"- 项目知识库：{wt.get('worktree')}/knowledgebase/，包含架构、目录结构、"
            "业务流程、部署/升级/回退/备份恢复等通用文档。\n"
        )
        fh.write(
            "- 根据故障现象、日志关键字、涉及的脚本/模块/路径，在知识库目录内用 "
            "grep/glob 检索后按需 read；不要一次性读取全部文档。context 列出的推荐"
            "文档仅作为起点，不是白名单。\n"
        )
        fh.write(
            "- 修复故障时优先看与改动链路相关的架构和流程文档，例如 "
            "公共知识/Daisy分层架构设计.md、公共知识/Daisy目录结构.md，以及涉及的"
            "模块/功能业务流程文档；故障定界原则、组件职责说明等定界类文档无需阅读。\n"
        )
        fh.write("- 在 analysis.md 中记录实际参考的知识库文档路径及其对根因/影响面的帮助。\n")


RUN_ARTIFACTS = (
    "analysis.md",
    "fix_notes.md",
    "fix_notes.txt",
    "known_issues.md",
    "known_issues.txt",
    "impact.json",
    "impact.md",
    "static_check.json",
    "attempts.jsonl",
    "repair_state.json",
    "runner_state.json",
    "runner_last_run.json",
    "runner.log",
    "runner_resume_prompt.txt",
    "agent_session.jsonl",
)


def _clear_run_artifacts(directory: Path) -> None:
    for name in RUN_ARTIFACTS:
        path = directory / name
        if path.exists():
            path.unlink()


def reset_ticket(ticket: str, *, repo: str | None = None,
                 base_commit: str | None = None,
                 clear_artifacts: bool = False,
                 fetch: bool = True, remote: str = "origin") -> dict:
    with ticket_lock(case_dir(ticket)):
        return _reset_ticket_locked(
            ticket, repo=repo, base_commit=base_commit,
            clear_artifacts=clear_artifacts, fetch=fetch, remote=remote,
        )


def _reset_ticket_locked(ticket: str, *, repo: str | None = None,
                         base_commit: str | None = None,
                         clear_artifacts: bool = False,
                         fetch: bool = True, remote: str = "origin") -> dict:
    """把已有 case 的目标 worktree 重置到基线；可选清理运行产物并重置状态。"""
    case = load_case(ticket)
    d = case_dir(ticket)
    wt = case.get("worktree") or {}
    target = repo or wt.get("worktree")
    if not target:
        raise RuntimeError("case 中没有 worktree，无法重置")
    state = None
    try:
        state = repair_state.load_state(d)
    except FileNotFoundError:
        pass
    fetch_info = None
    base = base_commit
    if not base and fetch:
        branch = wt.get("base_branch") or wt.get("target_branch")
        if not branch:
            raise RuntimeError("case 中没有基线分支，无法拉取远端基线")
        fetch_info = git_ops.fetch_base(Path(target), str(branch), remote=remote)
        base = fetch_info["commit"]
    if not base:
        base = wt.get("base_commit") or (state or {}).get("base_commit")
    if not base:
        raise RuntimeError("缺少基线提交 base_commit，无法重置 worktree")
    result = git_ops.reset_worktree(str(target), str(base), clean=True)
    if fetch_info:
        wt["base_commit"] = fetch_info["commit"]
        wt["base_ref"] = fetch_info["ref"]
        wt["upstream"] = fetch_info["ref"]
        wt["target_branch"] = fetch_info["branch"]
        wt["base_branch"] = fetch_info["branch"]
        case["worktree"] = wt
        (d / "case.json").write_text(
            json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if clear_artifacts:
        _clear_run_artifacts(d)
        repair_state.init_state(
            d, ticket, worktree=wt, max_attempts=(state or {}).get("max_attempts", 3),
            reset=True
        )
    elif state is not None:
        repair_state.update_state(d, worktree=str(target), base_commit=str(base))
    _audit({
        "event": "reset",
        "ticket": ticket,
        "worktree": str(target),
        "base_commit": str(base),
        "clear_artifacts": clear_artifacts,
        "fetch": fetch_info,
    })
    return {
        "ok": True,
        "ticket": ticket,
        "worktree": result,
        "clear_artifacts": clear_artifacts,
        "fetch": fetch_info,
    }


def load_case(ticket: str) -> dict:
    path = case_dir(ticket) / "case.json"
    if not path.exists():
        raise RuntimeError(f"未找到 case.json，请先运行 prepare: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_fix_notes(ticket: str) -> list[str]:
    """读取 case 目录下 agent 编写的修改思路；fix_notes.md 优先。"""
    d = case_dir(ticket)
    for name in ("fix_notes.md", "fix_notes.txt"):
        path = d / name
        if path.exists():
            return git_ops.normalize_summary(path.read_text(encoding="utf-8"))
    return []


def load_known_issues(ticket: str) -> list[str]:
    """读取 case 目录下 agent 记录的未修复/待关注问题。"""
    d = case_dir(ticket)
    for name in ("known_issues.md", "known_issues.txt"):
        path = d / name
        if path.exists():
            return git_ops.normalize_known_issues(
                path.read_text(encoding="utf-8")
            )
    return []


def _state_warning_notes(state: dict | None) -> list[str]:
    """从最近一次影响面结果提取 warning，供提交信息末尾记录。"""
    if not state:
        return []
    impact_result = state.get("last_impact") or {}
    notes: list[str] = []
    for item in impact_result.get("issues") or []:
        if item.get("severity") != "warning":
            continue
        code = str(item.get("code") or "").strip()
        message = str(item.get("message") or "").strip()
        if not message:
            continue
        notes.append(f"{code}: {message}" if code else message)
    return notes


def _one_line(text: str) -> str:
    line = re.sub(r"\s+", " ", str(text or "")).strip()
    # 工单标题常在中文标点前换行，折叠空白时不要留下“标题 ，续文”这类空格。
    return re.sub(r"\s+([，。；：、！？）】》])", r"\1", line)


def _activity_title(activity_id: str, fallback: str = "") -> str:
    """优先用变更活动标题作为 commit 主题，查询失败时回退到故障单标题。"""
    try:
        item = rdc.get_work_item(activity_id)
        title = _one_line(item.get("title") or "")
        if title:
            return title
    except Exception:
        pass
    return _one_line(fallback)


def resolve_activity_id(ticket: str, ev: dict | None, override: str | None = None) -> str:
    """解析用于 commit BUG 行的变更活动号；绝不回退到 chgRequest 号。"""
    acts = evidence_mod.activity_ids(ev or {})
    chosen = (override or "").strip()
    if chosen:
        if chosen == ticket:
            raise RuntimeError(
                f"提交 BUG 单号必须使用关联变更活动号（chgActivity），不能使用变更请求号 {ticket}"
            )
        if acts and chosen not in acts:
            raise RuntimeError(
                f"指定单号 {chosen} 不是故障单 {ticket} 关联的变更活动（{', '.join(acts)}）"
            )
        return chosen
    if not acts:
        raise RuntimeError(
            f"未找到故障单 {ticket} 关联的变更活动（chgActivity）；提交必须使用变更活动号，"
            "不能使用变更请求号。请复检查询或通过 --activity-id 显式指定"
        )
    if len(acts) > 1:
        raise RuntimeError(
            f"故障单 {ticket} 关联多个变更活动（{', '.join(acts)}），请通过 --activity-id 指定提交单号"
        )
    return acts[0]


def impact_ticket(
    ticket: str,
    *,
    repo: str | None = None,
    base_commit: str | None = None,
    mode: str = "review",
    symbols=None,
    test_waiver: str | None = None,
) -> dict:
    """运行影响面分析，写入 impact.json/impact.md 并更新 state。"""
    if mode not in {"plan", "review"}:
        raise ValueError(f"未知 impact mode: {mode}")
    case = load_case(ticket)
    d = case_dir(ticket)
    wt = case.get("worktree") or {}
    target_repo = repo or wt.get("worktree")
    if not target_repo:
        raise RuntimeError("缺少 --repo，且 case 中没有 worktree 信息")
    try:
        state = repair_state.load_state(d)
    except FileNotFoundError:
        state = None
    base = base_commit or wt.get("base_commit")
    if not base and state:
        base = state.get("base_commit")
    options = impact.ImpactOptions(
        mode=mode,
        test_waiver=test_waiver or "",
        symbols=tuple(symbols or ()),
    )
    result = impact.run_impact(target_repo, base, options=options)
    (d / "impact.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (d / "impact.md").write_text(
        impact.render_markdown(result), encoding="utf-8"
    )
    if state is not None:
        repair_state.update_state(d, last_impact=result)
    _audit({
        "event": "impact",
        "ticket": ticket,
        "mode": mode,
        "ok": result.get("ok"),
        "base": base,
        "patch_hash": result.get("patch_hash"),
        "summary": result.get("summary"),
    })
    return result


def check_ticket(
    ticket: str,
    *,
    repo: str | None = None,
    base_commit: str | None = None,
    test_cmd: str | None = None,
    options: static_check.CheckOptions | None = None,
    symbols=None,
    test_waiver: str | None = None,
) -> dict:
    """运行增量静态检查、影响面 review（可选测试），并记录到 case/state。"""
    case = load_case(ticket)
    d = case_dir(ticket)
    wt = case.get("worktree") or {}
    target_repo = repo or wt.get("worktree")
    if not target_repo:
        raise RuntimeError("缺少 --repo，且 case 中没有 worktree 信息")
    base = base_commit or wt.get("base_commit")
    try:
        state = repair_state.load_state(d)
    except FileNotFoundError:
        state = None
    if not base and state:
        base = state.get("base_commit")
    result = static_check.run_checker(target_repo, base, options)
    static_ok = bool(result.get("ok"))
    test_ok = True
    if test_cmd:
        test: dict[str, object] = {"command": test_cmd, "ok": False}
        try:
            proc = subprocess.run(
                test_cmd,
                shell=True,
                cwd=target_repo,
                text=True,
                capture_output=True,
                timeout=(options.timeout if options else 300),
                check=False,
            )
            test["exit_code"] = proc.returncode
            test["ok"] = proc.returncode == 0
            test["stdout"] = proc.stdout[-2000:]
            test["stderr"] = proc.stderr[-2000:]
        except subprocess.TimeoutExpired as exc:
            test["error"] = f"测试命令超时: {exc}"
        result["test"] = test
        if not test["ok"]:
            test_ok = False
    impact_options = impact.ImpactOptions(
        mode="review",
        test_waiver=test_waiver or "",
        symbols=tuple(symbols or ()),
    )
    impact_result = impact.run_impact(
        target_repo, base, options=impact_options
    )
    (d / "impact.json").write_text(
        json.dumps(impact_result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (d / "impact.md").write_text(
        impact.render_markdown(impact_result), encoding="utf-8"
    )
    result["static_ok"] = static_ok
    result["impact"] = impact_result
    result["shell_check"] = impact_result.get("shell_check")
    result["ok"] = static_ok and test_ok and bool(impact_result.get("ok"))
    result_path = d / "static_check.json"
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if state is not None:
        issues = result.get("issues") or []
        impact_issues = impact_result.get("issues") or []
        if result.get("ok"):
            signature = None
        elif issues:
            first = issues[0]
            signature = (
                f"{first.get('source')}:{first.get('code')}"
                f"@{first.get('path')}:{first.get('line')}"
            )
        elif impact_issues:
            first = impact_issues[0]
            signature = f"impact:{first.get('code')}"
        else:
            test_info = result.get("test") or {}
            signature = f"test_exit:{test_info.get('exit_code')}"
        repair_state.record_attempt(
            d,
            outcome="passed" if result.get("ok") else "failed",
            test=result.get("test"),
            patch_hash=result.get("patch_hash"),
            failure_signature=signature,
            note="静态检查与影响面 review；失败项由 agent 自行修复，不进入人工复核",
            next_action="submit" if result.get("ok") else "repair",
            static_check=result,
            impact=impact_result,
        )
    _audit({
        "event": "static_check",
        "ticket": ticket,
        "ok": result.get("ok"),
        "base": base,
        "patch_hash": result.get("patch_hash"),
        "summary": result.get("summary"),
        "impact_ok": impact_result.get("ok"),
        "impact_summary": impact_result.get("summary"),
    })
    return result


def _static_check_matches(state: dict, repo: str) -> None:
    result = state.get("last_static_check")
    if not result:
        raise RuntimeError("提交前尚未运行静态检查，请先执行 check")
    if not result.get("ok"):
        raise RuntimeError("最新静态检查未通过，请修复后重新运行 check")
    base = state.get("base_commit") or result.get("base")
    if base:
        current = static_check.patch_hash(repo, base)
        if current != result.get("patch_hash"):
            raise RuntimeError("静态检查结果已过期（代码已变化），请重新运行 check")


def _impact_matches(state: dict, repo: str) -> None:
    result = state.get("last_impact")
    if not result:
        raise RuntimeError(
            "提交前尚未运行影响面 review，请先执行 impact --mode review 或 check"
        )
    if result.get("mode") != "review":
        raise RuntimeError("影响面分析必须是 review 模式，请重新运行")
    if not result.get("ok"):
        raise RuntimeError("影响面分析未通过，请处理 blocking 项后再提交")
    base = state.get("base_commit") or result.get("base")
    if base:
        current = static_check.patch_hash(repo, base)
        if current != result.get("patch_hash"):
            raise RuntimeError(
                "影响面分析结果已过期（代码已变化），请重新运行 check"
            )


def submit_ticket(ticket: str, *, repo: str, branch: str, title: str = "",
                  remote: str = "origin", message: str | None = None,
                  summary=None, review_script: str | None = None,
                  activity_id: str | None = None,
                  confirm: bool = False, recheck: bool = True,
                  known_issues=None) -> dict:
    with ticket_lock(case_dir(ticket)):
        return _submit_ticket_locked(
            ticket, repo=repo, branch=branch, title=title, remote=remote,
            message=message, summary=summary, review_script=review_script,
            activity_id=activity_id, confirm=confirm, recheck=recheck,
            known_issues=known_issues,
        )


def _submit_ticket_locked(ticket: str, *, repo: str, branch: str, title: str = "",
                          remote: str = "origin", message: str | None = None,
                          summary=None, review_script: str | None = None,
                          activity_id: str | None = None,
                          confirm: bool = False, recheck: bool = True,
                          known_issues=None) -> dict:
    case = load_case(ticket)
    d = case_dir(ticket)
    try:
        state = repair_state.load_state(d)
    except FileNotFoundError:
        state = None
    if case.get("decision") != "ready":
        raise RuntimeError("case 不是 ready 状态")
    if (case.get("submission") or {}).get("ok"):
        if state is not None and state.get("phase") != "submitted":
            repair_state.transition(
                d, "submitted", reason="case already submitted", force=True
            )
        return {"ok": True, "already_submitted": True, "submission": case["submission"]}
    page_id = case["ispace"].get("page_id")
    ev = case.get("evidence") or {}
    if recheck:
        space_id = case["ispace"].get("space_id") or ispace.DEFAULT_SPACE_ID
        fresh = evaluate_ticket(ticket, space_id=space_id, page_id=page_id, use_evidence_retry=True)
        if not fresh.get("eligible"):
            _audit({
                "event": "submit_blocked",
                "ticket": ticket,
                "decision": fresh.get("decision"),
                "reason": fresh.get("reason"),
            })
            raise RuntimeError(
                f"提交前复检未通过: {fresh.get('decision')} - {fresh.get('reason')}"
            )
        new_human = (fresh.get("ispace") or {}).get("human_conclusion", "")
        if new_human != case["ispace"].get("human_conclusion", ""):
            raise RuntimeError("提交前复检发现人工确认最终结论已变化，请重新 prepare")
        fresh_ev = fresh.get("evidence") or {}
        if "related_links" in fresh_ev:
            ev = fresh_ev
    notes = git_ops.normalize_summary(summary) if summary is not None else load_fix_notes(ticket)
    if not notes and message is None:
        raise RuntimeError(
            "缺少修改思路：请先写 case 目录下的 fix_notes.md（每行一条、≤50字），"
            "或通过 --summary/--summary-file 提供"
        )
    if known_issues is not None:
        issue_notes = git_ops.normalize_known_issues(known_issues)
    else:
        issue_notes = load_known_issues(ticket)
    for note in _state_warning_notes(state):
        if note not in issue_notes:
            issue_notes.append(note)
    if "related_links" not in ev:
        try:
            links = evidence_mod.fetch_related_links(ticket)
        except Exception as e:
            raise RuntimeError(
                f"查询故障单 {ticket} 的关联变更活动失败: {str(e)[:200]}"
            ) from e
        ev = {
            **ev,
            "related_links": links,
            "related_ids": [x["id"] for x in links if x.get("id")],
        }
    commit_ticket = resolve_activity_id(ticket, ev, activity_id)
    subject_title = _one_line(title)
    if not subject_title:
        subject_title = _activity_title(
            commit_ticket, (case.get("ticket") or {}).get("title", "")
        )
    if state is not None:
        _static_check_matches(state, repo)
        _impact_matches(state, repo)
    if state is not None:
        repair_state.transition(
            d, "submitting", reason="submit_ticket", force=True
        )
    try:
        res = git_ops.submit(
            repo, commit_ticket, branch, title=subject_title, remote=remote,
            message=message, summary=notes, confirm=confirm,
            review_script=review_script, known_issues=issue_notes,
        )
    except Exception as exc:
        if state is not None:
            with contextlib.suppress(Exception):
                repair_state.transition(
                    d, "blocked", reason=f"提交异常: {type(exc).__name__}: {str(exc)[:200]}",
                    force=True,
                )
        raise
    if state is not None:
        if res.get("ok"):
            repair_state.transition(d, "submitted", reason="submit ok", force=True)
        else:
            repair_state.transition(
                d, "blocked", reason=f"Gerrit push 失败: {res.get('stage')}", force=True
            )
    res["activity_id"] = commit_ticket
    case["submission"] = res
    case["commit_ticket"] = commit_ticket
    case["submitted_at"] = _now()
    cpath = d / "case.json"
    cpath.write_text(json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8")
    _audit({
        "event": "submit",
        "ticket": ticket,
        "activity_id": commit_ticket,
        "ok": res.get("ok"),
        "stage": res.get("stage"),
        "commit": res.get("commit"),
        "ref": res.get("ref"),
        "known_issues": issue_notes,
    })
    return {"ok": res.get("ok"), "submission": res}
