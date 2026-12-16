"""L2 场景：mcp。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ..config import ROOT
from ..harness import calls, msg
from ..checks import *

def _prepare_fake_mcp(repo: Path) -> None:
    """把工作区的 mcp.json 换成测试用的假服务器（绝对路径指向源树）。"""
    fake = ROOT / "tests" / "fake_mcp_server.py"
    (repo / "mcp.json").write_text(json.dumps({
        "servers": {"fake": {"command": sys.executable, "args": [str(fake)]}},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _prepare_broken_start(repo: Path) -> None:
    """服务器启动即退出：不应拖垮主流程。"""
    (repo / "mcp.json").write_text(json.dumps({
        "servers": {"broken": {
            "command": sys.executable,
            "args": ["-c", "import sys; sys.exit(1)"],
        }},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _prepare_invalid_config(repo: Path) -> None:
    (repo / "mcp.json").write_text("{not valid json", encoding="utf-8")


def scenario_mcp_load() -> dict:
    """MCP 两步走：先加载工具，再调用；目录与工具名都要对。"""
    return {
        "id": "mcp-load",
        "fixture": "01-summarize",
        "prompt": "用 MCP 的 echo 工具回显 hi，然后收尾。",
        "mcp": True,
        "prepare": _prepare_fake_mcp,
        "script": [calls(("mcp_load_tools", {"server": "fake", "tools": ["echo"]})),
                   calls(("mcp__fake__echo", {"text": "hi"})),
                   msg("已回显。")],
        "expected_requests": 3,
        "checks": [check_event_min("mcp_loaded", 1),
                   check_tool_named("mcp__fake__echo"),
                   check_no_tool_errors, check_turn_end("completed"), check_exit_zero],
    }


def scenario_mcp_start_failure() -> dict:
    """MCP 服务器启动失败只告警，不影响没有 MCP 的普通任务。"""
    return {
        "id": "mcp-start-failure",
        "fixture": "01-summarize",
        "prompt": "直接给出最终回答。",
        "mcp": True,
        "prepare": _prepare_broken_start,
        "script": [msg("MCP 启动失败，但主流程仍可工作。")],
        "expected_requests": 1,
        "checks": [
            check_stderr_contains("以下服务器没有启动"),
            check_stderr_contains("broken"),
            check_final_answer,
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }


def scenario_mcp_invalid_config() -> dict:
    """mcp.json 写坏时降级为不接 MCP，而不是启动失败。"""
    return {
        "id": "mcp-invalid-config",
        "fixture": "01-summarize",
        "prompt": "直接给出最终回答。",
        "mcp": True,
        "prepare": _prepare_invalid_config,
        "script": [msg("MCP 配置不可用，但主流程仍可工作。")],
        "expected_requests": 1,
        "checks": [
            check_stderr_contains("配置不可用"),
            check_final_answer,
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }


def scenario_mcp_tool_error() -> dict:
    """远端工具返回错误时，错误文本要回到模型，后续仍能收尾。"""
    return {
        "id": "mcp-tool-error",
        "fixture": "01-summarize",
        "prompt": "调用 fake 服务器的 fail 工具，然后报告错误。",
        "mcp": True,
        "prepare": _prepare_fake_mcp,
        "script": [
            calls(("mcp_load_tools", {"server": "fake", "tools": ["fail"]})),
            calls(("mcp__fake__fail", {"text": "boom"})),
            msg("工具返回了错误，已如实报告。"),
        ],
        "expected_requests": 3,
        "checks": [
            check_tool_named("mcp__fake__fail"),
            check_tool_result_contains("mcp__fake__fail", "错误", ok=False),
            check_final_answer,
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }
