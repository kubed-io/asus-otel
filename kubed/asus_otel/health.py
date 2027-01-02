"""The health endpoints (RUN-4): liveness from the poll loop, readiness from its reads.

`/health` asks whether polls are still starting, never whether they succeed: during a
login backoff (COL-10) the loop keeps polling without logging in, and a liveness restart
would only reset the backoff. `/ready` asks whether the router is being read.
"""

from __future__ import annotations

from aiohttp import web
from kubed.core import Unavailable, service

from kubed.asus_otel.collector import Collector
from kubed.asus_otel.config import Settings

# RUN-4: the loop is alive while a poll started within this many intervals
MISSED_INTERVALS = 3
# RUN-4: not ready while this many polls in a row have read nothing
FAILED_POLLS = 3
# every address: the kubelet probes the pod's own
HOST = "0.0.0.0"
# RUN-6: what a request that has begun gets to finish in
STOP_SECONDS = 0.5


@service
class Probes:
    """The server of both endpoints."""

    def __init__(self, collector: Collector, settings: Settings) -> None:
        self._collector, self._settings = collector, settings
        self.app = web.Application()
        self.app.router.add_get("/health", self._health)
        self.app.router.add_get("/ready", self._ready)
        self._runner = web.AppRunner(
            self.app, access_log=None, shutdown_timeout=STOP_SECONDS
        )

    async def start(self) -> None:
        port = self._settings.health_port
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, HOST, port).start()
        except OSError as error:
            raise Unavailable(f"can't listen on {HOST}:{port}") from error

    async def stop(self) -> None:
        await self._runner.cleanup()

    async def _health(self, _request: web.Request) -> web.Response:
        alive = self._collector.idle <= MISSED_INTERVALS * self._settings.interval
        return self._answer(alive)

    async def _ready(self, _request: web.Request) -> web.Response:
        reading = (
            self._collector.last_success is not None
            and self._collector.consecutive_failures < FAILED_POLLS
        )
        return self._answer(reading)

    def _answer(self, well: bool) -> web.Response:
        last = self._collector.last_success
        return web.json_response(
            {"last_success": None if last is None else last.isoformat()},
            status=200 if well else 503,
        )
