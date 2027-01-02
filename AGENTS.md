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
| `kubed/asus_otel/main.py` | `cli()`, the command `run`, and how the container puts the app together |
| `kubed/asus_otel/check.py` | the command `check` (RUN-2) |
| `kubed/asus_otel/config.py` | `Settings` (CFG): the `ASUS_OTEL_*` environment, validated, the password a `SecretStr`; and what the app changes in the framework's settings |
| `kubed/asus_otel/logs.py` | what a log line may hold (RUN-5) |
| `kubed/asus_otel/shutdown.py` | `shut_down()`: the end of `run`, and ten seconds to the exit (RUN-6) |
| `kubed/asus_otel/groups.py` | the metric groups (MET-1) and the router categories each one reads |
| `kubed/asus_otel/collector.py` | `Collector` (COL): the one session, the poll loop, snapshots, failures and backoff |
| `kubed/asus_otel/metrics.py` | the instruments (MET), the helpers events share, and the collector's own instruments |
| `kubed/asus_otel/events.py` | `EventDetector` (EVT): changes between snapshots as log records |
| `kubed/asus_otel/telemetry.py` | the SDK providers, the resource, the OTLP/JSON exporters, Pyroscope, bounded shutdown |
| `kubed/asus_otel/health.py` | `/health` and `/ready` (RUN-4) |
| `tests/` | pytest, with no network; one module per area (`test_collector_*`, `test_metrics_*`, `test_events`, `test_config`, `test_main`, `test_health`, `test_telemetry`) |
| `tests/test_packaging.py`, `tests/test_spec.py` | the namespace and dependency rules (PKG, REPO-16); the spec's ids are unique and every cited id exists |
| `tests/fake_router.py`, `tests/fixtures/` | the router seam: a fake `AsusRouter` answering from scrubbed, synthetic fixtures |
| `scripts/requirements.py` | prints pyproject.toml's requirement list for the image's dependency layer |
| `scripts/fixtures.py` | records scrubbed fixtures from a router (`record <dir>`), and the JSON form they are stored in |
| `docs/superpowers/specs/` | the spec, one file per area |
| `docs/superpowers/plans/` | the dated designs and plans, each with a History header |
| `.github/workflows/` | CI: `pr.yml` and the checks it calls, the scanners, the image, publishing, the agents |
| `.github/` | dependabot, zizmor, CODEOWNERS, assign, `copilot-instructions.md` and the path-scoped `instructions/` |
| `Dockerfile` | the image: a builder stage and a slim runner that receives only `/opt/venv` |
| `docker-compose.yaml` | the image's bake definition (tags, platforms, cache), which CI builds |
| `pyproject.toml` | the package, its dependencies and extras, pytest and ruff |
| `renovate.json`, `.hadolint.yaml`, `.dockerignore` | Renovate's rules, hadolint's waivers with reasons, the build context |
| `AGENTS.md`, `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `LICENSE`, `.gitignore`, `.gitattributes` | this file, the advertisement, the contributor loop, the release notes, MIT, ignores, the changelog's union merge |

## Non-negotiables

- **The collector only reads.** On `AsusRouter`, only `async_connect`, `async_get_identity`,
  `async_get_data` and `async_disconnect` are called: no action, setting, service or reboot.
- **The runtime dependencies are exactly PKG-6's table**: `asusrouter`, `aiohttp`,
  `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-json-http` and
  `kubed-core`, with `pyroscope-io` in the `profiles` extra. Nothing
  else is imported at runtime but the standard library, and nothing that only arrives transitively.
- **Every setting of our own is `ASUS_OTEL_*`.** Those that kubed-core brings beside them
  keep their names, such as `LOG_FORMAT`. OpenTelemetry reads only its own `OTEL_*` variables; asus-otel
  gives none of them a second name.
- **No test reaches a network.** Tests cut at two seams only: a fake router answering from
  fixtures, and the OpenTelemetry SDK's in-memory reader and exporter. Every behaviour test drives
  the real `Collector` between them.
- **`requires-python = ">=3.11"`**, and the image runs 3.15. Avoid 3.12+ syntax.
- **Public repository.** The maintainer is Dr K. No real host, address, personal name, email,
  credential or 1Password reference in a file, a commit message or a PR. Examples use
  `router.example.com`, `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, `2001:db8::/32` and
  MACs starting `02:`. `CODEOWNERS` is the one place a handle lives.
