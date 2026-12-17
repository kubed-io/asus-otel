"""The instruments (MET): observables over the latest snapshot, and the poll's own.

Each instrument is a row of `INSTRUMENTS`: its group, name, kind, unit, and an
`observe` function from one snapshot to its (value, attributes) pairs. A value the
snapshot lacks is not observed (MET-4, COL-6); no callback calls the router (COL-5).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from asusrouter import AsusData
from asusrouter.modules.client import AsusClient
from asusrouter.modules.connection import ConnectionStatus, ConnectionType
from asusrouter.modules.endpoint.wan import AsusDualWAN
from asusrouter.modules.openvpn import AsusOVPNClient, AsusOVPNServer
from asusrouter.modules.vpnc import AsusVPNC, AsusVPNType
from asusrouter.modules.wireguard import AsusWireGuardServer
from asusrouter.modules.wlan import Wlan
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from kubed.asus_otel.clients import CONNECTION_TYPES, connection_type, is_connected
from kubed.asus_otel.collector import ReadOutcome, Snapshot

log = logging.getLogger(__name__)

Attributes = dict[str, str | int]
Point = tuple[float | int, Attributes]
Observe = Callable[[Snapshot], Iterable[Point]]
Kind = Literal["gauge", "counter", "updowncounter"]

KIB = 1024
MIB = 1024 * 1024
# MET-20: the semantic conventions' duration buckets, in seconds
DURATION_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.075,
    0.1,
    0.25,
    0.5,
    0.75,
    1,
    2.5,
    5,
    7.5,
    10,
)


@dataclass(frozen=True)
class Instrument:
    group: str
    name: str
    kind: Kind
    unit: str
    description: str
    observe: Observe


# reading helpers: None for what the snapshot lacks or holds in another shape


def reading(snapshot: Snapshot, category: AsusData) -> Mapping[Any, Any] | None:
    """`category`'s reading this poll, when it is a mapping."""
    value = snapshot.readings.get(category)
    return value if isinstance(value, Mapping) else None


def section(parent: Mapping[Any, Any] | None, key: Any) -> Mapping[Any, Any] | None:
    """`parent[key]`, when it is a mapping."""
    value = parent.get(key) if parent is not None else None
    return value if isinstance(value, Mapping) else None


def number(value: Any) -> float | int | None:
    """A finite int or float; a bool, None, a string or NaN is no number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) else None


def scaled(value: Any, factor: int) -> int | None:
    """A number of units, as whole bytes."""
    found = number(value)
    return None if found is None else round(found * factor)


def points(pairs: Iterable[tuple[Any, Attributes]]) -> list[Point]:
    """The pairs whose value is a number; the rest are not observed."""
    return [
        (value, attributes) for value, attributes in pairs if number(value) is not None
    ]


# MET-5: router


def router_up(snapshot: Snapshot) -> list[Point]:
    return [(1 if snapshot.up else 0, {})]


def firmware_version(snapshot: Snapshot) -> str | None:
    """The running firmware's version."""
    current = (reading(snapshot, AsusData.FIRMWARE) or {}).get("current")
    return None if current is None else str(current)


def router_info(snapshot: Snapshot) -> list[Point]:
    version = firmware_version(snapshot)
    if version is None:
        return []
    attributes: Attributes = {"asus.firmware.version": version}
    if snapshot.model:
        attributes["asus.router.model"] = snapshot.model
    return [(1, attributes)]


def firmware_update_available(snapshot: Snapshot) -> list[Point]:
    firmware = reading(snapshot, AsusData.FIRMWARE)
    state = firmware.get("state") if firmware is not None else None
    if not isinstance(state, bool):
        return []
    available = firmware.get("available") if firmware is not None else None
    attributes: Attributes = {}
    if available is not None:
        attributes["asus.firmware.version"] = str(available)
    return [(int(state), attributes)]


def uptime_seconds(snapshot: Snapshot) -> float | int | None:
    """Seconds since the router booted, as the router counts them."""
    return number((reading(snapshot, AsusData.BOOTTIME) or {}).get("uptime"))


def uptime(snapshot: Snapshot) -> list[Point]:
    seconds = uptime_seconds(snapshot)
    return [] if seconds is None else [(float(seconds), {})]


