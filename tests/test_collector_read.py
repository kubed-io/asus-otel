"""The collector's read: COL-2, COL-4 to COL-6, COL-9, COL-13 and COL-14, through the fake router."""

from __future__ import annotations

import asyncio
import ssl
import time
from collections.abc import AsyncIterator, Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from asusrouter import AsusData
from asusrouter.error import (
    AsusRouterNotImplementedError,
    AsusRouterSSLCertificateError,
)

from kubed.asus_otel.collector import Collector, ReadOutcome, RequestTracker, ssl_for
from kubed.asus_otel.config import Settings, load_settings
from kubed.asus_otel.groups import categories_for
from tests.fake_router import FakeAsusRouter, Step, fixtures

BASE = {
    "ASUS_OTEL_HOST": "router.example.com",
    "ASUS_OTEL_USERNAME": "admin",
    "ASUS_OTEL_PASSWORD": "not-a-real-password",
}
SETTINGS = load_settings(BASE)

# A self-signed CA (its key discarded) whose Basic Constraints are not marked critical, like a
# stock router's own CA: the case VERIFY_X509_STRICT refuses.
TEST_CA = """\
-----BEGIN CERTIFICATE-----
MIIBizCCATKgAwIBAgIUTpyNNUO3LsJiqTTRW9WdJSy1sS8wCgYIKoZIzj0EAwIw
HDEaMBgGA1UEAwwRYXN1cy1vdGVsIHRlc3QgQ0EwIBcNMjYxMjE2MjMwNDU3WhgP
MjEyNjExMjIyMzA0NTdaMBwxGjAYBgNVBAMMEWFzdXMtb3RlbCB0ZXN0IENBMFkw
EwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE64jfc/i8rMvW0GvV0zGBh6DXLJs1Jxaz
HAUDF160d94AKfX1ggvX0f9RjAxpgXBxRwI9bQ7bRwv7EkXqdoUytqNQME4wHQYD
VR0OBBYEFAoOWz3KD2LkcJAz4hFwjAbytsD0MB8GA1UdIwQYMBaAFAoOWz3KD2Lk
cJAz4hFwjAbytsD0MAwGA1UdEwQFMAMBAf8wCgYIKoZIzj0EAwIDRwAwRAIgMb//
RtD9JtWAVq52jKM0u6dfJewbgaj6ss2wPB3HjScCIBXk9UpaiWSUlsbvFjkj7a+J
UErI8YdEwmCfiVT5ov1M
-----END CERTIFICATE-----
"""


