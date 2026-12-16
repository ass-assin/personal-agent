"""记忆相关的只读输入 + 长期记忆存储。

* `instructions.py`：工作区指令（`AGENTS.md` 链），每轮注入基线；
* `store.py`：长期记忆（`memory/MEMORY.md`），`memory_add` 工具写入、每轮注入。

两者都是「数据」：冲突时以用户本轮要求为准，它们覆盖不了系统提示。
"""
