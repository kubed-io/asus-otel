"""The collector's loop: COL-4, COL-8, COL-10 to COL-12, with time driven by a fake clock."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import itertools
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import pytest
from asusrouter import AsusData, AsusRouter
from asusrouter.error import (
    AsusRouterAccessError,
    AsusRouterConnectionError,
    AsusRouterNotImplementedError,
    AsusRouterSSLCertificateError,
)
from asusrouter.modules.endpoint.error import AccessError

from kubed.asus_otel.collector import GRACE, Collector, Snapshot
from kubed.asus_otel.config import Settings
from tests.conftest import load_settings
from tests.fake_router import FakeAsusRouter, Reads, Step, fixtures

PASSWORD = "not-a-real-password"
HOST = "router.example.com"
SETTINGS = load_settings(
    {
        "ASUS_OTEL_HOST": HOST,
        "ASUS_OTEL_USERNAME": "admin",
        "ASUS_OTEL_PASSWORD": PASSWORD,
    }
)
LOGGER = "kubed.asus_otel.collector"


class Clock:
    """Monotonic time that moves only when the collector sleeps or a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


@dataclass
class Rig:
    collector: Collector
    clock: Clock
    reads: Reads
    fakes: list[FakeAsusRouter]
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    snapshots: list[Snapshot] = field(default_factory=list)
    starts: list[float] = field(default_factory=list)
    ends: list[float] = field(default_factory=list)
    connects: list[float] = field(default_factory=list)
    returned: dict[AsusData, Any] = field(default_factory=dict)

    @property
    def fake(self) -> FakeAsusRouter:
        (fake,) = self.fakes
        return fake

    def data_calls(self, category: AsusData) -> int:
        return sum(1 for c in self.fake.calls if c[:2] == ("async_get_data", category))

    async def run(self, until: Callable[[Rig], bool]) -> None:
        def seen(snapshot: Snapshot) -> None:
            self.snapshots.append(snapshot)
            assert self.collector.last_poll_started is not None
            self.starts.append(self.collector.last_poll_started)
            self.ends.append(self.clock.now)
            if until(self):
                self.stop.set()

        self.collector.subscribe(seen)
        await asyncio.wait_for(self.until_stopped(), timeout=5)

    async def until_stopped(self) -> None:
        """The loop, cancelled at `stop` as the worker is that runs it."""
        loop = asyncio.create_task(self.collector.run())
        stopped = asyncio.create_task(self.stop.wait())
        await asyncio.wait({loop, stopped}, return_when=asyncio.FIRST_COMPLETED)
        stopped.cancel()
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop


Make = Callable[..., Rig]


@pytest.fixture
async def rig() -> AsyncIterator[Make]:
    made: list[Rig] = []

    def make(
        settings: Settings = SETTINGS,
        script: Iterable[Step] = (),
        read_cost: Callable[[int], float] = lambda _poll: 0.0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> Rig:
        """`read_cost(poll)`: seconds poll number `poll` (from 0) spends in its first read.

        `sleep` replaces the fake clock's sleep between polls.
        """
        clock = Clock()
        reads = Reads()
        fakes: list[FakeAsusRouter] = []

        def factory(**kwargs: Any) -> FakeAsusRouter:
            fake = FakeAsusRouter(fixtures(), script=script, **kwargs)
            fake.on_request = lambda s: (
                collector.tracker.request_failed()
                if s is None
                else collector.tracker.request_ended(s)
            )
            connect, read = fake.async_connect, fake.async_get_data

            async def timed_connect() -> bool:
                made_rig.connects.append(clock.now)
                return await connect()

            async def timed_read(datatype: AsusData, force: bool = False) -> Any:
                if datatype is AsusData.FIRMWARE:
                    clock.now += read_cost(len(made_rig.snapshots))
                value = await read(datatype, force=force)
                made_rig.returned[datatype] = value
                return value

            fake.async_connect = timed_connect  # type: ignore[method-assign]
            fake.async_get_data = timed_read  # type: ignore[method-assign]
            fakes.append(fake)
            return fake

        async def pause(seconds: float) -> None:
            if made_rig.stop.is_set():
                await asyncio.Event().wait()  # until the loop is cancelled
            await (sleep or clock.sleep)(seconds)

        collector = Collector(
            settings, router_factory=factory, observer=reads, clock=clock, sleep=pause
        )
        made_rig = Rig(collector, clock, reads, fakes)
        made.append(made_rig)
        return made_rig

    yield make
    for each in made:
        await each.collector.close()


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in itertools.pairwise(times)]


