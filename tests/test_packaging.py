"""The distribution's shape: the namespace, the package list, the version and the dependencies."""

from __future__ import annotations

import importlib
import importlib.metadata
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_kubed_is_a_namespace_package():
    """PKG-2: `kubed/` has no __init__.py, so other kubed.* distributions install beside it."""
    assert not (ROOT / "kubed" / "__init__.py").exists()
    kubed = importlib.import_module("kubed")
    assert getattr(kubed, "__file__", None) is None, (
        "kubed imports as a regular package"
    )


def test_every_package_is_listed():
    """PKG-2: every package under kubed/asus_otel is in [tool.setuptools].packages, and only those."""
    found = {
        ".".join(init.parent.relative_to(ROOT).parts)
        for init in (ROOT / "kubed" / "asus_otel").rglob("__init__.py")
    }
    assert set(PYPROJECT["tool"]["setuptools"]["packages"]) == found


def test_version_is_the_installed_one():
    """PKG-3: __version__ is the installed distribution's version."""
    package = importlib.import_module("kubed.asus_otel")
    assert package.__version__ == importlib.metadata.version("kubed-asus-otel")


def test_runtime_dependencies_match_the_spec():
    """PKG-6: the runtime dependencies are exactly the spec's table."""
    names = {Requirement(line).name for line in PYPROJECT["project"]["dependencies"]}
    assert names == {
        "asusrouter",
        "aiohttp",
        "opentelemetry-sdk",
        "opentelemetry-exporter-otlp-json-http",
        "pydantic-settings",
    }
