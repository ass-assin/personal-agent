"""tcf-day-progress 代码提交查证判定：ABANDONED 不计为已提交。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest import mock

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills/tcf-day-progress/scripts/day_progress.py"

pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(),
    reason="需要本地 skills/tcf-day-progress/scripts/day_progress.py（skills/ 不随仓库发布）",
)


def _load():
    spec = importlib.util.spec_from_file_location("day_progress_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _proc(stdout: str, rc: int = 0, stderr: str = ""):
    return mock.Mock(returncode=rc, stdout=stdout, stderr=stderr)


def _change(target: str, number: int, status: str) -> str:
    return (
        f"proj~dev https://example.test/c/{number} BUG:{target} fix  "
        f"alice 10342595 0 a@b.test {status}"
    )


def _fake_edw(rows):
    def fake(*args):
        if args[0] == "query_related_work_items":
            return _proc(json.dumps([{"relatedWorkItemId": "TCF-1"}]))
        if args[0] == "list_my_changes":
            return _proc("\n".join(rows))
        raise AssertionError(args)

    return fake


@pytest.mark.parametrize(
    "statuses,expected",
    [
        ([], "no_commit"),
        (["ABANDONED"], "no_commit"),
        (["NEW"], "submitted_pending_merge"),
        (["NEW", "ABANDONED"], "submitted_pending_merge"),
        (["MERGED"], "all_merged"),
        (["MERGED", "ABANDONED"], "all_merged"),
        (["NEW", "MERGED"], "partially_merged"),
    ],
)
def test_evidence_ignores_abandoned(statuses, expected):
    mod = _load()
    rows = [_change("TCF-100", 100 + i, status) for i, status in enumerate(statuses)]
    if not rows:
        rows = ["proj~dev https://example.test/c/999 BUG:TCF-999 other  alice 10342595 0 a@b.test NEW"]
    with mock.patch.object(mod, "_edw_retry", side_effect=_fake_edw(rows)):
        ev = mod.collect_evidence("TCF-100")
    assert ev["state"] == expected
    assert ev["suggest_text"] == mod.STATE_TEXT[expected]
    if "ABANDONED" in statuses:
        assert any(x["status"] == "ABANDONED" for x in ev["ignored"])
        assert ev["by_status"].get("ABANDONED", 0) >= 1


def test_evidence_query_error_is_anomaly():
    mod = _load()

    def fake(*args):
        if args[0] == "query_related_work_items":
            return _proc("[]")
        return _proc("", rc=1, stderr="HTTP 429")

    with mock.patch.object(mod, "_edw_retry", side_effect=fake):
        ev = mod.collect_evidence("TCF-100")
    assert ev["state"] is None
    assert ev.get("anomaly")


def test_evidence_parses_wrapped_tsv_rows():
    mod = _load()
    wrapped = "\n".join([
        "日志配置失败: xxx",
        "TCF%2Flcm%2Fdaisy~v7.25.40_dev~Iabc",
        "https://example.test/#/c/100  BUG:TCF-100 ",
        "标题跨了两行  ",
        "alice 10342595 10342595        a@b.test  NEW",
    ])
    with mock.patch.object(mod, "_edw_retry", side_effect=_fake_edw([wrapped])):
        ev = mod.collect_evidence("TCF-100")
    assert ev["state"] == "submitted_pending_merge"
    assert ev["scanned_rows"] == 1
    assert ev["matched"][0]["number"] == 100


def test_evidence_retry_recovers_after_anomaly():
    mod = _load()
    anomaly = {"anomaly": "gerrit 变更列表查询失败", "state": None,
               "suggest_text": None}
    ok = {"state": "no_commit", "suggest_text": "故障分析中"}
    with mock.patch.object(mod, "collect_evidence",
                           side_effect=[anomaly, ok]) as collect, \
            mock.patch.object(mod.time, "sleep") as sleep:
        ev = mod.collect_evidence_with_retry("TCF-100")
    assert collect.call_count == 2
    assert ev["state"] == "no_commit"
    assert ev["attempts"] == 2
    assert not ev.get("retry_exhausted")
    sleep.assert_called_once_with(5)


def test_evidence_retry_exhausted_marks_manual_review():
    mod = _load()
    anomaly = {"anomaly": "gerrit 变更列表无有效数据（疑似限流）",
               "state": None, "suggest_text": None}
    with mock.patch.object(mod, "collect_evidence",
                           return_value=dict(anomaly)) as collect, \
            mock.patch.object(mod.time, "sleep"):
        ev = mod.collect_evidence_with_retry("TCF-100")
    assert collect.call_count == 3
    assert ev["attempts"] == 3
    assert ev["retry_limit"] == 3
    assert ev["retry_exhausted"] is True
    assert ev["anomaly"].startswith("gerrit")


def test_evidence_retry_converts_exception_to_anomaly():
    mod = _load()
    with mock.patch.object(mod, "collect_evidence",
                           side_effect=RuntimeError("boom")) as collect, \
            mock.patch.object(mod.time, "sleep"):
        ev = mod.collect_evidence_with_retry("TCF-100", attempts=2)
    assert collect.call_count == 2
    assert ev["retry_exhausted"] is True
    assert "RuntimeError: boom" in ev["anomaly"]
