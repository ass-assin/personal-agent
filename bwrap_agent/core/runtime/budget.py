"""墙钟预算：一整轮最多跑多少秒。

步数预算（`MAX_STEPS`）管「做几步」，它管「最多多久」。两者管的事不一样：一个
每步 30 秒的任务，100 步预算能合法跑五十分钟，墙钟预算负责兜底
（默认 1800 秒，可由 --max-seconds / AGENT_MAX_SECONDS 调整）。

设计要点：

* **只在三步检查**：每步开头（决定还要不要开新的一步）、每次请求模型前（把
  HTTP 超时压到剩余时间）、每次执行 shell 前（把单条命令超时压到剩余时间）。
  不在工具内部逐秒检查——那会变成噪音，且没有额外收益。
* **提前提醒一次**：剩余时间少于 30 秒（或总预算的 20%）时注入一句提示，
  让模型自己收口，而不是被硬截断。
* **不挂死**：到点后仍会做一次「不带工具」的收口请求（`_force_close_turn`），
  它的耗时由 `REQUEST_TIMEOUT` 单独兜底，所以最坏情况是「预算 + 一次请求」。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

WARN_MIN_SECONDS = 30.0   # 剩余时间少于它就提醒
WARN_RATIO = 0.2          # 或者少于总预算的 20%（取小者）


@dataclass
class TimeBudget:
    """一轮的计时器。`max_seconds <= 0` 表示不限制。"""

    max_seconds: float = 0.0
    started: float = field(default_factory=time.monotonic)
    warned: bool = False

    @property
    def limited(self) -> bool:
        return self.max_seconds > 0

    @property
    def deadline(self) -> float | None:
        """绝对截止时刻（monotonic 秒）；不限制时为 None。"""
        return self.started + self.max_seconds if self.limited else None

    def remaining(self) -> float | None:
        if not self.limited:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def spent(self) -> float:
        return time.monotonic() - self.started

    def extend(self, seconds: float) -> None:
        """把已消耗的时间往回推：等待用户回答的时长不计入墙钟预算。"""
        if self.limited and seconds > 0:
            self.started += seconds

    def expired(self) -> bool:
        left = self.remaining()
        return left is not None and left <= 0

    def warn_at(self) -> float:
        """剩余多少秒时该提醒。"""
        return min(WARN_MIN_SECONDS, self.max_seconds * WARN_RATIO)
