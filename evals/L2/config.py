"""L2 回放的路径与常量。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPLAY_RUNS = ROOT / "evals" / "runs"
# 压缩摘要请求的识别标记（与 compaction.COMPACTION_MARK 保持一致）。
# 用字面量而不是 import：评测不该为了一个字符串把生产模块拖进启动路径。
SUMMARY_MARK = "压缩成一份结构化 checkpoint"
SUMMARY_CHECK_MARK = "检查上面的摘要是否遗漏关键结论"
