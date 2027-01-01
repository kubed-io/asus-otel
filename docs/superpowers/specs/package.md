# Package

The distribution: its names, the namespace it lives in, the Python range, what it depends on, and
how a version is made and published.

## Use cases

- Dr K runs the published image beside a stock-firmware ASUS router and sees its state in Grafana.
- Someone runs the image's `asus-otel check` against their own router to see what it would report,
  without an OpenTelemetry backend.

## Names

**PKG-1.** The distribution is `kubed-asus-otel`, imported as `kubed.asus_otel`. The
console script is `asus-otel`, the image is `kubed/asus-otel`, and the repository is
`kubed-io/asus-otel`.

**PKG-2.** `kubed/` is a PEP 420 namespace package and has no `__init__.py`, so
`kubed.asus_otel` installs beside `kubed.mcp`, `kubed.hotline` and the other kubed-io packages.
Every package under `kubed/asus_otel` is listed by name in `[tool.setuptools].packages`; `kubed`
itself never is.

**PKG-3.** `kubed.asus_otel.__version__` is the installed distribution's version.

## Python

**PKG-4.** `requires-python` is `>=3.11`, the floor AsusRouter sets. The classifiers
name one minor version per interpreter CI sweeps (REPO-9), and no bare `Python :: 3` stands alone.

**PKG-5.** The image runs the newest interpreter in that range (RUN-1). A Renovate rule
holds an interpreter only when a runtime dependency cannot install on the next one, and its
description names the dependency and the condition for lifting the hold.

## Dependencies

**PKG-6.** The runtime dependencies are:

| Dependency | Range | For |
|---|---|---|
| `asusrouter` | `>=1.21.4,<2` | Reading the router's web API (COL-1) |
| `aiohttp` | `>=3.14,<4` | The router's session (COL-13, COL-14) |
| `opentelemetry-api` | `>=1.46.1,<2` | The meter and logger interfaces the code uses |
| `opentelemetry-sdk` | `>=1.46.1,<2` | Meters, the logger provider, resources |
| `opentelemetry-exporter-otlp-json-http` | `>=0.67b1,<1` | OTLP/JSON over HTTP (CFG-9) |
| `pydantic` | `>=2.12,<3` | The settings' field types and validators (CFG-1) |
| `kubed-core` | the branch `alpha` | The app, its commands, settings, logging and workers |
| `kubed-http` | the branch `alpha` | The server of the health endpoint (RUN-4) |
| `fastapi` | `>=0.169,<1` | The answers of the health endpoint (RUN-4) |

Each floor is the version the code is written and tested against, and each ceiling is the next
major. `kubed-core` and `kubed-http` come from git until they are published, by
`[tool.uv.sources]`, which only uv reads. `aiohttp`, `opentelemetry-api`, `pydantic` and `fastapi` arrive with another row too; each is named
because the code imports it. No other runtime dependency is added without a row here, and none is
imported that arrives only transitively.

**PKG-12.** OpenTelemetry is configured by hand with the SDK's own classes: no
`opentelemetry-distro`, no `opentelemetry-instrumentation-*` package and no auto-instrumentation.
The SDK's exporters read the standard `OTEL_EXPORTER_OTLP_*` variables themselves (CFG-2). The
exporter is the OTLP/JSON one, which needs no protobuf and sends over urllib3, already in the
tree. It pins the SDK to its own release (`~=1.46.1` for 0.67b1), so a Renovate group moves every
`opentelemetry-*` dependency in one change.

**PKG-7.** The optional dependency groups are `profiles` (PKG-8), `test` (pytest,
pytest-asyncio, ruff, packaging, pyyaml) and `build` (setuptools_scm, build, wheel, twine), as in
the other kubed-io Python repositories.

**PKG-8.** Profiles go to Pyroscope through `pyroscope-io>=2.0.1,<3`, in the
`profiles` extra. The image installs the extra (RUN-7) and a plain install does not, so the
package imports and runs without it. There are no traces, so there is no `pyroscope-otel`.

## Versions and releases

**PKG-9.** The version comes from git tags through `setuptools_scm`; nothing in the
tree states it.

**PKG-10.** *(proposed)* `CHANGELOG.md` is the release notes. `publish.yml` hands its
`[Unreleased]` section to `duplocloud/version-bump`, which tags the version and publishes the
section to the GitHub Release, then builds and pushes the image for that tag (REPO-11). Nothing is
published to PyPI.

**PKG-11.** The license is MIT, and the authors and maintainers in `pyproject.toml`
are `kubed-io`.
