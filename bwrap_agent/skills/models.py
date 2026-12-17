"""技能发现/加载使用的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..core.isolation.policy import canonical_path


@dataclass(frozen=True)
class SkillRoot:
    """一个技能根目录及其来源信息。"""

    path: Path
    source: str
    skip_system: bool = False
    # 用户级配置目录可能位于 bwrap 隐藏的家目录里；技能加载器是 agent 自身的
    # 配置入口，可以读它，但仍然要求解析后的文件留在该根目录内。
    check_policy: bool = True
    # 优先级元数据；实际覆盖顺序仍由 registry 中 provider 的顺序决定。
    rank: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", canonical_path(self.path))


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    content: str
    when_to_use: str = ""
    model_invocable: bool = True
    user_invocable: bool = True
    source: str = ""
    path: Path | None = None
    resource_base: Path | None = None
    provider: str = ""
    revision: str = ""


@dataclass(frozen=True)
class DiscoverResult:
    skills: tuple[Skill, ...]
    warnings: tuple[str, ...] = ()
    incomplete: bool = False
    providers: tuple[dict, ...] = ()
    revision: str = ""


@dataclass(frozen=True)
class SkillSnapshot:
    """一次目录快照：模型能看到的目录文本、稳定 digest 和完整发现结果。"""

    text: str
    digest: str
    skills: tuple[Skill, ...]
    entries: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()
    incomplete: bool = False
    providers: tuple[dict, ...] = ()
    revision: str = ""
    catalog: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SkillProviderResult:
    """一个 provider 的一次发现结果。"""

    skills: tuple[Skill, ...] = ()
    warnings: tuple[str, ...] = ()
    incomplete: bool = False
    revision: str = ""
    provider: str = ""
    source: str = ""
    kind: str = "local"
    details: dict = field(default_factory=dict)
