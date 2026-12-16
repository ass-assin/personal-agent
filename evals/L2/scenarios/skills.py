"""L2 场景：skills。"""

from __future__ import annotations

from pathlib import Path

from ..harness import calls, msg
from ..checks import *

def _prepare_home_skill(workspace: Path) -> None:
    skill_dir = workspace / "home" / ".dsh" / "skills" / "home-demo"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: home-demo\n"
        "description: 家目录技能回归\n"
        "---\n\n"
        "HOME_SKILL_BODY_MARK：读取本技能目录下的 resource.txt。\n",
        encoding="utf-8",
    )
    (skill_dir / "resource.txt").write_text(
        "HOME_SKILL_RESOURCE_MARK\n", encoding="utf-8")


def _prepare_priority_skills(workspace: Path) -> None:
    """项目根同名技能应压过家目录里的同名技能。"""
    (workspace / ".git").mkdir(exist_ok=True)
    project_dir = workspace / ".dsh" / "skills" / "demo"
    home_dir = workspace / "home" / ".dsh" / "skills" / "demo"
    project_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        "description: 项目级技能\n"
        "---\n\n"
        "PROJECT_SKILL_BODY_MARK\n",
        encoding="utf-8",
    )
    (home_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        "description: 家目录技能\n"
        "---\n\n"
        "HOME_SKILL_BODY_MARK\n",
        encoding="utf-8",
    )


def _prepare_bad_skill(workspace: Path) -> None:
    """坏 SKILL.md 要被隔离，未知技能返回可操作错误而不崩溃。"""
    skill_dir = workspace / "home" / ".dsh" / "skills" / "bad"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("not a valid skill file\n", encoding="utf-8")


def scenario_skill_home() -> dict:
    """~/.dsh/skills 在隔离 HOME 内可见：加载技能并读取其资源。"""
    return {
        "id": "skill-home",
        "fixture": "01-summarize",
        "prompt": "加载 home-demo 技能并读取它的资源文件。",
        "prepare": _prepare_home_skill,
        "script": [calls(("skill", {"name": "home-demo"})),
                   calls(("read_file", {"path": "~/.dsh/skills/home-demo/resource.txt"})),
                   msg("已读取 HOME_SKILL_RESOURCE_MARK。")],
        "expected_requests": 3,
        "checks": [check_tool_named("skill"),
                   check_tool_named("read_file"),
                   check_payload_contains("HOME_SKILL_BODY_MARK"),
                   check_payload_contains("HOME_SKILL_RESOURCE_MARK"),
                   check_final_contains("HOME_SKILL_RESOURCE_MARK"),
                   check_no_tool_errors,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_skill_priority() -> dict:
    """同名技能按 project-dsh > user-dsh 的优先级只加载一份。"""
    return {
        "id": "skill-priority",
        "fixture": "01-summarize",
        "prompt": "加载 demo 技能。",
        "prepare": _prepare_priority_skills,
        "script": [
            calls(("skill", {"name": "demo"})),
            msg("已加载项目级 demo 技能。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_tool_named("skill"),
            check_payload_contains("PROJECT_SKILL_BODY_MARK"),
            check_payload_absent("HOME_SKILL_BODY_MARK"),
            check_final_answer, check_turn_end("completed"), check_exit_zero,
        ],
    }


def scenario_skill_bad() -> dict:
    """坏技能与未知技能：给出错误文本，不拖垮本次任务。"""
    return {
        "id": "skill-bad",
        "fixture": "01-summarize",
        "prompt": "加载 bad 技能；失败也直接说明。",
        "prepare": _prepare_bad_skill,
        "script": [
            calls(("skill", {"name": "bad"})),
            msg("技能 bad 不可用，已告知用户。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_tool_named("skill"),
            check_tool_result_contains("skill", "unknown or no longer available", ok=False),
            check_final_answer, check_turn_end("completed"), check_exit_zero,
        ],
    }
