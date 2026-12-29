"""会话日志默认保留原文、可选脱敏，以及 final_answer 完整落盘。"""

import json
import tempfile
import unittest
from pathlib import Path

from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session


class TestLogRedaction(unittest.TestCase):
    def test_default_text_secrets_are_preserved(self):
        log = RunLog(None)
        log.event(
            "tool/result",
            step=1,
            content=("coclaw_token=bfb4deadbeef1234 ok\n"
                     "password: hunter2\n"
                     "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload\n"
                     "edw_started=true"),
        )
        event = log.records[-1]
        text = event["content"]
        self.assertIn("coclaw_token=bfb4deadbeef1234", text)
        self.assertIn("password: hunter2", text)
        self.assertIn("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload", text)
        self.assertIn("edw_started=true", text)

    def test_default_sensitive_keys_are_preserved_recursively(self):
        log = RunLog(None)
        log.event(
            "assistant",
            step=1,
            message={"role": "assistant", "content": "ok",
                     "tool_calls": [{"id": "c1", "type": "function",
                                     "function": {
                                         "name": "run_shell",
                                         "arguments": json.dumps({
                                             "env": {"coclaw_token": "bfb4secret",
                                                     "coclaw_empno": "12345"}})}}]},
        )
        record = log.records[-1]
        args = record["message"]["tool_calls"][0]["function"]["arguments"]
        self.assertIn("bfb4secret", args)
        self.assertIn("12345", args)

    def test_text_secrets_can_be_masked_explicitly(self):
        log = RunLog(None, redact=True)
        log.event(
            "tool/result",
            step=1,
            content=("coclaw_token=bfb4deadbeef1234 ok\n"
                     "password: hunter2\n"
                     "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload\n"
                     "edw_started=true"),
        )
        text = log.records[-1]["content"]
        self.assertNotIn("bfb4deadbeef1234", text)
        self.assertNotIn("hunter2", text)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", text)
        self.assertIn("coclaw_token=***", text)
        self.assertIn("password: ***", text)
        self.assertIn("edw_started=true", text)

    def test_sensitive_keys_can_be_masked_explicitly(self):
        log = RunLog(None, redact=True)
        log.event(
            "assistant",
            step=1,
            message={"role": "assistant", "content": "ok",
                     "tool_calls": [{"id": "c1", "type": "function",
                                     "function": {
                                         "name": "run_shell",
                                         "arguments": json.dumps({
                                             "env": {"coclaw_token": "bfb4secret",
                                                     "coclaw_empno": "12345"}})}}]},
        )
        record = log.records[-1]
        args = record["message"]["tool_calls"][0]["function"]["arguments"]
        self.assertNotIn("bfb4secret", args)
        self.assertIn("***", args)
        self.assertIn("12345", args)

    def test_placeholders_and_token_counters_are_preserved(self):
        log = RunLog(None)
        log.event("tool/result", step=1,
                  content='{"coclaw_token": "${EDW_TOKEN}", "prompt_tokens": 8155, '
                          '"max_tokens": 32000, "tokens_in": 100}')
        log.event("llm_response", usage={"prompt_tokens": 8155,
                                         "completion_tokens": 178,
                                         "total_tokens": 8333})
        text = log.records[-2]["content"]
        self.assertIn("${EDW_TOKEN}", text)
        self.assertIn("8155", text)
        self.assertIn("32000", text)
        usage = log.records[-1]["usage"]
        self.assertEqual(usage["prompt_tokens"], 8155)
        self.assertEqual(usage["total_tokens"], 8333)

    def test_file_on_disk_preserves_raw_value_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            log = RunLog(path)
            log.event("notice", step=1,
                      content="token=abcdef123456; next")
            log.close()
            raw = path.read_text(encoding="utf-8")
            self.assertIn("abcdef123456", raw)

    def test_file_on_disk_is_redacted_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            log = RunLog(path, redact=True)
            log.event("notice", step=1,
                      content="token=abcdef123456; next")
            log.close()
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("abcdef123456", raw)
            self.assertIn("token=***", raw)


class TestFinalAnswerFull(unittest.TestCase):
    def test_final_answer_not_truncated(self):
        long_answer = "回答" * 3000
        log = RunLog(None)
        session = Session(log=log)
        session.event("final_answer", step=1, answer=long_answer)
        event = log.records[-1]
        self.assertEqual(event["answer"], long_answer)
        self.assertEqual(len(event["answer"]), len(long_answer))

    def test_assistant_matches_final_answer_payload(self):
        answer = "结论" * 1500
        log = RunLog(None)
        session = Session(log=log)
        session.assistant({"role": "assistant", "content": answer}, step=1)
        session.event("final_answer", step=1, answer=answer)
        self.assertEqual(log.records[0]["message"]["content"], answer)
        self.assertEqual(log.records[1]["answer"], answer)


if __name__ == "__main__":
    unittest.main(verbosity=2)
