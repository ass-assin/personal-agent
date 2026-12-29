"""命令行入口：解析参数、选择运行方式（一次性 / 交互 / 恢复）、把异常变成退出码。

这里只做「接线」，不含循环逻辑：想改行为去 loop/ / app/chat.py。
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import sys
from pathlib import Path

from . import chat
from .. import config, loop, mcp
from ..commands import skill
from ..llm import prompts
from ..core.runtime.write_intent import check_write_outcome, fingerprints_by_call
from ..core.runtime.runtime import AgentRuntime
from ..core.runtime.agent import AgentDescriptor
from ..core.runtime import validators as validators_mod
from ..core.runtime.schema import validate_output_schema
from ..core.interaction.user_prompt import ensure_line_buffered
from ..core.isolation.policy import Policy, build_policy
from ..core.isolation.run_scope import apply_run_scope
from ..loop.helpers import TurnCancelled
from ..session import runlog, session
from ..ui import console
from ..ui.color import RED, YELLOW

MODES = ["read-only", "workspace-write", "danger-full-access"]


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="bwrap sandbox agent")
    ap.add_argument("task", nargs="*", help="任务描述（不给则在终端里进入交互模式）")
    ap.add_argument("--mode", default=None, choices=MODES,
                    help="沙箱模式（默认 workspace-write；--resume 时沿用日志里的模式）")
    ap.add_argument("--ro", action="append", default=[], help="额外只读可见目录（可重复）")
    ap.add_argument("--rw", action="append", default=[], help="额外可写目录（可重复）")
    ap.add_argument("--hide", action="append", default=[], metavar="路径",
                    help="沙箱中隐藏的目录或文件（可重复；bash 与文件工具均不可见）")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--max-steps", type=int, default=config.MAX_STEPS,
                    help="步数预算（默认 %(default)s；0 表示不限制，只靠上下文与无进展检测兜底）")
    ap.add_argument("--max-seconds", type=float, default=config.MAX_SECONDS, metavar="秒",
                    help="墙钟预算（秒；默认 %(default)s，0 表示不限制；到点收口，交互模式下每轮各自计时）")
    ap.add_argument("--log", default=None,
                    help="会话日志文件（默认 logs/sessions/<日期>/<id>.jsonl）")
    ap.add_argument("--no-log", action="store_true", help="不写日志文件")
    ap.add_argument("--once", action="store_true",
                    help="没有给任务时，用内置演示任务跑一次（不进交互模式）")
    ap.add_argument("--chat", "-i", action="store_true", help="强制交互模式")
    ap.add_argument("--resume", nargs="?", const="1", default=None, metavar="N|路径",
                    help="恢复第 N 近的会话（默认 1=最近一个），或指定 .jsonl 路径")
    ap.add_argument("--resume-prompt", default=None, metavar="文本",
                    help="续跑时注入的继续指令（默认使用内置恢复提示）")
    ap.add_argument("--resume-prompt-file", default=None, metavar="路径",
                    help="从文件读取续跑继续指令（优先于 --resume-prompt）")
    ap.add_argument("--mcp-config", default=None, metavar="路径",
                    help="MCP 服务器配置（默认项目根 mcp.json；文件不存在则不接 MCP）")
    ap.add_argument("--no-mcp", action="store_true", help="本次不连任何 MCP 服务器")
    ap.add_argument("--output-schema", default=None, metavar="JSON|@文件",
                    help="根 agent 结构化输出的 JSON Schema（根类型 object；写入会话 header）")
    ap.add_argument("--task-mode", default=None,
                    choices=["generic", "investigate", "fix"],
                    help="任务模式：generic=通用助手（默认），"
                         "investigate=启用通用调查/故障定界过程协议，"
                         "fix=启用故障修改门禁与 Gerrit 交付协议"
                         "（会话级稳定配置，写入 system 前缀）")
    ap.add_argument("--validators", default=None, metavar="JSON|@文件",
                    help="结构化输出校验器链 JSON 数组（需配合 --output-schema）；"
                         "默认不启用")
    return ap.parse_args(argv)


def _line_buffer_stdio() -> None:
    """stdout 不是 tty（GUI/管道/tee）时 Python 默认块缓冲 8KB。

    症状：升权提示、整段工具输出都「卡住」不显示，看起来像 y 没生效。
    复用 user_prompt 的公共实现，强制行缓冲后每条 print 立刻可见。
    """
    ensure_line_buffered()


# ---------------------------------------------------------------------------
# 运行方式
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    _line_buffer_stdio()
    config.load_env()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "skills":
        return skill.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "schedule":
        from ..commands import schedule as schedule_cmd

        return schedule_cmd.main(raw_argv[1:])
    options = _parse_args(argv)
    if options.max_steps < 0:
        print("--max-steps 不能为负数（0 表示不限制）", file=sys.stderr)
        return 2
    if options.max_seconds < 0:
        print("--max-seconds 不能为负数（0 表示不限制）", file=sys.stderr)
        return 2
    # 0 也写入（表示不限制）；resume 同样沿用命令行预算。
    config.MAX_SECONDS = options.max_seconds
    if options.resume:
        return _resume(options)
    return _dispatch(options)


def _dispatch(options: argparse.Namespace) -> int:
    task = " ".join(options.task).strip()
    if options.chat:
        return _run_repl(options)
    if task:
        return _run_once(options, task)
    if options.once:
        return _run_once(options, prompts.DEMO_TASK)
    if not sys.stdin.isatty():
        print("没有给任务，且标准输入不是终端（无法交互）。", file=sys.stderr)
        print('  · 一次性任务：python3 agent.py "总结一下 core/isolation/policy.py"', file=sys.stderr)
        print("  · 跑内置演示：python3 agent.py --once", file=sys.stderr)
        return 2
    return _run_repl(options)


def _build_policy_from_args(options: argparse.Namespace, task: str = "") -> Policy | None:
    try:
        policy = build_policy(options.mode or "workspace-write", ro=options.ro,
                              rw=options.rw, hidden=options.hide)
        return apply_run_scope(policy, task)
    except ValueError as exc:
        print(f"策略构造失败：{exc}", file=sys.stderr)
        return None


def _open_mcp(options: argparse.Namespace, sess: session.Session | None = None):
    """按配置拉起 MCP 服务器。配置/启动失败只警告，不阻断主流程。"""
    if options.no_mcp:
        return mcp.McpRuntime({})
    try:
        servers = mcp.load_servers(options.mcp_config)
    except ValueError as exc:
        print(f"[mcp] 配置不可用，本次不接 MCP：{exc}", file=sys.stderr)
        return mcp.McpRuntime({})
    if not servers:
        return mcp.McpRuntime({})
    runtime = mcp.McpRuntime(servers, verbose=not options.quiet, session=sess)
    runtime.start()
    if runtime.errors:
        detail = "；".join(f"{name}（{err}）" for name, err in sorted(runtime.errors.items()))
        print(f"[mcp] 以下服务器没有启动：{detail}", file=sys.stderr)
    if runtime.connected():
        print(f"[mcp] 已连接 {len(runtime.connected())} 个服务器："
              f"{', '.join(runtime.connected())}")
    return runtime


def _cli_prompt_spec(options: argparse.Namespace) -> prompts.PromptSpec | None:
    """CLI 的 --task-mode 覆盖环境里的默认系统提示配置；未指定返回 None。"""
    raw = getattr(options, "task_mode", None)
    if raw is None:
        return None
    try:
        mode = prompts.normalize_task_mode(raw)
    except ValueError as exc:
        print(f"--task-mode 无效：{exc}", file=sys.stderr)
        return None
    base = prompts.PromptSpec.from_env()
    return prompts.PromptSpec(base=base.base, suffix=base.suffix,
                              task_mode=mode)


def _open_session(options: argparse.Namespace) -> session.Session | None:
    raw_schema = getattr(options, "output_schema", None)
    schema = _load_output_schema(options) if raw_schema is not None else None
    if raw_schema is not None and schema is None:
        return None
    ok, validators = _load_validators(options)
    if not ok:
        return None
    descriptor = AgentDescriptor.root(
        output_schema=schema, prompt=_cli_prompt_spec(options),
        validators=validators)
    try:
        log = (runlog.RunLog.create_at(options.log, agent=descriptor) if options.log
               else runlog.RunLog.create(config.LOG_DIR, agent=descriptor))
    except (FileExistsError, runlog.SessionBusyError, OSError) as exc:
        print(f"无法创建会话日志：{exc}", file=sys.stderr)
        return None
    return session.Session(log=log)


def _load_output_schema(options: argparse.Namespace) -> dict | None:
    raw = getattr(options, "output_schema", None)
    if raw is None:
        return None
    try:
        import json
        if raw.startswith("@"):
            text = Path(raw[1:]).read_text(encoding="utf-8")
        else:
            text = raw
        value = json.loads(text)
        json.dumps(value, ensure_ascii=False, allow_nan=False)
        validate_output_schema(value)
    except (OSError, ValueError) as exc:
        print(f"--output-schema 无效：{exc}", file=sys.stderr)
        return None
    return value


def _load_validators(
        options: argparse.Namespace) -> tuple[bool, list[dict] | None]:
    """加载 --validators；返回 (是否有效, validators)。"""
    raw = getattr(options, "validators", None)
    if raw is None:
        return True, None
    try:
        import json
        text = (Path(raw[1:]).read_text(encoding="utf-8")
                if raw.startswith("@") else raw)
        value = json.loads(text)
        json.dumps(value, ensure_ascii=False, allow_nan=False)
        return True, validators_mod.normalize_validators(
            value, label="validators")
    except (OSError, ValueError) as exc:
        print(f"--validators 无效：{exc}", file=sys.stderr)
        return False, None


def _run_repl(options: argparse.Namespace) -> int:
    if options.no_log:
        print("交互模式需要会话日志（历史靠日志逐轮回放）；去掉 --no-log，"
              "或改用一次性任务。", file=sys.stderr)
        return 2
    if not sys.stdin.isatty():
        print("交互模式需要终端；管道输入请改传任务参数。", file=sys.stderr)
        return 2
    policy = _build_policy_from_args(options)
    if policy is None:
        return 2
    sess = _open_session(options)
    if sess is None:
        return 2
    runtime = _open_mcp(options, sess)
    try:
        return chat.Chat(sess, policy, mcp=runtime, verbose=not options.quiet,
                         max_steps=options.max_steps,
                         prompt_spec=_cli_prompt_spec(options),
                         max_seconds=getattr(
                             options, "max_seconds", None)).serve_forever()
    finally:
        runtime.close()
        sess.close()


def _run_once(options: argparse.Namespace, task: str) -> int:
    policy = _build_policy_from_args(options, task)
    if policy is None:
        return 2
    sess = session.Session() if options.no_log else _open_session(options)
    if sess is None:
        return 2
    runtime = _open_mcp(options, sess)
    agents = AgentRuntime()
    ok, cli_validators = _load_validators(options)
    if not ok:
        runtime.close()
        return 2
    root = agents.create_root(session=sess)
    if options.no_log:
        cli_prompt = _cli_prompt_spec(options)
        if cli_validators is not None or cli_prompt is not None:
            descriptor = dataclasses.replace(
                root.descriptor,
                prompt=(cli_prompt if cli_prompt is not None
                        else root.descriptor.prompt),
                validators=(cli_validators if cli_validators is not None
                            else root.descriptor.validators),
            )
            root.descriptor = descriptor
            sess.agent = descriptor
    prompt_spec = root.descriptor.prompt or _cli_prompt_spec(options)
    agents.configure_dependencies(
        mcp=runtime, model_settings=root.descriptor.model,
        prompt_spec=prompt_spec, tool_scope=root.descriptor.tool_scope)
    try:
        with root.active():
            loop.run_turn(task, policy=policy, verbose=not options.quiet, turn_session=sess,
                          max_steps=options.max_steps,
                          max_seconds=getattr(options, "max_seconds", None),
                          mcp=runtime,
                          agents=agents, agent_id=root.agent_id,
                          inbox=root.inbox,
                          cancel_event=root.cancel_event,
                          model_settings=root.descriptor.model,
                          prompt_spec=prompt_spec,
                          tool_scope=root.descriptor.tool_scope,
                          output_schema=root.descriptor.output_schema,
                          validators=root.descriptor.validators)
    except TurnCancelled:
        print(console.ERR.paint("\n已中断（agent 请求中断）", YELLOW), file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print(console.ERR.paint("\n已中断（KeyboardInterrupt），可用 --resume 接着跑",
                                YELLOW), file=sys.stderr)
        sess.turn_end("aborted")
        return 130
    except Exception as exc:  # 任何异常都要留下可见的失败原因
        _report_failure(sess, exc)
        return 1
    finally:
        runtime.close()
        agents.close()
        sess.close()
    return 0


def _report_failure(sess: session.Session, exc: BaseException) -> None:
    error = f"{type(exc).__name__}: {exc}"
    print(console.ERR.paint(f"运行失败：{error}", RED), file=sys.stderr)
    sess.turn_end("error", error=error)
    if os.environ.get("AGENT_DEBUG"):
        import traceback

        traceback.print_exc()


# ---------------------------------------------------------------------------
# --resume
# ---------------------------------------------------------------------------


def _resolve_resume_path(target: str) -> Path | None:
    """--resume 的值：数字（1=最近一个会话）、会话目录、或具体文件路径。"""
    target = (target or "1").strip()
    path = Path(target)
    if path.exists():
        return path if path.is_file() else runlog.latest_session(path)
    try:
        n = int(target)
    except ValueError:
        return None
    sessions = runlog.list_root_sessions(config.LOG_DIR)
    return sessions[-n] if 1 <= n <= len(sessions) else None


def _resume(options: argparse.Namespace) -> int:
    """从会话文件恢复：load → 补收口事件 → 沿链 render → 新开 turn 续跑。"""
    path = _resolve_resume_path(options.resume)
    if path is None or not path.exists():
        print(f"[resume] 找不到会话：{options.resume}（可传 1=最近一个，或 .jsonl 路径）",
              file=sys.stderr)
        return 2
    try:
        log = runlog.RunLog.open(path)
    except (runlog.SessionBusyError, OSError) as exc:
        print(f"[resume] {exc}", file=sys.stderr)
        return 2
    try:
        return _resume_into(log, path, options)
    finally:
        log.close()


def _resume_into(log, path: Path, options: argparse.Namespace) -> int:
    resume_prompt = getattr(options, "resume_prompt", None)
    prompt_file = getattr(options, "resume_prompt_file", None)
    if prompt_file:
        try:
            resume_prompt = Path(prompt_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"[resume] 无法读取续跑提示文件：{exc}", file=sys.stderr)
            return 2
    if resume_prompt is not None:
        resume_prompt = resume_prompt.strip() or None
    events = session.load(path)
    all_turns = session.group_turns(events)
    if not all_turns:
        print(f"[resume] 日志里没有 turn/start，无法恢复：{path}", file=sys.stderr)
        return 2
    events = _repair_session(log, events)
    tip = session.group_turns(events)[-1]
    messages = session.render(events)
    task = _resume_task(events, tip, messages)
    mode = options.mode or session.effective_mode(events)
    _print_resume_summary(path, events, tip, mode, task)
    if session.is_turn_closed(messages) and not resume_prompt:
        return _report_already_complete(messages, session.last_turn_end(events))

    policy = _build_policy_for_mode(options, mode, task)
    if policy is None:
        return 2
    sess = session.Session(log=log, start_turn=tip.get("turn") or 0)
    sess.seed_history(events)   # 锚点恢复、校验都要看到前几个 turn 的事件
    if options.mode:
        sess.record_mode(options.mode, source="cli")
    runtime = _open_mcp(options, sess)
    agents = AgentRuntime()
    root = agents.create_root(session=sess)
    prompt_spec = _cli_prompt_spec(options) or root.descriptor.prompt
    ok, cli_validators = _load_validators(options)
    if not ok:
        runtime.close()
        return 2
    validators = (cli_validators if cli_validators is not None
                  else root.descriptor.validators)
    agents.configure_dependencies(
        mcp=runtime, model_settings=root.descriptor.model,
        prompt_spec=prompt_spec, tool_scope=root.descriptor.tool_scope)
    restored = runtime.restore(events)
    if restored:
        print(f"[mcp] 从日志恢复了 {restored} 个已加载的 MCP 工具")
    next_turn = (tip.get("turn") or 0) + 1
    budget = "不限制" if options.max_steps == 0 else f"{options.max_steps} 步"
    max_seconds = getattr(options, "max_seconds", None)
    wall = "不限制" if not max_seconds else f"{max_seconds:g}s"
    print(f"[resume] 新 turn #{next_turn}：step 从 1 数，步数预算 {budget} / 墙钟 {wall}"
          f"（resumed_from={tip['turn_id']}）")
    try:
        with root.active():
            loop.run_turn(messages=messages, task=task, resumed_from=tip["turn_id"],
                          policy=policy, verbose=not options.quiet, turn_session=sess,
                          max_steps=options.max_steps,
                          max_seconds=max_seconds, mcp=runtime,
                          agents=agents, agent_id=root.agent_id,
                          inbox=root.inbox,
                          cancel_event=root.cancel_event,
                          model_settings=root.descriptor.model,
                          prompt_spec=prompt_spec,
                          tool_scope=root.descriptor.tool_scope,
                          output_schema=root.descriptor.output_schema,
                          validators=validators,
                          resume_prompt=resume_prompt)
    except TurnCancelled:
        print(console.ERR.paint("\n已中断（agent 请求中断）", YELLOW), file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print(console.ERR.paint("\n已中断（KeyboardInterrupt）", YELLOW), file=sys.stderr)
        sess.turn_end("aborted")
        return 130
    except Exception as exc:
        _report_failure(sess, exc)
        return 1
    finally:
        runtime.close()
        agents.close()
    return 0


def _repair_session(log, events: list[dict]) -> list[dict]:
    """补收口事件并落盘：日志必须自身平衡，不能只靠 render 的临时占位。"""
    _recheck_interrupted_results(log, events)
    missing = session.calls_without_result(events)
    verdicts = _check_write_outcomes(events, missing)
    unknown = [call for call in missing
               if (call.get("tool_call_id") or "") not in verdicts]
    if unknown:
        names = sorted({event.get("name") or "?" for event in unknown})
        print(f"[resume] 注意：{len(unknown)} 个工具调用已派发但无结果"
              f"（{', '.join(names)}），可能已产生副作用。")
        print("         写文件类请先检查目标文件，再决定是否续跑。")
    recovered = session.repair_open_turn(events, verdicts=verdicts)
    if recovered:
        log.append_many(recovered)
        print(f"[resume] 已往日志补 {len(recovered)} 条收口事件（synthetic=true）")
        return events + recovered
    return events


def _recheck_interrupted_results(log, events: list[dict]) -> None:
    """中断时那条「未知」的 tool/result，恢复时再核一次现场并留一条 tool/verify。"""
    fingerprints = fingerprints_by_call(events)
    if not fingerprints:
        return
    checked = {e.get("call_id") for e in events if e.get("kind") == "tool/verify"}
    for event in events:
        if event.get("kind") != "tool/result" or event.get("aborted") != "unknown":
            continue
        call_id = event.get("tool_call_id") or ""
        if call_id in checked or call_id not in fingerprints:
            continue
        verdict, text = check_write_outcome(fingerprints[call_id])
        log.event("tool/verify", call_id=call_id, name=event.get("name") or "",
                  verdict=verdict, content=text)
        print(f"[resume] {text}")


def _check_write_outcomes(events: list[dict],
                          missing: list[dict]) -> dict[str, tuple[str, str]]:
    """拿 tool/intent 指纹和现场比对，把「可能已生效」变成确定的结论。

    只核对「已派发但没结果」的调用；有指纹才能核对，没有就只能维持占位文案。
    """
    fingerprints = fingerprints_by_call(events)
    if not fingerprints:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for call in missing:
        call_id = call.get("tool_call_id") or ""
        fingerprint = fingerprints.get(call_id)
        if not fingerprint:
            continue
        verdict, text = check_write_outcome(fingerprint)
        out[call_id] = (verdict, text)
        print(f"[resume] {text}")
    return out


def _resume_task(events: list[dict], tip: dict, messages: list[dict]) -> str:
    chain_turns = session.turn_chain(events, tip["turn_id"])
    if chain_turns and chain_turns[0]["task"]:
        return chain_turns[0]["task"]
    return messages[0].get("content") if messages else ""


def _print_resume_summary(path: Path, events: list[dict], tip: dict,
                          mode: str, task: str) -> None:
    all_turns = session.group_turns(events)
    chain_turns = session.turn_chain(events, tip["turn_id"])
    end = session.last_turn_end(events)
    print(f"[resume] 从 {path} 恢复 {len(session.render(events))} 条消息"
          f"（会话 {len(all_turns)} 个 turn，链 {len(chain_turns)} 个），模式 {mode}")
    print(f"[resume] 原始任务：{task}")
    if end:
        print(f"[resume] 上一 turn 结束：{end.get('reason')}"
              f"（steps={end.get('steps')}，steps_run={end.get('steps_run')}）")


def _report_already_complete(messages: list[dict], end: dict | None) -> int:
    answer = (messages[-1].get("content") or "").strip()
    if not end or end.get("reason") != "completed":
        print("[resume] 注意：消息已收口，但 turn/end 不是 completed"
              "（可能写完最终回答后进程才退出）。")
    console.heading("这个 turn 已经收口，无需恢复")
    print(answer)
    return 0


def _build_policy_for_mode(options: argparse.Namespace, mode: str, task: str = "") -> Policy | None:
    if options.max_steps < 0:
        print("--max-steps 不能为负数（0 表示不限制）", file=sys.stderr)
        return None
    try:
        policy = build_policy(mode, ro=options.ro, rw=options.rw, hidden=options.hide)
        return apply_run_scope(policy, task)
    except ValueError as exc:
        print(f"策略构造失败：{exc}", file=sys.stderr)
        return None
