"""Antigravity Orbit 独立本地控制台。"""

import argparse
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
from urllib.parse import parse_qs, urlparse
import webbrowser

import codex_bridge
from quota_monitor import QuotaMonitorService

APP_VERSION = "0.2.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_JSON_BODY_BYTES = 65536
BASE_DIR = Path(__file__).resolve().parent
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
ROUTES = {
    "/": "GET", "/index.html": "GET", "/api/health": "GET",
    "/api/snapshot": "GET", "/api/context-health": "GET",
    "/api/tasks/inspect": "GET", "/api/tasks/cleanup": "POST",
}


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in ("127.0.0.1", "localhost", "::1", "[::1]")


def inject_web_meta(html_text: str, api_token: str) -> str:
    meta = ('<meta name="orbit-transport" content="http">'
            f'<meta name="orbit-api-token" content="{html.escape(api_token, quote=True)}">')
    match = re.search(r"</head\s*>", html_text, re.I)
    pos = match.start() if match else 0
    return html_text[:pos] + meta + html_text[pos:]


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _valid_host(value: str) -> bool:
    match = re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", value, re.I | re.ASCII)
    return bool(match and int(match[2] or 0) <= 65535)


def _valid_origin(value: str, port: int, allow_remote: bool) -> bool:
    if re.search(r"[\s\x00-\x1f\x7f@?#\\]", value):
        return False
    try:
        origin = urlparse(value)
        if origin.scheme not in ("http", "https") or not origin.hostname or origin.path:
            return False
        actual_port = origin.port
        if actual_port is None:
            actual_port = 443 if origin.scheme == "https" else 80
        if allow_remote:
            return True
        return _valid_host(origin.netloc) and actual_port == port
    except ValueError:
        return False


class OrbitWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, *, state_dir=None, html_path=None, service=None,
                 api_token=None, allow_remote=False, verbose=False, disable_warmup=False):
        host, port = server_address
        host = host.strip()
        if not allow_remote and not is_loopback_host(host):
            raise ValueError("非回环地址必须显式指定 --allow-remote")
        if not 0 <= port <= 65535:
            raise ValueError("端口必须在 0 到 65535 之间")
        if host == "[::1]":
            host = "::1"
        if ":" in host:
            self.address_family = socket.AF_INET6
        self.state_dir = Path(state_dir or codex_bridge.resolve_default_state_dir()).expanduser().resolve()
        self.html_path = Path(
            html_path or os.getenv("ORBIT_MONITOR_HTML", "").strip()
            or os.getenv("TRIBODY_MONITOR_HTML", "").strip() or BASE_DIR / "ui" / "monitor.html"
        ).expanduser().resolve()
        self.service = service if service is not None else QuotaMonitorService(self.state_dir)
        self.api_token = api_token or secrets.token_urlsafe(24)
        self.allow_remote = allow_remote
        self.verbose = verbose
        super().__init__((host, port), OrbitWebRequestHandler)
        if not disable_warmup and os.getenv("ORBIT_DISABLE_WARMUP") != "1":
            try:
                self.service.warm_quotas_async()
            except Exception:
                self.server_close()
                raise


