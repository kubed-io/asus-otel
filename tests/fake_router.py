"""The router seam (REPO-14): a stand-in for `asusrouter.AsusRouter` answering from fixtures.

It offers COL-2's four reads and nothing else; any other attribute fails the test (REPO-17).
Each call takes the first queued `Step` for its method (and category), or answers normally.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from asusrouter import AsusData, AsusRouter
from asusrouter.error import (
    AsusRouterAccessError,
    AsusRouterConnectionError,
    AsusRouterSSLCertificateError,
    AsusRouterTimeoutError,
)
from asusrouter.modules.identity import AsusDevice

from kubed.asus_otel.collector import ReadOutcome
from scripts.fixtures import from_json

FIXTURES = Path(__file__).parent / "fixtures"
READS = ("async_connect", "async_get_identity", "async_get_data", "async_disconnect")

Outcome = Literal["ok", "cached", "empty", "error", "repeat"]


def fixtures() -> dict[AsusData, Any]:
    """Every committed category fixture, as the library's own types."""
    return {
        AsusData(path.stem): from_json(json.loads(path.read_text()))
        for path in sorted(FIXTURES.glob("*.json"))
        if path.stem != "identity"
    }


def identity() -> AsusDevice:
    """The committed identity, what `async_get_identity` answers by default."""
    return from_json(json.loads((FIXTURES / "identity.json").read_text()))


@dataclass(frozen=True)
class Step:
    """One queued call's behaviour.

    - ``ok``: answer as usual (a read returns a fresh copy of its fixture).
    - ``cached``: a read returns the value it returned last, with no request.
    - ``empty``: a read returns ``{}``.
    - ``repeat``: a read returns the very object it returned last, after a request that
      ended 200: the library's state after an unparseable body or a broken read
      (``ok`` when it has returned nothing yet).
    - ``error``: raise ``error`` (default ``AsusRouterConnectionError``), shaped as the
      library raises it: a certificate failure at login is an ``AsusRouterAccessError``
      caused by the ``AsusRouterSSLCertificateError``.

    ``category`` narrows an ``async_get_data`` step to one category (``None``: any). ``delay``
    seconds pass (``asyncio.sleep``) before the step acts. A cancellation during the delay is
    handled the way the library handles it: ``async_connect`` swallows it and connects again
    (`AsusRouter.async_connect` does, after `async_init_connection`'s attempt gives up), for
    another ``delay``, and returns ``False`` when that is cancelled too; any other read's
    request raises ``AsusRouterTimeoutError`` from it.
    """

    method: str
    category: AsusData | None = None
    outcome: Outcome = "ok"
    error: BaseException | None = None
    delay: float = 0.0

    def __post_init__(self) -> None:
        if self.method not in READS:
            raise ValueError(f"COL-2: {self.method}")
        reads = ("cached", "empty", "repeat")
        if self.outcome in reads and self.method != "async_get_data":
            raise ValueError(f"{self.outcome} is a read's outcome, not {self.method}'s")


