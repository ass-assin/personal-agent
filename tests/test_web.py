"""网页工具的离线测试：本地 http.server 当桩，不打真实外网。

跑法：python3 -m tests.test_web
"""

from __future__ import annotations

import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["AGENT_WEB_ALLOW_PRIVATE"] = "1"

from bwrap_agent.core.isolation import policy as policy_mod  # noqa: E402
from bwrap_agent.core import tools  # noqa: E402
from bwrap_agent.core.runtime import web

RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <item><title>Sphinx &amp; docs</title><link>https://example.com/a</link>
        <description>&lt;b&gt;第一&lt;/b&gt; 条摘要</description></item>
  <item><title>Second</title><link>https://example.com/b</link><description>第二条</description></item>
  <item><title>Second dup</title><link>https://example.com/b</link><description>重复</description></item>
</channel></rss>"""

PAGE = """<html><head><title>测试 &amp; 页面</title>
<style>body{color:red}</style><script>alert(1)</script></head>
<body><h1>标题一</h1><p>第一段  &nbsp;文字</p>
<ul><li>条目甲</li><li>条目乙</li></ul>
<div>第二段 <a href="/x">链接文字</a></div></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 安静
        pass

    def _send(self, code: int, ctype: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        port = self.server.server_address[1]
        if self.path.startswith("/page"):
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
        elif self.path.startswith("/text"):
            self._send(200, "text/plain; charset=utf-8", "纯文本 内容".encode())
        elif self.path.startswith("/bin"):
            self._send(200, "application/octet-stream", b"\x00\x01\x02")
        elif self.path.startswith("/rss"):
            self._send(200, "application/rss+xml", RSS.encode())
        elif self.path.startswith("/same"):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/page")
            self.end_headers()
        elif self.path.startswith("/cross"):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.2:{port}/page")
            self.end_headers()
        else:
            self._send(404, "text/plain", b"nope")


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


class TestUrlRules(WebTests):
    def test_rejects_bad_scheme(self):
        for bad in ("ftp://x/y", "file:///etc/passwd", "javascript:alert(1)", ""):
            with self.assertRaises(web.WebError):
                web.split_url(bad)

    def test_rejects_credentials(self):
        with self.assertRaises(web.WebError) as ctx:
            web.split_url("https://user:pw@example.com/")
        self.assertEqual(ctx.exception.code, "WEB_BLOCKED_URL")

    def test_rejects_long_url(self):
        with self.assertRaises(web.WebError):
            web.split_url("https://example.com/" + "a" * web.MAX_URL_LEN)

    def test_blocks_private_by_default(self):
        old = os.environ.pop("AGENT_WEB_ALLOW_PRIVATE")
        try:
            parts = web.split_url("http://127.0.0.1:9/")
            with self.assertRaises(web.WebError) as ctx:
                web.ensure_public_host(parts)
            self.assertEqual(ctx.exception.code, "WEB_BLOCKED_URL")
            with self.assertRaises(web.WebError):
                web.ensure_public_host(web.split_url("http://localhost/"))
        finally:
            os.environ["AGENT_WEB_ALLOW_PRIVATE"] = old

    def test_allows_private_when_enabled(self):
        parts = web.split_url("http://127.0.0.1:9/")
        web.ensure_public_host(parts)  # 不抛就是通过


class TestHtml(WebTests):
    def test_drops_script_and_style(self):
        text = web.html_to_text(PAGE)
        self.assertNotIn("alert(1)", text)
        self.assertNotIn("color:red", text)

    def test_keeps_structure(self):
        text = web.html_to_text(PAGE)
        self.assertIn("# 标题一", text)
        self.assertIn("- 条目甲", text)
        self.assertIn("链接文字", text)
        self.assertIn("第一段 文字", text)

    def test_title_and_strip(self):
        self.assertEqual(web.page_title(PAGE), "测试 & 页面")
        self.assertEqual(web.remove_tags("<b>a   b</b> &amp; c"), "a b & c")


class TestFetch(WebTests):
    def test_html_page(self):
        page = web.fetch_page(self.url("/page"))
        self.assertEqual(page.status, 200)
        self.assertEqual(page.title, "测试 & 页面")
        self.assertIn("标题一", page.text)
        self.assertFalse(page.truncated)

    def test_plain_text(self):
        page = web.fetch_page(self.url("/text"))
        self.assertEqual(page.text, "纯文本 内容")

    def test_offset_and_truncation(self):
        first = web.fetch_page(self.url("/page"), max_chars=5)
        self.assertTrue(first.truncated)
        self.assertTrue(any("offset=" in n for n in first.notes))
        tail = web.fetch_page(self.url("/page"), offset=5)
        self.assertNotEqual(first.text, tail.text)

    def test_binary_rejected(self):
        with self.assertRaises(web.WebError) as ctx:
            web.fetch_page(self.url("/bin"))
        self.assertEqual(ctx.exception.code, "WEB_UNSUPPORTED_TYPE")

    def test_http_error(self):
        with self.assertRaises(web.WebError) as ctx:
            web.fetch_page(self.url("/missing"))
        self.assertEqual(ctx.exception.code, "WEB_HTTP")

    def test_same_origin_redirect_followed(self):
        page = web.fetch_page(self.url("/same"))
        self.assertIn("标题一", page.text)

    def test_cross_origin_redirect_blocked(self):
        with self.assertRaises(web.WebError) as ctx:
            web.fetch_page(self.url("/cross"))
        self.assertEqual(ctx.exception.code, "WEB_REDIRECT_BLOCKED")


class TestSearch(WebTests):
    def setUp(self):
        self.old = web.SEARCH_ENDPOINT
        web.SEARCH_ENDPOINT = f"http://127.0.0.1:{self.port}/rss"

    def tearDown(self):
        web.SEARCH_ENDPOINT = self.old

    def test_rss_items_parsed(self):
        sources = web.search_one("q", limit=5)
        self.assertEqual(len(sources), 3)
        self.assertEqual(sources[0].title, "Sphinx & docs")
        self.assertEqual(sources[0].snippet, "第一 条摘要")

    def test_dedup_and_limit(self):
        sources, errors = web.search_many(["a", "b"], limit=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(sources), 2)  # 重复 URL 去掉

    def test_empty_query(self):
        with self.assertRaises(web.WebError):
            web.search_one("   ")

    def test_failed_query_reported(self):
        web.SEARCH_ENDPOINT = f"http://127.0.0.1:{self.port}/missing"
        sources, errors = web.search_many(["a"])
        self.assertEqual(sources, [])
        self.assertEqual(len(errors), 1)


class TestToolLayer(WebTests):
    def policy(self):
        return policy_mod.build_policy("workspace-write", rw=["work"])

    def test_net_permission_everywhere(self):
        for mode in policy_mod.MODES:
            self.assertIn("net", policy_mod.MODE_PERMISSIONS[mode])

    def test_specs_exposed(self):
        names = [s["function"]["name"] for s in tools.specs_for_granted(self.policy().permissions())]
        self.assertIn("web_search", names)
        self.assertIn("web_fetch", names)

    def test_search_formatted(self):
        old = web.SEARCH_ENDPOINT
        web.SEARCH_ENDPOINT = f"http://127.0.0.1:{self.port}/rss"
        try:
            out = tools.run_tool("web_search", {"queries": ["q"], "max_results": 2}, self.policy())
        finally:
            web.SEARCH_ENDPOINT = old
        self.assertIn(web.EXTERNAL_NOTICE, out)
        self.assertIn("[web_search: 2 条结果]", out)
        self.assertIn("markdown 链接", out)

    def test_fetch_formatted(self):
        out = tools.run_tool("web_fetch", {"url": self.url("/page")}, self.policy())
        self.assertIn(web.EXTERNAL_NOTICE, out)
        self.assertIn("HTTP 200", out)
        self.assertIn("标题一", out)

    def test_bad_args_reported(self):
        out = tools.run_tool("web_fetch", {}, self.policy())
        self.assertTrue(out.startswith("错误：参数不合法"), out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
