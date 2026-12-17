"""Metrics: the wan, ports, clients, client, vpn and speedtest groups (MET-9 to MET-14), from a
real Collector over the fake router."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from asusrouter import AsusData
from asusrouter.modules.client import AsusClient, AsusClientConnection
from asusrouter.modules.connection import ConnectionState, ConnectionType
from asusrouter.modules.vpnc import AsusVPNC, AsusVPNType
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from pytest import approx

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.metrics import PollInstruments, register_observables
from tests.conftest import Harness, MakeCollector, collect, points
from tests.fake_router import fixtures


async def observed(
    harness: Harness,
    make: MakeCollector,
    groups: frozenset[str],
    **kwargs: Any,
) -> tuple[Collector, InMemoryMetricReader]:
    """A collector polled once, its observables registered for `groups`."""
    provider, reader = harness
    meter = provider.get_meter("test")
    collector, _ = await make(groups, observer=PollInstruments(meter), **kwargs)
    register_observables(meter, lambda: collector.latest, groups)
    await collector.poll_once()
    return collector, reader


def with_reading(category: AsusData, edit: Any) -> dict[AsusData, Any]:
    """The recorded fixture for `category`, changed by `edit(reading)`."""
    reading = copy.deepcopy(fixtures()[category])
    edit(reading)
    return {category: reading}


def by(found: list[tuple[dict[str, Any], Any]], key: str) -> dict[Any, Any]:
    """Points keyed by one attribute's value."""
    return {attributes[key]: value for attributes, value in found}


# MET-9: wan


async def test_wan_info_carries_ip_real_ip_gateway_protocol_per_unit(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"wan"})
    )

    info = points(reader, "asus.wan.info")
    # unit 1 is the idle second WAN: the router holds no address for it, so only its
    # protocol is stated; the `internet` section is not a unit
    assert sorted(info, key=lambda p: p[0]["asus.wan.unit"]) == [
        (
            {
                "asus.wan.unit": "0",
                "asus.wan.ip": "192.0.2.1",
                "asus.wan.real_ip": "192.0.2.1",
                "asus.wan.gateway": "192.0.2.2",
                "asus.wan.protocol": "dhcp",
            },
            1,
        ),
        ({"asus.wan.unit": "1", "asus.wan.protocol": "dhcp"}, 1),
    ]
    assert by(points(reader, "asus.wan.connected"), "asus.wan.unit") == {
        "0": 1,
        "1": 0,
    }


async def test_wan_info_leaves_out_what_the_router_does_not_know(
    telemetry_harness, collector_over_fake
):
    def forget(wan: dict[Any, Any]) -> None:
        wan[0]["real_ip"] = ""
        wan[0]["main"]["gateway"] = None

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"wan"}),
        readings=with_reading(AsusData.WAN, forget),
    )

    info = dict(by(points(reader, "asus.wan.info"), "asus.wan.unit"))
    assert info == {"0": 1, "1": 1}
    primary = next(
        a for a, _ in points(reader, "asus.wan.info") if a["asus.wan.unit"] == "0"
    )
    assert primary == {
        "asus.wan.unit": "0",
        "asus.wan.ip": "192.0.2.1",
        "asus.wan.protocol": "dhcp",
    }


async def test_wan_without_a_reading_is_not_observed(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"wan"}),
        readings={AsusData.WAN: {}},
    )

    assert not {"asus.wan.info", "asus.wan.connected"} & set(collect(reader))


# MET-10: ports


