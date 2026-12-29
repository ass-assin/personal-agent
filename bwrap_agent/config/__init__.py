"""集中配置：默认常量与 `.env` 加载。

只放「运行参数」，不放行为：想改循环去 loop/，想改提示词去 llm/prompts.py。
测试里可以直接改本模块的属性（例如把 LLM_BACKOFF 调成 0）。
"""

from __future__ import annotations

import os
from pathlib import Path

from ..core.isolation.policy import DEFAULT_MEMORY_DIR, DEFAULT_WORKDIR, PROJECT_ROOT, SOURCE_ROOT


def _read_env_int(name: str, default: int) -> int:
    """读正整数环境变量；缺省、非法、<=0 都退回默认值。"""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


TEMPERATURE = 0.0
REQUEST_TIMEOUT = 120
MAX_STEPS = 100           # 步数预算：0 表示不限制（见 loop.TurnRunner）
# 墙钟预算（秒）：默认 30 分钟；0 表示不限制。步数管「做几步」，它管「最多多久」
# （core/runtime/budget.py）。默认非零，避免长安装/轮询把一步任务拖成无限等待。
MAX_SECONDS = _read_env_int("AGENT_MAX_SECONDS", 1800)
MAX_DENIALS = 3
# 单次响应的输出上限。reasoning 模型的 reasoning_content 也计入
# completion_tokens：2000 时模型「想完就没钱写正文」，最终回答会是空串。
# 800 时 write_file 的长 content 会被截断成空参数。用 AGENT_MAX_TOKENS 覆盖。
MAX_OUTPUT_TOKENS = _read_env_int("AGENT_MAX_TOKENS", 16384)
STEP_WARN_RATIO = 0.8     # 预算用到 80% 时提醒模型尽快收口
REPEAT_WARN = 3           # 同工具同参数连续成功 N 次 → 提醒换做法
REPEAT_STOP = 5           # 连续成功仍重复 N 次 → 判定原地打转，结束本轮
RETRY_WARN = 5            # 同参数重复、但上次失败 → 这是重试，阈值放宽
RETRY_STOP = 8            # 失败后仍重试 N 次 → 判定卡死
SAME_ERROR_WARN = 3       # 同类错误（不同参数/工具）累计 N 次 → 提醒换思路
SAME_ERROR_STOP = 5       # 同类错误累计 N 次 → 判定根因阻塞，停止本轮
INVALID_WARN = 3          # 连续 N 次工具参数不合法（坏 JSON / schema / 签名）→ 提醒
INVALID_STOP = 5          # 连续 N 次仍是坏参数 → 结束本轮
MAX_PARALLEL_CALLS = 4    # 一步内最多同时跑几个只读工具
# 流式响应是否请求服务端在最后一个分片附带 usage（便于上下文预算校准）。
# 个别 OpenAI 兼容网关不接受 stream_options，llm/__init__.py 会在 400 时自动回退。
STREAM_INCLUDE_USAGE = True
# 待办清单是否允许多项同时 in_progress。默认只允许一项（进度没有歧义）；
# 后台任务/子任务并行时可以用 AGENT_TODO_PARALLEL=1 放开
TODO_ALLOW_PARALLEL = os.environ.get("AGENT_TODO_PARALLEL", "").lower() in ("1", "true", "yes")
# 工作区指令（AGENTS.md 链）的注入预算；超了先丢最宽泛的文件，再截断最具体的
INSTRUCTIONS_MAX_BYTES = _read_env_int("AGENT_INSTRUCTIONS_MAX_BYTES", 8192)
MEMORY_BUDGET_BYTES = _read_env_int("AGENT_MEMORY_BUDGET_BYTES", 4096)
# 工具结果超过这个长度就落盘（core/runtime/spill.py），返回「头 + 指针 + 尾」
SPILL_INLINE_CHARS = _read_env_int("AGENT_SPILL_INLINE_CHARS", 6000)
# 后台任务记录/运行中进程的 TTL（秒）：到点自动终止并清理，避免长期占用资源。
JOB_TTL_SECONDS = _read_env_int("AGENT_JOB_TTL_SECONDS", 3600)

# 运行态目录：随 PROJECT_ROOT 走，可用 AGENT_LOG_DIR 等环境变量覆盖
WORK_DIR = DEFAULT_WORKDIR
MEMORY_DIR = DEFAULT_MEMORY_DIR
LOG_DIR = Path(os.environ.get("AGENT_LOG_DIR", "").strip()).expanduser() \
    if os.environ.get("AGENT_LOG_DIR", "").strip() else PROJECT_ROOT / "logs"
if not LOG_DIR.is_absolute():
    LOG_DIR = LOG_DIR.absolute()

# 网关偶发 5xx/超时/空响应：重试而不是让整个任务悄悄中止
LLM_RETRIES = 3
LLM_BACKOFF = 2.0

def read_env_str(name: str, default: str = "") -> str:
    """读字符串环境变量；空串按未设置处理。"""
    return os.environ.get(name) or default


def load_env() -> None:
    """按优先级加载 .env：先本目录，再 ../agent/.env（工作区里已有的那份）。"""
    for path in (PROJECT_ROOT / ".env", PROJECT_ROOT.parent / "agent" / ".env"):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