# MET-6: system


def cpu_utilization(snapshot: Snapshot) -> list[Point]:
    """Each core's usage, a percent the library has from its second reading on.

    The router counts cores from 1; the convention's logical CPUs count from 0. The
    library's `total` is an aggregate, not a CPU, and is not observed.
    """
    pairs = []
    for core, usage in (reading(snapshot, AsusData.CPU) or {}).items():
        if (
            isinstance(core, int)
            and not isinstance(core, bool)
            and isinstance(usage, Mapping)
        ):
            percent = number(usage.get("usage"))
            if percent is not None:
                pairs.append((percent / 100, {"cpu.logical_number": core - 1}))
    return pairs


def memory_usage(snapshot: Snapshot) -> list[Point]:
    """The router's used and free memory, in KiB; used is total less free."""
    ram = reading(snapshot, AsusData.RAM) or {}
    return points(
        (scaled(ram.get(state), KIB), {"system.memory.state": state})
        for state in ("used", "free")
    )


def memory_limit(snapshot: Snapshot) -> list[Point]:
    total = scaled((reading(snapshot, AsusData.RAM) or {}).get("total"), KIB)
    return [] if total is None else [(total, {})]


def load_average(snapshot: Snapshot) -> list[Point]:
    load = section(reading(snapshot, AsusData.SYSINFO), "load_avg") or {}
    return points(
        (load.get(minutes), {"asus.period": f"{minutes}m"}) for minutes in (1, 5, 15)
    )


def connections(snapshot: Snapshot) -> list[Point]:
    counts = section(reading(snapshot, AsusData.SYSINFO), "connections") or {}
    return points(
        (counts.get(state), {"asus.state": state}) for state in ("active", "total")
    )


def storage_usage(snapshot: Snapshot) -> list[Point]:
    """JFFS used and free (MiB), NVRAM used (bytes): what the firmware states."""
    memory = section(reading(snapshot, AsusData.SYSINFO), "memory") or {}
    return points(
        [
            (
                scaled(memory.get("jffs_used"), MIB),
                {"asus.storage": "jffs", "asus.state": "used"},
            ),
            (
                scaled(memory.get("jffs_free"), MIB),
                {"asus.storage": "jffs", "asus.state": "free"},
            ),
            (
                scaled(memory.get("nvram"), 1),
                {"asus.storage": "nvram", "asus.state": "used"},
            ),
        ]
    )


# MET-7: temperature


def sensor(key: Any) -> str:
    """`cpu` as it is; a radio by its band, `radio_2ghz` to `radio_6ghz`."""
    if isinstance(key, Wlan):
        return f"radio_{key.value}"
    return str(key)


def temperature(snapshot: Snapshot) -> list[Point]:
    sensors = reading(snapshot, AsusData.TEMPERATURE) or {}
    return points((celsius, {"hw.id": sensor(key)}) for key, celsius in sensors.items())


# MET-8: traffic


def network_io(snapshot: Snapshot) -> list[Point]:
    """Each interface's byte totals, under the library's names (`wan`, `2ghz`)."""
    pairs = []
    for interface, counts in (reading(snapshot, AsusData.NETWORK) or {}).items():
        if isinstance(counts, Mapping):
            for key, direction in (("rx", "receive"), ("tx", "transmit")):
                attributes = {"network.interface.name": str(interface)}
                attributes["network.io.direction"] = direction
                pairs.append((counts.get(key), attributes))
    return points(pairs)


# MET-9: wan


def wan_units(snapshot: Snapshot) -> list[tuple[int, Mapping[Any, Any]]]:
    """The WAN units. The reading is keyed by integer unit; `internet`, `dualwan` and
    the rest are sections of the router, not units."""
    return [
        (unit, found)
        for unit, found in (reading(snapshot, AsusData.WAN) or {}).items()
        if isinstance(unit, int) and not isinstance(unit, bool)
        if isinstance(found, Mapping)
    ]


def wan_is_connected(found: Mapping[Any, Any]) -> bool | None:
    """Whether the unit's WAN state is connected; None when it states none."""
    state = found.get("state")
    if not isinstance(state, ConnectionStatus):
        return None
    return state is ConnectionStatus.CONNECTED


