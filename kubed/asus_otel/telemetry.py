"""Telemetry (PKG-12, MET-2, CFG-9, CFG-11, CFG-12): the SDK, built by hand.

No distro, no ``initialize()``, no auto-instrumentation, and neither global provider is
set: the collector, metrics and events take the meter and logger of the providers built
here.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from opentelemetry.exporter.otlp.json.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.json.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.logs import LoggerProvider, LogRecordProcessor
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import OTELResourceDetector, Resource

from kubed.asus_otel import __version__
from kubed.asus_otel.config import Settings

log = logging.getLogger(__name__)

DEFAULT_SERVICE_NAME = "asus-otel"


def _service_name() -> str:
    """`OTEL_SERVICE_NAME`, then `OTEL_RESOURCE_ATTRIBUTES`, then asus-otel (MET-2).

    The SDK's own detector reads both variables, in that order.
    """
    detected = OTELResourceDetector().detect().attributes.get("service.name")
    return str(detected) if detected else DEFAULT_SERVICE_NAME


def build_resource(settings: Settings) -> Resource:
    """The one resource of every signal (MET-2).

    ``Resource.create`` folds in ``OTEL_RESOURCE_ATTRIBUTES``. The attributes given here
    win over it: ``host.name`` is the router the signals describe, not the pod's host.
    ``service.instance.id`` is the same name, so a restart keeps its series.
    """
    return Resource.create(
        {
            "service.name": _service_name(),
            "service.version": __version__,
            "service.instance.id": settings.router_name,
            "host.name": settings.router_name,
        }
    )


def _profile_tags(settings: Settings) -> dict[str, str]:
    tags = {"router": settings.router_name}
    for label, variable in (("namespace", "POD_NAMESPACE"), ("pod", "POD_NAME")):
        if value := os.environ.get(variable):
            tags[label] = value
    return tags


PROFILE_UPLOAD_INTERVAL = 60  # seconds between profile uploads (CFG-11)


def start_profiles(settings: Settings) -> bool:
    """Start Pyroscope when ``ASUS_OTEL_PROFILES`` is set; True when the agent runs.

    ``pyroscope`` is imported here only. Every failure logs one warning that names the
    cause by type and never the address, which may carry credentials (CFG-12).
    """
    if settings.profiles is None:
        return False
    try:
        import pyroscope

        started = pyroscope.configure(
            application_name=_service_name(),
            server_address=settings.profiles.get_secret_value(),
            cpu_enabled=settings.profile_cpu,
            mem_enabled=settings.profile_memory,
            tags=_profile_tags(settings),
            # CFG-11: the agent's own sampling is most of its cost on a small node
            sample_rate=settings.profile_sample_rate,
            upload_interval=PROFILE_UPLOAD_INTERVAL,
        )
    except Exception as error:  # noqa: BLE001  # CFG-12: any failure runs without profiles
        log.warning(
            "Profiles did not start; running without them: %s", type(error).__name__
        )
        return False
    if started is False:
        log.warning("Profiles did not start; running without them: configure refused")
        return False
    return True


@dataclass
class Telemetry:
    meter_provider: MeterProvider
    logger_provider: LoggerProvider
    profiles: bool = False
    _closed: bool = field(default=False, repr=False)

    def shutdown(self, timeout_s: float) -> None:
        """Flush and stop the logs, the metrics, then the profiler, in ``timeout_s``.

        Events go first so a slow metric export never starves them. Each step runs in a
        daemon thread joined with what is left of the budget: the batch log processor's
        flush ignores its timeout, and an exporter retries an endpoint that never
        answers for longer than shutdown may take (RUN-6). A step that overruns is left
        behind, one with no time left is skipped, and a failing one never skips the
        next.
        """
        if self._closed:
            return
        self._closed = True
        deadline = time.monotonic() + timeout_s

        def left() -> float:
            return max(0.0, deadline - time.monotonic())

        steps: list[tuple[str, Callable[[], object]]] = [
            ("log flush", lambda: self.logger_provider.force_flush(_ms(left()))),
            ("log shutdown", lambda: self.logger_provider.shutdown(_ms(left()))),
            # the meter provider's shutdown does the final collect and export itself
            ("meter shutdown", lambda: self.meter_provider.shutdown(_ms(left()))),
        ]
        if self.profiles:
            steps.append(("profiles shutdown", _stop_profiles))
        for name, step in steps:
            seconds = left()
            if seconds <= 0:
                log.warning("Telemetry %s skipped: no time left", name)
                continue
            _within(name, step, seconds)


def _ms(seconds: float) -> int:
    return int(seconds * 1000)


def _within(name: str, step: Callable[[], object], seconds: float) -> None:
    """Run ``step`` in a daemon thread and wait at most ``seconds`` for it."""

    def target() -> None:
        try:
            step()
        except Exception as error:  # noqa: BLE001  # the rest must still run
            log.warning("Telemetry %s failed: %s", name, type(error).__name__)

    thread = threading.Thread(target=target, name=f"asus-otel-{name}", daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        log.warning("Telemetry %s did not finish in time", name)


def _stop_profiles() -> None:
    import pyroscope

    pyroscope.shutdown()


def start_telemetry(
    settings: Settings,
    *,
    metric_reader: MetricReader | None = None,
    log_processor: LogRecordProcessor | None = None,
) -> Telemetry:
    """Build the providers and exporters and start profiles; sets no global provider.

    The exporters read the ``OTEL_EXPORTER_OTLP_*`` variables themselves (CFG-2).
    """
    resource = build_resource(settings)
    if metric_reader is None:
        assert settings.export_interval is not None  # Settings fills it in
        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(),
            export_interval_millis=settings.export_interval * 1000,
        )
    if log_processor is None:
        log_processor = BatchLogRecordProcessor(OTLPLogExporter())
    # Telemetry.shutdown owns shutdown: no atexit handler runs a second, unbounded one
    meter_provider = MeterProvider(
        resource=resource, metric_readers=[metric_reader], shutdown_on_exit=False
    )
    logger_provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
    logger_provider.add_log_record_processor(log_processor)
    return Telemetry(
        meter_provider=meter_provider,
        logger_provider=logger_provider,
        profiles=start_profiles(settings),
    )
