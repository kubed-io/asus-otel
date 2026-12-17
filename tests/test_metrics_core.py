"""Metrics: the router, system, temperature and traffic groups (MET-1 to MET-8), and the poll's
own instruments (MET-20, MET-21), from a real Collector over the fake router."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from asusrouter import AsusData
from asusrouter.modules.wlan import Wlan
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    Gauge,
    Histogram,
    InMemoryMetricReader,
    Sum,
)

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.groups import ALL_GROUPS
from kubed.asus_otel.metrics import PollInstruments, register_observables
from scripts.fixtures import from_json
from tests.conftest import Harness, MakeCollector, collect, points
from tests.fake_router import Step, fixtures

CORE = frozenset({"system", "temperature", "traffic"})
ROUTER_NAMES = {
    "asus.router.up",
    "asus.router.info",
    "asus.firmware.update_available",
    "system.uptime",
}
KIB = 1024
MIB = 1024 * 1024


async def observed(
    harness: Harness,
    make: MakeCollector,
    groups: frozenset[str] = CORE,
    **kwargs: Any,
) -> tuple[Collector, InMemoryMetricReader]:
    """A collector polled once, its observables registered for `groups`."""
    provider, reader = harness
    meter = provider.get_meter("test")
    collector, _ = await make(groups, observer=PollInstruments(meter), **kwargs)
    register_observables(meter, lambda: collector.latest, groups)
    await collector.poll_once()
    return collector, reader


def shape(reader: InMemoryMetricReader, name: str) -> tuple[str, str, bool | None]:
    """(kind, unit, monotonic) of `name`: a gauge, a counter, an updowncounter, a histogram."""
    metric = collect(reader)[name]
    data = metric.data
    if isinstance(data, Sum):
        assert data.aggregation_temporality is AggregationTemporality.CUMULATIVE
        kind = "counter" if data.is_monotonic else "updowncounter"
        return kind, metric.unit, data.is_monotonic
    if isinstance(data, Gauge):
        return "gauge", metric.unit, None
    assert isinstance(data, Histogram)
    return "histogram", metric.unit, None


def with_reading(category: AsusData, edit: Any) -> dict[AsusData, Any]:
    """The recorded fixture for `category`, changed by `edit(reading)`."""
    reading = copy.deepcopy(fixtures()[category])
    edit(reading)
    return {category: reading}


# MET-3: units

UNITLESS = {
    "asus.router.up",
    "asus.router.info",
    "asus.firmware.update_available",
    "asus.wan.connected",
    "asus.wan.info",
    "asus.port.up",
    "asus.vpn.up",
    "asus.client.online",
}


async def test_boolean_and_info_gauges_have_no_unit(
    telemetry_harness: Harness, collector_over_fake
):
    """Ruling 43: no unit, so Prometheus adds no `_ratio` (CPU utilization keeps its `1`)."""
    _, reader = await observed(telemetry_harness, collector_over_fake, ALL_GROUPS)

    units = {name: metric.unit for name, metric in collect(reader).items()}
    assert {name: units[name] for name in UNITLESS} == dict.fromkeys(UNITLESS, "")


# MET-5: router


async def test_router_up_follows_the_last_poll(
    telemetry_harness: Harness, collector_over_fake
):
    provider, reader = telemetry_harness
    meter = provider.get_meter("test")
    collector, _ = await collector_over_fake(
        (), script=[Step("async_connect", outcome="error")]
    )
    register_observables(meter, lambda: collector.latest, frozenset())

    await collector.poll_once()  # the login fails: nothing read
    assert points(reader, "asus.router.up") == [({}, 0)]
    assert shape(reader, "asus.router.up") == ("gauge", "", None)

    await collector.poll_once()  # logged in again
    assert points(reader, "asus.router.up") == [({}, 1)]


async def test_router_info_carries_model_and_firmware(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert points(reader, "asus.router.info") == [
        (
            {
                "asus.router.model": "GT-AX11000",
                "asus.firmware.version": "3.0.0.4.388.24607_g7cfcc92",
            },
            1,
        )
    ]
    assert shape(reader, "asus.router.info") == ("gauge", "", None)


async def test_firmware_update_available_is_zero_without_an_update(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    # the recorded router: state false, nothing available
    assert points(reader, "asus.firmware.update_available") == [({}, 0)]
    assert shape(reader, "asus.firmware.update_available") == ("gauge", "", None)


async def test_firmware_update_available_names_the_available_version(
    telemetry_harness, collector_over_fake
):
    def offer(reading: dict[str, Any]) -> None:
        reading["state"] = True
        reading["available"] = from_json(
            {"$type": "Firmware", "value": "3.0.0.4.388.25000_g0000000"}
        )

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        readings=with_reading(AsusData.FIRMWARE, offer),
    )

    assert points(reader, "asus.firmware.update_available") == [
        ({"asus.firmware.version": "3.0.0.4.388.25000_g0000000"}, 1)
    ]


async def test_uptime_in_seconds(telemetry_harness, collector_over_fake):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert points(reader, "system.uptime") == [({}, 20658.0)]
    assert shape(reader, "system.uptime") == ("gauge", "s", None)


# MET-6: system


async def test_cpu_utilization_waits_for_the_library_to_have_a_usage(
    telemetry_harness, collector_over_fake
):
    # the recorded reading is a first one: the library has no usage until a second
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert points(reader, "system.cpu.utilization") == []


async def test_cpu_utilization_per_logical_cpu_as_a_fraction(
    telemetry_harness, collector_over_fake
):
    def usage(reading: dict[Any, Any]) -> None:
        reading["total"]["usage"] = 10.0
        for core, percent in zip((1, 2, 3, 4), (25.0, 12.5, 0.0, 100.0), strict=True):
            reading[core]["usage"] = percent

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        readings=with_reading(AsusData.CPU, usage),
    )

    # the router's cores 1..4 are the convention's logical CPUs 0..3; no aggregate series
    assert sorted(
        points(reader, "system.cpu.utilization"),
        key=lambda p: p[0]["cpu.logical_number"],
    ) == [
        ({"cpu.logical_number": 0}, 0.25),
        ({"cpu.logical_number": 1}, 0.125),
        ({"cpu.logical_number": 2}, 0.0),
        ({"cpu.logical_number": 3}, 1.0),
    ]
    assert shape(reader, "system.cpu.utilization") == ("gauge", "1", None)


async def test_memory_usage_by_state(telemetry_harness, collector_over_fake):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    # the router reports KiB, and used is total less free
    assert sorted(
        points(reader, "system.memory.usage"), key=lambda p: p[0]["system.memory.state"]
    ) == [
        ({"system.memory.state": "free"}, 408876 * KIB),
        ({"system.memory.state": "used"}, 639700 * KIB),
    ]
    assert shape(reader, "system.memory.usage") == ("updowncounter", "By", False)


async def test_memory_limit_in_bytes(telemetry_harness, collector_over_fake):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert points(reader, "system.memory.limit") == [({}, 1048576 * KIB)]
    assert shape(reader, "system.memory.limit") == ("updowncounter", "By", False)


async def test_load_average_per_period(telemetry_harness, collector_over_fake):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert sorted(points(reader, "asus.system.load_average"), key=lambda p: p[1]) == [
        ({"asus.period": "15m"}, 0.35),
        ({"asus.period": "5m"}, 0.38),
        ({"asus.period": "1m"}, 0.42),
    ]
    assert shape(reader, "asus.system.load_average") == ("gauge", "1", None)


async def test_connections_active_and_total(telemetry_harness, collector_over_fake):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert sorted(points(reader, "asus.system.connections"), key=lambda p: p[1]) == [
        ({"asus.state": "active"}, 240),
        ({"asus.state": "total"}, 1800),
    ]
    assert shape(reader, "asus.system.connections") == ("gauge", "{connection}", None)


async def test_storage_usage_reports_what_the_router_states(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    # JFFS free in MiB, NVRAM used in bytes; JFFS used is absent on 388.7+ firmware
    assert sorted(points(reader, "asus.storage.usage"), key=lambda p: p[1]) == [
        ({"asus.storage": "nvram", "asus.state": "used"}, 81920),
        ({"asus.storage": "jffs", "asus.state": "free"}, int(48.5 * MIB)),
    ]
    assert shape(reader, "asus.storage.usage") == ("gauge", "By", None)


async def test_storage_usage_reports_jffs_used_where_firmware_states_it(
    telemetry_harness, collector_over_fake
):
    def older(reading: dict[str, Any]) -> None:
        reading["memory"].update(jffs_used=15.5, jffs_free=48.5, jffs_total=64.0)

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        readings=with_reading(AsusData.SYSINFO, older),
    )

    jffs = [
        p
        for p in points(reader, "asus.storage.usage")
        if p[0]["asus.storage"] == "jffs"
    ]
    assert sorted(jffs, key=lambda p: p[1]) == [
        ({"asus.storage": "jffs", "asus.state": "used"}, int(15.5 * MIB)),
        ({"asus.storage": "jffs", "asus.state": "free"}, int(48.5 * MIB)),
    ]


# MET-7: temperature


async def test_temperature_per_sensor_in_celsius(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    assert points(reader, "hw.temperature") == [({"hw.id": "cpu"}, 67.477)]
    assert shape(reader, "hw.temperature") == ("gauge", "Cel", None)


async def test_radio_temperatures_are_named_by_band(
    telemetry_harness, collector_over_fake
):
    def radios(reading: dict[Any, Any]) -> None:
        reading.update(
            {
                Wlan.FREQ_2G: 48.0,
                Wlan.FREQ_5G: 51.5,
                Wlan.FREQ_5G2: 53.0,
                Wlan.FREQ_6G: 55.0,
            }
        )

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        readings=with_reading(AsusData.TEMPERATURE, radios),
    )

    assert sorted(points(reader, "hw.temperature"), key=lambda p: p[1]) == [
        ({"hw.id": "radio_2ghz"}, 48.0),
        ({"hw.id": "radio_5ghz"}, 51.5),
        ({"hw.id": "radio_5ghz2"}, 53.0),
        ({"hw.id": "radio_6ghz"}, 55.0),
        ({"hw.id": "cpu"}, 67.477),
    ]


# MET-8: traffic


async def test_network_io_is_a_cumulative_counter_per_interface_and_direction(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(telemetry_harness, collector_over_fake)

    seen = {
        (a["network.interface.name"], a["network.io.direction"]): v
        for a, v in points(reader, "system.network.io")
    }
    recorded = fixtures()[AsusData.NETWORK]
    assert seen == {
        (name, direction): counts[key]
        for name, counts in recorded.items()
        for key, direction in (("rx", "receive"), ("tx", "transmit"))
    }
    assert seen[("wan", "receive")] == 25320381763
    assert shape(reader, "system.network.io") == ("counter", "By", True)


# MET-1, MET-4, COL-5, COL-6


async def test_nothing_is_observed_before_the_first_poll(telemetry_harness):
    provider, reader = telemetry_harness
    register_observables(provider.get_meter("test"), lambda: None, CORE)

    assert collect(reader) == {}


async def test_a_missing_category_is_not_observed(
    telemetry_harness, collector_over_fake
):
    provider, reader = telemetry_harness
    collector, fake = await collector_over_fake(CORE)
    register_observables(provider.get_meter("test"), lambda: collector.latest, CORE)
    await collector.poll_once()
    assert points(reader, "system.memory.limit")

    # the next read of RAM fails: its instruments report nothing, not the last value
    fake.script.append(Step("async_get_data", AsusData.RAM, outcome="error"))
    await collector.poll_once()

    metrics = collect(reader)
    assert points(metrics, "system.memory.usage") == []
    assert points(metrics, "system.memory.limit") == []
    # the other categories are unaffected
    assert points(metrics, "system.uptime") == [({}, 20658.0)]
    assert points(metrics, "hw.temperature") == [({"hw.id": "cpu"}, 67.477)]


async def test_collection_never_calls_the_router_and_reads_latest_once_per_instrument(
    telemetry_harness, collector_over_fake
):
    provider, reader = telemetry_harness
    collector, fake = await collector_over_fake(CORE)
    await collector.poll_once()
    calls = len(fake.calls)
    asked: list[None] = []

    def latest():
        asked.append(None)
        return collector.latest

    register_observables(provider.get_meter("test"), latest, CORE)
    metrics = collect(reader)

    assert len(fake.calls) == calls
    assert metrics
    # MET-5 to MET-8 name 12 instruments: one read of the latest snapshot each
    assert len(asked) == 12


async def test_disabled_group_registers_nothing(telemetry_harness, collector_over_fake):
    provider, reader = telemetry_harness
    # every core category is read, but only the router group is registered
    collector, _ = await collector_over_fake(CORE)
    register_observables(
        provider.get_meter("test"), lambda: collector.latest, frozenset()
    )
    await collector.poll_once()

    assert set(collect(reader)) == ROUTER_NAMES


# MET-20, MET-21


async def test_poll_duration_records_outcome_per_category(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        groups=frozenset({"system"}),
        script=[
            Step("async_get_data", AsusData.CPU, outcome="error"),
            Step("async_get_data", AsusData.SYSINFO, outcome="empty"),
        ],
    )

    durations = {
        (a["asus.category"], a["asus.outcome"]): p
        for a, p in points(reader, "asus.poll.duration")
    }
    assert set(durations) == {
        ("firmware", "ok"),
        ("boottime", "ok"),
        ("cpu", "error"),
        ("ram", "ok"),
        ("sysinfo", "unsupported"),
    }
    assert all(p.count == 1 and p.sum >= 0 for p in durations.values())
    assert shape(reader, "asus.poll.duration") == ("histogram", "s", None)
    assert points(reader, "asus.poll.errors") == [
        ({"asus.category": "cpu", "error.type": "AsusRouterConnectionError"}, 1)
    ]
    assert shape(reader, "asus.poll.errors") == ("counter", "{error}", True)


async def test_an_empty_speed_test_is_never_an_error(
    telemetry_harness, collector_over_fake
):
    provider, reader = telemetry_harness
    meter = provider.get_meter("test")
    empty = Step("async_get_data", AsusData.SPEEDTEST_RESULT, outcome="empty")
    collector, _ = await collector_over_fake(
        {"speedtest"}, observer=PollInstruments(meter), script=[empty] * 3
    )
    for _ in range(3):
        await collector.poll_once()

    assert points(reader, "asus.poll.errors") == []
    unsupported = [
        p
        for a, p in points(reader, "asus.poll.duration")
        if a == {"asus.category": "speedtest_result", "asus.outcome": "unsupported"}
    ]
    assert [p.count for p in unsupported] == [3]


async def test_a_failed_login_is_one_error_and_no_duration(
    telemetry_harness, collector_over_fake
):
    provider, reader = telemetry_harness
    meter = provider.get_meter("test")
    collector, _ = await collector_over_fake(
        CORE,
        observer=PollInstruments(meter),
        script=[Step("async_connect", outcome="error")],
    )
    await collector.poll_once()

    assert points(reader, "asus.poll.errors") == [
        ({"asus.category": "login", "error.type": "AsusRouterConnectionError"}, 1)
    ]
    assert points(reader, "asus.poll.duration") == []


@pytest.mark.parametrize("outcome", ["error", "repeat"])
async def test_poll_errors_carry_the_error_type(
    telemetry_harness, collector_over_fake, outcome: str
):
    provider, reader = telemetry_harness
    meter = provider.get_meter("test")
    collector, _ = await collector_over_fake(
        {"temperature"},
        observer=PollInstruments(meter),
        script=[Step("async_get_data", AsusData.TEMPERATURE, outcome=outcome)] * 2,
    )
    await collector.poll_once()
    await collector.poll_once()

    expected = {"error": "AsusRouterConnectionError", "repeat": "StaleReadingError"}[
        outcome
    ]
    # a repeat is an ordinary read the first time (nothing returned yet), stale the second
    count = {"error": 2, "repeat": 1}[outcome]
    assert points(reader, "asus.poll.errors") == [
        ({"asus.category": "temperature", "error.type": expected}, count)
    ]
