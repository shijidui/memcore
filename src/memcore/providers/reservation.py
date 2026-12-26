"""Short runtime-DB transactions. No vault lock or DB transaction across a model call."""
from __future__ import annotations

from memcore.timeutil import today_local_str

from contextlib import closing
from uuid import uuid4

from memcore.providers.llm import DailyBudgetExceededError, get_daily_prompt_tokens
from memcore.storage.runtime_db import open_runtime_db


class PromptReservation:
    def __init__(self, db, day, limit, fixed_day=False, cfg=None):
        self.cfg = cfg
        self.db = db
        self.day = day
        self.limit = limit
        self.fixed_day = fixed_day
        self.key = f"prompt_hold:{day}:{uuid4().hex}"

    def adjust(self, delta, *, admission=False):
        with closing(open_runtime_db(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if admission:
                if not self.fixed_day and today_local_str(self.cfg) != self.day:
                    raise DailyBudgetExceededError("Date changed during batch; retry under new budget")
                if get_daily_prompt_tokens(conn, self.day) + delta > self.limit:
                    raise DailyBudgetExceededError("Insufficient daily budget including in-flight calls")
            conn.execute(
                "INSERT INTO meta(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
                (self.key, delta),
            )
            if delta < 0:
                conn.execute("DELETE FROM meta WHERE key=? AND CAST(value AS INTEGER)<=0", (self.key,))


def settle(conn, key, accounted):
    """Transfer known usage to runs atomically, leaving uncertain charges reserved."""
    if key:
        conn.execute("UPDATE meta SET value=value-? WHERE key=?", (accounted, key))
        conn.execute("DELETE FROM meta WHERE key=? AND CAST(value AS INTEGER)<=0", (key,))


def maybe_retry_backoff(provider, exc: Exception, attempt: int) -> None:
    """Short exponential backoff for transient remote LLM errors; zero delay in offline tests."""
    import time
    from memcore.providers.llm import LLMProviderError, PreRequestBlockedError, ScriptedLLMProvider

    if isinstance(exc, PreRequestBlockedError) or not isinstance(exc, LLMProviderError):
        return
    if isinstance(getattr(provider, "inner", provider), ScriptedLLMProvider):
        return
    time.sleep(min(6.0, 2.0 * (attempt + 1)))
