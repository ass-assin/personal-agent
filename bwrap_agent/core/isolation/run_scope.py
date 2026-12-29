"""运行级历史报告隔离。

分析任务会在任务文本里声明 ``输出目录：...``。这个模块把它翻译成
``Policy.hidden``：同一工作区下，本次输出目录及其所在问题目录可以访问，
其他历史问题目录、历史分析目录和评测结果不可见。隔离发生在策略层，因此
root 和子 agent 共用同一份规则，不依赖 skill/prompt，也无法通过 bash 绕过。
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from .policy import DEFAULT_WORKDIR, PROJECT_ROOT, Policy, canonical_path, is_under

_OUTPUT_DIR_FIELD_RE = re.compile(
    r"(?:(?<=[\s,，;；、])|^\s*)"
    r"(?:[-*]\s*)?"
    r"输出目录\s*[:：]\s*"
    r"(?P<value>\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`|[^\s,，;；、。]+)"
)
_OUTPUT_DIR_LABEL_RE = re.compile(r"输出目录\s*[:：]")


def task_output_dir(policy: Policy, task: str) -> Path | None:
    """从任务文本中读取显式声明的输出目录。

    支持字段出现在单行任务中间，以及中英文逗号/分号、顿号、空格、列表前缀等
    分隔形式；未加引号的路径在分隔符或路径后的标点处截断。字段存在但无法解析
    时抛出 ``ValueError``（fail closed），不会静默关闭隔离。
    """
    text = task or ""
    match = _OUTPUT_DIR_FIELD_RE.search(text)
    if match is None:
        if _OUTPUT_DIR_LABEL_RE.search(text):
            raise ValueError(
                "任务文本中的“输出目录”字段为空或格式无法解析，"
                "无法建立历史隔离；请写成 输出目录：<分析输出目录>"
            )
        return None
    raw = match.group("value").strip()
    if raw and raw[0] in "`\"'":
        if len(raw) < 2 or raw[-1] != raw[0]:
            raise ValueError(
                "任务文本中的“输出目录”字段引号未闭合，"
                "无法建立历史隔离；请写成 输出目录：<分析输出目录>"
            )
        raw = raw[1:-1].strip()
    elif raw and raw[-1] in "`\"'":
        raise ValueError(
            "任务文本中的“输出目录”字段引号不匹配，"
            "无法建立历史隔离；请写成 输出目录：<分析输出目录>"
        )
    if not raw:
        raise ValueError(
            "任务文本中的“输出目录”字段为空，无法建立历史隔离"
        )
    return policy.resolve_path(raw)


def apply_run_scope(policy: Policy, task: str, *,
                    analysis_root: Path | None = None,
                    eval_runs: Path | None = None) -> Policy:
    """为声明了分析输出目录的任务隐藏历史报告。

    只对输出目录位于 ``work/<issue_id>/analysis`` 下的任务生效，避免影响
    普通对话/诊断任务。当前问题目录（以及当前输出目录）保持可见；其他问题
    目录、历史评测 runs 会被加入 ``Policy.hidden``。
    """
    output_dir = task_output_dir(policy, task)
    if output_dir is None:
        return policy

    hidden: list[Path] = list(policy.hidden)
    applied = False

    def hide_siblings(parent: Path) -> None:
        if not parent.is_dir():
            return
        for child in parent.iterdir():
            child = canonical_path(child)
            # 当前输出目录及其祖先保持可见，其余历史目录全部隐藏。
            if is_under(output_dir, child):
                continue
            hidden.append(child)

    if analysis_root is not None:
        analysis = canonical_path(analysis_root)
        if is_under(output_dir, analysis):
            hide_siblings(analysis)
            applied = True
    else:
        work_root = canonical_path(DEFAULT_WORKDIR)
        if is_under(output_dir, work_root):
            relative = output_dir.relative_to(work_root)
            # 仅支持新布局：work/<issue_id>/analysis；当前整个问题目录保持可见。
            if len(relative.parts) == 2 and relative.parts[1] == "analysis":
                hide_siblings(work_root)
                applied = True

    if not applied:
        return policy

    runs = canonical_path(eval_runs or (PROJECT_ROOT / "evals" / "runs"))
    if runs.exists() and not is_under(output_dir, runs):
        hidden.append(runs)

    return replace(policy, hidden=tuple(hidden))
