# Two stages, and the thing that passes between them is a VIRTUALENV.
#
# Dependencies are installed before the source, so that layer is keyed on
# pyproject.toml and scripts/requirements.py rather than on every commit.
# .git is in the build context because setuptools_scm derives the version from
# git history.
ARG PY_VERSION=3.15

# ---- builder: python:${PY_VERSION} carries git (for setuptools_scm) and a
#      toolchain for any dependency without a wheel on the target architecture.
FROM python:${PY_VERSION} AS builder

WORKDIR /app

# Everything installs in here, and this is what the runner receives.
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

# The only two files that decide the dependency set.
COPY pyproject.toml ./
COPY scripts/requirements.py ./scripts/

# Busts the dependency layer when a runtime dependency publishes a newer release
# (build-image's `fresh`, in image.yml).
ARG DEPS_FRESH

# The runtime dependencies and the profiles extra, read out of pyproject.toml
# rather than restated here. [build] and [test] are tooling.
RUN <<'SHELL'
set -eu
pip install --no-cache-dir --upgrade pip
python scripts/requirements.py runtime --extra profiles > /tmp/requirements.txt
pip install --no-cache-dir -r /tmp/requirements.txt
SHELL

# Then our own code, which changes on every commit and installs in seconds.
COPY . .

RUN <<'SHELL'
set -eu
git config --global --add safe.directory /app
# .dockerignore leaves tracked files out of the context, which git sees as deleted and
# setuptools_scm reads as a dirty tree (a bumped dev version). Restore them.
git checkout -- .
pip install --no-cache-dir .
# pip is a build tool and does not belong in the production image.
pip uninstall --yes pip
SHELL

# ---- runner: slim, receiving only /opt/venv. No git, no toolchain, no source.
FROM python:${PY_VERSION}-slim AS runner

COPY --from=builder /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

# Fail the build if a dependency cannot load on -slim: pyroscope-io ships a native
# library, which only this image can prove loads (RUN-8).
RUN python -c "import pyroscope; from kubed.asus_otel.main import cli"

# The health endpoint (RUN-4).
EXPOSE 8000
# Numeric UID so Kubernetes runAsNonRoot can verify the container without lookup.
USER 65534

ENTRYPOINT ["asus-otel"]