def wan_connected(snapshot: Snapshot) -> list[Point]:
    pairs: list[Point] = []
    for unit, found in wan_units(snapshot):
        connected = wan_is_connected(found)
        if connected is not None:
            pairs.append((int(connected), {"asus.wan.unit": str(unit)}))
    return pairs


def known(value: Any) -> str | None:
    """A text the router stated: not empty, nor the zero address it holds for none."""
    value = getattr(value, "value", value)
    text = value if isinstance(value, str) else None
    return text if text and text != "0.0.0.0" else None


def wan_fields(found: Mapping[Any, Any]) -> dict[str, str | None]:
    """The unit's `ip`, `real_ip`, `gateway` and `protocol`, None where it has none."""
    main = section(found, "main") or {}
    return {
        "ip": known(main.get("ip_address")),
        "real_ip": known(found.get("real_ip")),
        "gateway": known(main.get("gateway")),
        "protocol": known(found.get("protocol")),
    }


def flag(value: Any) -> str | None:
    """A boolean the router stated, as `true` or `false`."""
    return ("true" if value else "false") if isinstance(value, bool) else None


def listed(values: Any) -> str | None:
    """The texts of a list the router stated, in its order, comma separated; an empty
    slot is left out."""
    if not isinstance(values, list | tuple):
        return None
    return ",".join(text for value in values if (text := known(value))) or None


def wan_info(snapshot: Snapshot) -> list[Point]:
    """Each unit's address, gateway, protocol, DNS servers and whether it is the
    primary; an attribute the router has no value for is left out rather than
    empty."""
    pairs = []
    for unit, found in wan_units(snapshot):
        fields = {
            **wan_fields(found),
            "dns": listed((section(found, "main") or {}).get("dns")),
            "primary": flag(found.get("primary")),
        }
        attributes: Attributes = {"asus.wan.unit": str(unit)}
        for field, value in fields.items():
            if value is not None:
                attributes[f"asus.wan.{field}"] = value
        pairs.append((1, attributes))
    return pairs


def wan_active(snapshot: Snapshot) -> list[Point]:
    """1 for the unit the `internet` section names, the one internet traffic goes
    through, and 0 for the others."""
    internet = section(reading(snapshot, AsusData.WAN), "internet") or {}
    active = internet.get("unit")
    if number(active) is None:
        return []
    return [
        (int(unit == active), {"asus.wan.unit": str(unit)})
        for unit, _ in wan_units(snapshot)
    ]


DUALWAN_MODES = {
    AsusDualWAN.FAILOVER: "failover",
    AsusDualWAN.FALLBACK: "fallback",
    AsusDualWAN.LOAD_BALANCE: "load_balance",
}


def dualwan_info(snapshot: Snapshot) -> list[Point]:
    """The dual-WAN switch, mode and the WAN types in the router's order."""
    dualwan = section(reading(snapshot, AsusData.WAN), "dualwan")
    if dualwan is None:
        return []
    found = {
        "asus.dualwan.enabled": flag(dualwan.get("state")),
        "asus.dualwan.mode": DUALWAN_MODES.get(dualwan.get("mode")),
        "asus.dualwan.priority": listed(dualwan.get("priority")),
    }
    attributes: Attributes = {k: v for k, v in found.items() if v is not None}
    return [(1, attributes)] if attributes else []


# MET-10: ports

MBIT = 1_000_000
PORT_ROLES = ("wan", "lan")


def ports(snapshot: Snapshot) -> list[tuple[str, str, Mapping[Any, Any]]]:
    """The Ethernet ports as (role, id, port); USB ports are not observed."""
    found = []
    for port_type, by_unit in (reading(snapshot, AsusData.PORTS) or {}).items():
        role = getattr(port_type, "value", port_type)
        if role in PORT_ROLES and isinstance(by_unit, Mapping):
            for port in by_unit.values():
                if isinstance(port, Mapping) and number(port.get("id")) is not None:
                    found.append((role, str(port["id"]), port))
    return found


def port_is_up(port: Mapping[Any, Any]) -> bool | None:
    """Whether the port has a link; None when the router does not say."""
    state = port.get("state")
    return state if isinstance(state, bool) else None


