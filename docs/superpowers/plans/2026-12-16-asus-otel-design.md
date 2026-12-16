# asus-otel: design

> **History.** Approved by Dr K on 2026-12-16. Built by
> [the implementation plan](2026-12-16-asus-otel.md). What it asks for is in the living spec, every
> requirement tagged *(proposed)*: [package](../specs/package.md), [repository](../specs/repository.md),
> [config](../specs/config.md), [collector](../specs/collector.md), [metrics](../specs/metrics.md),
> [events](../specs/events.md) and [runtime](../specs/runtime.md).

## Why

Dr K's homelab router is an ASUS ROG GT-AX11000 on stock firmware. Upstream of its one WAN port is
an LTE modem that fails over by itself when the fibre drops, passing the active uplink's address
through to the router. One morning the fibre link failed, the modem moved to LTE, and nothing said
so. Every service that depended on the public address quietly stopped working, and the
cause was found hours later by hand, by asking an outside service which network the traffic left
from.

The router's only telemetry is UDP syslog into Loki. That covers what it logs while it runs, but
nothing it logs during boot, when remote syslog has not started yet, and no state at all: there is
no metric for which uplink is carrying traffic, the temperatures, the port link rates or the
clients.

Stock firmware has no SNMP: no daemon, no settings page, nothing in its feature list. Entware does
not install on it. Asuswrt-Merlin supports the model and could add SNMP or node_exporter, but it
means a firmware swap on a router that is already temperamental. What stock firmware does have is
the web API its own phone app uses, and the AsusRouter library reads it.

**What the router sees of a failover.** The router's own syslog from that morning shows it: the
WAN port's link went down for about twenty seconds while the modem switched, came back up, and
DHCP gave the router an address on the LTE side. Each later switch did the same, and the switch
back to fibre gave it the fibre address again. So a failover changes `asus.wan.ip` (MET-9), and
`asus.wan.changed` names it (EVT-5). On LTE the router's address is the carrier's and not the
public one, which sits behind the carrier's NAT; `real_ip` is the router's own view of the public
address and is a second signal, not the only one.

## Goals

- See the router's state in Grafana next to the rest of the cluster: WAN connectivity and public
  address, CPU, memory, temperatures, traffic, port links, client counts, VPN state.
- Know the moment the WAN fails over, as a gauge an alert can watch and as one event naming the
  change.
- Change nothing on the router. No firmware, no package, no setting.
- Fit the cluster's telemetry the way its own services do: OTLP to the cluster's Alloy, which
  forwards metrics to Prometheus.
- Be a kubed-io Python repository like the others, so its CI, rulesets, agents and releases work
  unchanged.

## Non-goals

- Replacing syslog. The router's logs keep flowing to Loki over UDP. asus-otel reports state and
  changes, not log lines, and does not read the router's log.
- Controlling the router. AsusRouter can reboot it, change LEDs and edit port forwarding; asus-otel
  never calls any of that (COL-2).
- Several routers per process. A second router is a second deployment.
- AiMesh, DSL, USB modems, parental controls and port forwarding rules. None of them apply to the
  router this is built for, and the library still reads them if they are wanted later.
- A dashboard or alert rules. Those belong to the cluster repository (below).

## Anti-goals

- **Stale numbers that look live.** A failed read must show up as no data, never as the last good
  value repeated (COL-6).
- **A noisy failure.** A wrong password must not hammer the router into its login lockout, or flood
  the logs (COL-10).
- **A credential leak.** The admin password, the session token and the router's own request lines
  never reach a log, an event or a metric (CFG-5, COL-11, RUN-5).
- **A cardinality bomb by default.** Per-client series are opt-in (MET-12).
- **A homelab leak.** The repository is public; it carries no hostname, address or name from the
  homelab (REPO-18).

## Prior art

