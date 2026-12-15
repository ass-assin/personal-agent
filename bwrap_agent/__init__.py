"""bwrap-agent：最小但完整的 bubblewrap 沙箱 agent。

子包分工：
    cli.py     命令行接线：一次性 / 交互 / --resume，只解析参数与收退出码
    loop.py    一个 turn 的 step 循环（ReAct）、熔断、步数兜底
    llm.py     一次模型调用（含重试与上下文溢出识别）
    chat.py    交互模式（REPL）：一轮一轮地问，历史靠日志回放
    core/      策略、沙箱执行面、工具与单次升权
    session/   事件日志、压缩、--resume 恢复；commands/ 查看、统计、清理
    ui/        终端配色与统一输出
"""

__version__ = "0.3.0"
