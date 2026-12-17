"""Events (EVT): change events from a real Collector's snapshots, over the fake router."""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from asusrouter import AsusData
from asusrouter.modules.connection import (
    ConnectionState,
    ConnectionStatus,
    ConnectionType,
)
from asusrouter.modules.firmware import Firmware
from asusrouter.modules.openvpn import AsusOVPNServer
from asusrouter.modules.ports import PortSpeed, PortType
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.config import Settings, load_settings
from kubed.asus_otel.events import Event, EventDetector, emit
from tests.conftest import ROUTER_ENV, MakeCollector
from tests.fake_router import FakeAsusRouter, Step

ALL_GROUPS = (
    "system",
    "temperature",
    "traffic",
    "wan",
    "ports",
    "clients",
    "client",
    "vpn",
    "speedtest",
)
INTERVAL = 30  # the default ASUS_OTEL_INTERVAL
NEW_IP = "198.51.100.7"


def settings(**env: str) -> Settings:
    return load_settings({**ROUTER_ENV, "ASUS_OTEL_NAME": "edge", **env})


class Watched:
    """A real Collector over the fake, its snapshots fed to an EventDetector."""

    def __init__(self, collector: Collector, fake: FakeAsusRouter, detector: Any):
        self.collector = collector
        self.fake = fake
        self.seen: list[list[Event]] = []
        collector.subscribe(
            lambda snapshot: self.seen.append(detector.observe(snapshot))
        )

    async def poll(self) -> list[Event]:
        await self.collector.poll_once()
        return self.seen[-1]

    def edit(self, category: AsusData, change: Callable[[Any], None]) -> None:
        """Change what the fake answers for `category` from the next read on."""
        reading = copy.deepcopy(self.fake.fixtures[category])
        change(reading)
        self.fake.fixtures[category] = reading

    def fail_next_poll(self) -> None:
        """Every read of the next poll fails, so its snapshot is down with no readings."""
        for category in self.collector.supported:
            self.fake.script.append(Step("async_get_data", category, "error"))


async def watched(
    make: MakeCollector, groups: tuple[str, ...] = ALL_GROUPS, **env: str
) -> Watched:
    collector, fake = await make(groups)
    return Watched(collector, fake, EventDetector(settings(**env)))


def names(events: list[Event]) -> list[str]:
    return sorted(event.name for event in events)


def only(events: list[Event], name: str) -> Event:
    found = [event for event in events if event.name == name]
    assert len(found) == 1, names(events)
    return found[0]


def set_wan_ip(ip: str) -> Callable[[Any], None]:
    def change(wan: Any) -> None:
        wan[0]["main"]["ip_address"] = ip
        wan[0]["real_ip"] = ip

    return change


# EVT-2


async def test_first_reading_is_a_baseline(collector_over_fake):
    run = await watched(collector_over_fake, ASUS_OTEL_CLIENT_EVENTS="true")

    assert await run.poll() == []
    assert await run.poll() == []


async def test_first_snapshot_down_is_a_baseline_and_raises_nothing(
    collector_over_fake,
):
    run = await watched(collector_over_fake)
    run.fail_next_poll()

    # the process started while the router was away: that is no change (D9)
    assert await run.poll() == []
    # the router answers: up changed; every category's first reading is its baseline
    assert names(await run.poll()) == ["asus.router.reachable"]


async def test_change_during_a_failed_read_is_reported_by_the_next_read(
    collector_over_fake,
):
    run = await watched(collector_over_fake, ("wan",))
    await run.poll()
    run.edit(AsusData.WAN, set_wan_ip(NEW_IP))
    run.fake.script.append(Step("async_get_data", AsusData.WAN, "error"))

    # WAN failed this poll: no event, and its last reading is kept
    assert await run.poll() == []
    event = only(await run.poll(), "asus.wan.changed")
    assert event.attributes["previous.ip"] == "192.0.2.1"
    assert event.attributes["current.ip"] == NEW_IP


# EVT-3, EVT-4, EVT-5


async def test_wan_ip_change_is_one_warn_or_info_event(collector_over_fake):
    run = await watched(collector_over_fake, ("wan",))
    await run.poll()
    run.edit(AsusData.WAN, set_wan_ip(NEW_IP))

    events = await run.poll()

    event = only(events, "asus.wan.changed")
    assert len(events) == 1
    assert event.severity is SeverityNumber.INFO
    assert event.attributes == {
        "asus.wan.unit": "0",
        "previous.ip": "192.0.2.1",
        "current.ip": NEW_IP,
        "previous.real_ip": "192.0.2.1",
        "current.real_ip": NEW_IP,
    }
    assert "192.0.2.1" in event.body and NEW_IP in event.body
    assert "edge" in event.body

    def disconnect(wan: Any) -> None:
        wan[0]["state"] = ConnectionStatus.DISCONNECTED

    run.edit(AsusData.WAN, disconnect)
    event = only(await run.poll(), "asus.wan.changed")
    assert event.severity is SeverityNumber.WARN
    assert event.attributes == {
        "asus.wan.unit": "0",
        "previous.connected": True,
        "current.connected": False,
    }


