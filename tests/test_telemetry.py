"""Telemetry (CFG-2, CFG-9, CFG-11, CFG-12, MET-2): providers, resource and profiles."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
import types
from typing import Any

import pytest
from opentelemetry.sdk.logs.export import (
    BatchLogRecordProcessor,
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from kubed.asus_otel import __version__
from kubed.asus_otel.config import Settings, load_settings
from kubed.asus_otel.telemetry import (
    build_resource,
    start_profiles,
    start_telemetry,
)
from tests.conftest import ROUTER_ENV, Recording, RecordingProcessor

ADDRESS = "https://pyroscope.example.com"


def settings(**env: str) -> Settings:
    return load_settings({**ROUTER_ENV, "ASUS_OTEL_NAME": "edge", **env})


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "OTEL_SERVICE_NAME",
        "OTEL_RESOURCE_ATTRIBUTES",
        "POD_NAMESPACE",
        "POD_NAME",
    ):
        monkeypatch.delenv(var, raising=False)


class StubPyroscope(types.ModuleType):
    def __init__(self, result: Any = None, raises: Exception | None = None) -> None:
        super().__init__("pyroscope")
        self.calls: list[dict[str, Any]] = []
        self.shutdowns = 0
        self._result = result
        self._raises = raises

    def configure(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._raises:
            raise self._raises
        return self._result

    def shutdown(self) -> bool:
        self.shutdowns += 1
        return True


def test_resource_carries_router_name_and_version() -> None:
    attrs = build_resource(settings()).attributes
    assert attrs["service.name"] == "asus-otel"
    assert attrs["service.version"] == __version__
    assert attrs["host.name"] == "edge"
    assert attrs["service.instance.id"] == "edge"


def test_instance_id_is_stable_across_restarts() -> None:
    """MET-2: the instance is the router, so a restart keeps its series."""
    first = build_resource(settings()).attributes["service.instance.id"]
    assert build_resource(settings()).attributes["service.instance.id"] == first


def test_service_name_comes_from_the_sdk_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_SERVICE_NAME", "gateway-metrics")
    assert build_resource(settings()).attributes["service.name"] == "gateway-metrics"


def test_service_name_comes_from_the_resource_variable_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MET-2: OTEL_RESOURCE_ATTRIBUTES adds; only OTEL_SERVICE_NAME outranks it."""
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.name=edge-metrics")
    assert build_resource(settings()).attributes["service.name"] == "edge-metrics"

    monkeypatch.setenv("OTEL_SERVICE_NAME", "gateway-metrics")
    assert build_resource(settings()).attributes["service.name"] == "gateway-metrics"

    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.name=")
    monkeypatch.delenv("OTEL_SERVICE_NAME")
    assert build_resource(settings()).attributes["service.name"] == "asus-otel"


def test_otel_resource_attributes_are_merged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES",
        "deployment.environment=lab,host.name=pod-host,service.instance.id=pod-id",
    )
    attrs = build_resource(settings()).attributes
    assert attrs["deployment.environment"] == "lab"
    # the router is the host the signals describe, so the setting wins over the variable
    assert attrs["host.name"] == "edge"
    assert attrs["service.instance.id"] == "edge"


def test_export_interval_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from kubed.asus_otel import telemetry as module

    seen: dict[str, Any] = {}

    class Capture(InMemoryMetricReader):
        def __init__(self, exporter: Any, export_interval_millis: float) -> None:
            super().__init__()
            seen["interval"] = export_interval_millis

    monkeypatch.setattr(module, "PeriodicExportingMetricReader", Capture)
    telemetry = start_telemetry(settings(ASUS_OTEL_EXPORT_INTERVAL="45"))
    telemetry.shutdown(0.5)
    assert seen["interval"] == 45000


