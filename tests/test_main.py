"""The CLI and the process (RUN-1 to RUN-6), through the real entry point."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any

import pytest
from asusrouter import AsusData, AsusRouter
from asusrouter.error import AsusRouterAccessError, AsusRouterConnectionError
from asusrouter.modules.endpoint.error import AccessError
from kubed.core import App, Label, Property
from kubed.core.serving.left import LeftRunning
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from kubed.asus_otel import __version__, main
from kubed.asus_otel import telemetry as telemetry_module
from kubed.asus_otel.collector import Collector
from kubed.asus_otel.groups import GROUPS
from kubed.asus_otel.main import cli
from kubed.asus_otel.shutdown import Deadline
from kubed.asus_otel.telemetry import Telemetry, start_telemetry
from tests.conftest import (
    ROUTER_ENV,
    Recording,
    RecordingProcessor,
    load_settings,
    points,
)
from tests.fake_router import FakeAsusRouter, Step, fixtures

PASSWORD = ROUTER_ENV["ASUS_OTEL_PASSWORD"]
TOKEN = "0123456789abcdef0123456789abcdef"
LIBRARIES = ("asusrouter", "aiohttp", "urllib3")
SIGNALS = (signal.SIGTERM, signal.SIGINT)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def eventually(true: Callable[[], Any], seconds: float = 5) -> None:
    until = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < until, "it never came true"
        time.sleep(0.01)


class Watched(FakeAsusRouter):
    """The fake, telling a test when a category's read has begun."""

    reading: threading.Event

    async def async_get_data(self, datatype: AsusData, force: bool = False) -> Any:
        self.reading.set()
        return await super().async_get_data(datatype, force)


class Routers:
    """A router factory over the fake, keeping every fake it made."""

    def __init__(self, script: list[Step] | None = None, **readings: Any) -> None:
        self.script = script or []
        self.readings = readings
        self.made: list[FakeAsusRouter] = []
        self.reading = threading.Event()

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


class Process:
    """`asus-otel` in this process: the app that cli() runs next, with the fake router
    and in-memory telemetry in the place of the real ones."""

    def __init__(self, port: int) -> None:
        self.app = App("asus-otel", file="kubed.asus_otel.main")
        self.port = port
        self.routers = Routers()
        self.events = InMemoryLogRecordExporter()
        self.order: list[str] = []
        self.reader: InMemoryMetricReader = Recording(self.order)
        self.deadline = Deadline()
        self.stopping_took = 0.0

    def run(self, *argv: str, until: Callable[[], Any] | None = None) -> int:
        """cli() with a SIGTERM once `until` has returned, which runs in a thread."""
        give = self.app.container.provide
        give(type[AsusRouter], self.routers)
        give(Deadline, self.deadline)
        give(
            Telemetry,
            start_telemetry(
                load_settings(ROUTER_ENV),
                metric_reader=self.reader,
                log_processor=RecordingProcessor(self.order, self.events),
            ),
        )
        signalled = 0.0

        def then_stop() -> None:
            nonlocal signalled
            try:
                (until or (lambda: self.routers.reading.wait(5)))()
            finally:
                signalled = time.monotonic()
                os.kill(os.getpid(), signal.SIGTERM)

        try:
            with ThreadPoolExecutor(1) as pool:
                told = pool.submit(then_stop)
                code = cli(argv)
                self.stopping_took = time.monotonic() - signalled
                told.result()
        finally:
            self.deadline.cancel()
        return code

    def poll_every(self, seconds: float) -> None:
        """A shorter interval than the settings allow."""
        quick = load_settings(
            {**ROUTER_ENV, "ASUS_OTEL_HEALTH_PORT": str(self.port)}
        ).model_copy(update={"interval": seconds})
        self.app.container.provide(Annotated[Property, Label("asus_otel")], quick)

    def up(self) -> list[Any]:
        return points(self.reader, "asus.router.up")

    def get(self, path: str) -> tuple[int, Any]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as answer:
                return answer.status, json.load(answer)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)


