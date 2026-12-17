"""Reading the router (COL): one session, polls on a schedule, fresh snapshots."""

from __future__ import annotations

import asyncio
import copy
import logging
import ssl
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, Protocol

import aiohttp
import asusrouter
from asusrouter import AsusData, AsusRouter
from asusrouter.connection_config import ARConnectionConfigKey
from asusrouter.error import (
    AsusRouterAccessError,
    AsusRouterConnectionError,
    AsusRouterError,
    AsusRouterNotImplementedError,
    AsusRouterSSLCertificateError,
    AsusRouterTimeoutError,
)
from asusrouter.modules.client import AsusClient
from asusrouter.modules.endpoint.error import AccessError

from kubed.asus_otel.clients import is_connected
from kubed.asus_otel.config import Settings
from kubed.asus_otel.groups import GROUPS, categories_for

log = logging.getLogger(__name__)

# how long past ASUS_OTEL_TIMEOUT a call is cancelled before it is left to finish alone
GRACE = 1.0
CANCEL_POLL = 0.05
# the longest wait after refused logins (COL-10)
MAX_BACKOFF = 300.0
# how early a timer may wake and still count as on time
CLOCK_SLACK = 0.1
# the router's own reasons for refusing a login (endpoint/error.py)
REFUSALS = frozenset(
    {AccessError.CREDENTIALS, AccessError.TRY_AGAIN, AccessError.CAPTCHA}
)
# what a read that never reached the router ends with, by error_type() (COL-9)
UNREACHABLE = frozenset(
    {
        AsusRouterConnectionError.__name__,
        AsusRouterTimeoutError.__name__,
        TimeoutError.__name__,
    }
)
# reads in a row that failed so before a poll gives up on the router (COL-9)
UNREACHABLE_READS = 2
# empty until a speed test has run: only "not implemented" retires it (COL-8)
MAY_BE_EMPTY = frozenset({AsusData.SPEEDTEST_RESULT})
# where the library's own coroutines are compiled from
LIBRARY_DIR = Path(asusrouter.__file__).parent


class ReadOutcome(StrEnum):
    OK = "ok"
    ERROR = "error"
    UNSUPPORTED = "unsupported"


class StaleReadingError(Exception):
    """Never raised: only the error type MET-21 gives a read the router did not answer.

    The library answered from its own state, not from the router this read (COL-13).
    """


@dataclass(frozen=True)
class Snapshot:
    """One poll (COL-5): the categories read fresh in it, and nothing else (COL-6)."""

    taken_at: datetime
    up: bool
    model: str | None
    # deep copies: the library edits its previous reading in place
    readings: Mapping[AsusData, Any]
    # when each reading was returned, on the collector's monotonic clock
    read_at: Mapping[AsusData, float]