async def test_port_link_rate_in_bits(telemetry_harness, collector_over_fake):
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"ports"})
    )

    rates = {
        (a["asus.port.role"], a["asus.port.id"]): v
        for a, v in points(reader, "asus.port.link_rate")
    }
    # the library counts Mbit/s; USB ports are not Ethernet ports and are not observed
    assert rates == {
        ("wan", "0"): 1_000_000_000,
        ("lan", "1"): 1_000_000_000,
        ("lan", "2"): 1_000_000_000,
        ("lan", "3"): 0,
        ("lan", "4"): 0,
        ("lan", "5"): 0,
    }
    ups = {
        (a["asus.port.role"], a["asus.port.id"]): v
        for a, v in points(reader, "asus.port.up")
    }
    assert ups == {
        ("wan", "0"): 1,
        ("lan", "1"): 1,
        ("lan", "2"): 1,
        ("lan", "3"): 0,
        ("lan", "4"): 0,
        ("lan", "5"): 0,
    }


async def test_port_with_an_unknown_rate_is_up_without_a_link_rate(
    telemetry_harness, collector_over_fake
):
    def unknown(ports: dict[Any, Any]) -> None:
        port_type = next(iter(ports))
        ports[port_type][0]["link_rate"] = type(
            ports[port_type][0]["link_rate"]
        ).UNKNOWN

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"ports"}),
        readings=with_reading(AsusData.PORTS, unknown),
    )

    rates = {a["asus.port.id"] for a, _ in points(reader, "asus.port.link_rate")}
    assert "0" not in rates
    assert by(
        [p for p in points(reader, "asus.port.up") if p[0]["asus.port.role"] == "wan"],
        "asus.port.id",
    ) == {"0": 1}


# MET-11: clients


async def test_clients_connected_by_type_and_guest(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"clients"})
    )

    counts = {
        (a["asus.connection.type"], a["asus.guest"]): v
        for a, v in points(reader, "asus.clients.connected")
    }
    # the recording: 2 on 2.4 GHz, 5 on 5 GHz, 9 wired; the rest are not connected
    assert counts[("wifi_2ghz", "false")] == 2
    assert counts[("wifi_5ghz", "false")] == 5
    assert counts[("wired", "false")] == 9
    assert counts[("wifi_5ghz2", "false")] == 0
    assert counts[("wifi_6ghz", "false")] == 0
    assert {t for t, _ in counts} == {
        "wired",
        "wifi_2ghz",
        "wifi_5ghz",
        "wifi_5ghz2",
        "wifi_6ghz",
    }


async def test_guest_clients_are_counted_apart(telemetry_harness, collector_over_fake):
    def guest(clients: dict[str, AsusClient]) -> None:
        wifi = [
            c for c in clients.values() if c.connection.type is ConnectionType.WLAN_2G
        ]
        wifi[0].connection.guest = True

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"clients"}),
        readings=with_reading(AsusData.CLIENTS, guest),
    )

    counts = {
        (a["asus.connection.type"], a["asus.guest"]): v
        for a, v in points(reader, "asus.clients.connected")
    }
    assert counts[("wifi_2ghz", "true")] == 1
    assert counts[("wifi_2ghz", "false")] == 1


def odd_clients(clients: dict[str, AsusClient]) -> None:
    """A wired client the library marks guest, and one it calls connected over nothing."""
    clients["02:00:00:00:00:09"].connection.guest = True
    clients["02:00:00:00:00:10"].state = ConnectionState.CONNECTED


async def test_clients_agree_with_client_online_on_who_is_connected(
    telemetry_harness, collector_over_fake
):
    """MET-11: a wired client is never a guest; connected means over a named connection."""
    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"clients", "client"}),
        readings=with_reading(AsusData.CLIENTS, odd_clients),
    )

    counts = {
        (a["asus.connection.type"], a["asus.guest"]): v
        for a, v in points(reader, "asus.clients.connected")
    }
    assert counts[("wired", "false")] == 9
    assert ("wired", "true") not in counts
    assert sum(counts.values()) == 16  # the recording's connected clients, no more
    online = by(points(reader, "asus.client.online"), "asus.client.mac")
    assert online["02:00:00:00:00:10"] == 0
    assert sum(online.values()) == 16


