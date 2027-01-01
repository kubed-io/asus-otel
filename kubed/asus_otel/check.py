"""`asus-otel check` (RUN-2): what the router has, read once and printed."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TextIO

from asusrouter import AsusData, AsusRouter

from kubed.asus_otel.collector import Collector, ReadOutcome, Snapshot, error_type
from kubed.asus_otel.config import Settings
from kubed.asus_otel.groups import ALL_GROUPS, GROUPS
from kubed.asus_otel.metrics import INSTRUMENTS, Instrument, firmware_version, number


class _Outcomes:
    """What each category's read came to, as the collector's ReadObserver."""

    def __init__(self) -> None:
        self.seen: dict[AsusData, tuple[ReadOutcome, str | None]] = {}

    def on_read(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None:
        self.seen[category] = (outcome, error_type)

    def on_login_failed(self, error_type: str) -> None:
        pass


def _shown(value: Any) -> str:
    found = number(value)
    if found is None:
        return "?"
    if isinstance(found, float) and not found.is_integer():
        return f"{found:.3f}".rstrip("0")
    return str(int(found))


def _unit(unit: str) -> str:
    return "" if unit in ("", "1") else " " + unit.strip("{}")


def _summary(instrument: Instrument, snapshot: Snapshot) -> str | None:
    """One instrument's reading: its value, or how many series it has; never a label.

    Labels carry addresses and client names, and a raw reading can carry anything the
    router sent: check prints what the metrics would export, and only as numbers.
    """
    try:
        found = list(instrument.observe(snapshot))
    except Exception as error:  # noqa: BLE001 - one instrument's failure is its own
        return f"{instrument.name} unreadable ({type(error).__name__})"
    if not found:
        return None
    if len(found) == 1:
        return f"{instrument.name} {_shown(found[0][0])}{_unit(instrument.unit)}"
    return f"{instrument.name} {len(found)} series"


def _status(
    categories: Sequence[AsusData], outcomes: _Outcomes, collector: Collector
) -> str:
    seen = [outcomes.seen.get(c, (None, None)) for c in categories]
    if any(outcome is ReadOutcome.OK for outcome, _ in seen):
        return "supported"
    if not set(categories) & collector.supported:
        return "unsupported"
    failures = sorted({kind for outcome, kind in seen if kind is not None})
    if failures:
        return f"failed ({', '.join(failures)})"
    # kept but answered empty: a speed test that has never run (COL-8)
    return "supported, empty"


def _report(
    out: TextIO,
    settings: Settings,
    snapshot: Snapshot,
    outcomes: _Outcomes,
    collector: Collector,
) -> None:
    model = snapshot.model or "unknown"
    firmware = firmware_version(snapshot) or "unknown"
    print(f"login: ok (model {model}, firmware {firmware})", file=out)
    enabled = {"router", *settings.categories}
    width = max(map(len, GROUPS))
    for group, categories in GROUPS.items():
        line = f"{group:<{width}}  {_status(categories, outcomes, collector)}"
        if group not in enabled:
            line += " (not in ASUS_OTEL_CATEGORIES)"
        print(line, file=out)
        for instrument in INSTRUMENTS:
            if instrument.group == group:
                summary = _summary(instrument, snapshot)
                if summary is not None:
                    print(f"  {summary}", file=out)


async def check(
    settings: Settings,
    out: TextIO,
    *,
    router_factory: Callable[..., Any] = AsusRouter,
) -> int:
    """Log in, read every group's categories once, print them, log out (RUN-2).

    Every group is read, enabled or not, so a new router can be judged before it is
    configured. Exits 0 when the login succeeded, 1 when it did not. No exporter is
    built.
    """
    every = settings.model_copy(update={"categories": ALL_GROUPS})
    outcomes = _Outcomes()
    collector = Collector(every, router_factory=router_factory, observer=outcomes)
    snapshot: Snapshot | None = None
    failure: str | None = None
    try:
        await collector.start()
        failure = collector.login_error
        snapshot = await collector.poll_once()
    except Exception as error:  # noqa: BLE001 - reported by type (COL-11)
        failure = error_type(error)
    finally:
        await collector.close()
    if failure is not None or snapshot is None:
        print(f"login failed: {failure}", file=out)
        return 1
    _report(out, settings, snapshot, outcomes, collector)
    return 0
