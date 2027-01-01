"""The `asus-otel` command (RUN-1 to RUN-6): the poll loop as a process, and `check`."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import logging
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from aiohttp import web
from asusrouter import AsusRouter
from kubed.config import ConfigError

from kubed.asus_otel import __version__
from kubed.asus_otel.check import check
from kubed.asus_otel.collector import Collector, error_type
from kubed.asus_otel.config import Settings, load_settings
from kubed.asus_otel.events import EventDetector, emit
from kubed.asus_otel.health import make_app
from kubed.asus_otel.metrics import PollInstruments, register_observables
from kubed.asus_otel.telemetry import Telemetry, start_telemetry

log = logging.getLogger(__name__)

PROG = "asus-otel"
# the instrumentation scope of every metric and event
SCOPE = "kubed.asus_otel"
# RUN-5: their request lines can carry a session token
LIBRARIES = ("asusrouter", "aiohttp", "urllib3")
# the SDK's header parser quotes a header it cannot parse, value and all
HEADER_LOGGER = "opentelemetry.util.re"
HEADER_NAME = re.compile(r"[^=:\s]*")
SIGNALS = (signal.SIGTERM, signal.SIGINT)
# RUN-6: from the signal to the exit, on one monotonic deadline
SHUTDOWN_SECONDS = 10.0
# its slices: the health server, the logout (COL-12), and the interpreter's own exit;
# telemetry gets the rest
HEALTH_STOP_SECONDS = 0.5
DISCONNECT_SECONDS = 2.0
EXIT_SECONDS = 0.5


# RUN-5: logging


class _OneLine(logging.Formatter):
    """One line per record; an exception is named by type, its traceback never printed.

    A traceback's frames and an exception's text can carry what the router sent or a
    session token (COL-11).
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info and record.exc_info[0] is not None:
            message = f"{message} ({record.exc_info[0].__name__})"
        line = f"{self.formatTime(record)} {record.levelname} {record.name}: {message}"
        return " ".join(line.splitlines())


class _HeaderValues(logging.Filter):
    """Keeps the SDK's malformed-header warning, with the header's name only.

    A header in ``OTEL_EXPORTER_OTLP_HEADERS`` is often a credential; the warning names
    the header, and the rest of it becomes ``<redacted>``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else (record.args,)
        record.args = tuple(
            _named(arg) if isinstance(arg, str) else "<redacted>" for arg in args
        )
        return True


def _named(header: str) -> str:
    match = HEADER_NAME.match(header.strip())
    name = match.group() if match else ""
    return f"{name} <redacted>" if name else "<redacted>"


class _Stdout(logging.StreamHandler):  # type: ignore[type-arg]
    """The process's one handler, so a second setup replaces it."""


def configure_logging(level: str) -> None:
    """Log one line per record to stdout at `level`; hold the libraries at WARNING."""
    root = logging.getLogger()
    for handler in [h for h in root.handlers if isinstance(h, _Stdout)]:
        root.removeHandler(handler)
    handler = _Stdout(sys.stdout)
    handler.setFormatter(_OneLine())
    root.addHandler(handler)
    root.setLevel(level)
    held = max(logging.WARNING, logging.getLevelNamesMapping()[level])
    for name in LIBRARIES:
        logging.getLogger(name).setLevel(held)
    headers = logging.getLogger(HEADER_LOGGER)
    if not any(isinstance(f, _HeaderValues) for f in headers.filters):
        headers.addFilter(_HeaderValues())


# RUN-1, RUN-4, RUN-6: run


def _warn_client_events(settings: Settings) -> None:
    """CFG-8: client events come from the client list, read only for these groups."""
    if settings.client_events and not {"clients", "client"} & settings.categories:
        log.warning(
            "ASUS_OTEL_CLIENT_EVENTS has no effect: neither the clients nor the client "
            "group is in ASUS_OTEL_CATEGORIES"
        )


