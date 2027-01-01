"""The CLI and the process (RUN-1 to RUN-6), through the real entry points."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

import aiohttp
import pytest
from asusrouter import AsusData
from asusrouter.error import AsusRouterAccessError, AsusRouterConnectionError
from asusrouter.modules.endpoint.error import AccessError
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from kubed.asus_otel import __version__, main
from kubed.asus_otel import telemetry as telemetry_module
from kubed.asus_otel.check import check
from kubed.asus_otel.config import Settings, load_settings
from kubed.asus_otel.groups import GROUPS
from kubed.asus_otel.main import cli, run
from kubed.asus_otel.telemetry import Telemetry, start_telemetry
from tests.conftest import ROUTER_ENV, Recording, RecordingProcessor, points
from tests.fake_router import FakeAsusRouter, Step, fixtures

PASSWORD = ROUTER_ENV["ASUS_OTEL_PASSWORD"]
TOKEN = "0123456789abcdef0123456789abcdef"
LIBRARIES = ("asusrouter", "aiohttp", "urllib3")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def settings(**env: str) -> Settings:
    extra = {f"ASUS_OTEL_{k}": v for k, v in env.items()}
    return load_settings(
        {**ROUTER_ENV, "ASUS_OTEL_HEALTH_PORT": str(free_port()), **extra}
    )


class Watched(FakeAsusRouter):
    """The fake, telling a test when a category's read has begun."""

    reading: asyncio.Event

    async def async_get_data(self, datatype: AsusData, force: bool = False) -> Any:
        self.reading.set()
        return await super().async_get_data(datatype, force)


class Routers:
    """A router factory over the fake, keeping every fake it made."""

    def __init__(self, script: list[Step] | None = None, **readings: Any) -> None:
        self.script = script or []
        self.readings = readings
        self.made: list[FakeAsusRouter] = []
        self.reading = asyncio.Event()

    def __call__(self, **kwargs: Any) -> FakeAsusRouter:
        fake = Watched(
            {**fixtures(), **self.readings}, script=list(self.script), **kwargs
        )
        fake.reading = self.reading
        self.made.append(fake)
        return fake

    @property
    def fake(self) -> FakeAsusRouter:
        (fake,) = self.made
        return fake

    def count(self, method: str) -> int:
        return sum(1 for call in self.fake.calls if call[0] == method)


