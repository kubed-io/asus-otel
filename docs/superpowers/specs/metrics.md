# Metrics

Every instrument: its name, kind, unit and attributes, the group that enables it, and the
resource it is reported under. This area covers `kubed.asus_otel.metrics`.

## Use cases

- A dashboard shows WAN state, the public IP, throughput, CPU, memory and temperatures beside the
  rest of the cluster.
- An alert fires when the public IP leaves the range the primary ISP assigns, which is a WAN
  failover.
- An alert fires when a port's link rate drops from 1 Gbit/s to 100 Mbit/s.
- A dashboard shows which radios and guest networks are on, and an alert fires when a guest network
  is turned on.
- A dashboard lists every device the router knows, like its network map: name, address, vendor,
  band, signal, link rate and how long it has been connected.

## Shape

**MET-1.** Instruments come in groups, and a group is collected only when it is
enabled (CFG-7). The groups are `router`, `system`, `temperature`, `traffic`, `wan`, `ports`,
`clients`, `client`, `vpn`, `speedtest` and `wlan`. The `router` group is always on.

**MET-2.** Everything is reported under one resource: `service.name`,
`service.version`, and `service.instance.id` and `host.name`, both set to `ASUS_OTEL_NAME` (CFG-3),
so the instance is the router and survives a restart (one process polls one router, COL-1), plus
whatever `OTEL_RESOURCE_ATTRIBUTES` adds; the settings win over it. `service.name` is `OTEL_SERVICE_NAME`, else the one
`OTEL_RESOURCE_ATTRIBUTES` names, else `asus-otel`.

**MET-3.** A name follows the OpenTelemetry semantic conventions where they define the
measurement (`system.*`, `hw.*`), using the convention's units and attribute names; everything else
is under `asus.`. The builder checks each `system.*` and `hw.*` name against the semantic
conventions release the SDK pins, and moves a name the conventions do not define to `asus.`.
Prometheus, receiving OTLP, renames them (`asus.wan.connected` becomes `asus_wan_connected`, a unit
adds a suffix); the README shows the Prometheus names a dashboard queries. A boolean or info gauge
has no unit, so its Prometheus name carries no suffix; `system.cpu.utilization` keeps the
convention's `1`, a ratio.

**MET-4.** Gauges are observable instruments whose callbacks read the latest snapshot
(COL-5). Byte totals the router counts are observable counters, cumulative, as the router reports
them. A value the snapshot lacks is not observed (COL-6).

## The instruments

**MET-5.** The `router` group:

| Name | Kind | Unit | Attributes | From |
|---|---|---|---|---|
| `asus.router.up` | gauge | none | | 1 when the last poll read a category, else 0 |
| `asus.router.info` | info gauge | none | `asus.router.model`, `asus.firmware.version` | firmware |
| `asus.firmware.update_available` | gauge | none | `asus.firmware.version` | firmware |
| `system.uptime` | gauge | s | | boot time |

An info gauge is always 1: its attributes carry the values. A poll reads a category only after it
has logged in. `asus.router.info`'s model comes from the
router's identity. `asus.firmware.update_available` carries the version on offer.

**MET-6.** The `system` group:

| Name | Kind | Unit | Attributes | From |
|---|---|---|---|---|
| `system.cpu.utilization` | gauge | 1 | `cpu.logical_number` (from 0) | cpu |
| `system.memory.usage` | updowncounter | By | `system.memory.state` (`used`, `free`) | ram |
| `system.memory.limit` | updowncounter | By | | ram |
| `asus.system.load_average` | gauge | 1 | `asus.period` (`1m`, `5m`, `15m`) | sysinfo |
| `asus.system.connections` | gauge | {connection} | `asus.state` (`active`, `total`) | sysinfo |
| `asus.storage.usage` | gauge | By | `asus.storage`, `asus.state` (`used`, `free`) | sysinfo |

The two memory instruments take the convention's kind. `ram` reports used and free, used being
total less free; it has no cached or buffers figure, and the convention retires those states.
Reporting `system.memory.state=free` is a deliberate deviation from the convention, which retires
`free` for `available`: the router reports `mem_free` and no MemAvailable, and `used` includes the
page cache, so `free` is the only honest second state. `asus.storage` is `jffs` or `nvram`.
`cpu` has a core's utilization from the library's second reading on. `sysinfo` states JFFS free,
JFFS used only before firmware 388.7, and NVRAM used but never NVRAM free.

**MET-7.** The `temperature` group: `hw.temperature`, a gauge in `Cel`, with `hw.id`
naming the sensor: `cpu`, `radio_2ghz`, `radio_5ghz`, `radio_5ghz2`, `radio_6ghz`, whichever the
model reports.

