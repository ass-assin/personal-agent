"""单次升权 —— 把「被拒」变成「用户批准后的一次例外」。

DSH 的做法（`dsh-sandbox/src/escalation.ts`）：

    WIDER_MODES: read-only      → [workspace-write, danger-full-access]
                 workspace-write → [danger-full-access]
    sandboxDenialMarker  = "[sandbox: file access denied under <mode> mode]"
    escalationHintMarker = "[sandbox: escalation available — ...]"

模型被拒后，可以带 `sandbox_permissions` + `justification` 重试同一次调用；
宿主弹窗由**人**决定。我们的版本把弹窗换成 `input()`，其余语义照抄：

1. 只能往更宽的方向升（WIDER_MODES），降权不需要批准；
2. 升权只对**本次调用**有效，用完即弃 —— 不写回 Policy；
3. 默认拒绝：非交互环境、EOF、非 y 都是拒（fail-closed）；
4. justification 必填且要够长，防止模型写 "please" 就骗到批准。
"""

from __future__ import annotations

import os
import select
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

# 从某个模式可以升到哪些更宽的模式（顺序即提示顺序）
WIDER_MODES: dict[str, tuple[str, ...]] = {
    "read-only": ("workspace-write", "danger-full-access"),
    "workspace-write": ("danger-full-access",),
    "danger-full-access": (),
}

DENIAL_MARKER = "[sandbox: file access denied under {mode} mode]"
# 内核拒绝的机器可读标记：locale 会把「只读文件系统」翻成英文，
# 靠这句话区分「内核拦的」和「fence 拦的」，不依赖自然语言。
KERNEL_DENIAL_FLAG = "[kernel-denial]"

HINT_MARKER = "[sandbox: escalation available]"

MIN_JUSTIFICATION = 10

# `run_shell` 升到 danger-full-access 等于「无沙箱执行任意命令」，比写一个文件
# 高一档风险，所以默认只允许升到 workspace-write；要用必须显式打开这个开关。
SHELL_TOOL = "run_shell"
DANGER_MODE = "danger-full-access"
SHELL_DANGER_ENV = "AGENT_ALLOW_SHELL_DANGER"

# 提问最多等多久（秒）；超时不回答按拒绝处理，避免 agent 永久挂起
APPROVE_TIMEOUT = 120.0


@dataclass(frozen=True)
class EscalationRequest:
    """一次升权请求（打印给用户看的就是这些字段）。"""

    tool: str
    subject: str  # 例如 "write /home/u/tmp/x.txt"
    from_mode: str
    to_mode: str
    justification: str


def wider_modes_for(mode: str) -> tuple[str, ...]:
    """当前模式允许升到哪些模式。"""
    return WIDER_MODES.get(mode, ())


def shell_danger_allowed() -> bool:
    """是否允许把 shell 升到 danger-full-access（默认不允许）。"""
    return os.environ.get(SHELL_DANGER_ENV, "").strip().lower() in {"1", "yes", "true", "allow"}


def shell_needs_extra_confirm(tool: str, to_mode: str) -> bool:
    """这次请求是不是「shell 脱离沙箱」——需要额外确认的那一类。"""
    return tool == SHELL_TOOL and to_mode == DANGER_MODE


def resolve_target_mode(mode: str, requested: object, justification: object) -> str:
    """校验模型给出的升权参数，返回规范化后的目标模式。

    Raises:
        ValueError: 参数非法（目标不比当前宽、理由太短等）。
    """
    if not isinstance(requested, str) or not requested:
        raise ValueError("sandbox_permissions 必须是字符串模式名")
    if requested not in wider_modes_for(mode):
        allowed = "、".join(wider_modes_for(mode)) or "（无，已经是最宽模式）"
        raise ValueError(
            f"不能从 {mode} 升到 {requested}；允许的目标：{allowed}"
        )
    if not isinstance(justification, str) or len(justification.strip()) < MIN_JUSTIFICATION:
        raise ValueError(
            f"justification 至少 {MIN_JUSTIFICATION} 个字符，说明为什么必须放宽以及影响范围"
        )
    return requested


