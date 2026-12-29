"""故障日志采集与清洗。

这是 bwrap-agent 的配套确定性工具，不依赖 LLM：

    python3 -m log_collection init-case --tcf-scene ... --ip ... --username ... --run
    python3 -m log_collection --case case.json

既可由脚本根据用户提供的信息生成每问题目录下的 case.json，也可直接读取 case JSON，输出 raw/delivery/cleaned 与 manifest.json。
"""

from .models import (
    HTTPEnvInfo,
    IssueInfo,
    LogCollectionCase,
    LogCollectionError,
    NodeInfo,
    SSHEnvInfo,
)
from .runner import collect_and_clean

__all__ = [
    "HTTPEnvInfo",
    "IssueInfo",
    "LogCollectionCase",
    "LogCollectionError",
    "NodeInfo",
    "SSHEnvInfo",
    "collect_and_clean",
]
