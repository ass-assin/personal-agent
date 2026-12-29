"""上下文预算与折叠（compaction）：消息太长时把较早的 step 折成一段摘要。

三个入口：

- ``Budget``：粗估 messages + tools 的 token 数，并用真实 usage 校准；
- ``plan_compaction()``：挑一个安全边界（某个 step 的 assistant 开头，tool_calls /
  tool_result 整对保留）和要折叠的前缀；
- ``build_summary_request()`` / ``summarize_prefix()`` / ``summary_as_message()``：
  复用会话前缀请模型写摘要，再把结果包成一条摘要消息。

纯函数 + 可注入的 chat 回调，不 import agent；落盘事件与重放规则在
``session/session.py``（render 遇到 compaction 时做同样的折叠）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Callable

from ..task_modes import is_fix_mode, is_investigate_mode

# 预算默认值（用户定稿：W=200k，触发 70%，每 turn 最多 2 次）
DEFAULT_WINDOW = 200_000
TRIGGER_RATIO = 0.70
TARGET_RATIO = 0.45
KEEP_STEPS = 3            # 最少保留的 step 数：尾部配额的兜底下限
RETAIN_RATIO = 0.16       # 尾部保留量 = (窗口 - 输出预留) × 16%，对齐 DSH
MIN_RECLAIM_RATIO = 0.08
MAX_PER_TURN = 2
COOLDOWN_STEPS = 2
MAX_FORCED_PER_TURN = 1   # 溢出强折每轮上限（对应 DSH 的 maxOverflowRetries=1）

# 字符预筛水位：跟着 window 走，而不是一个与窗口无关的常数。
# 要保证「chars < gate 时不可能到 high」：gate × r_max ≤ high，r_max 是每字符
# token 数的上限（实测无标点无换行的长 CJK 为 1.3，中文带标点只有 0.35，
# 英文字符串 0.2 上下）。0.70 / 1.3 ≈ 0.54，取整成 0.5：既不漏掉该折的时机，
# 又能在真实内容上挡掉大部分 tiktoken 调用。
GATE_RATIO = 0.5

# 规划阶段的摘要 token 预留（仅用于 plan 的 reclaim 估算），不是实际输出上限；
# 摘要真实上限由 ModelSettings.max_output_tokens 决定，提交前还会按实际净收益复判。
SUMMARY_MAX_TOKENS = 800
# 单条消息进摘要请求的上限：只在单条真的超长（页面级文本）时保头保尾；
# 正常消息原样送进去——截断是有损的，越少越好。
SUMMARY_MSG_CHARS = 12_000

# 生成回答的预留（不用于估算，留出来给目标水位做参考）
RESERVE_OUT = 4096

_ENC = None

CONTEXT_OVERFLOW_HINTS = (
    "context length", "maximum context", "context window", "context_length",
    "too many tokens", "token limit", "input is too long", "prompt is too long",
    "exceeds the maximum", "超过最大长度", "上下文长度",
)


class ContextOverflowError(RuntimeError):
    """网关明确回「上下文超限」；agent 收到后强制压缩一次再重试。"""


def is_context_overflow(status: int, body: str) -> bool:
    if status not in (400, 413):
        return False
    low = (body or "").lower()
    return any(h in low for h in CONTEXT_OVERFLOW_HINTS)


def _encoder():
    global _ENC
    if _ENC is None:
        try:
            import tiktoken
            _ENC = tiktoken.get_encoding("cl100k_base")
        except Exception:            # tiktoken 不可用时退化成字符估算
            _ENC = False
    return _ENC or None


def estimate_text(text: str) -> int:
    """一段文本的 token 粗估。中文约 0.6/字、英文约 1/4 字符（tiktoken 为准）。

    实测 tiktoken(cl100k) 的偏差：640 汉字 → 实际 410 tokens（tiktoken 680，系数 0.60）；1820 英文字符 → 371（×1.09）；2040 代码字符 → 590（×1.09）。所以不能只用 chars/4，中文会被低估一半以上。"""
    if not text:
        return 0
    enc = _encoder()
    if enc is not None:
        return len(enc.encode(text))
    # tiktoken 不可用时的退化估算：按注释的实测比例（中文约 0.6/字，英文约 1/4 字符）
    cjk = sum(1 for ch in text if ord(ch) >= 0x2E80)
    other = len(text) - cjk
    return max(1, int(cjk * 0.6 + other / 4 + 0.5))


def _env_gate() -> int | None:
    """``AGENT_COMPACTION_CHAR_GATE`` 是对推导值的显式覆盖；未设置或非法时为 None。"""
    raw = os.environ.get("AGENT_COMPACTION_CHAR_GATE")
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


class EphemeralMessage(dict):
    """只存在于本轮 live messages、不会被 session.render 重放的消息。

    比如 system 提示、时间提示、每轮重新注入的基线、todo 清单、实时刷新提示。
    它们不写进对话历史事件，因此压缩事件里的下标必须按「render 视图」（表面）
    计算，而不是按 live messages 的下标。
    """

    ephemeral = True


def ephemeral_message(message: dict) -> dict:
    """把一条消息标记为 live-only（不进入 render 表面）。"""
    return EphemeralMessage(message)


def ephemeral_user(content: str) -> dict:
    return EphemeralMessage({"role": "user", "content": content})


def is_ephemeral(message: dict) -> bool:
    return isinstance(message, EphemeralMessage) or bool(
        getattr(message, "ephemeral", False))


def _is_surface_message(message: dict) -> bool:
    return message.get("role") != "system" and not is_ephemeral(message)


def surface_index(messages: list[dict], live_index: int) -> int:
    """live messages 下标 → render 视图（非 system、非 ephemeral）下标。"""
    if live_index < 0:
        raise ValueError(f"surface_index: live_index 不能为负数：{live_index}")
    if live_index > len(messages):
        raise ValueError(
            f"surface_index: live_index 越界：{live_index} > {len(messages)}")
    return sum(1 for m in messages[:live_index] if _is_surface_message(m))


def surface_count(messages: list[dict]) -> int:
    return sum(1 for m in messages if _is_surface_message(m))


def _tool_pair_delta(message: dict) -> int:
    role = message.get("role")
    if role == "assistant":
        return len(message.get("tool_calls") or [])
    if role == "tool":
        return -1
    return 0


def tool_pairing_balance(messages: list[dict]) -> int:
    """扫描表面消息：assistant tool_call +1，tool result -1；不允许负余额。"""
    balance = 0
    for i, message in enumerate(messages):
        balance += _tool_pair_delta(message)
        if balance < 0:
            raise ValueError(
                f"tool-pairing balance: tool/result at surface seq {i} "
                "has no matching tool-call (corrupt surface)")
    return balance


def require_tool_pairing_at(messages: list[dict], cut: int, *,
                            label: str = "compaction") -> None:
    """要求前缀 messages[:cut] 结束处 tool_calls/tool_result 完全配对。"""
    if cut < 0 or cut > len(messages):
        raise ValueError(
            f"{label} cut at {cut} is out of range (surface length {len(messages)})")
    balance = tool_pairing_balance(messages[:cut])
    if balance != 0:
        raise ValueError(
            f"{label} cut at {cut} is not tool-pairing balanced "
            f"(balance={balance})")


@dataclass(frozen=True)
class CompactionSettings:
    """压缩预算配置；每次 ``make_budget()`` 生成独立、带校准状态的 Budget。"""

    window: int = DEFAULT_WINDOW
    trigger_ratio: float = TRIGGER_RATIO
    target_ratio: float = TARGET_RATIO
    reserve: int = RESERVE_OUT
    gate: int | None = None

    @classmethod
    def from_env(cls) -> "CompactionSettings":
        try:
            window = int(os.environ.get("AGENT_CONTEXT_WINDOW") or DEFAULT_WINDOW)
        except ValueError:
            window = DEFAULT_WINDOW
        return cls(window=window, gate=_env_gate())

    def make_budget(self) -> "Budget":
        return Budget(
            self.window,
            trigger_ratio=self.trigger_ratio,
            target_ratio=self.target_ratio,
            reserve=self.reserve,
            gate=self.gate,
        )


class Budget:
    """token 预算、usage 锚点与校准因子。

    估算从准到粗三层：

    - ``anchor_tokens`` / ``anchor_raw``：最近一次真实调用的
      ``usage.prompt_tokens`` 与当时 ``raw()`` 的组合。锚点仍是当前上下文前缀时，
      ``estimate()`` 以它为基准**只估锚点之后新增的部分**——误差不随上下文增长
      累积，精度来自真实 usage 而不是猜；
    - ``factor``：0.7/0.3 指数平滑的兜底系数，用于「还没有锚点」（进程第一步）和
      「锚点已失效」（折叠重排过消息）；``--resume`` 时可由 ``restore()`` 从日志取回；
    - ``chars()``：字符量，只做预筛，永远不当作 token 用。
    """

    def __init__(
        self,
        window: int = DEFAULT_WINDOW,
        *,
        trigger_ratio: float = TRIGGER_RATIO,
        target_ratio: float = TARGET_RATIO,
        reserve: int = RESERVE_OUT,
        factor: float = 1.0,
        gate: int | None = None,
    ):
        self.window = int(window)
        self.trigger_ratio = trigger_ratio
        self.target_ratio = target_ratio
        self.reserve = reserve
        self.factor = factor
        self.gate = gate           # None = 按 GATE_RATIO 从 window 推导
        self.observed = 0          # 最近一次真实 prompt_tokens
        self.last_raw = 0
        self.anchor_tokens = 0     # 锚点：真实 prompt_tokens
        self.anchor_raw = 0        # 锚点：当时的 raw()

    @classmethod
    def from_env(cls) -> "Budget":
        return CompactionSettings.from_env().make_budget()

    @property
    def high(self) -> int:
        return int(self.window * self.trigger_ratio)

    @property
    def low(self) -> int:
        return int(self.window * self.target_ratio)

    @property
    def min_reclaim(self) -> int:
        return int(self.window * MIN_RECLAIM_RATIO)

    @property
    def retain_tokens(self) -> int:
        """折叠后要**保留在上下文尾部**的 token 量（DSH 的 retainTokens）。

        比「固定保留 3 个 step」稳：一个 step 可能是一条 5 万 token 的长工具结果，
        也可能只有几百 token。小窗口（测试里常见）会算出负数，兜到 1。
        """
        return max(1, int((self.window - self.reserve) * RETAIN_RATIO))

    @property
    def gate_chars(self) -> int:
        """字符预筛水位：低于它连 tiktoken 都不用跑（与 ``high`` 同源推导）。"""
        if self.gate is not None:
            return self.gate
        return int(self.window * GATE_RATIO)

    @property
    def has_anchor(self) -> bool:
        """当前是否持有可用的 usage 锚点。"""
        return self.anchor_tokens > 0 and self.anchor_raw > 0

    def estimate_raw(self, messages: list[dict], tool_specs: list[dict] | None = None) -> int:
        """messages + tools 的 token 粗估（每条约 4 token 结构开销）。"""
        total = 0
        for m in messages:
            total += 4
            total += estimate_text(str(m.get("content") or ""))
            calls = m.get("tool_calls") or []
            if calls:
                total += estimate_text(json.dumps(calls, ensure_ascii=False))
        if tool_specs:
            total += estimate_text(json.dumps(tool_specs, ensure_ascii=False))
        self.last_raw = total
        return total

    def estimate_context(self, messages: list[dict], tool_specs: list[dict] | None = None) -> int:
        """当前上下文的 token 估算：有锚点就「锚点 + 增量」，否则「raw × factor」。"""
        raw = self.estimate_raw(messages, tool_specs)
        if self.has_anchor and raw >= self.anchor_raw:
            return max(1, self.anchor_tokens + (raw - self.anchor_raw))
        return self._plain(raw)

    def estimate_subrange(self, messages: list[dict],
                       tool_specs: list[dict] | None = None) -> int:
        """不借助锚点的估算：给「子区间」定价时用（锚点的前缀假设对它不成立）。"""
        return self._plain(self.estimate_raw(messages, tool_specs))

    def _plain(self, raw: int) -> int:
        return max(1, int(raw * self.factor))

    def count_chars(self, messages: list[dict], tool_specs: list[dict] | None = None) -> int:
        """字符量（便宜的预筛：低于 ``gate_chars`` 时不必跑 tiktoken 精确估算）。"""
        total = sum(len(str(m.get("content") or "")) for m in messages)
        total += sum(len(json.dumps(m.get("tool_calls"), ensure_ascii=False))
                     for m in messages if m.get("tool_calls"))
        if tool_specs:
            total += len(json.dumps(tool_specs, ensure_ascii=False))
        return total

    def observe_usage(self, actual: int, messages: list[dict],
                tool_specs: list[dict] | None = None) -> bool:
        """用真实 usage.prompt_tokens 校准：记锚点，并更新兜底因子。

        ``messages`` 必须是**实际发出去的那份**（锚点的增量基准）。返回是否真的
        校准了——实际值或估算值为 0 时不算，调用方也不必落事件。
        """
        if actual <= 0:
            return False
        raw = self.estimate_raw(messages, tool_specs)
        if raw <= 0:
            return False
        ratio = actual / raw
        ratio = min(2.5, max(0.4, ratio))
        self.factor = 0.7 * self.factor + 0.3 * ratio
        self.observed = actual
        self.anchor_tokens = actual
        self.anchor_raw = raw
        return True

    def clear_anchor(self) -> None:
        """折叠重排了消息，锚点的「前缀」前提不再成立，必须作废。"""
        self.anchor_tokens = 0
        self.anchor_raw = 0

    def restore_anchor(self, events: list[dict]) -> bool:
        """从事件日志恢复锚点（``--resume``）：取最后一条 ``budget/observed``。

        旧日志没有这个事件时返回 False，行为与改造前一致（factor 从 1.0 起）。
        """
        for event in reversed(events):
            if event.get("kind") != "budget/observed":
                continue
            tokens = event.get("tokens")
            raw = event.get("est_raw")
            if not isinstance(tokens, int) or not isinstance(raw, int):
                continue
            if tokens <= 0 or raw <= 0:
                continue
            self.anchor_tokens, self.anchor_raw = tokens, raw
            self.observed = tokens
            factor = event.get("factor")
            if isinstance(factor, (int, float)) and 0.4 <= float(factor) <= 2.5:
                self.factor = float(factor)
            return True
        return False


BASELINE_MARKERS = ("Instructions from:", "memory/MEMORY.md")


def head_baselines(messages: list[dict]) -> int:
    """system 之后、任务之前有几条基线消息（工作区指令 / 长期记忆）。

    基线是每轮重新注入的「固定开头」，不是对话历史：折叠不能碰它们，否则一轮长任务
    的中后段就丢掉约定和笔记。判定只认渲染标记，不 import 记忆模块。
    """
    count = 0
    for msg in messages[1:]:
        content = msg.get("content")
        if not isinstance(content, str) or not content.lstrip().startswith("<system-reminder>"):
            break
        if not any(marker in content for marker in BASELINE_MARKERS):
            break
        count += 1
    return count


def _step_starts(messages: list[dict], *, floor: int = 2) -> list[int]:
    """每个 step 的第一条消息下标（带 tool_calls 的 assistant）。

    折叠边界只能落在这里：前缀以 assistant 结尾，tool_calls 与 tool/result 不会拆对。
    `floor` 之前（system、基线、任务）一律不动。
    """
    return [i for i, m in enumerate(messages)
            if i >= floor and m.get("role") == "assistant" and m.get("tool_calls")]


def _tail_tokens(messages: list[dict], budget: Budget) -> list[int]:
    """tail[i] = messages[i:] 的 token 估算。

    用 ``estimate_subrange``（不带锚点）：锚点的「整段前缀」假设对任意后缀不成立。
    """
    tail = [0] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        tail[i] = tail[i + 1] + budget.estimate_subrange([messages[i]])
    return tail


def _choose_fold_to(messages: list[dict], budget: Budget, starts: list[int],
                    keep_steps: int, retain_tokens: int) -> int:
    """在 step 边界里挑 fold_to：折到「尾部 ≈ retain_tokens」，但不低于 keep_steps 个 step。

    starts 升序 = 保留的 step 数从多到少。从保留最多的候选往晚扫，取最后一个
    「尾部仍不少于配额」的边界；一个都不满足（尾部本来就很小）就取允许的最后一个，
    也就是折到只剩 keep_steps 个 step——反正尾部已经比配额小了，不如多折一些。
    """
    tail = _tail_tokens(messages, budget)
    keep = max(1, min(keep_steps, len(starts)))
    allowed = starts[: len(starts) - keep + 1]     # 每个候选都还剩至少 keep 个 step
    chosen = allowed[-1]
    for start in allowed:
        if tail[start] < retain_tokens:            # 再往后保留量就不够了
            break
        chosen = start
    return chosen


def plan_compaction(
    messages: list[dict],
    budget: Budget,
    *,
    keep_steps: int = KEEP_STEPS,
    min_reclaim: int | None = None,
    retain_tokens: int | None = None,
) -> dict | None:
    """挑折叠边界：保留「尾部配额 + 最少 keep_steps 个 step」，其余折成摘要。

    messages 约定为 [system, (基线…), task, ...对话]。尾部配额默认窗口的 16%
    （``Budget.retain_tokens``）；keep_steps 退化成下限：配额算出来要求保留更少时，
    按「至少 keep_steps 个 step」兜底。边界落在「某个 step 的第一条 assistant」之前，
    保证 tool_calls 与 tool/result 不拆对；system、开头的基线（指令/记忆）与 task
    永远保留。回收空间不足 min_reclaim 时返回 None。
    """
    if len(messages) < 3:
        return None
    head = head_baselines(messages)
    starts = _step_starts(messages, floor=2 + head)
    if not starts:
        return None
    quota = budget.retain_tokens if retain_tokens is None else retain_tokens
    fold_to = _choose_fold_to(messages, budget, starts, keep_steps, quota)
    fold_from = starts[0]
    if fold_to <= fold_from:
        return None
    require_tool_pairing_at(messages, fold_from)
    require_tool_pairing_at(messages, fold_to)
    prefix = messages[fold_from:fold_to]
    if not prefix:
        return None
    # 回收要扣掉摘要本身的成本：这里只用 SUMMARY_MAX_TOKENS 做规划阶段的
    # 粗略预留（并非实际输出上限）；真正的净收益在生成摘要之后还会按实际
    # before/after 再校验一次（见 loop._maybe_compact_context）。
    gross = budget.estimate_subrange(prefix)      # 子区间：锚点的前缀假设对它不成立
    reclaim = gross - SUMMARY_MAX_TOKENS
    floor = budget.min_reclaim if min_reclaim is None else min_reclaim
    if reclaim < floor:
        return None
    return {
        "fold_from": fold_from,
        "fold_to": fold_to,
        "dropped": fold_to - fold_from,
        "history_offset": 1 + head,          # render 坐标 = messages 下标 - 本值
        "prefix": prefix,
        "gross": gross,
        "reclaim": reclaim,
        "keep_steps": keep_steps,
        "retain_tokens": quota,
    }


def summary_as_message(summary: str) -> dict:
    text = (summary or "").strip()
    return {
        "role": "user",
        "content": (
            "[上下文压缩摘要] 以下为较早对话的摘要（较早的工具结果已被折叠）。"
            "这是历史检查点，只作背景；关键事实请回到原始工具输出/文件核实，"
            "不要把摘要本身当作证据：\n" + text),
    }


# 通用任务无关的 checkpoint 字段；investigate 模式通过 addendum 追加调查字段。
COMPACTION_INSTRUCTION = (
    "现在把上面的对话压缩成一份结构化 checkpoint，供另一个 agent 接着完成任务时使用。\n"
    "只输出摘要正文，不要调用任何工具，不要输出摘要以外的内容。\n"
    "按要求分节，信息不足写「无」或「未知」，不要编造：\n"
    "1) 任务目标、关键约束与当前进度；\n"
    "2) 已确认的关键事实：精确保留文件路径:行号、命令、错误原文、时间戳与时区、"
    "主机/服务/版本、策略、数值、结论，以及关键技术概念、文件与代码；\n"
    "3) 已做的修改与写入文件、工作区状态、待处理 jobs/子 agent；\n"
    "4) 已排除项/死胡同及原因（如有）；\n"
    "5) 未完成事项与下一步、用户约束/偏好。\n"
    "若上面已经出现以「[上下文压缩摘要]」开头的块，那是 PRIOR checkpoint：不要原样照抄，"
    "保留仍然成立的事实、丢掉已经过时的、把新信息合并进同一份摘要；"
    "已有的关键事实与证据条目若仍成立，继续保留其原始路径/命令/标识符。"
)

INVESTIGATION_COMPACTION_ADDENDUM = (
    "\n当前会话是 investigate（调查/故障定界）模式，摘要还必须包含：\n"
    "6) 范围与时间基准（含时区）：现象、影响对象、时间窗、约束与期望输出；\n"
    "7) 证据索引：每条证据的来源工具/命令/查询、结果要点、产物或日志/spill 路径，"
    "以及它支持或反驳哪个假设；证据路径和标识符必须逐字保留，不能只写「之前查过」；\n"
    "8) 候选假设：id、状态（支持/反驳/排除/待验证）、依据、下一步区分性检查；"
    "证据已直接确认或问题单一时也要写明结论与无需再区分的原因。\n"
)

FIX_COMPACTION_ADDENDUM = (
    "\n当前会话是 fix（故障修改）模式，摘要还必须包含：\n"
    "6) 门禁状态：故障单状态/归属、代码提交查证结论（含异常重试次数与是否转人工）、"
    "五指山页面链接与「人工确认最终结论」原文、页面匹配依据；\n"
    "7) 修改状态：worktree/分支、已改文件与原因、未改文件、测试/构建命令与结果；\n"
    "8) 交付状态：Gerrit change/commit、是否已 push、未提交/失败原因与下一步。\n"
)


def compaction_instruction(task_mode: object = "") -> str:
    """按任务模式返回摘要指令：通用底座 + investigate 模式追加字段。"""
    text = COMPACTION_INSTRUCTION
    if is_investigate_mode(task_mode):
        text += INVESTIGATION_COMPACTION_ADDENDUM
    if is_fix_mode(task_mode):
        text += FIX_COMPACTION_ADDENDUM
    return text


SUMMARY_CHECK_MARK = "检查上面的摘要是否遗漏关键结论"

_SUMMARY_CHECK_BODY = (
    SUMMARY_CHECK_MARK + "：逐项核对并验证——任务目标、关键约束与进度；关键事实中的精确路径、命令、"
    "错误原文、时间戳/时区、数值；已做修改；已排除项；未完成事项与限制。"
)

SUMMARY_CHECK_INSTRUCTION = (
    _SUMMARY_CHECK_BODY + "\n"
    "不要调用任何工具。如果摘要完整，只输出 OK；如果遗漏，输出 FAIL 并说明缺了什么。"
)

INVESTIGATION_SUMMARY_CHECK_ADDENDUM = (
    "当前会话是 investigate 模式，还必须核对：范围/时间基准（含时区）；证据索引与溯源；"
    "候选假设及状态（含无需再区分的原因）。"
)

FIX_SUMMARY_CHECK_ADDENDUM = (
    "当前会话是 fix 模式，还必须核对：门禁状态与人工确认结论原文；"
    "五指山页面链接；worktree/分支、已改文件与测试结果；Gerrit/commit 交付状态。"
)


def summary_check_instruction(task_mode: object = "") -> str:
    """按任务模式返回自检指令；通用检查 + investigate 专属字段检查。"""
    lines = [_SUMMARY_CHECK_BODY]
    if is_investigate_mode(task_mode):
        lines.append(INVESTIGATION_SUMMARY_CHECK_ADDENDUM)
    if is_fix_mode(task_mode):
        lines.append(FIX_SUMMARY_CHECK_ADDENDUM)
    lines.append(
        "不要调用任何工具。如果摘要完整，只输出 OK；如果遗漏，输出 FAIL 并说明缺了什么。")
    return "\n".join(lines)


def _clip_message(message: dict) -> dict:
    """单条超长消息保头保尾；正常消息原样返回（不截断，截断是有损的）。"""
    text = str(message.get("content") or "")
    if len(text) <= SUMMARY_MSG_CHARS:
        return message
    keep = SUMMARY_MSG_CHARS - 2000
    omitted = len(text) - SUMMARY_MSG_CHARS
    out = dict(message)
    out["content"] = (text[:keep] + f"\n…（中间省略 {omitted} 字符）…\n" + text[-2000:])
    return out


def system_text(messages: list[dict]) -> str:
    """会话的 system 提示词：摘要请求要复用它，前缀缓存才可能命中。"""
    if messages and messages[0].get("role") == "system":
        return str(messages[0].get("content") or "")
    return ""


def build_summary_request(system: str, conversation: list[dict], *,
                           task_mode: object = "") -> list[dict]:
    """摘要请求 = 会话 system + 真实前缀消息 + 追加一条「压缩指令」。

    刻意不再做「另起一个压缩器 system + 拍平并截断每条消息」：那样 provider 的
    前缀缓存必然未命中，而且拍平会丢掉原文里的细节（路径、数值、代码片段）。
    指令作为最后一条 user 消息追加，与 DSH 的 summarizer 一致。
    investigate 模式下追加调查/故障定界专用 checkpoint 字段。
    """
    head = [{"role": "system", "content": system}] if system else []
    return head + [_clip_message(m) for m in conversation] + [
        {"role": "user", "content": compaction_instruction(task_mode)}]


@dataclass(frozen=True)
class SummaryResult:
    """一次摘要调用的产物：正文 + 它自己花掉的 token（记账用）。"""

    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


def _summary_check_passed(message: dict) -> bool:
    text = str((message or {}).get("content") or "").strip()
    head = text.lstrip("*#` ").upper()
    if not head or head.startswith("FAIL") or head.startswith("不通过"):
        return False
    return (head.startswith("OK") or head.startswith("PASS")
            or text.startswith("通过"))


def summarize_prefix(request: list[dict], complete: Callable[..., dict],
                     tool_specs: list[dict] | None = None, *,
                     task_mode: object = "") -> SummaryResult | None:
    """请模型写一次摘要；返回 None = 这次摘要不可用，调用方**不得**提交折叠。

    带 tool_specs 先试一次：这样摘要请求与会话请求的前缀一致，provider 的
    KV 缓存可能命中。若模型回了 tool_calls 而没有正文，就退成不带工具的请求
    再试一次。调用本身抛异常时不重试（``llm.complete`` 内部已有重试），直接判
    失败——**失败不折叠**比「折成一句兜底废话」安全得多。
    """
    attempts: list[list[dict] | None] = [tool_specs, None] if tool_specs else [None]
    for specs in attempts:
        usage: dict = {}
        finish: dict = {}
        try:
            message = complete(request, specs, usage_out=usage, finish_out=finish)
        except Exception:                # 摘要失败不能把主任务带崩
            return None
        text = str((message or {}).get("content") or "").strip()
        if text:
            if finish.get("reason") == "length":
                return None             # 摘要被截断：不能当作完整 checkpoint
            check_usage: dict = {}
            check_finish: dict = {}
            check_request = request + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": summary_check_instruction(task_mode)},
            ]
            try:
                verdict = complete(check_request, None, usage_out=check_usage,
                                   finish_out=check_finish)
            except Exception:
                return None             # 自检失败同样回退原文
            if check_finish.get("reason") == "length":
                return None
            if not _summary_check_passed(verdict):
                return None
            return SummaryResult(
                text,
                int(usage.get("prompt_tokens") or 0)
                + int(check_usage.get("prompt_tokens") or 0),
                int(usage.get("completion_tokens") or 0)
                + int(check_usage.get("completion_tokens") or 0),
            )
        if not (message or {}).get("tool_calls"):
            return None                  # 真空回答：不是「想调工具」，没必要再试
    return None


def apply_compaction(messages: list[dict], plan: dict, summary_text: str) -> list[dict]:
    """agent 侧折叠：保留 system/task 与尾段，中间换成摘要。

    summary_text 是**完整**的摘要消息 content（``summary_as_message()["content"]``），
    与 ``session.compaction(summary=…)`` 存进事件的值逐字节一致，render 才能
    原样重放。
    """
    out = messages[:plan["fold_from"]]
    out.append({"role": "user", "content": summary_text})
    out.extend(messages[plan["fold_to"]:])
    return out
