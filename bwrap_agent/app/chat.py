"""交互模式（REPL）：一轮一轮地提需求，历史靠事件日志回放。

设计要点：
  * 唯一真相是事件日志：每轮结束后 `messages = sess.render()`，进程内存只是缓存；
  * Ctrl+C 只打断当前轮：step 循环留下 step/end(aborted) + turn/end(aborted)，
    回到提示符继续，不丢已经跑完的工具结果；
  * 升权审批改走本 REPL 自己的输入流，避免和主提示符抢 stdin。
"""

from __future__ import annotations

import queue
import threading
from collections import deque

from .. import config, loop
from ..core import tools
from ..core.isolation import escalation
from ..core.interaction.inbox import AgentInbox, InboxMessage, render_inbox_content
from ..core.runtime.jobs import job_notification_message
from ..core.runtime import validators as validators_mod
from ..core.runtime.runtime import AgentHandle, AgentRuntime
from ..core.interaction.ask_user import AskRequest, AskResult, AskUserHandler, prompt_user
from ..core.isolation.policy import MODES, Policy
from ..llm.prompts import PromptSpec
from ..skills import SkillRegistry, is_skill_name
from ..config.settings import ModelSettings, RunConfig
from ..session import session as session_mod
from ..ui import console
from ..ui.color import CYAN, DIM, GREEN, YELLOW

COMMANDS = {
    "/help": "列出所有命令",
    "/exit": "退出（也可以按 Ctrl+D）",
    "/new": "结束当前会话日志，另开一个新会话",
    "/log": "打印当前会话日志路径",
    "/stats": "本轮会话的轮数/步数/工具调用数",
    "/compact": "看看上下文折叠发生过几次、省了多少",
    "/mode [名称]": f"查看或切换沙箱模式（{', '.join(MODES)}）",
    "/remember <内容>": "把这句写进长期记忆（memory/MEMORY.md），下次运行自动带上",
    "/skills": "列出当前可用技能（含仅用户直接调用的技能）",
    "/jobs": "列出当前会话的后台任务",
    "/kill <job_id>": "终止指定的后台任务",
    "/schedule": "列出定时任务",
}


class InputReader:
    """统一从 stdin 读一行；有 readline 就记历史（方向键可翻）。"""

    supports_background = True

    def __init__(self) -> None:
        self._readline = None
        try:
            import readline  # noqa: F401  （import 本身即启用历史/编辑）
        except ImportError:  # Windows / 精简环境
            return
        self._readline = readline

    def read_line(self, prompt: str) -> str | None:
        """返回一行（不含换行）；EOF 返回 None。Ctrl+C 抛给调用方处理。"""
        try:
            line = input(prompt)
        except EOFError:
            return None
        if line and self._readline is not None:
            self._readline.add_history(line)
        return line


