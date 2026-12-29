#!/usr/bin/env python3
"""日志采集/清洗模块的离线回归测试。"""

from __future__ import annotations

import importlib.util
import json
import stat
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from log_collection.archive import ArchiveError, safe_extract
from log_collection.case_builder import (
    prepare_log_collection_case_from_input,
    run_init_case_cli,
)
from log_collection.cleaner import LogCleaner
from log_collection.feature_logs import match_features
from log_collection.models import (
    HTTPEnvInfo,
    IssueInfo,
    LogCollectionCase,
    LogCollectionError,
    NodeInfo,
    SSHEnvInfo,
    SourceResult,
)
from log_collection.paths import extract_node_tokens
from log_collection.runner import collect_and_clean
from log_collection.ssh_source import (
    SSHAuthenticationError,
    SSHConnection,
    SSHSource,
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestFeatureAndPaths(unittest.TestCase):
    def test_feature_and_description(self):
        matched = match_features("一键式升级失败")
        self.assertEqual([f["description"] for f in matched], ["one_click_upgrade"])
        matched = match_features("host_replace issue")
        self.assertEqual([f["description"] for f in matched], ["host_replace"])

    def test_node_tokens(self):
        self.assertEqual(extract_node_tokens("10.0.0.1"), ["10-0-0-1"])
        self.assertEqual(extract_node_tokens("10-0-0-2-api.log"), ["10-0-0-2"])
        self.assertEqual(
            extract_node_tokens("fc00-1-2-3"), ["fc00-1-2-3"]
        )

    def test_case_ftp_alias(self):
        case = LogCollectionCase.from_dict(
            {
                "issue_id": "T-1",
                "issue_info": {"tcf_scene": "一键式升级"},
                "env_type": "ftp",
                "ftp_env_info": {"ftp_address": "http://example.com/logs/"},
                "output_dir": "out",
            }
        )
        self.assertEqual(case.env_type, "http")
        self.assertIsNotNone(case.http_env_info)
        self.assertEqual(case.http_env_info.url, "http://example.com/logs/")

    def test_ssh_case_defaults_jump_to_ip(self):
        case = LogCollectionCase.from_dict(
            {
                "issue_id": "T-2",
                "issue_info": {"tcf_scene": "一键式升级"},
                "env_type": "ssh",
                "ssh_env_info": {
                    "ip": "10.0.0.10",
                    "username": "ubuntu",
                    "password": "login-secret",
                    "root_password": "root-secret",
                },
                "output_dir": "out",
            }
        )
        self.assertEqual(case.ssh_env_info.jump_ip, "10.0.0.10")


class TestSSHAuthentication(unittest.TestCase):
    def _case_data(self) -> dict:
        return {
            "issue_id": "AUTH-1",
            "issue_info": {"tcf_scene": "一键式升级"},
            "env_type": "ssh",
            "ssh_env_info": {
                "ip": "10.0.0.10",
                "username": "ubuntu",
                "password": "login-secret",
                "root_password": "root-secret",
            },
            "output_dir": "out",
        }

    def test_ssh_case_requires_login_password_not_root_password(self):
        data = self._case_data()
        del data["ssh_env_info"]["password"]
        with self.assertRaises(LogCollectionError) as context:
            LogCollectionCase.from_dict(data)
        self.assertIn("登录认证信息", str(context.exception))

    def test_ssh_case_default_sudo_requires_root_password(self):
        data = self._case_data()
        del data["ssh_env_info"]["root_password"]
        with self.assertRaises(LogCollectionError) as context:
            LogCollectionCase.from_dict(data)
        self.assertIn("root_password", str(context.exception))

    def test_connection_kwargs_use_only_explicit_login_credentials(self):
        env = SSHEnvInfo(
            ip="10.0.0.10",
            jump_ip="10.0.0.10",
            username="ubuntu",
            password="login-secret",
            root_password="root-secret",
        )
        connection = SSHConnection(env, "10.0.0.10")
        kwargs = connection._build_connection_kwargs(
            hostname="10.0.0.10",
            port=22,
            username="ubuntu",
            password=env.password,
        )
        self.assertFalse(kwargs["allow_agent"])
        self.assertFalse(kwargs["look_for_keys"])
        self.assertEqual(kwargs["password"], "login-secret")
        self.assertNotIn("root-secret", str(kwargs))
        self.assertFalse(connection._should_use_jump())

        env.jump_ip = "10.0.0.20"
        self.assertTrue(SSHConnection(env, "10.0.0.10")._should_use_jump())

    @unittest.skipUnless(
        importlib.util.find_spec("paramiko") is not None, "需要 paramiko"
    )
    def test_login_auth_failure_stops_without_trying_other_passwords(self):
        import paramiko

        env = SSHEnvInfo(
            ip="10.0.0.10",
            jump_ip="10.0.0.10",
            password="login-secret",
            root_password="root-secret",
        )
        client = MagicMock()
        client.connect.side_effect = paramiko.AuthenticationException(
            "Authentication failed"
        )
        with patch("paramiko.SSHClient", return_value=client):
            with self.assertRaises(SSHAuthenticationError) as context:
                with SSHConnection(env, "10.0.0.10"):
                    pass
        self.assertEqual(client.connect.call_count, 1)
        self.assertIn("已停止重试", str(context.exception))
        connect_kwargs = client.connect.call_args.kwargs
        self.assertFalse(connect_kwargs["allow_agent"])
        self.assertFalse(connect_kwargs["look_for_keys"])
        self.assertEqual(connect_kwargs["password"], "login-secret")

    def test_su_auth_failure_is_not_retried(self):
        class FakeChannel:
            def __init__(self):
                self.closed = False

            def resize_pty(self, **_kwargs):
                pass

            def settimeout(self, _timeout):
                pass

            def recv_ready(self):
                return False

            def send(self, _data):
                pass

            def close(self):
                self.closed = True

        env = SSHEnvInfo(
            ip="10.0.0.10",
            password="login-secret",
            root_password="wrong-root-secret",
        )
        connection = SSHConnection(env, "10.0.0.10")
        connection._client = MagicMock()
        connection._client.invoke_shell.return_value = FakeChannel()
        calls = []

        def fake_read_until(_channel, patterns, _timeout):
            calls.append(patterns)
            if len(calls) == 1:
                return "Password:", patterns[0]
            return "su: Authentication failure", patterns[0]

        with patch.object(
            connection, "_read_until", side_effect=fake_read_until
        ), patch("log_collection.ssh_source.time.sleep"):
            with self.assertRaises(SSHAuthenticationError):
                connection._run_as_root("/bin/true", 30)
            with self.assertRaises(SSHAuthenticationError):
                connection._run_as_root("/bin/true", 30)
        self.assertEqual(connection._client.invoke_shell.call_count, 1)
        self.assertTrue(connection._root_auth_failed)

    def test_collect_stops_before_nodes_on_preflight_auth_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = LogCollectionCase.from_dict(self._case_data())
            source = SSHSource(case)
            with patch.object(
                source,
                "_discover_controller_ips",
                return_value=["10.0.0.2"],
            ), patch(
                "log_collection.ssh_source.SSHConnection"
            ) as connection_cls, patch(
                "log_collection.ssh_source.ThreadPoolExecutor"
            ) as executor:
                connection = connection_cls.return_value.__enter__.return_value
                connection.run.side_effect = SSHAuthenticationError(
                    "SSH 登录认证失败，已停止重试"
                )
                result = source.collect(Path(tmp))
        connection_cls.assert_called_once_with(case.ssh_env_info, "10.0.0.2")
        executor.assert_not_called()
        self.assertEqual(result.errors[0]["stage"], "auth")
        self.assertEqual(result.errors[0]["target"], "10.0.0.2")

    def test_node_cleanup_reuses_same_connection(self):
        class FakeConnection:
            created = 0

            def __init__(self, _env, host):
                self.host = host
                self.commands = []
                FakeConnection.created += 1

            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

            def run(self, command, **_kwargs):
                self.commands.append(command)
                if "tar -czf" in command:
                    raise LogCollectionError("打包失败")
                return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            case = LogCollectionCase.from_dict(self._case_data())
            source = SSHSource(case)
            with patch(
                "log_collection.ssh_source.SSHConnection", FakeConnection
            ):
                node, _warnings, errors, _downloaded = source._collect_node(
                    "10.0.0.2", Path(tmp)
                )
        self.assertIsNone(node)
        self.assertEqual(errors[0]["stage"], "collect")
        self.assertEqual(FakeConnection.created, 1)


class TestArchive(unittest.TestCase):
    def test_tar_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_tar = root / "bad.tar.gz"
            source = root / "src" / "escape.txt"
            source.parent.mkdir(parents=True)
            source.write_text("x", encoding="utf-8")
            with tarfile.open(bad_tar, "w:gz") as tar:
                tar.add(source, arcname="../escape.txt")
            with self.assertRaises(ArchiveError):
                safe_extract(bad_tar, root / "dest")
            self.assertFalse((root / "escape.txt").exists())

    def test_tar_and_gz_extract(self):
        import gzip

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "a.tar.gz"
            payload = root / "a.log"
            payload.write_text("hello\n", encoding="utf-8")
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(payload, arcname="logs/a.log")
            written = safe_extract(archive, root / "dest")
            self.assertTrue(any(path.name == "a.log" for path in written))
            self.assertEqual((root / "dest" / "logs" / "a.log").read_text(), "hello\n")

            gz = root / "b.log.gz"
            with gzip.open(gz, "wb") as handle:
                handle.write(b"world\n")
            safe_extract(gz, root / "dest2")
            self.assertEqual((root / "dest2" / "b.log").read_text(), "world\n")


class TestCleaner(unittest.TestCase):
    def _case(self, root: Path, scene: str = "一键式升级") -> LogCollectionCase:
        return LogCollectionCase(
            issue_id="T-1",
            issue_info=IssueInfo(tcf_scene=scene),
            env_type="http",
            output_dir=root / "out",
            http_env_info=HTTPEnvInfo(url="http://example.com/logs/"),
        )

    def test_clean_selects_master_and_secondary_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            write(
                raw / "10-0-0-1/daisylog/daisy/api.log",
                "2026-01-01 10:00:00.000 eventlet.wsgi.server /v2/global_config\n"
                "2026-01-01 10:00:01.000 eventlet.wsgi.server /v2/upgrade\n"
                "dup\n",
            )
            write(
                raw / "10-0-0-2/daisylog/daisy/api.log",
                "2026-01-01 09:59:00.000 eventlet.wsgi.server /v2/upgrade\n"
                "dup\n",
            )
            write(
                raw / "10-0-0-3/daisylog/daisy/api.log",
                "2026-01-01 09:00:00.000 eventlet.wsgi.server /v2/upgrade\n",
            )
            write(raw / "10-0-0-1/daisylog/daisy/daisy_daemon.log", "node1\n")
            write(raw / "10-0-0-2/daisylog/daisy/daisy_daemon.log", "node2\n")
            nodes = [
                NodeInfo(ip="10.0.0.1"),
                NodeInfo(
                    ip="10.0.0.2",
                    is_master=True,
                    leave_master_timestamp="2026-01-01 09:00:00",
                ),
                NodeInfo(ip="10.0.0.3"),
            ]
            case = self._case(root)
            result = LogCleaner(case, nodes).clean(
                raw, root / "delivery", root / "cleaned"
            )
            self.assertEqual(result.features, ["one_click_upgrade"])
            self.assertEqual(result.matched_names, ["一键式升级"])
            self.assertEqual(result.master_node, "10.0.0.1")
            self.assertEqual(result.secondary_master, "10.0.0.2")
            self.assertIn("10-0-0-1-api.log", result.delivered_files)
            self.assertIn("10-0-0-2-api.log", result.delivered_files)
            self.assertIn("10-0-0-3-api.log", result.delivered_files)
            api_entry = next(
                item for item in result.cleaned_files
                if item["log_type"] == "daisy_api.log"
            )
            self.assertEqual(api_entry["line_count"], 4)

            api = (root / "cleaned" / "daisy_api.log").read_text(encoding="utf-8")
            self.assertIn("/v2/global_config", api)
            self.assertIn("/v2/upgrade", api)
            self.assertNotIn("09:00:00.000", api)
            self.assertEqual(api.count("dup\n"), 1)

            daemon = (root / "cleaned" / "daisy_daemon.log").read_text(
                encoding="utf-8"
            )
            self.assertIn("node1\n", daemon)
            self.assertIn("node2\n", daemon)
            self.assertIn("daisy_api.log", self._cleaned_types(result))

    @staticmethod
    def _cleaned_types(result) -> list[str]:
        return [item["log_type"] for item in result.cleaned_files]

    def test_clean_default_strategy_without_feature(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(
                root / "raw/10-0-0-1/daisylog/daisy/api.log",
                "2026-01-01 10:00:00.000 eventlet.wsgi.server /v2/upgrade\n",
            )
            write(
                root / "raw/10-0-0-1/daisylog/daisy/daisy_daemon.log",
                "ignored-in-default\n",
            )
            case = self._case(root, scene="无法识别的问题")
            result = LogCleaner(case, [NodeInfo(ip="10.0.0.1")]).clean(
                root / "raw", root / "delivery", root / "cleaned"
            )
            self.assertEqual(result.matched_names, [])
            self.assertTrue(result.warnings)
            self.assertEqual(result.delivered_files, ["10-0-0-1-api.log"])

    def test_big_network_description_ip_without_api_file_does_not_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            write(
                raw / "194-203-224-137/daisylog/daisy/api.log",
                "2026-01-01 10:00:00.000 eventlet.wsgi.server /v2/upgrade\n",
            )
            case = LogCollectionCase(
                issue_id="T-1",
                issue_info=IssueInfo(
                    tcf_scene="一键式扩容",
                    issue_description="扩容失败 ip: 10.230.136.71",
                ),
                env_type="http",
                output_dir=root / "out",
                http_env_info=HTTPEnvInfo(url="http://example.com/logs/"),
            )
            result = LogCleaner(case, [NodeInfo(ip="194.203.224.137")]).clean(
                raw, root / "delivery", root / "cleaned"
            )
            self.assertFalse(
                any("10-230-136-71" in warning for warning in result.warnings)
            )


class TestRunner(unittest.TestCase):
    def test_runner_writes_manifest_and_overwrite_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = LogCollectionCase(
                issue_id="RUN-1",
                issue_info=IssueInfo(tcf_scene="一键式升级"),
                env_type="http",
                output_dir=root / "out",
                http_env_info=HTTPEnvInfo(url="http://example.com/logs/"),
            )

            class FakeSource:
                def __init__(self, _case):
                    pass

                def collect(self, raw_dir: Path) -> SourceResult:
                    write(
                        raw_dir / "10-0-0-1/daisylog/daisy/api.log",
                        "2026-01-01 10:00:00.000 eventlet.wsgi.server /v2/upgrade\n",
                    )
                    return SourceResult(
                        nodes=[NodeInfo(ip="10.0.0.1")],
                        warnings=["fake warning"],
                        downloaded=[str(raw_dir / "10-0-0-1")],
                    )

            with patch(
                "log_collection.runner.HttpSource", FakeSource
            ):
                manifest = collect_and_clean(case)
            self.assertEqual(manifest["status"], "success")
            self.assertEqual(manifest["warnings"], ["fake warning"])
            self.assertTrue((root / "out" / "raw").is_dir())
            self.assertTrue((root / "out" / "delivery").is_dir())
            self.assertTrue((root / "out" / "cleaned").is_dir())
            self.assertTrue((root / "out" / "manifest.json").is_file())
            self.assertEqual(manifest["cleaned_files"][0]["log_type"], "daisy_api.log")
            self.assertEqual(manifest["cleaned_files"][0]["line_count"], 1)

            with self.assertRaises(LogCollectionError):
                collect_and_clean(case)
            case.overwrite = True
            case_file = root / "out" / "case.json"
            write(case_file, "{}\n")
            case.case_file = case_file
            with patch(
                "log_collection.runner.HttpSource", FakeSource
            ):
                manifest = collect_and_clean(case)
            self.assertEqual(manifest["status"], "success")
            self.assertTrue(case_file.is_file())

    def test_runner_allows_output_dir_containing_only_case_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case_file = root / "out" / "case.json"
            write(case_file, "{}\n")
            case = LogCollectionCase(
                issue_id="RUN-2",
                issue_info=IssueInfo(tcf_scene="一键式升级"),
                env_type="http",
                output_dir=root / "out",
                http_env_info=HTTPEnvInfo(url="http://example.com/logs/"),
                case_file=case_file,
            )

            class FakeSource:
                def __init__(self, _case):
                    pass

                def collect(self, raw_dir: Path) -> SourceResult:
                    write(
                        raw_dir / "10-0-0-1/daisylog/daisy/api.log",
                        "2026-01-01 10:00:00.000 eventlet.wsgi.server /v2/upgrade\n",
                    )
                    return SourceResult(
                        nodes=[NodeInfo(ip="10.0.0.1")],
                        warnings=[],
                        downloaded=[str(raw_dir / "10-0-0-1")],
                    )

            with patch("log_collection.runner.HttpSource", FakeSource):
                manifest = collect_and_clean(case)
            self.assertEqual(manifest["status"], "success")
            self.assertTrue(case_file.is_file())


class TestCaseBuilder(unittest.TestCase):
    def test_one_shot_input_auto_issue_id_and_default_sudo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases_dir = root / "work" / "cases"
            write(cases_dir / "DEMO-010.json", "{}\n")
            write(root / "work" / "faults" / "DEMO-020" / "manifest.json", "{}\n")
            write(root / "work" / "DEMO-003" / "analysis" / "task.json", "{}\n")
            input_text = "\n".join(
                [
                    "tcf_scene: 一键式升级",
                    "issue_description: 升级失败",
                    "ip: 10.0.0.10",
                    "username: ubuntu",
                    "password: login-secret",
                    "root_password: root-secret",
                ]
            )
            prepared = prepare_log_collection_case_from_input(
                input_text, project_root=root
            )
            self.assertEqual(prepared.case.issue_id, "DEMO-004")
            self.assertEqual(prepared.case.env_type, "ssh")
            self.assertTrue(prepared.case.ssh_env_info.use_sudo)
            self.assertEqual(
                prepared.case.output_dir,
                root / "work" / "DEMO-004" / "faults",
            )
            self.assertEqual(
                prepared.case_path,
                root / "work" / "DEMO-004" / "faults" / "case.json",
            )
            self.assertEqual(prepared.case.case_file, prepared.case_path)
            self.assertEqual(
                stat.S_IMODE(prepared.case_path.stat().st_mode), 0o600
            )
            saved = json.loads(prepared.case_path.read_text(encoding="utf-8"))
            self.assertNotIn("use_sudo", saved["ssh_env_info"])
            self.assertEqual(saved["ssh_env_info"]["jump_ip"], "10.0.0.10")
            self.assertEqual(prepared.case.ssh_env_info.jump_ip, "10.0.0.10")
            self.assertEqual(saved["issue_id"], "DEMO-004")
            self.assertEqual(
                saved["output_dir"], str(root / "work" / "DEMO-004" / "faults")
            )

    def test_one_shot_input_with_http_and_explicit_issue_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_text = "\n".join(
                [
                    "issue_id: TEST-9",
                    "tcf_scene: 前端",
                    "description: 登录失败",
                    "url: http://logs.example.test/logs/",
                    "verify_tls: false",
                    "username: alice",
                    "password: login-secret",
                    "output_dir: custom/out",
                ]
            )
            prepared = prepare_log_collection_case_from_input(
                input_text, project_root=root
            )
            self.assertEqual(prepared.case.issue_id, "TEST-9")
            self.assertEqual(prepared.case.env_type, "http")
            self.assertIsNone(prepared.case.ssh_env_info)
            self.assertEqual(
                prepared.case.http_env_info.url,
                "http://logs.example.test/logs/",
            )
            self.assertFalse(prepared.case.http_env_info.verify_tls)
            self.assertEqual(prepared.case.http_env_info.username, "alice")
            self.assertEqual(prepared.case.output_dir, root / "custom" / "out")
            self.assertEqual(
                prepared.case_path, root / "custom" / "out" / "case.json"
            )
            saved = json.loads(prepared.case_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["env_type"], "http")
            self.assertNotIn("ssh_env_info", saved)

    def test_one_shot_input_requires_root_password_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_text = "\n".join(
                [
                    "tcf_scene: 一键式升级",
                    "ip: 10.0.0.10",
                    "username: ubuntu",
                    "password: login-secret",
                ]
            )
            with self.assertRaises(LogCollectionError):
                prepare_log_collection_case_from_input(input_text, project_root=root)
            self.assertFalse(
                (root / "work" / "DEMO-001" / "faults" / "case.json").exists()
            )

    def test_cli_accepts_direct_fields_without_input_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stdout = StringIO()
            stderr = StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = run_init_case_cli(
                    [
                        "--tcf-scene",
                        "一键式升级",
                        "--issue-involved-function",
                        "升级",
                        "--issue-description",
                        "升级失败",
                        "--ip",
                        "10.0.0.10",
                        "--username",
                        "ubuntu",
                        "--password",
                        "login-secret",
                        "--root-password",
                        "root-secret",
                    ],
                    project_root=root,
                )
            self.assertEqual(code, 0, stderr.getvalue())
            case_path = root / "work" / "DEMO-001" / "faults" / "case.json"
            self.assertTrue(case_path.is_file())
            saved = json.loads(case_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["issue_id"], "DEMO-001")
            self.assertEqual(
                saved["output_dir"], str(root / "work" / "DEMO-001" / "faults")
            )
            self.assertEqual(saved["issue_info"]["tcf_scene"], "一键式升级")
            self.assertEqual(saved["issue_info"]["issue_description"], "升级失败")
            self.assertEqual(saved["ssh_env_info"]["root_password"], "root-secret")
            self.assertTrue(saved["ssh_env_info"].get("use_sudo", True))
            self.assertIn(f"[logs] case={case_path}", stdout.getvalue())

    def test_cli_run_prints_actionable_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "work" / "DEMO-001" / "faults"
            manifest = {
                "issue_id": "DEMO-001",
                "env_type": "ssh",
                "status": "success",
                "output_dir": str(output_dir),
                "manifest_path": str(output_dir / "manifest.json"),
                "master_node": "10.0.0.1",
                "nodes": [{"ip": "10.0.0.1"}],
                "delivered_files": ["10-0-0-1-api.log"],
                "cleaned_files": [
                    {
                        "log_type": "daisy_api.log",
                        "path": str(output_dir / "cleaned" / "daisy_api.log"),
                        "size_bytes": 123,
                        "line_count": 4,
                    }
                ],
                "warnings": [],
                "errors": [],
                "matched_names": ["一键式升级"],
                "features": ["one_click_upgrade"],
            }
            stdout = StringIO()
            stderr = StringIO()
            with patch(
                "log_collection.case_builder.collect_and_clean",
                return_value=manifest,
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                code = run_init_case_cli(
                    [
                        "--tcf-scene",
                        "一键式升级",
                        "--issue-description",
                        "升级失败",
                        "--ip",
                        "10.0.0.10",
                        "--username",
                        "ubuntu",
                        "--password",
                        "login-secret",
                        "--root-password",
                        "root-secret",
                        "--run",
                    ],
                    project_root=root,
                )
            self.assertEqual(code, 0, stderr.getvalue())
            output = stdout.getvalue()
            self.assertIn("status=success", output)
            self.assertIn("nodes=1 delivered=1 cleaned=1 warnings=0 errors=0", output)
            self.assertIn("cleaned: cleaned/daisy_api.log bytes=123 lines=4", output)
            self.assertIn("manifest=", output)

    def test_explicit_jump_ip_overrides_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_text = "\n".join(
                [
                    "tcf_scene: 一键式升级",
                    "ip: 10.0.0.10",
                    "jump_ip: 10.0.0.20",
                    "username: ubuntu",
                    "password: login-secret",
                    "root_password: root-secret",
                ]
            )
            prepared = prepare_log_collection_case_from_input(
                input_text, project_root=root
            )
            self.assertEqual(prepared.case.ssh_env_info.jump_ip, "10.0.0.20")
            saved = json.loads(prepared.case_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["ssh_env_info"]["jump_ip"], "10.0.0.20")


if __name__ == "__main__":
    unittest.main()
