import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import codex_bridge
import web_server as web


class WebTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.page = self.root / "test.html"
        self.source = "<head><title>测试</title></HEAD><body></body>"
        self.page.write_text(self.source, encoding="utf-8")
        self.service = Mock()
        self.service.get_snapshot.return_value = {"pools": []}
        self.service.get_context_health.return_value = {"context_health": {}, "activity": []}
        with patch.dict(os.environ, ORBIT_DISABLE_WARMUP="1"):
            self.server = web.create_server("127.0.0.1", 0, state_dir=self.root,
                                            html_path=self.page, service=self.service, api_token="secret")
        self.service.warm_quotas_async.assert_not_called()
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.client = build_opener(ProxyHandler({}))

    def request(self, path, status=200, *, method="GET", token="secret", headers=None, body=None):
        headers = dict(headers or {})
        if token is not None:
            headers["X-Orbit-Token"] = token
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = Request(self.url + path, data=body, headers=headers, method=method)
        try:
            response = self.client.open(req, timeout=4)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read().decode()
            self.assertEqual(response.status, status, raw)
            for key, expected in {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                  "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}.items():
                self.assertEqual(response.headers[key], expected)
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
            if response.headers.get_content_type() == "text/html":
                self.assertEqual(response.headers["Content-Security-Policy"],
                                 "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                 "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
                return raw
            self.assertEqual(response.headers.get_content_type(), "application/json")
            data = json.loads(raw)
            if status >= 400:
                self.assertIs(data["ok"], False)
            return data

    def test_page(self):
        meta = '<meta name="orbit-transport" content="http"><meta name="orbit-api-token" content="secret">'
        for path in ("/", "/index.html"):
            self.assertEqual(self.request(path, token=None), self.source.replace("</HEAD>", meta + "</HEAD>"))
        self.assertEqual(self.page.read_text(encoding="utf-8"), self.source)
        self.assertTrue(web.inject_web_meta("body", '"<&').endswith('content="&quot;&lt;&amp;">body'))
        self.page.unlink()
        self.request("/", 500, token=None)

    def test_health_and_monitor(self):
        self.assertEqual(self.request("/api/health", token=None),
                         {"ok": True, "app": "antigravity-orbit", "version": "0.2.0", "mode": "standalone-web"})
        for value in ("0", "1", "true", "yes", "false"):
            self.assertEqual(self.request("/api/snapshot?force=" + value), {"pools": []})
            self.service.get_snapshot.assert_called_with(force_quota_refresh=value in ("1", "true", "yes"))
        self.assertEqual(self.request("/api/context-health"), self.service.get_context_health.return_value)
        self.service.get_context_health.assert_called_once_with()

    @patch.object(codex_bridge, "inspect_task_data", return_value={"ok": True})
    def test_inspection(self, inspect):
        for suffix in ("", "?task_id=++"):
            self.request("/api/tasks/inspect" + suffix, 400)
        self.assertEqual(self.request("/api/tasks/inspect?task_id=+abc%2D1+"), {"ok": True})
        inspect.assert_called_once_with(self.root, "abc-1")

    @patch.object(codex_bridge, "cleanup_task_data")
    def test_cleanup(self, cleanup):
        for force in (False, True):
            cleanup.return_value = {"ok": force}
            body = {"task_id": " abc "}
            if force:
                body["force"] = True
            data = self.request("/api/tasks/cleanup", method="POST", body=body, headers={"Origin": self.url})
            cleanup.assert_called_with(self.root, "abc", force=force)
            self.service.get_snapshot.assert_called_with(force_quota_refresh=False)
            self.assertEqual(data, {"ok": force, "cleanup": {"ok": force}, "snapshot": {"pools": []}})

    @patch.object(codex_bridge, "cleanup_task_data")
    def test_bad_body(self, cleanup):
        path = "/api/tasks/cleanup"
        for body in (b"{", b"\xff", b"", b'{"task_id":"x","extra":NaN}', [], {}, {"task_id": 42}, {"task_id": " "},
                     {"task_id": "x", "force": 1}, {"task_id": "x", "force": "false"}):
            self.request(path, 400, method="POST", body=body)
        for length in ("-1", "+1", "1.0", "abc"):
            self.request(path, 400, method="POST", body=b"x", headers={"Content-Length": length})
        self.request(path, 413, method="POST", body=b"x" * 65537)
        cleanup.assert_not_called()

    @patch.object(codex_bridge, "cleanup_task_data", return_value={"ok": True})
    def test_body_at_limit(self, cleanup):
        body = b'{"task_id":"x"}'.ljust(web.MAX_JSON_BODY_BYTES)
        self.request("/api/tasks/cleanup", method="POST", body=body)
        cleanup.assert_called_once_with(self.root, "x", force=False)

    def test_invalid_headers(self):
        for headers, status in [
            ([], 403), ([("Host", "localhost")] * 2, 403),
            ([("Host", "localhost")], 400),
            ([("Host", "localhost"), ("Content-Length", "0"), ("Content-Length", "1")], 400),
        ]:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
            try:
                conn.putrequest("POST", "/api/tasks/cleanup", skip_host=True)
                conn.putheader("X-Orbit-Token", "secret")
                for key, value in headers:
                    conn.putheader(key, value)
                conn.endheaders()
                with conn.getresponse() as response:
                    self.assertEqual(response.status, status)
                    self.assertFalse(json.loads(response.read())["ok"])
            finally:
                conn.close()

    def test_token(self):
        for path, method in (("/api/snapshot", "GET"), ("/api/context-health", "GET"),
                             ("/api/tasks/inspect", "GET"), ("/api/tasks/cleanup", "POST")):
            for token in (None, "wrong"):
                self.assertEqual(self.request(path, 403, method=method, token=token),
                                 {"ok": False, "error": "invalid or missing X-Orbit-Token"})

    def test_hosts_and_origins(self):
        for host in ("evil.example:8765", "localhost@evil.example", "[::1]evil", "127.0.0.1:65536",
                     "localhost:foo", "127.0.0.1/path", "127.0.0.2"):
            self.request("/", 403, headers={"Host": host})
            self.request("/api/health", 403, headers={"Host": host})
        for origin in ("null", "https://evil.example", "http://localhost:1", "http://[::1]:bad",
                       f"ftp://localhost:{self.port}", self.url + "/path", self.url + "@evil.example"):
            self.request("/api/snapshot", 403, headers={"Origin": origin})
        for host in ("127.0.0.1", "localhost", "[::1]"):
            self.request("/api/snapshot", headers={"Host": f"{host}:{self.port}",
                                                   "Origin": f"http://{host}:{self.port}"})

    def test_routing(self):
        for path in ("/missing", "/api/missing"):
            self.assertEqual(self.request(path, 404)["error"], "not found")
        for method, path in (("POST", "/api/snapshot"), ("GET", "/api/tasks/cleanup"),
                             ("PUT", "/"), ("DELETE", "/api/health"), ("PATCH", "/index.html")):
            self.assertEqual(self.request(path, 405, method=method)["error"], "method not allowed")


class StartupTests(unittest.TestCase):
    def test_bind_policy(self):
        for host in ("localhost", "127.0.0.1", "::1", "[::1]"):
            self.assertTrue(web.is_loopback_host(host))
        for host in ("0.0.0.0", "::", "127.0.0.2", "localhost.example", ""):
            for func in (web.create_server, web.run_server):
                with self.assertRaises(ValueError):
                    func(host, 0)

    def test_warmup_and_html_paths(self):
        service = Mock()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ORBIT_DISABLE_WARMUP="0",
                                                              ORBIT_MONITOR_HTML="a", TRIBODY_MONITOR_HTML="b"):
            with web.create_server(port=0, service=service, state_dir=tmp) as server:
                self.assertEqual(server.html_path, Path("a").resolve())
                self.assertTrue(server.api_token)
            del os.environ["ORBIT_MONITOR_HTML"]
            with web.create_server(port=0, service=service, state_dir=tmp, disable_warmup=True) as server:
                self.assertEqual(server.html_path, Path("b").resolve())
            service.warm_quotas_async.assert_called_once_with()

    def test_cli(self):
        parser = codex_bridge.build_parser()
        for name in ("serve", "web"):
            default = parser.parse_args([name])
            self.assertEqual((default.host, default.port, default.open), ("127.0.0.1", 8765, True))
            args = parser.parse_args(["--state-dir", "state", name, "--host", "::1", "--port", "0",
                                      "--no-open", "--html", "index", "--allow-remote", "--quiet"])
            self.assertEqual((args.cmd, args.state_dir, args.host, args.port, args.html),
                             (name, "state", "::1", 0, "index"))
            self.assertTrue(args.quiet and args.allow_remote and not args.open)

    @patch.object(web.OrbitWebServer, "serve_forever", side_effect=KeyboardInterrupt)
    @patch.object(web.webbrowser, "open", side_effect=OSError)
    def test_browser_failure_and_shutdown(self, browser, serve):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(web.run_server(port=0, service=Mock(), state_dir=tmp, quiet=True), 0)
            self.assertRegex(browser.call_args.args[0], r"^http://127\.0\.0\.1:[1-9]\d*/$")
            serve.assert_called_once()


if __name__ == "__main__":
    unittest.main()