def refused() -> AsusRouterAccessError:
    return AsusRouterAccessError("Access error", AccessError.CREDENTIALS, {})


async def test_polls_start_every_interval_from_the_last_start(rig: Make):
    r = rig(read_cost=lambda _poll: 5.0)
    await r.run(until=lambda r: len(r.snapshots) == 4)

    assert gaps(r.starts) == [30.0, 30.0, 30.0]
    assert r.clock.sleeps == [25.0, 25.0, 25.0]
    assert all(s.up for s in r.snapshots)
    assert r.collector.consecutive_failures == 0
    assert r.collector.last_success == r.snapshots[-1].taken_at


async def test_an_overrunning_poll_delays_the_next_without_overlap(rig: Make):
    r = rig(read_cost=lambda poll: 45.0 if poll == 1 else 0.0)
    await r.run(until=lambda r: len(r.snapshots) == 4)

    # the second poll ran 45 s: the third starts as it ends, not 30 s after it started
    assert gaps(r.starts) == [30.0, 45.0, 30.0]
    assert r.clock.sleeps == [30.0, 30.0]
    assert all(start >= end for start, end in zip(r.starts[1:], r.ends, strict=False))


async def test_unsupported_category_is_logged_once_and_never_read_again(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.INFO, LOGGER)
    r = rig(
        script=[
            Step(
                "async_get_data",
                AsusData.VPNC,
                "error",
                AsusRouterNotImplementedError(),
            ),
            # the router answers its first read with nothing (COL-8)
            Step("async_get_data", AsusData.SYSINFO, "empty"),
            # a later empty answer is that poll's only: the category stays
            Step("async_get_data", AsusData.WAN),
            Step("async_get_data", AsusData.WAN, "empty"),
        ]
    )
    await r.run(until=lambda r: len(r.snapshots) == 3)

    infos = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.INFO and "not supported" in rec.getMessage()
    ]
    assert len(infos) == 2
    (vpnc,) = [m for m in infos if "vpnc" in m]
    (sysinfo,) = [m for m in infos if "sysinfo" in m]
    assert "vpn" in vpnc.replace("vpnc", "")
    assert "system" in sysinfo
    assert r.data_calls(AsusData.VPNC) == 1
    assert r.data_calls(AsusData.SYSINFO) == 1
    assert r.data_calls(AsusData.WAN) == 3
    assert AsusData.VPNC not in r.collector.supported
    assert AsusData.SYSINFO not in r.collector.supported
    assert AsusData.WAN in r.collector.supported


async def test_refused_login_backs_off_doubling_to_five_minutes(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG, LOGGER)
    r = rig(
        script=[Step("async_connect", outcome="error", error=refused())] * 7
        # after a good login, the library's own re-login inside a read is refused
        + [Step("async_get_data", AsusData.FIRMWARE, "error", refused())]
    )
    errors_in_first_streak: list[str] = []
    refused_poll: list[tuple[Any, ...]] = []

    def until(r: Rig) -> bool:
        if len(r.connects) == 7 and not errors_in_first_streak:
            errors_in_first_streak.extend(
                rec.getMessage()
                for rec in caplog.records
                if rec.levelno >= logging.ERROR
            )
        if len(r.connects) == 8 and not refused_poll:
            refused_poll.extend(c for c in r.fake.calls if c[0] == "async_get_data")
        return len(r.connects) == 9

    await r.run(until=until)

    # waits between login attempts; the eighth logs in, the ninth follows a fresh refusal
    assert gaps(r.connects) == [30.0, 60.0, 120.0, 240.0, 300.0, 300.0, 300.0, 30.0]
    assert len(errors_in_first_streak) == 1
    assert "AsusRouterAccessError" in errors_in_first_streak[0]
    assert "CREDENTIALS" in errors_in_first_streak[0]
    assert [rec.levelno for rec in caplog.records].count(logging.ERROR) == 2
    # the loop keeps starting a poll each interval while it waits (RUN-4)
    assert set(r.clock.sleeps) == {30.0}
    assert r.reads.login_failures == ["AsusRouterAccessError"] * 7
    # the refused read ended that poll's reads before the library could try again
    assert refused_poll == [("async_get_data", AsusData.FIRMWARE, True)]
    assert [s.up for s in r.snapshots] == [False] * (len(r.snapshots) - 1) + [True]
    assert r.collector.consecutive_failures == 0
    assert r.collector.last_success == r.snapshots[-1].taken_at


