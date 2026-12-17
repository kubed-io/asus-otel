"""COL-15: the collector holds a client the router briefly stops listing as connected, and
keeps a name the router swaps for the MAC; through poll_once over the fake router."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest
from asusrouter import AsusData
from asusrouter.modules.client import AsusClient, AsusClientConnection
from asusrouter.modules.connection import ConnectionState
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.config import load_settings
from kubed.asus_otel.events import Event, EventDetector
from kubed.asus_otel.metrics import register_observables
from tests.conftest import ROUTER_ENV, MakeCollector, points
from tests.fake_router import FakeAsusRouter, fixtures

GROUPS = frozenset({"clients", "client"})
WIRED = "02:00:00:00:00:0C"  # device-13, connected over a cable in the recording
HOLD = 120  # the default ASUS_OTEL_CLIENT_HOLD


class Clock:
    """The collector's monotonic clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Polled:
    """A real Collector over the fake, its client observables and events registered."""

    def __init__(self, collector: Collector, fake: FakeAsusRouter, clock: Clock):
        self.collector = collector
        self.fake = fake
        self.clock = clock
        self.reader = InMemoryMetricReader()
        self.provider = MeterProvider(metric_readers=[self.reader])
        register_observables(
            self.provider.get_meter("hold"), lambda: collector.latest, GROUPS
        )
        detector = EventDetector(
            load_settings({**ROUTER_ENV, "ASUS_OTEL_CLIENT_EVENTS": "true"})
        )
        self.events: list[list[Event]] = []
        collector.subscribe(lambda s: self.events.append(detector.observe(s)))

    async def poll(self, after: float = 0) -> None:
        self.clock.now += after
        await self.collector.poll_once()

    def edit(self, change: Callable[[dict[str, AsusClient]], None]) -> None:
        """From the next read on, the fake answers the recording, changed."""
        reading = copy.deepcopy(fixtures()[AsusData.CLIENTS])
        change(reading)
        self.fake.fixtures[AsusData.CLIENTS] = reading

    def wired(self) -> int:
        """How many clients asus.clients.connected counts as wired."""
        return next(
            v
            for a, v in points(self.reader, "asus.clients.connected")
            if a["asus.connection.type"] == "wired"
        )

    def info(self, mac: str) -> dict[str, Any] | None:
        """asus.client.info's attributes for `mac`, None when it is not observed."""
        found = [
            a
            for a, _ in points(self.reader, "asus.client.info")
            if a["asus.client.mac"] == mac
        ]
        return found[0] if found else None


async def polled(make: MakeCollector, **env: str) -> Polled:
    clock = Clock()
    collector, fake = await make(
        GROUPS, clock=clock, env={f"ASUS_OTEL_{k}": v for k, v in env.items()}
    )
    return Polled(collector, fake, clock)


def dropped(clients: dict[str, AsusClient]) -> None:
    del clients[WIRED]


def listed_offline(clients: dict[str, AsusClient]) -> None:
    clients[WIRED].state = ConnectionState.DISCONNECTED
    clients[WIRED].connection = AsusClientConnection()


def named_by_mac(clients: dict[str, AsusClient]) -> None:
    clients[WIRED].description.name = WIRED


async def test_a_wired_client_dropped_for_a_poll_is_still_connected(
    collector_over_fake,
):
    run = await polled(collector_over_fake)
    await run.poll()
    assert run.wired() == 9

    for change in (dropped, listed_offline):
        run.edit(change)
        await run.poll(30)
        assert run.wired() == 9, change.__name__
        attributes = run.info(WIRED)
        assert attributes is not None
        assert attributes["asus.connection.type"] == "wired"
        assert attributes["asus.client.ip"] == "192.0.2.13"
        # nor did it leave, for the event detector
        assert run.events[-1] == []


async def test_a_held_client_drops_after_the_hold(collector_over_fake):
    run = await polled(collector_over_fake)
    await run.poll()
    run.edit(listed_offline)

    await run.poll(HOLD)
    assert run.wired() == 9
    await run.poll(1)
    assert run.wired() == 8
    attributes = run.info(WIRED)
    assert attributes is not None
    assert "asus.connection.type" not in attributes
    assert [e.name for e in run.events[-1]] == ["asus.client.disconnected"]


async def test_a_name_that_turns_into_the_mac_keeps_the_last_name(
    collector_over_fake,
):
    run = await polled(collector_over_fake)
    await run.poll()
    run.edit(named_by_mac)

    await run.poll(HOLD * 10)
    attributes = run.info(WIRED)
    assert attributes is not None
    assert attributes["asus.client.name"] == "device-13"

    def nameless(clients: dict[str, AsusClient]) -> None:
        clients[WIRED].description.name = ""

    run.edit(nameless)
    await run.poll(30)
    attributes = run.info(WIRED)
    assert attributes is not None
    assert attributes["asus.client.name"] == "device-13"


@pytest.mark.parametrize(
    ("hold", "wired", "name", "connection"),
    [
        ("120", 9, "device-13", "wired"),
        # a hold of 0 passes the reading through, names included
        ("0", 8, WIRED, None),
    ],
)
async def test_the_hold_setting_decides(
    collector_over_fake, hold, wired, name, connection
):
    run = await polled(collector_over_fake, CLIENT_HOLD=hold)
    await run.poll()

    def offline_and_named_by_mac(clients: dict[str, AsusClient]) -> None:
        listed_offline(clients)
        named_by_mac(clients)

    run.edit(offline_and_named_by_mac)
    await run.poll(30)

    assert run.wired() == wired
    attributes = run.info(WIRED)
    assert attributes is not None
    assert attributes["asus.client.name"] == name
    assert attributes.get("asus.connection.type") == connection
