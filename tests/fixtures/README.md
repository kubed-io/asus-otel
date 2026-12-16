# Router fixtures

What the fake router (`tests/fake_router.py`) answers with: one file per AsusRouter data
category, plus `identity.json`, in the stored form `scripts/fixtures.py` documents.

| Files | Source |
| --- | --- |
| `sysinfo.json`, `speedtest_result.json` | Synthetic, always. The stock-firmware router these were recorded from answers both with nothing, so they are written by hand after AsusRouter's own parsers. |
| every other file | Recorded with `python scripts/fixtures.py record <dir>`, which scrubs each reading in memory, then read by hand before it is committed. Until a category is recorded, its file is synthetic. |

Every value is a documentation value: addresses in `192.0.2.0/24`, `198.51.100.0/24`,
`203.0.113.0/24` and `2001:db8::/32`, MACs starting `02:00:00`, names `device-<n>` or under
`example.com`, secrets `redacted`. `tests/test_fixtures.py` fails on anything else.
