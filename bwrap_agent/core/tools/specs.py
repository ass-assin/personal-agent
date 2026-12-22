"""给模型看的工具 schema 清单。"""

from __future__ import annotations

from ..interaction.ask_user import (
    MAX_DESCRIPTION_CHARS, MAX_LABEL_CHARS, MAX_OPTIONS, MAX_QUESTION_CHARS,
    MIN_OPTIONS,
)

_RAW_SPECS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取一个文本文件，返回带行号的内容。offset 从 1 开始，limit 默认 2000 行。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1,
                        "description": "文件路径，相对路径以工作目录为基准",
                    },
                    "offset": {"type": "integer", "minimum": 1, "description": "起始行号（1-based，默认 1）"},
                    "limit": {"type": "integer", "minimum": 1, "description": "最多读取行数（默认 2000）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "按 glob 模式列出文件（语义与 ripgrep 一致：* 不跨目录、** 匹配零或多层、不含 / 的模式只比文件名、支持 {a,b} 与 [abc]，不列符号链接）。返回相对路径、大小和修改时间。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "pattern": {"type": "string", "minLength": 1, "description": "如 *.py、**/*.md"},
                    "path": {"type": "string", "minLength": 1, "description": "搜索起点目录，默认当前工作目录"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "用正则搜索文件内容，返回 文件:行号: 文本。跳过二进制文件与大于 2MB 的文件。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "pattern": {"type": "string", "minLength": 1, "description": "Python 正则表达式"},
                    "path": {"type": "string", "minLength": 1, "description": "搜索起点目录，默认当前工作目录"},
                    "include": {"type": "string", "minLength": 1, "description": "文件名过滤，glob 语义同 glob 工具，如 *.py"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入（覆盖）一个文件，自动创建父目录。上限 1MiB。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {"type": "string", "minLength": 1, "description": "目标路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "把文件里的 old_string 替换成 new_string。除 replace_all 外，old_string 必须在文件中恰好出现一次。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {"type": "string", "minLength": 1, "description": "文件路径"},
                    "old_string": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要替换的原文本（含足够上下文以保证唯一）",
                    },
                    "new_string": {"type": "string", "description": "替换后的文本"},
                    "replace_all": {"type": "boolean", "description": "是否替换全部出现处（默认 false）"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "在 bubblewrap 沙箱里执行一条 bash 命令；只有策略允许的目录可写。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "command": {"type": "string", "minLength": 1, "description": "完整 shell 命令"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "用必应搜索互联网，返回标题、URL 与摘要。传 1-5 条互补的查询；"
                "要正文再用 web_fetch 打开具体 URL。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "查询词，1-5 条（短关键词比长句有效）",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "最多返回几条（默认 8，上限 20）",
                    },
                },
                "required": ["queries"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": (
                "抓取一个网页并转成纯文本。只支持 http/https；默认禁止内网与本机地址；"
                "不支持需要登录或 JS 渲染的页面。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "url": {"type": "string", "minLength": 1, "description": "要抓取的完整 URL"},
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "从正文第几个字符开始（默认 0；被截断时按提示传）",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "本次最多返回多少字符（默认 20000）",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_add",
            "description": (
                "把一条值得跨会话记住的结论追加到长期记忆（memory/MEMORY.md）。"
                "一句话写清「结论 + 原因」；只记长期有效的偏好/决策/坑，不记临时状态。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要记住的内容（一句话，最多 2000 字符）",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "向用户提一个结构化问题并等待回答（问题 + 2-6 个选项，可多选）。"
                "仅在确实需要用户决定时使用：多种合理选择、不可逆操作、缺凭据、"
                "意图或技能名有歧义。能从文件/工具查到的信息不要问。"
                "非交互环境会返回 unavailable，此时请直接在最终回答中说明需要确认的事项。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "question": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_QUESTION_CHARS,
                        "description": "要问用户的清晰问题，一句话",
                    },
                    "options": {
                        "type": "array",
                        "minItems": MIN_OPTIONS,
                        "maxItems": MAX_OPTIONS,
                        "description": "选项列表（2-6 项，label 不能重复）",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "label": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": MAX_LABEL_CHARS,
                                    "description": "选项短标签（唯一）",
                                },
                                "description": {
                                    "type": "string",
                                    "maxLength": MAX_DESCRIPTION_CHARS,
                                    "description": "可选补充说明",
                                },
                            },
                            "required": ["label"],
                        },
                    },
                    "multi_select": {
                        "type": "boolean",
                        "description": "是否允许多选，默认 false",
                    },
                },
                "required": ["question", "options"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skill",
            "description": (
                "Load the full instructions for a skill. Call it before acting on a task "
                "that names or clearly matches a skill in the session skill catalog."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要加载的技能名（目录中的精确名称）",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": (
                "记录/更新本轮的待办清单（整份替换，不是追加）。多步任务在动手前先列一遍，"
                "每完成一项就更新状态：模型自己看得到进度，人也看得出你打算怎么做。"
                "最多 20 项，每项内容不能重复，默认同时只能有一项 in_progress。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "description": "完整的新清单（旧清单被整体替换）",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "content": {"type": "string", "minLength": 1,
                                            "description": "一项要做什么，一句话"},
                                "status": {"type": "string",
                                           "enum": ["pending", "in_progress", "completed"]},
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["items"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_start",
            "description": (
                "在沙箱里后台起一条命令（自成进程组，输出写日志文件），立刻返回 job id。"
                "适合编译、跑测试、长时间脚本这类会超过 run_shell 超时的命令。"
                "任务属于当前会话、跨 turn 继续运行；启动后可用 job_poll(wait_seconds=...) "
                "等待/查看进展，不需要了就 job_kill。完成时会自动通知。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "command": {"type": "string", "minLength": 1,
                                "description": "要执行的 bash 命令（不含超时控制，它一直在后台跑）"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_poll",
            "description": (
                "读取后台任务「上次之后的新输出」并报告状态（运行中/已退出+退出码）。"
                "不给 job_id 时列出全部后台任务。输出按字节增量读，不会重复喂同一段。"
                "可选 wait_seconds（0-60）阻塞等待任务退出（超时则返回当前状态），避免用 sleep 空转。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_id": {"type": "string",
                               "description": "job_start 返回的 id（如 j1）；省略则列出全部"},
                    "wait_seconds": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 60,
                        "description": "最多等待多少秒（仅指定 job_id 时有效；默认 0 立即返回）",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "job_kill",
            "description": ("终止一个后台任务：先 SIGTERM 整个进程组，3 秒不退再 SIGKILL。"
                            "已经退出的任务会原样报告退出码。"),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_id": {"type": "string", "minLength": 1, "description": "要终止的 job id"},
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "spawn_agent",
            "description": (
                "启动一个子 agent 在后台执行独立任务，并立刻返回 agent_id。"
                "子 agent 拥有独立会话和收件箱，默认继承当前配置，也可在本次调用中"
                "指定 preset 或覆盖模型参数、工具白名单与权限模式（配置会随日志持久化，"
                "冷恢复后保留，且权限不能宽于父 agent）；"
                "完成或失败时会自动发消息通知你。适合可并行、职责边界清晰的任务。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "prompt": {
                        "type": "string",
                        "minLength": 1,
                        "description": "交给子 agent 的完整任务说明（它看不到你的上下文）",
                    },
                    "name": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 64,
                        "description": "可选的名字标签，便于在列表和消息中识别（默认 worker）",
                    },
                    "max_steps": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "可选：子 agent 本轮步数预算（0 表示不限制）",
                    },
                    "max_seconds": {
                        "type": "number",
                        "minimum": 0,
                        "description": "可选：子 agent 本轮墙钟预算秒数（0 表示不限制）",
                    },
                    "output_schema": {
                        "type": "object",
                        "description": (
                            "可选：子 agent 最终结果的 JSON Schema，根类型必须是 object。"
                            "配置后子 agent 必须调用 structured_output 提交符合该 schema 的结果。"
                        ),
                    },
                    "preset": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "可选：子 agent preset id（内置 standard 或项目 "
                            ".dsh/presets/*.json）；解析为 prompt、模型参数、"
                            "工具范围与 output_schema，结果随日志持久化"
                        ),
                    },
                    "model": {
                        "type": "string",
                        "minLength": 1,
                        "description": "可选：覆盖子 agent 模型名（继承父 agent）",
                    },
                    "base_url": {
                        "type": "string",
                        "minLength": 1,
                        "description": "可选：覆盖模型服务 base_url（继承父 agent）",
                    },
                    "temperature": {
                        "type": "number",
                        "description": "可选：覆盖采样温度（继承父 agent）",
                    },
                    "max_output_tokens": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "可选：覆盖单次最大输出 tokens（继承父 agent）",
                    },
                    "allowed_tools": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "description": (
                            "可选：子 agent 工具白名单；必须是父 agent 白名单的子集，"
                            "省略则继承父 agent"
                        ),
                    },
                    "permission_mode": {
                        "type": "string",
                        "enum": ["read-only", "workspace-write", "danger-full-access"],
                        "description": "可选：子 agent 权限模式，不能宽于父 agent",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_message",
            "description": (
                "给另一个 agent 发送消息。目标正在运行时，消息会在它下一个 step "
                "开头注入；目标空闲时，会唤醒它开始一个新的 turn。"
                "只能寻址当前协作树内的 agent；target 可填 agent_id，或树内唯一的 name。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "minLength": 1,
                        "description": "同协作树内目标 agent 的 agent_id 或唯一 name",
                    },
                    "message": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要发送的消息内容",
                    },
                },
                "required": ["target", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_agent",
            "description": (
                "等待当前协作树内指定 agent 当前运行结束，并返回最终回答或错误摘要。"
                "默认最多等 60 秒；超时后对方仍在后台运行，可稍后再等。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "minLength": 1,
                        "description": "同协作树内目标 agent 的 agent_id 或唯一 name",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "minimum": 0.1,
                        "maximum": 600,
                        "description": "最多等待多少秒（默认 60）",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_agents",
            "description": (
                "列出当前 agent 所在协作树的节点、状态和运行时容量，并标出当前 agent。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "interrupt_agent",
            "description": (
                "请求协作式中断指定 agent 当前运行的任务；它会在下一个模型/步骤"
                "边界停止，当前 turn 以 aborted 收口。agent 本身仍可再次接收任务。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "minLength": 1,
                        "description": "同协作树内目标 agent 的 agent_id 或唯一 name",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dispose_agent",
            "description": (
                "显式释放当前 agent 的一个后代：停止并关闭它的 session，"
                "释放运行时容量；目标仍在运行时会被停止。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "minLength": 1,
                        "description": "当前 agent 的后代 agent_id 或唯一 name",
                    },
                    "recursive": {
                        "type": "boolean",
                        "default": False,
                        "description": "目标还有子 agent 时必须为 true，先释放其全部后代",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "structured_output",
            "description": (
                "报告最终结构化结果。仅在当前 agent 配置了 output_schema 时可用；"
                "必须且只能调用一次，参数必须严格匹配 output_schema。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": True,
            },
        },
    },
]

_SPECS_BY_NAME: dict[str, dict] = {s["function"]["name"]: s for s in _RAW_SPECS}
