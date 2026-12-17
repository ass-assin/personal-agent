"""结构化提问（ask_user）：模型在任务中途向人提问并拿回选择。

和 `escalation.ask_for_approval` 的区别：

* 审批只在沙箱拒绝后发生，回答是 y/N 二元，失败默认拒绝；
* `ask_user` 是通用的澄清工具：一个问题 + 2~6 个选项（可多选），终端里也允许
  直接输入自由文本；非交互环境返回 `unavailable`，由模型自行收口。

输入通道复用调用方注入的 `read_line` 回调（交互模式传 `Chat` 的
`InputReader.read_line`），
避免和 REPL 主提示符抢 stdin。没有注入时，只有真 tty 才允许提问，并用
`select` 加超时，防止终端断开时 agent 永久挂起。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable

from . import user_prompt

ASK_TIMEOUT = 120.0
MAX_ATTEMPTS = 3
MIN_OPTIONS = 2
MAX_OPTIONS = 6
MAX_QUESTION_CHARS = 500
MAX_LABEL_CHARS = 60
MAX_DESCRIPTION_CHARS = 200
MAX_ANSWER_CHARS = 2000


@dataclass(frozen=True)
class AskOption:
    """一个选项：短标签给人选，说明可选。"""

    label: str
    description: str = ""


@dataclass(frozen=True)
class AskRequest:
    """一次结构化提问。"""

    question: str
    options: tuple[AskOption, ...]
    multi_select: bool = False


@dataclass(frozen=True)
class AskResult:
    """一次提问的结果。

    status:
      answered    已回答；`answer` 是选项标签（多选用 ", " 连接）或自由文本
      unavailable  当前环境不能提问（非 tty、非法输入耗尽等）
      timeout     等待用户输入超时
      eof         输入流关闭
    source: selection / multi_selection / text
    """

    status: str
    answer: str = ""
    source: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "answered"


# 结构化提问回调：接收 AskRequest，返回 AskResult（交互模式会注入自己的路由）
AskUserHandler = Callable[[AskRequest], AskResult]


def _ask_timeout() -> float:
    """从 AGENT_ASK_TIMEOUT 读超时（秒），非法值退回默认。"""
    try:
        value = float(os.environ.get("AGENT_ASK_TIMEOUT", ASK_TIMEOUT))
    except ValueError:
        return ASK_TIMEOUT
    return value if value > 0 else ASK_TIMEOUT


def render_ask_request(req: AskRequest) -> str:
    """打印给用户看的问题块。"""
    lines = ["", "=" * 60, f"[提问] {req.question}"]
    for index, option in enumerate(req.options, start=1):
        tail = f" — {option.description}" if option.description else ""
        lines.append(f"  {index}) {option.label}{tail}")
    lines.append("=" * 60)
    return "\n".join(lines)


def _prompt_line(req: AskRequest) -> str:
    if req.multi_select:
        return ("请选择（多选用逗号分隔序号或标签），或输入其他回答：")
    return "请选择序号或标签，或输入其他回答："


def _parse_choice(req: AskRequest, raw: str) -> AskResult | None:
    """把一行输入解析成结果；返回 None 表示输入不合法、需要重问。"""
    text = raw.strip()
    if not text:
        return None
    if len(text) > MAX_ANSWER_CHARS:
        return None
    if req.multi_select:
        tokens = [token.strip() for token in re.split(r"[,，]", text) if token.strip()]
        if len(tokens) > 1:
            selected: list[str] = []
            for token in tokens:
                option = _match_option(req.options, token)
                if option is None:
                    return None
                if option.label not in selected:
                    selected.append(option.label)
            return AskResult("answered", ", ".join(selected), "multi_selection")
        single = tokens[0] if tokens else text
        option = _match_option(req.options, single)
        if option is not None:
            return AskResult("answered", option.label, "multi_selection")
        if single.isdigit():
            return None
        return AskResult("answered", text, "text")
    option = _match_option(req.options, text)
    if option is not None:
        return AskResult("answered", option.label, "selection")
    if text.isdigit():
        return None
    return AskResult("answered", text, "text")


def _match_option(options: tuple[AskOption, ...], token: str) -> AskOption | None:
    cleaned = token.strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        index = int(cleaned)
        if 1 <= index <= len(options):
            return options[index - 1]
        return None
    lowered = cleaned.lower()
    for option in options:
        if option.label.strip().lower() == lowered:
            return option
    return None


class _InputStreamUnavailable(Exception):
    """输入流不可读（select/readline 失败）。"""


def prompt_user(
    req: AskRequest,
    *,
    read_line: Callable[[str], str | None] | None = None,
    timeout: float | None = None,
    stream=None,
) -> AskResult:
    """问用户；返回 AskResult。永不因普通输入错误抛异常。

    Args:
        read_line: 读一行的回调；交互模式注入 `Chat` 的 reader，避免抢 stdin。
        timeout: 仅在使用内置流读取时生效。
        stream: 仅测试/嵌入时覆盖输入流。
    """
    reader = read_line
    if reader is None:
        if not user_prompt.stream_is_tty(stream):
            return AskResult("unavailable", reason="非交互环境")
        wait = _ask_timeout() if timeout is None else timeout

        def reader(_prompt: str) -> str | None:
            text, status = user_prompt.read_line_with_timeout(
                _prompt, timeout=wait, stream=stream)
            if status == "answered":
                return text
            if status == "timeout":
                raise TimeoutError("等待用户回答超时")
            if status == "eof":
                return None
            raise _InputStreamUnavailable()

    print(render_ask_request(req), flush=True)
    for attempt in range(MAX_ATTEMPTS):
        try:
            raw = reader(_prompt_line(req))
        except TimeoutError:
            return AskResult("timeout", reason="等待用户回答超时")
        except EOFError:
            return AskResult("eof", reason="输入流已关闭")
        except _InputStreamUnavailable:
            return AskResult("unavailable", reason="无法读取输入流")
        if raw is None or raw == "":
            return AskResult("eof", reason="输入流已关闭")
        result = _parse_choice(req, str(raw))
        if result is not None:
            return result
        if attempt + 1 < MAX_ATTEMPTS:
            print("输入无效，请重新选择序号/标签，或输入其他回答。", flush=True)
    return AskResult("unavailable", reason="连续输入不合法")
