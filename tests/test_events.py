"""Events (EVT): change events from a real Collector's snapshots, over the fake router."""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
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
CLIENT_HOLD = 120  # the default ASUS_OTEL_CLIENT_HOLD (COL-15)
NEW_IP = "198.51.100.7"


def settings(**env: str) -> Settings:
    return load_settings({**ROUTER_ENV, "ASUS_OTEL_NAME": "edge", **env})


class Clock:
    """The collector's monotonic clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Watched:
    """A real Collector over the fake, its snapshots fed to an EventDetector."""

    def __init__(
        self, collector: Collector, fake: FakeAsusRouter, detector: Any, clock: Clock
    ):
        self.collector = collector
        self.fake = fake
        self.clock = clock
        self.seen: list[list[Event]] = []
        self._failing: list[Step] = []
        collector.subscribe(
            lambda snapshot: self.seen.append(detector.observe(snapshot))
        )

    async def poll(self, after: float = 0) -> list[Event]:
        """Poll `after` seconds later on the collector's clock."""
        self.clock.now += after
        await self.collector.poll_once()
        # a poll stops reading once the router stops answering (COL-9): drop the rest
        self.fake.script = [s for s in self.fake.script if s not in self._failing]
        self._failing = []
        return self.seen[-1]

    def edit(self, category: AsusData, change: Callable[[Any], None]) -> None:
        """Change what the fake answers for `category` from the next read on."""
        reading = copy.deepcopy(self.fake.fixtures[category])
        change(reading)
        self.fake.fixtures[category] = reading

    def fail_next_poll(self) -> None:
        """Every read of the next poll fails, so its snapshot is down with no readings."""
        self._failing = [
            Step("async_get_data", category, "error")
            for category in self.collector.supported
        ]
        self.fake.script.extend(self._failing)


async def watched(
    make: MakeCollector, groups: tuple[str, ...] = ALL_GROUPS, **env: str
) -> Watched:
    clock = Clock()
    collector, fake = await make(groups, clock=clock)
    return Watched(collector, fake, EventDetector(settings(**env)), clock)


def names(events: list[Event]) -> list[str]:
    return sorted(event.name for event in events)


def only(events: list[Event], name: str) -> Event:
    found = [event for event in events if event.name == name]
    assert len(found) == 1, names(events)
    return found[0]


def set_boot(uptime: int, clock: datetime | None = None) -> Callable[[Any], None]:
    """The router's uptime and, when given, its clock's idea of the boot time."""

    def change(boot: Any) -> None:
        boot["uptime"] = uptime
        if clock is not None:
            boot["datetime"] = clock

    return change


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
    assert event.body.count("192.0.2.1") > 0 and event.body.count(NEW_IP) > 0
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
    down = await run.poll(INTERVAL)
    assert [(e.name, e.severity) for e in down] == [
        ("asus.router.unreachable", SeverityNumber.WARN)
    ]

    run.edit(AsusData.BOOTTIME, set_boot(95))
    run.edit(AsusData.WAN, set_wan_ip(NEW_IP))
    back = await run.poll(INTERVAL)

    assert names(back) == [
        "asus.router.reachable",
        "asus.router.rebooted",
        "asus.wan.changed",
    ]
    assert only(back, "asus.router.reachable").severity is SeverityNumber.INFO
    rebooted = only(back, "asus.router.rebooted")
    assert rebooted.severity is SeverityNumber.INFO
    assert rebooted.attributes == {"previous.uptime": 20658, "current.uptime": 95}
    assert only(back, "asus.wan.changed").attributes["current.ip"] == NEW_IP
    run.edit(AsusData.BOOTTIME, set_boot(95 + INTERVAL))
    assert await run.poll(INTERVAL) == []


async def test_short_reboot_is_the_uptime_going_back(collector_over_fake):
    run = await watched(collector_over_fake, ())
    await run.poll()
    run.edit(AsusData.BOOTTIME, set_boot(95))

    rebooted = only(await run.poll(INTERVAL), "asus.router.rebooted")

    assert rebooted.attributes == {"previous.uptime": 20658, "current.uptime": 95}
    # the boot time in the body is the collector's clock less the uptime
    stated = datetime.fromisoformat(rebooted.body.split("about ")[1].rstrip("."))
    booted = datetime.now(UTC) - timedelta(seconds=95)
    assert abs(stated - booted) < timedelta(seconds=5)