async def test_certificate_failure_retries_every_interval_with_one_error(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG, LOGGER)
    certificate = Step(
        "async_connect", outcome="error", error=AsusRouterSSLCertificateError()
    )
    r = rig(script=[certificate] * 4)
    await r.run(until=lambda r: len(r.connects) == 5)

    assert gaps(r.connects) == [30.0] * 4
    errors = [
        rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR
    ]
    assert len(errors) == 1
    assert "AsusRouterSSLCertificateError" in errors[0]
    assert r.reads.login_failures == ["AsusRouterSSLCertificateError"] * 4


async def test_starts_and_recovers_when_router_is_down_at_start(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG, LOGGER)
    down = Step("async_connect", outcome="error", error=AsusRouterConnectionError())
    r = rig(script=[down, down])
    failures: list[int] = []

    def until(r: Rig) -> bool:
        failures.append(r.collector.consecutive_failures)
        return len(r.snapshots) == 3

    await r.run(until=until)

    assert [s.up for s in r.snapshots] == [False, False, True]
    assert failures == [1, 2, 0]
    assert gaps(r.connects) == [30.0, 30.0]  # unreachable is no refusal: no backoff
    assert r.collector.last_success == r.snapshots[-1].taken_at
    assert r.reads.login_failures == ["AsusRouterConnectionError"] * 2
    assert not [rec for rec in caplog.records if rec.levelno >= logging.ERROR]
    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 1  # once for the streak


async def test_close_disconnects_once(rig: Make):
    r = rig()
    await r.run(until=lambda r: len(r.snapshots) == 2)
    await r.collector.close()
    await r.collector.close()

    assert r.fake.calls.count(("async_disconnect",)) == 1
    assert r.fake.calls[-1] == ("async_disconnect",)
    assert r.fake.init_kwargs["session"].closed


