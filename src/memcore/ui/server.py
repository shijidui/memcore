"""Local HTTP transport. Only the bootstrap URL is printed, once at startup."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import socketserver
import sys
import threading
import webbrowser

from memcore.config import VaultPaths
from .api import ROUTES, Settings, UIApp
from .auth import trusted_request

ASSETS = {"/": ("index.html", "text/html"), "/static/styles.css": ("styles.css", "text/css"),
          "/static/app.js": ("app.js", "text/javascript")}
SECURITY = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
                               "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                               "form-action 'self'",
}
MAX_BODY = 256 * 1024


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def log_request(self, *args):
        pass

    def end_headers(self):
        for key, value in SECURITY.items():
            self.send_header(key, value)
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.reply(405 if code == 501 else code, {"code": "request_denied"})

    def reply(self, status, value, mime="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def parse_request(self):
        if not super().parse_request():
            return False
        self.close_connection = True
        if not trusted_request(self.headers, self.server.server_port, self.command):
            self.send_error(403)
            return False
        # BaseHTTPRequestHandler normalizes leading double slashes.
        if self.requestline.split()[1] != self.path:
            self.send_error(404)
            return False
        self.app = self.server.app
        self.token = self.headers.get("X-MemCore-Session")
        if self.path.startswith("/api/") and self.path != "/api/session":
            if len(self.headers.get_all("X-MemCore-Session", [])) != 1 or not self.app.session.authorized(self.token):
                self.send_error(403)
                return False
        lengths = self.headers.get_all("Content-Length", ["0"])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1 or not lengths[0].isascii()
                or not lengths[0].isdigit() or len(lengths[0]) > 12):
            self.send_error(400)
            return False
        self.size = int(lengths[0])
        if self.size > MAX_BODY:
            self.send_error(413)
            return False
        return True

    def do_GET(self):
        if self.path not in ASSETS:
            return self.send_error(405 if self.path.startswith("/api/") else 404)
        name, mime = ASSETS[self.path]
        try:
            body = files("memcore.ui").joinpath("static", name).read_bytes()
        except OSError:
            return self.send_error(500)
        self.reply(200, body, mime)

    def do_POST(self):
        if not self.path.startswith("/api/"):
            return self.send_error(404)
        if self.size and self.headers.get_content_type() != "application/json":
            return self.send_error(415)
        try:
            raw = self.rfile.read(self.size)
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if len(raw) != self.size or not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return self.send_error(400)
        if self.path == "/api/session":
            session = self.app.session.exchange(data.get("token"))
            return self.reply(200, {"session": session}) if session else self.send_error(403)
        route = self.path[5:]
        interact = route in ROUTES and route != "health" and "X-MemCore-Poll" not in self.headers
        if not self.app.session.authorized(self.token, interact=interact):
            return self.send_error(403)
        status, result = self.app.dispatch(self.path, data)
        try:
            self.reply(status, result)
        except (ValueError, TypeError):
            self.send_error(500)


class UIServer(ThreadingHTTPServer):
    # Let in-flight writes finish before closing on idle or explicit shutdown.
    daemon_threads = False
    allow_reuse_address = False

    def __init__(self, app):
        self.app = app
        self._closed = threading.Event()
        super().__init__(("127.0.0.1", 0), Handler)

    def server_bind(self):
        # Skip HTTPServer's socket.getfqdn("127.0.0.1") reverse DNS lookup (stalls on macOS runners/VPNs).
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        pass  # Never print a traceback with local paths or request data.

    def _watch(self):
        while not self.app.stopping.is_set():
            delay = self.app.session.remaining()
            if not delay:
                break
            self.app.stopping.wait(delay)
        if not self._closed.is_set():
            self.shutdown()

    def serve_forever(self, poll_interval=.1):
        watch = threading.Thread(target=self._watch, daemon=True)
        watch.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            self._closed.set()
            self.app.stopping.set()
            watch.join()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="memcore ui", description="Local memory review dashboard", allow_abbrev=False)
    parser.add_argument("--vault", metavar="PATH")
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--no-daemon", action="store_true")
    parser.add_argument("--idle-minutes", type=float, default=15)
    parser.add_argument("--allow-retracted-history", action="store_true")
    args = parser.parse_args(argv)
    settings = Settings(VaultPaths.from_dir(args.vault), not args.no_daemon, args.allow_retracted_history)
    try:
        app = UIApp(settings, idle_seconds=args.idle_minutes * 60)
    except ValueError:
        parser.error("invalid idle timeout")
    try:
        server = UIServer(app)
    except OSError:
        print("MemCore UI could not bind a loopback port.", file=sys.stderr)
        return 1
    with server:
        url = f"http://127.0.0.1:{server.server_port}/#token={app.session.launch_token}"
        print(url, flush=True)
        if not args.no_open:
            try:
                webbrowser.open(url)
            except (OSError, webbrowser.Error):
                pass
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