async def test_wan_address_lost_leaves_its_current_value_out(collector_over_fake):
    run = await watched(collector_over_fake, ("wan",))
    await run.poll()
    run.edit(AsusData.WAN, lambda wan: wan[0]["main"].update(gateway="0.0.0.0"))

    event = only(await run.poll(), "asus.wan.changed")

    # the zero address is no address (MET-9): previous is stated, current left out
    assert event.attributes == {"asus.wan.unit": "0", "previous.gateway": "192.0.2.2"}


# EVT-6


async def test_reboot_with_new_wan_ip_reports_each_change_once(collector_over_fake):
    run = await watched(collector_over_fake, ALL_GROUPS, ASUS_OTEL_CLIENT_EVENTS="true")
    assert await run.poll() == []

    run.fail_next_poll()
    down = await run.poll()
    assert [(e.name, e.severity) for e in down] == [
        ("asus.router.unreachable", SeverityNumber.WARN)
    ]

    booted = run.fake.fixtures[AsusData.BOOTTIME]["datetime"] + timedelta(minutes=10)
    run.edit(AsusData.BOOTTIME, lambda boot: boot.update(datetime=booted, uptime=95))
    run.edit(AsusData.WAN, set_wan_ip(NEW_IP))
    back = await run.poll()

    assert names(back) == [
        "asus.router.reachable",
        "asus.router.rebooted",
        "asus.wan.changed",
    ]
    assert only(back, "asus.router.reachable").severity is SeverityNumber.INFO
    rebooted = only(back, "asus.router.rebooted")
    assert rebooted.severity is SeverityNumber.INFO
    assert rebooted.attributes == {
        "previous.boot_time": "2026-12-16T17:09:45+00:00",
        "current.boot_time": "2026-12-16T17:19:45+00:00",
    }
    assert only(back, "asus.wan.changed").attributes["current.ip"] == NEW_IP
    assert await run.poll() == []


async def test_boot_time_within_two_intervals_is_no_reboot(collector_over_fake):
    run = await watched(collector_over_fake, ())
    await run.poll()
    boot = run.fake.fixtures[AsusData.BOOTTIME]["datetime"]

    later = boot + timedelta(seconds=2 * INTERVAL)
    run.edit(AsusData.BOOTTIME, lambda reading: reading.update(datetime=later))
    assert await run.poll() == []

    # compared with the last reading, not the first
    later = boot + timedelta(seconds=4 * INTERVAL + 1)
    run.edit(AsusData.BOOTTIME, lambda reading: reading.update(datetime=later))
    assert names(await run.poll()) == ["asus.router.rebooted"]


async def test_firmware_change_names_both_versions(collector_over_fake):
    run = await watched(collector_over_fake, ())
    await run.poll()
    newer = "3.0.0.4.388.25000_g0000000"
    run.edit(AsusData.FIRMWARE, lambda fw: fw.update(current=Firmware(newer)))

    event = only(await run.poll(), "asus.firmware.changed")

    assert event.severity is SeverityNumber.INFO
    assert event.attributes["previous.version"] == "3.0.0.4.388.24607_g7cfcc92"
    assert event.attributes["current.version"] == "3.0.0.4.388.25000_g0000000"


# EVT-7


async def test_port_rate_change_and_vpn_change(collector_over_fake):
    run = await watched(collector_over_fake, ("ports", "vpn"))
    await run.poll()

    def ports(reading: Any) -> None:
        reading[PortType.LAN][1]["link_rate"] = PortSpeed.LINK_100
        reading[PortType.LAN][2].update(state=False, link_rate=PortSpeed.LINK_DOWN)

    run.edit(AsusData.PORTS, ports)
    run.edit(
        AsusData.OPENVPN_SERVER,
        lambda server: server[1].update(state=AsusOVPNServer.DISCONNECTED),
    )
    events = await run.poll()

    assert names(events) == [
        "asus.port.changed",
        "asus.port.changed",
        "asus.vpn.changed",
    ]
    by_port = {
        e.attributes["asus.port.id"]: e for e in events if e.name == "asus.port.changed"
    }
    assert by_port["1"].severity is SeverityNumber.INFO
    assert by_port["1"].attributes == {
        "asus.port.role": "lan",
        "asus.port.id": "1",
        "previous.link_rate": 1_000_000_000,
        "current.link_rate": 100_000_000,
    }
    assert by_port["2"].severity is SeverityNumber.WARN
    assert by_port["2"].attributes == {
        "asus.port.role": "lan",
        "asus.port.id": "2",
        "previous.up": True,
        "current.up": False,
        "previous.link_rate": 1_000_000_000,
        "current.link_rate": 0,
    }
    vpn = only(events, "asus.vpn.changed")
    assert vpn.severity is SeverityNumber.WARN
    assert vpn.attributes == {
        "asus.vpn.type": "openvpn_server",
        "asus.vpn.unit": "1",
        "previous.up": True,
        "current.up": False,
    }

    run.edit(
        AsusData.OPENVPN_SERVER,
        lambda server: server[1].update(state=AsusOVPNServer.CONNECTING),
    )
    vpn = only(await run.poll(), "asus.vpn.changed")
    assert vpn.severity is SeverityNumber.INFO
    assert vpn.attributes["current.up"] is True


