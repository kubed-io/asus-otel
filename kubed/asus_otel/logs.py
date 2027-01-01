"""What a log line may hold (RUN-5). Where it goes and how it looks is kubed-core's."""

from __future__ import annotations

import logging
import re
from typing import Any

from kubed.core import hold

# their request lines can carry a session token
hold("asusrouter", "aiohttp", "urllib3", at="WARNING")

# the SDK's header parser quotes a header it cannot parse, value and all
HEADER_LOGGER = "opentelemetry.util.re"
HEADER_NAME = re.compile(r"[^=:\s]*")

_make = logging.getLogRecordFactory()


def _record(
    name: str,
    level: int,
    path: str,
    line: int,
    msg: object,
    args: Any,
    exc_info: Any,
    *rest: Any,
    **more: Any,
) -> logging.LogRecord:
    """One line, with an exception named by type and its traceback left out.

    A traceback's frames and an exception's text can carry what the router sent or a
    session token (COL-11). Only the framework's own errors say what they mean. It is
    done where a record is made, before kubed-core masks it: a handler gets no exception
    any more once a secret was found in its text.
    """
    if name == HEADER_LOGGER:
        args = tuple(map(_named, args))
    record = _make(name, level, path, line, msg, args, None, *rest, **more)
    try:
        said = record.getMessage()
    except Exception:  # noqa: BLE001 - kubed-core says what is wrong with the line
        return record
    error = exc_info[1] if exc_info else None
    if error is not None:
        ours = type(error).__module__.startswith("kubed.")
        said = f"{said} ({error if ours else type(error).__name__})"
    record.msg, record.args = " ".join(said.splitlines()), None
    return record


def _named(header: object) -> str:
    """The name of a header. What follows it is often a credential."""
    match = HEADER_NAME.match(header.strip()) if isinstance(header, str) else None
    return f"{match.group() if match else ''} <redacted>".strip()


logging.setLogRecordFactory(_record)
