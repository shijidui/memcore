"""One-time bootstrap, session expiry and browser request boundaries."""
from __future__ import annotations

import hmac
import math
import secrets
import threading
import time


def trusted_request(headers, port: int, method: str) -> bool:
    hosts = headers.get_all("Host", [])
    if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return False
    origins = headers.get_all("Origin", [])
    if origins and origins != ["http://" + hosts[0]]:
        return False
    site = headers.get_all("Sec-Fetch-Site", [])
    return not site or site == ["same-origin"] or (method == "GET" and site == ["none"])


def _matches(value, expected):
    return bool(expected and isinstance(value, str) and value.isascii() and hmac.compare_digest(value, expected))


class Session:
    def __init__(self, idle_seconds=900, clock=time.monotonic):
        if not math.isfinite(idle_seconds) or not 0 < idle_seconds <= threading.TIMEOUT_MAX:
            raise ValueError("invalid idle timeout")
        self.lock = threading.Lock()
        self.clock = clock
        self.idle_seconds = idle_seconds
        self.deadline = clock() + idle_seconds
        self.launch_token = secrets.token_urlsafe(32)
        self._session = None

    def exchange(self, token):
        with self.lock:
            if self.clock() >= self.deadline or not _matches(token, self.launch_token):
                return None
            self.launch_token = None
            self._session = secrets.token_urlsafe(32)
            return self._session

    def authorized(self, value, *, interact=False):
        with self.lock:
            now = self.clock()
            if now >= self.deadline or not _matches(value, self._session):
                return False
            if interact:
                self.deadline = now + self.idle_seconds
            return True

    def remaining(self):
        with self.lock:
            return max(0, self.deadline - self.clock())
