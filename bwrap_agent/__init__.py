"""bwrap-agent：最小但完整的 bubblewrap 沙箱 agent。

子包分工：
    app/       命令行与交互式 REPL 入口
    loop/      一个 turn 的 step 循环（ReAct）、熔断、步数兜底
    llm/       模型调用与提示词
    config/    运行配置常量、.env 加载与配置对象
    core/      隔离策略、运行时设施、交互消息、工具
    session/   事件日志、压缩、--resume 恢复
    commands/  查看、统计、清理等子命令
    ui/        终端配色与统一输出
"""

__version__ = "0.3.0"