class EventWatch(InMemoryLogRecordExporter):
    """An in-memory exporter that wakes a test when a named event is exported."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name
        self.seen = asyncio.Event()

    def export(self, batch: Any) -> Any:
        result = super().export(batch)
        if any(data.log_record.event_name == self.name for data in batch):
            self.seen.set()
        return result


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """cli() configures the root logger; every test gets it back as it was."""
    loggers = [logging.getLogger(), *map(logging.getLogger, LIBRARIES)]
    saved = [(lg, lg.level, list(lg.handlers)) for lg in loggers]
    yield
    for lg, level, handlers in saved:
        lg.setLevel(level)
        lg.handlers[:] = handlers


@pytest.fixture
def router_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("ASUS_OTEL_"):
            monkeypatch.delenv(name)
    for name, value in ROUTER_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[Settings]:
    """Stands in for `run`, so cli() is tested up to its dispatch."""
    calls: list[Settings] = []

    async def fake_run(s: Settings, **_: Any) -> int:
        calls.append(s)
        return 0

    monkeypatch.setattr(main, "run", fake_run)
    return calls


# RUN-1, RUN-3, CFG-1


def test_version_flag_prints_the_version(capsys):
    """RUN-3: `asus-otel --version` prints the version and exits 0."""
    assert cli(["--version"]) == 0
    assert capsys.readouterr().out == f"asus-otel {__version__}\n"


@pytest.mark.usefixtures("router_env")
def test_bare_command_runs(ran: list[Settings]):
    """RUN-1: a bare `asus-otel` is `asus-otel run`."""
    assert cli([]) == 0
    assert cli(["run"]) == 0
    assert [s.host for s in ran] == ["router.example.com"] * 2


@pytest.mark.usefixtures("router_env")
def test_config_error_exits_2_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, capsys, ran: list[Settings]
):
    monkeypatch.setenv("ASUS_OTEL_INTERVAL", "seven")
    assert cli([]) == 2
    err = capsys.readouterr().err
    assert "ASUS_OTEL_INTERVAL" in err
    assert "seven" not in err
    assert ran == []


# RUN-5


@pytest.mark.usefixtures("router_env", "ran")
def test_library_loggers_are_held_at_warning(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ASUS_OTEL_LOG_LEVEL", "DEBUG")
    assert cli([]) == 0
    assert logging.getLogger().level == logging.DEBUG
    for name in LIBRARIES:
        assert logging.getLogger(name).level == logging.WARNING, name
        assert not logging.getLogger(f"{name}.client").isEnabledFor(logging.INFO)


@pytest.mark.usefixtures("router_env", "ran")
def test_log_lines_are_one_line_without_tracebacks(capsys):
    assert cli([]) == 0
    capsys.readouterr()
    try:
        raise ValueError(PASSWORD)
    except ValueError:
        logging.getLogger("kubed.asus_otel.test").exception("first\nsecond")
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert "first second" in out
    assert "ValueError" in out
    assert PASSWORD not in out


@pytest.mark.usefixtures("router_env")
def test_a_malformed_otlp_header_is_logged_without_its_value(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    """The SDK names a header it cannot parse; the line keeps the name, not the value."""
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_HEADERS", "Authorization: Bearer FAKE-TOKEN-123"
    )

    async def builds_an_exporter(_settings: Settings, **_: Any) -> int:
        telemetry_module.OTLPLogExporter().shutdown()
        return 0

    monkeypatch.setattr(main, "run", builds_an_exporter)
    assert cli([]) == 0
    out = capsys.readouterr().out
    assert "Header format invalid" in out
    assert "Authorization" in out
    assert "<redacted>" in out
    assert "FAKE-TOKEN-123" not in out
    assert "Bearer" not in out


# RUN-2


async def test_check_prints_each_group_and_exports_nothing(
    monkeypatch: pytest.MonkeyPatch,
):
    def no_export(*_: Any, **__: Any) -> None:
        raise AssertionError("RUN-2: check builds no exporter")

    for name in ("OTLPMetricExporter", "OTLPLogExporter", "start_telemetry"):
        monkeypatch.setattr(telemetry_module, name, no_export)
    monkeypatch.setattr(main, "start_telemetry", no_export, raising=False)
    # a router with no temperature sensors answers that category empty
    routers = Routers(**{AsusData.TEMPERATURE: {}})
    out = io.StringIO()
    assert await check(settings(), out, router_factory=routers) == 0
    text = out.getvalue()
    for group in GROUPS:
        assert re.search(rf"^{group}\s+(supported|unsupported)\b", text, re.M), group
    assert re.search(r"^temperature\s+unsupported\b", text, re.M)
    assert re.search(r"^router\s+supported\b", text, re.M)
    assert re.search(r"asus\.router\.up 1$", text, re.M)  # a unitless gauge: no suffix
    assert not re.search(r"[ \t]$", text, re.M)
    # every category is read once, the client group's too, and the session ends
    assert routers.count("async_get_data") == len(
        {c for categories in GROUPS.values() for c in categories}
    )
    assert routers.fake.calls[-1] == ("async_disconnect",)


async def test_check_names_a_failed_group_and_an_empty_speed_test():
    """A read that fails is no verdict on support; a speed test never run is empty."""
    routers = Routers(
        [Step("async_get_data", category=AsusData.WAN, outcome="error")],
        **{AsusData.SPEEDTEST_RESULT: {}},
    )
    out = io.StringIO()
    assert await check(settings(), out, router_factory=routers) == 0
    text = out.getvalue()
    assert re.search(r"^wan\s+failed \(AsusRouterConnectionError\)$", text, re.M)
    assert re.search(r"^speedtest\s+supported, empty$", text, re.M)


async def test_check_exits_1_on_a_refused_login():
    refused = AsusRouterAccessError("Access error", AccessError.CREDENTIALS, {})
    routers = Routers([Step("async_connect", outcome="error", error=refused)])
    out = io.StringIO()
    assert await check(settings(), out, router_factory=routers) == 1
    assert "login failed: AsusRouterAccessError" in out.getvalue()
    assert routers.count("async_get_data") == 0


async def test_check_output_is_redacted():
    """RUN-2 / COL-11: no password, no token, no raw library object."""
    wan = dict(fixtures()[AsusData.WAN])
    wan["token"] = TOKEN
    routers = Routers(**{AsusData.WAN: wan})
    out = io.StringIO()
    assert await check(settings(), out, router_factory=routers) == 0
    text = out.getvalue()
    assert PASSWORD not in text
    assert TOKEN not in text
    assert "AsusData" not in text
    assert "{" not in text


# RUN-1, RUN-4, RUN-6, CFG-8: the whole process, over the fake and in-memory telemetry


def in_memory(
    s: Settings, order: list[str], exporter: InMemoryLogRecordExporter
) -> tuple[Telemetry, InMemoryMetricReader]:
    reader = Recording(order)
    return start_telemetry(
        s, metric_reader=reader, log_processor=RecordingProcessor(order, exporter)
    ), reader


async def test_run_exports_metrics_and_events_through_its_providers():
    """One good poll, then one that reads nothing: a gauge, a counter and an event."""
    s = settings()
    order: list[str] = []
    exporter = EventWatch("asus.router.unreachable")
    telemetry, reader = in_memory(s, order, exporter)
    routers = Routers()
    stop = asyncio.Event()

    async def next_poll_fails(_seconds: float) -> None:
        routers.fake.script.extend([Step("async_get_data", outcome="error")] * 50)
        await asyncio.sleep(0)

    task = asyncio.create_task(
        run(
            s,
            router_factory=routers,
            telemetry=telemetry,
            stop=stop,
            sleep=next_poll_fails,
        )
    )
    await asyncio.wait_for(exporter.seen.wait(), 5)
    async with (
        aiohttp.ClientSession() as session,
        session.get(f"http://127.0.0.1:{s.health_port}/health") as response,
    ):
        assert response.status == 200
    assert points(reader, "asus.router.up") == [({}, 0)]
    assert points(reader, "asus.poll.errors")
    stop.set()
    assert await asyncio.wait_for(task, 10) == 0
    assert order == ["log flush", "log shutdown", "meter shutdown"]


async def status(s: Settings, path: str) -> int:
    async with (
        aiohttp.ClientSession() as session,
        session.get(f"http://127.0.0.1:{s.health_port}{path}") as response,
    ):
        return response.status


async def test_a_router_down_at_start_is_live_but_not_ready_until_it_answers():
    """Review Focus 1: the process starts, serves liveness and reports the router down
    while it cannot log in, then logs in at the next poll and becomes ready."""
    s = settings()
    telemetry, reader = in_memory(s, [], InMemoryLogRecordExporter())
    down = Step("async_connect", outcome="error", error=AsusRouterConnectionError())
    routers = Routers([down])
    stop = asyncio.Event()
    polled: asyncio.Queue[None] = asyncio.Queue()
    go = asyncio.Event()

    async def between_polls(_seconds: float) -> None:
        polled.put_nowait(None)
        await go.wait()
        go.clear()

    task = asyncio.create_task(
        run(
            s,
            router_factory=routers,
            telemetry=telemetry,
            stop=stop,
            sleep=between_polls,
        )
    )
    await asyncio.wait_for(polled.get(), 5)  # the first poll: no login
    assert await status(s, "/health") == 200
    assert await status(s, "/ready") == 503
    assert points(reader, "asus.router.up") == [({}, 0)]

    go.set()
    await asyncio.wait_for(polled.get(), 5)  # the next poll logs in and reads
    assert await status(s, "/ready") == 200
    assert points(reader, "asus.router.up") == [({}, 1)]
    assert routers.count("async_connect") == 2
    stop.set()
    assert await asyncio.wait_for(task, 10) == 0


async def test_sigterm_disconnects_flushes_and_exits_zero_within_ten_seconds():
    """RUN-6: the read in progress is abandoned, not waited for (TIMEOUT is 10 s)."""
    s = settings()
    order: list[str] = []
    telemetry, _ = in_memory(s, order, InMemoryLogRecordExporter())
    routers = Routers([Step("async_get_data", delay=60)])
    task = asyncio.create_task(run(s, router_factory=routers, telemetry=telemetry))
    await asyncio.wait_for(routers.reading.wait(), 5)
    started = time.monotonic()
    # the signal goes to the main thread, where run() installed its handlers
    assert threading.current_thread() is threading.main_thread()
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(task, 15) == 0
    assert time.monotonic() - started < 10
    assert routers.count("async_disconnect") == 1
    assert order == ["log flush", "log shutdown", "meter shutdown"]


async def test_a_logout_that_hangs_is_given_up_within_the_budget():
    """COL-12 gets a bounded slice of RUN-6's ten seconds, and telemetry still flushes."""
    s = settings()
    order: list[str] = []
    telemetry, _ = in_memory(s, order, InMemoryLogRecordExporter())
    routers = Routers([Step("async_disconnect", delay=60)])
    stop = asyncio.Event()
    task = asyncio.create_task(
        run(s, router_factory=routers, telemetry=telemetry, stop=stop)
    )
    await asyncio.wait_for(routers.reading.wait(), 5)
    started = time.monotonic()
    stop.set()
    assert await asyncio.wait_for(task, 15) == 0
    assert time.monotonic() - started < main.DISCONNECT_SECONDS + 1
    assert routers.count("async_disconnect") == 1
    assert order == ["log flush", "log shutdown", "meter shutdown"]


