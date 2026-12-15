# -*- coding: utf-8 -*-
"""tools/refresh_edw_token.py 的离线测试（不碰真实 Chrome，也不联网）。"""

from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT_ROOT / "tools/refresh_edw_token.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("refresh_edw_token", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _encrypt(host: str, plain: str) -> bytes:
    """按 Chromium 的规则造一条 v10 密文：sha256(host) + 明文，AES-CBC。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw = hashlib.sha256(host.encode()).digest() + plain.encode()
    pad = 16 - len(raw) % 16
    raw += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(_peanuts_key()), modes.CBC(b" " * 16)).encryptor().update(raw)
    return b"v10" + enc


def _peanuts_key() -> bytes:
    return hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16)


try:
    import cryptography  # noqa: F401

    HAVE_CRYPTO = True
except ImportError:  # pragma: no cover - 环境缺少加密库时整体跳过
    HAVE_CRYPTO = False


@unittest.skipUnless(HAVE_CRYPTO and SCRIPT.is_file(), "需要 cryptography 与本地 tools/refresh_edw_token.py")
class TestRefreshEdwToken(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()

    def test_decrypt_strips_host_digest(self):
        blob = _encrypt(".zte.com.cn", "0123456789abcdef0123456789abcdef")
        self.assertEqual(self.mod._decrypt(blob, ".zte.com.cn"), "0123456789abcdef0123456789abcdef")

    def test_decrypt_rejects_non_v10(self):
        self.assertIsNone(self.mod._decrypt(b"plain-token", ".zte.com.cn"))

    def test_read_cookie_token_from_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "Cookies"
            con = sqlite3.connect(db)
            con.execute("create table cookies (host_key text, name text, encrypted_value blob)")
            con.execute(
                "insert into cookies values (?,?,?)",
                (".zte.com.cn", "PORTALSSOCookie", _encrypt(".zte.com.cn", "abc123token")),
            )
            con.execute(
                "insert into cookies values (?,?,?)",
                (".zte.com.cn", "PORTALSSOUser", _encrypt(".zte.com.cn", "12345")),
            )
            con.commit()
            con.close()

            with mock.patch.object(self.mod, "_lookup_emp_no", return_value="12345"):
                emp_no, token = self.mod.read_cookie_token(db)
            self.assertEqual((emp_no, token), ("12345", "abc123token"))

    def test_sync_edw_config_updates_token(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"environment_variables": {"coclaw_name": "刘英豪"}}))
            note = self.mod.sync_edw_config("12345", "tok123", path)
            env = json.loads(path.read_text())["environment_variables"]
            self.assertIn("已同步", note)
            self.assertEqual(env["coclaw_token"], "tok123")
            self.assertEqual(env["coclaw_empno"], "12345")
            self.assertGreater(env["generate_time"], 0)
            self.assertEqual(env["coclaw_name"], "刘英豪")

    def test_sync_edw_config_creates_missing_file(self):
        import json

        missing = Path(tempfile.mkdtemp()) / "edw/config.json"
        note = self.mod.sync_edw_config("1", "t", missing)
        self.assertIn("已同步", note)
        env = json.loads(missing.read_text())["environment_variables"]
        self.assertEqual(env["coclaw_token"], "t")
        self.assertEqual(env["coclaw_empno"], "1")

    def test_read_cookie_token_missing_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "Cookies"
            con = sqlite3.connect(db)
            con.execute("create table cookies (host_key text, name text, encrypted_value blob)")
            con.commit()
            con.close()
            with self.assertRaises(LookupError):
                self.mod.read_cookie_token(db)


if __name__ == "__main__":
    unittest.main(verbosity=2)
