# AGENTS.md

Agent context for `asus-otel`. Read this before working in this repo.

A Python application, the distribution `kubed-asus-otel` imported as `kubed.asus_otel`, with the
console script `asus-otel`. It polls one stock-firmware ASUS router through the AsusRouter library
and reports its state as OpenTelemetry metrics and its changes as OpenTelemetry log events, over
OTLP/JSON. It ships as the multi-architecture image `kubed/asus-otel`; nothing goes to PyPI.

## Read first

- **[The spec](docs/superpowers/specs/Specification.md)** is what the project promises, as numbered
  requirements, one file per area. A behaviour change edits it in the same change.
- **[CONTRIBUTING.md](CONTRIBUTING.md)** is the loop: setup, what CI runs and under which check
  names, how the changelog is written.
- **[README.md](README.md)** advertises. It explains nothing.

## Layout

| Path | What it is |
| --- | --- |
| `kubed/asus_otel/` | the package; `kubed/` is a namespace with no `__init__.py` |
| `kubed/asus_otel/__init__.py` | `__version__`, the installed distribution's version |
| `kubed/asus_otel/main.py` | the `asus-otel` command, `cli()` |
| `tests/` | pytest, with no network |
| `tests/fake_router.py`, `tests/fixtures/` | the router seam: a fake `AsusRouter` answering from scrubbed, synthetic fixtures |
| `scripts/requirements.py` | prints pyproject.toml's requirement list for the image's dependency layer |
| `scripts/fixtures.py` | records scrubbed fixtures from a router (`record <dir>`), and the JSON form they are stored in |
| `docs/superpowers/specs/` | the spec, one file per area |
| `docs/superpowers/plans/` | the dated designs and plans, each with a History header |
| `.github/workflows/` | CI: `pr.yml` and the checks it calls, the scanners, the image, publishing, the agents |
| `.github/` | dependabot, zizmor, CODEOWNERS, assign, and the review instructions |
| `Dockerfile` | the image: a builder stage and a slim runner that receives only `/opt/venv` |
| `docker-compose.yaml` | the image's bake definition (tags, platforms, cache), which CI builds |
| `pyproject.toml` | the package, its dependencies and extras, pytest and ruff |
| `renovate.json`, `.hadolint.yaml`, `.dockerignore` | Renovate's rules, hadolint's waivers with reasons, the build context |
| `AGENTS.md`, `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `LICENSE`, `.gitignore`, `.gitattributes` | this file, the advertisement, the contributor loop, the release notes, MIT, ignores, the changelog's union merge |

## Non-negotiables

- **The collector only reads.** On `AsusRouter`, only `async_connect`, `async_get_identity`,
  `async_get_data` and `async_disconnect` are called: no action, setting, service or reboot.
- **The runtime dependencies are exactly PKG-6's table**: `asusrouter`, `aiohttp`,
  `opentelemetry-sdk`, `opentelemetry-exporter-otlp-json-http` and `pydantic-settings`, with
  `pyroscope-io` in the `profiles` extra. Nothing else is imported at runtime but the standard
  library, and nothing that only arrives transitively.
- **Every setting is `ASUS_OTEL_*`.** OpenTelemetry reads only its own `OTEL_*` variables; asus-otel
  gives none of them a second name.
- **No test reaches a network.** Tests cut at two seams only: a fake router answering from
  fixtures, and the OpenTelemetry SDK's in-memory reader and exporter. Every behaviour test drives
  the real `Collector` between them.
- **`requires-python = ">=3.11"`**, and the image runs 3.15. Avoid 3.12+ syntax.
- **Public repository.** The maintainer is Dr K. No real host, address, personal name, email,
  credential or 1Password reference in a file, a commit message or a PR. Examples use
  `router.example.com`, `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, `2001:db8::/32` and
  MACs starting `02:`. `CODEOWNERS` is the one place a handle lives.
- **Router credentials reach a process only through `op run --env-file <file>`**, the file holding
  `op://` references and living outside the repository. Nothing prints, logs or reads them back:
  no `env`, `set -x`, `op read`, or echo of an `ASUS_OTEL_PASSWORD*` value.
- **The changelog is the release notes.** One short line per entry under `[Unreleased]`, internal
  work takes the `no changelog` label, and versions come from git tags. Full rules in
  [CONTRIBUTING.md](CONTRIBUTING.md#the-changelog).
- Commits are signed. `.github/zizmor.yml` and `.hadolint.yaml` record *why* each relaxed rule is
  relaxed; an ignore without a reason does not belong there.
- Look up an action's newest major live before any `uses:`, pin `kubed-io/*` and `duplocloud/*`
  to `@main`, and use the `ubuntu-26.04` runner, never `ubuntu-latest`.

## Verify a change

```sh
uv venv && uv pip install -e ".[test,profiles]"
.venv/bin/pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
uvx zizmor .github/
```

The image builds in CI only (`image.yml`); there is no local Docker daemon to build it with.

## Learned invariants

- `async_get_data` is always called with `force=True`: without it the library may answer from its
  own cache, and a stale reading must never look live.
- Only COL-2's four reads are ever called on `AsusRouter`, whatever a feature seems to need.
- No secret and no raw router reading is ever written to disk: not a password, a session token, a
  request dump or an unscrubbed response.
- Every committed fixture passes through asus-otel's own scrubber, and is read by hand before it
  is committed.
