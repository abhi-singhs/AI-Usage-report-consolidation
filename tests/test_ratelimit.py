"""Rate limiter pacing, budget guarding and backoff."""

from __future__ import annotations

import time

import pytest

from app.ratelimit import RateLimiter


class FakeClock:
    """Deterministic clock whose sleeps just advance time."""

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


def make(clock: FakeClock, **kwargs) -> RateLimiter:
    return RateLimiter(clock=clock.time, sleep=clock.sleep, **kwargs)


async def test_request_min_interval_paces_calls(clock):
    limiter = make(clock, request_min_interval=1.0, create_min_interval=0.0)
    await limiter.acquire()
    await limiter.acquire()
    assert pytest.approx(sum(clock.slept), rel=1e-6) == 1.0
    assert limiter.state.requests == 2


async def test_create_interval_is_longer_than_read_interval(clock):
    limiter = make(clock, request_min_interval=0.1, create_min_interval=5.0)
    await limiter.acquire(kind="create")
    clock.now += 0.2
    await limiter.acquire(kind="create")
    assert sum(clock.slept) >= 4.5


async def test_observe_records_headers(clock):
    limiter = make(clock)
    limiter.observe(
        {
            "X-RateLimit-Limit": "5000",
            "x-ratelimit-remaining": "17",
            "x-ratelimit-reset": str(clock.now + 60),
            "x-ratelimit-resource": "core",
        }
    )
    snapshot = limiter.snapshot()
    assert snapshot["limit"] == 5000
    assert snapshot["remaining"] == 17
    assert snapshot["resource"] == "core"
    assert 55 <= snapshot["reset_in"] <= 61


async def test_guard_budget_waits_for_reset_when_low(clock):
    limiter = make(clock, rate_limit_floor=25)
    limiter.observe({"x-ratelimit-remaining": "3", "x-ratelimit-reset": str(clock.now + 30)})
    await limiter.guard_budget()
    assert sum(clock.slept) >= 30


async def test_guard_budget_noop_when_plenty_left(clock):
    limiter = make(clock, rate_limit_floor=25)
    limiter.observe({"x-ratelimit-remaining": "900", "x-ratelimit-reset": str(clock.now + 30)})
    await limiter.guard_budget()
    assert clock.slept == []


async def test_pause_blocks_other_callers(clock):
    limiter = make(clock, request_min_interval=0.0, create_min_interval=0.0)
    await limiter.pause(10, "secondary rate limit")
    clock.slept.clear()
    clock.now -= 10  # simulate a caller that started before the pause elapsed
    await limiter.acquire()
    assert sum(clock.slept) >= 9


def test_retry_after_seconds_and_http_date(clock):
    limiter = make(clock)
    assert limiter.retry_after({"retry-after": "42"}) == 42.0
    assert limiter.retry_after({}) is None
    reset = limiter.retry_after(
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(clock.now + 20)}
    )
    assert 20 <= reset <= 22


def test_retry_after_parses_http_date():
    limiter = RateLimiter()
    future = time.time() + 30
    stamp = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(future))
    assert 20 <= limiter.retry_after({"retry-after": stamp}) <= 35


def test_backoff_grows_and_is_capped():
    limiter = RateLimiter(base_backoff=2.0, max_backoff=20.0)
    assert limiter.backoff_delay(1) <= 2.0
    assert limiter.backoff_delay(3) <= 8.0
    assert limiter.backoff_delay(20) <= 20.0