class Chat:
    """把「输入 → 一个 turn → 回放历史」串起来的循环。"""

    def __init__(self, sess: session_mod.Session, policy: Policy, *,
                 mcp=None,
                 verbose: bool = True,
                 max_steps: int | None = None,
                 max_seconds: float | None = None,
                 approve: loop.Approve | None = None,
                 ask_handler: AskUserHandler | None = None,
                 reader: InputReader | None = None,
                 tool_scope: tools.ToolScope | None = None,
                 tool_pipeline: tools.ToolPipeline | None = None,
                 run_config: RunConfig | None = None,
                 model_settings: ModelSettings | None = None,
                 prompt_spec: PromptSpec | None = None,
                 validators: list[dict] | None = None,
                 inbox: AgentInbox | None = None,
                 agents: AgentRuntime | None = None):
        self.sess = sess
        self.policy = policy
        self.mcp = mcp
        self.verbose = verbose
        self.run_config = run_config
        self.model_settings = model_settings
        self.prompt_spec = prompt_spec
        default_max_steps = (
            run_config.max_steps if run_config is not None else config.MAX_STEPS
        )
        self.max_steps = default_max_steps if max_steps is None else max_steps
        default_max_seconds = (
            run_config.max_seconds if run_config is not None else config.MAX_SECONDS
        )
        self.max_seconds = (
            default_max_seconds if max_seconds is None else max_seconds)
        self.tool_scope = tool_scope
        self.reader = reader or InputReader()
        self._approve: loop.Approve = approve or escalation.ask_for_approval
        self._ask_handler: AskUserHandler | None = ask_handler
        self.tool_pipeline = tool_pipeline
        self.messages: list[dict] = sess.render()
        self._running = True
        self._background_input = bool(getattr(self.reader, "supports_background", False))
        self._input_cond = threading.Condition()
        self.inbox = inbox if inbox is not None else AgentInbox()
        self._owns_agents = agents is None
        self.agents = agents if agents is not None else AgentRuntime()
        self.root: AgentHandle = self._bind_root()
        root_desc = self.root.descriptor
        if self.model_settings is None:
            self.model_settings = root_desc.model
        if self.prompt_spec is None:
            self.prompt_spec = root_desc.prompt
        raw_validators = (validators if validators is not None
                          else root_desc.validators)
        self.validators = validators_mod.normalize_validators(
            raw_validators, label="validators")
        if self.tool_scope is None:
            self.tool_scope = root_desc.tool_scope
        self.agents.configure_dependencies(
            mcp=self.mcp,
            tool_pipeline=self.tool_pipeline,
            tool_scope=self.tool_scope,
            run_config=self.run_config,
            model_settings=self.model_settings,
            prompt_spec=self.prompt_spec,
            approve=self._ask_owner_to_approve,
            ask_handler=self._ask_user,
        )
        self._prompt_waiters: deque[queue.Queue[str | None]] = deque()
        self._eof = False
        self._turn_running = False
        self._pump_started = False

    def _bind_root(self) -> AgentHandle:
        """把当前会话注册成 runtime 的 root agent。"""
        for handle in self.agents.list():
            if handle.session is self.sess:
                self.inbox = handle.inbox
                return handle
        return self.agents.create_root(session=self.sess, inbox=self.inbox)

    # -- 对外入口 ------------------------------------------------------
    def serve_forever(self) -> int:
        self._print_banner()
        self._start_input_pump()
        try:
            while self.is_running:
                self._handle_one_input()
        except KeyboardInterrupt:
            print()
        finally:
            self._close_session()
        return 0

    @property
    def is_running(self) -> bool:
        return self._running

    def _handle_one_input(self) -> None:
        if not self._background_input:
            self._enqueue_job_notifications()
        try:
            line = self._read_idle_line(self._prompt_text())
        except KeyboardInterrupt:
            print(console.paint("\n（输入已取消；/exit 或 Ctrl+D 退出）", DIM))
            return
        if line is None:
            print()
            self._running = False
            return
        if isinstance(line, InboxMessage):
            text = render_inbox_content(line).strip()
            if not text:
                return
            if text.startswith("/"):
                self.inbox.commit([line])
                self._handle_command(text)
            else:
                self._run_turn(text, inbox_message=line)
            return
        text = line.strip()
        if not text:
            return
        if text.startswith("/"):
            self._handle_command(text)
        else:
            self._run_turn(text)

    # -- 一个 turn -----------------------------------------------------
    def _enqueue_job_notifications(self) -> int:
        """把已完成的后台任务通知放入本 agent 的统一收件箱。"""
        registry = self.sess.existing_jobs()
        if registry is None:
            return 0
        notes = registry.drain_notifications()
        for note in notes:
            self.inbox.put(job_notification_message(note))
        return len(notes)

    def _enqueue_scheduler_notices(self) -> int:
        """把 scheduler spool 里的定时消息放进本会话收件箱。"""
        from ..scheduler.delivery import drain_for_session

        try:
            return drain_for_session(self.sess, self.inbox)
        except Exception as exc:
            if self.verbose:
                print(console.paint(f"[schedule] 读取投递箱失败：{exc}", YELLOW))
            return 0

    def _run_turn(self, text: str, *,
                  inbox_message: InboxMessage | None = None) -> None:
        self._begin_turn_input()
        try:
            if inbox_message is not None:
                # 先 claim 再写 user 事件；确认事件落盘后才 commit。
                try:
                    self.sess.turn_start(
                        text, mode=self.policy.mode,
                        resumed_from=self._latest_turn_id(),
                        record_input=False, max_steps=self.max_steps)
                    self.sess.user(
                        text,
                        sender=inbox_message.sender,
                        message_kind=inbox_message.kind,
                        source_type=inbox_message.source_type,
                        message_id=inbox_message.message_id,
                        raw_content=inbox_message.text,
                        metadata=inbox_message.metadata,
                    )
                except BaseException:
                    self.inbox.release([inbox_message])
                    raise
                self.inbox.commit([inbox_message])
            else:
                self.sess.turn_start(text, mode=self.policy.mode,
                                     resumed_from=self._latest_turn_id(),
                                     record_input=True,
                                     max_steps=self.max_steps)
            self.messages = self.sess.render()
            try:
                with self.root.active():
                    self._make_runner().run(self.messages, task=text)
            except KeyboardInterrupt:
                self._close_turn_aborted()
            except Exception as exc:  # 单轮失败不该结束整个会话
                self._report_turn_failure(exc)
        finally:
            self._end_turn_input()
            self.messages = self.sess.render()

    def _make_runner(self) -> loop.TurnRunner:
        return loop.TurnRunner(
            self.sess, self.policy, mcp=self.mcp,
            verbose=self.verbose,
            approve=self._ask_owner_to_approve,
            ask_handler=self._ask_user,
            max_steps=self.max_steps,
            max_seconds=self.max_seconds,
            agents=self.agents,
            agent_id=self.root.agent_id,
            inbox=self.inbox,
            cancel_event=self.root.cancel_event,
            tool_scope=self.tool_scope,
            tool_pipeline=self.tool_pipeline,
            run_config=self.run_config,
            model_settings=self.model_settings,
            prompt_spec=self.prompt_spec,
            output_schema=self.root.descriptor.output_schema,
            validators=self.validators)

    def _latest_turn_id(self) -> str | None:
        turn_rows = session_mod.group_turns(self.sess.events)
        return turn_rows[-1]["turn_id"] if turn_rows else None

    def _ask_owner_to_approve(self, req: escalation.EscalationRequest) -> bool:
        """把 REPL 的输入流交给审批，避免两处抢 stdin。"""
        return self._approve(req, read_line=self._read_prompt_line)

    def _ask_user(self, req: AskRequest) -> AskResult:
        """把 REPL 的输入流交给结构化提问；外部注入的提问回调优先。"""
        if self._ask_handler is not None:
            return self._ask_handler(req)
        return prompt_user(req, read_line=self._read_prompt_line)

    # -- 后台输入（运行中普通文本排队，下一步开头注入）-----------------
    def _start_input_pump(self) -> None:
        if not self._background_input or self._pump_started:
            return
        self._pump_started = True
        threading.Thread(target=self._pump_input, name="chat-stdin",
                         daemon=True).start()

    def _pump_input(self) -> None:
        """唯一读取 stdin 的后台线程；普通文本排队，提问/审批行单独交付。"""
        while self._running:
            try:
                raw = self.reader.read_line("")
            except KeyboardInterrupt:
                continue
            except Exception:
                raw = None
            if raw is None:
                with self._input_cond:
                    self._eof = True
                    while self._prompt_waiters:
                        self._prompt_waiters.popleft().put(None)
                    self._input_cond.notify_all()
                return
            if not self._running:
                return
            self._route_input(raw)

    def _route_input(self, raw: str) -> None:
        text = raw.strip()
        notice = ""
        with self._input_cond:
            # 有人在等升权，ask_user
            if self._prompt_waiters:
                self._prompt_waiters.popleft().put(raw)
                return
            if self._turn_running:
                # steering，转向消息
                if not text:
                    return
                if text.startswith("/"):
                    notice = f"[chat] 运行中只支持普通文本排队，命令请在轮次结束后输入：{text}"
                else:
                    self.inbox.put(InboxMessage(
                        text=text, kind="steer", sender="user",
                        source_type="chat"))
                    notice = "[chat] 已排队，将在下一步开始前注入"
            else:
                if not text:
                    return
                # 空闲状态，下一轮
                self.inbox.put(InboxMessage(
                    text=raw, kind="user", sender="user",
                    source_type="chat"))
                self._input_cond.notify_all()
                return
        if notice:
            print(console.paint(notice, DIM), flush=True)

    def _read_idle_line(self, prompt: str) -> InboxMessage | str | object | None:
        if not self._background_input:
            queued = self.inbox.claim_queued()
            if queued is not None:
                return queued
            self._enqueue_job_notifications()
            self._enqueue_scheduler_notices()
            queued = self.inbox.claim_queued()
            if queued is not None:
                return queued
            return self.reader.read_line(prompt)
        # 用户已排队的输入优先于后台任务通知；真正空闲时才自动唤醒通知 turn。
        with self._input_cond:
            queued = self.inbox.claim_queued()
            if queued is not None:
                return queued
            if self._eof:
                return None
        self._enqueue_job_notifications()
        self._enqueue_scheduler_notices()
        queued = self.inbox.claim_queued()
        if queued is not None:
            return queued
        print(prompt, end="", flush=True)
        while True:
            with self._input_cond:
                queued = self.inbox.claim_queued()
                if queued is not None:
                    return queued
                if self._eof:
                    return None
            self._enqueue_job_notifications()
            self._enqueue_scheduler_notices()
            queued = self.inbox.claim_queued()
            if queued is not None:
                return queued
            with self._input_cond:
                if self.inbox.has_queued or self._eof:
                    continue
                self._input_cond.wait(timeout=0.1)

    def _read_prompt_line(self, prompt: str) -> str | None:
        """审批/结构化提问读一行：主线程显示 prompt，后台线程交付终端的行。"""
        if not self._background_input:
            return self.reader.read_line(prompt)
        waiter: queue.Queue[str | None] = queue.Queue()
        with self._input_cond:
            if self._eof:
                return None
            self._prompt_waiters.append(waiter)
        print(prompt, end="", flush=True)
        try:
            return waiter.get()
        finally:
            with self._input_cond:
                try:
                    self._prompt_waiters.remove(waiter)
                except ValueError:
                    pass

    def _begin_turn_input(self) -> None:
        with self._input_cond:
            self._turn_running = True

    def _end_turn_input(self) -> None:
        with self._input_cond:
            self._turn_running = False
            # 本轮已经结束时还没注入的补充，不能丢，也不能塞进已收口的历史；
            # 留作下一条输入，保证每条输入最终都能被读到。
            self.inbox.requeue_steering()
            self._input_cond.notify_all()

    @property
    def _steering(self) -> list[InboxMessage]:
        """兼容旧测试/调用方：暴露尚未注入的 steer 消息。"""
        return self.inbox.peek_steering()

    def _take_steering(self) -> list[str]:
        """兼容旧的字符串回调接口。"""
        if not self._background_input:
            return []
        return [message.text for message in self.inbox.claim_steering()]

    def _close_turn_aborted(self) -> None:
        print()
        if not self._is_turn_closed():
            self.sess.turn_end("aborted")
        print(console.paint(
            "[中断] 本轮已停止（日志标为 aborted），输入下一个需求即可继续。", YELLOW))

    def _is_turn_closed(self) -> bool:
        return any(event.get("kind") == "turn/end" and event.get("turn") == self.sess.turn_no
                   for event in self.sess.events)

    def _report_turn_failure(self, exc: BaseException) -> None:
        error = f"{type(exc).__name__}: {exc}"
        print(console.paint(f"[失败] 本轮出错：{error}", YELLOW))
        if not self._is_turn_closed():
            self.sess.turn_end("error", error=error)

    # -- 命令 ----------------------------------------------------------
    def _handle_command(self, text: str) -> None:
        name, _, arg = text[1:].partition(" ")
        name = name.strip().lower()
        if name in ("exit", "quit", "q"):
            self._running = False
            return
        handler = {
            "help": self._show_help,
            "new": self._start_new_session,
            "log": self._show_log_path,
            "stats": self._show_session_stats,
            "compact": self._show_compaction_stats,
            "mode": lambda: self._switch_mode(arg.strip()),
            "remember": lambda: self._remember(arg.strip()),
            "skills": self._show_skills,
            "jobs": self._show_jobs,
            "kill": lambda: self._kill_job(arg.strip()),
            "schedule": self._show_schedules,
        }.get(name)
        if handler is None:
            if is_skill_name(name):
                skill = SkillRegistry(self.policy).resolve(
                    name, self.policy, for_model=False)
                if skill is not None:
                    self._run_turn(text)
                    return
            print(f"未知命令 /{name}；输入 /help 看可用命令")
            return
        handler()

    def _show_help(self) -> None:
        print(console.paint("可用命令：", GREEN))
        for word, desc in COMMANDS.items():
            print(f"  {word:<18} {desc}")

    def _start_new_session(self) -> None:
        from ..session import runlog

        try:
            log = runlog.RunLog.create(config.LOG_DIR)
        except OSError as exc:
            print(f"新建会话失败：{exc}（--log 指定的固定文件无法另开）")
            return
        try:
            self.agents.dispose(self.root.agent_id, recursive=True)
        except Exception as exc:
            print(f"结束旧 agent 失败：{exc}")
        old, self.sess = self.sess, session_mod.Session(log=log)
        self.messages = []
        self.root = self._bind_root()
        old.close()
        print(console.paint(f"[chat] 已切换到新会话：{log.path}", DIM))

    def _remember(self, text: str) -> None:
        from ..core.tools import memory_add

        if not text:
            print("用法：/remember 用一句话写下要长期记住的结论")
            return
        before = self.policy
        result = memory_add(before, text)
        print(result if result.startswith("已记住") else console.paint(result, YELLOW))
        if result.startswith("已记住"):
            self.sess.event("memory_write", text=text, source="command")

    def _show_skills(self) -> None:
        snap = SkillRegistry(self.policy).snapshot(self.policy)
        if not snap.skills:
            status = "（发现不完整）" if snap.incomplete else ""
            print(f"当前没有可用技能。{status}")
            for warning in snap.warnings:
                print(console.paint(f"  警告：{warning}", YELLOW))
            return
        print(console.paint(
            f"可用技能： revision={snap.revision[:12] if snap.revision else '-'}",
            GREEN))
        for skill in snap.skills:
            tags = [skill.source or "unknown"]
            if not skill.model_invocable:
                tags.append("仅用户调用")
            if not skill.user_invocable:
                tags.append("仅模型调用")
            description = skill.description.replace("\n", " ")
            print(f"  {skill.name:<24} {description}")
            print(console.paint(f"      [{', '.join(tags)}]", DIM))
        if snap.warnings:
            print(console.paint(f"（有 {len(snap.warnings)} 个技能无法确认）", YELLOW))
        if snap.incomplete:
            print(console.paint("（技能发现不完整，详见 skills sources / validate）", YELLOW))

    def _show_jobs(self) -> None:
        registry = self.sess.existing_jobs()
        if registry is None:
            print("[后台任务] 没有任务。用 job_start 起一条命令。")
            return
        print(registry.render_jobs())

    def _show_schedules(self) -> None:
        from ..scheduler.store import SchedulerStore

        try:
            tasks = SchedulerStore().list_tasks()
        except Exception as exc:
            print(f"[schedule] 读取任务失败：{exc}")
            return
        if not tasks:
            print("[schedule] 没有定时任务。")
            return
        for task in tasks:
            state = "enabled" if task.get("enabled") else "disabled"
            target = task.get("target", "session")
            sid = task.get("session_id")
            target_text = f"{target}({sid})" if sid else target
            print(
                f"  {task.get('schedule_id')}  [{state}]  {target_text}  "
                f"next={task.get('next_run_at') or '-'}  "
                f"last={task.get('last_status') or '-'}  {task.get('title')}"
            )

    def _kill_job(self, job_id: str) -> None:
        if not job_id:
            print("用法：/kill <job_id>")
            return
        registry = self.sess.existing_jobs()
        if registry is None:
            print("[后台任务] 没有任务。")
            return
        job = registry.get(job_id)
        if job is None:
            print(f"没有 job {job_id}（现有："
                  f"{', '.join(item.job_id for item in registry.all()) or '无'}）")
            return
        print(registry.kill(job))
        self.sess.event("job/kill", job_id=job.job_id, result="command")

    def _show_log_path(self) -> None:
        path = self.sess.log.path
        print(f"[chat] 会话日志：{path}" if path else "[chat] 未写日志")
        print(console.paint("       复盘：python3 logview.py --json <文件>", DIM))

    def _show_session_stats(self) -> None:
        events = self.sess.events
        turn_rows = session_mod.group_turns(events)
        steps = sum(1 for event in events if event.get("kind") == "step/start")
        tools = sum(1 for event in events if event.get("kind") == "tool/result")
        print(f"[chat] {len(turn_rows)} 轮 / {steps} 步 / {tools} 次工具调用 / "
              f"{len(self.messages)} 条消息")
        if turn_rows:
            last = turn_rows[-1]
            last_steps = sum(1 for event in last["events"] if event.get("kind") == "step/start")
            print(console.paint(f"       最近一轮 {last['turn_id']}：{last_steps} 步", DIM))

    def _show_compaction_stats(self) -> None:
        events = self.sess.events
        folds = [event for event in events if event.get("kind") == "compaction"]
        skips = [event for event in events if event.get("kind") == "compaction_skipped"]
        print(f"[chat] 折叠 {len(folds)} 次，放弃 {len(skips)} 次")
        for event in folds:
            print(f"  turn#{event.get('turn')} step{event.get('at_step')}: "
                  f"折 {event.get('dropped')} 条，{event.get('before_tokens')} → "
                  f"{event.get('after_tokens')} tokens")

    def _switch_mode(self, name: str) -> None:
        if not name:
            print(f"当前模式：{self.policy.mode}；可切换：{', '.join(MODES)}")
            return
        if name not in MODES:
            print(f"没有这个模式：{name}（可选 {', '.join(MODES)}）")
            return
        self.sess.record_mode(name, source="user")
        self.policy = self.policy.with_mode(name)  # type: ignore[arg-type]
        print(console.paint(f"[chat] 模式已切换为 {name}（下一轮生效）", CYAN))

    # -- 界面 ----------------------------------------------------------
    def _prompt_text(self) -> str:
        return console.paint(f"[{self.policy.mode}] › ", CYAN)

    def _print_banner(self) -> None:
        console.rule()
        print(console.paint("交互模式", GREEN) + console.paint(
            "（Ctrl+C 打断当前轮，Ctrl+D 或 /exit 退出；/help 看命令）", DIM))
        print(f"策略：{self.policy.describe()}")
        print(f"任务：已恢复 {len(self.messages)} 条历史消息" if self.messages
              else "任务：新的会话，等待你的第一条需求")
        console.rule()

    def _close_session(self) -> None:
        missing = session_mod.repair_open_turn(self.sess.events)
        if missing:
            self.sess.log.append_many(missing)
            print(console.paint(f"[chat] 补齐 {len(missing)} 条收口事件", DIM))
        try:
            if self._owns_agents:
                self.agents.close()
            else:
                self.agents.dispose(self.root.agent_id, recursive=True)
        except Exception:
            pass
        self.sess.close()
        if self.sess.log.path:
            print(console.paint(f"[chat] 日志：{self.sess.log.path}", DIM))
