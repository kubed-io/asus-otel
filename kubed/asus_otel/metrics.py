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
from typing import Any, Literal

from asusrouter import AsusData
from asusrouter.modules.wlan import Wlan
from opentelemetry.metrics import CallbackOptions, Meter, Observation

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


def router_info(snapshot: Snapshot) -> list[Point]:
    current = (reading(snapshot, AsusData.FIRMWARE) or {}).get("current")
    if current is None:
        return []
    attributes: Attributes = {"asus.firmware.version": str(current)}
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


def uptime(snapshot: Snapshot) -> list[Point]:
    seconds = number((reading(snapshot, AsusData.BOOTTIME) or {}).get("uptime"))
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


INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument(
        "router",
        "asus.router.up",
        "gauge",
        "1",
        "1 when the last poll logged in and read at least one category",
        router_up,
    ),
    Instrument(
        "router",
        "asus.router.info",
        "gauge",
        "1",
        "The router's model and firmware",
        router_info,
    ),
    Instrument(
        "router",
        "asus.firmware.update_available",
        "gauge",
        "1",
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
