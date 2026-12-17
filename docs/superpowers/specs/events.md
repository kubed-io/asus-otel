# Events

Discrete changes, reported once as OpenTelemetry log records, so a log search or an alert can name
the moment something changed instead of inferring it from a gauge. This area covers
`kubed.asus_otel.events`.

## Use cases

- The router fails over to its backup uplink. One record says WAN 0's public IP changed from
  `192.0.2.10` to `198.51.100.7`, at the poll that saw it.
- The router reboots. One record says so, with the new boot time.
- A port drops from 1 Gbit/s to 100 Mbit/s. One record names the port and both rates.

## Shape

**EVT-1.** *(proposed)* An event is a log record through the SDK's logger provider, exported over
OTLP (CFG-9). Its event name is the log record's `event_name` field, which the SDK has carried
since the Events API was removed, not an attribute. Its body is one plain sentence
describing the change, and it carries MET-2's resource.

**EVT-2.** *(proposed)* Events come from comparing each category's reading in a poll's snapshot
with that category's last successful reading, however many polls ago it was, so a change made while
the router was unreachable is reported by the first poll that reads it. A category's first reading
after start is its baseline and raises no event; a category missing from a snapshot raises none for
that poll and keeps its last reading.

**EVT-3.** *(proposed)* An event's attributes hold the changed fields under `previous.<field>` and
`current.<field>`, plus the identifying attributes of the thing that changed, named as in
[metrics](metrics.md) (`asus.wan.unit`, `asus.port.id`). A value the router does not state is
left out, as in MET-9: a WAN unit that loses its gateway carries `previous.gateway` alone.

**EVT-4.** *(proposed)* Severity is `WARN` when something went down or away (a WAN disconnecting,
a port losing its link, the router becoming unreachable, a VPN unit going down, a client
disconnecting), and `INFO` for every other change.

## The events

**EVT-5.** *(proposed)* `asus.wan.changed`: a WAN unit's `connected`, `ip`, `real_ip`, `gateway`
or `protocol` changed.

**EVT-6.** *(proposed)* `asus.router.rebooted`: the boot time moved later by more than two
intervals. `asus.router.unreachable` and `asus.router.reachable`: `asus.router.up` changed (MET-5).
The first poll after start is the baseline for `asus.router.up` too, so a router that is down when
the process starts raises no `unreachable`, and the first poll that reaches it raises `reachable`.
`asus.firmware.changed`: the running firmware version changed.

**EVT-7.** *(proposed)* `asus.port.changed`: a port's link went up or down, or its link rate
changed. `asus.vpn.changed`: a VPN unit went up or down.

**EVT-8.** *(proposed)* `asus.client.connected` and `asus.client.disconnected`, only when
`ASUS_OTEL_CLIENT_EVENTS` is on (CFG-8), with `asus.client.mac`, `asus.client.name`,
`asus.client.ip` and `asus.connection.type`: where the client is, or where it was when it left.

**EVT-9.** *(proposed)* No event is raised for a counter's growth, a gauge's ordinary movement (CPU,
memory, temperature, RSSI) or a speed test result. Those are metrics only.
