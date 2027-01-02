"""The `asus-otel` command (RUN-1 to RUN-6), and how the app is put together."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Sequence

from asusrouter import AsusRouter
from kubed.core import App, KubedError, Run, command, provide

from kubed.asus_otel import __version__, check, logs  # noqa: F401 - they register
from kubed.asus_otel.collector import Collector, error_type
from kubed.asus_otel.config import Settings
from kubed.asus_otel.events import EventDetector, emit
from kubed.asus_otel.health import Probes
from kubed.asus_otel.metrics import PollInstruments, register_observables
from kubed.asus_otel.shutdown import shut_down
from kubed.asus_otel.telemetry import Telemetry, start_telemetry

log = logging.getLogger(__name__)

# the instrumentation scope of every metric and event
SCOPE = "kubed.asus_otel"


@provide
def router() -> type[AsusRouter]:
    return AsusRouter


@provide
def telemetry(settings: Settings) -> Telemetry:
    return start_telemetry(settings)


@provide
def collector(
    settings: Settings, router: type[AsusRouter], telemetry: Telemetry
) -> Collector:
    """The collector, and what reports each poll: the meters and the events."""
    if settings.client_events and not {"clients", "client"} & settings.categories:
        # CFG-8: they come from the client list, read only for these groups
        log.warning(
            "ASUS_OTEL_CLIENT_EVENTS has no effect: neither the clients nor the client "
            "group is in ASUS_OTEL_CATEGORIES"
        )
    meter = telemetry.meter_provider.get_meter(SCOPE, __version__)
    logger = telemetry.logger_provider.get_logger(SCOPE, __version__)
    collector = Collector(
        settings, router_factory=router, observer=PollInstruments(meter)
    )
    register_observables(meter, lambda: collector.latest, settings.categories)
    detector = EventDetector(settings)
    collector.subscribe(lambda snapshot: emit(logger, detector.observe(snapshot)))
    return collector


@command
async def run(
    settings: Settings,
    collector: Collector,
    probes: Probes,
    telemetry: Telemetry,
    this: Run,
) -> None:
    """Polls the router and exports what it reads. It is what runs without a command."""
    try:
        await probes.start()
        log.info(
            "asus-otel %s: polling every %d s, health on port %d",
            __version__,
            settings.interval,
            settings.health_port,
        )
        await collector.run()
    except asyncio.CancelledError:
        if not this.heard():
            raise
        log.info("stopping %s", this.reason)
    finally:
        # after an error the first signal is still to come, and would cut this off
        this.stop()
        await this.over()
        await shut_down(probes, collector, telemetry)


def cli(argv: Sequence[str] | None = None) -> int:
    """Run ``argv`` (the process's own when None), and give the exit code."""
    words = list(sys.argv[1:] if argv is None else argv)
    if words == ["-h"]:  # which kubed-core doesn't know
        words = ["--help"]
    app = App("asus-otel")
    try:
        return app.run(*words or ["run"])
    except KubedError as error:
        return app.report(error)
    except Exception as error:  # noqa: BLE001 - by type alone: its text can carry a secret
        log.error("stopped by an error: %s", error_type(error))
        return 1
