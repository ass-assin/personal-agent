"""LLM 客户端：OpenAI 兼容的 /chat/completions，带重试与上下文超限识别。

只做「发一次请求、拿回 assistant message」，不知道工具、不知道沙箱、不写事件流
（除了 llm_response / llm_retry 两条诊断事件）。
"""

from __future__ import annotations

import json
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Callable

from .. import config
from ..config.settings import ModelSettings
from ..session.compaction import ContextOverflowError, is_context_overflow
from ..session.runlog import RunLog

RETRYABLE_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
    json.JSONDecodeError,
    ValueError,
    RuntimeError,
)


def _api_endpoint() -> tuple[str, str, str]:
    return ModelSettings.from_env().endpoint()


def _build_payload(
    model: str,
    messages: list[dict],
    tool_specs: list[dict] | None,
    stream: bool = False,
    include_usage: bool | None = None,
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict:
    payload: dict = {
        "model": model,
        "messages": messages,
        "temperature": config.TEMPERATURE if temperature is None else temperature,
        "max_tokens": config.MAX_OUTPUT_TOKENS if max_tokens is None else max_tokens,
    }
    if stream:
        payload["stream"] = True
        use_usage = config.STREAM_INCLUDE_USAGE if include_usage is None else include_usage
        if use_usage:
            payload["stream_options"] = {"include_usage": True}
    if tool_specs:
        payload["tools"] = tool_specs
        payload["tool_choice"] = "auto"
    return payload


def _build_request(base: str, key: str, payload: dict) -> urllib.request.Request:
    return urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
    )


