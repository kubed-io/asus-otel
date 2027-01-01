"""The distribution's shape: the namespace, the package list, the version and the dependencies."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import importlib.util
import sys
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
        "opentelemetry-api",
        "opentelemetry-sdk",
        "opentelemetry-exporter-otlp-json-http",
        "pydantic",
        "pydantic-settings",
        "kubed-core",
        "kubed-http",
    }


def _declared_files() -> set[Path]:
    """Every file the runtime dependencies and the profiles extra install."""
    project = PYPROJECT["project"]
    lines = project["dependencies"] + project["optional-dependencies"]["profiles"]
    files: set[Path] = set()
    for line in lines:
        dist = importlib.metadata.distribution(Requirement(line).name)
        files |= {Path(dist.locate_file(f)).resolve() for f in dist.files or ()}
    return files


def test_every_third_party_import_is_declared():
    """PKG-6: nothing is imported that arrives only transitively."""
    imported: set[str] = set()
    for path in (ROOT / "kubed").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imported.add(node.module)
    third_party = {
        name
        for name in imported
        if name.split(".")[0] not in sys.stdlib_module_names | {"__future__", "kubed"}
    }
    assert third_party  # the walk found the imports
    declared = _declared_files()
    undeclared = set()
    for name in third_party:
        spec = importlib.util.find_spec(name)
        assert spec is not None and spec.origin is not None, name
        if Path(spec.origin).resolve() not in declared:
            undeclared.add(name)
    assert undeclared == set()
