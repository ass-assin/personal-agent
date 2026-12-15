"""usage 命令的离线测试：聚合、按天/按会话、单价折算、宽度对齐。

运行：python3 -m tests.test_usage
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from datetime import date, timedelta

from bwrap_agent.commands import usage


def _day(offset: int) -> str:
    """相对今天的日历天（`days=N` 的筛选是相对今天的，夹具不能写死日期）。"""
    return (date.today() - timedelta(days=offset)).isoformat()


def _event(kind: str, **fields) -> dict:
    return {"ts": fields.pop("ts", "2026-12-12T10:00:00+08:00"), "kind": kind, **fields}


def _write_session(root: Path, day: str, sid: str, *, tokens: tuple[int, int],
                   turns: int = 1, steps: int = 2, compact: int = 0) -> Path:
    path = root / "sessions" / day / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [_event("session/start", session_id=sid, ts=f"{day}T10:00:00+08:00")]
    for i in range(turns):
        events.append(_event("turn/start", turn=i + 1, task="t", ts=f"{day}T10:0{i}:00+08:00"))
        events.append(_event("llm_response", usage={"prompt_tokens": tokens[0] // turns,
                                                    "completion_tokens": tokens[1] // turns}))
        events.append(_event("step/start", step=1))
        events.append(_event("turn/end", reason="completed", steps=steps, elapsed_s=10))
    if compact:
        events.append(_event("compaction", step=2, dropped=3, before_tokens=9000,
                             after_tokens=4000, summary="s", summary_tokens=compact))
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n")
    return path


class TestUsage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.today, self.old = _day(0), _day(2)
        _write_session(self.root, self.today, "aaa", tokens=(1000, 200), turns=2, steps=3)
        _write_session(self.root, self.today, "bbb", tokens=(3000, 400), compact=500)
        _write_session(self.root, self.old, "ccc", tokens=(500, 100))

    def tearDown(self):
        self.tmp.cleanup()

    def test_totals(self):
        data = usage.build(self.root)
        total = data["total"]
        self.assertEqual(total["sessions"], 3)
        self.assertEqual(total["turns"], 4)
        self.assertEqual(total["tokens_in"], 4500)
        self.assertEqual(total["tokens_out"], 700)
        self.assertEqual(total["compact_tokens"], 500)
        # steps 数的是 step/start 事件：aaa 2 轮 + bbb 1 轮 + ccc 1 轮
        self.assertEqual(total["steps"], 4)
        self.assertEqual(total["priciest"]["session_id"], "bbb")

    def test_group_by_day(self):
        days = usage.group_by_day(usage.build(self.root)["sessions"])
        self.assertEqual([d["day"] for d in days], [self.today, self.old])
        self.assertEqual(days[0]["sessions"], 2)
        self.assertEqual(days[0]["tokens_in"], 4000)
        self.assertEqual(days[1]["sessions"], 1)

    def test_days_filter(self):
        self.assertEqual(usage.build(self.root, days=3650)["total"]["sessions"], 3)
        self.assertEqual(usage.build(self.root, days=None)["total"]["sessions"], 3)
        # 按日历天筛（含今天）：夹具里 2 个会话在「今天」，第 3 个在「前天」
        self.assertEqual(usage.build(self.root, days=1)["total"]["sessions"], 2)
        self.assertEqual(usage.build(self.root, days=2)["total"]["sessions"], 2)
        self.assertEqual(usage.build(self.root, days=3)["total"]["sessions"], 3)

    def test_cost_uses_env_prices(self):
        with mock.patch.dict("os.environ", {"AGENT_PRICE_IN": "2", "AGENT_PRICE_OUT": "8"}):
            data = usage.build(self.root)
            price = (data["price_in"], data["price_out"])
            self.assertEqual(price, (2.0, 8.0))
            row = {"tokens_in": 1_000_000, "tokens_out": 500_000}
            self.assertAlmostEqual(usage.cost(row, price), 2.0 + 4.0)

    def test_cost_hidden_when_unpriced(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            data = usage.build(self.root)
            self.assertEqual((data["price_in"], data["price_out"]), (0.0, 0.0))
            self.assertIn("单价未设", usage.format_report(data))
            self.assertIn("—", usage.format_report(data))

    def test_tokens_are_humanized(self):
        self.assertEqual(usage.format_tokens(999), "999")
        self.assertEqual(usage.format_tokens(1234), "1.2K")
        self.assertEqual(usage.format_tokens(1_234_567), "1.2M")

    def test_columns_align_with_cjk(self):
        line = usage._row("2026-12-12", {"sessions": 2, "turns": 3, "steps": 4,
                                         "tokens_in": 1200, "tokens_out": 300,
                                         "compact_tokens": 0}, (0.0, 0.0))
        self.assertEqual(usage.display_width(line), usage.display_width(usage._header()))
        self.assertEqual(usage.display_width("中文"), 4)

    def test_report_mentions_compaction(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            text = usage.format_report(usage.build(self.root))
        self.assertIn("压缩 1 次", text)
        self.assertIn("最贵的会话：bbb", text)

    def test_session_view_lists_each(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            text = usage.format_sessions(usage.build(self.root))
        self.assertEqual(len(text.splitlines()), 4)     # 表头 + 3 个会话


if __name__ == "__main__":
    unittest.main(verbosity=2)
