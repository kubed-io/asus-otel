"""The health endpoints (RUN-4), over a real Collector and the fake router."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from aiohttp.test_utils import TestClient, TestServer
from asusrouter.error import AsusRouterAccessError
from asusrouter.modules.endpoint.error import AccessError

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.health import make_app
from tests.conftest import MakeCollector
from tests.fake_router import Step

INTERVAL = 30.0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@asynccontextmanager
async def client(
    collector: Collector, clock: Callable[[], float]
) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(make_app(collector, INTERVAL, clock))) as c:
        yield c


async def status(c: TestClient, path: str) -> int:
    async with c.get(path) as response:
        return response.status


def refusal() -> AsusRouterAccessError:
    return AsusRouterAccessError("Access error", AccessError.CREDENTIALS, {})


@pytest.fixture
def clock() -> Clock:
    return Clock()


async def test_health_is_200_while_polls_start(
    collector_over_fake: MakeCollector, clock: Clock
) -> None:
    collector, _ = await collector_over_fake(clock=clock)
    async with client(collector, clock) as c:
        # alive from the start, before the first poll has begun
        assert await status(c, "/health") == 200
        await collector.poll_once()
        clock.now += 3 * INTERVAL
        assert await status(c, "/health") == 200


async def test_health_is_503_after_three_missed_intervals(
    collector_over_fake: MakeCollector, clock: Clock
) -> None:
    collector, _ = await collector_over_fake(clock=clock)
    async with client(collector, clock) as c:
        await collector.poll_once()
        clock.now += 3 * INTERVAL + 1
        assert await status(c, "/health") == 503
        await collector.poll_once()
        assert await status(c, "/health") == 200


async def test_health_stays_200_through_a_login_backoff(
    collector_over_fake: MakeCollector, clock: Clock
) -> None:
    """A refused login backs off (COL-10); liveness must not restart it from scratch."""
    refused = [Step("async_connect", outcome="error", error=refusal())] * 3
    collector, fake = await collector_over_fake(clock=clock, script=refused)
    async with client(collector, clock) as c:
        for _ in range(4):
            await collector.poll_once()
            clock.now += INTERVAL
            assert await status(c, "/health") == 200
            assert await status(c, "/ready") == 503
        # the backoff held: fewer logins than polls
        assert sum(1 for call in fake.calls if call == ("async_connect",)) < 4


async def test_ready_is_503_until_a_login_and_after_three_failures(
    collector_over_fake: MakeCollector, clock: Clock
) -> None:
    down = [Step("async_get_data", outcome="error")] * 200
    collector, fake = await collector_over_fake(["system"], clock=clock)
    async with client(collector, clock) as c:
        assert await status(c, "/ready") == 503
        await collector.poll_once()
        assert await status(c, "/ready") == 200
        fake.script.extend(down)
        for failures in (1, 2):
            await collector.poll_once()
            assert collector.consecutive_failures == failures
            assert await status(c, "/ready") == 200
        await collector.poll_once()
        assert await status(c, "/ready") == 503
        fake.script.clear()
        await collector.poll_once()
        assert await status(c, "/ready") == 200


async def test_bodies_hold_only_the_last_success_time(
    collector_over_fake: MakeCollector, clock: Clock
) -> None:
    failed_login = [Step("async_connect", outcome="error")]
    collector, _ = await collector_over_fake(clock=clock, script=failed_login)
    async with client(collector, clock) as c:
        for path in ("/health", "/ready"):
            async with c.get(path) as response:
                assert await response.json() == {"last_success": None}
        await collector.poll_once()  # the failed login
        await collector.poll_once()  # logs in again, and reads
        assert collector.last_success is not None
        for path in ("/health", "/ready"):
            async with c.get(path) as response:
                body = await response.json()
                assert response.content_type == "application/json"
            assert list(body) == ["last_success"]
            assert datetime.fromisoformat(body["last_success"]) == (
                collector.last_success
            )