class ReadObserver(Protocol):
    def on_read(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None: ...

    def on_login_failed(self, error_type: str) -> None: ...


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


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """`exc` and its causes, as a traceback prints them; ``from None`` ends it."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        if current.__cause__ is not None:
            current = current.__cause__
        else:
            current = None if current.__suppress_context__ else current.__context__


def error_type(exc: BaseException) -> str:
    """The innermost AsusRouterError in the chain, the library's own cause (MET-21)."""
    found: BaseException = exc
    for current in _chain(exc):
        if isinstance(current, AsusRouterError):
            found = current
    return type(found).__name__


def refused(exc: BaseException) -> bool:
    """COL-10: the router said no (credentials, lockout, captcha), not a certificate.

    It needs the reason: a bare non-200, at login or on a data endpoint, is no refusal.
    """
    return (
        isinstance(exc, AsusRouterAccessError)
        and error_type(exc) != AsusRouterSSLCertificateError.__name__
        and _reason(exc) in REFUSALS
    )


def _reason(exc: BaseException) -> AccessError | None:
    """The router's reason for an access error, from the library's fixed list."""
    for current in _chain(exc):
        for arg in current.args:
            if isinstance(arg, AccessError):
                return arg
    return None


def _from_library(future: object) -> bool:
    """Whether `future` is a task running one of AsusRouter's own coroutines."""
    get_coro = getattr(future, "get_coro", None)
    coro = get_coro() if get_coro is not None else None
    code = getattr(coro, "cr_code", None)
    filename = getattr(code, "co_filename", None)
    return isinstance(filename, str) and Path(filename).is_relative_to(LIBRARY_DIR)


def _call(what: str, call: Callable[..., None], *args: Any) -> None:
    """A listener's failure is logged by type and never ends the loop."""
    try:
        call(*args)
    except Exception as exc:  # noqa: BLE001 - one listener does not stop the loop
        log.error("%s failed: %s", what, type(exc).__name__)


async def _until(stop: asyncio.Event, call: Awaitable[Any]) -> bool:
    """Run `call` unless `stop` is set first; then cancel it. True when it finished."""
    task = asyncio.ensure_future(call)
    stopper = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
    if task.cancelled():
        return False
    task.result()
    return True


def _discard(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()  # retrieved, so asyncio does not log it


def _empty(reading: Any) -> bool:
    return reading is None or (
        isinstance(reading, Mapping | list | tuple) and not reading
    )


def _mac(client: Any) -> str | None:
    mac = client.description.mac if isinstance(client, AsusClient) else None
    return mac if isinstance(mac, str) and mac else None


def _real_name(name: Any, mac: str) -> bool:
    """A name the router gave: not empty, and not the client's own MAC."""
    return isinstance(name, str) and bool(name) and name.lower() != mac.lower()


def _named(client: AsusClient, name: str) -> AsusClient:
    """A copy of `client` under `name`; the reading's own object is left as it is."""
    renamed = copy.copy(client)
    renamed.description = copy.copy(client.description)
    renamed.description.name = name
    return renamed


class ClientHold:
    """Smooths the clients reading (COL-15): a client the router listed as connected
    within `hold` seconds is reported as it was then, and a name the router gives as
    the MAC, or not at all, is the last real one it gave."""

    def __init__(self, hold: float) -> None:
        self._hold = hold
        # each client's last connected copy, and when on the collector's clock
        self._connected: dict[str, tuple[float, AsusClient]] = {}
        self._names: dict[str, str] = {}

    def smooth(self, reading: Any, now: float) -> Any:
        if self._hold <= 0 or not isinstance(reading, Mapping):
            return reading
        smoothed = dict(reading)
        listed: set[str] = set()
        for key, client in reading.items():
            mac = _mac(client)
            if mac is None:
                continue
            listed.add(mac)
            if _real_name(client.description.name, mac):
                self._names[mac] = client.description.name
            if is_connected(client):
                self._connected[mac] = (now, copy.deepcopy(client))
            elif mac in self._connected:
                smoothed[key] = self._held(mac, now) or client
        for mac in list(self._connected):
            if mac not in listed and (held := self._held(mac, now)) is not None:
                smoothed[mac] = held
        for key, client in smoothed.items():
            mac = _mac(client)
            name = self._names.get(mac) if mac else None
            if name and not _real_name(client.description.name, mac):
                smoothed[key] = _named(client, name)
        return smoothed

    def _held(self, mac: str, now: float) -> AsusClient | None:
        """The client's last connected copy, while it is within the hold."""
        seen, client = self._connected[mac]
        if now - seen > self._hold:
            del self._connected[mac]
            return None
        return copy.deepcopy(client)


class Collector:
    """Reads one router (COL-1); only COL-2's four reads are ever called on it."""

    def __init__(
        self,
        settings: Settings,
        *,
        router_factory: Callable[..., Any] = AsusRouter,
        observer: ReadObserver | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._router_factory = router_factory
        self._observer = observer
        self._clock = clock
        self._sleep = sleep
        self._tracker = RequestTracker()
        self._categories = categories_for(settings.categories)
        self._supported = frozenset(self._categories)
        # categories not read yet: a first read with nothing retires one (COL-8)
        self._unread = set(self._categories)
        self._session: aiohttp.ClientSession | None = None
        self._router: Any = None
        self._logged_in = False
        self._login_error: Exception | None = None
        # a login attempt no poll has reported: the next poll reports it, not retries
        self._login_unreported = False
        self._model: str | None = None
        self._latest: Snapshot | None = None
        # what each category returned last: the library hands back that very object when
        # it answers from its state (COL-13); a fresh update is always a new one
        self._last: dict[AsusData, Any] = {}
        self._subscribers: list[Callable[[Snapshot], None]] = []
        self._client_hold = ClientHold(settings.client_hold)
        self._last_poll_started: float | None = None
        self._last_success: datetime | None = None
        self._consecutive_failures = 0
        # COL-10: refused logins since the last good one, and no attempt before retry_at
        self._refusals = 0
        self._retry_at: float | None = None
        # the kind of login failure being repeated, so each streak logs once
        self._failing: str | None = None
        self._loop_handler: Any = None
        self._closed = False

    @property
    def tracker(self) -> RequestTracker:
        return self._tracker

    @property
    def last_poll_started(self) -> float | None:
        """When the last poll started, on the collector's clock (monotonic)."""
        return self._last_poll_started

    @property
    def last_success(self) -> datetime | None:
        """When the last poll that read something was taken."""
        return self._last_success

    @property
    def consecutive_failures(self) -> int:
        """Polls in a row that read nothing, the latest included."""
        return self._consecutive_failures

    @property
    def login_error(self) -> str | None:
        """The last login attempt's error type; None after a good one (COL-11)."""
        return None if self._login_error is None else error_type(self._login_error)

    def subscribe(self, callback: Callable[[Snapshot], None]) -> None:
        """Call `callback` with every snapshot, in the poll that took it."""
        self._subscribers.append(callback)

    @property
    def latest(self) -> Snapshot | None:
        return self._latest

    @property
    def supported(self) -> frozenset[AsusData]:
        return self._supported

    async def start(self) -> None:
        """Open the session, build the router, and try to log in (a poll reports it)."""
        settings = self._settings
        self._quiet_library()
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl_for(settings)),
            trace_configs=[self._tracker.trace_config],
            # also bounds the library's own login, which it shields from our cancel
            timeout=aiohttp.ClientTimeout(total=settings.timeout),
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

    async def _bounded(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """`call()` within ASUS_OTEL_TIMEOUT (and GRACE); past it, a TimeoutError.

        The library swallows a cancellation and carries on: its first connect returns
        False, then it connects again under its own 15 s timeout; a cancelled request
        raises its own error. So one cancel does not end it: it is cancelled until it
        lets go, for at most GRACE seconds, and then left to finish on its own.
        """
        task = asyncio.ensure_future(call())
        try:
            done, _ = await asyncio.wait({task}, timeout=self._settings.timeout)
            if done:
                return task.result()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + GRACE
            while not task.done() and loop.time() < deadline:
                task.cancel()
                await asyncio.wait({task}, timeout=CANCEL_POLL)
        except asyncio.CancelledError:
            task.cancel()
            task.add_done_callback(_discard)
            raise
        # what it raised is ours to report as the timeout, not the library's error
        task.add_done_callback(_discard)
        raise TimeoutError

    async def _login(self) -> None:
        self._login_unreported = True
        try:
            if await self._bounded(self._router.async_connect) is False:
                # what the library's own reads raise when its connect gives up
                raise AsusRouterTimeoutError
            if self._model is None:
                identity = await self._bounded(self._router.async_get_identity)
                self._model = identity.model
        except Exception as exc:  # noqa: BLE001 - a failed login is a failed poll (COL-9)
            self._logged_in = False
            self._login_error = exc
            return
        self._logged_in = True
        self._login_error = None

    async def poll_once(self) -> Snapshot:
        """Read each supported category in turn (COL-4) into a new snapshot."""
        if self._router is None:
            raise RuntimeError("start() first")
        started = self._clock()
        self._last_poll_started = started
        taken_at = datetime.now(UTC)
        readings: dict[AsusData, Any] = {}
        read_at: dict[AsusData, float] = {}
        if not self._logged_in and not self._login_unreported:
            if self._retry_at is not None and self._retry_at - started > CLOCK_SLACK:
                # backing off after a refusal (COL-10): down, and no attempt
                return self._publish(taken_at, readings, read_at)
            await self._login()
        if self._login_unreported:
            self._login_unreported = False
            self._report_login(started)
        if self._logged_in:
            await self._read_all(readings, read_at, started)
        return self._publish(taken_at, readings, read_at)

    def _report_login(self, started: float) -> None:
        if self._login_error is None:
            log.info("logged in")
            self._refusals, self._retry_at, self._failing = 0, None, None
            return
        if self._observer is not None:
            # one failure, not one per category (MET-21)
            kind = error_type(self._login_error)
            _call("the read observer", self._observer.on_login_failed, kind)
        self._login_failed(self._login_error, started)

    def _login_failed(self, exc: BaseException, started: float) -> None:
        """Back off after a refusal (COL-10); log each streak once, by type (COL-11)."""
        kind = error_type(exc)
        if refused(exc):
            self._refusals += 1
            wait = self._settings.interval * 2 ** min(self._refusals - 1, 16)
            self._retry_at = started + min(wait, MAX_BACKOFF)
            streak, level = "refused", logging.ERROR
            reason = _reason(exc)
            line = f"login refused: {kind}" + (f" ({reason.name})" if reason else "")
        else:
            # unreachable, or a certificate: tried again next interval
            self._retry_at = None
            certificate = kind == AsusRouterSSLCertificateError.__name__
            streak, level = kind, logging.ERROR if certificate else logging.WARNING
            line = f"login failed: {kind}"
        log.log(level if streak != self._failing else logging.DEBUG, "%s", line)
        self._failing = streak

    async def _read_all(
        self,
        readings: dict[AsusData, Any],
        read_at: dict[AsusData, float],
        started: float,
    ) -> None:
        unreachable = 0
        for category in [c for c in self._categories if c in self._supported]:
            outcome, reading, exc = await self._read(category)
            retire = outcome is ReadOutcome.UNSUPPORTED and (
                isinstance(exc, AsusRouterNotImplementedError)
                or category not in MAY_BE_EMPTY
            )
            if outcome is ReadOutcome.OK:
                read_at[category] = self._clock()
                if category is AsusData.CLIENTS:
                    # after the freshness check, which compares the library's objects
                    reading = self._client_hold.smooth(reading, read_at[category])
                readings[category] = reading
            elif retire and category in self._unread:
                self._supported -= {category}
                log.info(
                    "%s not supported (group %s); not read again",
                    category.value,
                    self._group_of(category),
                )
            if outcome is ReadOutcome.OK or retire:
                # the start probe ends on an answer, not on an error (COL-8)
                self._unread.discard(category)
            if exc is not None and refused(exc):
                # the library's own re-login was refused: stop before it tries again;
                # a data endpoint's bare non-200 is that read's failure alone
                self._logged_in = False
                self._login_failed(exc, started)
                return
            kind = None if exc is None else error_type(exc)
            unreachable = unreachable + 1 if kind in UNREACHABLE else 0
            if unreachable == UNREACHABLE_READS:
                # the router stopped answering: end the poll rather than wait out every
                # category, and log in again (once, bounded) next poll (COL-9)
                self._logged_in = False
                level = logging.WARNING if kind != self._failing else logging.DEBUG
                log.log(level, "router stopped answering: %s", kind)
                self._failing = kind
                return

    def _group_of(self, category: AsusData) -> str:
        enabled = {"router", *self._settings.categories}
        return ", ".join(
            g for g, cs in GROUPS.items() if g in enabled and category in cs
        )

    def _publish(
        self,
        taken_at: datetime,
        readings: dict[AsusData, Any],
        read_at: dict[AsusData, float],
    ) -> Snapshot:
        snapshot = Snapshot(
            taken_at=taken_at,
            up=bool(readings),  # a category read means a login held this poll
            model=self._model,
            readings=MappingProxyType(readings),
            read_at=MappingProxyType(read_at),
        )
        self._latest = snapshot
        if snapshot.up:
            self._last_success = taken_at
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
        for callback in self._subscribers:
            _call("a snapshot subscriber", callback, snapshot)
        return snapshot

    async def _read(
        self, category: AsusData
    ) -> tuple[ReadOutcome, Any, Exception | None]:
        mark = self._tracker.mark()
        started = self._clock()
        reading: Any = None
        failure: str | None = None
        error: Exception | None = None
        try:
            reading = await self._bounded(
                lambda: self._router.async_get_data(category, force=True)
            )
        except AsusRouterNotImplementedError as exc:
            outcome, error = ReadOutcome.UNSUPPORTED, exc
        except Exception as exc:  # noqa: BLE001 - one category's failure is only its own (COL-6)
            outcome, failure, error = ReadOutcome.ERROR, error_type(exc), exc
        else:
            fresh = self._tracker.fresh_since(mark)
            asked_nothing = self._tracker.mark() == mark
            # the raw object, not a copy: the library hands back that very one when it
            # answers from its state
            repeated = reading is not None and reading is self._last.get(category)
            if reading is not None:
                self._last[category] = reading
            if _empty(reading) and (fresh or asked_nothing):
                # the router, or the library without asking it, has nothing (COL-8)
                outcome = ReadOutcome.UNSUPPORTED
            elif not fresh or repeated:
                outcome, failure = ReadOutcome.ERROR, StaleReadingError.__name__
            else:
                outcome = ReadOutcome.OK
        seconds = self._clock() - started
        if outcome is ReadOutcome.ERROR:
            # the type only: an exception's text can carry what the router sent (COL-11)
            log.warning("%s read failed: %s", category.value, failure)
        if self._observer is not None:
            on_read = self._observer.on_read
            _call("the read observer", on_read, category, outcome, seconds, failure)
        if outcome is not ReadOutcome.OK:
            return outcome, None, error
        return outcome, copy.deepcopy(reading), None

    async def run(self, stop: asyncio.Event) -> None:
        """Poll every interval from the last poll's start (COL-4) until `stop` is set.

        Setting `stop` abandons the poll in progress. A poll that overruns starts the
        next as it ends; polls never overlap.
        """
        if self._router is None and not await _until(stop, self.start()):
            return
        while not stop.is_set():
            if not await _until(stop, self.poll_once()) or stop.is_set():
                return
            assert self._last_poll_started is not None
            wait = self._last_poll_started + self._settings.interval - self._clock()
            if wait > 0 and not await _until(stop, self._sleep(wait)):
                return

    async def close(self) -> None:
        """Log out once (COL-12) and close the session; later calls do nothing."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._router is not None:
                try:
                    await self._bounded(self._router.async_disconnect)
                except Exception as exc:  # noqa: BLE001 - shutdown goes on (RUN-6)
                    log.warning("disconnect failed: %s", error_type(exc))
        finally:
            if self._session is not None:
                await self._session.close()

    def _quiet_library(self) -> None:
        """Route the library's abandoned failures to one line by type (COL-11).

        AsusRouter shields its connect from our cancel and drops it; when it fails
        later, asyncio would print its traceback, host and port included. It fails
        most often as close() shuts the session, and is collected after, so the
        handler stays for the rest of the loop; anything else goes to the one before.
        """
        loop = asyncio.get_running_loop()
        if loop.get_exception_handler() != self._on_loop_exception:
            self._loop_handler = loop.get_exception_handler()
            loop.set_exception_handler(self._on_loop_exception)

    def _on_loop_exception(
        self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        exc = context.get("exception")
        # a dropped future's failure names it "future"; asyncio.run()'s exit, "task"
        future = context.get("future") or context.get("task")
        if exc is not None and _from_library(future):
            log.debug("a library task nobody waited for failed: %s", type(exc).__name__)
        elif self._loop_handler is not None:
            self._loop_handler(loop, context)
        else:
            loop.default_exception_handler(context)