def test_providers_share_a_resource_and_are_not_global() -> None:
    from opentelemetry import metrics

    reader = InMemoryMetricReader()
    logs = InMemoryLogRecordExporter()
    telemetry = start_telemetry(
        settings(),
        metric_reader=reader,
        log_processor=SimpleLogRecordProcessor(logs),
    )
    telemetry.meter_provider.get_meter("t").create_counter("c").add(1)
    telemetry.logger_provider.get_logger("t").emit(body="b")
    data = reader.get_metrics_data()
    assert data is not None
    assert data.resource_metrics[0].resource == telemetry.logger_provider.resource
    assert logs.get_finished_logs()[0].resource.attributes["host.name"] == ("edge")
    assert type(metrics.get_meter_provider()).__name__ != "MeterProvider"
    telemetry.shutdown(1)


def test_shutdown_flushes_and_stops_both_providers_and_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = StubPyroscope(result=True)
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    logs = InMemoryLogRecordExporter()
    telemetry = start_telemetry(
        settings(ASUS_OTEL_PROFILES=ADDRESS),
        metric_reader=InMemoryMetricReader(),
        log_processor=SimpleLogRecordProcessor(logs),
    )
    assert telemetry.profiles is True
    telemetry.shutdown(1)
    assert stub.shutdowns == 1
    # stopped: what is emitted afterwards is never exported
    telemetry.logger_provider.get_logger("t").emit(body="late")
    assert logs.get_finished_logs() == ()
    telemetry.shutdown(1)  # a second call is harmless
    assert stub.shutdowns == 1


def test_shutdown_stops_the_logs_before_the_metrics() -> None:
    """Ruling 35: events are flushed first, so a slow metric export never starves them."""
    order: list[str] = []
    telemetry = start_telemetry(
        settings(),
        metric_reader=Recording(order),
        log_processor=RecordingProcessor(order, InMemoryLogRecordExporter()),
    )
    telemetry.shutdown(1)
    assert order == ["log flush", "log shutdown", "meter shutdown"]


class Hanging(InMemoryLogRecordExporter):
    """An exporter whose endpoint never answers, until the test lets it go."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def export(self, batch: Any) -> Any:
        self.release.wait(30)
        return super().export(batch)


def test_shutdown_returns_within_its_budget_when_the_endpoint_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RUN-6: a flush that never returns, and a profiler that never stops, are left."""
    stub = StubPyroscope(result=True)
    release = threading.Event()
    monkeypatch.setattr(stub, "shutdown", lambda: release.wait(30))
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    hanging = Hanging()
    telemetry = start_telemetry(
        settings(ASUS_OTEL_PROFILES=ADDRESS),
        metric_reader=InMemoryMetricReader(),
        log_processor=BatchLogRecordProcessor(hanging),
    )
    telemetry.logger_provider.get_logger("t").emit(body="queued")
    try:
        started = time.monotonic()
        telemetry.shutdown(1)
        assert time.monotonic() - started < 1.5
    finally:
        hanging.release.set()
        release.set()


