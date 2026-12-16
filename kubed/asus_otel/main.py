"""The `asus-otel` command: the console script's entry point."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from kubed.asus_otel import __version__

PROG = "asus-otel"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Report an ASUS router's state as OpenTelemetry.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    return parser


def cli(argv: Sequence[str] | None = None) -> int:
    """Run the command with ``argv`` (the process's own when None).

    Returns the exit code, which the console script hands to ``sys.exit``.
    """
    try:
        _parser().parse_args(argv)
    except SystemExit as stop:
        # argparse exits after --version and --help (0) and on a usage error (2).
        return stop.code if isinstance(stop.code, int) else 1
    print(f"{PROG} {__version__}: hello, router.")
    return 0