async def test_client_group_is_off_by_default_and_per_mac_when_on(
    telemetry_harness, collector_over_fake
):
    # `clients` alone registers no per-device series
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"clients"})
    )
    per_device = {
        "asus.client.online",
        "asus.client.rssi",
        "asus.client.info",
        "asus.client.link_rate",
        "asus.client.connected_since",
    }
    assert not per_device & set(collect(reader))

    provider, reader = telemetry_harness
    collector, _ = await collector_over_fake(frozenset({"client"}))
    register_observables(
        provider.get_meter("on"), lambda: collector.latest, frozenset({"client"})
    )
    await collector.poll_once()

    online = {
        a["asus.client.mac"]: (a, v) for a, v in points(reader, "asus.client.online")
    }
    assert len(online) == 49
    assert online["02:00:00:00:00:02"] == (
        {"asus.client.mac": "02:00:00:00:00:02", "asus.client.name": "device-3"},
        1,
    )
    offline = [v for _, v in online.values() if v == 0]
    assert len(offline) == 33
    # wireless and connected only
    rssi = by(points(reader, "asus.client.rssi"), "asus.client.mac")
    assert len(rssi) == 7
    assert rssi["02:00:00:00:00:02"] == -51
    assert {
        a["asus.connection.type"] for a, _ in points(reader, "asus.client.rssi")
    } == {
        "wifi_2ghz",
        "wifi_5ghz",
    }


async def test_client_without_a_name_has_no_name_attribute(
    telemetry_harness, collector_over_fake
):
    def nameless(clients: dict[str, AsusClient]) -> None:
        clients["02:00:00:00:00:02"].description.name = ""

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"client"}),
        readings=with_reading(AsusData.CLIENTS, nameless),
    )

    attributes = next(
        a
        for a, _ in points(reader, "asus.client.online")
        if a["asus.client.mac"] == "02:00:00:00:00:02"
    )
    assert "asus.client.name" not in attributes


async def test_client_going_offline_keeps_its_series(
    telemetry_harness, collector_over_fake
):
    def leave(clients: dict[str, AsusClient]) -> None:
        gone = clients["02:00:00:00:00:02"]
        gone.state = ConnectionState.DISCONNECTED
        gone.connection = AsusClientConnection()

    async def series_of(label: str, edit: Any) -> dict[tuple, Any]:
        provider = MeterProvider(metric_readers=[reader := InMemoryMetricReader()])
        collector, _ = await collector_over_fake(
            frozenset({"client"}), readings=with_reading(AsusData.CLIENTS, edit)
        )
        register_observables(
            provider.get_meter(label), lambda: collector.latest, frozenset({"client"})
        )
        await collector.poll_once()
        found = {
            tuple(sorted(a.items())): v
            for a, v in points(reader, "asus.client.online")
            if a["asus.client.mac"] == "02:00:00:00:00:02"
        }
        provider.shutdown()
        return found

    series = {
        "on": await series_of("on", lambda c: None),
        "off": await series_of("off", leave),
    }

    (attributes,) = series["on"]
    assert series["on"][attributes] == 1
    assert series["off"] == {attributes: 0}


# MET-15: client details


async def test_client_info_describes_every_client_the_router_remembers(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"client"})
    )

    info = {a["asus.client.mac"]: (a, v) for a, v in points(reader, "asus.client.info")}
    assert len(info) == 49
    assert {v for _, v in info.values()} == {1}
    assert info["02:00:00:00:00:02"][0] == {
        "asus.client.mac": "02:00:00:00:00:02",
        "asus.client.name": "device-3",
        "asus.client.vendor": "LG Innotek",
        "asus.client.ip": "192.0.2.3",
        "asus.client.ip_method": "dhcp",
        "asus.client.internet": "allow",
        "asus.connection.type": "wifi_2ghz",
        "asus.guest": "false",
    }
    # wired is never a guest; a vendor the router does not state is left out
    assert info["02:00:00:00:00:0C"][0] == {
        "asus.client.mac": "02:00:00:00:00:0C",
        "asus.client.name": "device-13",
        "asus.client.ip": "192.0.2.13",
        "asus.client.ip_method": "static",
        "asus.client.internet": "allow",
        "asus.connection.type": "wired",
        "asus.guest": "false",
    }
    # offline: the address the router keeps, no connection
    assert info["02:00:00:00:00:13"][0] == {
        "asus.client.mac": "02:00:00:00:00:13",
        "asus.client.name": "device-17",
        "asus.client.ip": "192.0.2.19",
        "asus.client.ip_method": "static",
        "asus.client.internet": "allow",
    }
    # offline with nothing stated: no address, and `unknown` is not a value
    assert info["02:00:00:00:00:15"][0] == {
        "asus.client.mac": "02:00:00:00:00:15",
        "asus.client.name": "device-8",
        "asus.client.vendor": "Android 17",
    }


