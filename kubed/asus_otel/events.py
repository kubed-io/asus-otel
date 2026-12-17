"""The events (EVT): changes between snapshots, written as OpenTelemetry log records.

Each category's reading is compared with that category's last successful one, however
many polls ago it was (EVT-2). State is derived through metrics.py's helpers, so an
event and a gauge never disagree on what "connected", "up" or a rate is. The detector
keeps only values it extracted, never a reading the library could still edit.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import Any

from asusrouter import AsusData
from opentelemetry.logs import Logger, SeverityNumber
from opentelemetry.util.types import AttributeValue

from kubed.asus_otel.clients import connection_type, is_connected
from kubed.asus_otel.collector import Snapshot
from kubed.asus_otel.config import Settings
from kubed.asus_otel.metrics import (
    MBIT,
    VPN_CATEGORIES,
    client_identity,
    clients,
    firmware_version,
    guest_is_on,
    guest_networks,
    link_rate,
    port_is_up,
    ports,
    radio_is_on,
    radios,
    uptime_seconds,
    vpn_is_up,
    vpn_slots,
    wan_fields,
    wan_is_connected,
    wan_units,
)

INFO = SeverityNumber.INFO
WARN = SeverityNumber.WARN

# a field's value as extracted; None is "the router states none"
Value = AttributeValue | None
State = dict[str, Value]
# each thing's state by its identity: a WAN unit, a port, a VPN slot, a client
Keyed = dict[Any, State]
Extract = Callable[[Snapshot], Keyed]

# every category holding VPN slots
VPN_DATA = frozenset({*(c for c, _ in VPN_CATEGORIES), AsusData.VPNC})


@dataclass(frozen=True)
class Event:
    name: str
    severity: SeverityNumber
    body: str
    attributes: dict[str, AttributeValue]


def emit(logger: Logger, events: Iterable[Event]) -> None:
    """One log record per event; its name is the record's `event_name` (EVT-1)."""
    for event in events:
        logger.emit(
            event_name=event.name,
            severity_number=event.severity,
            severity_text=event.severity.name,
            body=event.body,
            attributes=event.attributes,
        )


Compare = Callable[[Snapshot, Keyed, Keyed], list[Event]]


# extraction: one category's reading to plain values, keyed by the thing they describe


def narrowed(snapshot: Snapshot, category: AsusData) -> Snapshot:
    """The snapshot holding only `category`'s reading, for a helper reading several."""
    only = MappingProxyType({category: snapshot.readings[category]})
    return dataclasses.replace(snapshot, readings=only)


def firmware_state(snapshot: Snapshot) -> Keyed:
    return {None: {"version": firmware_version(snapshot)}}


def wan_state(snapshot: Snapshot) -> Keyed:
    return {
        str(unit): {"connected": wan_is_connected(found), **wan_fields(found)}
        for unit, found in wan_units(snapshot)
    }


def port_state(snapshot: Snapshot) -> Keyed:
    return {
        (role, port_id): {"up": port_is_up(port), "link_rate": link_rate(port)}
        for role, port_id, port in ports(snapshot)
    }


def vpn_state(snapshot: Snapshot) -> Keyed:
    return {
        (name, unit): {"up": vpn_is_up(state)}
        for name, unit, state in vpn_slots(snapshot)
    }


def wlan_state(snapshot: Snapshot) -> Keyed:
    """Each radio by (band, None), each guest network by (band, index)."""
    found: Keyed = {
        (band, None): {"up": radio_is_on(radio)} for band, radio in radios(snapshot)
    }
    for band, index, network in guest_networks(snapshot):
        found[(band, index)] = {"up": guest_is_on(network)}
    return found


def client_state(snapshot: Snapshot) -> Keyed:
    found: Keyed = {}
    for client in clients(snapshot):
        identity = client_identity(client)
        if identity is None:
            continue
        connection = client.connection
        address = getattr(connection, "ip_address", None)
        found[identity["asus.client.mac"]] = {
            "connected": is_connected(client),
            "name": identity.get("asus.client.name"),
            "ip": address if isinstance(address, str) and address else None,
            "type": connection_type(client),
        }
    return found


# comparison


def changed(previous: State, current: State) -> dict[str, tuple[Value, Value]]:
    return {
        field: (previous.get(field), value)
        for field, value in current.items()
        if previous.get(field) != value
    }


def change_attributes(
    identity: Mapping[str, AttributeValue], changes: Mapping[str, tuple[Value, Value]]
) -> dict[str, AttributeValue]:
    """The identity, then `previous.<field>` and `current.<field>` of each change; a
    value the router does not state is left out (MET-9)."""
    attributes = dict(identity)
    for field, (before, after) in changes.items():
        if before is not None:
            attributes[f"previous.{field}"] = before
        if after is not None:
            attributes[f"current.{field}"] = after
    return attributes


