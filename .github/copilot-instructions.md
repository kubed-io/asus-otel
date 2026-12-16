# Copilot Instructions

Read `AGENTS.md` and `CONTRIBUTING.md` before reviewing or editing code in this repository.

## Key rules

- `kubed/` is a PEP 420 namespace package and must never contain `__init__.py`.
- Python 3.11 is the floor; avoid 3.12+ syntax.
- The collector only reads the router: on `AsusRouter`, nothing but `async_connect`,
  `async_get_identity`, `async_get_data` (always `force=True`) and `async_disconnect`.
- No password, session token or raw router reading in a log, an event, a metric, an error message
  or a committed file. Every fixture passes through the scrubber.
- The runtime dependencies are exactly PKG-6's table in `docs/superpowers/specs/package.md`.
- Never edit published sections of `CHANGELOG.md`; add user-visible entries only under
  `[Unreleased]`, or apply the `no changelog` label for internal-only changes.
- Run `ruff check .`, `ruff format --check .` and `pytest` before pushing.
- This repository is public: the maintainer is Dr K, and no real hostname, address, personal name,
  email or credential appears anywhere. Examples use `router.example.com` and the documentation
  address ranges.
