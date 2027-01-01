"""Ten seconds from the signal to the exit (RUN-6), whatever still runs then."""

from __future__ import annotations

import atexit
import contextlib
import os
import sys
import threading
import time

from kubed.core import Draining, hook

SHUTDOWN_SECONDS = 10.0


class Deadline:
    """From `begin` on, a daemon timer ends the process with 0 at the deadline.

    The command ends within it, but the interpreter then joins the default executor
    (unbounded), where a stalled name lookup can sit. A process that exits first cancels
    the timer.
    """

    def __init__(self) -> None:
        self._began: float | None = None
        self._timer: threading.Timer | None = None

    def begin(self) -> None:
        """The first call wins."""
        if self._began is not None:
            return
        self._began = time.monotonic()
        self._timer = threading.Timer(SHUTDOWN_SECONDS, self._expire)
        self._timer.daemon = True
        self._timer.start()
        atexit.register(self.cancel)

    def spent(self) -> float:
        return 0.0 if self._began is None else time.monotonic() - self._began

    def left(self) -> float:
        return max(0.0, SHUTDOWN_SECONDS - self.spent())

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    @staticmethod
    def _expire() -> None:
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        with contextlib.suppress(OSError):
            os.write(2, b"asus-otel: exiting at the shutdown deadline\n")
        os._exit(0)


@hook(Draining)
def told_to_stop(deadline: Deadline) -> None:
    deadline.begin()