def went_down(changes: Mapping[str, tuple[Value, Value]], field: str) -> bool:
    return changes.get(field) == (True, False)


def shown(value: Value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "none" if value is None else str(value)


def described(changes: Mapping[str, tuple[Value, Value]]) -> str:
    return ", ".join(
        f"{field} from {shown(before)} to {shown(after)}"
        for field, (before, after) in changes.items()
    )


def rate(bits: Value) -> str:
    if not isinstance(bits, int):
        return "an unknown rate"
    return f"{bits // MBIT} Mbit/s"


class EventDetector:
    """Turns each snapshot into the changes since each category's last reading."""

    def __init__(self, settings: Settings) -> None:
        self._router = settings.router_name
        self._slack = 2 * settings.interval
        self._client_events = settings.client_events
        self._up: bool | None = None
        # the last BOOTTIME reading's uptime, and when the collector's clock read it
        self._uptime: tuple[float | int, float] | None = None
        self._last: dict[AsusData, Keyed] = {}
        self._keyed: dict[AsusData, tuple[Extract, Compare]] = {
            AsusData.FIRMWARE: (firmware_state, self._firmware),
            AsusData.WAN: (wan_state, self._wan),
            AsusData.PORTS: (port_state, self._ports),
            **dict.fromkeys(VPN_DATA, (vpn_state, self._vpn)),
            **dict.fromkeys((AsusData.WLAN, AsusData.GWLAN), (wlan_state, self._wlan)),
        }
        if self._client_events:
            self._keyed[AsusData.CLIENTS] = (client_state, self._clients)

    def observe(self, snapshot: Snapshot) -> list[Event]:
        """The events since the last snapshot; the first of each kind is a baseline."""
        events = self._reachability(snapshot.up)
        for category in snapshot.readings:
            if category is AsusData.BOOTTIME:
                events += self._rebooted(snapshot)
            elif category in self._keyed:
                extract, compare = self._keyed[category]
                current = extract(narrowed(snapshot, category))
                previous = self._last.get(category)
                self._last[category] = self._remembered(category, previous, current)
                if previous is not None:
                    events += compare(snapshot, previous, current)
        return events

    def _reachability(self, up: bool) -> list[Event]:
        # the first snapshot is the baseline, down or up: a restart of asus-otel is not
        # a change on the router, and asus.router.up already says it is down (D9)
        previous, self._up = self._up, up
        if previous is None or previous == up:
            return []
        if up:
            return [
                Event(
                    "asus.router.reachable",
                    INFO,
                    f"{self._router} is reachable.",
                    {},
                )
            ]
        return [
            Event(
                "asus.router.unreachable", WARN, f"{self._router} is unreachable.", {}
            )
        ]

    def _remembered(
        self, category: AsusData, previous: Keyed | None, current: Keyed
    ) -> Keyed:
        """What the next reading is compared with. A VPN slot keeps its last known up:
        up, then unknown, then down is still a VPN going down."""
        if category not in VPN_DATA:
            return current
        kept = dict(previous or {})
        kept.update({key: s for key, s in current.items() if s["up"] is not None})
        return kept

    def _rebooted(self, snapshot: Snapshot) -> list[Event]:
        """EVT-6, from the uptime and the collector's monotonic clock at the reading,
        never the router's clock: its time steps when NTP syncs, and a stock router
        boots on a clock years old.

        A reboot is the uptime going back (rule A), or falling more than two intervals
        behind what the time since the last reading adds to it (rule B), which catches
        a reboot hidden by an outage longer than the uptime it ended at.
        """
        seconds = uptime_seconds(narrowed(snapshot, AsusData.BOOTTIME))
        if seconds is None:
            return []
        now = snapshot.read_at[AsusData.BOOTTIME]
        last, self._uptime = self._uptime, (seconds, now)
        if last is None:
            return []
        before, then = last
        expected = before + (now - then)
        if not (seconds < before or seconds + self._slack < expected):
            return []
        booted = snapshot.taken_at - timedelta(seconds=seconds)
        when = booted.replace(microsecond=0).isoformat()
        return [
            Event(
                "asus.router.rebooted",
                INFO,
                f"{self._router} rebooted at about {when}.",
                {"previous.uptime": before, "current.uptime": seconds},
            )
        ]

    def _firmware(
        self, snapshot: Snapshot, previous: Keyed, current: Keyed
    ) -> list[Event]:
        before, after = previous[None]["version"], current[None]["version"]
        if before is None or after is None or before == after:
            return []
        identity: dict[str, AttributeValue] = {}
        if snapshot.model:
            identity["asus.router.model"] = snapshot.model
        changes = {"version": (before, after)}
        return [
            Event(
                "asus.firmware.changed",
                INFO,
                f"{self._router} firmware changed from {before} to {after}.",
                change_attributes(identity, changes),
            )
        ]

    def _wan(self, _snapshot: Snapshot, previous: Keyed, current: Keyed) -> list[Event]:
        events = []
        for unit, state in current.items():
            changes = changed(previous.get(unit, state), state)
            if not changes:
                continue
            down = went_down(changes, "connected")
            events.append(
                Event(
                    "asus.wan.changed",
                    WARN if down else INFO,
                    f"{self._router} WAN {unit} changed {described(changes)}.",
                    change_attributes({"asus.wan.unit": unit}, changes),
                )
            )
        return events

    def _ports(
        self, _snapshot: Snapshot, previous: Keyed, current: Keyed
    ) -> list[Event]:
        events = []
        for (role, port_id), state in current.items():
            changes = changed(previous.get((role, port_id), state), state)
            if not changes:
                continue
            down = went_down(changes, "up")
            port = f"{self._router} {role} port {port_id}"
            if down:
                body = f"{port} lost its link."
            elif changes.get("up") == (False, True):
                body = f"{port} linked at {rate(state['link_rate'])}."
            else:
                before, after = changes.get("link_rate", (None, None))
                body = f"{port} link rate changed from {rate(before)} to {rate(after)}."
            identity = {"asus.port.role": role, "asus.port.id": port_id}
            events.append(
                Event(
                    "asus.port.changed",
                    WARN if down else INFO,
                    body,
                    change_attributes(identity, changes),
                )
            )
        return events

    def _vpn(self, _snapshot: Snapshot, previous: Keyed, current: Keyed) -> list[Event]:
        # up or down only: a slot that is configured or removed is no such change
        events = []
        for (name, unit), state in current.items():
            before = previous.get((name, unit), {}).get("up")
            after = state["up"]
            if before is None or after is None or before == after:
                continue
            direction = "up" if after else "down"
            events.append(
                Event(
                    "asus.vpn.changed",
                    INFO if after else WARN,
                    f"{self._router} VPN {name} {unit} went {direction}.",
                    change_attributes(
                        {"asus.vpn.type": name, "asus.vpn.unit": unit},
                        {"up": (before, after)},
                    ),
                )
            )
        return events

    def _wlan(
        self, _snapshot: Snapshot, previous: Keyed, current: Keyed
    ) -> list[Event]:
        # on or off only: a setting that changes, or a slot that appears, is no such
        # change
        events = []
        for (band, index), state in current.items():
            before = previous.get((band, index), {}).get("up")
            after = state["up"]
            if before is None or after is None or before == after:
                continue
            identity: dict[str, AttributeValue] = {"asus.wlan.band": band}
            what = f"{band} radio"
            if index is not None:
                identity["asus.guest_wlan.index"] = index
                what = f"{band} guest network {index}"
            direction = "on" if after else "off"
            events.append(
                Event(
                    "asus.wlan.changed",
                    INFO if after else WARN,
                    f"{self._router} {what} turned {direction}.",
                    change_attributes(identity, {"up": (before, after)}),
                )
            )
        return events

    def _clients(
        self, _snapshot: Snapshot, previous: Keyed, current: Keyed
    ) -> list[Event]:
        # a client the router no longer lists has left; one it lists for the first time
        # and connected has joined. Both are INFO: a phone leaving is no outage (EVT-4)
        events = []
        for mac in {*previous, *current}:
            before = previous.get(mac, {})
            after = current.get(mac, {})
            was, now = before.get("connected") is True, after.get("connected") is True
            if was == now:
                continue
            # where it is now, or where it was when it left
            where = after if now else before
            attributes: dict[str, AttributeValue] = {"asus.client.mac": mac}
            for field, key in (
                ("name", "asus.client.name"),
                ("ip", "asus.client.ip"),
                ("type", "asus.connection.type"),
            ):
                value = where.get(field)
                if value is not None:
                    attributes[key] = value
            who = where.get("name") or mac
            if now:
                name = "asus.client.connected"
                body = f"{who} connected to {self._router} over {where['type']}."
            else:
                name = "asus.client.disconnected"
                body = f"{who} disconnected from {self._router}."
            events.append(Event(name, INFO, body, attributes))
        return sorted(
            events, key=lambda event: str(event.attributes["asus.client.mac"])
        )