class Watchdog:
    """RUN-6's backstop: exit 0 at the deadline, whatever is still running then.

    ``run`` returns within the deadline, but asyncio.run() then cancels and awaits the
    library's leftover tasks and joins the default executor (unbounded on 3.11), where
    a stalled name lookup can sit. Once armed, a daemon timer flushes the streams and
    ends the process at the deadline; a process that exits first cancels it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None

    def arm(self, deadline: float) -> None:
        """Exit at ``deadline`` (monotonic); the first call wins."""
        with self._lock:
            if self._timer is not None:
                return
            self._timer = threading.Timer(
                max(0.0, deadline - time.monotonic()), self._expire
            )
            self._timer.daemon = True
            self._timer.start()
        atexit.register(self.cancel)

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()

    @staticmethod
    def _expire() -> None:
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        with contextlib.suppress(OSError):
            os.write(1, f"{PROG}: exiting at the shutdown deadline\n".encode())
        os._exit(0)


async def _stopped_at(stop: asyncio.Event, watchdog: Watchdog | None) -> float:
    await stop.wait()
    began = time.monotonic()
    if watchdog is not None:
        watchdog.arm(began + SHUTDOWN_SECONDS)
    return began


async def _serve_health(collector: Collector, settings: Settings) -> web.AppRunner:
    app = make_app(collector, settings.interval, time.monotonic)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=HEALTH_STOP_SECONDS)
    await runner.setup()
    try:
        # every address: the kubelet probes the pod's own
        await web.TCPSite(runner, "0.0.0.0", settings.health_port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner


def _install(
    loop: asyncio.AbstractEventLoop, stop: asyncio.Event
) -> list[signal.Signals]:
    def stopping(sig: signal.Signals) -> None:
        if not stop.is_set():
            log.info("stopping on %s", sig.name)
        stop.set()

    installed: list[signal.Signals] = []
    for sig in SIGNALS:
        # not on the main thread, or not on this platform: the caller's stop only
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stopping, sig)
            installed.append(sig)
    return installed


async def _shutdown(
    collector: Collector,
    runner: web.AppRunner | None,
    telemetry: Telemetry,
    deadline: float,
) -> None:
    """RUN-6: stop serving, log out, then flush, all before `deadline`."""

    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    if runner is not None:
        try:
            await asyncio.wait_for(runner.cleanup(), min(HEALTH_STOP_SECONDS, left()))
        except TimeoutError:
            log.warning("the health server did not stop in time")
    try:
        await asyncio.wait_for(collector.close(), min(DISCONNECT_SECONDS, left()))
    except TimeoutError:
        # the router drops the session at its own timeout
        log.warning("logout did not finish in time")
    telemetry.shutdown(max(0.0, left() - EXIT_SECONDS))


async def run(
    settings: Settings,
    *,
    router_factory: Callable[..., Any] = AsusRouter,
    telemetry: Telemetry | None = None,
    stop: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    watchdog: Watchdog | None = None,
) -> int:
    """Poll, export and serve health until SIGTERM, SIGINT or `stop`; then exit 0.

    `telemetry` defaults to the OTLP exporters (CFG-9); `sleep` is the collector's wait
    between polls; `watchdog`, armed when `stop` is set, ends the process at RUN-6's
    deadline if what follows `run` outlasts it.
    """
    _warn_client_events(settings)
    if stop is None:
        stop = asyncio.Event()
    if telemetry is None:
        telemetry = start_telemetry(settings)
    meter = telemetry.meter_provider.get_meter(SCOPE, __version__)
    logger = telemetry.logger_provider.get_logger(SCOPE, __version__)
    collector = Collector(
        settings,
        router_factory=router_factory,
        observer=PollInstruments(meter),
        sleep=sleep,
    )
    register_observables(meter, lambda: collector.latest, settings.categories)
    detector = EventDetector(settings)
    collector.subscribe(lambda snapshot: emit(logger, detector.observe(snapshot)))

    loop = asyncio.get_running_loop()
    stopped = asyncio.ensure_future(_stopped_at(stop, watchdog))
    installed = _install(loop, stop)
    runner: web.AppRunner | None = None
    code = 0
    try:
        runner = await _serve_health(collector, settings)
        log.info(
            "%s %s: polling every %d s, health on port %d",
            PROG,
            __version__,
            settings.interval,
            settings.health_port,
        )
        await collector.run(stop)
    except Exception as error:  # noqa: BLE001 - logged by type; shutdown still runs
        log.error("stopped by an error: %s", error_type(error))
        code = 1
    finally:
        began = stopped.result() if stopped.done() else time.monotonic()
        stopped.cancel()
        if watchdog is not None:
            watchdog.arm(began + SHUTDOWN_SECONDS)
        await _shutdown(collector, runner, telemetry, began + SHUTDOWN_SECONDS)
        for sig in installed:
            loop.remove_signal_handler(sig)
        log.info("stopped in %.1f s", time.monotonic() - began)
    return code


# the command


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Report an ASUS router's state as OpenTelemetry.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    commands = parser.add_subparsers(dest="command", metavar="{run,check}")
    commands.add_parser("run", help="poll the router and export, the default")
    commands.add_parser(
        "check", help="log in, read every group once and print what the router has"
    )
    return parser


def cli(argv: Sequence[str] | None = None) -> int:
    """Run the command with ``argv`` (the process's own when None).

    Returns the exit code, which the console script hands to ``sys.exit``: 2 for a
    usage error or a setting that is missing or invalid.
    """
    try:
        args = _parser().parse_args(argv)
    except SystemExit as stop:
        # argparse exits after --version and --help (0) and on a usage error (2).
        return stop.code if isinstance(stop.code, int) else 1
    try:
        settings = load_settings()
    except ConfigError as error:
        # names the variables, never their values (CFG-1)
        print(f"{PROG}: {error}", file=sys.stderr)
        return 2
    configure_logging(settings.log_level)
    if args.command == "check":
        return asyncio.run(check(settings, sys.stdout))
    return asyncio.run(run(settings, watchdog=Watchdog()))
