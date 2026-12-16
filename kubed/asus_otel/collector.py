"""Reading the router (COL): one session, reads in turn, a snapshot of what is fresh."""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from types import MappingProxyType, SimpleNamespace
from typing import Any, Protocol

import aiohttp
from asusrouter import AsusData, AsusRouter
from asusrouter.connection_config import ARConnectionConfigKey
from asusrouter.error import AsusRouterNotImplementedError

from kubed.asus_otel.config import Settings
from kubed.asus_otel.groups import categories_for

log = logging.getLogger(__name__)


class ReadOutcome(StrEnum):
    OK = "ok"
    ERROR = "error"
    UNSUPPORTED = "unsupported"


class StaleReadingError(Exception):
    """The library answered without the router answering this read (COL-13)."""


@dataclass(frozen=True)
class Snapshot:
    """One poll (COL-5): the categories read fresh in it, and nothing else (COL-6)."""

    taken_at: datetime
    up: bool
    model: str | None
    readings: Mapping[AsusData, Any]


class ReadObserver(Protocol):
    def on_read(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None: ...


class RequestTracker:
    """What the router answered, seen on the session handed to AsusRouter (COL-13)."""

    def __init__(self) -> None:
        self._count = 0
        self._last_end = 0
        self._last_status: int | None = None
        self._last_failure = 0
        self.trace_config = aiohttp.TraceConfig()
        self.trace_config.on_request_end.append(self._on_end)
        self.trace_config.on_request_exception.append(self._on_exception)

    def request_ended(self, status: int) -> None:
        self._count += 1
        self._last_end = self._count
        self._last_status = status

    def request_failed(self) -> None:
        self._count += 1
        self._last_failure = self._count

    def mark(self) -> int:
        return self._count

    def fresh_since(self, mark: int) -> bool:
        """A request ended since `mark`, the last with 200, and none raised after it."""
        return (
            self._last_end > mark
            and self._last_status == HTTPStatus.OK
            and self._last_failure < self._last_end
        )

    async def _on_end(
        self,
        _session: aiohttp.ClientSession,
        _ctx: SimpleNamespace,
        params: aiohttp.TraceRequestEndParams,
    ) -> None:
        self.request_ended(params.response.status)

    async def _on_exception(
        self,
        _session: aiohttp.ClientSession,
        _ctx: SimpleNamespace,
        _params: aiohttp.TraceRequestExceptionParams,
    ) -> None:
        self.request_failed()


def ssl_for(settings: Settings) -> ssl.SSLContext | bool:
    """The connector's TLS (COL-14): verified unless turned off, against the CA file."""
    if not settings.verify_ssl:
        return False
    if settings.ca_file is not None:
        context = ssl.create_default_context(cafile=settings.ca_file)
        # a stock router's CA leaves Basic Constraints non-critical; the chain and the
        # hostname are still verified
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context
    return True


def _empty(reading: Any) -> bool:
    return reading is None or (
        isinstance(reading, Mapping | list | tuple) and not reading
    )


class Collector:
    """Reads one router (COL-1); only COL-2's four reads are ever called on it."""

    def __init__(
        self,
        settings: Settings,
        *,
        router_factory: Callable[..., Any] = AsusRouter,
        observer: ReadObserver | None = None,
    ) -> None:
        self._settings = settings
        self._router_factory = router_factory
        self._observer = observer
        self._tracker = RequestTracker()
        self._categories = categories_for(settings.categories)
        self._supported = frozenset(self._categories)
        self._session: aiohttp.ClientSession | None = None
        self._router: Any = None
        self._logged_in = False
        self._login_error: Exception | None = None
        # a login attempt no poll has reported: the next poll reports it, not retries
        self._login_unreported = False
        self._model: str | None = None
        self._latest: Snapshot | None = None

    @property
    def tracker(self) -> RequestTracker:
        return self._tracker

    @property
    def latest(self) -> Snapshot | None:
        return self._latest

    @property
    def supported(self) -> frozenset[AsusData]:
        return self._supported

    async def start(self) -> None:
        """Open the session, build the router, and try to log in (a poll reports it)."""
        settings = self._settings
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl_for(settings)),
            trace_configs=[self._tracker.trace_config],
        )
        self._router = self._router_factory(
            hostname=settings.host,
            username=settings.username,
            password=settings.password_value(),
            port=settings.port,
            use_ssl=settings.use_ssl,
            session=self._session,
            connection_config={
                ARConnectionConfigKey.VERIFY_SSL: settings.verify_ssl,
                ARConnectionConfigKey.STRICT_SSL: True,
                ARConnectionConfigKey.ALLOW_FALLBACK: False,
            },
        )
        await self._login()

    async def _login(self) -> None:
        self._login_unreported = True
        try:
            async with asyncio.timeout(self._settings.timeout):
                await self._router.async_connect()
                if self._model is None:
                    self._model = (await self._router.async_get_identity()).model
        except Exception as exc:  # noqa: BLE001 - a failed login is a failed poll (COL-9)
            self._logged_in = False
            self._login_error = exc
            return
        self._logged_in = True
        self._login_error = None

    async def poll_once(self) -> Snapshot:
        """Read each supported category in turn (COL-4) into a new snapshot."""
        taken_at = datetime.now(UTC)
        if not self._logged_in and not self._login_unreported:
            await self._login()
        self._login_unreported = False
        categories = [c for c in self._categories if c in self._supported]
        readings: dict[AsusData, Any] = {}
        if self._logged_in:
            for category in categories:
                outcome, reading = await self._read(category)
                if outcome is ReadOutcome.OK:
                    readings[category] = reading
        else:
            error_type = type(self._login_error).__name__
            for category in categories:
                self._observe(category, ReadOutcome.ERROR, 0.0, error_type)
        self._latest = Snapshot(
            taken_at=taken_at,
            up=self._logged_in and bool(readings),
            model=self._model,
            readings=MappingProxyType(readings),
        )
        return self._latest

    async def _read(self, category: AsusData) -> tuple[ReadOutcome, Any]:
        mark = self._tracker.mark()
        started = time.monotonic()
        reading: Any = None
        error_type: str | None = None
        try:
            async with asyncio.timeout(self._settings.timeout):
                reading = await self._router.async_get_data(category, force=True)
        except AsusRouterNotImplementedError:
            outcome = ReadOutcome.UNSUPPORTED
        except Exception as exc:  # noqa: BLE001 - one category's failure is only its own (COL-6)
            outcome, error_type = ReadOutcome.ERROR, type(exc).__name__
        else:
            fresh = self._tracker.fresh_since(mark)
            asked_nothing = self._tracker.mark() == mark
            if _empty(reading) and (fresh or asked_nothing):
                # the router, or the library without asking it, has nothing (COL-8)
                outcome = ReadOutcome.UNSUPPORTED
            elif not fresh:
                outcome, error_type = ReadOutcome.ERROR, StaleReadingError.__name__
            else:
                outcome = ReadOutcome.OK
        seconds = time.monotonic() - started
        if outcome is ReadOutcome.ERROR:
            # the type only: an exception's text can carry what the router sent (COL-11)
            log.warning("%s read failed: %s", category.value, error_type)
        self._observe(category, outcome, seconds, error_type)
        return outcome, reading

    def _observe(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None:
        if self._observer is not None:
            self._observer.on_read(category, outcome, seconds, error_type)