@pytest.fixture(autouse=True)
def restored() -> Iterator[None]:
    """cli() sets up the log, and keeps the signals once one came."""
    loggers = [logging.getLogger(), *map(logging.getLogger, LIBRARIES)]
    saved = [(lg, lg.level, list(lg.handlers)) for lg in loggers]
    handlers = {each: signal.getsignal(each) for each in SIGNALS}
    # one that comes when nothing runs any more would end the tests
    signal.signal(signal.SIGTERM, lambda *_: None)
    yield
    for each, handler in handlers.items():
        signal.signal(each, handler)
    for lg, level, before in saved:
        lg.setLevel(level)
        lg.handlers[:] = before


@pytest.fixture
def router_env(monkeypatch: pytest.MonkeyPatch) -> int:
    """The environment of a process that starts; gives its health port."""
    for name in list(os.environ):
        if name.startswith("ASUS_OTEL_"):
            monkeypatch.delenv(name)
    port = free_port()
    for name, value in ROUTER_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ASUS_OTEL_HEALTH_PORT", str(port))
    return port


@pytest.fixture
def process(monkeypatch: pytest.MonkeyPatch, router_env: int) -> Process:
    made = Process(router_env)
    monkeypatch.setattr(main, "App", lambda _name: made.app)
    return made


# RUN-1, RUN-3, CFG-1


def test_version_flag_prints_the_version(capsys):
    """RUN-3: `asus-otel --version` prints the version and exits 0."""
    assert cli(["--version"]) == 0
    assert capsys.readouterr().out == f"asus-otel {__version__}\n"


@pytest.mark.parametrize("argv", [[], ["run"]])
def test_bare_command_runs(process: Process, argv: list[str]):
    """RUN-1: a bare `asus-otel` is `asus-otel run`."""
    assert process.run(*argv) == 0
    assert process.routers.count("async_get_data") > 0


def test_config_error_exits_2_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, capsys, process: Process
):
    monkeypatch.setenv("ASUS_OTEL_INTERVAL", "seven")
    assert process.run(until=lambda: time.sleep(0)) == 2
    err = capsys.readouterr().err
    assert "ASUS_OTEL_INTERVAL" in err
    assert "seven" not in err
    assert process.routers.made == []


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_names_the_commands(capsys, flag: str):
    assert cli([flag]) == 0
    assert re.search(r"^  check .*^  run ", capsys.readouterr().out, re.M | re.S)


def test_a_word_that_is_no_command_exits_2(capsys):
    assert cli(["walk"]) == 2
    assert "walk" in capsys.readouterr().err


# RUN-5: `schema` reads nothing, and the log is set up for it as for any command


@pytest.mark.usefixtures("router_env")
def test_library_loggers_are_held_at_warning(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ASUS_OTEL_LOG_LEVEL", "DEBUG")
    assert cli(["schema"]) == 0
    assert logging.getLogger().level == logging.DEBUG
    for name in LIBRARIES:
        assert logging.getLogger(name).level == logging.WARNING, name
        assert not logging.getLogger(f"{name}.client").isEnabledFor(logging.INFO)


@pytest.mark.usefixtures("router_env")
def test_log_lines_are_one_line_without_tracebacks(capsys):
    assert cli(["schema"]) == 0
    capsys.readouterr()
    try:
        raise ValueError(PASSWORD)
    except ValueError:
        logging.getLogger("kubed.asus_otel.test").exception("first\nsecond")
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert "first second" in err
    assert "ValueError" in err
    assert PASSWORD not in err


@pytest.mark.usefixtures("router_env")
def test_an_error_of_the_framework_says_what_it_means(capsys):
    """It is how a worker that nobody stopped is named, and holds nothing of a router."""
    assert cli(["schema"]) == 0
    left = LeftRunning("the worker poll still runs")
    logging.getLogger("kubed.core").critical("left", exc_info=left)
    assert "left (the worker poll still runs)\n" in capsys.readouterr().err


@pytest.mark.usefixtures("router_env")
def test_a_malformed_otlp_header_is_logged_without_its_value(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    """The SDK names a header it cannot parse; the line keeps the name, not the value."""
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_HEADERS", "Authorization: Bearer FAKE-TOKEN-123"
    )
    assert cli(["schema"]) == 0
    capsys.readouterr()
    telemetry_module.OTLPLogExporter().shutdown()
    err = capsys.readouterr().err
    assert "Header format invalid" in err
    assert "Authorization" in err
    assert "<redacted>" in err
    assert "FAKE-TOKEN-123" not in err
    assert "Bearer" not in err


# RUN-2


def check(process: Process, capsys) -> tuple[int, str]:
    process.app.container.provide(type[AsusRouter], process.routers)
    code = cli(["check"])
    return code, capsys.readouterr().out


def test_check_prints_each_group_and_exports_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys, process: Process
):
    def no_export(*_: Any, **__: Any) -> None:
        raise AssertionError("RUN-2: check builds no exporter")

    for name in ("OTLPMetricExporter", "OTLPLogExporter", "start_telemetry"):
        monkeypatch.setattr(telemetry_module, name, no_export)
    monkeypatch.setattr(main, "start_telemetry", no_export)
    # a router with no temperature sensors answers that category empty
    process.routers = routers = Routers(**{AsusData.TEMPERATURE: {}})
    code, text = check(process, capsys)
    assert code == 0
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