class OrbitWebRequestHandler(BaseHTTPRequestHandler):
    server: OrbitWebServer

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _send(self, status, data, *, page=False):
        body = (data if page else json.dumps(data, ensure_ascii=False)).encode("utf-8")
        self.send_response(status)
        mime = "text/html" if page else "application/json"
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if page:
            self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status, message):
        if self.command == "POST" and status >= 400:
            self.close_connection = True
        self._send(status, {"ok": False, "error": message})
        if self.command == "POST" and self.close_connection:
            # 提前拒绝时先送出响应，再限量丢弃在途数据，避免 Windows 直接重置连接。
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.setblocking(False)
                self.rfile.read(MAX_JSON_BODY_BYTES)
            except OSError:
                pass
        return False

    def parse_request(self):
        # 在标准库按方法分发之前统一检查，包括未知方法和重复请求头。
        if not super().parse_request():
            return False
        hosts = self.headers.get_all("Host", [])
        if not self.server.allow_remote and (len(hosts) != 1 or not _valid_host(hosts[0])):
            return self._error(403, "invalid or missing Host")
        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1 or (origins and origins[0] and not _valid_origin(
                origins[0], self.server.server_port, self.server.allow_remote)):
            return self._error(403, "invalid Origin")
        self.route, _, self.query = self.path.partition("?")
        if self.route.startswith("/api/") and (self.command, self.route) != ("GET", "/api/health"):
            tokens = self.headers.get_all("X-Orbit-Token", [])
            if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), self.server.api_token.encode()):
                return self._error(403, "invalid or missing X-Orbit-Token")
        if self.route not in ROUTES:
            return self._error(404, "not found")
        if self.command != ROUTES[self.route]:
            return self._error(405, "method not allowed")
        return True

    def do_GET(self):
        if self.route in ("/", "/index.html"):
            try:
                source = self.server.html_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                return self._error(500, "cannot read monitor HTML")
            return self._send(200, inject_web_meta(source, self.server.api_token), page=True)
        if self.route == "/api/health":
            return self._send(200, {"ok": True, "app": "antigravity-orbit",
                                    "version": APP_VERSION, "mode": "standalone-web"})
        params = parse_qs(self.query, keep_blank_values=True)
        service = self.server.service
        try:
            if self.route == "/api/snapshot":
                force = params.get("force", [""])[0].lower() in ("1", "true", "yes")
                result = service.get_snapshot(force_quota_refresh=force)
            elif self.route == "/api/context-health":
                result = service.get_context_health()
            else:
                task_id = params.get("task_id", [""])[0].strip()
                if not task_id:
                    return self._error(400, "task_id is required")
                result = codex_bridge.inspect_task_data(self.server.state_dir, task_id)
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception as exc:
            self.log_error("GET failed: %s", exc)
            return self._error(500, "internal server error")
        self._send(200, result)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch("[0-9]+", lengths[0])):
            return self._error(400, "invalid Content-Length")
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_JSON_BODY_BYTES)) or int(digits) > MAX_JSON_BODY_BYTES:
            return self._error(413, "request body too large")
        length = int(digits)
        raw = self.rfile.read(length)
        if len(raw) != length:
            return self._error(400, "incomplete request body")
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return self._error(400, "invalid JSON")
        if not isinstance(data, dict):
            return self._error(400, "expected JSON object")
        task_id = data.get("task_id")
        force = data.get("force", False)
        if not isinstance(task_id, str) or not task_id.strip():
            return self._error(400, "task_id is required")
        if not isinstance(force, bool):
            return self._error(400, "force must be boolean")
        try:
            cleanup = codex_bridge.cleanup_task_data(self.server.state_dir, task_id.strip(), force=force)
            snapshot = self.server.service.get_snapshot(force_quota_refresh=False)
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception as exc:
            self.log_error("cleanup failed: %s", exc)
            return self._error(500, "internal server error")
        self._send(200, {"ok": bool(cleanup.get("ok")), "cleanup": cleanup, "snapshot": snapshot})


def create_server(host=DEFAULT_HOST, port=DEFAULT_PORT, *, state_dir=None, html_path=None,
                  service=None, api_token=None, allow_remote=False, verbose=False,
                  disable_warmup=False) -> OrbitWebServer:
    return OrbitWebServer((host, port), state_dir=state_dir, html_path=html_path,
                          service=service, api_token=api_token, allow_remote=allow_remote,
                          verbose=verbose, disable_warmup=disable_warmup)


def run_server(host=DEFAULT_HOST, port=DEFAULT_PORT, *, state_dir=None, html_path=None,
               allow_remote=False, open_browser=True, quiet=False, **options) -> int:
    with create_server(host, port, state_dir=state_dir, html_path=html_path,
                       allow_remote=allow_remote, **options) as server:
        display_host = DEFAULT_HOST if host == "0.0.0.0" else ("::1" if host == "::" else host)
        if ":" in display_host and not display_host.startswith("["):
            display_host = f"[{display_host}]"
        url = f"http://{display_host}:{server.server_port}/"
        if not quiet:
            print(f"Antigravity Orbit {APP_VERSION}  {url}", flush=True)
        try:
            if open_browser:
                try:
                    webbrowser.open(url)
                except Exception as exc:
                    if not quiet:
                        print(f"打开浏览器失败：{exc}", file=sys.stderr)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir")
    codex_bridge.add_web_arguments(parser)
    args = parser.parse_args(argv)
    try:
        return run_server(host=args.host, port=args.port, state_dir=args.state_dir,
                          html_path=args.html, open_browser=args.open,
                          allow_remote=args.allow_remote, quiet=args.quiet)
    except (ValueError, OSError) as exc:
        print(f"Web 控制台启动失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
