# The asus-otel spec

What asus-otel does, one area per file. Each requirement is numbered, says one thing, and is true
of the code unless it is tagged *(proposed)*. An agent that reads every file here can rebuild the
project: the requirements and use cases are in the area files.

The spec holds the present only. Why a requirement is the way it is, and what it replaced, is in
the dated designs and plans in [plans/](../plans/), each of which opens with a History header naming
the requirement ids that hold it now. Setting up the repo, running the tests and shipping are in
CONTRIBUTING.md.

## Areas

| Area | IDs | Covers |
|---|---|---|
| [Package](package.md) | PKG | The distribution, its import path and CLI, the namespace, the Python range, dependencies, versions, publishing, the release notes |
| [Repository](repository.md) | REPO | The files every kubed-io Python repo carries, CI, the image build, tests and their seams, public hygiene |
| [Config](config.md) | CFG | Every setting, where it is read from, its default, and how secrets are held |
| [Collector](collector.md) | COL | Reading the router: the session, the poll loop, categories, failures, and the read-only rule |
| [Metrics](metrics.md) | MET | Every instrument: name, kind, unit, attributes, its source, and the resource it carries |
| [Events](events.md) | EVT | Change events as OpenTelemetry log records: what changes raise one, and what each carries |
| [Runtime](runtime.md) | RUN | The process and its image: the CLI commands, health endpoints, logging, shutdown |

An area file avoids the names of a GitHub wiki's top-level pages (`Home`, `Configuration`), so the
folder can move into a wiki later without a page answering to two addresses.

## Ids

- An id is the area's prefix and a number: `PKG-3`. Numbers count up within an area and are never
  reused. A removed requirement leaves a gap.
- A requirement that is not built yet is written like the others and tagged *(proposed)*. The tag
  comes off in the change that builds it. A proposed requirement that replaces a built one names
  it.
- A behaviour change edits its area file in the same change.
- Each rule has one owner, the area whose subject it is. Another area that needs it links the id
  instead of restating it.
- Requirements cite each other by id, and code by symbol name (`kubed.asus_otel.__version__`),
  never by line number.
- Statements only: present tense, no dates, issue numbers or history. The repository is public, so
  no hostnames, addresses or personal names. The maintainer is Dr K. Examples use
  `router.example.com` and the documentation ranges `192.0.2.0/24` and `198.51.100.0/24`.
