"""What a log line may hold (RUN-5). Where it goes and how it looks is kubed-core's."""

from __future__ import annotations

import logging
import re
from typing import Any

from kubed.core import KubedError, hold

# their request lines can carry a session token
hold("asusrouter", "aiohttp", "urllib3", at="WARNING")

# the SDK's header parser quotes a header it cannot parse, value and all
HEADER_LOGGER = "opentelemetry.util.re"
HEADER_NAME = re.compile(r"[^=:\s]*")

_make = logging.getLogRecordFactory()


def _record(*given: Any, **more: Any) -> logging.LogRecord:
    """One line, with an exception named by type and its traceback left out.

    A traceback's frames and an exception's text can carry what the router sent or a
    session token (COL-11). Only the framework's own errors say what they mean.
    """
    record = _make(*given, **more)
    error = record.exc_info[1] if record.exc_info else None
    record.exc_info = None
    if record.name == HEADER_LOGGER and record.args:
        record.args = tuple(_header_name(str(each)) for each in record.args)
    try:
        said = record.getMessage()
    except Exception:  # noqa: BLE001 - kubed-core says what is wrong with the line
        return record
    if error is not None:
        ours = isinstance(error, KubedError)
        said += f" ({error if ours else type(error).__name__})"
    record.msg, record.args = " ".join(said.splitlines()), None
    return record


def _header_name(header: str) -> str:
    """What follows the name is often a credential."""
    name = HEADER_NAME.match(header.strip())
    return f"{name.group() if name else ''} <redacted>".strip()


logging.setLogRecordFactory(_record)
