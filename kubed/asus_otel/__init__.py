"""asus-otel: an ASUS router's state as OpenTelemetry metrics and log events."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("kubed-asus-otel")
except PackageNotFoundError:
    # A source tree that was never installed has no distribution to ask.
    __version__ = "0.0.0"

__all__ = ["__version__"]
