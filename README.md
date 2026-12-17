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

Metric groups, each one but `router`, which is always on, switched with `ASUS_OTEL_CATEGORIES`:

- 🌐 **`wan`.** Connected or not, the address the WAN holds, the public address the internet sees,
  the gateway, protocol and DNS servers, per WAN unit, which unit carries the traffic, and the
  dual-WAN mode. A failover to a backup uplink is a changed address.
- 🖥️ **`router`, `system`, `temperature`.** Up, model and firmware, uptime, CPU, memory, load,
  connections and sensor temperatures.
- 📶 **`traffic`, `ports`.** Bytes in and out per interface, each port's link state and rate.
- 👥 **`clients`, `client`, `vpn`.** Connected clients by connection type, VPN units up or down,
  and, with `client` on, every device's address, vendor, band, signal and link rate, like the
  router's network map.
- ⚡ **`speedtest`.** The router's last stored result, never a new test.
- 📡 **`wlan`.** Each radio and guest network on or off, with its SSID, security, channel and
  width. Never a passphrase.
- 🧯 **No stale numbers.** A failed read reports no data, never the last good value repeated.
- 🔒 **Read-only.** It never reboots, reconfigures or touches a setting.

Every change worth knowing about is one OpenTelemetry log record, at the poll that saw it:

| Event | Example body |
|---|---|
| `asus.wan.changed` | `router.example.com WAN 0 changed ip from 192.0.2.10 to 198.51.100.7.` |
| `asus.router.rebooted` | `router.example.com rebooted at about 2026-12-01T03:04:05+00:00.` |
| `asus.port.changed` | `router.example.com lan port 2 link rate changed from 1000 Mbit/s to 100 Mbit/s.` |
| `asus.router.unreachable` | `router.example.com is unreachable.` |
| `asus.vpn.changed` | `router.example.com VPN wireguard_server 1 went down.` |
| `asus.firmware.changed` | `router.example.com firmware changed from 3.0.0.4.388_1 to 3.0.0.4.388_2.` |
| `asus.wlan.changed` | `router.example.com 5ghz guest network 1 turned on.` |
| `asus.client.connected` | `device-1 connected to router.example.com over wifi_5ghz.` (with `ASUS_OTEL_CLIENT_EVENTS`) |

---

## 🚀 Quick start

The image sends OTLP/JSON over HTTP to any OpenTelemetry collector. The minimum environment is
`ASUS_OTEL_HOST`, `ASUS_OTEL_USERNAME`, `ASUS_OTEL_PASSWORD_FILE` and
`OTEL_EXPORTER_OTLP_ENDPOINT`, plus `ASUS_OTEL_CA_FILE` for a router with its own CA:

```sh
docker run --rm -p 127.0.0.1:8000:8000 \
  -e ASUS_OTEL_HOST=router.example.com \
  -e ASUS_OTEL_USERNAME=admin \
  -e ASUS_OTEL_PASSWORD_FILE=/run/secrets/router-password \
  -e ASUS_OTEL_CA_FILE=/run/secrets/router-ca.pem \
  -v "$PWD/router-password:/run/secrets/router-password:ro" \
  -v "$PWD/router-ca.pem:/run/secrets/router-ca.pem:ro" \
  -e OTEL_EXPORTER_OTLP_ENDPOINT=http://collector.example.com:4318 \
  kubed/asus-otel:latest
```

Run `check` first. It logs in, prints what each category reads and which ones your model lacks,
and needs no collector:

```sh
docker run --rm \
  -e ASUS_OTEL_HOST=router.example.com \
  -e ASUS_OTEL_USERNAME=admin \
  -e ASUS_OTEL_PASSWORD_FILE=/run/secrets/router-password \
  -v "$PWD/router-password:/run/secrets/router-password:ro" \
  kubed/asus-otel:latest check
```

The image runs as UID 65534, so the password file must be readable by it.

On Kubernetes, mount the password from a Secret and probe `/health` and `/ready` on port 8000:

```yaml
containers:
- name: asus-otel
  image: kubed/asus-otel:latest
  env:
  - name: ASUS_OTEL_HOST
    value: router.example.com
  - name: ASUS_OTEL_USERNAME
    value: admin
  - name: ASUS_OTEL_PASSWORD_FILE
    value: /run/secrets/router/password
  - name: ASUS_OTEL_CA_FILE
    value: /run/secrets/router/ca.pem
  - name: OTEL_EXPORTER_OTLP_ENDPOINT
    value: http://collector.example.com:4318
  ports:
  - containerPort: 8000
  livenessProbe:
    httpGet:
      path: /health
      port: 8000
  readinessProbe:
    httpGet:
      path: /ready
      port: 8000
  volumeMounts:
  - name: router
    mountPath: /run/secrets/router
    readOnly: true
volumes:
- name: router
  secret:
    secretName: asus-router
```

---

## 📈 Names in Prometheus

Prometheus 3 with OTLP translation (the default suffixes) renames each instrument: dots become
underscores, the unit adds a suffix, a gauge in unit `1` ends in `_ratio`, and a counter ends in
`_total`. An up, info or on/off gauge has no unit, so no suffix. Attributes become labels the same way (`asus.wan.unit` is `asus_wan_unit`). With another
translation setting, a suffix differs.

| Metric | Prometheus name |
|---|---|
| Router up, model and firmware | `asus_router_up`, `asus_router_info`, `asus_firmware_update_available` |
| Router uptime | `system_uptime_seconds` |
| CPU, memory, load | `system_cpu_utilization_ratio`, `system_memory_usage_bytes`, `system_memory_limit_bytes`, `asus_system_load_average_ratio` |
| Connections, storage | `asus_system_connections`, `asus_storage_usage_bytes` |
| Temperature | `hw_temperature_celsius` |
| Traffic | `system_network_io_bytes_total` |
| WAN | `asus_wan_connected`, `asus_wan_active`, `asus_wan_info`, `asus_dualwan_info` |
| Ports | `asus_port_up`, `asus_port_link_rate_bit_per_second` |
| Clients | `asus_clients_connected`, `asus_client_online`, `asus_client_rssi_dBm`, `asus_client_info`, `asus_client_link_rate_bit_per_second`, `asus_client_connected_since_seconds` |
| VPN | `asus_vpn_up` |
| Wi-Fi | `asus_wlan_up`, `asus_wlan_info`, `asus_guest_wlan_up`, `asus_guest_wlan_info` |
| Speed test | `asus_speedtest_download_bit_per_second`, `asus_speedtest_upload_bit_per_second`, `asus_speedtest_latency_seconds`, `asus_speedtest_timestamp_seconds` |
| Its own reads | `asus_poll_duration_seconds` (a histogram: `_bucket`, `_sum`, `_count`), `asus_poll_errors_total` |

The router's traffic counters restart at zero on a reboot and its interfaces overlap, so pick one
interface rather than summing them. The public address is the `asus_wan_ip` and `asus_wan_real_ip`
labels of `asus_wan_info`.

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
| `ASUS_OTEL_CLIENT_HOLD` | `120` | Seconds a client the router stops listing stays connected |
| `ASUS_OTEL_PROFILES` | | A Pyroscope server, to send CPU and memory profiles |
| `ASUS_OTEL_PROFILE_SAMPLE_RATE` | `20` | CPU profile samples a second |

Every setting is in [the spec](docs/superpowers/specs/config.md).

---

## 📄 License

MIT. See [LICENSE](LICENSE).