def test_check_names_a_failed_group_and_an_empty_speed_test(capsys, process: Process):
    """A read that fails is no verdict on support; a speed test never run is empty."""
    process.routers = Routers(
        [Step("async_get_data", category=AsusData.WAN, outcome="error")],
        **{AsusData.SPEEDTEST_RESULT: {}},
    )
    code, text = check(process, capsys)
    assert code == 0
    assert re.search(r"^wan\s+failed \(AsusRouterConnectionError\)$", text, re.M)
    assert re.search(r"^speedtest\s+supported, empty$", text, re.M)


def test_check_exits_1_on_a_refused_login(capsys, process: Process):
    refused = AsusRouterAccessError("Access error", AccessError.CREDENTIALS, {})
    process.routers = Routers([Step("async_connect", outcome="error", error=refused)])
    code, text = check(process, capsys)
    assert code == 1
    assert "login failed: AsusRouterAccessError" in text
    assert process.routers.count("async_get_data") == 0


def test_check_output_is_redacted(capsys, process: Process):
    """RUN-2 / COL-11: no password, no token, no raw library object."""
    wan = dict(fixtures()[AsusData.WAN])
    wan["token"] = TOKEN
    process.routers = Routers(**{AsusData.WAN: wan})
    code, text = check(process, capsys)
    assert code == 0
    assert PASSWORD not in text
    assert TOKEN not in text
    assert "AsusData" not in text
    assert "{" not in text


# RUN-1, RUN-4, RUN-6, CFG-8: the whole process, over the fake and in-memory telemetry


def test_run_exports_metrics_and_events_through_its_providers(process: Process):
    """Good polls, then some that read nothing: a gauge, a counter and an event."""
    process.poll_every(0.05)

    def names() -> set[str | None]:
        return {e.log_record.event_name for e in process.events.get_finished_logs()}

    def the_router_stops_answering() -> None:
        eventually(lambda: process.up() == [({}, 1)])
        fails = Step("async_get_data", outcome="error")
        process.routers.fake.script.extend([fails] * 10_000)
        eventually(lambda: "asus.router.unreachable" in names())
        assert process.get("/health")[0] == 200
        assert process.up() == [({}, 0)]
        assert points(process.reader, "asus.poll.errors")

    assert process.run(until=the_router_stops_answering) == 0
    assert process.order == ["log flush", "log shutdown", "meter shutdown"]


def test_a_router_down_at_start_is_live_but_not_ready_until_it_answers(
    process: Process,
):
    """Review Focus 1: the process starts, serves liveness and reports the router down
    while it cannot log in, then logs in at a later poll and becomes ready."""
    process.poll_every(0.05)
    down = Step("async_connect", outcome="error", error=AsusRouterConnectionError())
    process.routers = Routers([down] * 10_000)

    def it_comes_back() -> None:
        eventually(lambda: process.up() == [({}, 0)])
        assert process.get("/health")[0] == 200
        assert process.get("/ready") == (503, {"last_success": None})
        process.routers.fake.script.clear()
        eventually(lambda: process.up() == [({}, 1)])
        status, body = process.get("/ready")
        assert status == 200
        assert body["last_success"]

    assert process.run(until=it_comes_back) == 0
    assert process.routers.count("async_connect") >= 2