class Reads:
    """A ReadObserver that keeps what it saw."""

    def __init__(self) -> None:
        self.seen: list[tuple[AsusData, ReadOutcome, float, str | None]] = []
        self.login_failures: list[str] = []

    def on_read(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None:
        self.seen.append((category, outcome, seconds, error_type))

    def on_login_failed(self, error_type: str) -> None:
        self.login_failures.append(error_type)

    def outcomes(self) -> dict[AsusData, tuple[ReadOutcome, str | None]]:
        return {c: (o, e) for c, o, _, e in self.seen}


Build = Callable[..., tuple[Collector, list[FakeAsusRouter], Reads]]


@pytest.fixture
async def build() -> AsyncIterator[Build]:
    """A Collector over a fake router whose requests reach the collector's tracker."""
    made: list[FakeAsusRouter] = []

    def make(
        settings: Settings = SETTINGS, script: Iterable[Step] = ()
    ) -> tuple[Collector, list[FakeAsusRouter], Reads]:
        reads = Reads()

        def factory(**kwargs: Any) -> FakeAsusRouter:
            fake = FakeAsusRouter(fixtures(), script=script, **kwargs)
            fake.on_request = lambda s: (
                collector.tracker.request_failed()
                if s is None
                else collector.tracker.request_ended(s)
            )
            made.append(fake)
            return fake

        collector = Collector(settings, router_factory=factory, observer=reads)
        return collector, made, reads

    yield make
    for fake in made:
        await fake.init_kwargs["session"].close()


def reads_of(fake: FakeAsusRouter) -> list[tuple[Any, ...]]:
    return [call for call in fake.calls if call[0] == "async_get_data"]


async def test_poll_reads_enabled_categories_in_order_with_force(build: Build):
    collector, made, _ = build()
    await collector.start()
    (fake,) = made
    inflight = peak = 0
    read = fake.async_get_data

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        try:
            await asyncio.sleep(0)
            return await read(*args, **kwargs)
        finally:
            inflight -= 1

    fake.async_get_data = counted  # type: ignore[method-assign]
    snapshot = await collector.poll_once()

    wanted = categories_for(SETTINGS.categories)
    assert reads_of(fake) == [("async_get_data", c, True) for c in wanted]
    assert peak == 1
    assert set(snapshot.readings) == set(wanted)
    assert collector.latest is snapshot
    assert collector.supported == frozenset(wanted)


async def test_cached_reading_after_error_is_not_fresh(build: Build):
    collector, _, reads = build(script=[Step("async_get_data", AsusData.WAN, "cached")])
    await collector.start()
    snapshot = await collector.poll_once()

    assert AsusData.WAN not in snapshot.readings
    assert set(snapshot.readings) == set(categories_for(SETTINGS.categories)) - {
        AsusData.WAN
    }
    assert reads.outcomes()[AsusData.WAN] == (ReadOutcome.ERROR, "StaleReadingError")
    assert snapshot.up is True


async def test_a_failed_category_does_not_affect_the_others(build: Build):
    collector, _, reads = build(script=[Step("async_get_data", AsusData.CPU, "error")])
    await collector.start()
    snapshot = await collector.poll_once()

    wanted = categories_for(SETTINGS.categories)
    assert set(snapshot.readings) == set(wanted) - {AsusData.CPU}
    assert snapshot.readings[AsusData.RAM] == fixtures()[AsusData.RAM]
    outcomes = reads.outcomes()
    assert outcomes[AsusData.CPU] == (ReadOutcome.ERROR, "AsusRouterConnectionError")
    assert all(
        outcomes[c] == (ReadOutcome.OK, None) for c in wanted if c != AsusData.CPU
    )


async def test_router_is_given_no_fallback_and_strict_ssl(build: Build):
    collector, made, _ = build()
    await collector.start()

    (fake,) = made
    kwargs = fake.init_kwargs
    config = {k.value: v for k, v in kwargs["connection_config"].items()}
    assert config == {"verify_ssl": True, "strict_ssl": True, "allow_fallback": False}
    assert isinstance(kwargs["session"], aiohttp.ClientSession)
    assert kwargs["hostname"] == "router.example.com"
    assert kwargs["use_ssl"] is True
    assert "dumpback" not in kwargs


async def test_certificate_failure_is_a_failed_poll_not_a_downgrade(build: Build):
    # the library raises AsusRouterAccessError from the certificate error (the fake too)
    certificate = AsusRouterSSLCertificateError()
    collector, made, reads = build(
        script=[Step("async_connect", outcome="error", error=certificate)]
    )
    await collector.start()
    snapshot = await collector.poll_once()

    assert snapshot.up is False
    assert snapshot.readings == {}
    # one failed login, named by its innermost library cause; no read observed (MET-21)
    assert reads.login_failures == ["AsusRouterSSLCertificateError"]
    assert reads.seen == []
    (fake,) = made  # one router, never rebuilt with other connection settings
    assert fake.calls == [("async_connect",)]
    config = {k.value: v for k, v in fake.init_kwargs["connection_config"].items()}
    assert config["allow_fallback"] is False and config["verify_ssl"] is True


async def test_snapshot_up_needs_a_login_and_one_category(build: Build):
    every_read_fails = [
        Step("async_get_data", c, "error") for c in categories_for(SETTINGS.categories)
    ]
    collector, _, _ = build(script=every_read_fails)
    await collector.start()
    assert (await collector.poll_once()).up is False  # logged in, read nothing
    second = await collector.poll_once()
    assert second.up is True
    assert second.model == "GT-AX11000"

    collector, made, reads = build(script=[Step("async_connect", outcome="error")])
    await collector.start()
    assert (await collector.poll_once()).up is False  # no login, no reads
    assert reads_of(made[-1]) == []
    assert reads.login_failures == ["AsusRouterConnectionError"]
    again = await collector.poll_once()  # the next poll logs in again
    assert again.up is True
    assert [c for c in made[-1].calls if c[0] != "async_get_data"] == [
        ("async_connect",),
        ("async_connect",),
        ("async_get_identity", False),
    ]


QUICK = SETTINGS.model_copy(update={"timeout": 0.05})
# TIMEOUT plus room for a slow runner; a hang the bound misses lasts the step's delay, 5 s
BOUND = QUICK.timeout + 0.5


async def test_read_timeout_is_an_error(build: Build):
    # the library turns the cancelled request into AsusRouterTimeoutError (the fake too)
    collector, _, reads = build(
        QUICK, script=[Step("async_get_data", AsusData.WAN, delay=5.0)]
    )
    await collector.start()
    snapshot = await collector.poll_once()

    assert AsusData.WAN not in snapshot.readings
    assert reads.outcomes()[AsusData.WAN] == (ReadOutcome.ERROR, "TimeoutError")
    (seconds,) = [s for c, _, s, _ in reads.seen if c == AsusData.WAN]
    assert QUICK.timeout * 0.8 <= seconds < BOUND


async def test_an_unanswered_login_is_bounded_and_fails_the_poll(build: Build):
    """The blackhole: the library swallows the cancellation and its connect returns False."""
    hang = Step("async_connect", delay=5.0)
    collector, made, reads = build(QUICK, script=[hang, hang])

    started = time.monotonic()
    await collector.start()
    assert time.monotonic() - started < BOUND
    started = time.monotonic()
    first = await collector.poll_once()  # reports start's attempt
    second = await collector.poll_once()  # tries again, bounded again
    assert time.monotonic() - started < BOUND

    assert first.up is False and second.up is False
    assert reads.login_failures == ["TimeoutError", "TimeoutError"]
    assert reads.seen == []
    # a connect that gave up is a failed login: identity is never asked after it
    assert made[-1].calls == [("async_connect",), ("async_connect",)]


async def test_the_same_object_as_last_poll_is_stale(build: Build):
    """COL-13: after a 200 the library can hand back its previous state, the same object."""
    collector, _, reads = build(
        script=[
            Step("async_get_data", AsusData.WAN),
            Step("async_get_data", AsusData.WAN, "repeat"),
        ]
    )
    await collector.start()
    first = await collector.poll_once()
    second = await collector.poll_once()

    assert AsusData.WAN in first.readings
    assert AsusData.WAN not in second.readings
    assert reads.outcomes()[AsusData.WAN] == (ReadOutcome.ERROR, "StaleReadingError")
    assert second.readings[AsusData.CPU] is not first.readings[AsusData.CPU]
    third = await collector.poll_once()  # a fresh object again
    assert AsusData.WAN in third.readings


async def test_poll_before_start_is_refused(build: Build):
    collector, _, _ = build()
    with pytest.raises(RuntimeError, match="start"):
        await collector.poll_once()


async def test_an_empty_or_not_implemented_read_is_unsupported_and_missing(
    build: Build,
):
    collector, _, reads = build(
        script=[
            Step("async_get_data", AsusData.SYSINFO, "empty"),
            Step(
                "async_get_data",
                AsusData.VPNC,
                "error",
                error=AsusRouterNotImplementedError(),
            ),
            # an answer from the library with no request, as when it has no endpoint for it
            Step("async_get_data", AsusData.SYSINFO, "cached"),
        ]
    )
    await collector.start()
    first = await collector.poll_once()
    second = await collector.poll_once()

    assert AsusData.SYSINFO not in first.readings
    assert AsusData.VPNC not in first.readings
    assert AsusData.SYSINFO not in second.readings
    unsupported = [(c, e) for c, o, _, e in reads.seen if o is ReadOutcome.UNSUPPORTED]
    assert unsupported == [
        (AsusData.SYSINFO, None),
        (AsusData.VPNC, None),
        (AsusData.SYSINFO, None),
    ]
    assert first.up is True


def test_ssl_for_uses_the_ca_file(tmp_path: Path):
    ca = tmp_path / "ca.pem"
    ca.write_text(TEST_CA)
    context = ssl_for(load_settings({**BASE, "ASUS_OTEL_CA_FILE": str(ca)}))

    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert not context.verify_flags & ssl.VERIFY_X509_STRICT
    subjects = [dict(n[0] for n in c["subject"]) for c in context.get_ca_certs()]
    assert {"commonName": "asus-otel test CA"} in subjects

    assert ssl_for(SETTINGS) is True
    assert ssl_for(load_settings({**BASE, "ASUS_OTEL_VERIFY_SSL": "false"})) is False


async def test_tracker_hears_the_sessions_requests():
    """COL-13 through aiohttp's own trace signals, as the session sends them."""
    tracker = RequestTracker()
    config = tracker.trace_config
    config.freeze()

    async def ended(status: int) -> None:
        response = SimpleNamespace(status=status)
        await config.on_request_end.send(
            None, SimpleNamespace(), SimpleNamespace(response=response)
        )

    async def failed() -> None:
        await config.on_request_exception.send(
            None, SimpleNamespace(), SimpleNamespace()
        )

    mark = tracker.mark()
    assert not tracker.fresh_since(mark)  # nothing asked
    await ended(200)
    assert tracker.fresh_since(mark)
    await failed()
    assert not tracker.fresh_since(mark)  # a request raised after the last answer
    await ended(200)
    assert tracker.fresh_since(mark)  # a retry answered

    mark = tracker.mark()
    await ended(200)
    await ended(401)
    assert not tracker.fresh_since(mark)  # the last answer was not a 200