def render_approval_request(req: EscalationRequest) -> str:
    """打印给用户的确认块。"""
    body = (
        "\n" + "=" * 60 + "\n"
        "⚠  沙箱升权请求（只对本次调用有效）\n"
        f"   工具    : {req.tool}\n"
        f"   对象    : {req.subject}\n"
        f"   模式    : {req.from_mode} → {req.to_mode}\n"
        f"   理由    : {req.justification}\n"
    )
    if shell_needs_extra_confirm(req.tool, req.to_mode):
        body += (
            "   !! 注意  : 这是 bash 命令，批准后将在沙箱外执行：\n"
            "              可读写整台机器，没有内核隔离。\n"
        )
    return body + "=" * 60


def _approval_timeout() -> float:
    """从 AGENT_APPROVAL_TIMEOUT 读超时（秒），非法值退回默认。"""
    try:
        value = float(os.environ.get("AGENT_APPROVAL_TIMEOUT", APPROVE_TIMEOUT))
    except ValueError:
        return APPROVE_TIMEOUT
    return value if value > 0 else APPROVE_TIMEOUT


def _read_answer_line(
    prompt: str,
    *,
    timeout: float | None = None,
    stream=None,
) -> str | None:
    """打印 prompt 并等一行输入；超时返回 None，EOF 返回空串。

    用 select 做超时，避免终端断开/用户离开时 agent 永久挂在 read(2) 上。
    注意终端是规范模式：必须先按 Enter，readline 才拿得到这一行。
    """
    stream = sys.stdin if stream is None else stream
    wait = _approval_timeout() if timeout is None else timeout
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        ready, _, _ = select.select([stream], [], [], wait)
    except (OSError, ValueError):
        return None
    if not ready:
        return None
    return stream.readline()


def _env_verdict(req: EscalationRequest) -> bool | None:
    """AGENT_APPROVAL=allow/deny 时直接给结论；没设则返回 None（要走提问）。"""
    override = os.environ.get("AGENT_APPROVAL", "").strip().lower()
    if override not in {"allow", "deny"}:
        return None
    print(render_approval_request(req))
    verdict = "批准" if override == "allow" else "拒绝"
    print(f"AGENT_APPROVAL={override} → {verdict}", flush=True)
    return override == "allow"


def _interpret_answer(answer: str | None) -> bool:
    """把用户输入翻成批准/拒绝；None = 超时，空串 = EOF。"""
    if answer is None:
        print(f"\n({_approval_timeout():.0f}s 内没有收到输入 → 拒绝；"
              "如需放行可重试或用 AGENT_APPROVAL=allow)", flush=True)
        return False
    answer = answer.strip().lower()
    if not answer:
        print("(输入流已关闭或空输入 → 拒绝)", flush=True)
        return False
    if answer in {"y", "yes"}:
        print("✔ 本次调用已批准（仅一次）", flush=True)
        return True
    print(f"✘ 输入 {answer!r} 不是 y/yes → 拒绝", flush=True)
    return False


def ask_for_approval(
    req: EscalationRequest,
    *,
    ask: Callable[[str], str | None] | None = None,
) -> bool:
    """问人。默认拒绝（fail-closed）。

    非交互环境（CI、管道、agent 自动跑）直接用环境变量决定：

        AGENT_APPROVAL=allow  全部批准（仅用于演示/测试）
        AGENT_APPROVAL=deny   全部拒绝（默认）
        AGENT_APPROVAL_TIMEOUT=120  等多久没输入就拒绝

    Args:
        ask: 读一行的函数（交互模式注入 `Chat` 的输入流，避免和提示符抢
            stdin）。None 时用自带的 `_read_answer_line`，并做 tty 检查。
    """
    verdict = _env_verdict(req)
    if verdict is not None:
        return verdict
    if ask is None and not sys.stdin.isatty():
        print(render_approval_request(req))
        print("非交互环境，无法询问 → 拒绝（fail-closed）", flush=True)
        return False

    print(render_approval_request(req))
    sys.stdout.flush()
    reader = ask or _read_answer_line
    try:
        answer = reader("批准这次调用? 输入 y 后按 Enter [y/N] ")
    except KeyboardInterrupt:
        print("\n(用户中断 → 拒绝)", flush=True)
        return False
    except EOFError:
        print("\n(输入流已关闭 → 拒绝)", flush=True)
        return False
    return _interpret_answer(answer)


