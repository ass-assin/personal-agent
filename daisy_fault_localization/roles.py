"""daisy 故障定界角色配置的唯一来源。"""

from __future__ import annotations

from typing import Any


ROLE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "role": "kb",
        "stage": 1,
        "preset": "daisy-kb-worker",
        "agent_name": "kb-worker",
        "artifact": "knowledge_summary.md",
        "depends_on": (),
        "max_steps": 45,
        "max_seconds": 720,
        "checkpoint_fraction": 0.6,
        "checkpoint_artifact": "knowledge_summary.md",
    },
    {
        "role": "log-key-facts",
        "stage": 1,
        "preset": "daisy-log-worker",
        "agent_name": "log-key-facts-worker",
        "artifact": "log_key_facts.md",
        "depends_on": (),
        "max_steps": 35,
        "max_seconds": 420,
        "checkpoint_fraction": 0.5,
        "checkpoint_artifact": "log_key_facts.md",
    },
    {
        "role": "log",
        "stage": 1,
        "preset": "daisy-log-worker",
        "agent_name": "log-worker",
        "artifact": "log_analysis_report.md",
        "depends_on": (),
        "max_steps": 100,
        "max_seconds": 720,
        "checkpoint_fraction": 0.5,
        "checkpoint_artifact": "log_analysis_report.md",
    },
    {
        "role": "code-explore",
        "stage": 2,
        "preset": "daisy-code-explore",
        "agent_name": "code-explore-worker",
        # code_explore.json 是唯一权威产物；code_analysis.md 由工具从 JSON 派生。
        "artifact": "code_explore.json",
        "derived_artifact": "code_analysis.md",
        # 基于 key-facts 里程碑即可开始代码探索；完整 log 报告后台并行并在之后做一致性校验。
        "depends_on": ("kb", "log-key-facts"),
        "max_steps": 120,
        "max_seconds": 1500,
        "checkpoint_fraction": 0.7,
        "checkpoint_artifact": "code_explore.json",
    },
    {
        "role": "git",
        "stage": 3,
        "preset": "daisy-git-history",
        "agent_name": "git-history-worker",
        "artifact": "git_history_analysis.md",
        "depends_on": ("code-explore",),
        "max_steps": 45,
        "max_seconds": 720,
    },
)

ROLE_BY_NAME = {spec["role"]: spec for spec in ROLE_SPECS}

ARTIFACT_NAMES = {spec["role"]: spec["artifact"] for spec in ROLE_SPECS}
# code_files.md 由脚本从 code_explore.json 确定性抽取，不再有 code-read worker；
# 保留该键供产物校验与旧任务兼容。
ARTIFACT_NAMES.setdefault("code-read", "code_files.md")

DYNAMIC_ROLE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "role": "reviewer",
        "preset": "daisy-reviewer",
        "agent_name": "daisy-reviewer",
        "artifact": "review_findings.json",
        "max_steps": 60,
        "max_seconds": 420,
    },
    {
        "role": "hypothesis",
        "preset": "daisy-hypothesis",
        "agent_name": "daisy-hypothesis",
        "max_steps": 60,
        "max_seconds": 600,
    },
    {
        "role": "verifier",
        "preset": "daisy-verifier",
        "agent_name": "daisy-verifier",
        "max_steps": 50,
        "max_seconds": 480,
    },
)

DYNAMIC_ROLE_BY_NAME = {spec["role"]: spec for spec in DYNAMIC_ROLE_SPECS}


def role_spec(role: str) -> dict[str, Any]:
    """返回指定角色配置；角色名不存在时抛出 KeyError。"""
    return ROLE_BY_NAME[role]


def dynamic_role_spec(role: str) -> dict[str, Any]:
    """返回动态分支角色配置；角色名不存在时抛出 KeyError。"""
    return DYNAMIC_ROLE_BY_NAME[role]