async def test_router_clock_jump_is_no_reboot(collector_over_fake):
    run = await watched(collector_over_fake, ())
    await run.poll()
    ntp = run.fake.fixtures[AsusData.BOOTTIME]["datetime"] + timedelta(days=1)
    run.edit(AsusData.BOOTTIME, set_boot(20658 + INTERVAL, ntp))

    assert await run.poll(INTERVAL) == []


async def test_reboot_on_a_wrong_clock_is_reported_once(collector_over_fake):
    run = await watched(collector_over_fake, ())
    await run.poll()
    # stock firmware boots on its build date until NTP syncs
    stale = datetime(2018, 5, 5, tzinfo=UTC)
    run.edit(AsusData.BOOTTIME, set_boot(95, stale))
    assert names(await run.poll(INTERVAL)) == ["asus.router.rebooted"]

    synced = datetime.now(UTC) - timedelta(seconds=95 + INTERVAL)
    run.edit(AsusData.BOOTTIME, set_boot(95 + INTERVAL, synced))
    assert await run.poll(INTERVAL) == []


async def test_reboot_hidden_by_an_outage_is_reported(collector_over_fake):
    run = await watched(collector_over_fake, ())
    run.edit(AsusData.BOOTTIME, set_boot(300))
    await run.poll()
    run.fail_next_poll()
    await run.poll(INTERVAL)

    # 600 s after the last reading the uptime is 500, not 900: it rebooted 500 s ago,
    # though the uptime never went back
    run.edit(AsusData.BOOTTIME, set_boot(500))
    back = await run.poll(600 - INTERVAL)

    assert names(back) == ["asus.router.reachable", "asus.router.rebooted"]
    assert only(back, "asus.router.rebooted").attributes == {
        "previous.uptime": 300,
        "current.uptime": 500,
    }


async def test_slow_reads_after_the_uptime_do_not_look_like_a_reboot(
    collector_over_fake,
):
    run = await watched(collector_over_fake, ("wan",))
    await run.poll()
    read = run.fake.async_get_data

    async def slow_wan(datatype: AsusData, force: bool = False) -> Any:
        value = await read(datatype, force)
        if datatype is AsusData.WAN:
            run.clock.now += 150  # reads after BOOTTIME timing out
        return value

    run.fake.async_get_data = slow_wan  # type: ignore[method-assign]
    run.edit(AsusData.BOOTTIME, set_boot(20658 + INTERVAL))

    # the uptime is measured against when it was read, not when the poll ended
    assert await run.poll(INTERVAL) == []


async def test_uptime_within_two_intervals_of_expected_is_no_reboot(
    collector_over_fake,
):
    run = await watched(collector_over_fake, ())
    run.edit(AsusData.BOOTTIME, set_boot(1000))
    await run.poll()

    # exactly two intervals short of the 600 s that passed: within the slack
    run.edit(AsusData.BOOTTIME, set_boot(1000 + 600 - 2 * INTERVAL))
    assert await run.poll(600) == []

    # compared with the last reading: short of it by less than the slack, though
    # more than two intervals short of the first
    run.edit(AsusData.BOOTTIME, set_boot(1540 + 600 - 2 * INTERVAL + 1))
    assert await run.poll(600) == []

    run.edit(AsusData.BOOTTIME, set_boot(2081 + 600 - 2 * INTERVAL - 1))
    assert names(await run.poll(600)) == ["asus.router.rebooted"]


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


