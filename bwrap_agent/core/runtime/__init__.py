"""bwrap_agent.core.runtime 子包。"""

from .agent import AgentDescriptor, new_agent_id
from .runtime import (
    STATE_IDLE,
    STATE_RUNNING,
    STATE_STOPPED,
    AgentHandle,
    AgentRuntime,
)
from .presets import (
    Preset,
    PresetError,
    ResolvedPreset,
    get_preset,
    load_presets,
    resolve_preset,
)

__all__ = [
    "AgentDescriptor",
    "AgentHandle",
    "AgentRuntime",
    "Preset",
    "PresetError",
    "ResolvedPreset",
    "STATE_IDLE",
    "STATE_RUNNING",
    "STATE_STOPPED",
    "get_preset",
    "load_presets",
    "new_agent_id",
    "resolve_preset",
]
