"""The health endpoints (RUN-4): liveness from the poll loop, readiness from its reads.

`/health` asks whether polls are still starting, never whether they succeed: during a
login backoff (COL-10) the loop keeps polling without logging in, and a liveness restart
would only reset the backoff. `/ready` asks whether the router is being read.
"""

from __future__ import annotations

from typing import Any

from kubed.core import public
from kubed.http import api

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.config import SETTINGS

# RUN-4: the loop is alive while a poll started within this many intervals
MISSED_INTERVALS = 3
# RUN-4: not ready while this many polls in a row have read nothing
FAILED_POLLS = 3


@api.get("/health")
@public
async def health(collector: Collector, settings: SETTINGS) -> Any:
    return _answer(collector, collector.idle <= MISSED_INTERVALS * settings.interval)


@api.get("/ready")
@public
async def ready(collector: Collector) -> Any:
    reading = (
        collector.last_success is not None
        and collector.consecutive_failures < FAILED_POLLS
    )
    return _answer(collector, reading)


def _answer(collector: Collector, well: bool) -> Any:
    # here, as no other command serves, and importing it takes longer than the rest
    from fastapi.responses import JSONResponse

    last = collector.last_success
    body = {"last_success": None if last is None else last.isoformat()}
    return JSONResponse(body, 200 if well else 503)
