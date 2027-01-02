"""The end of `run` (RUN-6): ten seconds to the exit, whatever still runs then."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

from kubed.core import after

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.health import Probes
from kubed.asus_otel.telemetry import Telemetry

log = logging.getLogger(__name__)

SHUTDOWN_SECONDS = 10.0
# of these: the logout (COL-12), and the interpreter's own exit; telemetry gets the rest
DISCONNECT_SECONDS = 2.0
EXIT_SECONDS = 0.5


@after("run")
async def shut_down(probes: Probes, collector: Collector, telemetry: Telemetry) -> None:
    """Stops answering, logs out, then flushes, whatever `run` ended by."""
    began = time.monotonic()
    _exit_at_the_deadline()
    await probes.stop()
    try:
        async with asyncio.timeout(DISCONNECT_SECONDS):
            await collector.close()
    except TimeoutError:
        # the router drops the session at its own timeout
        log.warning("logout did not finish in time")
    spent = time.monotonic() - began
    telemetry.shutdown(SHUTDOWN_SECONDS - EXIT_SECONDS - spent)
    log.info("stopped in %.1f s", time.monotonic() - began)


def _exit_at_the_deadline() -> None:
    """Python waits for the executor's threads before it ends, and a name lookup can
    hang in one. A process that is done earlier takes this timer with it."""
    timer = threading.Timer(SHUTDOWN_SECONDS, _exit)
    timer.daemon = True
    timer.start()


def _exit() -> None:
    log.warning("exiting at the shutdown deadline")
    os._exit(0)
