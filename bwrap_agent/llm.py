"""LLM 客户端：OpenAI 兼容的 /chat/completions，带重试与上下文超限识别。

只做「发一次请求、拿回 assistant message」，不知道工具、不知道沙箱、不写事件流
（除了 llm_response / llm_retry 两条诊断事件）。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

from . import config
from .session.compaction import ContextOverflowError, is_context_overflow
from .session.runlog import RunLog

RETRYABLE_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
    json.JSONDecodeError,
    ValueError,
    RuntimeError,
)


def _api_endpoint() -> tuple[str, str, str]:
    base = (os.environ.get("COMPLETION_BASE_URL") or "").rstrip("/")
    key = os.environ.get("COMPLETION_API_KEY") or ""
    model = os.environ.get("COMPLETION_MODEL") or ""
    if not base or not key or not model:
        raise RuntimeError(
            "缺少 COMPLETION_BASE_URL / COMPLETION_API_KEY / COMPLETION_MODEL，"
            "请在 bwrap-agent/.env 或环境变量里配置。"
        )
    return base, key, model


def _build_payload(model: str, messages: list[dict], tool_specs: list[dict] | None) -> dict:
    payload: dict = {
        "model": model,
        "messages": messages,
        "temperature": config.TEMPERATURE,
        "max_tokens": config.MAX_OUTPUT_TOKENS,
    }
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


def _parse_response(data: dict, *, attempt: int, started: float, log: RunLog | None,
           usage_out: dict | None, finish_out: dict | None = None) -> dict:
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"响应里没有 choices：{str(data)[:200]}")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise RuntimeError(f"choices[0] 缺少 message：{str(choice)[:200]}")
    usage = data.get("usage") or {}
    if usage_out is not None:
        usage_out.clear()
        usage_out.update(usage)
    if finish_out is not None:
        # 调用方要据此区分「答完了」和「被 max_tokens 截断」：
        # 截断时 message 可能没有正文，不能默认当成最终回答。
        finish_out["reason"] = choice.get("finish_reason")
    if log:
        log.event(
            "llm_response",
            attempt=attempt,
            elapsed_s=round(time.monotonic() - started, 3),
            finish_reason=choice.get("finish_reason"),
            usage=data.get("usage"),
        )
    if choice.get("finish_reason") == "length":
        print(
            f"[llm] 响应被 max_tokens={config.MAX_OUTPUT_TOKENS} 截断（finish_reason=length），"
            "工具参数可能因此损坏",
            file=sys.stderr,
            flush=True,
        )
    return message


def _send_attempt(req: urllib.request.Request, *, attempt: int, log: RunLog | None,
             usage_out: dict | None, finish_out: dict | None = None,
             timeout: float | None = None) -> dict:
    """发一次请求。HTTP 上下文超限转成 ContextOverflowError（不重试）。"""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout or config.REQUEST_TIMEOUT) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        body = _error_body(exc)
        # HTTPError 的 body 只能读一次：缓存下来，上层（降 max_tokens）还要用
        exc.body = body   # type: ignore[attr-defined]
        if is_context_overflow(exc.code, body):
            raise ContextOverflowError(
                f"LLM 上下文超限（HTTP {exc.code}）：{body[:300]}"
            ) from exc
        raise
    return _parse_response(data, attempt=attempt, started=started, log=log,
                  usage_out=usage_out, finish_out=finish_out)


def _needs_output_shrink(exc: BaseException) -> bool:
    """网关拒绝大的 max_tokens（常见于只接受 2000 的灰度模型）：值得减半重试。"""
    # body 只在 _send_attempt 里读过一次（已缓存到 exc.body），这里不能再读
    body = getattr(exc, "body", "") or ""
    return (isinstance(exc, urllib.error.HTTPError) and exc.code == 400
            and "max_tokens" in body and config.MAX_OUTPUT_TOKENS > 512)


def _retry_with_smaller_output(exc: BaseException, base: str, key: str, model: str,
                       messages: list[dict], tool_specs: list[dict] | None,
                       log: RunLog | None) -> urllib.request.Request:
    """把 MAX_OUTPUT_TOKENS 减半（下限 512）并重建请求：宁可少写一点，也别整轮失败。"""
    body = getattr(exc, "body", "") or ""
    old = config.MAX_OUTPUT_TOKENS
    config.MAX_OUTPUT_TOKENS = max(512, old // 2)
    if log:
        log.event("llm_max_tokens_shrunk", old=old, new=config.MAX_OUTPUT_TOKENS,
                  error=body[:200])
    print(f"[llm] 网关拒绝 max_tokens={old}，自动降到 {config.MAX_OUTPUT_TOKENS} 重试",
          file=sys.stderr, flush=True)
    return _build_request(base, key, _build_payload(model, messages, tool_specs))


def _log_retry(log: RunLog | None, attempt: int, exc: BaseException,
                delay: float) -> None:
    if log:
        log.event("llm_retry", attempt=attempt,
                  error=f"{type(exc).__name__}: {str(exc)[:200]}")
    print(
        f"[llm] 第 {attempt}/{config.LLM_RETRIES} 次调用失败"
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
) -> dict:
    """一次 chat/completions 调用，返回 assistant message。

    网关偶发 5xx / 读超时 / 空 choices 时重试（最多 LLM_RETRIES 次，
    退避 LLM_BACKOFF 起翻倍），避免一次抖动就把整个任务变成「提前结束」。
    """
    base, key, model = _api_endpoint()
    req = _build_request(base, key, _build_payload(model, messages, tool_specs))
    delay = config.LLM_BACKOFF
    last: BaseException | None = None
    attempt = 0
    for attempt in range(1, config.LLM_RETRIES + 1):
        try:
            return _send_attempt(req, attempt=attempt, log=log, usage_out=usage_out,
                            finish_out=finish_out, timeout=timeout)
        except ContextOverflowError:
            raise
        except RETRYABLE_ERRORS as exc:
            last = exc
            if _needs_output_shrink(exc):
                req = _retry_with_smaller_output(exc, base, key, model, messages,
                                         tool_specs, log)
                continue
            if attempt >= config.LLM_RETRIES or not _is_retryable(exc):
                break
        _log_retry(log, attempt, last, delay)
        time.sleep(delay)
        delay *= 2
    raise RuntimeError(
        f"LLM 调用失败（试了 {attempt} 次）：{type(last).__name__}: {last}"
    ) from last
