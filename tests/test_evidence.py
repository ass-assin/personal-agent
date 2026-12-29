"""通用证据引用契约：校验、structured_output 门禁与审计。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from bwrap_agent import llm, loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import Policy
from bwrap_agent.core.runtime import AgentDescriptor
from bwrap_agent.core.runtime import evidence as evidence_mod
from bwrap_agent.core.runtime.presets import load_presets, resolve_preset
from bwrap_agent.core.tools.runtime import ToolRuntime
from bwrap_agent.session.session import Session


def _policy(tmp_path: Path):
    return Policy(
        mode="workspace-write", writable=(tmp_path,), ro_roots=(tmp_path,),
        cwd=tmp_path, memory_dir=tmp_path)


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_contract_validation_defaults_and_errors() -> None:
    contract = evidence_mod.validate_evidence_contract({})
    assert contract["version"] == 1
    assert contract["evidence_field"] == "evidence"
    assert contract["default_kind"] == "file_line_quote"
    assert contract["allowed_roots"] == ["."]
    with pytest.raises(ValueError, match="不支持的字段"):
        evidence_mod.validate_evidence_contract({"unknown": 1})
    with pytest.raises(ValueError, match="version"):
        evidence_mod.validate_evidence_contract({"version": 2})
    with pytest.raises(ValueError, match="default_kind"):
        evidence_mod.validate_evidence_contract({"default_kind": "nope"})
    with pytest.raises(ValueError, match="min_quote_chars"):
        evidence_mod.validate_evidence_contract({"min_quote_chars": 0})
    with pytest.raises(ValueError, match="line_tolerance"):
        evidence_mod.validate_evidence_contract({"line_tolerance": True})


def test_file_quote_validation_and_supports(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    _write(tmp_path, "log.txt", "第一行\nerror: timeout at net=eth0\n第三行\n")
    contract = evidence_mod.validate_evidence_contract({
        "evidence_field": "refs",
        "required_fields": ["root_cause"],
        "require_supports": True,
        "line_tolerance": 0,
    })
    payload = {
        "root_cause": "timeout",
        "refs": [{
            "file": "log.txt", "line": 2, "quote": "error: timeout",
            "supports": ["root_cause"],
        }],
    }
    problems, records = evidence_mod.validate_evidence(
        payload, contract, policy=policy)
    assert problems == []
    assert records[0]["matched"] == "window"
    assert records[0]["supports"] == ["root_cause"]
    assert len(records[0]["file_sha256"]) == 64

    # 引文不在窗口/全文、行号越界、supports 指向不存在的字段都要报错
    bad = {
        "root_cause": "timeout",
        "refs": [{
            "file": "log.txt", "line": 2, "quote": "not in file",
            "supports": ["root_cause"],
        }],
    }
    problems, records = evidence_mod.validate_evidence(
        bad, contract, policy=policy)
    assert records == []
    assert any("未出现在" in item for item in problems)
    bad2 = {"refs": [{"file": "log.txt", "line": 99, "quote": "x"}]}
    problems, _ = evidence_mod.validate_evidence(bad2, contract, policy=policy)
    assert any("超出文件行数" in item for item in problems)
    bad3 = {
        "root_cause": "x",
        "refs": [{"file": "log.txt", "line": 2, "quote": "error",
                  "supports": ["missing"]}],
    }
    problems, _ = evidence_mod.validate_evidence(bad3, contract, policy=policy)
    assert any("不存在" in item for item in problems)


def test_artifact_and_session_event_validation(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    _write(tmp_path, "job.log", "job started\nresult=ok\n")
    sess = Session()
    sess.turn_start("任务")
    sess.event("note", text="hello artifact")
    contract = evidence_mod.validate_evidence_contract({})
    payload = {
        "evidence": [
            {"kind": "artifact", "path": "job.log", "quote": "result=ok"},
            {"kind": "session_event", "event_index": 1,
             "quote": "任务"},
        ]
    }
    problems, records = evidence_mod.validate_evidence(
        payload, contract, policy=policy, session=sess)
    assert problems == []
    kinds = [record["kind"] for record in records]
    assert kinds == ["artifact", "session_event"]


def test_struct_output_rejects_bad_evidence_then_accepts(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    _write(tmp_path, "a.log", "line one\nroot cause is X\n")
    schema = {
        "type": "object",
        "properties": {
            "answer": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["answer", "evidence"],
        "additionalProperties": False,
    }
    contract = evidence_mod.validate_evidence_contract({
        "min_evidence": 1,
    })
    sess = Session()
    sess.turn_start("任务")
    capture = {
        "schema": schema, "called": False, "value": None,
        "session": sess,
        "validators": [{"name": "evidence", "config": contract}],
    }
    runtime = ToolRuntime(output_capture=capture)
    bad_payload = {
        "answer": "X",
        "evidence": [{"file": "a.log", "line": 2, "quote": "nope"}],
    }
    result = tools.run_tool(
        "structured_output", bad_payload, policy, runtime=runtime)
    assert "证据契约校验失败" in result
    assert not capture["called"]
    good_payload = {
        "answer": "X",
        "evidence": [{"file": "a.log", "line": 2, "quote": "root cause is X"}],
    }
    result = tools.run_tool(
        "structured_output", good_payload, policy, runtime=runtime)
    assert "已记录" in result
    assert capture["called"] is True
    assert capture["value"] == good_payload
    assert capture["validator_results"][0]["name"] == "evidence"
    assert capture["validator_results"][0]["records"][0]["matched"] == "window"


def test_runner_includes_contract_prompt_and_audits_event(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    _write(tmp_path, "a.log", "line one\nroot cause is X\n")
    schema = {
        "type": "object",
        "properties": {
            "answer": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["answer", "evidence"],
        "additionalProperties": False,
    }
    contract = evidence_mod.validate_evidence_contract({"min_evidence": 1})
    sess = Session()
    payload = {
        "answer": "X",
        "evidence": [{"file": "a.log", "line": 2, "quote": "root cause is X"}],
    }

    def fake_complete(messages, specs=None, **kwargs):
        assert "证据引用契约" in str(messages[0].get("content", ""))
        return {
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call-evidence", "type": "function",
                "function": {"name": "structured_output",
                             "arguments": json.dumps(payload, ensure_ascii=False)},
            }],
        }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        runner = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=schema,
            validators=[{"name": "evidence", "config": contract}])
        answer = runner.run([], task="任务")
    assert json.loads(answer) == payload
    events = [event for event in sess.events
              if event.get("kind") == "structured_output"]
    assert events
    assert events[0]["validators"][0]["records"][0]["matched"] == "window"


def test_descriptor_and_preset_roundtrip_validators() -> None:
    contract = evidence_mod.validate_evidence_contract({
        "evidence_field": "refs",
        "min_evidence": 2,
    })
    specs = [{"name": "evidence", "config": contract}]
    desc = AgentDescriptor.root(agent_id="root", validators=specs)
    fields = desc.header_fields()
    assert fields["validators"] == specs
    restored = AgentDescriptor.from_mapping(fields, session_id="root")
    assert restored.validators == specs

    root = Path(__import__("tempfile").mkdtemp())
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".dsh" / "presets").mkdir(parents=True, exist_ok=True)
    (root / ".dsh" / "presets" / "review.json").write_text(
        json.dumps({
            "description": "review worker",
            "prompt": {"base": "base prompt"},
            "validators": [
                {"name": "evidence",
                 "config": {"evidence_field": "refs", "min_evidence": 2}},
            ],
        }), encoding="utf-8")
    presets = load_presets(root)
    preset = presets["review"]
    assert preset.validators == specs
    resolved = resolve_preset(desc, "review", policy=_policy(root))
    assert resolved.validators == specs
