---
description: 'Python conventions for this repo'
applyTo: 'kubed/**/*.py,scripts/**/*.py,tests/**/*.py'
---
# Python conventions

Applies to every `.py` file here. Cross-cutting review priorities are in
[copilot-instructions.md](../copilot-instructions.md); this file is the
language-specific rules. These are hard conventions — flag violations.

## The supported range is whatever `pyproject.toml` declares

`requires-python` is the floor, and the test matrix sweeps the whole range. A newer syntax or
stdlib feature is a **build break on the oldest supported interpreter**, not a style question.
Raising the floor is its own PR, deliberately, never a side effect.

- A glob ending in `**` matches directories only before 3.13, so in code always write
  `dir/**/*`.
- `X | Y` in an annotation is fine **because every module starts with
  `from __future__ import annotations`**. Used at runtime — `isinstance(x, A | B)`,
  a `TypeAlias` value, a pydantic field evaluated eagerly — it needs care.

## Dependencies are a table in the spec

The runtime dependencies are exactly the table in `docs/superpowers/specs/package.md` (PKG-6).
Importing a package that only arrives transitively is a finding; a new dependency is a new row
there first. Nothing outside the `profiles` extra imports `pyroscope`.

## The router is read, never changed

On `AsusRouter`, only `async_connect`, `async_get_identity`, `async_get_data` (always with
`force=True`) and `async_disconnect` are called. Any other method — an action, a setting, a
reboot — is a blocker, whatever the reason.

## Style

- `from __future__ import annotations` at the top of every new module.
- `pathlib` over `os.path`; f-strings over `%` or `.format`.
- Module docstrings explain *why the module exists*, not a restatement of the names inside it.
- ruff is the linter and the gate, run as `ruff check .` and `ruff format --check .` over the
  whole checkout, tests included.

## Errors

- Never swallow an exception to return a falsy value. A silent empty result is
  indistinguishable from a real one, and a stale reading must never look live.
- Never put a password, a session token, a URL with credentials or a raw router response into an
  exception message or a log line.

## Tests

- `tests/` runs with no network. The router is a fake answering from scrubbed fixtures, and the
  output is the OpenTelemetry SDK's in-memory reader and exporter; nothing else is mocked.
- Test through the real entry point, not only the helper.
- `asyncio_mode = "auto"`, so an `async def test_` needs no decorator.
