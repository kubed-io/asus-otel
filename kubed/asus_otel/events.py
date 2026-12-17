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
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any

from asusrouter import AsusData
from opentelemetry.logs import Logger, SeverityNumber
from opentelemetry.util.types import AttributeValue

from kubed.asus_otel.collector import Snapshot
from kubed.asus_otel.config import Settings
from kubed.asus_otel.metrics import (
    CONNECTION_TYPES,
    MBIT,
    VPN_CATEGORIES,
    client_identity,
    clients,
    firmware_version,
    is_connected,
    link_rate,
    port_is_up,
    ports,
    reading,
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


def boot_time(snapshot: Snapshot) -> datetime | None:
    """When the router booted, as the library states it: its clock less the uptime."""
    found = (reading(snapshot, AsusData.BOOTTIME) or {}).get("datetime")
    return found if isinstance(found, datetime) and found.tzinfo is not None else None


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
            "type": CONNECTION_TYPES.get(getattr(connection, "type", None)),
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
        self._reboot_after = timedelta(seconds=2 * settings.interval)
        self._client_events = settings.client_events
        self._up: bool | None = None
        self._boot: datetime | None = None
        self._last: dict[AsusData, Keyed] = {}
        self._keyed: dict[AsusData, tuple[Extract, Compare]] = {
            AsusData.FIRMWARE: (firmware_state, self._firmware),
            AsusData.WAN: (wan_state, self._wan),
            AsusData.PORTS: (port_state, self._ports),
            **{c: (vpn_state, self._vpn) for c, _ in VPN_CATEGORIES},
            AsusData.VPNC: (vpn_state, self._vpn),
        }
        if self._client_events:
            self._keyed[AsusData.CLIENTS] = (client_state, self._clients)

    def observe(self, snapshot: Snapshot) -> list[Event]:
        """The events since the last snapshot; the first of each kind is a baseline."""
        events = self._reachability(snapshot.up)
        for category in snapshot.readings:
            if category is AsusData.BOOTTIME:
                events += self._rebooted(boot_time(narrowed(snapshot, category)))
            elif category in self._keyed:
                extract, compare = self._keyed[category]
                current = extract(narrowed(snapshot, category))
                previous = self._last.get(category)
                self._last[category] = current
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

    def _rebooted(self, boot: datetime | None) -> list[Event]:
        # the library computes the boot time from the uptime each poll, so it jitters by
        # a second; only a move later than two intervals is a reboot (EVT-6)
        if boot is None:
            return []
        previous, self._boot = self._boot, boot
        if previous is None or boot - previous <= self._reboot_after:
            return []
        when = boot.isoformat()
        return [
            Event(
                "asus.router.rebooted",
                INFO,
                f"{self._router} rebooted at {when}.",
                {"previous.boot_time": previous.isoformat(), "current.boot_time": when},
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

    def _clients(
        self, _snapshot: Snapshot, previous: Keyed, current: Keyed
    ) -> list[Event]:
        # a client the router no longer lists has left; one it lists for the first time
        # and connected has joined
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
                over = where.get("type") or "an unknown connection"
                name, severity = "asus.client.connected", INFO
                body = f"{who} connected to {self._router} over {over}."
            else:
                name, severity = "asus.client.disconnected", WARN
                body = f"{who} disconnected from {self._router}."
            events.append(Event(name, severity, body, attributes))
        return sorted(
            events, key=lambda event: str(event.attributes["asus.client.mac"])
        )