**MET-8.** The `traffic` group: `system.network.io`, an observable counter in `By`,
with `network.interface.name` (the router's own interface names, such as `wan`, `wired`,
`2ghz`) and `network.io.direction` (`receive`, `transmit`).

The counters are the router's own and start again from zero when the router reboots, so a rate
query must tolerate a reset. The interfaces overlap (the bridge, the wired ports, the `lacp*`
bonds and the radios each count the same bytes), so summing across `network.interface.name`
counts traffic more than once: pick one interface.

**MET-9.** The `wan` group, per WAN unit (`asus.wan.unit`, `0` for the primary):

| Name | Kind | Unit | Attributes |
|---|---|---|---|
| `asus.wan.connected` | gauge | none | `asus.wan.unit` |
| `asus.wan.active` | gauge | none | `asus.wan.unit` |
| `asus.wan.info` | info gauge | none | `asus.wan.unit`, and the six below |
| `asus.dualwan.info` | info gauge | none | `asus.dualwan.enabled`, `asus.dualwan.mode`, `asus.dualwan.priority` |

`asus.wan.info` also carries `asus.wan.ip`, `asus.wan.real_ip`, `asus.wan.gateway`,
`asus.wan.protocol`, `asus.wan.dns` (the unit's DNS servers in the router's order, comma
separated) and `asus.wan.primary` (`true`, `false`).

`asus.wan.active` is 1 for the unit the reading's `internet` section names, the one the router sends
internet traffic through, and 0 for the others. `asus.dualwan.info` is one series for the router:
`asus.dualwan.enabled` is the dual-WAN switch (`true`, `false`), `asus.dualwan.mode` is
`failover`, `fallback` or `load_balance`, and `asus.dualwan.priority` names the WAN types in the
router's order, comma separated, such as `wan,usb`; an empty slot is left out. An uplink failover
upstream of the router, in a modem, changes neither: it shows as a new `asus.wan.real_ip`.

`asus.wan.ip` is the address the router's WAN holds; behind an upstream failover modem that passes
the active uplink's address through, it changes on a failover. `asus.wan.real_ip` is the router's
own view of the public address the internet sees, which differs from `asus.wan.ip` behind another
NAT.

`asus.wan.connected` is 1 when the unit's WAN state is connected. An attribute whose value the
router does not hold, empty or the zero address `0.0.0.0`, is left out; an idle second WAN unit
carries only its protocol. The reading's `internet` and `dualwan` sections are not units.

**MET-10.** The `ports` group, per physical port (`asus.port.id`, `asus.port.role`
`wan` or `lan`):

| Name | Kind | Unit |
|---|---|---|
| `asus.port.up` | gauge | none |
| `asus.port.link_rate` | gauge | bit/s |

The library reports each rate in Mbit/s, so the value is multiplied by 1e6; a port with no link is
0, and a rate the router cannot tell is not observed. `asus.port.id` is the router's port number as
text. USB ports are not Ethernet ports and are not observed.

**MET-11.** The `clients` group: `asus.clients.connected`, a gauge in `{client}`, with
`asus.connection.type` (`wired`, `wifi_2ghz`, `wifi_5ghz`, `wifi_5ghz2`, `wifi_6ghz`) and
`asus.guest` (`true`, `false`). Only connected clients count: a client is connected when the
router says so over one of those connection types, and the same rule decides `asus.client.online`
and the client events (EVT-8). Every type and guest pair is observed, 0 when empty, so a series
does not vanish when its last client leaves. A wired client is never a guest, whatever the library
reports.

**MET-12.** The `client` group, off by default because it is one series per device:
`asus.client.online` (gauge, no unit) and `asus.client.rssi` (gauge, `dBm`, wireless clients only),
each with `asus.client.mac` and `asus.client.name`; `asus.client.rssi` also carries
`asus.connection.type`. `asus.client.online` covers every client the router remembers, 1 when
connected and 0 when not, and carries no connection type, so a client that goes offline keeps the
same series. A client with no name is observed without `asus.client.name`. `asus.client.rssi`
observes only connected wireless clients.

**MET-15.** The `client` group also describes each device, for a table like the router's
network map:

| Name | Kind | Unit | Attributes |
|---|---|---|---|
| `asus.client.info` | info gauge | none | `asus.client.mac`, `asus.client.name`, and those below |
| `asus.client.link_rate` | gauge | bit/s | `asus.client.mac`, `asus.client.name`, `network.io.direction` (`receive`, `transmit`) |
| `asus.client.connected_since` | gauge | s | `asus.client.mac`, `asus.client.name` |