def test_sigterm_disconnects_flushes_and_exits_zero_within_ten_seconds(
    process: Process,
):
    """RUN-6: the read in progress is abandoned, not waited for (TIMEOUT is 10 s)."""
    process.routers = Routers([Step("async_get_data", delay=60)])
    assert process.run() == 0
    assert process.stopping_took < 5
    assert process.routers.count("async_disconnect") == 1
    assert process.order == ["log flush", "log shutdown", "meter shutdown"]


def test_a_logout_that_hangs_is_given_up_within_the_budget(process: Process):
    """COL-12 gets a bounded slice of RUN-6's ten seconds, and telemetry still flushes."""
    process.routers = Routers([Step("async_disconnect", delay=60)])
    assert process.run() == 0
    assert process.stopping_took < main.DISCONNECT_SECONDS + 1
    assert process.routers.count("async_disconnect") == 1
    assert process.order == ["log flush", "log shutdown", "meter shutdown"]


def test_client_events_without_a_client_group_warn_once(
    monkeypatch: pytest.MonkeyPatch, capsys, process: Process
):
    """CFG-8: the setting does nothing without the client list; say so at start."""
    monkeypatch.setenv("ASUS_OTEL_CLIENT_EVENTS", "true")
    monkeypatch.setenv("ASUS_OTEL_CATEGORIES", "system,wan")
    assert process.run() == 0
    lines = capsys.readouterr().err.splitlines()
    (warning,) = [line for line in lines if "ASUS_OTEL_CLIENT_EVENTS" in line]
    assert " WARNING " in warning


def test_a_bug_in_the_loop_ends_it_with_1_and_is_named_by_type(
    monkeypatch: pytest.MonkeyPatch, capsys, process: Process
):
    async def breaks(_self: Collector) -> None:
        process.routers.reading.set()
        raise KeyError(PASSWORD)

    monkeypatch.setattr(Collector, "poll_once", breaks)
    assert process.run() == 1
    err = capsys.readouterr().err
    assert "stopped by an error: KeyError" in err
    assert PASSWORD not in err
    assert "Traceback" not in err
    assert process.routers.count("async_disconnect") == 1
    assert process.order == ["log flush", "log shutdown", "meter shutdown"]


def test_a_health_port_that_is_taken_exits_1(capsys, process: Process):
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", process.port))
        taken.listen()
        assert process.run(until=lambda: time.sleep(0.2)) == 1
    assert f"can't listen on 0.0.0.0:{process.port}" in capsys.readouterr().err
    assert process.routers.made == []
    assert process.order == ["log flush", "log shutdown", "meter shutdown"]


# the child: the real cli(), whose exit waits on a job of the executor that never ends
HANGING_TEARDOWN = """
import asyncio, os, signal, sys, threading, time
from asusrouter import AsusRouter
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from kubed.asus_otel import main, shutdown
from kubed.asus_otel.telemetry import Telemetry, start_telemetry
from kubed.core import App
from tests.conftest import ROUTER_ENV, load_settings
from tests.fake_router import FakeAsusRouter, fixtures

shutdown.SHUTDOWN_SECONDS = float(sys.argv[1])

def signalled():
    os.write(1, f"sigterm {time.monotonic()}\\n".encode())
    os.kill(os.getpid(), signal.SIGTERM)

def router(**given):
    loop = asyncio.get_running_loop()
    # Python joins the executor's threads before it ends, and this one never does
    loop.run_in_executor(None, threading.Event().wait)
    loop.call_later(0.2, signalled)
    return FakeAsusRouter(fixtures(), **given)

app = App("asus-otel", file="kubed.asus_otel.main")
app.container.provide(type[AsusRouter], router)
app.container.provide(Telemetry, start_telemetry(
    load_settings(ROUTER_ENV),
    metric_reader=InMemoryMetricReader(),
    log_processor=SimpleLogRecordProcessor(InMemoryLogRecordExporter()),
))
main.App = lambda name: app
sys.exit(main.cli([]))
"""


def test_the_process_exits_0_at_the_deadline_when_teardown_hangs():
    """RUN-6: the interpreter's own exit is held to the deadline too."""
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
    assert "stopped in" in child.stderr
    assert "shutdown deadline" in child.stderr