def render_denial(denial, mode: str) -> str:
    """拒绝文案：固定标记 + 原因 + 唯一下一步（模型据此决定是否升权）。"""
    body = (
        f"{DENIAL_MARKER.format(mode=mode)}\n"
        f"{denial.detail}\n"
    )
    if wider_modes_for(mode):
        body += (
            f"\n{HINT_MARKER} 若确实需要，带 sandbox_permissions="
            f"{wider_modes_for(mode)[0]} 与 justification 重试同一次调用，由人批准。"
        )
    else:
        body += "\n当前已是最宽模式，此路径不可达。"
    return body


def render_kernel_denial(command: str, output: str, mode: str) -> str:
    """bash 被内核拒绝时的文案：标记必须在第一行。

    位置有讲究：`loop._is_denial_reply()` 只看文本**开头**，标记放前面才能被
    连拒熔断统计到；同时命令输出里可能自己也带这句话，前缀匹配也不会误伤。
    """
    body = (
        f"{DENIAL_MARKER.format(mode=mode)} {KERNEL_DENIAL_FLAG}\n"
        "沙箱拒绝了这条命令的写操作：内核返回只读文件系统（目标不在可写根内）。\n"
        f"$ {command}\n\n"
        f"{output or '(无输出)'}\n"
    )
    if wider_modes_for(mode):
        body += (
            f"\n{HINT_MARKER} 若这条命令确实需要写沙箱外的位置，带 sandbox_permissions="
            f"{wider_modes_for(mode)[0]} 与 justification 重试同一条命令（只重试一次），由人批准。"
        )
    else:
        body += "\n当前已是最宽模式，这条路径确实不可达。"
    return body


def render_escalation_ignored(tool: str, mode: str, *, stray_justification: bool = False) -> str:
    """带了升权字段、但这次调用根本没被拒 —— 明确告诉模型「没生效」。

    不静默放行：否则模型会以为已经升过权，后续在同样的墙前反复撞。
    """
    if stray_justification:
        return (
            f"[sandbox: escalation ignored] 只给了 justification、没有 sandbox_permissions，"
            f"{tool} 已按原模式（{mode}）执行。升权必须两个字段一起给。"
        )
    return (
        f"[sandbox: escalation ignored] {tool} 本次没有被拒（仍在 {mode} 模式内），"
        f"无需升权；已按原模式执行。sandbox_permissions 只在被拒后、重试同一次调用时才有意义。"
    )


def render_danger_blocked(tool: str, to_mode: str) -> str:
    """shell 想升到最宽模式，而开关没打开。"""
    return (
        f"[sandbox: escalation denied] 不允许把 {tool} 升到 {to_mode}："
        f"那等于在沙箱外执行任意命令。默认只允许升到 workspace-write"
        f"（可写 work/）。确实需要时由用户设置 {SHELL_DANGER_ENV}=1 再重试。"
    )


if __name__ == "__main__":
    # 离线自检：不碰 LLM，验证升权规则
    for m in ("read-only", "workspace-write", "danger-full-access"):
        print(f"{m} -> {wider_modes_for(m)}")
    req = EscalationRequest(
        "write_file", "write /tmp/demo.txt", "read-only", "workspace-write",
        "演示时需要在只读模式下写一个临时结果文件",
    )
    print(resolve_target_mode("read-only", "workspace-write", req.justification))
    print(ask_for_approval(req))