def link_rate(port: Mapping[Any, Any]) -> int | None:
    """The negotiated rate in bit/s; the library counts Mbit/s, 0 for a port with no
    link and UNKNOWN (negative) for one it cannot tell, which is None here."""
    mbit = number(port.get("link_rate"))
    return scaled(mbit, MBIT) if mbit is not None and mbit >= 0 else None


def port_up(snapshot: Snapshot) -> list[Point]:
    pairs: list[Point] = []
    for role, port_id, port in ports(snapshot):
        up = port_is_up(port)
        if up is not None:
            pairs.append((int(up), {"asus.port.role": role, "asus.port.id": port_id}))
    return pairs


def port_link_rate(snapshot: Snapshot) -> list[Point]:
    return points(
        (link_rate(port), {"asus.port.role": role, "asus.port.id": port_id})
        for role, port_id, port in ports(snapshot)
    )


# MET-11, MET-12: clients


def clients(snapshot: Snapshot) -> list[AsusClient]:
    return [
        found
        for found in (reading(snapshot, AsusData.CLIENTS) or {}).values()
        if isinstance(found, AsusClient)
    ]


def is_guest(client: AsusClient) -> bool:
    """On a guest network: never a wired client (MET-11), whatever the library says."""
    return connection_type(client) != "wired" and (
        getattr(client.connection, "guest", None) is True
    )


def clients_connected(snapshot: Snapshot) -> list[Point]:
    """Connected clients by type and guest network, every pair counted, even at zero, so
    a series does not vanish when its last client leaves. A wired client has no guest
    network."""
    found = clients(snapshot)
    if not found and reading(snapshot, AsusData.CLIENTS) is None:
        return []
    counts: dict[tuple[str, str], int] = {}
    for kind, name in CONNECTION_TYPES.items():
        if kind is not ConnectionType.DISCONNECTED:
            for guest in ("false",) if name == "wired" else ("false", "true"):
                counts[(name, guest)] = 0
    for client in found:
        name = connection_type(client)
        if is_connected(client) and name is not None:
            guest = "true" if is_guest(client) else "false"
            counts[(name, guest)] = counts.get((name, guest), 0) + 1
    return [
        (count, {"asus.connection.type": name, "asus.guest": guest})
        for (name, guest), count in counts.items()
    ]


def client_identity(client: AsusClient) -> Attributes | None:
    """The MAC, and the name when the router has one; both stay while the client is
    offline, so its series is the same one."""
    mac = client.description.mac
    if not isinstance(mac, str) or not mac:
        return None
    attributes: Attributes = {"asus.client.mac": mac}
    if isinstance(client.description.name, str) and client.description.name:
        attributes["asus.client.name"] = client.description.name
    return attributes


def client_online(snapshot: Snapshot) -> list[Point]:
    """Every client the router remembers: 1 when connected, 0 when not."""
    pairs = []
    for client in clients(snapshot):
        attributes = client_identity(client)
        if attributes is not None:
            pairs.append((int(is_connected(client)), attributes))
    return pairs


def client_rssi(snapshot: Snapshot) -> list[Point]:
    """Signal strength of connected wireless clients, in dBm, by band."""
    pairs = []
    for client in clients(snapshot):
        attributes = client_identity(client)
        band = connection_type(client)
        if attributes is not None and is_connected(client) and band is not None:
            attributes["asus.connection.type"] = band
            pairs.append((getattr(client.connection, "rssi", None), attributes))
    return points(pairs)


# MET-15: client details


def stated(value: Any) -> str | None:
    """A text the router stated (`known`), and not the library's `unknown`."""
    text = known(value)
    return text if text != "unknown" else None


def client_info(snapshot: Snapshot) -> list[Point]:
    """Every client the router remembers, described: its address, vendor, how it got
    the address, its internet access and, while connected, its band and guest
    network."""
    pairs = []
    for client in clients(snapshot):
        attributes = client_identity(client)
        if attributes is None:
            continue
        connection = client.connection
        found = {
            "asus.client.vendor": stated(client.description.vendor),
            "asus.client.ip": stated(getattr(connection, "ip_address", None)),
            "asus.client.ip_method": stated(getattr(connection, "ip_method", None)),
            "asus.client.internet": stated(getattr(connection, "internet_mode", None)),
        }
        if is_connected(client):
            found["asus.connection.type"] = connection_type(client)
            found["asus.guest"] = "true" if is_guest(client) else "false"
        attributes.update({k: v for k, v in found.items() if v is not None})
        pairs.append((1, attributes))
    return pairs


