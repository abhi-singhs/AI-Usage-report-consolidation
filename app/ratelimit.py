"""Async rate limiting for the GitHub REST API.

Handles three separate concerns:

* **pacing** - a minimum interval between any two requests, plus a longer minimum
  interval between "create export" calls (the expensive ones).
* **primary rate limits** - reads ``x-ratelimit-remaining`` / ``x-ratelimit-reset``
  and proactively parks all callers until the reset when the budget runs low.
* **secondary rate limits** - honours ``retry-after`` on 403/429 responses.

A single :class:`RateLimiter` instance is shared by every request in a job, so a
403 seen by one worker pauses every other worker too.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .logging_setup import get_logger

log = get_logger(__name__)


@dataclass
class RateLimitState:
    """Snapshot of what we last learned about our rate limit budget."""

    limit: int | None = None
    remaining: int | None = None
    used: int | None = None
    reset_at: float | None = None
    resource: str | None = None
    paused_until: float | None = None
    pause_reason: str | None = None
    waits: int = 0
    retries: int = 0
    requests: int = 0

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        return {
            "limit": self.limit,
            "remaining": self.remaining,
            "used": self.used,
            "resource": self.resource,
            "reset_in": max(0, round(self.reset_at - now)) if self.reset_at else None,
            "paused_for": max(0, round(self.paused_until - now)) if self.paused_until else None,
            "pause_reason": self.pause_reason,
            "waits": self.waits,
            "retries": self.retries,
            "requests": self.requests,
        }


def _to_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class RateLimiter:
    """Shared pacing + backoff coordinator."""

    max_concurrency: int = 2
    request_min_interval: float = 0.15
    create_min_interval: float = 1.0
    rate_limit_floor: int = 25
    max_retries: int = 6
    base_backoff: float = 2.0
    max_backoff: float = 60.0
    max_sleep: float = 900.0
    on_event: Callable[[str, dict[str, Any]], None] | None = None
    sleep: Callable[[float], Any] = asyncio.sleep
    clock: Callable[[], float] = time.time

    state: RateLimitState = field(default_factory=RateLimitState)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _sem: asyncio.Semaphore | None = field(default=None, repr=False)
    _last_request: float = field(default=0.0, repr=False)
    _last_create: float = field(default=0.0, repr=False)
    _resume_at: float = field(default=0.0, repr=False)

    def __post_init__(self) -> None:
        self._sem = asyncio.Semaphore(self.max_concurrency)

    # -- notification -------------------------------------------------

    def _emit(self, kind: str, **payload: Any) -> None:
        if self.on_event:
            self.on_event(kind, payload)

    # -- gates --------------------------------------------------------

    def slot(self) -> "asyncio.Semaphore":
        """Concurrency gate for parallel work (use as an async context manager)."""
        assert self._sem is not None
        return self._sem

    async def acquire(self, *, kind: str = "read") -> None:
        """Wait until it is polite to issue the next request."""
        while True:
            async with self._lock:
                now = self.clock()
                waits: list[float] = []

                if self._resume_at > now:
                    waits.append(self._resume_at - now)
                if self.request_min_interval > 0:
                    waits.append(self._last_request + self.request_min_interval - now)
                if kind == "create" and self.create_min_interval > 0:
                    waits.append(self._last_create + self.create_min_interval - now)

                delay = max([w for w in waits if w > 0], default=0.0)
                if delay <= 0:
                    self._last_request = now
                    if kind == "create":
                        self._last_create = now
                    self.state.requests += 1
                    return
                self.state.waits += 1

            log.debug(
                "pacing wait",
                step="pace",
                kind=kind,
                seconds=round(delay, 3),
                waits=self.state.waits,
            )
            await self.sleep(min(delay, self.max_sleep))

    async def pause(self, seconds: float, reason: str) -> None:
        """Park every caller for ``seconds``."""
        seconds = max(0.0, min(seconds, self.max_sleep))
        if seconds <= 0:
            return
        async with self._lock:
            resume = self.clock() + seconds
            self._resume_at = max(self._resume_at, resume)
            self.state.paused_until = self._resume_at
            self.state.pause_reason = reason
        self._emit("rate_limit_pause", seconds=round(seconds, 1), reason=reason)
        log.warning(
            "rate limit pause",
            step="rate_limit_pause",
            seconds=round(seconds, 1),
            reason=reason,
            remaining=self.state.remaining,
        )
        await self.sleep(seconds)
        async with self._lock:
            if self.clock() >= self._resume_at:
                self.state.paused_until = None
                self.state.pause_reason = None
                log.info("rate limit resumed", step="rate_limit_resume", reason=reason)

    # -- response handling --------------------------------------------

    def observe(self, headers: Mapping[str, str]) -> None:
        """Record rate limit headers from a response."""
        lower = {k.lower(): v for k, v in headers.items()}
        limit = _to_int(lower.get("x-ratelimit-limit"))
        remaining = _to_int(lower.get("x-ratelimit-remaining"))
        used = _to_int(lower.get("x-ratelimit-used"))
        reset = _to_float(lower.get("x-ratelimit-reset"))
        resource = lower.get("x-ratelimit-resource")

        if limit is not None:
            self.state.limit = limit
        if remaining is not None:
            self.state.remaining = remaining
        if used is not None:
            self.state.used = used
        if reset is not None:
            self.state.reset_at = reset
        if resource:
            self.state.resource = resource

        if remaining is not None:
            log.debug(
                "rate limit budget",
                step="rate_limit_observe",
                resource=self.state.resource,
                remaining=remaining,
                limit=self.state.limit,
                used=self.state.used,
            )

    async def guard_budget(self) -> None:
        """Pause until the window resets when the remaining budget is low."""
        remaining = self.state.remaining
        reset_at = self.state.reset_at
        if remaining is None or remaining > self.rate_limit_floor:
            return
        log.warning(
            "rate limit budget below the floor",
            step="rate_limit_guard",
            remaining=remaining,
            floor=self.rate_limit_floor,
        )
        if not reset_at:
            await self.pause(self.base_backoff, "rate limit budget low")
            return
        wait = reset_at - self.clock() + 1.0
        if wait > 0:
            await self.pause(wait, f"rate limit budget low ({remaining} left)")

    def retry_after(self, headers: Mapping[str, str]) -> float | None:
        """Parse ``retry-after`` (seconds, or an HTTP date) into a delay."""
        lower = {k.lower(): v for k, v in headers.items()}
        raw = lower.get("retry-after")
        if raw is not None:
            seconds = _to_float(raw)
            if seconds is not None:
                return max(0.0, seconds)
            try:
                from email.utils import parsedate_to_datetime

                target = parsedate_to_datetime(raw)
                if target is not None:
                    return max(0.0, target.timestamp() - self.clock())
            except (TypeError, ValueError):
                return None
        reset = _to_float(lower.get("x-ratelimit-reset"))
        if reset is not None and _to_int(lower.get("x-ratelimit-remaining")) == 0:
            return max(0.0, reset - self.clock() + 1.0)
        return None

    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with full jitter."""
        window = min(self.max_backoff, self.base_backoff * (2 ** max(0, attempt - 1)))
        return random.uniform(window / 2, window)

    async def backoff(self, attempt: int, reason: str) -> None:
        delay = self.backoff_delay(attempt)
        self.state.retries += 1
        self._emit("retry", attempt=attempt, seconds=round(delay, 1), reason=reason)
        log.warning(
            "backing off before retry",
            step="backoff",
            attempt=attempt,
            seconds=round(delay, 1),
            reason=reason,
            retries=self.state.retries,
        )
        await self.sleep(delay)

    def snapshot(self) -> dict[str, Any]:
        return self.state.as_dict(self.clock())