`asus.client.info` covers every client the router remembers, as `asus.client.online` does, and
also carries `asus.client.ip`, `asus.client.vendor`, `asus.client.ip_method` (`dhcp`, `static`, …)
and `asus.client.internet` (`allow`, `block`, `time`, the router's parental control). While the
client is connected (MET-11) it also carries `asus.connection.type` and `asus.guest`. A value the
router does not hold, empty or `unknown`, is left out, as in MET-9, so an offline client the
router holds no address for carries only its MAC, name and vendor.

An info series changes when an attribute does, such as a new address from DHCP or a move to another
band, and the old series goes stale. `asus.client.mac` is the device's identity across them: a
table groups by it, and a range query on one MAC shows each address and band the device has had.

`asus.client.link_rate` and `asus.client.connected_since` observe connected wireless clients only;
the router states neither for a wired client. The library gives the link rates in Mbit/s, so they
are multiplied by 1e6. `asus.client.connected_since` is when the client joined, in seconds since the
epoch.

**MET-13.** The `vpn` group: `asus.vpn.up`, a gauge with no unit, with `asus.vpn.type`
(`openvpn_client`, `openvpn_server`, `wireguard_client`, `wireguard_server`, `vpnc`) and
`asus.vpn.unit`, for each configured unit.

A unit is configured when the router states its state. The library fills the five client slots of
OpenVPN and WireGuard with an unknown state when VPN Fusion has no such profile, and those are not
observed. A client is up (1) when connected; the OpenVPN server's state is the router's enable
flag, and on (1) is up; the WireGuard server is up when on. `vpnc` covers VPN Fusion's other
profile types (L2TP, PPTP, Surfshark), whose unit is `<type>-<id>`, such as `pptp-1`; its OpenVPN
and WireGuard profiles are already `openvpn_client` and `wireguard_client`.

**MET-14.** The `speedtest` group reads the router's last stored Ookla result and never
starts a test: `asus.speedtest.download` and `asus.speedtest.upload` (gauges, `bit/s`),
`asus.speedtest.latency` (gauge, `s`), and `asus.speedtest.timestamp` (gauge, `s` since the epoch).

The values come from the last finished step of Ookla's stored result: `bandwidth` is bytes per
second, so the download and upload are multiplied by 8, and the latency is the result's idle ping,
which the router gives in milliseconds. Until a test has run the router returns nothing, and none of
the four is observed.

**MET-16.** The `wlan` group reports the router's radios and guest networks, per band
(`asus.wlan.band`: `2ghz`, `5ghz`, `5ghz2`, `6ghz`, whichever the model has):

| Name | Kind | Unit | Attributes |
|---|---|---|---|
| `asus.wlan.up` | gauge | none | `asus.wlan.band` |
| `asus.wlan.info` | info gauge | none | `asus.wlan.band`, and the five below |
| `asus.guest_wlan.up` | gauge | none | `asus.wlan.band`, `asus.guest_wlan.index` |
| `asus.guest_wlan.info` | info gauge | none | `asus.wlan.band`, `asus.guest_wlan.index`, `asus.wlan.ssid`, `asus.wlan.auth_mode`, `asus.guest_wlan.lan_access` |

`asus.wlan.up` is 1 when the radio is on. `asus.wlan.info` carries `asus.wlan.ssid`,
`asus.wlan.auth_mode` (the router's own name, such as `psk2`, `sae`, `psk2sae`, `open`),
`asus.wlan.channel` (the configured channel, `auto` when the router picks), `asus.wlan.bandwidth`
(the configured width in MHz, `20`, `40`, `80` or `160`, `auto` when the router picks; the router's
codes are 0 auto, 1 20, 2 40, 3 80 and 5 160, and another code is left out) and
`asus.wlan.hidden` (`true` when the SSID is not broadcast). These are settings, not the channel a
radio is using now, which the router does not report through this API.

`asus.guest_wlan.up` is 1 when the guest network is on, for every slot the router has (three per
band, `asus.guest_wlan.index` `1` to `3`). `asus.guest_wlan.info` is observed only for a guest
network that is on, and `asus.guest_wlan.lan_access` is `true` when its devices may reach the home
network.

The readings also hold the networks' passphrases, WEP keys and RADIUS secret. No instrument reads
them: each reads only the fields named here.

## The collector's own instruments

**MET-20.** `asus.poll.duration`, a histogram in `s`, records each category's read,
with `asus.category` and `asus.outcome` (`ok`, `error`, `unsupported`). A poll whose login fails
reads nothing and records no sample.

**MET-21.** `asus.poll.errors`, a counter in `{error}`, counts failed reads, with
`asus.category` and `error.type`, and counts a failed login once, with `asus.category` `login`.
An unsupported read, such as a speed test that has never run, is not a failure.
`error.type` is the class name of the innermost AsusRouter error the failure carries (a certificate
failure at login is `AsusRouterSSLCertificateError`), `TimeoutError` when `ASUS_OTEL_TIMEOUT`
ran out, and `StaleReadingError` for a read the router did not answer (COL-13).
