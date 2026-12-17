"""MCP 接入的离线测试：不需要网络、不需要 bwrap，但会拉起一个真的子进程。

覆盖四层：
  1. 配置解析（缺文件、字段类型、enabled:false、环境变量清洗）；
  2. 名字映射与 schema 转换（前缀、必填参数、目录文本）；
  3. 运行时（启动 → 加载 → 调用 → 大结果落盘 → restore → close）；
  4. 循环接线（加载后的下一步，工具数组里真的多出那个工具）。

运行：python3 -m tests.test_mcp
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import config, loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.mcp import catalog, config as mcp_config, runtime as mcp_runtime
from bwrap_agent.session.session import Session

ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = Path(__file__).resolve().parent / "fake_mcp_server.py"


def fake_server_config(log_path: Path | None = None) -> mcp_config.ServerConfig:
    env = {"MCP_FAKE_LOG": str(log_path)} if log_path else {}
    return mcp_config.ServerConfig(name="fake", command=sys.executable,
                                   args=(str(FAKE_SERVER),), env=env)


def ws_policy():
    return build_policy("workspace-write")


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "mcp.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_means_no_servers(self):
        self.assertEqual(mcp_config.load_servers(self.path), {})

    def test_parse_and_skip_disabled(self):
        self.path.write_text(json.dumps({"servers": {
            "fake": {"command": sys.executable, "args": [str(FAKE_SERVER)],
                     "env": {"A": "1"}},
            "off": {"command": "x", "enabled": False},
        }}), encoding="utf-8")
        servers = mcp_config.load_servers(self.path)
        self.assertEqual(sorted(servers), ["fake"])
        self.assertEqual(servers["fake"].args, (str(FAKE_SERVER),))
        self.assertEqual(servers["fake"].env, {"A": "1"})

    def test_bad_field_names_the_server(self):
        self.path.write_text(json.dumps({"servers": {"fake": {"command": "x", "args": "no"}}}),
                             encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            mcp_config.load_servers(self.path)
        self.assertIn("servers.fake.args", str(caught.exception))

    def test_env_placeholder_from_environment(self):
        self.path.write_text(json.dumps({"servers": {"fake": {
            "command": sys.executable,
            "env": {"CURRENT_EMP_NO": "${MY_EMP_NO}"},
        }}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"MY_EMP_NO": "12345"}, clear=False):
            servers = mcp_config.load_servers(self.path)
        self.assertEqual(servers["fake"].env["CURRENT_EMP_NO"], "12345")

    def test_icenter_emp_no_placeholder_reads_user_config(self):
        home = Path(self.tmp.name)
        icenter = home / ".config/iCenter/electron/GlobalUserConfig.ini"
        icenter.parent.mkdir(parents=True)
        icenter.write_text("[Normal]\ncsNormal_UserID=67890\n", encoding="utf-8")
        self.path.write_text(json.dumps({"servers": {"fake": {
            "command": sys.executable,
            "env": {"CURRENT_EMP_NO": "${ICENTER_EMP_NO}", "coclaw_empno": "${ICENTER_EMP_NO}"},
        }}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            os.environ.pop("ICENTER_EMP_NO", None)
            servers = mcp_config.load_servers(self.path)
        self.assertEqual(servers["fake"].env["CURRENT_EMP_NO"], "67890")
        self.assertEqual(servers["fake"].env["coclaw_empno"], "67890")

    def test_edw_token_placeholder_reads_edw_config(self):
        home = Path(self.tmp.name)
        edw = home / ".edw/config.json"
        edw.parent.mkdir(parents=True)
        edw.write_text(json.dumps({
            "environment_variables": {"coclaw_empno": "67890", "coclaw_token": "abc123"},
        }), encoding="utf-8")
        self.path.write_text(json.dumps({"servers": {"fake": {
            "command": sys.executable,
            "env": {"coclaw_token": "${EDW_TOKEN}"},
        }}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            os.environ.pop("EDW_TOKEN", None)
            servers = mcp_config.load_servers(self.path)
        self.assertEqual(servers["fake"].env["coclaw_token"], "abc123")

    def test_unresolved_placeholder_is_reported(self):
        self.path.write_text(json.dumps({"servers": {"fake": {
            "command": sys.executable,
            "env": {"CURRENT_EMP_NO": "${NO_SUCH_VAR}"},
        }}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_SUCH_VAR", None)
            with self.assertRaises(ValueError) as caught:
                mcp_config.load_servers(self.path)
        self.assertIn("${NO_SUCH_VAR}", str(caught.exception))

    def test_child_env_scrubs_secrets(self):
        with mock.patch.dict(os.environ, {"MY_API_KEY": "k", "DSH_MODE": "x",
                                          "SAFE_FLAG": "1"}, clear=False):
            env = fake_server_config().child_env()
        self.assertNotIn("MY_API_KEY", env)
        self.assertNotIn("DSH_MODE", env)
        self.assertEqual(env.get("SAFE_FLAG"), "1")

    def test_child_env_drops_bracketed_no_proxy_hosts(self):
        with mock.patch.dict(os.environ, {"no_proxy": "localhost,[::1],10.1.2.3",
                                          "NO_PROXY": "localhost,[::1]"}, clear=False):
            env = fake_server_config().child_env()
        self.assertEqual(env["no_proxy"], "localhost,10.1.2.3")
        self.assertEqual(env["NO_PROXY"], "localhost")


class TestCatalog(unittest.TestCase):
    def test_namespaced_roundtrip(self):
        full = catalog.namespaced("ssh", "ssh_execute")
        self.assertEqual(full, "mcp__ssh__ssh_execute")
        self.assertEqual(catalog.split_namespaced(full), ("ssh", "ssh_execute"))
        self.assertIsNone(catalog.split_namespaced("read_file"))

    def test_tool_spec_keeps_required_and_drops_extras(self):
        spec = catalog.tool_spec("fake", {
            "name": "echo", "description": "回 声\n第二行",
            "inputSchema": {"$schema": "x", "type": "object", "title": "t",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"]},
        })
        function = spec["function"]
        self.assertEqual(function["name"], "mcp__fake__echo")
        self.assertEqual(function["description"], "回 声 第二行")
        self.assertEqual(set(function["parameters"]), {"type", "properties", "required"})

    def test_catalog_marks_required_params_and_loader(self):
        text = catalog.render_catalog({"fake": [
            {"name": "echo", "description": "原样回声。第二句。",
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}},
                             "required": ["text"]}},
        ]}, set())
        self.assertIn(catalog.LOADER_TOOL, text)
        self.assertIn("服务器 fake（1 个工具）", text)
        self.assertIn("- echo(text*) — 原样回声", text)
        self.assertNotIn("第二句", text)

    def test_empty_catalog(self):
        self.assertEqual(catalog.render_catalog({}, set()), "")


class TestRuntime(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "fake.log"
        self.runtime = mcp_runtime.McpRuntime({"fake": fake_server_config(self.log)},
                                              session=Session())
        self.runtime.start()
        self.assertEqual(self.runtime.errors, {})

    def tearDown(self):
        self.runtime.close()
        self.tmp.cleanup()

    def test_start_lists_tools_and_catalog(self):
        self.assertEqual(self.runtime.connected(), ["fake"])
        text = self.runtime.catalog_text(ws_policy())
        self.assertIn("服务器 fake（4 个工具）", text)
        self.assertIn("- echo(text*)", text)

    def test_read_only_policy_hides_catalog_and_loader(self):
        policy = build_policy("read-only")
        self.assertEqual(self.runtime.catalog_text(policy), "")
        names = {spec["function"]["name"] for spec in tools.specs_for_granted(policy.permissions())}
        self.assertNotIn(catalog.LOADER_TOOL, names)
        self.assertNotIn("mcp__fake__echo", names)

    def test_load_then_call(self):
        policy = ws_policy()
        self.assertIn(catalog.LOADER_TOOL,
                      {spec["function"]["name"] for spec in tools.specs_for_granted(policy.permissions())})
        reply = self.runtime.load("fake", ["echo"])
        self.assertIn("已加载 1 个工具", reply)
        self.assertIn("mcp__fake__echo",
                      {spec["function"]["name"] for spec in tools.specs_for_granted(policy.permissions())})
        self.assertEqual(tools.run_tool("mcp__fake__echo", {"text": "hi"}, policy), "echo:hi")

    def test_unknown_and_duplicate_load(self):
        policy = ws_policy()
        self.assertIn("没有这些工具", self.runtime.load("fake", ["nope"]))
        self.runtime.load("fake", ["echo"])
        self.assertIn("已经加载过", self.runtime.load("fake", ["echo"]))
        self.assertEqual(tools.run_tool("mcp__fake__echo", {"text": "x"}, policy), "echo:x")

    def test_scope_filters_catalog_loading_and_invocation(self):
        policy = ws_policy()
        scope = tools.ToolScope(
            "workspace-write",
            frozenset({catalog.LOADER_TOOL, "mcp__fake__echo"}),
        )
        text = self.runtime.catalog_text(policy, scope=scope)
        self.assertIn("服务器 fake（1 个工具）", text)
        self.assertIn("- echo(text*)", text)
        self.assertNotIn("- fail(", text)
        self.assertNotIn("- big(", text)

        reply = tools.run_tool(
            catalog.LOADER_TOOL,
            {"server": "fake", "tools": ["echo"]},
            policy,
            runtime=tools.ToolRuntime(scope=scope),
            scope=scope,
        )
        self.assertIn("已加载 1 个工具", reply)
        self.assertIn(
            "mcp__fake__echo",
            {spec["function"]["name"] for spec in tools.specs_for_scope(scope)},
        )
        self.assertEqual(
            tools.run_tool(
                "mcp__fake__echo", {"text": "scoped"}, policy, scope=scope),
            "echo:scoped",
        )

        denied = self.runtime.load("fake", ["fail"], scope=scope)
        self.assertIn("不在当前 agent 的工具范围内", denied)
        self.assertNotIn("mcp__fake__fail", tools.TOOL_REGISTRY)

        self.runtime.load("fake", ["fail"])
        denied_call = tools.run_tool(
            "mcp__fake__fail", {}, policy, scope=scope)
        self.assertTrue(
            denied_call.startswith("[sandbox: tool not granted]"),
            denied_call[:200],
        )

    def test_error_result_is_prefixed(self):
        self.runtime.load("fake", ["fail"])
        reply = tools.run_tool("mcp__fake__fail", {}, ws_policy())
        self.assertTrue(reply.startswith("错误："), reply)

    def test_auth_error_gets_actionable_guidance(self):
        self.runtime.load("fake", ["echo"])
        fake_client = self.runtime._clients["fake"]
        with mock.patch.object(
                fake_client, "call_tool",
                return_value=('{"error":"未知错误: Failed to pass the token check."}', False)):
            reply = self.runtime.call("mcp__fake__echo", {})
        self.assertIn("Failed to pass the token check", reply)
        self.assertIn("认证/凭据", reply)
        self.assertIn("不要为此安装或重装命令行工具", reply)
        direct = mcp_runtime._server_error_guidance(
            "edw", "未知错误: Failed to pass the token check.")
        self.assertIn("tools/refresh_edw_token.py", direct)

    def test_big_result_spilled_not_dropped(self):
        """大结果不再硬截断：全文落盘，回复里带头尾与指针。"""
        self.runtime.load("fake", ["big"])
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(config, "LOG_DIR", Path(tmp)):
                reply = tools.run_tool("mcp__fake__big", {}, ws_policy())
        self.assertIn("已落盘", reply)
        self.assertIn("read_file", reply)
        self.assertLess(len(reply), 6000)          # 回给模型的只有头尾

    def test_timeout_is_reported(self):
        self.runtime.load("fake", ["slow"])
        with mock.patch.object(mcp_runtime.mcp_config, "CALL_TIMEOUT", 0.3):
            reply = tools.run_tool("mcp__fake__slow", {}, ws_policy())
        self.assertIn("没有响应", reply)

    def test_restore_reloads_from_events(self):
        events = [{"kind": "mcp_loaded", "server": "fake", "tools": ["echo"]}]
        self.assertEqual(self.runtime.restore(events), 1)
        self.assertEqual(tools.run_tool("mcp__fake__echo", {"text": "r"}, ws_policy()), "echo:r")

    def test_close_unregisters_everything(self):
        self.runtime.load("fake", ["echo"])
        self.runtime.close()
        self.assertNotIn("mcp__fake__echo", tools.TOOL_REGISTRY)
        self.assertNotIn(catalog.LOADER_TOOL, tools.TOOL_REGISTRY)


class TestLoopWiring(unittest.TestCase):
    """加载发生在第 1 步：第 2 步的请求里就应该出现新工具的 schema。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = mcp_runtime.McpRuntime(
            {"fake": fake_server_config(Path(self.tmp.name) / "fake.log")})
        self.runtime.start()
        self.sess = Session()
        self.seen: list[list[str]] = []
        self.system: list[str] = []

    def tearDown(self):
        self.runtime.close()
        self.tmp.cleanup()

    def _fake_complete(self, messages, specs, **_kwargs):
        self.seen.append([spec["function"]["name"] for spec in specs])
        if len(self.seen) == 1:
            self.system.append(messages[0]["content"])
            call = {"id": "c1", "type": "function", "function": {
                "name": catalog.LOADER_TOOL,
                "arguments": json.dumps({"server": "fake", "tools": ["echo"]})}}
        elif len(self.seen) == 2:
            call = {"id": "c2", "type": "function", "function": {
                "name": "mcp__fake__echo",
                "arguments": json.dumps({"text": "wired"})}}
        else:
            return {"role": "assistant", "content": "完成"}
        return {"role": "assistant", "content": None, "tool_calls": [call]}

    def test_loaded_tool_appears_in_next_request(self):
        runner = loop.TurnRunner(self.sess, ws_policy(), mcp=self.runtime, verbose=False,
                                 approve=lambda request: False)
        with mock.patch.object(loop.llm, "complete", side_effect=self._fake_complete):
            answer = runner.run([{"role": "user", "content": "用一下远程工具"}])
        self.assertEqual(answer, "完成")
        self.assertNotIn("mcp__fake__echo", self.seen[0])
        self.assertIn("mcp__fake__echo", self.seen[1])
        self.assertIn("远程 MCP 工具", self.system[0])
        results = [event.get("content") for event in self.sess.events
                   if event.get("kind") == "tool/result"]
        self.assertTrue(any("echo:wired" in (text or "") for text in results), results)


if __name__ == "__main__":
    unittest.main(verbosity=2)