| Project | What it is | Why not use it |
|---|---|---|
| [AsusRouter](https://github.com/Vaskivskyi/asusrouter) | Python library over the router's web API; lists the GT-AX11000 as confirmed on stock 388 firmware | It is the dependency, not a competitor: a library with no exporter |
| [asus-router-monitoring](https://github.com/RafaelMoreira1180778/asus-router-monitoring) | A Prometheus exporter on AsusRouter, in Docker Compose | 3 stars, untouched for a year, self-described as vibe coded. A reference for which fields exist |
| [kesag/asus-prometheus-exporter](https://github.com/CipherDoc34/asus-prometheus-exporter) | Go exporter over the router's endpoints | CPU, memory and traffic only |
| [igd-exporter](https://github.com/yrro/igd-exporter) | UPnP IGD exporter | Unmaintained. The router does answer IGD without credentials (public IP, status, bytes), but miniupnpd picks a new port at every boot |
| Asuswrt-Merlin plus SNMP or node_exporter | Agent on the router | A firmware swap; mixed reports of snmpd on this model |
| Home Assistant's AsusRouter and UPnP integrations | The same data through Home Assistant | The cluster runs no Home Assistant |

## Decided

These are Claude's calls unless marked as Dr K's.

| # | Decision | Why |
|---|---|---|
| D1 | Read the router through AsusRouter's web API (Dr K) | Works on stock firmware, confirmed for this model, actively maintained |
| D2 | Emit OpenTelemetry, not a Prometheus scrape endpoint (Dr K) | The newer standard, and the house path: hotline and the kubed-mcp servers push OTLP to Alloy, which forwards to Prometheus |
| D3 | Keep syslog; report state as metrics and changes as events (Dr K) | Syslog is the live, complete log; the API's state covers the boot window syslog loses, without parsing logs |
| D4 | No dependency on kubed-mcp | It is an MCP server framework that carries FastMCP. asus-otel serves no MCP; it shares only the repository conventions |
| D5 | Settings from the environment only, no config file | One router, about a dozen settings, all of them natural in a Deployment's `env` |
| D6 | The meters read a snapshot; no callback calls the router | A slow router must never stall the SDK's export, and a failed read must never be reported as data |
| D7 | Semantic-convention names where they exist, `asus.*` otherwise | Dashboards that already know `system.*` and `hw.*` work unchanged |
| D8 | Events are log records with `event.name`, raised by comparing snapshots | Works across the boot gap: the first poll after the router returns shows the new state, and the next comparison names the change |
| D9 | No event on the first poll after the process starts | A restart of asus-otel is not a change on the router |
| D10 | Per-client metrics and client events are off by default | One series per device, and MAC addresses in the data |
| D11 | Profiles to Pyroscope through pyroscope-io 2.x, in a `profiles` extra the image installs, switched on by an address (Dr K, revised) | As the MCP servers do it. Measured below: about 20 MiB and 0.4% of one core. 2.x has 3.15 wheels, so it adds no interpreter hold |
| D12 | The spec lives in `docs/superpowers/`, with no wiki submodule (Dr K asked for the docs folder) | A GitHub wiki does not exist until its first page is made by hand, and nothing here is generated into one |
| D13 | quick-mcp's workflow set plus hotline's `image.yml`; no `wiki.yml` and no Copilot workflows | No wiki; the Copilot review workflows spend a quota the organisation does not use |
| D14 | One router per process | Keeps the session, the backoff and the health simple. A second router is a second Deployment |
| D15 | A failed read is detected through AsusRouter's public surface only: a data state's freshness where the library offers one, and otherwise the outcome of the request seen through the aiohttp session asus-otel hands it (COL-13) | On an error, `async_get_data` returns the previous reading, which is the stale-data anti-goal. Reading private attributes or subclassing would need an exact pin and stop Renovate updates, against Dr K's keep-current rule |
| D16 | No PyPI release; the image is the product | asus-otel is an app like hotline, which publishes a GitHub Release and an image only. Adding PyPI later is one job and a trusted publisher |
| D17 | The first plan covers this repository up to a tagged release and its image. The cluster pieces below are a separate change in the cluster repository, after it | They live in another repository, and the Alloy route and deployment need the image to exist |
| D18 | OpenTelemetry configured by hand from the SDK, the OTLP/JSON exporter, no distro and no traces (exporter: Dr K) | The distro and `initialize()` pull in the instrumentation machinery for nothing here; there is one span-worthy operation, and the poll histogram already times it. The JSON exporter is beta but lives in the core repository on the SDK's release train, and drops protobuf, googleapis-common-protos and requests |

## Neighbours: the cluster side

None of this is in this repository. It is listed so the rollout has an order.

1. **The Alloy route.** Alloy's OTLP receiver passes metrics and traces through per-service
   filters, and has no logs output. asus-otel needs a filter for its metrics and a logs pipeline
   from the receiver to Loki for its events.
2. **The deployment.** A Deployment in the cluster repository beside the router's node
   documentation, the image's `:latest` until a release is tagged, the password from 1Password
   through an ExternalSecret mounted as a file (`ASUS_OTEL_PASSWORD_FILE`), the router's private
   CA as `ASUS_OTEL_CA_FILE`. Dr K is consulted on the secret flow before it is built.
3. **A blackbox egress probe in Alloy.** An HTTP probe of a what-is-my-IP service that fails unless
   the answer is in the primary ISP's range. It needs no router access, so it still fires if the
   router's API is down. It is a few lines of Alloy config and can ship before asus-otel.
4. **A dashboard and alerts.** The existing router dashboard is logs only; it gains the metrics. The
   failover alert watches `asus_wan_info`'s `ip`, and its `real_ip` where the router reports one.

## Dependencies, vetted

Checked 2026-12-16 against PyPI and each project's repository, and measured on CPython 3.14.10 by
installing the set into a scratch environment. The tree is 28 distributions and 39 MB installed.

| Direct | Latest | Brings | Vetting |
|---|---|---|---|
| `asusrouter` | 1.21.4 (2026-12-07) | aiohttp, xmltodict, urllib3 | Apache-2.0, 130 stars, one maintainer, pushed today, 119 releases. Lists the GT-AX11000 as confirmed. Declares urllib3 but never imports it |
| `opentelemetry-sdk` | 1.46.1 (2026-12-04) | api, semantic-conventions | Apache-2.0, CNCF, stable. 1.46 moved logs to the public `opentelemetry.sdk.logs` and deprecated `_logs` |
| `opentelemetry-exporter-otlp-json-http` | 0.67b1 (2026-12-04) | proto-json, json-common, otlp-common, http-transport | Apache-2.0, CNCF, in the core repository and released with the SDK; beta, first released 2026-09-25, changed weekly. Pins the SDK to its own release |
| `pydantic-settings` | 2.16.4 (2026-12-03) | pydantic, pydantic-core, python-dotenv, typing-inspection, annotated-types | MIT, pydantic org |
| `pyroscope-io` (extra) | 2.0.1 (2026-12-07) | nothing | Apache-2.0, Grafana, `grafana/pyroscope-python`. 2.0's one break is dropping 3.10. Native wheels for cp311 to cp315 on amd64 and arm64, glibc and musl |

Transitively: aiohttp's own set (yarl, multidict, frozenlist, propcache, aiosignal,
aiohappyeyeballs, attrs, idna) from aio-libs. All are MIT, Apache-2.0, BSD or PSF, all released
within the year,
and every compiled one has wheels for both image architectures on 3.14.

What it costs a running process:

| Piece | Resident memory | Import, warm |
|---|---|---|
| Interpreter | 13 MiB | |
| aiohttp, with asusrouter | +35 MiB | 100 ms |
| pydantic-settings | +11.5 MiB | 40 ms |
| OpenTelemetry SDK, metrics, logs, exporter | +5 MiB | 40 ms |
| pyroscope-io, started | +20 MiB | 1 ms |

Profiling an asyncio loop that polls every half second cost 40 ms of CPU per 10 s, 0.4% of one
core, the same at 20 Hz as at the default 100 Hz; turning on memory profiling added nothing
measurable. So `sample_rate` is no lever and stays at its default.

Considered and left out:

- `opentelemetry-exporter-otlp-proto-http`, the exporter the MCP servers use: stable, but it
  brings protobuf, googleapis-common-protos and requests (5 distributions, 4 MB, about 1 MiB
  resident) for what JSON does with urllib3.
- `opentelemetry-distro` and `opentelemetry-instrumentation-*` (D18).
- `opentelemetry-instrumentation-aiohttp-client`: it would trace the router calls, and asus-otel
  has no traces.
- `pyroscope-otel`: it links spans to profiles, and there are no spans.
- `kubed-mcp[telemetry]`: its telemetry is what this copies, but it comes with FastMCP (D4).

## For the builder

- **No local image builds.** The development pod has no Docker daemon and rootless BuildKit fails;
  the image is built by `image.yml` in CI. Test the image's contents through CI's build.
- **The first publish needs a base tag.** `duplocloud/version-bump` 404s on a repository with no
  tag. Tag `v0.0.0` on the first commit on `main` before the first `publish.yml` run, and dry-run
  it first.
- **Repository variables for GCP.** The image build authenticates to Google Cloud with repository
  variables. The organisation's `GCP_*` variables list as visible but resolve empty in a new
  repository, so set them on the repository.
- **The ruleset comes after CI.** Apply the organisation's `default` ruleset (the quick-mcp and
  hotline ones are the models) once `pr.yml` has run, so the required check names exist:
  `Test / Test results` and the Lint and Package checks.
- **Pins.** Look up every action's newest major live before writing it, and the newest release of
  each dependency on PyPI.
- **The library hides failures.** `AsusRouter.async_get_data` catches connection and data errors
  and returns the previous reading, a 404 returns `{}`, and an expired session is logged into again
  and retried inside the same read until the caller's timeout. COL-13 and D15 say how asus-otel
  tells a fresh reading from a stale one; COL-10's backoff works between polls, and the per-read
  timeout bounds the library's own retries inside one.
- **Fixtures.** AsusRouter's masking covers MAC addresses only, and its dump captures the login
  request (base64 credentials) and the token in the reply. Fixtures pass through asus-otel's own
  scrubber (REPO-15) and are read by hand before they are committed. Synthetic fixtures shaped like
  the library's output stand in until recorded ones exist.
- **Spike COL-3 first.** Before building the rest, log in with the library beside an open web UI
  session and poll for an hour. If stock firmware signs one of them out, the design changes
  (Risks), so this is the first thing built, and thrown away.
- Left to the builder: the module layout under `kubed/asus_otel`, the mapping from AsusRouter's data
  fields to each instrument, the test fixtures' shape, and the README.

## Risks

- **Web UI coexistence (COL-3).** Stock firmware allows one browser admin at a time and refuses a
  second sign-in (error 9) rather than ending the first. It tracks app sign-ins apart from browser
  ones (`app_login_ip` beside `login_ip` in its web server), and AsusRouter signs in as the ASUS
  app, so the two should coexist; the ASUS phone app may be what contends instead. If they do not,
  Dr K's browser sign-in is refused while asus-otel holds a session. The fallback is a
  longer interval, or reading only what UPnP IGD answers without logging in.
- **Firmware changes the API.** ASUS changes its endpoints between firmware branches. AsusRouter
  tracks them; asus-otel takes its updates promptly (Renovate) and the poll instruments show a
  category that starts failing.
- **The model is end of life in the EU.** ASUS still ships US firmware for it (the latest in October
  2026). When that stops, the API stops changing, which is good for this project and bad for the
  router.