- **Router credentials are never written down.** Production mounts a Secret file and points
  `ASUS_OTEL_PASSWORD_FILE` at it (CFG-3). In local development, the convention is a secret
  manager's run wrapper that injects the `ASUS_OTEL_*` variables from references kept outside the
  repository, so the value never lands in a file, a shell history or a transcript. Nothing prints,
  logs or reads them back: no `env`, `set -x`, secret-manager read, or echo of an
  `ASUS_OTEL_PASSWORD*` value.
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

- Nothing stops what `run` started but `shut_down()`: kubed-core stops and closes nothing. What is
  new gets its line there.
- The poll loop is no `@worker(every=...)`: that one logs an error that nobody foresaw and goes on,
  and here it ends the process with 1.
- `run` says `this.stop()` before it shuts down. Without it the first signal cancels whatever a
  command is at, so one that comes after an error would cut off the logout and the flush.
- A test hands its fakes to the container, `app.container.provide(type[AsusRouter], fake)`, and runs
  `cli()`.
- `async_get_data` is always called with `force=True`: without it the library may answer from its
  own cache, and a stale reading must never look live.
- Only COL-2's four reads are ever called on `AsusRouter`, whatever a feature seems to need.
- No secret and no raw router reading is ever written to disk: not a password, a session token, a
  request dump or an unscrubbed response.
- Every committed fixture passes through asus-otel's own scrubber, and is read by hand before it
  is committed.
- Staleness is judged on the raw object the library returned: a read whose result `is` last poll's
  object is stale (COL-13). Never compare snapshot copies for this, and never read a private
  attribute of the library.
- A `Snapshot` holds deep copies of the readings. The library edits the previous reading's nested
  dicts in place, so a shared reference would make every comparison, such as reboot detection,
  compare a reading with itself.
- A reboot is detected from the uptime and asus-otel's own monotonic clock, never the router's
  clock, which steps on NTP and starts years behind after a boot (EVT-6).
- `error.type` is the class name of the innermost `AsusRouterError` found by walking `__cause__`
  and `__context__`, because the library wraps its own failures. A refused login is an
  `AsusRouterAccessError` whose innermost cause is not a certificate error; a certificate failure
  never backs off like a bad password. The library's reason must be `CREDENTIALS`, `TRY_AGAIN` or
  `CAPTCHA` to count as a refusal, at login and inside a read alike (one `refused()`), so a 403 or
  5xx never backs off or churns the login (COL-10).
- A failed login is one observation (`asus.category="login"`), not one per category, and an empty
  `speedtest_result` is never an error: `asus.poll.errors` counts failures only.
- The loop exception handler is installed for the library's own noise only (its shielded background
  tasks name the host in "never retrieved" messages). It must never swallow another task's error.
- Events and metrics derive WAN, port, VPN and client state through the same helpers in
  `metrics.py`. Never add a second parse of a reading for an event.
- A poll's reads are bounded by `ASUS_OTEL_TIMEOUT` plus a one-second grace, because the library
  can swallow a cancellation; the collector's `ClientSession` carries the same total timeout so the
  library's background re-login is bounded too.
- A poll gives up on the router after two reads in a row that never reached it (`error_type()` is
  `AsusRouterConnectionError`, `AsusRouterTimeoutError` or `TimeoutError`): it drops the login, and
  the next poll makes one bounded login before reading. One slow category between answers never
  ends a poll, and `up` keeps its meaning, a category was read (COL-9).
- Shutdown is bounded at ten seconds (RUN-6): every step runs in a daemon thread with the time
  left, the logger provider flushes before the meter provider, and a timer calls `os._exit(0)`
  at the deadline. New teardown work goes inside that budget, never after it.
- Providers are built by hand and handed around; there is no global provider and no
  `set_meter_provider`. Both providers have `shutdown_on_exit=False` so only our shutdown runs.
- The SDK's `opentelemetry.util.re` logger echoes a malformed `OTEL_EXPORTER_OTLP_HEADERS` entry
  verbatim, often a credential; `logs.py` keeps the header's name and redacts the rest.
  Keep that when touching logging setup (RUN-5).
- A boolean or info gauge has no unit (`""`), so Prometheus adds no `_ratio` to its name; only a
  true ratio such as `system.cpu.utilization` takes `1`. A unit change renames a series that
  dashboards query, so it is a breaking change (MET-3).
- The asusrouter, aiohttp and urllib3 loggers stay at `WARNING`: their request lines can carry a
  session token. A logged error names its type, never its message body or traceback.
- A fixture's synthetic files (`sysinfo.json`, `speedtest_result.json`) are written by hand: a
  stock firmware answers both with nothing, so a recording must never overwrite them.
- Router credentials are never read back, even to debug: the password is a `SecretStr` and a
  settings error names the variable, never its value.
