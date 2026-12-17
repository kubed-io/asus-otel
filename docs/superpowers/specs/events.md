# Events

Discrete changes, reported once as OpenTelemetry log records, so a log search or an alert can name
the moment something changed instead of inferring it from a gauge. This area covers
`kubed.asus_otel.events`.

## Use cases

- The router fails over to its backup uplink. One record says WAN 0's public IP changed from
  `192.0.2.10` to `198.51.100.7`, at the poll that saw it.
- The router reboots. One record says so, with the new boot time.
- A port drops from 1 Gbit/s to 100 Mbit/s. One record names the port and both rates.
- Someone turns on a guest network. One record names the band and slot.

## Shape

**EVT-1.** An event is a log record through the SDK's logger provider, exported over
OTLP (CFG-9). Its event name is the log record's `event_name` field, which the SDK has carried
since the Events API was removed, not an attribute. Its severity is set as both
`severity_number` and `severity_text` (`INFO`, `WARN`), so a log store that reads only the text
still has a level. Its body is one plain sentence describing the change, and it carries MET-2's
resource.

**EVT-2.** Events come from comparing each category's reading in a poll's snapshot
with that category's last successful reading, however many polls ago it was, so a change made while
the router was unreachable is reported by the first poll that reads it. A category's first reading
after start is its baseline and raises no event; a category missing from a snapshot raises none for
that poll and keeps its last reading.

**EVT-3.** An event's attributes hold the changed fields under `previous.<field>` and
`current.<field>`, plus the identifying attributes of the thing that changed, named as in
[metrics](metrics.md) (`asus.wan.unit`, `asus.port.id`). A value the router does not state is
left out, as in MET-9: a WAN unit that loses its gateway carries `previous.gateway` alone.

**EVT-4.** Severity is `WARN` when something went down or away (a WAN disconnecting,
a port losing its link, the router becoming unreachable, a VPN unit going down), and `INFO` for
every other change. A client disconnecting is `INFO`: a phone leaving is not an outage.

## The events

**EVT-5.** `asus.wan.changed`: a WAN unit's `connected`, `ip`, `real_ip`, `gateway`
or `protocol` changed.

**EVT-6.** `asus.router.rebooted` is judged from the uptime and asus-otel's own
monotonic clock, never the router's clock, which steps when NTP syncs and starts years behind on a
stock router that has just booted. With `u0` the uptime of the last `boottime` reading, `u1` the
uptime now, and `e` the seconds between the two reads on the collector's clock (COL-5), the router
rebooted when `u1 < u0`, or when `u1 + 2 × interval < u0 + e`: the uptime fell more than two
intervals behind the time that passed, which catches a reboot hidden by an outage longer than the
uptime it ended at. The event carries `previous.uptime` and `current.uptime`; its body gives the
boot time as asus-otel's clock less the uptime. `asus.router.unreachable` and
`asus.router.reachable`: `asus.router.up` changed (MET-5).
The first poll after start is the baseline for `asus.router.up` too, so a router that is down when
the process starts raises no `unreachable`, and the first poll that reaches it raises `reachable`.
`asus.firmware.changed`: the running firmware version changed.

**EVT-7.** `asus.port.changed`: a port's link went up or down, or its link rate
changed. `asus.vpn.changed`: a VPN unit went up or down, judged against its last known state, so
up, then an unknown state, then down is one `asus.vpn.changed`. A WAN unit, port
or VPN slot that appears in or disappears from the reading raises no event.

**EVT-8.** `asus.client.connected` and `asus.client.disconnected`, only when
`ASUS_OTEL_CLIENT_EVENTS` is on (CFG-8), with `asus.client.mac`, `asus.client.name`,
`asus.client.ip` and `asus.connection.type`: where the client is, or where it was when it left.
A client counts as connected by MET-11's rule, so it joins over a named connection type.

**EVT-10.** `asus.wlan.changed`: a radio or a guest network was turned on or off
(MET-16), with `asus.wlan.band`, and `asus.guest_wlan.index` for a guest network. Turning one off
is `WARN` (EVT-4).

**EVT-9.** No event is raised for a counter's growth, a gauge's ordinary movement (CPU,
memory, temperature, RSSI) or a speed test result. Those are metrics only.
