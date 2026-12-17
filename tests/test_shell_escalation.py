"""shell 升权与拒绝分类的测试。

三件事分开验：

  1. 内核拒绝被认出来（bash 的写由内核拦，fence 看不见，只能在执行后判定）；
  2. 认出来之后，模型带着 sandbox_permissions 重试同一条命令能被问、能批准；
  3. 不该被认成「拒绝」的东西不许被误判（grep 打的 "Permission denied"、
     可选隐藏模式下被 tmpfs 遮住的 $HOME 给的 ENOENT）。

运行：python3 -m tests.test_shell_escalation
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import loop
from bwrap_agent.core.isolation import escalation, sandbox
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy

ROOT = Path(__file__).resolve().parents[1]
DENIED = "[sandbox: file access denied"
HINT = "[sandbox: escalation available]"


def policy_for(work: Path, mode: str = "workspace-write"):
    return build_policy(mode, workdir=work, ro=(ROOT,))


def allow(_req) -> bool:
    return True


def deny(_req) -> bool:
    return False


class ShellDenialTest(unittest.TestCase):
    """内核拒绝 → 可升权的拒绝文案。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.policy = policy_for(self.work)

    def tearDown(self):
        self.tmp.cleanup()

    def test_kernel_denial_marker_first(self):
        text = tools.run_tool("run_shell",
                              {"command": "echo hi > /usr/local/agent-esc-probe.txt"},
                              self.policy, approve=deny)
        self.assertTrue(text.startswith(DENIED), text[:200])
        self.assertIn(escalation.KERNEL_DENIAL_FLAG, text)
        self.assertIn("read-only file system", text.lower())
        self.assertIn(HINT, text)
        self.assertEqual(loop._denial_kind(text), "kernel")
        self.assertTrue(loop._is_denial_reply(text))

    def test_plain_failure_is_not_denial(self):
        text = tools.run_tool("run_shell", {"command": "grep nomatch /etc/passwd"},
                              self.policy, approve=deny)
        self.assertFalse(text.startswith(DENIED), text[:200])
        self.assertIsNone(loop._denial_kind(text))

    def test_denial_survives_successful_trailing_command(self):
        """`sh` 只回报最后一条命令的退出码：写失败 + `echo done` → 退出码 0。

        这条路径曾经把拒绝埋掉（看不到升权提示，而且被当成成功）。
        """
        text = tools.run_tool(
            "run_shell",
            {"command": "echo hi > /usr/local/agent-esc-probe.txt; echo done"},
            self.policy, approve=deny)
        self.assertTrue(text.startswith(DENIED), text[:200])
        self.assertIn(escalation.KERNEL_DENIAL_FLAG, text)
        self.assertIn(HINT, text)
        self.assertEqual(loop._denial_kind(text), "kernel")
        self.assertTrue(loop._is_denial_reply(text))

    def test_readable_home_is_not_denial(self):
        text = tools.run_tool("run_shell", {"command": "cat ~/.bashrc"},
                              self.policy, approve=deny)
        self.assertFalse(text.startswith(DENIED), text[:200])
        self.assertIsNone(loop._denial_kind(text))

    def test_danger_mode_has_no_hint(self):
        policy = policy_for(self.work, "danger-full-access")
        text = sandbox.run_command("true", policy=policy).as_text()
        self.assertNotIn(HINT, text)
        self.assertEqual(escalation.wider_modes_for("danger-full-access"), ())


