# Config

Every setting the process reads, where it reads it from, and its default. This area covers the
settings model in `kubed.asus_otel.config`.

## Use cases

- A Kubernetes Deployment sets the router's address in its environment and mounts the password from
  a Secret as a file.
- Someone running it by hand exports three variables and runs `asus-otel check`.
- An operator turns per-client metrics on for one router, knowing it multiplies the series count.

## Sources

**CFG-1.** Settings are read from the environment, with the prefix `ASUS_OTEL_`, into
one section of the app's config, called `asus_otel`. A variable that is blank counts as not
set. A missing required setting or an invalid value stops the process at start, naming the
setting and never quoting its value.

Each variable has a flag too, such as `--asus-otel-interval`, which `--help` lists, and
`CONFIG_FILE` can name a YAML file that has the settings under `asus_otel`. A flag goes before a
variable, and that before the file.

**CFG-2.** The OpenTelemetry exporters read the SDK's own standard variables
(`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES` and the rest).
asus-otel defines no second name for any of them.

## The router

**CFG-3.** The router settings are:

| Variable | Default | Meaning |
|---|---|---|
| `ASUS_OTEL_HOST` | required | The router's hostname or IP address |
| `ASUS_OTEL_USERNAME` | required | The admin username |
| `ASUS_OTEL_PASSWORD` | | The admin password |
| `ASUS_OTEL_PASSWORD_FILE` | | A file holding the password, read at start, less one line ending |
| `ASUS_OTEL_USE_SSL` | `true` | Use the router's HTTPS port |
| `ASUS_OTEL_PORT` | the scheme's default | The web port, when the router serves on another |
| `ASUS_OTEL_VERIFY_SSL` | `true` | Verify the router's certificate |
| `ASUS_OTEL_CA_FILE` | | A CA bundle to verify the router's certificate against |
| `ASUS_OTEL_NAME` | the host | The router's name in telemetry (MET-2) |

**CFG-4.** Exactly one of `ASUS_OTEL_PASSWORD` and `ASUS_OTEL_PASSWORD_FILE` is set,
or the process refuses to start.

**CFG-5.** The password is a `SecretStr`. No log line, error message, event or metric
contains it, and the settings model's `repr` hides it.

## The poll

**CFG-6.** `ASUS_OTEL_INTERVAL` is the seconds between polls, default `30`, minimum
`10`. `ASUS_OTEL_TIMEOUT` is the seconds one category's read may take, default `10`, and must be
less than the interval.

**CFG-7.** `ASUS_OTEL_CATEGORIES` lists the metric groups to collect, comma separated,
from MET-1's group names. The default is every group except `client`.

**CFG-8.** `ASUS_OTEL_CLIENT_EVENTS` turns on the client connected and disconnected
events (EVT-8). Default `false`. The events come from the client list, which is read only when
the `clients` or `client` group is enabled (CFG-7); with both off, this setting has no effect.

**CFG-13.** `ASUS_OTEL_CLIENT_HOLD` is how long, in seconds, a client the router stops
listing as connected is still reported connected (COL-15). Default `120`; `0` turns the hold off.

## Output

**CFG-9.** Metrics and logs go over OTLP/HTTP, encoded as JSON, to the SDK's configured endpoint
(CFG-2). `ASUS_OTEL_EXPORT_INTERVAL` is the metric export interval in seconds, default equal to
`ASUS_OTEL_INTERVAL`.

**CFG-10.** `ASUS_OTEL_HEALTH_PORT` is the health endpoint's port (RUN-4), default
`8000`, and `ASUS_OTEL_HEALTH_HOST` the address it listens on, default every IPv4 one.
`ASUS_OTEL_LOG_LEVEL` is the process log level, a `logging` level name in any case, default
`INFO`. kubed-core's `LOG_FORMAT` and `LOG_LEVELS` work too: `json`, and a level for one
logger.

## Profiles

**CFG-11.** `ASUS_OTEL_PROFILES` is the Pyroscope server's address; setting it turns
profiles on, and there is no separate switch. It is a `SecretStr`, since an address can carry
credentials. `ASUS_OTEL_PROFILE_CPU` and `ASUS_OTEL_PROFILE_MEMORY` choose the profiles sent, both
default `true`. `ASUS_OTEL_PROFILE_SAMPLE_RATE` is how many times a second the CPU profiler samples,
default `20`, and profiles are uploaded once a minute: at the agent's own default of 100 a second,
on a small node, the profiler cost more CPU than the polling it profiles. The application name is `OTEL_SERVICE_NAME` when set, else `asus-otel`, and every
profile is labelled with the router's name (`ASUS_OTEL_NAME`) and, where the pod sets them,
`POD_NAMESPACE` and `POD_NAME`, as kubed-mcp labels its servers' profiles.

**CFG-12.** Profiles that are on but cannot start (the extra is not installed, or
the agent refuses) log one warning naming the cause by type, and the collector runs without them.
