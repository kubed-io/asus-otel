"""The CLI, through its real entry point."""

from __future__ import annotations

from kubed.asus_otel import __version__
from kubed.asus_otel.main import cli


def test_version_flag_prints_the_version(capsys):
    """RUN-3: `asus-otel --version` prints the version and exits 0."""
    assert cli(["--version"]) == 0
    assert capsys.readouterr().out == f"asus-otel {__version__}\n"


def test_bare_command_says_hello(capsys):
    """A bare `asus-otel` prints one line naming itself and its version."""
    assert cli([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert "asus-otel" in lines[0]
    assert __version__ in lines[0]
