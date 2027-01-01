# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
  These ARE the release notes. One SHORT line per entry, written for a user —
  never a paragraph. Say what someone can now do, not how it was built and not
  why. Only **BREAKING:** may stretch. Internal work — CI, refactors, tests,
  types, docs — usually earns no line at all, and never more than a terse one.
  Deeper detail lives in AGENTS.md or the PR, not here.

  Entries go under Added, Changed, Fixed or Removed, in that order, and only the
  ones a release has.

  ONLY EVER EDIT THE [Unreleased] SECTION. Every section below it carries a
  version number and is IMMUTABLE — those notes shipped with a release and must
  never be reworded, reordered, or removed. Add new work under [Unreleased].
  publish.yml (duplocloud/version-bump) rolls [Unreleased] into a dated version
  section at release time. See CONTRIBUTING.md / AGENTS.md.
-->

## [Unreleased]

### Added

- Every setting also has a flag, and a config file can hold them.
- `LOG_FORMAT=json` writes the log as JSON.

### Changed

- The log goes to stderr, with UTC times; stdout has only what a command prints.

## [0.4.0] - 2026-12-17

### Changed

- Profiles cost far less CPU: 20 samples a second and one upload a minute, set with `ASUS_OTEL_PROFILE_SAMPLE_RATE`.

## [0.3.0] - 2026-12-17

### Added

- A `wlan` group: each radio and guest network on or off, with its SSID, security, channel and width.
- An `asus.wlan.changed` event when a radio or guest network is turned on or off.
- Each WAN unit's DNS servers and primary flag, which unit carries the traffic, and the dual-WAN mode.
- `ASUS_OTEL_CLIENT_HOLD`: a device the router drops for a moment stays connected, under its name.

## [0.2.0] - 2026-12-17

### Added

- With `client` on, each device's address, vendor, band, link rate and connection time, for a network map table.

## [0.1.1] - 2026-12-17

### Fixed

- The image reports its own release version.
- Series keep one `instance`, the router's name, across restarts.

## [0.1.0] - 2026-12-17

### Added

- Report a stock-firmware ASUS router's state as OpenTelemetry metrics over OTLP/JSON.
- Metric groups: router, system, temperatures, traffic, WAN, ports, clients, VPNs, last speed test.
- Change events as log records: reboots, WAN, port, VPN, firmware, reachability, opt-in clients.
- `asus-otel check` prints what each category reads on your router, with no collector needed.
- `/health` and `/ready` endpoints for Kubernetes probes.
- Optional CPU and memory profiles to Pyroscope.
- A multi-architecture image, `kubed/asus-otel`, that exits cleanly within ten seconds of a stop.