def connected_wireless(snapshot: Snapshot) -> list[tuple[AsusClient, Attributes]]:
    """Connected clients with a wireless connection, and their identity."""
    found = []
    for client in clients(snapshot):
        attributes = client_identity(client)
        if (
            attributes is not None
            and is_connected(client)
            and connection_type(client) != "wired"
        ):
            found.append((client, attributes))
    return found


def client_link_rate(snapshot: Snapshot) -> list[Point]:
    """A connected wireless client's link rates in bit/s; the library counts Mbit/s."""
    pairs = []
    for client, attributes in connected_wireless(snapshot):
        for direction, field in (("receive", "rx_speed"), ("transmit", "tx_speed")):
            rate = scaled(getattr(client.connection, field, None), MBIT)
            pairs.append((rate, {**attributes, "network.io.direction": direction}))
    return points(pairs)


def client_connected_since(snapshot: Snapshot) -> list[Point]:
    """When a connected wireless client joined, in seconds since the epoch."""
    pairs = []
    for client, attributes in connected_wireless(snapshot):
        since = getattr(client.connection, "since", None)
        if isinstance(since, datetime):
            pairs.append((since.timestamp(), attributes))
    return points(pairs)


# MET-13: vpn

# A slot is configured when the router states its state: the library pads the five
# client slots of OpenVPN and WireGuard with UNKNOWN, and a server slot is present
# only when the router has one. The states are IntEnums that compare equal by value
# across classes, so they are matched by identity. The OpenVPN server's state is the
# router's enable flag (`ON` is `CONNECTING`, 1), so an enabled server is up.
UNCONFIGURED = (AsusVPNC.UNKNOWN, AsusOVPNClient.UNKNOWN, AsusOVPNServer.UNKNOWN)
UP = (
    AsusVPNC.CONNECTED,
    AsusOVPNClient.CONNECTED,
    AsusOVPNServer.CONNECTING,
    AsusWireGuardServer.ON,
)
VPN_CATEGORIES = (
    (AsusData.OPENVPN_CLIENT, "openvpn_client"),
    (AsusData.OPENVPN_SERVER, "openvpn_server"),
    (AsusData.WIREGUARD_CLIENT, "wireguard_client"),
    (AsusData.WIREGUARD_SERVER, "wireguard_server"),
)
# VPN Fusion's OpenVPN and WireGuard profiles are in their own categories
FUSION_OTHER = (AsusVPNType.L2TP, AsusVPNType.PPTP, AsusVPNType.SURFSHARK)


def vpn_slots(snapshot: Snapshot) -> list[tuple[str, str, Any]]:
    """(type, unit, state) of every configured slot."""
    found = []
    for category, name in VPN_CATEGORIES:
        for unit, slot in (reading(snapshot, category) or {}).items():
            if isinstance(slot, Mapping):
                found.append((name, str(unit), slot.get("state")))
    for fusion_type, profiles in (reading(snapshot, AsusData.VPNC) or {}).items():
        if fusion_type in FUSION_OTHER and isinstance(profiles, Mapping):
            for unit, slot in profiles.items():
                if isinstance(slot, Mapping):
                    unit_name = f"{fusion_type.value.lower()}-{unit}"
                    found.append(("vpnc", unit_name, slot.get("state")))
    return found


def vpn_is_up(state: Any) -> bool | None:
    """Whether a slot's state is up; None for a slot that is not configured."""
    if not isinstance(state, Enum) or any(state is unknown for unknown in UNCONFIGURED):
        return None
    return any(state is up for up in UP)


def vpn_up(snapshot: Snapshot) -> list[Point]:
    pairs: list[Point] = []
    for name, unit, state in vpn_slots(snapshot):
        up = vpn_is_up(state)
        if up is not None:
            pairs.append((int(up), {"asus.vpn.type": name, "asus.vpn.unit": unit}))
    return pairs


# MET-14: speedtest


