"""OpenAI-Compatible LLM Provider abstraction, offline ScriptedLLMProvider, and FinOps guard.

Security invariant (V4 §4.4):
  API keys are read strictly from environment variables or the OS credential store.
  NEVER scans shell rc files or spawns login shells to scrape secrets.
"""

from __future__ import annotations

from memcore.timeutil import now_local

import http.client
import json
import ipaddress
from urllib.parse import urlsplit

from memcore.platform.keyring import resolve_api_key
from memcore.privacy import contains_private_turn
from memcore.ingest.redact import redact_prompt_content
import os
import socket
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol



class DailyBudgetExceededError(RuntimeError):
    """Raised when daily prompt token budget (default 200,000) is exceeded."""


class LLMProviderError(RuntimeError):
    """Raised when an LLM request fails or returns an invalid response."""


class PreRequestBlockedError(LLMProviderError):
    """Local pre-flight block (missing key / private turn); no remote call was made."""


@dataclass(frozen=True)
class LLMResponse:
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    estimated_cost_cny: float = 0.0
    model: str = ""


class LLMProvider(Protocol):
    def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        timeout: float = 90.0,
    ) -> LLMResponse: ...


def estimate_cost_cny(
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
    input_cny_per_1m: float = 2.0,
    cache_hit_cny_per_1m: float = 0.2,
    output_cny_per_1m: float = 3.0,
) -> float:
    uncached = max(0, prompt_tokens - cache_hit_tokens)
    cost = (
        (uncached / 1_000_000.0) * input_cny_per_1m
        + (cache_hit_tokens / 1_000_000.0) * cache_hit_cny_per_1m
        + (completion_tokens / 1_000_000.0) * output_cny_per_1m
    )
    return round(cost, 6)


def probe_endpoint_reachable(base_url: str, timeout: float = 2.0) -> tuple[bool, str]:
    """Fast 2s TCP reachability check before remote LLM calls (offline backoff guard)."""
    parsed = urlsplit(base_url)
    host = parsed.hostname
    if not host:
        return False, f"invalid_base_url:{base_url}"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=float(timeout)):
            return True, f"{host}:{port}"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