def test_shutdown_survives_a_failing_step(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPyroscope(result=True)
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    telemetry = start_telemetry(
        settings(ASUS_OTEL_PROFILES=ADDRESS),
        metric_reader=InMemoryMetricReader(),
        log_processor=SimpleLogRecordProcessor(InMemoryLogRecordExporter()),
    )

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("meter down")

    monkeypatch.setattr(telemetry.meter_provider, "shutdown", boom)
    telemetry.shutdown(1)
    assert stub.shutdowns == 1


def test_profiles_off_without_an_address() -> None:
    assert start_profiles(settings()) is False
    code = (
        "import sys\n"
        "from kubed.asus_otel.config import load_settings\n"
        "from kubed.asus_otel.telemetry import start_profiles\n"
        "s = load_settings({'ASUS_OTEL_HOST': 'router.example.com',"
        " 'ASUS_OTEL_USERNAME': 'u', 'ASUS_OTEL_PASSWORD': 'p'})\n"
        "assert start_profiles(s) is False\n"
        "sys.exit(1 if 'pyroscope' in sys.modules else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_profiles_configured_with_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPyroscope(result=None)
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    monkeypatch.setenv("POD_NAMESPACE", "router")
    monkeypatch.setenv("POD_NAME", "asus-otel-0")
    assert start_profiles(
        settings(ASUS_OTEL_PROFILES=ADDRESS, ASUS_OTEL_PROFILE_MEMORY="false")
    )
    (call,) = stub.calls
    assert call["application_name"] == "asus-otel"
    assert call["server_address"] == ADDRESS
    assert call["cpu_enabled"] is True
    assert call["mem_enabled"] is False
    # light enough for a small node: 20 samples a second, sent once a minute
    assert call["sample_rate"] == 20
    assert call["upload_interval"] == 60
    assert call["tags"] == {
        "router": "edge",
        "namespace": "router",
        "pod": "asus-otel-0",
    }


def test_profiles_tags_omit_unset_pod_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPyroscope(result=None)
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "gateway-metrics")
    assert start_profiles(settings(ASUS_OTEL_PROFILES=ADDRESS))
    assert stub.calls[0]["tags"] == {"router": "edge"}
    assert stub.calls[0]["application_name"] == "gateway-metrics"


def test_profiles_sample_rate_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubPyroscope(result=None)
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    assert start_profiles(
        settings(ASUS_OTEL_PROFILES=ADDRESS, ASUS_OTEL_PROFILE_SAMPLE_RATE="100")
    )
    assert stub.calls[0]["sample_rate"] == 100


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def test_profiles_missing_extra_warns_once_and_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(sys.modules, "pyroscope", None)  # import raises
    with caplog.at_level(logging.WARNING):
        assert start_profiles(settings(ASUS_OTEL_PROFILES=ADDRESS)) is False
    (record,) = _warnings(caplog)
    assert "ModuleNotFoundError" in record.getMessage()
    assert ADDRESS not in caplog.text


@pytest.mark.parametrize(
    ("stub", "cause"),
    [
        (StubPyroscope(raises=ValueError(ADDRESS)), "ValueError"),
        (StubPyroscope(result=False), "refused"),
    ],
)
def test_profiles_refused_warns_once_without_the_address(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stub: StubPyroscope,
    cause: str,
) -> None:
    monkeypatch.setitem(sys.modules, "pyroscope", stub)
    with caplog.at_level(logging.WARNING):
        assert start_profiles(settings(ASUS_OTEL_PROFILES=ADDRESS)) is False
    (record,) = _warnings(caplog)
    assert cause in record.getMessage()
    assert ADDRESS not in caplog.text


def test_shutdown_skips_a_step_with_no_time_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    order: list[str] = []
    telemetry = start_telemetry(
        settings(),
        metric_reader=Recording(order),
        log_processor=RecordingProcessor(order, InMemoryLogRecordExporter()),
    )
    with caplog.at_level(logging.WARNING):
        telemetry.shutdown(0)
    assert order == []
    messages = [r.getMessage() for r in caplog.records]
    assert sum("skipped" in m for m in messages) == 3
    assert not [m for m in messages if "did not finish" in m]


def test_providers_leave_shutdown_to_telemetry_at_exit() -> None:
    """Telemetry.shutdown owns shutdown: the SDK's own atexit handlers never run it."""
    code = (
        "from opentelemetry.sdk.logs.export import (\n"
        "    InMemoryLogRecordExporter, SimpleLogRecordProcessor)\n"
        "from kubed.asus_otel.config import load_settings\n"
        "from kubed.asus_otel.telemetry import start_telemetry\n"
        "from tests.conftest import Recording, RecordingProcessor\n"
        "class Order(list):\n"
        "    def append(self, item):\n"
        "        print(item)\n"
        "s = load_settings({'ASUS_OTEL_HOST': 'router.example.com',"
        " 'ASUS_OTEL_USERNAME': 'u', 'ASUS_OTEL_PASSWORD': 'p'})\n"
        "order = Order()\n"
        "start_telemetry(s, metric_reader=Recording(order),"
        " log_processor=RecordingProcessor(order, InMemoryLogRecordExporter()))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
