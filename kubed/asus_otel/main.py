"""The `asus-otel` command (RUN-1 to RUN-6), and how the app is put together."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Sequence
from typing import Annotated

from aiohttp import web
from asusrouter import AsusRouter
from kubed.core import (
    App,
    KubedError,
    Label,
    Worker,
    Workers,
    command,
    provide,
)

from kubed.asus_otel import __version__, check, logs  # noqa: F401 - what they register
from kubed.asus_otel.collector import Collector, error_type
from kubed.asus_otel.config import SETTINGS
from kubed.asus_otel.events import EventDetector, emit
from kubed.asus_otel.health import make_app
from kubed.asus_otel.metrics import PollInstruments, register_observables
from kubed.asus_otel.shutdown import Deadline
from kubed.asus_otel.telemetry import Telemetry, start_telemetry

log = logging.getLogger(__name__)

# the instrumentation scope of every metric and event
SCOPE = "kubed.asus_otel"
# RUN-6: what each step of a shutdown gets of its ten seconds, and what stays for the
# interpreter's own exit; telemetry gets the rest
HEALTH_STOP_SECONDS = 0.5
DISCONNECT_SECONDS = 2.0
EXIT_SECONDS = 0.5


@provide
def router() -> type[AsusRouter]:
    return AsusRouter


@provide
def telemetry(settings: SETTINGS) -> Telemetry:
    return start_telemetry(settings)


@provide
def collector(
    settings: SETTINGS, router: type[AsusRouter], telemetry: Telemetry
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


@provide(symbol=Annotated[Worker, Label("poll")])
class Poll(Worker):
    """The poll loop. Told to stop, it abandons the poll in progress (RUN-6), and an
    error that nobody foresaw ends it, and the app. `@worker(every=...)` does neither.
    """

    def __init__(self, collector: Collector) -> None:
        self.collector = collector

    async def work(self) -> None:
        await self.collector.run()


@command
async def run(
    settings: SETTINGS,
    workers: Workers,
    collector: Collector,
    telemetry: Telemetry,
    deadline: Deadline,
) -> None:
    """Polls the router and exports what it reads. It is what runs without a command."""
    app = make_app(collector, settings.interval, time.monotonic)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=HEALTH_STOP_SECONDS)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", settings.health_port).start()
        await workers.run()
    finally:
        deadline.begin()
        await runner.cleanup()
        try:
            async with asyncio.timeout(DISCONNECT_SECONDS):
                await collector.close()
        except TimeoutError:
            # the router drops the session at its own timeout
            log.warning("logout did not finish in time")
        telemetry.shutdown(deadline.left() - EXIT_SECONDS)
        log.info("stopped in %.1f s", deadline.spent())


def cli(argv: Sequence[str] | None = None) -> int:
    """Run ``argv`` (the process's own when None), and give the exit code."""
    words = sys.argv[1:] if argv is None else argv
    app = App("asus-otel")
    try:
        return app.run(*words or ["run"])
    except KubedError as error:
        return app.report(error)
    except Exception as error:  # noqa: BLE001 - by type alone: its text can carry a secret
        log.error("stopped by an error: %s", error_type(error))
        return 1
