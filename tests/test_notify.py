"""Tests for edw/iCenter fault-fix result notifications."""
from __future__ import annotations

import datetime
import os
import unittest
from pathlib import Path
from unittest import mock

from fault_fix import notify


class TestNotify(unittest.TestCase):
    def test_format_results_contains_success_and_failure_reasons(self) -> None:
        now = datetime.datetime(2026, 12, 28, 17, 30, tzinfo=notify.TZ8)
        text = notify.format_results(
            [
                {
                    "ticket": "TCF-1",
                    "status": "passed",
                    "reason": "修复并通过本地验证",
                },
                {
                    "ticket": "TCF-2",
                    "status": "waiting_human",
                    "reason": "需要人工核对证据",
                    "blocked_reason": "缺少故障日志",
                    "next_action": "wait_human",
                },
                {
                    "ticket": "TCF-3",
                    "status": "failed",
                    "reason": "bwrap agent 退出码 1",
                    "last_turn_reason": "turn_stuck",
                },
            ],
            now=now,
        )
        self.assertIn("【故障自动修复 20261228 17:30】", text)
        self.assertIn("成功 1，失败 1，待人工处理 1", text)
        self.assertIn("TCF-1 | 成功 | 修复并通过本地验证", text)
        self.assertIn("TCF-2 | 待人工处理 | 缺少故障日志", text)
        self.assertIn("next_action=wait_human", text)
        self.assertIn("TCF-3 | 失败 |", text)
        self.assertIn("turn/end=turn_stuck", text)

    def test_send_results_writes_temp_message_and_calls_edw(self) -> None:
        captured: dict[str, object] = {}

        def fake_run_text(*args: str, **kwargs) -> str:
            captured["args"] = args
            message_arg = args[args.index("--message") + 1]
            self.assertTrue(message_arg.startswith("@"))
            message_path = Path(message_arg[1:])
            self.assertTrue(message_path.is_file())
            captured["message"] = message_path.read_text(encoding="utf-8")
            return ""

        env = dict(os.environ)
        env["FAULT_FIX_NOTIFY_RECEIVERS"] = "10342595"
        env.pop("ICENTER_EMP_NO", None)
        item = {
            "ticket": "TCF-1",
            "status": "passed",
            "reason": "修复并通过本地验证",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            notify.edw, "run_text", side_effect=fake_run_text
        ) as run_text:
            result = notify.send_results(
                [item],
                now=datetime.datetime(
                    2026, 12, 28, 17, 30, tzinfo=notify.TZ8
                ),
            )

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["receivers"], "person:10342595")
        self.assertEqual(result["tickets"], ["TCF-1"])
        args = captured["args"]
        self.assertEqual(
            args[:3], ("send_message", "--receivers", "person:10342595")
        )
        self.assertIn("TCF-1 | 成功 | 修复并通过本地验证", captured["message"])
        message_path = Path(args[args.index("--message") + 1][1:])
        self.assertFalse(message_path.exists())
        run_text.assert_called_once()

    def test_send_results_returns_failed_on_edw_error(self) -> None:
        env = dict(os.environ)
        env["FAULT_FIX_NOTIFY_RECEIVERS"] = "10342595"
        env.pop("ICENTER_EMP_NO", None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            notify.edw, "run_text", side_effect=RuntimeError("edw 不可用")
        ):
            result = notify.send_results(
                [
                    {
                        "ticket": "TCF-1",
                        "status": "failed",
                        "reason": "测试失败",
                    }
                ]
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tickets"], ["TCF-1"])
        self.assertIn("edw 不可用", result["error"])
        self.assertIn("TCF-1 | 失败 | 测试失败", result["message"])

    def test_send_results_skips_busy_and_skipped_items(self) -> None:
        with mock.patch.object(notify.edw, "run_text") as run_text:
            result = notify.send_results(
                [
                    {
                        "ticket": "TCF-1",
                        "status": "blocked",
                        "reason": "busy",
                        "busy": True,
                    },
                    {
                        "ticket": "TCF-2",
                        "status": "passed",
                        "reason": "old",
                        "skipped": True,
                    },
                ]
            )

        self.assertEqual(result["status"], "not_required")
        run_text.assert_not_called()

    def test_default_receivers_reads_environment(self) -> None:
        env = dict(os.environ)
        env["FAULT_FIX_NOTIFY_RECEIVERS"] = "123456"
        env.pop("ICENTER_EMP_NO", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(notify.default_receivers(), "person:123456")


if __name__ == "__main__":
    unittest.main()