class FakeAsusRouter:
    """Answers COL-2's reads from `fixtures`; records every call in `calls`.

    Each request an `async_get_data` would have made is reported: the status (200) of one
    that ended, or ``None`` for one that raised. A ``cached`` read makes none. `on_request`,
    when set, hears it; otherwise it goes through the trace configs of the `session` the
    fake was handed, as the library's requests do.
    """

    def __init__(
        self,
        fixtures: Mapping[AsusData, Any],
        *,
        script: Iterable[Step] = (),
        device: AsusDevice | None = None,
        **router_kwargs: Any,
    ) -> None:
        # AsusRouter's own keywords only: a misspelt one is a TypeError here as there
        inspect.signature(AsusRouter).bind_partial(**router_kwargs)
        assert router_kwargs.get("dumpback") is None, (
            "dumpback: a raw reading never leaves the process"
        )
        self.init_kwargs: dict[str, Any] = router_kwargs
        self.fixtures = dict(fixtures)
        self.device = device if device is not None else identity()
        self.script: list[Step] = list(script)
        self.calls: list[tuple[Any, ...]] = []
        self.on_request: Callable[[int | None], None] | None = None
        self._last: dict[AsusData, Any] = {}

    def __getattr__(self, name: str) -> Any:
        # only reached for what is not defined above: anything else on AsusRouter, or its privates
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        raise AssertionError(f"COL-2: {name}")

    async def _step(
        self, method: str, category: AsusData | None = None
    ) -> Outcome | None:
        """The step's outcome, or ``None`` for a connect that gave up (returns False)."""
        for i, step in enumerate(self.script):
            if step.method == method and step.category in (None, category):
                del self.script[i]
                break
        else:
            return "ok"
        if step.delay:
            attempts = 2 if method == "async_connect" else 1
            for _ in range(attempts):
                try:
                    await asyncio.sleep(step.delay)
                    break
                except asyncio.CancelledError as exc:
                    if method != "async_connect":
                        await self._request_failed(method)
                        raise AsusRouterTimeoutError("synthetic: cancelled") from exc
            else:
                return None  # connection.py: a cancelled connect returns False
        if step.outcome == "error":
            await self._request_failed(method)
            error = step.error or AsusRouterConnectionError("synthetic failure")
            if method == "async_connect" and isinstance(
                error, AsusRouterSSLCertificateError
            ):
                raise AsusRouterAccessError("synthetic: login failed") from error
            raise error
        return step.outcome

    async def _request_failed(self, method: str) -> None:
        if method == "async_get_data":
            await self._requested(None)

    async def _requested(self, status: int | None) -> None:
        if self.on_request is not None:
            self.on_request(status)
            return
        session = self.init_kwargs.get("session")
        if session is None:
            return
        for config in session.trace_configs:
            if status is None:
                await config.on_request_exception.send(
                    session, SimpleNamespace(), SimpleNamespace()
                )
            else:
                params = SimpleNamespace(response=SimpleNamespace(status=status))
                await config.on_request_end.send(session, SimpleNamespace(), params)

    async def async_connect(self) -> bool:
        self.calls.append(("async_connect",))
        return await self._step("async_connect") is not None

    async def async_get_identity(self, force: bool = False) -> AsusDevice:
        self.calls.append(("async_get_identity", force))
        await self._step("async_get_identity")
        return copy.deepcopy(self.device)

    async def async_get_data(self, datatype: AsusData, force: bool = False) -> Any:
        self.calls.append(("async_get_data", datatype, force))
        outcome = await self._step("async_get_data", datatype)
        if outcome == "repeat" and datatype in self._last:
            await self._requested(200)
            return self._last[datatype]
        if outcome == "cached":
            if datatype not in self._last:
                self._last[datatype] = copy.deepcopy(self._fixture(datatype))
            return self._last[datatype]
        value = {} if outcome == "empty" else copy.deepcopy(self._fixture(datatype))
        await self._requested(200)
        self._last[datatype] = value
        return value

    async def async_disconnect(self) -> bool:
        self.calls.append(("async_disconnect",))
        await self._step("async_disconnect")
        return True

    def _fixture(self, datatype: AsusData) -> Any:
        if datatype not in self.fixtures:
            raise AssertionError(f"no fixture for {datatype}")
        return self.fixtures[datatype]


class Reads:
    """A ReadObserver that keeps what it saw."""

    def __init__(self) -> None:
        self.seen: list[tuple[AsusData, ReadOutcome, float, str | None]] = []
        self.login_failures: list[str] = []

    def on_read(
        self,
        category: AsusData,
        outcome: ReadOutcome,
        seconds: float,
        error_type: str | None,
    ) -> None:
        self.seen.append((category, outcome, seconds, error_type))

    def on_login_failed(self, error_type: str) -> None:
        self.login_failures.append(error_type)

    def outcomes(self) -> dict[AsusData, tuple[ReadOutcome, str | None]]:
        return {c: (o, e) for c, o, _, e in self.seen}
