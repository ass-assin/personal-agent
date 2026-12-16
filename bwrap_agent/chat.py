"""交互模式（REPL）：一轮一轮地提需求，历史靠事件日志回放。

设计要点：
  * 唯一真相是事件日志：每轮结束后 `messages = sess.render()`，进程内存只是缓存；
  * Ctrl+C 只打断当前轮：step 循环留下 step/end(aborted) + turn/end(aborted)，
    回到提示符继续，不丢已经跑完的工具结果；
  * 升权审批改走本 REPL 自己的输入流，避免和主提示符抢 stdin。
"""

from __future__ import annotations

from . import config, loop
from .core import escalation, tools
from .core.ask_user import AskRequest, AskResult, AskUserHandler, prompt_user
from .core.policy import MODES, Policy
from .skills import SkillRegistry, is_skill_name
from .session import session as session_mod
from .ui import console
from .ui.color import CYAN, DIM, GREEN, YELLOW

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
}


class InputReader:
    """统一从 stdin 读一行；有 readline 就记历史（方向键可翻）。"""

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
                 approve: loop.Approve | None = None,
                 ask_handler: AskUserHandler | None = None,
                 reader: InputReader | None = None,
                 tool_pipeline: tools.ToolPipeline | None = None):
        self.sess = sess
        self.policy = policy
        self.mcp = mcp
        self.verbose = verbose
        self.max_steps = config.MAX_STEPS if max_steps is None else max_steps
        self.reader = reader or InputReader()
        self._approve: loop.Approve = approve or escalation.ask_for_approval
        self._ask_handler: AskUserHandler | None = ask_handler
        self.tool_pipeline = tool_pipeline
        self.messages: list[dict] = sess.render()
        self._running = True

    # -- 对外入口 ------------------------------------------------------
    def serve_forever(self) -> int:
        self._print_banner()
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
        try:
            line = self.reader.read_line(self._prompt_text())
        except KeyboardInterrupt:
            print(console.paint("\n（输入已取消；/exit 或 Ctrl+D 退出）", DIM))
            return
        if line is None:
            print()
            self._running = False
            return
        text = line.strip()
        if not text:
            return
        if text.startswith("/"):
            self._handle_command(text)
        else:
            self._run_turn(text)

    # -- 一个 turn -----------------------------------------------------
    def _run_turn(self, text: str) -> None:
        self.sess.turn_start(text, mode=self.policy.mode,
                             resumed_from=self._latest_turn_id(),
                             record_input=True, max_steps=self.max_steps)
        self.messages = self.sess.render()
        runner = loop.TurnRunner(self.sess, self.policy, mcp=self.mcp,
                                 verbose=self.verbose,
                                 approve=self._ask_owner_to_approve,
                                 ask_handler=self._ask_user,
                                 max_steps=self.max_steps,
                                 tool_pipeline=self.tool_pipeline)
        try:
            runner.run(self.messages, task=text)
        except KeyboardInterrupt:
            self._close_turn_aborted()
        except Exception as exc:  # 单轮失败不该结束整个会话
            self._report_turn_failure(exc)
        finally:
            self.messages = self.sess.render()

    def _latest_turn_id(self) -> str | None:
        turn_rows = session_mod.group_turns(self.sess.events)
        return turn_rows[-1]["turn_id"] if turn_rows else None

    def _ask_owner_to_approve(self, req: escalation.EscalationRequest) -> bool:
        """把 REPL 的输入流交给审批，避免两处抢 stdin。"""
        return self._approve(req, read_line=self.reader.read_line)

    def _ask_user(self, req: AskRequest) -> AskResult:
        """把 REPL 的输入流交给结构化提问；外部注入的提问回调优先。"""
        if self._ask_handler is not None:
            return self._ask_handler(req)
        return prompt_user(req, read_line=self.reader.read_line)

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
        from .session import runlog

        try:
            log = runlog.RunLog.create(config.LOG_DIR)
        except OSError as exc:
            print(f"新建会话失败：{exc}（--log 指定的固定文件无法另开）")
            return
        old, self.sess = self.sess, session_mod.Session(log=log)
        self.messages = []
        old.close()
        print(console.paint(f"[chat] 已切换到新会话：{log.path}", DIM))

    def _remember(self, text: str) -> None:
        from .core.tools import memory_add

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
        self.sess.close()
        if self.sess.log.path:
            print(console.paint(f"[chat] 日志：{self.sess.log.path}", DIM))