# EVT-8


def client_changes(clients: Any) -> None:
    clients["02:00:00:00:00:02"].state = ConnectionState.DISCONNECTED
    joined = copy.deepcopy(clients["02:00:00:00:00:03"])
    joined.description.mac = "02:00:00:00:00:99"
    joined.description.name = "device-99"
    joined.connection.ip_address = "192.0.2.99"
    joined.connection.type = ConnectionType.WLAN_5G
    clients["02:00:00:00:00:99"] = joined


async def test_client_events_only_when_enabled(collector_over_fake):
    off = await watched(collector_over_fake, ("clients",))
    on = await watched(collector_over_fake, ("clients",), ASUS_OTEL_CLIENT_EVENTS="1")
    for run in (off, on):
        await run.poll()
        run.edit(AsusData.CLIENTS, client_changes)

    assert await off.poll() == []
    events = await on.poll()

    assert names(events) == ["asus.client.connected", "asus.client.disconnected"]
    joined = only(events, "asus.client.connected")
    assert joined.severity is SeverityNumber.INFO
    assert joined.attributes == {
        "asus.client.mac": "02:00:00:00:00:99",
        "asus.client.name": "device-99",
        "asus.client.ip": "192.0.2.99",
        "asus.connection.type": "wifi_5ghz",
    }
    left = only(events, "asus.client.disconnected")
    assert left.severity is SeverityNumber.WARN
    # where it was: its last address and connection type
    assert left.attributes == {
        "asus.client.mac": "02:00:00:00:00:02",
        "asus.client.name": "device-3",
        "asus.client.ip": "192.0.2.3",
        "asus.connection.type": "wifi_2ghz",
    }


# EVT-9


async def test_ordinary_movement_raises_nothing(collector_over_fake):
    run = await watched(collector_over_fake, ALL_GROUPS, ASUS_OTEL_CLIENT_EVENTS="true")
    await run.poll()

    def counters(network: Any) -> None:
        for counts in network.values():
            counts["rx"] += 1_000_000
            counts["tx"] += 1_000_000

    def speedtest(steps: Any) -> None:
        [result] = [step for step in steps if step.get("type") == "result"]
        result["timestamp"] = "2026-12-02T05:00:30Z"
        result["download"]["bandwidth"] = 90_000_000

    def boot_jitter(boot: Any) -> None:
        # the library computes boot time from uptime each poll: a second either way
        boot.update(datetime=boot["datetime"] + timedelta(seconds=1))
        boot["uptime"] += INTERVAL

    def rssi(clients: Any) -> None:
        clients["02:00:00:00:00:02"].connection.rssi = -70

    run.edit(AsusData.CPU, lambda cpu: cpu[1].update(used=cpu[1]["used"] + 500))
    run.edit(AsusData.RAM, lambda ram: ram.update(free=300_000, used=748_576))
    run.edit(AsusData.TEMPERATURE, lambda t: t.update(cpu=71.5))
    run.edit(AsusData.NETWORK, counters)
    run.edit(AsusData.SPEEDTEST_RESULT, speedtest)
    run.edit(AsusData.BOOTTIME, boot_jitter)
    run.edit(AsusData.CLIENTS, rssi)

    assert await run.poll() == []


# EVT-1


async def test_emitted_record_uses_event_name_field(collector_over_fake):
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    run = await watched(collector_over_fake, ("wan",))
    await run.poll()
    run.edit(AsusData.WAN, set_wan_ip(NEW_IP))

    emit(provider.get_logger("asus-otel"), await run.poll())

    [record] = [found.log_record for found in exporter.get_finished_logs()]
    assert record.event_name == "asus.wan.changed"
    assert record.severity_number is SeverityNumber.INFO
    assert record.severity_text == "INFO"
    assert isinstance(record.body, str) and NEW_IP in record.body
    attributes = dict(record.attributes or {})
    assert "event.name" not in attributes
    assert attributes["current.ip"] == NEW_IP
    assert attributes["asus.wan.unit"] == "0"
    provider.shutdown()
