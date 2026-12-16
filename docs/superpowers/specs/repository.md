# Repository

The files around the code: what every kubed-io Python repository carries, the CI that guards it,
how the image is built, how the tests are shaped, and what may never be committed. hotline and
quick-mcp are the reference repositories; where this file says "as in hotline", the builder copies
hotline's file and changes only the names.

## Use cases

- An agent opens the repository cold, reads `AGENTS.md`, and knows the layout, the rules that are
  easy to break, and the commands that prove a change.
- A pull request gets the same checks, with the same names, as every other kubed-io repository, so
  the organisation's branch ruleset applies unchanged.

## The files for people and agents

**REPO-1.** *(proposed)* `README.md` is for a person deciding whether to use asus-otel: what it
is, what you see with it, how to run it. It advertises; it holds no design reasoning, status
notes or "not built yet" lists.

**REPO-2.** *(proposed)* `AGENTS.md` is for coding agents: what the repo is, a layout table of
every path and what it owns, the non-negotiable rules, the local verification commands, and
**Learned invariants**, one bullet per rule a change established that is easy to break.
`.github/copilot-instructions.md` points at `AGENTS.md` and `CONTRIBUTING.md` and repeats only the
key rules.

**REPO-3.** *(proposed)* `CONTRIBUTING.md` holds getting set up, where things live (pointing at
`AGENTS.md`'s layout table), what CI checks and under which check names, the changelog rules, and
what to run before pushing.

**REPO-4.** *(proposed)* `CHANGELOG.md` follows Keep a Changelog with an `[Unreleased]` section.
Entries are one short user-facing line under `Added`, `Changed`, `Fixed` or `Removed`, in that
order. Internal work takes the `no changelog` label instead.

**REPO-5.** *(proposed)* `.github/instructions/` holds the path-scoped instruction files the other
repositories carry: `python.instructions.md`, `yaml.instructions.md` and
`github-workflows.instructions.md`.

**REPO-6.** *(proposed)* The spec is `docs/superpowers/specs/`, the designs and plans
`docs/superpowers/plans/` (Specification.md's rules). There is no wiki submodule.

## Repository settings files

**REPO-7.** *(proposed)* The repository carries, as in hotline: `.gitignore`, `.gitattributes`,
`.dockerignore` (which keeps `.git`, since setuptools_scm needs it), `.hadolint.yaml` (each ignored
rule with its reason), `renovate.json`, `.github/dependabot.yml` (GitHub Actions, pip and Docker,
weekly, labelled `dependencies` and `no changelog`), `.github/zizmor.yml`, `.github/assign.yml`
and `.github/CODEOWNERS` (every path owned by the maintainer, as in hotline).

## CI

**REPO-8.** *(proposed)* The workflows are quick-mcp's set plus hotline's `image.yml`: `pr.yml`,
`lint.yml`, `test.yml`, `package.yml`, `quality.yml`, `publish.yml`, `renovate.yml`, `pr-labels.yml`, `image.yml`,
and the agent workflows `agent-issue.yml`, `agent-pr.yml` and `agent-review.yml`, which call
`kubed-io/actions`. There is no `wiki.yml`.

**REPO-9.** *(proposed)* `pr.yml` runs PR Tasks (assign, changelog check), Lint, Test and Package,
and drafts run none of them. Test runs the floor and the newest interpreter on a pull request,
and every interpreter in the range on `main` and on a release. One gate job, `Test results`,
stands for every leg, and it is the check a ruleset requires.

**REPO-10.** *(proposed)* Lint runs `ruff check .`, `pip-audit` over the runtime dependencies, and
`hadolint` over the `Dockerfile`. `quality.yml` runs CodeQL (Python and Actions) and zizmor. A
deliberate exception to any of them is recorded with its reason in `.hadolint.yaml` or
`.github/zizmor.yml`, never as a bare ignore.

**REPO-11.** *(proposed)* `image.yml` builds the multi-architecture image (amd64 and arm64) with
`kubed-io/actions/build-image` on pushes to `main` and on releases, not on every pull request.

**REPO-12.** *(proposed)* Every `uses:` pins the action's newest major, and every job names its
runner image (`ubuntu-26.04`), never `ubuntu-latest`. `kubed-io/*` and `duplocloud/*` actions
are pinned to `@main`.

## Tests

**REPO-13.** *(proposed)* `pyproject.toml` configures pytest (`asyncio_mode = "auto"`,
`testpaths = ["tests"]`, `pythonpath = ["."]`) and ruff as hotline does: target the floor
interpreter, the same rule selection, and Markdown excluded from formatting.

**REPO-14.** *(proposed)* Tests cut at two seams and nowhere else. At the router, a fake stands in
for `asusrouter.AsusRouter` and answers each data category from recorded fixtures. At the output,
the OpenTelemetry SDK's in-memory metric reader and log exporter collect what was emitted. Every
behaviour test drives the real poll loop between the two.

**REPO-15.** *(proposed)* No test reaches a network. A fixture recorded from a real router passes
through asus-otel's own scrubber before it is committed, which drops the login exchange and
replaces every MAC address, IP address, hostname, device name, serial number and token with a
documentation value. Unspecified addresses (`0.0.0.0`, `::`) and contiguous netmasks are kept, as
they cannot identify a host. A test fails when a committed fixture holds any other address outside
the documentation ranges, or a MAC outside the locally administered range.

**REPO-16.** *(proposed)* `tests/test_packaging.py` fails when `kubed/` gains an `__init__.py` or a
package under `kubed/asus_otel` is missing from `[tool.setuptools].packages`.

**REPO-17.** *(proposed)* A test fails when the code calls any AsusRouter method other than the
reads COL-2 allows.

## Public hygiene

**REPO-18.** *(proposed)* Nothing committed names a real host, a real address, a personal name or
email, or a credential: not in code, fixtures, examples, docs or commit messages. The maintainer
is Dr K; examples use `router.example.com` and the documentation address ranges.
