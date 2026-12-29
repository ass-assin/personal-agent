"""运行配置对象：模型、提示词、预算与单轮限制。

把原先散落在进程级 env / ``config`` 模块里的读取收进可显式传入的对象：

- ``ModelSettings``：endpoint、生成参数、超时、重试与流式开关；
- ``PromptSpec``（定义在 llm/prompts.py）：系统提示词正文与后缀；
- ``CompactionSettings`` 定义在 session/compaction.py；
- ``RunConfig``：一次运行（turn）用到的全部配置。

所有 ``from_env()`` 都在**调用时**读取 env 与 ``config``，因此不传配置的默认
路径与旧行为保持一致（测试里临时修改 ``config.*`` 仍然生效）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .. import config
from ..llm.prompts import PromptSpec
from ..session.compaction import CompactionSettings


@dataclass
class ModelSettings:
    """模型端点与单次调用的参数（可变：网关要求降 max_tokens 时原地减半）。"""

    base_url: str
    api_key: str
    model: str
    temperature: float
    max_output_tokens: int
    request_timeout: float
    retries: int
    backoff: float
    stream_include_usage: bool

    @classmethod
    def from_env(cls) -> "ModelSettings":
        return cls(
            base_url=(os.environ.get("COMPLETION_BASE_URL") or "").rstrip("/"),
            api_key=os.environ.get("COMPLETION_API_KEY") or "",
            model=os.environ.get("COMPLETION_MODEL") or "",
            temperature=config.TEMPERATURE,
            max_output_tokens=config.MAX_OUTPUT_TOKENS,
            request_timeout=config.REQUEST_TIMEOUT,
            retries=config.LLM_RETRIES,
            backoff=config.LLM_BACKOFF,
            stream_include_usage=config.STREAM_INCLUDE_USAGE,
        )

    def endpoint(self) -> tuple[str, str, str]:
        if not self.base_url or not self.api_key or not self.model:
            raise RuntimeError(
                "缺少 COMPLETION_BASE_URL / COMPLETION_API_KEY / COMPLETION_MODEL，"
                "请在 bwrap-agent/.env 或环境变量里配置。"
            )
        return self.base_url.rstrip("/"), self.api_key, self.model


@dataclass(frozen=True)
class RunConfig:
    """一次运行（一个 turn）的完整配置，可整体传给 TurnRunner / run_turn。"""

    max_steps: int
    max_seconds: float
    model: ModelSettings
    prompt: PromptSpec
    compaction: CompactionSettings
    instructions_max_bytes: int
    memory_budget_bytes: int
    validators: list[dict] | None = None

    @classmethod
    def from_env(cls) -> "RunConfig":
        return cls(
            max_steps=config.MAX_STEPS,
            max_seconds=config.MAX_SECONDS,
            model=ModelSettings.from_env(),
            prompt=PromptSpec.from_env(),
            compaction=CompactionSettings.from_env(),
            instructions_max_bytes=config.INSTRUCTIONS_MAX_BYTES,
            memory_budget_bytes=config.MEMORY_BUDGET_BYTES,
        )