def last_result(snapshot: Snapshot) -> Mapping[Any, Any] | None:
    """The router's stored result: the last finished step of Ookla's progress list,
    which is empty until a test has run."""
    steps = snapshot.readings.get(AsusData.SPEEDTEST_RESULT)
    if not isinstance(steps, list):
        return None
    for step in reversed(steps):
        if isinstance(step, Mapping) and step.get("type") == "result":
            return step
    return None


def speedtest_rate(snapshot: Snapshot, direction: str) -> list[Point]:
    """Ookla's `bandwidth` is bytes per second."""
    bits = scaled((section(last_result(snapshot), direction) or {}).get("bandwidth"), 8)
    return [] if bits is None else [(bits, {})]


def speedtest_download(snapshot: Snapshot) -> list[Point]:
    return speedtest_rate(snapshot, "download")


def speedtest_upload(snapshot: Snapshot) -> list[Point]:
    return speedtest_rate(snapshot, "upload")


def speedtest_latency(snapshot: Snapshot) -> list[Point]:
    """Ookla's idle latency, in milliseconds."""
    millis = number((section(last_result(snapshot), "ping") or {}).get("latency"))
    return [] if millis is None else [(millis / 1000, {})]


def speedtest_timestamp(snapshot: Snapshot) -> list[Point]:
    stamp = (last_result(snapshot) or {}).get("timestamp")
    try:
        moment = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        return []
    if moment is None or moment.tzinfo is None:
        return []
    return [(moment.timestamp(), {})]


# MET-16: wlan

# the router's bandwidth codes, as MHz; another code is left out
BANDWIDTHS = {"0": "auto", "1": "20", "2": "40", "3": "80", "5": "160"}


def radios(snapshot: Snapshot) -> list[tuple[str, Mapping[Any, Any]]]:
    """Each radio as (band, its settings), by the library's band names (`2ghz`)."""
    return [
        (band, found)
        for key, found in (reading(snapshot, AsusData.WLAN) or {}).items()
        if (band := known(key)) and isinstance(found, Mapping)
    ]


def guest_networks(snapshot: Snapshot) -> list[tuple[str, str, Mapping[Any, Any]]]:
    """Each guest network slot as (band, index, its settings): `2ghz_1` is 2ghz, 1."""
    found = []
    for key, network in (reading(snapshot, AsusData.GWLAN) or {}).items():
        band, _, index = (known(key) or "").rpartition("_")
        if band and index.isdigit() and isinstance(network, Mapping):
            found.append((band, index, network))
    return found


def radio_is_on(radio: Mapping[Any, Any]) -> bool | None:
    on = radio.get("radio")
    return on if isinstance(on, bool) else None


def guest_is_on(network: Mapping[Any, Any]) -> bool | None:
    on = network.get("bss_enabled")
    return on if isinstance(on, bool) else None


def channel(value: Any) -> str | None:
    """The configured channel; `auto` when the router picks (empty or 0)."""
    text = str(value) if isinstance(value, str | int) else None
    if text in ("", "0"):
        return "auto"
    return known(text)


def wlan_up(snapshot: Snapshot) -> list[Point]:
    pairs: list[Point] = []
    for band, radio in radios(snapshot):
        on = radio_is_on(radio)
        if on is not None:
            pairs.append((int(on), {"asus.wlan.band": band}))
    return pairs


def wlan_info(snapshot: Snapshot) -> list[Point]:
    """Each radio's settings; only the fields named here are read, never a
    passphrase, key or RADIUS field."""
    pairs = []
    for band, radio in radios(snapshot):
        found = {
            "asus.wlan.ssid": known(radio.get("ssid")),
            "asus.wlan.auth_mode": known(radio.get("auth_mode_x")),
            "asus.wlan.channel": channel(radio.get("channel")),
            "asus.wlan.bandwidth": BANDWIDTHS.get(str(radio.get("bw"))),
            "asus.wlan.hidden": flag(radio.get("closed")),
        }
        attributes: Attributes = {"asus.wlan.band": band}
        attributes.update({k: v for k, v in found.items() if v is not None})
        pairs.append((1, attributes))
    return pairs


def guest_wlan_up(snapshot: Snapshot) -> list[Point]:
    pairs: list[Point] = []
    for band, index, network in guest_networks(snapshot):
        on = guest_is_on(network)
        if on is not None:
            identity = {"asus.wlan.band": band, "asus.guest_wlan.index": index}
            pairs.append((int(on), identity))
    return pairs


