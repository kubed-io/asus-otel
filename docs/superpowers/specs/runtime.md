# Runtime

The process and the image it ships in: the CLI's commands, the health endpoints, logging, and
shutdown. This area covers `kubed.asus_otel.main`, `check`, `health`, `logs` and `shutdown`, and
the `Dockerfile`. The app, its commands, its logging and its server are [kubed-core][kumiki]'s and
kubed-http's.

## Use cases

- Kubernetes starts the image, probes `/ready` until the first poll succeeds, and restarts the pod
  if `/health` stops answering.
- Someone runs `asus-otel check` against a new router to see each category's reading and which ones
  the model lacks, before deploying anything.

## The CLI

**RUN-1.** `asus-otel run`, which is also what a bare `asus-otel` does, starts the poll
loop, the exporters and the health endpoint, and runs until it is signalled.

**RUN-2.** `asus-otel check` logs in, reads every category once, prints each group's
readings and its supported or unsupported status to stdout, logs out, and exits 0 when the login
succeeded. It exports nothing and needs no OTLP endpoint. Its output passes through the same
redaction as the logs (COL-11): no password and no session token.

**RUN-3.** `asus-otel --version` prints the version (PKG-3). `--help` lists the commands and every
setting. A word that is no command exits 2.

## Health

**RUN-4.** `run` serves HTTP on `ASUS_OTEL_HEALTH_PORT` (CFG-10). `GET /health` answers
200 while the poll loop is alive: it has started a poll within the last three intervals.
`GET /ready` answers 200 once a poll has succeeded, logging in and reading at least one category,
and 503 while three consecutive polls have failed. Before the first poll has started, `/health`
counts the three intervals from the process's start. `/health` never asks whether polls succeed:
during a login backoff (COL-10) polls keep starting without logging in, and a restart would only
begin the backoff again. Both answer with a short JSON body naming the time of the last successful
poll, and never anything from the router's data. Neither asks who is asking. `GET /started` is
kubed-http's own: 200 once the poll loop runs.

## Logging

**RUN-5.** The process logs one line per record to stderr, at `ASUS_OTEL_LOG_LEVEL`
(CFG-10), so stdout is only what a command prints. The asusrouter, aiohttp and urllib3 loggers are held at `WARNING` so their request lines,
which can carry a session token, never appear. A record with an exception names its type, never
its traceback; an error of the framework's own says what it means. The OpenTelemetry SDK's warning about a malformed `OTEL_EXPORTER_OTLP_HEADERS` entry
keeps the header's name and redacts the rest, which is often a credential.

## Shutdown

**RUN-6.** On SIGTERM or SIGINT the process abandons the poll in progress rather than
wait for it, disconnects from the router (COL-12), flushes the metric reader and the logger provider
once, and exits 0, within ten seconds of the signal. The logout gets at most two seconds of the ten;
the logger provider is flushed before the metric reader, and each takes what is left. A step that
overruns is left behind, so a collector that never answers costs the flush, never the exit. The
deadline holds past `run` too: a watchdog armed at the signal ends the process with 0 at the
deadline if the interpreter's own teardown, such as a name lookup still running, outlasts it.
A second signal ends the process at once, with 128 and the signal's number.

## The image

**RUN-7.** The `Dockerfile` has hotline's two stages: a `builder` on
`python:${PY_VERSION}` that installs the dependencies from a list `scripts/requirements.py`
generates out of `pyproject.toml`, with the `profiles` extra, before copying the source, then
installs the package with `.git`
present for setuptools_scm and uninstalls pip; and a `runner` on `python:${PY_VERSION}-slim` that
receives only `/opt/venv`.

**RUN-8.** The runner stage fails the build unless
`python -c "import pyroscope; from kubed.asus_otel.main import cli"` succeeds on `-slim`, since
pyroscope-io ships a native library that only the slim image can prove loads. It runs as
`USER 65534`, exposes `8000`, and its entrypoint is `asus-otel`.

**RUN-9.** The image builds for `linux/amd64` and `linux/arm64` (REPO-11).

[kumiki]: https://github.com/kubed-io/kumiki
