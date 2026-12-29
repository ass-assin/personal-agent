"""Regression test for explicit resume prompts on a closed turn."""
from __future__ import annotations

from unittest import mock

from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.loop import entry
from bwrap_agent.session import runlog, session


def test_explicit_resume_prompt_is_appended_even_if_history_ends_with_user():
    seen = []

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, history, task=None, resumed=False):
            seen.append([dict(item) for item in history])
            return "done"

    sess = session.Session(log=runlog.RunLog(None))
    with mock.patch.object(entry, "TurnRunner", FakeRunner):
        answer = entry.run_turn(
            messages=[{"role": "user", "content": "上一轮问题"}],
            task="TCF-1",
            resumed_from="turn-1",
            policy=build_policy("read-only"),
            verbose=False,
            turn_session=sess,
            max_steps=1,
            resume_prompt="继续执行下一步",
        )

    assert answer == "done"
    assert seen and seen[0][-1] == {"role": "user", "content": "继续执行下一步"}
    user_events = [e for e in sess.events if e.get("kind") == "user"]
    assert any(
        e.get("content") == "继续执行下一步"
        and e.get("source_type") == "resume"
        for e in user_events
    )
