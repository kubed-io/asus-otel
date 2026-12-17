"""The health endpoints (RUN-4): liveness from the poll loop, readiness from its reads.

`/health` asks whether polls are still starting, never whether they succeed: during a
login backoff (COL-10) the loop keeps polling without logging in, and a liveness restart
would only reset the backoff. `/ready` asks whether the router is being read.
"""

from __future__ import annotations

from collections.abc import Callable

from aiohttp import web

from kubed.asus_otel.collector import Collector

# RUN-4: the loop is alive while a poll started within this many intervals
MISSED_INTERVALS = 3
# RUN-4: not ready while this many polls in a row have read nothing
FAILED_POLLS = 3


def make_app(
    collector: Collector, interval: float, clock: Callable[[], float]
) -> web.Application:
    """The `/health` and `/ready` routes over `collector`.

    `clock` is the collector's monotonic clock, which `last_poll_started` reads.
    """
    created = clock()

    def body(status: int) -> web.Response:
        last = collector.last_success
        return web.json_response(
            {"last_success": None if last is None else last.isoformat()},
            status=status,
        )

    async def health(_request: web.Request) -> web.Response:
        # before the first poll, the time since start: the first login is in progress
        started = collector.last_poll_started
        since = clock() - (created if started is None else started)
        return body(200 if since <= MISSED_INTERVALS * interval else 503)

    async def ready(_request: web.Request) -> web.Response:
        reading = (
            collector.last_success is not None
            and collector.consecutive_failures < FAILED_POLLS
        )
        return body(200 if reading else 503)

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/ready", ready)
    return app