async def test_stop_abandons_the_poll_in_progress(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """RUN-6: a hanging read does not hold shutdown; nothing is left unretrieved."""
    caplog.set_level(logging.DEBUG, LOGGER)
    contexts: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def capture(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        contexts.append(context)

    loop.set_exception_handler(capture)
    try:
        r = rig(script=[Step("async_get_data", AsusData.WAN, delay=5.0)])

        def reading_wan() -> bool:
            return bool(r.fakes) and r.returned.get(AsusData.CPU) is not None

        async def stop_soon() -> None:
            while not reading_wan():
                await asyncio.sleep(0.001)
            await asyncio.sleep(0.01)  # into WAN's hang
            r.stop.set()

        stopper = asyncio.ensure_future(stop_soon())
        await asyncio.wait_for(r.until_stopped(), timeout=1)
        await stopper
        assert r.collector.latest is None  # the poll was abandoned, not finished
        await r.collector.close()
        await asyncio.sleep(0.01)
        gc.collect()
        await asyncio.sleep(0)
        assert contexts == []
        # retrieved by the collector itself, not caught by its handler for the library
        assert not [rec for rec in caplog.records if "Timeout" in rec.getMessage()]
    finally:
        loop.set_exception_handler(previous)


async def test_errors_never_carry_secrets(rig: Make, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    leak = f"synthetic failure, password={PASSWORD}"
    r = rig(
        script=[
            Step(
                "async_connect", outcome="error", error=AsusRouterConnectionError(leak)
            ),
            Step("async_connect", outcome="error", error=AsusRouterAccessError(leak)),
            Step(
                "async_get_data", AsusData.WAN, "error", AsusRouterConnectionError(leak)
            ),
            Step("async_get_data", AsusData.CPU, "error", RuntimeError(leak)),
        ]
    )
    await r.run(until=lambda r: len(r.snapshots) == 3)

    assert r.snapshots[-1].up
    assert caplog.records
    for rec in caplog.records:
        assert PASSWORD not in rec.getMessage()
        assert rec.exc_info is None
        assert PASSWORD not in (rec.exc_text or "")


async def test_a_lingering_library_task_failure_is_logged_by_type_only(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """The library's shielded connect fails after we stopped waiting; nobody retrieves it.

    It fails most often as close() shuts the session, so that case is covered too.
    """
    # built before capture: the library's own DEBUG line names the host (RUN-5 holds it)
    library = AsusRouter(hostname="router.example.com", username="admin", password="x")
    caplog.set_level(logging.DEBUG)
    contexts: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: contexts.append(context))
    tasks: list[asyncio.Future[None]] = []

    async def ours(error: Exception) -> None:
        raise error

    def drop(error: Exception, *, in_library: bool = True) -> None:
        """Start a task that fails, then drop it, as the library drops its connect."""
        # test-only: the library's own `raise ex`, so the task runs a library coroutine
        coro = library._async_handle_exception(error) if in_library else ours(error)
        tasks.append(asyncio.ensure_future(coro))

    async def collect() -> None:
        await asyncio.sleep(0)
        tasks.clear()
        gc.collect()

    try:
        r = rig()
        await r.run(until=lambda r: len(r.snapshots) == 2)
        drop(AsusRouterConnectionError("Cannot connect to router.example.com:8443"))
        await collect()
        await r.collector.close()
        drop(AsusRouterConnectionError("Cannot connect to router.example.com:8443"))
        # not the library's: even a network-shaped error reaches the handler before ours
        drop(ConnectionRefusedError("ours"), in_library=False)
        drop(AsusRouterConnectionError("ours"), in_library=False)
        await collect()

        assert sorted(type(c["exception"]).__name__ for c in contexts) == [
            "AsusRouterConnectionError",
            "ConnectionRefusedError",
        ]
        assert not [rec for rec in caplog.records if rec.name == "asyncio"]
        assert all(rec.getMessage().count(HOST) == 0 for rec in caplog.records)
        debug = [
            rec.getMessage()
            for rec in caplog.records
            if rec.name == LOGGER and rec.levelno == logging.DEBUG
        ]
        assert sum("AsusRouterConnectionError" in m for m in debug) == 2
    finally:
        loop.set_exception_handler(previous)


async def test_a_library_task_cancelled_at_exit_is_logged_by_type_only(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """asyncio.run() cancels what is left at exit and reports a task, not a future.

    The library's shielded connect is still pending when the process stops; cancelled,
    it ends with its own error, which asyncio.run() hands to the loop's handler.
    """
    library = AsusRouter(hostname="router.example.com", username="admin", password="x")
    caplog.set_level(logging.DEBUG)
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    try:
        r = rig()
        await r.run(until=lambda r: len(r.snapshots) == 1)
        error = AsusRouterConnectionError("Cannot connect to router.example.com:8443")
        task = asyncio.ensure_future(library._async_handle_exception(error))
        await asyncio.wait({task})
        # what asyncio.runners._cancel_all_tasks passes for a task that ended in error
        loop.call_exception_handler(
            {
                "message": "unhandled exception during asyncio.run() shutdown",
                "exception": task.exception(),
                "task": task,
            }
        )
        assert not [rec for rec in caplog.records if rec.name == "asyncio"]
        assert all(rec.getMessage().count(HOST) == 0 for rec in caplog.records)
    finally:
        loop.set_exception_handler(previous)


async def test_snapshot_readings_stay_as_they_were_taken(rig: Make):
    """Ruling 23: the library edits its previous reading in place; a snapshot must not move."""
    r = rig()
    await r.collector.start()
    first = await r.collector.poll_once()

    raw = r.returned[AsusData.BOOTTIME]
    raw["uptime"] = -1  # what the library's next BOOTTIME update does to it
    raw["sentinel"] = {"nested": True}
    second = await r.collector.poll_once()

    assert first.readings[AsusData.BOOTTIME] == fixtures()[AsusData.BOOTTIME]
    assert second.readings[AsusData.BOOTTIME] == fixtures()[AsusData.BOOTTIME]
    # a reading carried in a snapshot is not the object the library keeps editing
    assert second.readings[AsusData.BOOTTIME] is not r.returned[AsusData.BOOTTIME]


async def test_a_failing_subscriber_does_not_stop_the_loop(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    def broken(_snapshot: Snapshot) -> None:
        raise KeyError(PASSWORD)

    r = rig()
    r.collector.subscribe(broken)
    await r.run(until=lambda r: len(r.snapshots) == 2)

    errors = [
        rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR
    ]
    assert len(errors) == 2
    assert all("KeyError" in m and PASSWORD not in m for m in errors)


async def test_a_non_200_data_read_fails_only_its_category(rig: Make):
    """A bare non-200 from a data endpoint is no refused login (connection.py:489)."""
    status_500 = AsusRouterAccessError("Cannot access x, status 500")
    r = rig(script=[Step("async_get_data", AsusData.CPU, "error", status_500)])
    await r.run(until=lambda r: len(r.snapshots) == 2)

    first = r.snapshots[0]
    assert AsusData.CPU not in first.readings
    assert AsusData.RAM in first.readings  # the next category is still read
    assert all(s.up for s in r.snapshots)
    assert len(r.connects) == 1  # the login held
    assert r.data_calls(AsusData.CPU) == 2
    assert gaps(r.starts) == [30.0]


QUICK = SETTINGS.model_copy(update={"timeout": 0.05})
HANG = 5.0  # a hang the bound misses lasts this long


def polled_reads(r: Rig, since: int) -> list[AsusData]:
    return [c[1] for c in r.fake.calls[since:] if c[0] == "async_get_data"]


async def test_a_router_that_stops_answering_ends_the_poll_and_logs_in_once(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """Ruling 40: two unanswered reads in a row end the poll; the next one logs in once."""
    caplog.set_level(logging.DEBUG, LOGGER)
    r = rig(settings=QUICK)
    await r.collector.start()
    assert (await r.collector.poll_once()).up

    every_read = len(r.collector.supported)
    r.fake.script = [Step("async_get_data", delay=HANG)] * every_read
    r.fake.script += [Step("async_connect", delay=HANG)]
    calls = len(r.fake.calls)
    started = time.monotonic()
    outage = await r.collector.poll_once()

    assert time.monotonic() - started < 2 * (QUICK.timeout + GRACE)
    assert len(polled_reads(r, calls)) == 2
    assert outage.up is False and r.collector.latest is outage
    assert outage.readings == {}
    stopped = [rec for rec in caplog.records if "stopped answering" in rec.getMessage()]
    assert [rec.levelno for rec in stopped] == [logging.WARNING]

    calls = len(r.fake.calls)
    started = time.monotonic()
    next_poll = await r.collector.poll_once()  # one login, bounded, and no reads

    assert time.monotonic() - started < QUICK.timeout + GRACE + 0.5
    assert r.fake.calls[calls:] == [("async_connect",)]
    assert next_poll.up is False
    assert r.collector.consecutive_failures == 2

    r.fake.script.clear()  # the router answers again
    assert (await r.collector.poll_once()).up
    assert len(r.connects) == 3


async def test_a_slow_category_between_answers_does_not_end_the_poll(rig: Make):
    """Ruling 40: one slow endpoint never marks the router down."""
    r = rig(
        settings=QUICK,
        script=[
            Step("async_get_data", AsusData.CPU, delay=HANG),
            Step("async_get_data", AsusData.TEMPERATURE, delay=HANG),
        ],
    )
    await r.run(until=lambda r: len(r.snapshots) == 2)

    first = r.snapshots[0]
    assert first.up
    assert AsusData.CPU not in first.readings
    assert AsusData.TEMPERATURE not in first.readings
    assert set(first.readings) == set(r.collector.supported) - {
        AsusData.CPU,
        AsusData.TEMPERATURE,
    }
    assert AsusData.SPEEDTEST_RESULT in r.reads.outcomes()  # read to the end
    assert len(r.connects) == 1  # the login held


def http_503() -> AsusRouterAccessError:
    """A login the router answers 503, raised the way connection.py raises it."""
    try:
        try:
            raise AsusRouterAccessError("Cannot access login.cgi, status 503")
        except AsusRouterAccessError as inner:
            raise AsusRouterAccessError(
                "Cannot access login.cgi. Failed in `async_connect`"
            ) from inner
    except AsusRouterAccessError as exc:
        return exc


async def test_a_non_200_login_is_retried_every_interval_not_refused(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """Ruling 41: without the router's reason, an access error is no refusal."""
    caplog.set_level(logging.DEBUG, LOGGER)
    r = rig(script=[Step("async_connect", outcome="error", error=http_503())] * 4)
    await r.run(until=lambda r: len(r.connects) == 5)

    assert gaps(r.connects) == [30.0] * 4  # no backoff
    assert r.reads.login_failures == ["AsusRouterAccessError"] * 4
    assert not [rec for rec in caplog.records if "refused" in rec.getMessage()]
    warnings = [
        rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING
    ]
    assert warnings == ["login failed: AsusRouterAccessError"]  # once for the streak
    assert r.snapshots[-1].up


async def test_an_empty_speed_test_is_read_until_one_has_run(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """Ruling 25: empty means no speed test yet; only "not implemented" retires it."""
    caplog.set_level(logging.INFO, LOGGER)
    empty = Step("async_get_data", AsusData.SPEEDTEST_RESULT, "empty")
    r = rig(script=[empty, empty])
    await r.run(until=lambda r: len(r.snapshots) == 3)

    assert [AsusData.SPEEDTEST_RESULT in s.readings for s in r.snapshots] == [
        False,
        False,
        True,
    ]
    assert AsusData.SPEEDTEST_RESULT in r.collector.supported
    assert not [rec for rec in caplog.records if "not supported" in rec.getMessage()]

    gone = rig(
        script=[
            empty,
            Step(
                "async_get_data",
                AsusData.SPEEDTEST_RESULT,
                "error",
                AsusRouterNotImplementedError(),
            ),
        ]
    )
    await gone.run(until=lambda r: len(r.snapshots) == 3)
    assert gone.data_calls(AsusData.SPEEDTEST_RESULT) == 2
    assert AsusData.SPEEDTEST_RESULT not in gone.collector.supported


async def test_a_first_read_that_errors_keeps_the_category_on_probe(rig: Make):
    """Ruling 26: the start probe ends on an answer; an error or timeout is not one."""
    r = rig(
        script=[
            Step("async_get_data", AsusData.SYSINFO, "error"),
            Step("async_get_data", AsusData.SYSINFO, "empty"),
        ]
    )
    await r.run(until=lambda r: len(r.snapshots) == 3)

    # its first answer, in the second poll, is empty: it is retired then
    assert r.data_calls(AsusData.SYSINFO) == 2
    assert AsusData.SYSINFO not in r.collector.supported


async def test_a_failing_observer_does_not_stop_the_loop(
    rig: Make, caplog: pytest.LogCaptureFixture
):
    """Ruling 27: an observer is guarded like a subscriber."""

    def broken(*_args: Any) -> None:
        raise KeyError(PASSWORD)

    r = rig(script=[Step("async_connect", outcome="error")])
    r.reads.on_read = broken  # type: ignore[method-assign]
    r.reads.on_login_failed = broken  # type: ignore[method-assign]
    await r.run(until=lambda r: len(r.snapshots) == 3)

    assert [s.up for s in r.snapshots] == [False, True, True]
    errors = [
        rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR
    ]
    assert errors
    assert set(errors) == {"the read observer failed: KeyError"}


async def test_stop_during_the_wait_between_polls_returns_promptly(rig: Make):
    """Ruling 27: setting stop while the loop waits for the next poll ends run()."""
    waits: list[float] = []

    async def real_sleep(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.sleep(seconds)  # 30 s of real time, unless stop cuts it short

    r = rig(sleep=real_sleep)
    loop = asyncio.get_running_loop()
    r.collector.subscribe(lambda _s: loop.call_later(0.01, r.stop.set))
    started = time.monotonic()
    await asyncio.wait_for(r.until_stopped(), timeout=2)

    assert time.monotonic() - started < 1.0
    assert waits == [30.0]
    assert r.collector.latest is not None
