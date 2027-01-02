"""Shared seams (REPO-14): the SDK's in-memory reader, and a real Collector over the fake router."""

from __future__ import annotations

import os
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
)
from typing import Any
from unittest.mock import patch

import pytest
from asusrouter import AsusData
from kubed.core import App
from opentelemetry.sdk.logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Metric

from kubed.asus_otel.collector import Collector, ReadObserver
from kubed.asus_otel.config import Settings
from tests.fake_router import FakeAsusRouter, Step, fixtures

ROUTER_ENV = {
    "ASUS_OTEL_HOST": "router.example.com",
    "ASUS_OTEL_USERNAME": "admin",
    "ASUS_OTEL_PASSWORD": "not-a-real-password",
}


def load_settings(environ: Mapping[str, str]) -> Settings:
    """The settings as the app reads them, from `environ` in place of its own."""
    return configured(environ, Settings)


def configured(environ: Mapping[str, str], what: Any) -> Any:
    """`app.config[what]` of the app when it is started with `environ`."""
    with patch.dict(os.environ, environ, clear=True):
        return App("asus-otel", file="kubed.asus_otel.main", args=[]).config[what]


Harness = tuple[MeterProvider, InMemoryMetricReader]
MakeCollector = Callable[..., Awaitable[tuple[Collector, FakeAsusRouter]]]


@pytest.fixture
def telemetry_harness() -> Iterator[Harness]:
    """A MeterProvider whose only reader is the SDK's in-memory one (cumulative)."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    yield provider, reader
    provider.shutdown()


def collect(reader: InMemoryMetricReader) -> dict[str, Metric]:
    """One collection: every metric that has a data point, by name."""
    data = reader.get_metrics_data()
    if data is None:
        return {}
    return {
        metric.name: metric
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.data.data_points
    }


def points(
    reader: InMemoryMetricReader | Mapping[str, Metric], name: str
) -> list[tuple[dict[str, Any], Any]]:
    """`name`'s data points as (attributes, value); a histogram's value is its point.

    Pass a reader to collect now, or what `collect` returned to read that collection.
    """
    metrics = collect(reader) if isinstance(reader, InMemoryMetricReader) else reader
    metric = metrics.get(name)
    if metric is None:
        return []
    return [
        (dict(point.attributes or {}), getattr(point, "value", point))
        for point in metric.data.data_points
    ]


@pytest.fixture
async def collector_over_fake() -> AsyncIterator[MakeCollector]:
    """Start a real Collector over the fake router; closed at teardown.

    `groups` become ASUS_OTEL_CATEGORIES; `readings` replace the recorded fixtures by
    category; the fake's requests reach the collector's tracker as the library's would;
    `clock`, when given, is the collector's monotonic clock; `env` adds settings.
    """
    collectors: list[Collector] = []

    async def make(
        groups: Iterable[str] = (),
        *,
        readings: Mapping[AsusData, Any] | None = None,
        observer: ReadObserver | None = None,
        script: Iterable[Step] = (),
        clock: Callable[[], float] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[Collector, FakeAsusRouter]:
        settings = load_settings(
            {
                **ROUTER_ENV,
                # `router` is always read, and a blank variable counts as not set
                "ASUS_OTEL_CATEGORIES": ",".join(["router", *groups]),
                **(env or {}),
            }
        )
        made: list[FakeAsusRouter] = []

        def factory(**kwargs: Any) -> FakeAsusRouter:
            fake = FakeAsusRouter(
                {**fixtures(), **(readings or {})}, script=script, **kwargs
            )
            fake.on_request = lambda status: (
                collector.tracker.request_failed()
                if status is None
                else collector.tracker.request_ended(status)
            )
            made.append(fake)
            return fake

        timing = {} if clock is None else {"clock": clock}
        collector = Collector(
            settings, router_factory=factory, observer=observer, **timing
        )
        collectors.append(collector)
        await collector.start()
        return collector, made[0]

    yield make
    for collector in collectors:
        await collector.close()


class Recording(InMemoryMetricReader):
    """An in-memory reader that notes when it is shut down."""

    def __init__(self, order: list[str]) -> None:
        super().__init__()
        self._order = order

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        self._order.append("meter shutdown")
        super().shutdown(timeout_millis=timeout_millis, **kwargs)


class RecordingProcessor(SimpleLogRecordProcessor):
    def __init__(self, order: list[str], exporter: InMemoryLogRecordExporter) -> None:
        super().__init__(exporter)
        self._order = order

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        self._order.append("log flush")
        return super().force_flush(timeout_millis)

    def shutdown(self, *args: Any, **kwargs: Any) -> None:
        self._order.append("log shutdown")
        super().shutdown(*args, **kwargs)
