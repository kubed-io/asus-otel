# Router fixtures

What the fake router (`tests/fake_router.py`) answers with: one file per AsusRouter data
category, plus `identity.json`, in the stored form `scripts/fixtures.py` documents.

| Files | Source |
| --- | --- |
| `identity.json`, `firmware.json`, `boottime.json`, `cpu.json`, `ram.json`, `temperature.json`, `network.json`, `wan.json`, `ports.json`, `clients.json`, `openvpn_client.json`, `openvpn_server.json`, `wireguard_client.json`, `wireguard_server.json`, `vpnc.json`, `wlan.json`, `gwlan.json` | Recorded from a router on stock firmware, branch 388 (`3.0.0.4.388`), with `python scripts/fixtures.py record <dir>`. Each reading was scrubbed in memory before it was written, then every file was read by hand before it was committed. |
| `sysinfo.json`, `speedtest_result.json` | Synthetic, written by hand after AsusRouter's own parsers. Stock 388 firmware answers both categories with nothing. |

In `firmware.json`, `webs.required` is the minimum firmware the router requires, a 384 build. The
running build is `current`, a 388 one.

Every value is a documentation value: addresses in `192.0.2.0/24`, `198.51.100.0/24`,
`203.0.113.0/24` and `2001:db8::/32`, MACs starting `02:00:00`, names `device-<n>` or under
`example.com`, secrets `redacted`, times in UTC. Client vendor names (the MAC's maker, or the
DHCP vendor class) are kept. `tests/test_fixtures.py` fails on anything else.

To refresh them, record into a scratch directory, read every file, and copy all but the two
synthetic files over these.
