"""流式响应与中止连接测试：不联网，用假 urlopen / 假 complete。"""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("COMPLETION_BASE_URL", "https://example.invalid/v1")
os.environ.setdefault("COMPLETION_API_KEY", "sk-offline")
os.environ.setdefault("COMPLETION_MODEL", "offline-model")

from bwrap_agent import config, llm, loop  # noqa: E402
from bwrap_agent.core.isolation.policy import build_policy  # noqa: E402
from bwrap_agent.session.runlog import RunLog  # noqa: E402
from bwrap_agent.session.session import Session  # noqa: E402


class FakeLog:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def event(self, kind: str, **fields) -> None:
        self.events.append({"kind": kind, **fields})


def sse_body(*chunks: dict | str) -> bytes:
    lines = []
    for chunk in chunks:
        if chunk == "[DONE]":
            lines.append(b"data: [DONE]\n\n")
        else:
            lines.append(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
    return b"".join(lines)


def json_response(item: dict) -> bytes:
    return json.dumps(item, ensure_ascii=False).encode()


def response_from(body: bytes):
    class Resp:
        def __enter__(self):
            return io.BytesIO(body)

        def __exit__(self, *exc):
            return False

    return Resp()


def http_error_with_body(code: int, body: str):
    import urllib.error

    return urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions", code, "boom", {},
        io.BytesIO(body.encode()))


def test_build_payload_stream_flag() -> None:
    messages = [{"role": "user", "content": "hi"}]
    plain = llm._build_payload("m", messages, None)
    assert "stream" not in plain
    streamed = llm._build_payload("m", messages, None, stream=True)
    assert streamed["stream"] is True
    assert streamed["stream_options"] == {"include_usage": True}
    no_usage = llm._build_payload("m", messages, None, stream=True, include_usage=False)
    assert no_usage["stream"] is True
    assert "stream_options" not in no_usage


def test_stream_content_tool_calls_usage_and_log() -> None:
    reqs = []

    def fake_urlopen(req, timeout=None):
        reqs.append(req)
        return response_from(sse_body(
            {"choices": [{"delta": {"role": "assistant", "content": "你"}}]},
            {"choices": [{"delta": {"content": "好"}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"pa'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": 'th":"a.py"}'}}]},
                "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3}},
            "[DONE]",
        ))

    parts: list[str] = []
    usage: dict = {}
    finish: dict = {}
    fake_log = FakeLog()
    with mock.patch.object(llm.urllib.request, "urlopen", side_effect=fake_urlopen):
        message = llm.complete(
            [{"role": "user", "content": "x"}], log=fake_log,
            usage_out=usage, finish_out=finish, on_text=parts.append,
        )

    assert parts == ["你", "好"]
    assert message["content"] == "你好"
    assert message["tool_calls"][0]["id"] == "call_1"
    assert message["tool_calls"][0]["function"]["name"] == "read_file"
    assert message["tool_calls"][0]["function"]["arguments"] == '{"path":"a.py"}'
    assert usage == {"prompt_tokens": 12, "completion_tokens": 3}
    assert finish["reason"] == "tool_calls"
    assert len(fake_log.events) == 1
    assert fake_log.events[0]["kind"] == "llm_response"
    assert fake_log.events[0]["usage"] == usage
    assert fake_log.events[0]["finish_reason"] == "tool_calls"
    payload = json.loads(reqs[0].data)
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}


def test_stream_request_accepts_plain_json_response() -> None:
    def fake_urlopen(req, timeout=None):
        return response_from(json_response({
            "choices": [{"message": {"role": "assistant", "content": "普通回答"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        }))

    parts: list[str] = []
    usage: dict = {}
    with mock.patch.object(llm.urllib.request, "urlopen", side_effect=fake_urlopen):
        message = llm.complete(
            [{"role": "user", "content": "x"}], usage_out=usage, on_text=parts.append)

    assert message["content"] == "普通回答"
    assert parts == []
    assert usage["completion_tokens"] == 2


def test_stream_options_fallback_on_400() -> None:
    reqs = []

    def fake_urlopen(req, timeout=None):
        reqs.append(req)
        if len(reqs) == 1:
            raise http_error_with_body(400, '{"error":{"message":"unknown field stream_options"}}')
        return response_from(sse_body(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
            "[DONE]",
        ))

    parts: list[str] = []
    with mock.patch.object(llm.urllib.request, "urlopen", side_effect=fake_urlopen), \
            mock.patch.object(config, "LLM_RETRIES", 2):
        message = llm.complete([{"role": "user", "content": "x"}], on_text=parts.append)

    assert message["content"] == "ok"
    assert parts == ["ok"]
    first = json.loads(reqs[0].data)
    second = json.loads(reqs[1].data)
    assert "stream_options" in first
    assert second["stream"] is True
    assert "stream_options" not in second


def test_abort_during_stream_shuts_socket_without_retry() -> None:
    class FakeSocket:
        def __init__(self) -> None:
            self.shutdowns: list[int] = []

        def shutdown(self, how: int) -> None:
            self.shutdowns.append(how)

    sock = FakeSocket()

    class Body:
        def __init__(self) -> None:
            self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=sock))
            self.closed = False
            self._first = True

        def readline(self):
            if self._first:
                self._first = False
                return sse_body({"choices": [{"delta": {"content": "半"}}]})
            raise KeyboardInterrupt

        def close(self) -> None:
            self.closed = True

    body = Body()

    class Resp:
        def __enter__(self):
            return body

        def __exit__(self, *exc):
            return False

    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        return Resp()

    parts: list[str] = []
    with mock.patch.object(llm.urllib.request, "urlopen", side_effect=fake_urlopen):
        try:
            llm.complete([{"role": "user", "content": "x"}], on_text=parts.append)
        except KeyboardInterrupt:
            caught = True
        else:
            caught = False

    assert caught is True
    assert parts == ["半"]
    assert len(calls) == 1
    assert sock.shutdowns == [2]  # socket.SHUT_RDWR
    assert body.closed is True


def test_loop_streams_final_answer_once() -> None:
    policy = build_policy("read-only")
    sess = Session(log=RunLog(None))
    session = [{"role": "user", "content": "问"}]
    seen: dict = {}

    def fake_complete(messages, tool_specs=None, **kw):
        seen.update(kw)
        callback = kw.get("on_text")
        assert callback is not None
        callback("流式")
        callback("回答")
        if kw.get("finish_out") is not None:
            kw["finish_out"]["reason"] = "stop"
        return {"role": "assistant", "content": "流式回答"}

    out = io.StringIO()
    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        with redirect_stdout(out):
            runner = loop.TurnRunner(sess, policy, verbose=True)
            sess.turn_start("问", mode=policy.mode, max_steps=2)
            answer = runner.run(session, task="问")

    assert answer == "流式回答"
    assert out.getvalue().count("流式回答") == 1
    assert "最终回答" not in out.getvalue()
    assert "on_text" in seen
