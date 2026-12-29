"""切片 0：配置对象化（ModelSettings / PromptSpec / RunConfig / CompactionSettings）测试。"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from bwrap_agent import config, llm, loop
from bwrap_agent.llm import prompts
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session import compaction
from bwrap_agent.session.session import Session
from bwrap_agent.config.settings import ModelSettings, RunConfig


def _json_response(item: dict):
    class Resp:
        def __enter__(self):
            return io.BytesIO(json.dumps(item, ensure_ascii=False).encode())

        def __exit__(self, *exc):
            return False

    return Resp()


def _http_error(code: int, body: str = ""):
    return urllib.error.HTTPError(
        "https://api.test/v1/chat/completions", code, "boom", {},
        io.BytesIO(body.encode()) if body else None,
    )


def _model_settings(**overrides) -> ModelSettings:
    values = dict(
        base_url="https://api.test/v1",
        api_key="sk-sub",
        model="sub-model",
        temperature=0.7,
        max_output_tokens=2048,
        request_timeout=7.5,
        retries=2,
        backoff=0.0,
        stream_include_usage=False,
    )
    values.update(overrides)
    return ModelSettings(**values)


def test_model_settings_from_env_reads_current_env_and_config(monkeypatch) -> None:
    monkeypatch.setenv("COMPLETION_BASE_URL", "https://x.test/v1/")
    monkeypatch.setenv("COMPLETION_API_KEY", "sk-x")
    monkeypatch.setenv("COMPLETION_MODEL", "m1")
    monkeypatch.setattr(config, "TEMPERATURE", 0.3)
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 1234)
    monkeypatch.setattr(config, "REQUEST_TIMEOUT", 42)
    monkeypatch.setattr(config, "LLM_RETRIES", 5)
    monkeypatch.setattr(config, "LLM_BACKOFF", 1.5)
    monkeypatch.setattr(config, "STREAM_INCLUDE_USAGE", False)

    settings = ModelSettings.from_env()
    assert settings.endpoint() == ("https://x.test/v1", "sk-x", "m1")
    assert settings.temperature == 0.3
    assert settings.max_output_tokens == 1234
    assert settings.request_timeout == 42
    assert settings.retries == 5
    assert settings.backoff == 1.5
    assert settings.stream_include_usage is False


def test_model_settings_endpoint_reports_missing_env(monkeypatch) -> None:
    for name in ("COMPLETION_BASE_URL", "COMPLETION_API_KEY", "COMPLETION_MODEL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="缺少 COMPLETION_BASE_URL"):
        ModelSettings.from_env().endpoint()
    with pytest.raises(RuntimeError, match="缺少 COMPLETION_BASE_URL"):
        llm._api_endpoint()


def test_complete_uses_explicit_model_settings(monkeypatch) -> None:
    for name in ("COMPLETION_BASE_URL", "COMPLETION_API_KEY", "COMPLETION_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 8192)
    calls: list[tuple[object, float | None]] = []

    def fake_urlopen(req, timeout=None):
        calls.append((req, timeout))
        return _json_response({"choices": [
            {"message": {"role": "assistant", "content": "ok"},
             "finish_reason": "stop"}]})

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    settings = _model_settings()
    message = llm.complete([{"role": "user", "content": "hi"}], settings=settings)
    assert message["content"] == "ok"
    req, timeout = calls[0]
    payload = json.loads(req.data)
    assert req.full_url == "https://api.test/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer sk-sub"
    assert payload["model"] == "sub-model"
    assert payload["temperature"] == 0.7
    assert payload["max_tokens"] == 2048
    assert timeout == 7.5

    # 显式配置的流式开关生效：on_text 触发 stream，但 stream_include_usage=False 不加 stream_options
    text: list[str] = []
    llm.complete([{"role": "user", "content": "hi"}], settings=settings,
                 on_text=text.append)
    payload = json.loads(calls[1][0].data)
    assert payload["stream"] is True
    assert "stream_options" not in payload


def test_explicit_settings_shrink_does_not_touch_global(monkeypatch) -> None:
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 8192)
    settings = _model_settings(max_output_tokens=2000)
    calls = []
    script = [
        _http_error(400, '{"error": {"message": "max_tokens too large"}}'),
        {"choices": [{"message": {"role": "assistant", "content": "ok"},
                      "finish_reason": "stop"}]},
    ]

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        item = script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _json_response(item)

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    message = llm.complete([{"role": "user", "content": "x"}], settings=settings)
    assert message["content"] == "ok"
    assert settings.max_output_tokens == 1000
    assert config.MAX_OUTPUT_TOKENS == 8192
    assert json.loads(calls[1].data)["max_tokens"] == 1000


def test_default_complete_still_mirrors_global_shrink(monkeypatch) -> None:
    monkeypatch.setenv("COMPLETION_BASE_URL", "https://api.test/v1")
    monkeypatch.setenv("COMPLETION_API_KEY", "sk-env")
    monkeypatch.setenv("COMPLETION_MODEL", "env-model")
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 2000)
    monkeypatch.setattr(config, "LLM_RETRIES", 2)
    monkeypatch.setattr(config, "LLM_BACKOFF", 0.0)
    script = [
        _http_error(400, '{"error": {"message": "max_tokens too large"}}'),
        {"choices": [{"message": {"role": "assistant", "content": "ok"},
                      "finish_reason": "stop"}]},
    ]

    def fake_urlopen(req, timeout=None):
        item = script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _json_response(item)

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    message = llm.complete([{"role": "user", "content": "x"}])
    assert message["content"] == "ok"
    assert config.MAX_OUTPUT_TOKENS == 1000


def test_prompt_spec_and_system_message(monkeypatch) -> None:
    policy = build_policy("read-only")
    monkeypatch.setenv("AGENT_SYSTEM_PROMPT", "env-base")
    monkeypatch.setenv("AGENT_SYSTEM_PROMPT_SUFFIX", "-env-suffix")
    env_spec = prompts.PromptSpec.from_env()
    assert env_spec.base == "env-base"
    assert env_spec.suffix == "-env-suffix"
    assert prompts.system_message(policy)["content"].startswith("env-base-env-suffix")

    spec = prompts.PromptSpec(base="CUSTOM BASE", suffix="\nSUFFIX")
    message = prompts.system_message(policy, "catalog-line", spec=spec)
    assert message == {
        "role": "system",
        "content": (f"CUSTOM BASE\nSUFFIX\n当前策略：{policy.describe()}\n"
                    f"{prompts.SANDBOX_ACCESS_NOTE}\ncatalog-line"),
    }


def test_run_config_from_env(monkeypatch) -> None:
    monkeypatch.setenv("COMPLETION_BASE_URL", "https://x.test/v1/")
    monkeypatch.setenv("COMPLETION_API_KEY", "sk-x")
    monkeypatch.setenv("COMPLETION_MODEL", "m1")
    monkeypatch.setenv("AGENT_CONTEXT_WINDOW", "50000")
    monkeypatch.setenv("AGENT_COMPACTION_CHAR_GATE", "123")
    monkeypatch.setattr(config, "MAX_STEPS", 7)
    monkeypatch.setattr(config, "MAX_SECONDS", 12)
    monkeypatch.setattr(config, "INSTRUCTIONS_MAX_BYTES", 111)
    monkeypatch.setattr(config, "MEMORY_BUDGET_BYTES", 222)

    rc = RunConfig.from_env()
    assert rc.max_steps == 7
    assert rc.max_seconds == 12
    assert rc.model.model == "m1"
    assert rc.model.endpoint() == ("https://x.test/v1", "sk-x", "m1")
    assert rc.compaction.window == 50000
    assert rc.compaction.gate == 123
    assert rc.instructions_max_bytes == 111
    assert rc.memory_budget_bytes == 222
    budget = rc.compaction.make_budget()
    assert budget.window == 50000
    assert budget.gate == 123


def test_runner_uses_explicit_run_config(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SYSTEM_PROMPT", "SHOULD NOT BE USED")
    policy = build_policy("read-only")
    model = _model_settings()
    rc = RunConfig(
        max_steps=3,
        max_seconds=45.0,
        model=model,
        prompt=prompts.PromptSpec(base="CUSTOM BASE", suffix="\nSUFFIX"),
        compaction=compaction.CompactionSettings(window=50000, gate=1234),
        instructions_max_bytes=333,
        memory_budget_bytes=444,
    )
    calls: list[tuple[list[dict], list[dict] | None, dict]] = []

    def fake_complete(messages, tool_specs=None, **kwargs):
        calls.append((messages, tool_specs, kwargs))
        return {"role": "assistant", "content": "done"}

    monkeypatch.setattr(llm, "complete", fake_complete)
    runner = loop.TurnRunner(Session(), policy, verbose=False, run_config=rc)
    assert runner.max_steps == 3
    assert runner.budget.window == 50000
    assert runner.budget.gate == 1234
    assert runner.time_budget.max_seconds == 45.0
    assert runner.instructions.max_bytes == 333
    assert runner.memory.budget == 444
    assert runner.model_settings is model

    answer = runner.run([{"role": "user", "content": "hello"}], task="hello")
    assert answer == "done"
    messages, _specs, kwargs = calls[0]
    assert kwargs["settings"] is model
    assert messages[0]["content"].startswith("CUSTOM BASE\nSUFFIX\n当前策略：")
    assert "SHOULD NOT BE USED" not in messages[0]["content"]


def test_entry_forwards_run_config(monkeypatch) -> None:
    policy = build_policy("read-only")
    model = _model_settings()
    rc = RunConfig(
        max_steps=2,
        max_seconds=30.0,
        model=model,
        prompt=prompts.PromptSpec(base="ENTRY BASE"),
        compaction=compaction.CompactionSettings(window=30000),
        instructions_max_bytes=111,
        memory_budget_bytes=222,
    )
    calls: list[dict] = []

    def fake_complete(messages, tool_specs=None, **kwargs):
        calls.append(kwargs)
        return {"role": "assistant", "content": "entry-done"}

    monkeypatch.setattr(llm, "complete", fake_complete)
    sess = Session()
    answer = loop.run_turn("hi", policy=policy, verbose=False,
                           turn_session=sess, run_config=rc)
    assert answer == "entry-done"
    assert calls[0]["settings"] is model
    assert sess.events  # 产生了事件日志
