"""shell 执行工具。"""

from __future__ import annotations

from .. import escalation, sandbox, spill
from ..policy import Policy

def run_shell(policy: Policy, command: str) -> str:
    """跑一条 bash 命令。内核拒绝写时，把「只读文件系统」翻译成可升权的拒绝。

    这是唯一一处「执行完才知道被拒」的地方：fence 在进程内，能在动手前判定；
    而 shell 的写由内核拦，我们只能看结果。所以拒绝发生在这次调用里，升权
    发生在模型带着 sandbox_permissions 重试**同一条命令**时。
    """
    # 剩余墙钟不多时，单条命令的超时也要跟着缩：否则一次 20s 的 shell 能把
    # 预算冲出去；缩到 1s 以下没意义（连启动都来不及），所以有下限。
    left = policy.time_left()
    timeout = None if left is None else max(1.0, min(left, sandbox.DEFAULT_TIMEOUT))
    result = sandbox.run_command(command, policy=policy, timeout=timeout)
    if result.denial == "kernel":
        return escalation.render_kernel_denial(result.command, result.output, policy.mode)
    return spill.render(result.as_text(full=True), kind="shell", note=command[:60])