def guest_wlan_info(snapshot: Snapshot) -> list[Point]:
    """Each guest network that is on; only the fields named here are read."""
    pairs = []
    for band, index, network in guest_networks(snapshot):
        if guest_is_on(network) is not True:
            continue
        found = {
            "asus.wlan.ssid": known(network.get("ssid")),
            "asus.wlan.auth_mode": known(network.get("auth_mode_x")),
            "asus.guest_wlan.lan_access": flag(network.get("lanaccess")),
        }
        attributes: Attributes = {
            "asus.wlan.band": band,
            "asus.guest_wlan.index": index,
        }
        attributes.update({k: v for k, v in found.items() if v is not None})
        pairs.append((1, attributes))
    return pairs


# a boolean or info gauge has no unit, so no exporter suffixes its name (MET-3)
INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument(
        "router",
        "asus.router.up",
        "gauge",
        "",
        "1 when the last poll logged in and read at least one category",
        router_up,
    ),
    Instrument(
        "router",
        "asus.router.info",
        "gauge",
        "",
        "The router's model and firmware",
        router_info,
    ),
    Instrument(
        "router",
        "asus.firmware.update_available",
        "gauge",
        "",
        "1 when the router offers a firmware update",
        firmware_update_available,
    ),
    Instrument(
        "router", "system.uptime", "gauge", "s", "Time since the router booted", uptime
    ),
    Instrument(
        "system",
        "system.cpu.utilization",
        "gauge",
        "1",
        "Each logical CPU's utilization since the last poll",
        cpu_utilization,
    ),
    Instrument(
        "system",
        "system.memory.usage",
        "updowncounter",
        "By",
        "Memory by state",
        memory_usage,
    ),
    Instrument(
        "system",
        "system.memory.limit",
        "updowncounter",
        "By",
        "Total memory",
        memory_limit,
    ),
    Instrument(
        "system", "asus.system.load_average", "gauge", "1", "Load average", load_average
    ),
    Instrument(
        "system",
        "asus.system.connections",
        "gauge",
        "{connection}",
        "Tracked connections",
        connections,
    ),
    Instrument(
        "system",
        "asus.storage.usage",
        "gauge",
        "By",
        "JFFS and NVRAM space",
        storage_usage,
    ),
    Instrument(
        "temperature",
        "hw.temperature",
        "gauge",
        "Cel",
        "Sensor temperature",
        temperature,
    ),
    Instrument(
        "traffic",
        "system.network.io",
        "counter",
        "By",
        "Bytes received and transmitted per interface",
        network_io,
    ),
    Instrument(
        "wan",
        "asus.wan.connected",
        "gauge",
        "",
        "1 when the WAN unit is connected",
        wan_connected,
    ),
    Instrument(
        "wan",
        "asus.wan.active",
        "gauge",
        "",
        "1 for the WAN unit internet traffic goes through",
        wan_active,
    ),
    Instrument(
        "wan",
        "asus.wan.info",
        "gauge",
        "",
        "The WAN unit's address, gateway, protocol and DNS servers",
        wan_info,
    ),
    Instrument(
        "wan",
        "asus.dualwan.info",
        "gauge",
        "",
        "The dual-WAN switch, mode and priority",
        dualwan_info,
    ),
    Instrument(
        "ports", "asus.port.up", "gauge", "", "1 when the port has a link", port_up
    ),
    Instrument(
        "ports",
        "asus.port.link_rate",
        "gauge",
        "bit/s",
        "The port's negotiated link rate",
        port_link_rate,
    ),
    Instrument(
        "clients",
        "asus.clients.connected",
        "gauge",
        "{client}",
        "Connected clients by connection type and guest network",
        clients_connected,
    ),
    Instrument(
        "client",
        "asus.client.online",
        "gauge",
        "",
        "1 when the client is connected",
        client_online,
    ),
    Instrument(
        "client",
        "asus.client.rssi",
        "gauge",
        "dBm",
        "A connected wireless client's signal strength",
        client_rssi,
    ),
    Instrument(
        "client",
        "asus.client.info",
        "gauge",
        "",
        "The client's address, vendor, band and internet access",
        client_info,
    ),
    Instrument(
        "client",
        "asus.client.link_rate",
        "gauge",
        "bit/s",
        "A connected wireless client's link rate",
        client_link_rate,
    ),
    Instrument(
        "client",
        "asus.client.connected_since",
        "gauge",
        "s",
        "When a connected wireless client joined",
        client_connected_since,
    ),
    Instrument("vpn", "asus.vpn.up", "gauge", "", "1 when the VPN unit is up", vpn_up),
    Instrument(
        "speedtest",
        "asus.speedtest.download",
        "gauge",
        "bit/s",
        "Download rate of the router's last speed test",
        speedtest_download,
    ),
    Instrument(
        "speedtest",
        "asus.speedtest.upload",
        "gauge",
        "bit/s",
        "Upload rate of the router's last speed test",
        speedtest_upload,
    ),
    Instrument(
        "speedtest",
        "asus.speedtest.latency",
        "gauge",
        "s",
        "Latency of the router's last speed test",
        speedtest_latency,
    ),
    Instrument(
        "speedtest",
        "asus.speedtest.timestamp",
        "gauge",
        "s",
        "When the router's last speed test finished, in seconds since the epoch",
        speedtest_timestamp,
    ),
    Instrument("wlan", "asus.wlan.up", "gauge", "", "1 when the radio is on", wlan_up),
    Instrument(
        "wlan",
        "asus.wlan.info",
        "gauge",
        "",
        "The radio's SSID, security, channel and width",
        wlan_info,
    ),
    Instrument(
        "wlan",
        "asus.guest_wlan.up",
        "gauge",
        "",
        "1 when the guest network is on",
        guest_wlan_up,
    ),
    Instrument(
        "wlan",
        "asus.guest_wlan.info",
        "gauge",
        "",
        "A guest network's SSID, security and home network access",
        guest_wlan_info,
    ),
)