class ShellErrorSignalTest(unittest.TestCase):
    """管道失败不被吞掉；失败结果带主循环认得出的错误信号。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.policy = policy_for(self.work)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pipefail_upstream_failure_is_not_masked(self):
        result = sandbox.run_command("false | true", policy=self.policy)
        self.assertEqual(result.exit_code, 1)
        self.assertFalse(result.ok)
        self.assertTrue(result.as_text().startswith("错误："), result.as_text())

    def test_failure_text_is_recognized_by_loop(self):
        text = tools.run_tool("run_shell", {"command": "false"}, self.policy,
                              approve=deny)
        self.assertTrue(text.startswith("错误："), text[:200])
        self.assertTrue(loop._is_failed_reply(text))
        self.assertIsNotNone(loop._error_signature(text))

    def test_nonzero_exit_has_error_marker(self):
        result = sandbox.run_command("exit 7", policy=self.policy)
        self.assertEqual(result.exit_code, 7)
        self.assertFalse(result.ok)
        self.assertIn("错误：命令失败（退出码=7）", result.as_text())

    def test_head_sigpipe_is_not_treated_as_failure(self):
        result = sandbox.run_command("seq 1 200000 | head -1", policy=self.policy)
        self.assertTrue(result.ok, result.as_text())
        self.assertEqual(result.exit_code, 0)
        self.assertIn("1", result.output)
        self.assertFalse(result.as_text().startswith("错误："))


class ShellEscalationTest(unittest.TestCase):
    """拒绝之后的升权路径。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.policy = policy_for(self.work)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("AGENT_ALLOW_SHELL_DANGER", None)
        os.environ.pop("AGENT_APPROVAL", None)
        os.environ.pop("AGENT_APPROVAL_TIMEOUT", None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_denied_by_human(self):
        policy = policy_for(self.work, "read-only")
        text = tools.run_tool(
            "run_shell",
            {"command": f"echo hi > {self.work / 'esc.txt'}",
             "sandbox_permissions": "workspace-write",
             "justification": "需要在工作目录落盘一份结果"},
            policy, approve=deny)
        self.assertIn("escalation denied", text)
        self.assertEqual(loop._escalation_of(text), "denied")
        self.assertFalse((self.work / "esc.txt").exists())

    def test_granted_runs_once_and_keeps_mode(self):
        policy = policy_for(self.work, "read-only")
        target = self.work / "esc-ok.txt"
        text = tools.run_tool(
            "run_shell",
            {"command": f"echo hi > {target}",
             "sandbox_permissions": "workspace-write",
             "justification": "需要在工作目录落盘一份结果"},
            policy, approve=allow)
        self.assertEqual(loop._escalation_of(text), "granted", text[:300])
        self.assertTrue(target.exists(), text[:300])
        # 升权只对这一条命令有效：策略本身没变
        self.assertEqual(policy.mode, "read-only")

    def test_shell_danger_blocked_by_default(self):
        text = tools.run_tool(
            "run_shell",
            {"command": "true",
             "sandbox_permissions": "danger-full-access",
             "justification": "需要在沙箱外执行一条命令"},
            self.policy, approve=allow)
        self.assertIn("escalation denied", text)
        self.assertIn(escalation.SHELL_DANGER_ENV, text)

    def test_shell_danger_allowed_with_env(self):
        os.environ[escalation.SHELL_DANGER_ENV] = "1"
        target = Path(tempfile.gettempdir()) / f"agent-esc-{os.getpid()}.txt"
        try:
            text = tools.run_tool(
                "run_shell",
                {"command": f"echo hi > {target}",
                 "sandbox_permissions": "danger-full-access",
                 "justification": "需要在沙箱外验证宿主行为"},
                self.policy, approve=allow)
            self.assertEqual(loop._escalation_of(text), "granted", text[:300])
            self.assertTrue(target.exists())
        finally:
            target.unlink(missing_ok=True)


class EscalationArgumentTest(unittest.TestCase):
    """升权字段本身的校验，全部在动手之前。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.policy = policy_for(self.work)
        (self.work / "a.txt").write_text("hi\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_downgrade_is_invalid(self):
        text = tools.run_tool(
            "run_shell",
            {"command": "true", "sandbox_permissions": "read-only",
             "justification": "想降权执行这条命令"},
            self.policy, approve=allow)
        self.assertIn("escalation invalid", text)

    def test_short_justification_is_invalid(self):
        text = tools.run_tool(
            "run_shell",
            {"command": "true", "sandbox_permissions": "danger-full-access",
             "justification": "急"},
            self.policy, approve=allow)
        self.assertIn("escalation invalid", text)

    def test_justification_only_is_ignored(self):
        text = tools.run_tool(
            "read_file",
            {"path": str(self.work / "a.txt"), "justification": "只想看看这个文件"},
            self.policy, approve=allow)
        self.assertIn("escalation ignored", text)
        self.assertIn("两个字段一起给", text)
        self.assertIn("hi", text)

    def test_allowed_call_with_request_is_ignored(self):
        text = tools.run_tool(
            "read_file",
            {"path": str(self.work / "a.txt"), "sandbox_permissions": "workspace-write",
             "justification": "读这个文件应该本来就被允许"},
            self.policy, approve=allow)
        self.assertTrue(text.startswith("[sandbox: escalation ignored]"), text[:200])
        self.assertIn("hi", text)

    def test_fence_denial_still_escalates(self):
        outside = Path.home() / "esc-outside.txt"
        text = tools.run_tool(
            "write_file",
            {"path": str(outside), "content": "x",
             "sandbox_permissions": "danger-full-access",
             "justification": "需要把结果写到工作目录之外的位置"},
            self.policy, approve=deny)
        self.assertIn("escalation denied", text)
        self.assertIn("不在可写范围内", text)

    def test_permission_denial_escalates(self):
        policy = policy_for(self.work, "read-only")
        text = tools.run_tool(
            "write_file",
            {"path": str(self.work / "b.txt"), "content": "x",
             "sandbox_permissions": "workspace-write",
             "justification": "只读模式下需要写一个结论文件"},
            policy, approve=allow)
        self.assertEqual(loop._escalation_of(text), "granted", text[:300])
        self.assertTrue((self.work / "b.txt").exists())


class DenialKindTest(unittest.TestCase):
    """四类结果的分类表：审计字段就是靠它填的。"""

    def test_classification(self):
        cases = [
            ("[sandbox: file access denied under workspace-write mode]\n路径 x 不在可写范围内",
             "fence", None),
            (escalation.render_kernel_denial("echo x > /usr/x", "Read-only file system",
                                             "workspace-write"), "kernel", None),
            ("[sandbox: file access denied under read-only mode]\n当前模式 read-only 未授予 write 权限",
             "fence", None),
            ("[sandbox: escalation denied] 用户拒绝了这次升权（read-only → workspace-write）",
             "escalation", "denied"),
            ("[sandbox: escalation granted] run_shell 以 workspace-write 执行一次（仅本次）\nhi",
             None, "granted"),
            ("[sandbox: escalation ignored] read_file 本次没有被拒", None, "ignored"),
            ("[sandbox: escalation invalid] justification 太短", None, "invalid"),
            ("普通输出", None, None),
        ]
        for text, denial, esc_kind in cases:
            with self.subTest(text=text[:40]):
                self.assertEqual(loop._denial_kind(text), denial)
                self.assertEqual(loop._escalation_of(text), esc_kind)


if __name__ == "__main__":
    unittest.main(verbosity=2)