class OpenAICompatibleProvider:
    """Pure stdlib OpenAI-Compatible client (DeepSeek / OpenAI / Ollama / LM Studio / MLX)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        api_key_env: str = "MEMCORE_API_KEY",
        keychain_service: str = "",
        is_local: bool = False,
        legacy_fallback: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        host = urlsplit(base_url).hostname
        try:
            loopback = ipaddress.ip_address(host or "").is_loopback
        except ValueError:
            loopback = host == "localhost"
        self.is_local = is_local or loopback
        self.api_key = api_key
        if not self.api_key and not self.is_local:
            deepseek = host == "api.deepseek.com"
            if api_key_env and (deepseek or api_key_env != "DEEPSEEK_API_KEY"):
                self.api_key = os.environ.get(api_key_env, "").strip()
            if not self.api_key and keychain_service:
                self.api_key = resolve_api_key("", keychain_service)
            if not self.api_key and deepseek and legacy_fallback:
                self.api_key = (os.environ.get("DEEPSEEK_API_KEY", "").strip()
                                or resolve_api_key(api_key_env) or resolve_api_key("DEEPSEEK_API_KEY"))

    def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        timeout: float = 90.0,
    ) -> LLMResponse:
        if not self.is_local and not self.api_key:
            raise PreRequestBlockedError("Missing API key for remote OpenAI-Compatible provider")

        if not self.is_local:
            if any(contains_private_turn(m["content"]) for m in messages if m["role"] != "system"):
                raise PreRequestBlockedError("private content blocked before request")
            messages = [dict(m, content=redact_prompt_content(m["content"])) for m in messages]
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": float(temperature),
        }
        if response_format is not None:
            payload["response_format"] = response_format

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        # Retries belong to the metered stage, never to the transport.
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise LLMProviderError(f"LLM HTTP request failed: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            cause = type(getattr(exc, "reason", exc)).__name__
            raise LLMProviderError(f"LLM HTTP request failed: {type(exc).__name__}({cause})") from exc

        try:
            data = json.loads(raw)
            content = str(data["choices"][0]["message"]["content"] or "")
            usage = data.get("usage") or {}
            pt = int(usage.get("prompt_tokens") or 0)
            ct = int(usage.get("completion_tokens") or 0)
            hit = int(
                usage.get("prompt_cache_hit_tokens")
                or (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                or 0
            )
            cost = 0.0 if self.is_local else estimate_cost_cny(pt, ct, hit)
            return LLMResponse(
                content=content,
                prompt_tokens=pt,
                completion_tokens=ct,
                cache_hit_tokens=hit,
                estimated_cost_cny=cost,
                model=self.model,
            )
        except Exception as exc:
            raise LLMProviderError(f"Invalid LLM JSON payload: {type(exc).__name__}") from exc


class ScriptedLLMProvider:
    """Deterministic zero-network provider for offline M2 testing & adversarial benchmarks."""

    def __init__(
        self,
        responses: list[LLMResponse | str | Exception] | None = None,
        handler: Callable[[list[dict[str, str]]], LLMResponse | str] | None = None,
        model: str = "scripted-offline",
    ) -> None:
        self._queue: list[LLMResponse | str | Exception] = list(responses or [])
        self._handler = handler
        self.model = model
        self.calls: list[list[dict[str, str]]] = []

    def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        timeout: float = 90.0,
    ) -> LLMResponse:
        _ = (temperature, response_format, timeout)
        self.calls.append(messages)

        if self._handler is not None:
            res = self._handler(messages)
            if isinstance(res, LLMResponse):
                return res
            return LLMResponse(content=str(res), prompt_tokens=120, completion_tokens=60, model=self.model)

        if not self._queue:
            raise LLMProviderError("ScriptedLLMProvider queue exhausted")

        nxt = self._queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if isinstance(nxt, LLMResponse):
            return nxt
        return LLMResponse(content=str(nxt), prompt_tokens=120, completion_tokens=60, model=self.model)


_METER_LOCK = threading.Lock()


def estimate_prompt_tokens(messages: list[dict[str, str]]) -> int:
    """Reserve one unit per UTF-8 byte plus message framing and reply primer."""
    size = 32
    for message in messages:
        content = message["content"]
        size += 12 + len(message["role"]) + max(
            len(content.encode()), len(redact_prompt_content(content).encode())
        )
    return size


class BudgetMeteredProvider:
    """Wrapper enforcing per-call daily prompt-token circuit breaker & live usage metering."""

    def __init__(
        self,
        inner: LLMProvider,
        base_daily_prompt_tokens: int,
        daily_limit: int,
        shared_usage: dict[str, Any] | None = None,
        reservation=None,
    ) -> None:
        self.reservation = reservation
        self.inner = inner
        self.base_daily_prompt_tokens = int(base_daily_prompt_tokens)
        self.daily_limit = int(daily_limit)
        self.usage: dict[str, Any] = (
            shared_usage
            if shared_usage is not None
            else {"prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0, "estimated_cost_cny": 0.0}
        )

    def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        timeout: float = 90.0,
    ) -> LLMResponse:
        estimate = estimate_prompt_tokens(messages)
        with _METER_LOCK:
            spent = self.base_daily_prompt_tokens + self.usage["prompt_tokens"] + self.usage.get("unsettled", 0)
            if self.reservation:
                self.reservation.adjust(estimate, admission=True)
            elif spent + estimate > self.daily_limit:
                raise DailyBudgetExceededError(
                    f"Insufficient prompt budget: spent={spent}, reserve={estimate}, limit={self.daily_limit}"
                )
            self.usage["unsettled"] = self.usage.get("unsettled", 0) + estimate

        # A failed remote request may have reached the service; release only on local pre-flight blocks.
        try:
            resp = self.inner.complete(
                messages, temperature=temperature, response_format=response_format, timeout=timeout,
            )
        except PreRequestBlockedError:
            with _METER_LOCK:
                if self.reservation:
                    self.reservation.adjust(-estimate)
                self.usage["unsettled"] = max(0, int(self.usage.get("unsettled", 0)) - estimate)
            raise
        actual = int(resp.prompt_tokens or 0)
        if actual <= 0:
            actual = estimate
            resp = replace(resp, prompt_tokens=actual)
        with _METER_LOCK:
            if self.reservation:
                self.reservation.adjust(actual - estimate)
            self.usage["unsettled"] -= estimate
            self.usage["prompt_tokens"] += actual
            self.usage["completion_tokens"] = int(self.usage.get("completion_tokens", 0)) + int(resp.completion_tokens)
            self.usage["cache_hit_tokens"] = int(self.usage.get("cache_hit_tokens", 0)) + int(resp.cache_hit_tokens)
            self.usage["estimated_cost_cny"] = round(
                float(self.usage.get("estimated_cost_cny", 0.0)) + float(resp.estimated_cost_cny), 6
            )
        return resp


def get_daily_prompt_tokens(runtime_conn: sqlite3.Connection, day_str: str | None = None) -> int:
    day = day_str or now_local().date().isoformat()
    try:
        row = runtime_conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens), 0) FROM runs WHERE run_at LIKE ?",
            (f"{day}%",),
        ).fetchone()
        held = runtime_conn.execute(
            "SELECT SUM(CAST(value AS INTEGER)) FROM meta WHERE key GLOB ?", (f"prompt_hold:{day}:*",)
        ).fetchone()
        return int(row[0] or 0) + int(held[0] or 0) if row else 0
    except sqlite3.OperationalError as exc:
        raise DailyBudgetExceededError("Cannot verify daily usage") from exc


def check_daily_token_budget(
    runtime_conn: sqlite3.Connection,
    limit: int = 200_000,
    day_str: str | None = None,
) -> int:
    """Enforce daily prompt-token circuit breaker (default 200,000 tokens)."""
    used = get_daily_prompt_tokens(runtime_conn, day_str=day_str)
    if used >= int(limit):
        raise DailyBudgetExceededError(
            f"Daily prompt token budget exceeded: used={used} >= limit={limit}"
        )
    return used