def callback(
    latest: Callable[[], Snapshot | None], instrument: Instrument
) -> Callable[[CallbackOptions], list[Observation]]:
    """Read `latest()` once: nothing before the first poll; a failure logs its type."""

    def observe(_options: CallbackOptions) -> list[Observation]:
        snapshot = latest()
        if snapshot is None:
            return []
        try:
            pairs = list(instrument.observe(snapshot))
        except Exception as exc:  # noqa: BLE001 - one instrument's failure is its own
            # the type only: a value can carry what the router sent (COL-11)
            log.error("%s callback failed: %s", instrument.name, type(exc).__name__)
            return []
        return [Observation(value, attributes) for value, attributes in pairs]

    return observe


def register_observables(
    meter: Meter, latest: Callable[[], Snapshot | None], groups: frozenset[str]
) -> None:
    """Register the observables of `groups`, and of `router`, always on (MET-1)."""
    create = {
        "gauge": meter.create_observable_gauge,
        "counter": meter.create_observable_counter,
        "updowncounter": meter.create_observable_up_down_counter,
    }
    enabled = {"router", *groups}
    for instrument in INSTRUMENTS:
        if instrument.group in enabled:
            create[instrument.kind](
                instrument.name,
                callbacks=[callback(latest, instrument)],
                unit=instrument.unit,
                description=instrument.description,
            )


class PollInstruments:
    """The collector's own instruments (MET-20, MET-21), fed as its ReadObserver."""

    def __init__(self, meter: Meter) -> None:
        self._duration = meter.create_histogram(
            "asus.poll.duration",
            unit="s",
            description="Each category's read",
            explicit_bucket_boundaries_advisory=DURATION_BUCKETS,
        )
        self._errors = meter.create_counter(
            "asus.poll.errors", unit="{error}", description="Failed reads and logins"
        )

    def on_read(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None:
        self._duration.record(
            seconds, {"asus.category": category.value, "asus.outcome": outcome.value}
        )
        # an unsupported read, such as a speed test never run, is no error
        if outcome is ReadOutcome.ERROR:
            self._errors.add(
                1,
                {"asus.category": category.value, "error.type": error_type or "_OTHER"},
            )

    def on_login_failed(self, error_type: str) -> None:
        # one failure for the poll, and no duration: nothing was read
        self._errors.add(1, {"asus.category": "login", "error.type": error_type})
