"""bwrap_agent.core.runtime 子包。"""

from .agent import AgentDescriptor, new_agent_id
from .runtime import (
    STATE_IDLE,
    STATE_RUNNING,
    STATE_STOPPED,
    AgentHandle,
    AgentRuntime,
)

__all__ = [
    "AgentDescriptor",
    "AgentHandle",
    "AgentRuntime",
    "STATE_IDLE",
    "STATE_RUNNING",
    "STATE_STOPPED",
    "new_agent_id",
]
