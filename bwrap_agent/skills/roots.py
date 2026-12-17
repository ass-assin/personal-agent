"""技能根目录与名称规则。"""

from __future__ import annotations

import os
from pathlib import Path

from ..core.isolation.policy import canonical_path
from .constants import SKILL_NAME_RE
from .models import SkillRoot


def is_skill_name(name: object) -> bool:
    return isinstance(name, str) and SKILL_NAME_RE.fullmatch(name) is not None


def find_project_root(cwd: Path | str) -> Path:
    """向上找最近的 `.git`（目录或 worktree 文件）；找不到就用 cwd。"""
    current = canonical_path(cwd)
    for directory in (current, *current.parents):
        if (directory / ".git").exists():
            return directory
    return current


def default_roots(project_root: Path, *, home: Path | None = None) -> tuple[SkillRoot, ...]:
    """按优先级返回默认技能根。自定义目录来自 BWRAP_SKILL_DIRS。"""
    project_root = canonical_path(project_root)
    home = canonical_path(home or Path.home())
    roots = [
        SkillRoot(project_root / ".dsh" / "skills", "project-dsh", rank=100),
        SkillRoot(project_root / ".agents" / "skills", "project-agents", rank=200),
        SkillRoot(project_root / "skills", "project-skills", rank=250),
    ]
    for env_name in ("AGENT_SKILL_DIRS", "BWRAP_SKILL_DIRS"):
        for raw in os.environ.get(env_name, "").split(os.pathsep):
            raw = raw.strip()
            if raw:
                roots.append(SkillRoot(Path(raw).expanduser(), "custom", rank=300))
    roots.extend([
        SkillRoot(home / ".dsh" / "skills", "user-dsh",
                  skip_system=True, check_policy=False, rank=400),
        SkillRoot(home / ".agents" / "skills", "user-agents",
                  check_policy=False, rank=500),
    ])
    return tuple(roots)
