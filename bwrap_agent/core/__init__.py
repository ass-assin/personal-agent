"""沙箱与工具核心：policy 是唯一真相源，sandbox/tools 从它派生。

子包：
    isolation/   隔离与策略（policy / sandbox / escalation）
    runtime/     运行设施（jobs / budget / atomic / spill / ...）
    interaction/ 交互消息与用户提问（inbox / ask_user / user_prompt）
    tools/       工具定义、注册、校验与执行流水线
"""