async def test_link_rate_and_connected_since_for_connected_wireless_clients(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"client"})
    )

    rates = {
        (a["asus.client.mac"], a["network.io.direction"]): v
        for a, v in points(reader, "asus.client.link_rate")
    }
    assert rates[("02:00:00:00:00:04", "receive")] == 866_700_000
    assert rates[("02:00:00:00:00:02", "transmit")] == 72_200_000
    wireless = set(by(points(reader, "asus.client.rssi"), "asus.client.mac"))
    assert {mac for mac, _ in rates} == wireless
    assert len(rates) == 2 * len(wireless) == 14

    since = by(points(reader, "asus.client.connected_since"), "asus.client.mac")
    assert set(since) == wireless
    assert (
        since["02:00:00:00:00:02"]
        == datetime(2026, 12, 16, 17, 15, 58, tzinfo=UTC).timestamp()
    )


async def test_a_client_that_leaves_keeps_its_details_but_not_its_connection(
    telemetry_harness, collector_over_fake
):
    def leave(clients: dict[str, AsusClient]) -> None:
        clients["02:00:00:00:00:02"].state = ConnectionState.DISCONNECTED

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"client"}),
        readings=with_reading(AsusData.CLIENTS, leave),
    )

    gone = "02:00:00:00:00:02"
    assert gone not in {
        a["asus.client.mac"] for a, _ in points(reader, "asus.client.link_rate")
    }
    assert gone not in by(
        points(reader, "asus.client.connected_since"), "asus.client.mac"
    )
    attributes = next(
        a for a, _ in points(reader, "asus.client.info") if a["asus.client.mac"] == gone
    )
    assert attributes["asus.client.ip"] == "192.0.2.3"
    assert not {"asus.connection.type", "asus.guest"} & set(attributes)


# MET-13: vpn


async def test_vpn_up_per_type_and_unit(telemetry_harness, collector_over_fake):
    _, reader = await observed(
        telemetry_harness, collector_over_fake, frozenset({"vpn"})
    )

    up = {
        (a["asus.vpn.type"], a["asus.vpn.unit"]): v
        for a, v in points(reader, "asus.vpn.up")
    }
    # configured units only: the library pads the five client slots of OpenVPN and
    # WireGuard with an UNKNOWN state, and those are not observed
    assert up == {
        ("openvpn_server", "1"): 1,  # the router's enable flag, on
        ("wireguard_server", "1"): 1,
    }


async def test_vpn_client_is_up_only_when_connected(
    telemetry_harness, collector_over_fake
):
    def connect(clients: dict[int, dict[str, Any]]) -> None:
        clients[1]["state"] = AsusVPNC.CONNECTED
        clients[2]["state"] = AsusVPNC.DISCONNECTED
        clients[3]["state"] = AsusVPNC.ERROR

    def wireguard(clients: dict[int, dict[str, Any]]) -> None:
        clients[4]["state"] = AsusVPNC.CONNECTING

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"vpn"}),
        readings={
            **with_reading(AsusData.OPENVPN_CLIENT, connect),
            **with_reading(AsusData.WIREGUARD_CLIENT, wireguard),
        },
    )

    up = {
        (a["asus.vpn.type"], a["asus.vpn.unit"]): v
        for a, v in points(reader, "asus.vpn.up")
    }
    assert up[("openvpn_client", "1")] == 1
    assert up[("openvpn_client", "2")] == 0
    assert up[("openvpn_client", "3")] == 0
    assert ("openvpn_client", "4") not in up
    assert up[("wireguard_client", "4")] == 0
    assert ("wireguard_client", "1") not in up