def _error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _is_retryable(exc: BaseException) -> bool:
    """4xx（鉴权/参数错误）重试没有意义；5xx、429、网络、坏 JSON 都值得再试。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, RETRYABLE_ERRORS)


def _record_response(*, finish_reason, usage, attempt: int, started: float,
                     log: RunLog | None, usage_out: dict | None,
                     finish_out: dict | None,
                     max_output_tokens: int | None = None) -> None:
    if usage_out is not None:
        usage_out.clear()
        usage_out.update(usage or {})
    if finish_out is not None:
        # 调用方要据此区分「答完了」和「被 max_tokens 截断」：
        # 截断时 message 可能没有正文，不能默认当成最终回答。
        finish_out["reason"] = finish_reason
    if log:
        log.event(
            "llm_response",
            attempt=attempt,
            elapsed_s=round(time.monotonic() - started, 3),
            finish_reason=finish_reason,
            usage=usage,
        )
    if finish_reason == "length":
        shown = config.MAX_OUTPUT_TOKENS if max_output_tokens is None else max_output_tokens
        print(
            f"[llm] 响应被 max_tokens={shown} 截断（finish_reason=length），"
            "工具参数可能因此损坏",
            file=sys.stderr,
            flush=True,
        )


def _parse_response(data: dict, *, attempt: int, started: float, log: RunLog | None,
           usage_out: dict | None, finish_out: dict | None = None,
           max_output_tokens: int | None = None) -> dict:
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"响应里没有 choices：{str(data)[:200]}")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise RuntimeError(f"choices[0] 缺少 message：{str(choice)[:200]}")
    _record_response(
        finish_reason=choice.get("finish_reason"),
        usage=data.get("usage"),
        attempt=attempt,
        started=started,
        log=log,
        usage_out=usage_out,
        finish_out=finish_out,
        max_output_tokens=max_output_tokens,
    )
    return message


def _iter_response_lines(resp):
    """按行读取响应；兼容真实的 HTTPResponse 和测试里的 BytesIO。"""
    readline = getattr(resp, "readline", None)
    if callable(readline):
        while True:
            line = readline()
            if not line:
                return
            yield line
    else:
        yield from resp


def _line_text(raw) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw)


def _append_stream_content(parts: list[str], content, on_text) -> None:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        # 少数网关把内容分片序列化成 content parts 数组。
        text = "".join(
            part.get("text", "") for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    else:
        return
    if not text:
        return
    parts.append(text)
    if on_text is not None:
        on_text(text)


def _merge_tool_call_delta(calls: dict[int, dict], delta: dict) -> None:
    index = delta.get("index", 0)
    try:
        index = int(index)
    except (TypeError, ValueError):
        index = 0
    call = calls.setdefault(index, {
        "id": "",
        "type": "function",
        "function": {"name": "", "arguments": ""},
    })
    if delta.get("id"):
        call["id"] = str(delta["id"])
    if delta.get("type"):
        call["type"] = str(delta["type"])
    function = delta.get("function") or {}
    if not isinstance(function, dict):
        return
    name = function.get("name")
    if isinstance(name, str):
        call["function"]["name"] += name
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        call["function"]["arguments"] += arguments
    elif arguments is not None:
        call["function"]["arguments"] += json.dumps(
            arguments, ensure_ascii=False, separators=(",", ":"))


def _consume_sse(lines, first_line, *, attempt: int, started: float,
                 log: RunLog | None, usage_out: dict | None,
                 finish_out: dict | None, on_text,
                 max_output_tokens: int | None = None) -> dict:
    """消费 OpenAI 兼容的 SSE 流，汇总成一条完整 assistant message。"""
    content_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    usage = None
    finish_reason = None
    saw_choice = False
    finished = False

    def handle_line(raw) -> None:
        nonlocal usage, finish_reason, saw_choice, finished
        if finished:
            return
        line = _line_text(raw).rstrip("\r\n")
        if not line or line.startswith(":"):
            return
        if line.startswith(("event:", "id:", "retry:")):
            return
        if not line.startswith("data:"):
            return
        data = line[5:].strip()
        if data == "[DONE]":
            finished = True
            return
        chunk = json.loads(data)
        if not isinstance(chunk, dict):
            raise RuntimeError(f"流式响应分片不是对象：{str(chunk)[:200]}")
        error = chunk.get("error")
        if error:
            raise RuntimeError(f"流式响应错误：{str(error)[:300]}")
        if chunk.get("usage") is not None:
            usage = chunk.get("usage")
        choices = chunk.get("choices") or []
        if not choices:
            return
        saw_choice = True
        choice = choices[0]
        if not isinstance(choice, dict):
            return
        if choice.get("finish_reason") is not None:
            finish_reason = choice.get("finish_reason")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return
        _append_stream_content(content_parts, delta.get("content"), on_text)
        for call_delta in delta.get("tool_calls") or []:
            if isinstance(call_delta, dict):
                _merge_tool_call_delta(tool_calls, call_delta)

    handle_line(first_line)
    for raw in lines:
        if finished:
            break
        handle_line(raw)

    if not saw_choice:
        raise RuntimeError("流式响应里没有 choices")
    content = "".join(content_parts)
    message: dict = {
        "role": "assistant",
        "content": content if content else None,
    }
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    elif message["content"] is None:
        message["content"] = ""
    _record_response(
        finish_reason=finish_reason,
        usage=usage,
        attempt=attempt,
        started=started,
        log=log,
        usage_out=usage_out,
        finish_out=finish_out,
        max_output_tokens=max_output_tokens,
    )
    return message


def _read_response(resp, *, attempt: int, started: float, log: RunLog | None,
                  usage_out: dict | None, finish_out: dict | None,
                  on_text, max_output_tokens: int | None = None) -> dict:
    """读取普通 JSON 或 OpenAI SSE 响应；两者在响应形状上自动识别。"""
    lines = _iter_response_lines(resp)
    first = next(lines, None)
    if first is None:
        raise RuntimeError("模型响应为空")
    # 跳过 SSE 前的空行和注释（keep-alive）。
    while _line_text(first).strip() in ("",) or _line_text(first).lstrip().startswith(":"):
        first = next(lines, None)
        if first is None:
            raise RuntimeError("模型响应为空")
    lead = _line_text(first).lstrip("\ufeff \t\r\n")
    if lead.startswith(("data:", "event:", "id:", "retry:")):
        return _consume_sse(
            lines, first, attempt=attempt, started=started, log=log,
            usage_out=usage_out, finish_out=finish_out, on_text=on_text,
            max_output_tokens=max_output_tokens,
        )
    rest = b""
    read = getattr(resp, "read", None)
    if callable(read):
        rest = read()
    else:
        rest = "".join(_line_text(raw) for raw in lines).encode("utf-8")
    if isinstance(first, str):
        first_bytes = first.encode("utf-8")
    else:
        first_bytes = first
    if isinstance(rest, str):
        rest = rest.encode("utf-8")
    data = json.loads((first_bytes + rest).decode("utf-8"))
    return _parse_response(data, attempt=attempt, started=started, log=log,
                           usage_out=usage_out, finish_out=finish_out,
                           max_output_tokens=max_output_tokens)


def _abort_response(resp) -> None:
    """用户取消时尽快断开当前 HTTP 流（不等服务端把整段生成完）。"""
    fp = getattr(resp, "fp", None)
    sock = (
        getattr(getattr(fp, "raw", None), "_sock", None)
        or getattr(fp, "_sock", None)
        or getattr(resp, "_sock", None)
    )
    if sock is not None:
        shutdown = getattr(sock, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _send_attempt(req: urllib.request.Request, *, attempt: int, log: RunLog | None,
             usage_out: dict | None, finish_out: dict | None = None,
             timeout: float | None = None, on_text: Callable[[str], None] | None = None,
             max_output_tokens: int | None = None) -> dict:
    """发一次请求。HTTP 上下文超限转成 ContextOverflowError（不重试）。"""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout or config.REQUEST_TIMEOUT) as resp:
            try:
                return _read_response(
                    resp, attempt=attempt, started=started, log=log,
                    usage_out=usage_out, finish_out=finish_out, on_text=on_text,
                    max_output_tokens=max_output_tokens,
                )
            except BaseException:
                _abort_response(resp)
                raise
    except urllib.error.HTTPError as exc:
        body = _error_body(exc)
        # HTTPError 的 body 只能读一次：缓存下来，上层（降 max_tokens）还要用
        exc.body = body   # type: ignore[attr-defined]
        if is_context_overflow(exc.code, body):
            raise ContextOverflowError(
                f"LLM 上下文超限（HTTP {exc.code}）：{body[:300]}"
            ) from exc
        raise


def _needs_output_shrink(exc: BaseException,
                         max_output_tokens: int | None = None) -> bool:
    """网关拒绝大的 max_tokens（常见于只接受 2000 的灰度模型）：值得减半重试。"""
    # body 只在 _send_attempt 里读过一次（已缓存到 exc.body），这里不能再读
    body = getattr(exc, "body", "") or ""
    limit = config.MAX_OUTPUT_TOKENS if max_output_tokens is None else max_output_tokens
    return (isinstance(exc, urllib.error.HTTPError) and exc.code == 400
            and "max_tokens" in body and limit > 512)


def _retry_with_smaller_output(exc: BaseException, settings: ModelSettings,
                       messages: list[dict], tool_specs: list[dict] | None,
                       log: RunLog | None, *, stream: bool = False,
                       include_usage: bool = False,
                       mirror_global: bool = False) -> urllib.request.Request:
    """把 MAX_OUTPUT_TOKENS 减半（下限 512）并重建请求：宁可少写一点，也别整轮失败。"""
    body = getattr(exc, "body", "") or ""
    old = settings.max_output_tokens
    new = max(512, old // 2)
    settings.max_output_tokens = new
    if mirror_global:
        # 默认（未显式传入 ModelSettings）调用沿用旧行为：全局值也更新，
        # 同一进程里后续调用直接使用降档后的上限。
        config.MAX_OUTPUT_TOKENS = new
    if log:
        log.event("llm_max_tokens_shrunk", old=old, new=new,
                  error=body[:200])
    print(f"[llm] 网关拒绝 max_tokens={old}，自动降到 {new} 重试",
          file=sys.stderr, flush=True)
    base, key, model = settings.endpoint()
    return _build_request(base, key, _build_payload(
        model, messages, tool_specs, stream=stream, include_usage=include_usage,
        temperature=settings.temperature, max_tokens=new))


def _log_retry(log: RunLog | None, attempt: int, exc: BaseException,
                delay: float, retries: int | None = None) -> None:
    if log:
        log.event("llm_retry", attempt=attempt,
                  error=f"{type(exc).__name__}: {str(exc)[:200]}")
    print(
        f"[llm] 第 {attempt}/{config.LLM_RETRIES if retries is None else retries} 次调用失败"
        f"（{type(exc).__name__}: {str(exc)[:120]}），{delay:.0f}s 后重试",
        file=sys.stderr,
        flush=True,
    )


def complete(
    messages: list[dict],
    tool_specs: list[dict] | None = None,
    *,
    log: RunLog | None = None,
    usage_out: dict | None = None,
    finish_out: dict | None = None,
    timeout: float | None = None,
    on_text: Callable[[str], None] | None = None,
    stream: bool | None = None,
    settings: ModelSettings | None = None,
) -> dict:
    """一次 chat/completions 调用，返回 assistant message。

    网关偶发 5xx / 读超时 / 空 choices 时重试（最多 LLM_RETRIES 次，
    退避 LLM_BACKOFF 起翻倍），避免一次抖动就把整个任务变成「提前结束」。
    """
    managed = settings is None
    effective = settings if settings is not None else ModelSettings.from_env()
    base, key, model = effective.endpoint()
    use_stream = (on_text is not None) if stream is None else bool(stream)
    include_usage = use_stream and effective.stream_include_usage
    effective_timeout = effective.request_timeout if timeout is None else timeout
    req = _build_request(base, key, _build_payload(
        model, messages, tool_specs, stream=use_stream, include_usage=include_usage,
        temperature=effective.temperature, max_tokens=effective.max_output_tokens))
    delay = effective.backoff
    last: BaseException | None = None
    attempt = 0
    for attempt in range(1, effective.retries + 1):
        try:
            return _send_attempt(req, attempt=attempt, log=log, usage_out=usage_out,
                            finish_out=finish_out, timeout=effective_timeout,
                            on_text=on_text,
                            max_output_tokens=effective.max_output_tokens)
        except ContextOverflowError:
            raise
        except RETRYABLE_ERRORS as exc:
            last = exc
            raw_body = getattr(exc, "body", "") or ""
            if isinstance(raw_body, bytes):
                body = raw_body.decode("utf-8", "replace").lower()
            else:
                body = str(raw_body).lower()
            if (use_stream and isinstance(exc, urllib.error.HTTPError)
                    and exc.code == 400):
                if include_usage and "stream_options" in body:
                    include_usage = False
                    req = _build_request(base, key, _build_payload(
                        model, messages, tool_specs, stream=True, include_usage=False,
                        temperature=effective.temperature,
                        max_tokens=effective.max_output_tokens))
                    continue
                if ("stream" in body and "stream_options" not in body
                        and "max_tokens" not in body
                        and any(word in body for word in ("not support", "unsupported", "不支持"))):
                    use_stream = False
                    include_usage = False
                    req = _build_request(base, key, _build_payload(
                        model, messages, tool_specs, stream=False,
                        temperature=effective.temperature,
                        max_tokens=effective.max_output_tokens))
                    continue
            if _needs_output_shrink(exc, effective.max_output_tokens):
                req = _retry_with_smaller_output(exc, effective, messages,
                                         tool_specs, log, stream=use_stream,
                                         include_usage=include_usage,
                                         mirror_global=managed)
                continue
            if attempt >= effective.retries or not _is_retryable(exc):
                break
        _log_retry(log, attempt, last, delay, effective.retries)
        time.sleep(delay)
        delay *= 2
    raise RuntimeError(
        f"LLM 调用失败（试了 {attempt} 次）：{type(last).__name__}: {last}"
    ) from last