async def test_client_events_without_a_client_group_warn_once(
    caplog: pytest.LogCaptureFixture,
):
    """CFG-8: the setting does nothing without the client list; say so at start."""
    s = settings(CLIENT_EVENTS="true", CATEGORIES="system,wan")
    telemetry, _ = in_memory(s, [], InMemoryLogRecordExporter())
    stop = asyncio.Event()
    stop.set()
    with caplog.at_level(logging.WARNING):
        code = await run(s, router_factory=Routers(), telemetry=telemetry, stop=stop)
    assert code == 0
    warnings = [r for r in caplog.records if "ASUS_OTEL_CLIENT_EVENTS" in r.message]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING


# the child: the real cli(), whose asyncio.run() teardown waits on a job that never ends
HANGING_TEARDOWN = """
import asyncio, os, signal, sys, threading, time
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from kubed.asus_otel import main
from kubed.asus_otel.telemetry import start_telemetry
from tests.fake_router import FakeAsusRouter, fixtures

main.SHUTDOWN_SECONDS = float(sys.argv[1])
real_run = main.run

def signalled():
    os.write(1, f"sigterm {time.monotonic()}\\n".encode())
    os.kill(os.getpid(), signal.SIGTERM)

async def run(settings, **kwargs):
    telemetry = start_telemetry(
        settings,
        metric_reader=InMemoryMetricReader(),
        log_processor=SimpleLogRecordProcessor(InMemoryLogRecordExporter()),
    )
    loop = asyncio.get_running_loop()
    # shutdown_default_executor() waits for this, with no timeout on 3.11
    loop.run_in_executor(None, threading.Event().wait)
    loop.call_later(0.2, signalled)
    return await real_run(
        settings, router_factory=lambda **k: FakeAsusRouter(fixtures(), **k), **kwargs
    )

main.run = run
sys.exit(main.cli([]))
"""


def test_the_process_exits_0_at_the_deadline_when_teardown_hangs():
    """RUN-6: asyncio.run()'s own teardown is held to the deadline too."""
    budget = 3.0
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("ASUS_OTEL_")},
        **ROUTER_ENV,
        "ASUS_OTEL_HEALTH_PORT": str(free_port()),
    }
    child = subprocess.run(
        [sys.executable, "-c", HANGING_TEARDOWN, str(budget)],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    ended = time.monotonic()
    assert child.returncode == 0, child.stdout + child.stderr
    (signalled,) = re.findall(r"^sigterm ([0-9.]+)$", child.stdout, re.M)
    assert ended - float(signalled) < budget + 1
    assert "stopped in" in child.stdout
    assert "shutdown deadline" in child.stdout
