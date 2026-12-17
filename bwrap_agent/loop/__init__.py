"""Turn 执行器：拆分为 helpers/runner/execution/context/entry 后对外保持原 API。"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable

from .. import config, llm
from ..llm import prompts
from ..core import tools
from ..core.isolation import escalation
from ..core.runtime import write_intent
from ..core.interaction.ask_user import AskRequest, AskResult, AskUserHandler, prompt_user
from ..core.runtime.jobs import JobRegistry
from ..core.runtime.budget import TimeBudget
from ..memory.instructions import InstructionChain
from ..memory.store import MemoryStore
from ..core.isolation.policy import PROJECT_ROOT, Policy, build_policy
from ..skills import SkillRegistry, render_catalog, render_skill_content
from ..session import compaction, runlog, session
from ..ui import console
from ..ui.color import CYAN, MAGENTA, RED, YELLOW

from .helpers import (
    Approve, TurnBrokenArgs, TurnSameError, TurnStuck, TurnTruncated, _ToolJob,
    _abbreviate_arguments, _denial_kind, _error_signature, _escalation_of,
    _first_user_text, _is_argument_error_reply, _is_denial_reply, _is_failed_reply,
    _parse_tool_arguments, _step_outcome_for, _subject_of_tool_call,
    _take_finished_result,
)

from .context import ContextMixin
from .execution import ExecutionMixin
from .runner import TurnRunner
from .entry import run_turn

__all__ = [
    "TurnRunner", "run_turn", "Approve", "TurnStuck", "TurnSameError",
    "TurnBrokenArgs", "TurnTruncated", "_ToolJob",
]
