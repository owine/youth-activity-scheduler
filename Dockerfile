# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# --- Stage 1: build the React SPA ---
FROM node:26.13.1-alpine@sha256:6bd9ab43c0ec0190ca7b2d193906cb8b7edf6e7f4afa43ddeccd6452710bffb5 AS frontend-build
WORKDIR /build
# Corepack pins pnpm to the version recorded in package.json's `packageManager`
# field, so that field stays the single pnpm pin. Node 25+ no longer bundles
# Corepack, so install it from npm rather than relying on the base image.
# `enable pnpm` adds only the pnpm shim, leaving any yarn the image ships alone.
# renovate: datasource=npm depName=corepack
RUN npm install -g corepack@0.36.0 && corepack enable pnpm
# Cache deps separately. --frozen-lockfile means the image can only ever install
# the exact, already-reviewed versions in pnpm-lock.yaml; nothing is resolved
# fresh at build time, so a compromised release can't slip into the image.
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
# Build
COPY frontend/ ./
# Optional source-map upload to GlitchTip (frontend/vite.config.ts). URL, org
# and project only identify where to upload, so plain ARGs are fine. The auth
# token is a write credential: it comes in as a buildkit secret mounted into
# this one RUN as an env var, so it never lands in a layer or image history
# (buildkit's SecretsUsedInArgOrEnv lint flags the ARG/ENV alternative):
#   docker build --secret id=sentry_auth_token,src=/path/to/token ...
# Without the secret the env var is unset and the Vite plugin disables itself.
#
# No GIT_SHA here on purpose: maps are matched by debug ID, not release, so
# this layer stays cacheable across commits that don't touch frontend/.
#
# The upload goes through the `sentry` CLI SDK, which otherwise reports its own
# errors and traces to sentry.io. vite.config.ts defaults this too; setting it
# here keeps the opt-out independent of the config. Stage-local, so it never
# reaches the runtime image.
ENV SENTRY_CLI_NO_TELEMETRY=1
ARG SENTRY_URL
ARG SENTRY_ORG
ARG SENTRY_PROJECT
RUN --mount=type=secret,id=sentry_auth_token,env=SENTRY_AUTH_TOKEN \
    pnpm run build  # emits /build/dist with index.html + assets/

# --- Stage 2: uv, for build-time use only ---
# Named stage rather than a repeated inline image ref: the digest lives in one
# place, and Renovate's dockerfile manager tracks plain `FROM` (multi-stage
# included). An ARG would also deduplicate but `RUN --mount=from=${VAR}` is not
# a documented Renovate case, and a silently stale pin is worse than a repeat.
# Nothing COPYs from this stage, so it never reaches the final image.
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

# --- Stage 3: Python backend ---
FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS base

# UV_PYTHON_DOWNLOADS / UV_PYTHON_PREFERENCE: the venv must be built on this
# image's interpreter. Without them, a Python request the image can't satisfy
# (requires-python raised past the base tag, say) makes uv quietly download a
# managed CPython under /root and point the venv at it, an interpreter outside
# the digest pin that a non-root user can't reach. With them, that mismatch
# fails `uv sync`, and so the build.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system \
    PATH="/app/.venv/bin:${PATH}"

# APT_CLOSURE is a cache key, not a setting: CI passes a hash of the package
# set (name + version) the install below resolves to today, so this layer
# rebuilds when Debian ships a new build of any of them, a stable-security fix
# included. The RUN line itself never changes, so without the key the gha
# cache would serve the old builds until the base digest moves. Empty for
# local builds.
#
# libatomic1 is for Playwright, not for us: from playwright 1.65 its bundled
# Node driver links libatomic.so.1, which the slim image lacks. The image ships
# no browser (needs_browser sites drive a remote Browserless Chromium over CDP),
# but the Python client still starts that local driver to connect, so it is a
# runtime dependency.
#
# No curl: the HEALTHCHECK below probes with the interpreter instead, and curl
# was its only user. Its closure (libcurl, krb5, LDAP, libssh2, ...) was most of
# this layer and a steady source of scanner findings.
#
# The base image's pip goes too. uv builds the venv and nothing runs pip, but
# its vendored urllib3/setuptools/msgpack carry CVEs scanners report against
# the image. Deleting it here doesn't shrink the pull, since the base layer
# keeps the bytes; it takes that code off the filesystem the container runs.
# The removal sits after the first `&&` because CI's APT_CLOSURE step reads
# package names only up to there.
ARG APT_CLOSURE=
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates libatomic1 sqlite3 \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /usr/local/lib/python3.*/site-packages/pip /usr/local/lib/python3.*/site-packages/pip-*.dist-info \
      /usr/local/bin/pip /usr/local/bin/pip3*

WORKDIR /app

# Layer 1: install deps only (not the project). README.md is required by
# hatchling metadata validation even when the project itself isn't built here.
#
# uv arrives via a build-time bind mount rather than COPY, so the 46 MB binary
# is usable during the RUN and absent from the committed layer. Nothing at
# runtime invokes uv — CMD is `python -m yas all`.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --frozen --no-dev --no-install-project

# Layer 2: copy source and install the project itself.
COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --frozen --no-dev

RUN mkdir -p /data

ENV YAS_DATABASE_URL=sqlite+aiosqlite:////data/activities.db \
    YAS_DATA_DIR=/data

# Copy the SPA bundle into the static dir consumed by yas.web.spa_fallback
COPY --from=frontend-build /build/dist /app/static

# Bake the git commit SHA into the image so /healthz can report it.
# Placed at the very end so cache invalidation per-commit only rebuilds
# this trivial layer, not the heavy frontend/backend layers
# above. Default is "unknown" so non-CI builds still succeed.
ARG GIT_SHA=unknown
ENV YAS_GIT_SHA=$GIT_SHA

# --start-period covers boot: `all` mode applies Alembic migrations before
# uvicorn binds, so early probes are expected to fail. Failures inside the
# start period don't count toward --retries and don't mark the container
# unhealthy, which keeps a slow migration from looking like a runtime fault.
#
# Note this probes /healthz, which is shallow (status/git_sha/version). It
# deliberately does NOT check the worker — a stalled worker leaves the
# container healthy. That's covered by the process exiting instead: see
# yas.__main__._supervise. A worker loop absorbs an occasional failed tick but
# exits after MAX_CONSECUTIVE_FAILURES in a row (yas.worker.loop_guard), and a
# failed heartbeat exits at once. Docker's HEALTHCHECK only sets a status
# label, it never restarts anything; recovery comes from
# `restart: unless-stopped` reacting to the exit.
#
# The probe is the venv's interpreter rather than curl, so the image needs no
# HTTP client of its own. Exec form, no shell: open() raises on a refused
# connection, a timeout, or any non-2xx (HTTPError), and an uncaught exception
# exits 1, which is the code Docker reads as unhealthy (`curl -f` semantics).
# Its own timeout stays under --timeout so a hang reports as a failed probe.
# The empty ProxyHandler keeps the probe off any proxy: urllib honours
# HTTP_PROXY (any case) and only skips it for hosts NO_PROXY names, so a proxied
# deployment would otherwise route localhost through the proxy and report a
# healthy server as down.
HEALTHCHECK --interval=30s --timeout=3s --retries=3 --start-period=30s \
  CMD ["python", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://localhost:8080/healthz', timeout=2)"]

CMD ["python", "-m", "yas", "all"]