async def test_vpn_down_after_an_unknown_state_is_still_reported(collector_over_fake):
    run = await watched(collector_over_fake, ("vpn",))
    await run.poll()

    def server(state: AsusOVPNServer) -> Callable[[Any], None]:
        return lambda reading: reading[1].update(state=state)

    run.edit(AsusData.OPENVPN_SERVER, server(AsusOVPNServer.UNKNOWN))
    assert await run.poll() == []

    # compared with the last known state, up, not with the unknown one
    run.edit(AsusData.OPENVPN_SERVER, server(AsusOVPNServer.DISCONNECTED))
    vpn = only(await run.poll(), "asus.vpn.changed")
    assert vpn.severity is SeverityNumber.WARN
    assert (vpn.attributes["previous.up"], vpn.attributes["current.up"]) == (
        True,
        False,
    )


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
        # the router's uptime keeps pace with the clock: no reboot
        run.edit(
            AsusData.BOOTTIME,
            lambda boot: boot.update(uptime=boot["uptime"] + CLIENT_HOLD + 1),
        )

    # a client that leaves is held as connected for CLIENT_HOLD seconds (COL-15)
    assert await off.poll(CLIENT_HOLD + 1) == []
    events = await on.poll(CLIENT_HOLD + 1)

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
    # a phone leaving is no outage (EVT-4)
    assert left.severity is SeverityNumber.INFO
    # where it was: its last address and connection type
    assert left.attributes == {
        "asus.client.mac": "02:00:00:00:00:02",
        "asus.client.name": "device-3",
        "asus.client.ip": "192.0.2.3",
        "asus.connection.type": "wifi_2ghz",
    }


async def test_a_client_connected_over_nothing_raises_no_event(collector_over_fake):
    """It is not connected for asus.clients.connected either (MET-11): one rule for both."""
    run = await watched(collector_over_fake, ("clients",), ASUS_OTEL_CLIENT_EVENTS="1")
    await run.poll()

    def connected_over_nothing(clients: Any) -> None:
        clients["02:00:00:00:00:10"].state = ConnectionState.CONNECTED

    run.edit(AsusData.CLIENTS, connected_over_nothing)
    assert await run.poll() == []


# EVT-10


async def test_radio_and_guest_network_turned_on_or_off(collector_over_fake):
    run = await watched(collector_over_fake, ("wlan",))
    await run.poll()

    run.edit(AsusData.WLAN, lambda wlan: wlan["5ghz"].update(radio=False))
    run.edit(AsusData.GWLAN, lambda gwlan: gwlan["2ghz_3"].update(bss_enabled=True))
    events = await run.poll()

    assert names(events) == ["asus.wlan.changed", "asus.wlan.changed"]
    radio, guest = sorted(events, key=lambda e: "asus.guest_wlan.index" in e.attributes)
    # turning one off is WARN (EVT-4)
    assert radio.severity is SeverityNumber.WARN
    assert radio.body == "edge 5ghz radio turned off."
    assert radio.attributes == {
        "asus.wlan.band": "5ghz",
        "previous.up": True,
        "current.up": False,
    }
    assert guest.severity is SeverityNumber.INFO
    assert guest.body == "edge 2ghz guest network 3 turned on."
    assert guest.attributes == {
        "asus.wlan.band": "2ghz",
        "asus.guest_wlan.index": "3",
        "previous.up": False,
        "current.up": True,
    }

    run.edit(AsusData.GWLAN, lambda gwlan: gwlan["2ghz_3"].update(bss_enabled=False))
    guest = only(await run.poll(), "asus.wlan.changed")
    assert guest.severity is SeverityNumber.WARN
    assert guest.attributes["current.up"] is False

    # a setting is no on or off
    run.edit(AsusData.WLAN, lambda wlan: wlan["2ghz"].update(ssid="device-99", bw="3"))
    assert await run.poll() == []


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
        # a second short of the interval that passed, and the router's clock a second on
        boot.update(datetime=boot["datetime"] + timedelta(seconds=1))
        boot["uptime"] += INTERVAL - 1

    def rssi(clients: Any) -> None:
        clients["02:00:00:00:00:02"].connection.rssi = -70

    run.edit(AsusData.CPU, lambda cpu: cpu[1].update(used=cpu[1]["used"] + 500))
    run.edit(AsusData.RAM, lambda ram: ram.update(free=300_000, used=748_576))
    run.edit(AsusData.TEMPERATURE, lambda t: t.update(cpu=71.5))
    run.edit(AsusData.NETWORK, counters)
    run.edit(AsusData.SPEEDTEST_RESULT, speedtest)
    run.edit(AsusData.BOOTTIME, boot_jitter)
    run.edit(AsusData.CLIENTS, rssi)

    assert await run.poll(INTERVAL) == []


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