async def test_vpn_fusion_profiles_of_other_types_are_vpnc(
    telemetry_harness, collector_over_fake
):
    def add(vpnc: dict[AsusVPNType, dict[int, Any]]) -> None:
        vpnc[AsusVPNType.PPTP][1] = {"state": AsusVPNC.CONNECTED}
        vpnc[AsusVPNType.L2TP][2] = {"state": AsusVPNC.DISCONNECTED}
        vpnc[AsusVPNType.SURFSHARK][3] = {"state": AsusVPNC.UNKNOWN}

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"vpn"}),
        readings=with_reading(AsusData.VPNC, add),
    )

    up = {
        (a["asus.vpn.type"], a["asus.vpn.unit"]): v
        for a, v in points(reader, "asus.vpn.up")
        if a["asus.vpn.type"] == "vpnc"
    }
    # OpenVPN and WireGuard profiles of VPN Fusion are in their own categories already
    assert up == {("vpnc", "pptp-1"): 1, ("vpnc", "l2tp-2"): 0}


# MET-14: speedtest


async def test_speedtest_is_read_never_started(telemetry_harness, collector_over_fake):
    provider, reader = telemetry_harness
    meter = provider.get_meter("test")
    collector, fake = await collector_over_fake(
        frozenset({"speedtest"}), observer=PollInstruments(meter)
    )
    register_observables(meter, lambda: collector.latest, frozenset({"speedtest"}))
    fake.calls.clear()
    await collector.poll_once()
    collect(reader)

    # the stored result is read; nothing else asks the router for anything
    assert {c[0] for c in fake.calls} <= {
        "async_connect",
        "async_get_identity",
        "async_get_data",
        "async_disconnect",
    }
    # the router group's own categories, and the stored speed test result: no other
    # category, so nothing that starts a test or asks for a server list
    assert {c[1] for c in fake.calls if c[0] == "async_get_data"} == {
        AsusData.FIRMWARE,
        AsusData.BOOTTIME,
        AsusData.SPEEDTEST_RESULT,
    }
    assert all(c[2] is True for c in fake.calls if c[0] == "async_get_data")

    assert points(reader, "asus.speedtest.download") == [({}, 936_000_000)]
    assert points(reader, "asus.speedtest.upload") == [({}, 20_000_000)]
    assert points(reader, "asus.speedtest.latency") == [({}, approx(0.0098))]
    assert points(reader, "asus.speedtest.timestamp") == [
        ({}, datetime(2026, 12, 1, 5, 0, 30, tzinfo=UTC).timestamp())
    ]


async def test_speedtest_never_run_is_not_observed(
    telemetry_harness, collector_over_fake
):
    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"speedtest"}),
        readings={AsusData.SPEEDTEST_RESULT: [{}]},
    )

    assert not {n for n in collect(reader) if n.startswith("asus.speedtest.")}


async def test_speedtest_missing_a_field_observes_the_rest(
    telemetry_harness, collector_over_fake
):
    def drop(result: list[dict[str, Any]]) -> None:
        del result[1]["ping"]
        result[1]["timestamp"] = "not a time"

    _, reader = await observed(
        telemetry_harness,
        collector_over_fake,
        frozenset({"speedtest"}),
        readings=with_reading(AsusData.SPEEDTEST_RESULT, drop),
    )

    names = {n for n in collect(reader) if n.startswith("asus.speedtest.")}
    assert names == {"asus.speedtest.download", "asus.speedtest.upload"}
