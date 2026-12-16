# asus-otel

**Your ASUS router's state in Grafana, beside the rest of your cluster.** asus-otel reads a
stock-firmware ASUS router through the same web API its phone app uses, and reports what it sees as
OpenTelemetry metrics, and every change worth knowing about as one log event. No firmware swap, no
SNMP, nothing installed or changed on the router. 📡

[![🧪 Test](https://github.com/kubed-io/asus-otel/actions/workflows/test.yml/badge.svg)](https://github.com/kubed-io/asus-otel/actions/workflows/test.yml)
[![🧹 Lint](https://github.com/kubed-io/asus-otel/actions/workflows/lint.yml/badge.svg)](https://github.com/kubed-io/asus-otel/actions/workflows/lint.yml)
[![🛡️ Quality](https://github.com/kubed-io/asus-otel/actions/workflows/quality.yml/badge.svg)](https://github.com/kubed-io/asus-otel/actions/workflows/quality.yml)
[![🗿 Package](https://github.com/kubed-io/asus-otel/actions/workflows/package.yml/badge.svg)](https://github.com/kubed-io/asus-otel/actions/workflows/package.yml)
[![📸 Image](https://github.com/kubed-io/asus-otel/actions/workflows/image.yml/badge.svg)](https://github.com/kubed-io/asus-otel/actions/workflows/image.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-3776ab?logo=python&logoColor=white)](pyproject.toml)

---

## ✨ What you see

- 🌐 **The WAN.** Connected or not, the address it holds and the public address the internet sees,
  per WAN unit. A failover to a backup uplink is a changed address and one event naming it.
- 🖥️ **The router.** Up, model and firmware, uptime, CPU, memory, load, connections and
  temperatures.
- 📶 **Traffic and ports.** Bytes in and out per interface, each port's link state and rate.
- 👥 **Clients and VPNs.** Connected clients by connection type, VPN units up or down, and per-device
  series when you ask for them.
- ⚡ **Speed test.** The router's last stored result, never a new test.
- 🔔 **Changes as events.** A reboot, a WAN change, a port dropping from 1 Gbit/s to 100 Mbit/s,
  the router going unreachable: one OpenTelemetry log record each, at the poll that saw it.
- 🧯 **No stale numbers.** A failed read reports no data, never the last good value repeated.
- 🔒 **Read-only.** It never reboots, reconfigures or touches a setting.

---

## 🚀 Quick start

The image sends OTLP/JSON over HTTP to any OpenTelemetry collector:

```sh
docker run --rm -p 127.0.0.1:8000:8000 \
  -e ASUS_OTEL_HOST=router.example.com \
  -e ASUS_OTEL_USERNAME=admin \
  -e ASUS_OTEL_PASSWORD_FILE=/run/secrets/router-password \
  -v "$PWD/router-password:/run/secrets/router-password:ro" \
  -e OTEL_EXPORTER_OTLP_ENDPOINT=http://collector.example.com:4318 \
  kubed/asus-otel:latest
```

See what it would report first, with no collector at all:

```sh
docker run --rm \
  -e ASUS_OTEL_HOST=router.example.com \
  -e ASUS_OTEL_USERNAME=admin \
  -e ASUS_OTEL_PASSWORD_FILE=/run/secrets/router-password \
  -v "$PWD/router-password:/run/secrets/router-password:ro" \
  kubed/asus-otel:latest check
```

The image runs as UID 65534, so the password file must be readable by it. `/health` and `/ready`
on port 8000 are the Kubernetes probes.

---

## ⚙️ Settings

Every setting is an `ASUS_OTEL_*` environment variable, and OpenTelemetry reads its own standard
`OTEL_*` ones. The ones you set most:

| Variable | Default | |
|---|---|---|
| `ASUS_OTEL_HOST` | required | The router's hostname or address |
| `ASUS_OTEL_USERNAME` | required | The admin username |
| `ASUS_OTEL_PASSWORD_FILE` | | A file holding the password (or `ASUS_OTEL_PASSWORD`) |
| `ASUS_OTEL_CA_FILE` | | The router's own CA certificate, to verify its HTTPS |
| `ASUS_OTEL_INTERVAL` | `30` | Seconds between polls |
| `ASUS_OTEL_CATEGORIES` | all but `client` | The metric groups to collect |
| `ASUS_OTEL_PROFILES` | | A Pyroscope server, to send CPU and memory profiles |

Every setting is in [the spec](docs/superpowers/specs/config.md).

---

## 📄 License

MIT. See [LICENSE](LICENSE).
