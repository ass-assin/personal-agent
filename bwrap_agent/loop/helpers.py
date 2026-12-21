"""Turn 执行器共用的异常、类型别名和纯工具函数。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from ..core.isolation import escalation
from ..core.runtime.tool_pipeline import ARGUMENT_ERROR_METADATA


Approve = Callable[[escalation.EscalationRequest], bool]


@dataclass(frozen=True)
class _ToolJob:
    """一个已经登记过事件、等着执行的工具调用。"""

    call_id: str
    name: str
    args: dict



# ---------------------------------------------------------------------------
# 小工具：判定与展平
# ---------------------------------------------------------------------------


class TurnStuck(Exception):
    """同一工具 + 同一参数反复调用：内容不会变，继续跑也没有进展。"""

    def __init__(self, tool: str, repeats: int):
        super().__init__(f"{tool} 连续 {repeats} 次")
        self.tool = tool
        self.repeats = repeats


class TurnSameError(Exception):
    """同一类工具错误反复出现：换参数/换工具也绕不过同一个根因。"""

    def __init__(self, tool: str, error: str, times: int):
        super().__init__(f"{tool} 同类错误 {times} 次：{error}")
        self.tool = tool
        self.error = error
        self.times = times


class TurnBrokenArgs(Exception):
    """连续多次参数不合法：坏 JSON 或未通过 schema/签名校验，继续跑也是白烧步数。"""

    def __init__(self, times: int):
        super().__init__(f"连续 {times} 次工具参数不合法")
        self.times = times


class TurnTruncated(Exception):
    """输出被 max_tokens 截断、补问一次仍没有正文：本轮没答完，不能标 completed。"""


class TurnCancelled(KeyboardInterrupt):
    """协作式中断：agent 的 cancel_event 被设置后在下一个边界退出本轮。"""


def _is_denial_reply(text: str) -> bool:
    return text.startswith(("[sandbox: file access denied", "[sandbox: tool not granted",
                            "[sandbox: escalation denied]", "[sandbox: escalation invalid]"))


def _is_failed_reply(text: str) -> bool:
    return _is_denial_reply(text) or text.startswith("错误")


def _is_argument_error_reply(text: str) -> bool:
    """工具参数错误（schema 校验 / 签名不匹配 / 升权参数不合法）。"""
    return text.startswith((
        "错误：参数不合法（工具 ",
        "错误：参数不合法：",
        "错误：参数不匹配：",
    ))


def _is_argument_error_result(text: str) -> bool:
    """优先读 ToolResult 的结构化标记；普通字符串回退到历史前缀判定。

    `run_tool` 返回的是带 `.metadata` 的 `ToolText`；测试替身或旧调用方
    可能返回普通 str，此时保留前缀判定，行为不变。
    """
    metadata = getattr(text, "metadata", None)
    if isinstance(metadata, dict):
        return bool(metadata.get(ARGUMENT_ERROR_METADATA))
    return _is_argument_error_reply(text)


def _error_signature(text: str) -> tuple[str, str] | None:
    """失败结果 → (归一化签名, 展示文本)；成功或普通内容返回 None。

    除 `错误`/拒绝前缀外，也识别 MCP 常见的 `{"error": "..."}` JSON 负载：
    edw 等服务器把业务错误放在 JSON 里且 isError=false，否则失败会被当成成功。
    """
    if not text:
        return None
    payload = ""
    if _is_failed_reply(text):
        payload = text.strip()
    else:
        stripped = text.strip()
        if stripped.startswith("{"):
            try:
                data = json.loads(stripped)
            except (json.JSONDecodeError, TypeError):
                data = None
            if isinstance(data, dict):
                error = data.get("error")
                if isinstance(error, str) and error.strip():
                    payload = error.strip()
    if not payload:
        return None
    first_line = payload.splitlines()[0].strip()
    display = " ".join(first_line.split())[:160]
    signature = display.lower().removeprefix("错误：").removeprefix("错误:")
    return signature[:120], display


# 审计用：从结果文本认出「这是哪一类拒绝 / 升权有没有生效」。
# 只读前缀和固定短语，不改判定逻辑 —— 判定仍在 tools/escalation 里。
_ESCALATION_MARKS = (
    ("[sandbox: escalation granted]", "granted"),
    ("[sandbox: escalation denied]", "denied"),
    ("[sandbox: escalation invalid]", "invalid"),
    ("[sandbox: escalation ignored]", "ignored"),
)


def _denial_kind(text: str) -> str | None:
    """kernel（内核拒绝，可升权）/ fence / permission / escalation。

    内核与 fence 共用同一个 marker 前缀（这样熔断统计不用改），靠
    `KERNEL_DENIAL_FLAG` 区分 —— 不看「只读文件系统」这种会被 locale
    翻译的文本。
    """
    if text.startswith("[sandbox: file access denied"):
        return "kernel" if escalation.KERNEL_DENIAL_FLAG in text[:160] else "fence"
    if text.startswith("[sandbox: escalation denied]") or _escalation_of(text) == "denied":
        return "escalation"
    if text.startswith("[sandbox: tool not granted]"):
        return "permission"
    return None


def _escalation_of(text: str) -> str | None:
    for prefix, kind in _ESCALATION_MARKS:
        if text.startswith(prefix) or prefix in text[:160]:
            return kind
    return None


def _parse_tool_arguments(raw: object) -> dict | None:
    """空串/坏 JSON 都返回 None：调用方据此告诉模型「参数损坏」。

    不假定 provider 一定给字符串：有的把 ``arguments`` 直接给成对象。
    那是合法意图，不是「参数损坏」，先归一成 dict 再走后面的校验。
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return None
    try:
        args = json.loads(raw) if str(raw or "").strip() else {}
    except (json.JSONDecodeError, TypeError):
        return None
    return args if isinstance(args, dict) else None


def _abbreviate_arguments(args: dict) -> str:
    text = json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 100 else text[:97] + "..."


def _subject_of_tool_call(name: str, args: dict) -> str:
    """事件里只留“操作对象”，不留完整参数（完整参数在 assistant 消息里）。"""
    key = "command" if name == "run_shell" else ("name" if name == "skill" else "path")
    value = args.get(key) or ""
    if not isinstance(value, str):
        value = str(value)
    limit = 120 if name == "run_shell" else 200
    return value if len(value) <= limit else value[:limit - 3] + "..."


def _step_outcome_for(exc: BaseException) -> str:
    """异常 → `step/end.outcome`：中断、截断、判定收口、真错误分开记。"""
    if isinstance(exc, (KeyboardInterrupt, TurnCancelled)):
        return "aborted"
    if isinstance(exc, TurnTruncated):
        return "truncated"
    if isinstance(exc, (TurnStuck, TurnSameError)):
        return "completed"      # 不是错误，是一种「该收口了」的判定
    return "error"


def _take_finished_result(future) -> tuple[str, float] | None:
    """池排空后回头取一个已完成 future 的结果；取消/未完成/抛错都返回 None。"""
    if future.cancelled() or not future.done():
        return None
    try:
        return future.result()
    except BaseException:      # noqa: BLE001 —— body 自己抛了，没有结果可交
        return None


def _first_user_text(history: list[dict]) -> str:
    for message in history:
        if message.get("role") == "user":
            return message.get("content") or ""
    return ""
