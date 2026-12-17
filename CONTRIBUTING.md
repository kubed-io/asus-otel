# Contributing

## Getting set up

```bash
git clone git@github.com:kubed-io/asus-otel.git
cd asus-otel
uv venv && uv pip install -e ".[test,profiles]"
```

`kubed/` is a **PEP 420 namespace package** and has no `__init__.py`. That is what lets
`kubed.asus_otel` install beside the other kubed-io packages.

The version comes from git tags through setuptools_scm, so a clone needs its history: a shallow
clone installs as `0.1.devN`.

## Where things live

[AGENTS.md's layout table](AGENTS.md#layout) names every path and what it owns. What the project
does is [the spec](docs/superpowers/specs/Specification.md): one file per area with numbered
requirements, each true of the code or marked *(proposed)*. When behaviour changes, the spec
changes in the same pull request, and `tests/test_spec.py` fails on a duplicate id or a citation of
an id that does not exist. Designs and plans are dated files in `docs/superpowers/plans/`.

## Signed commits

Every commit is signed. A pull request with an unverified commit does not merge.

## Pull requests

Work on a branch and open a pull request against `main`. A pull request is assigned to its author
and needs a new `[Unreleased]` changelog entry, or the `no changelog` label. Every change needs the
owner's review. A draft runs no checks; marking it ready starts them.

## What CI checks

`pr.yml` runs every gate a pull request must pass, in one run, under these check names:

| Check | What it runs |
|---|---|
| `PR Tasks` | assigns the author, and fails without a changelog entry or the `no changelog` label |
| `Lint / Ruff` | `ruff check` and `ruff format --check` over the whole checkout |
| `Lint / Dependency Audit` | `pip-audit` over the runtime dependencies and the `profiles` extra |
| `Lint / Dockerfile Lint` | `hadolint` over the `Dockerfile`, with `.hadolint.yaml` |
| `Test / Test (3.11)`, `Test / Test (3.15)` | pytest on the floor and the newest interpreter |
| `Test / Test results` | every test leg as one: the required check |
| `Unit test results` | the test report, each failing test annotated where it fails |
| `Package / Package` | builds the sdist and wheel, checks the metadata, installs the wheel clean |
| `Checks` | collects what failed into the `checks-report` artifact; it never gates |

`quality.yml` runs on its own pull request trigger, so code scanning can compare a pull request
with `main`: `CodeQL` (Python and Actions) and `Workflow Audit` (zizmor). On `main`, `test.yml`
sweeps every interpreter from 3.11 to 3.15, and `image.yml` builds and pushes the image for amd64
and arm64. A pull request never builds the image.

A deliberate exception to any check is recorded with its reason in `.hadolint.yaml` or
`.github/zizmor.yml`, never as a bare ignore.

## Releasing

A merge to `main` releases at its pull request's `release:patch`, `release:minor` or
`release:major` label; a pull request without one releases nothing. `publish.yml` also runs by hand,
first as a dry run. It tests every interpreter, tags the version, pushes `kubed/asus-otel:<tag>`,
and creates the GitHub Release with the wheel and sdist attached. Nothing goes to PyPI.

## The changelog

`CHANGELOG.md` is not a work log. **It is the release notes**, verbatim: `publish.yml` hands the
`[Unreleased]` section to `duplocloud/version-bump`, which stamps a version heading on it and puts
it straight into the GitHub Release. Write for the stranger who reads it:

- **One short line per entry**, saying what someone can now do. Not a paragraph, not the reasoning,
  not what it replaced.
- **Internal work earns no line at all**: CI, refactors, dependency bumps, tests, docs. The pull
  request takes the **`no changelog`** label instead.
- **Only `Added` / `Changed` / `Fixed` / `Removed`**, in that order, and only the ones you have.
  Only a **BREAKING:** entry may run long.

Two rules about *where* you write:

- **Only ever edit `[Unreleased]`.** Every section below it carries a version number and is
  immutable.
- **Never add a version heading or bump a version.** Versions come from git tags, and the release
  flow owns them.

## Before you push

```bash
.venv/bin/pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
uvx zizmor .github/
```

`AGENTS.md` carries the rules that are easy to break by accident. Read it before touching the
collector, a dependency or a fixture.
