# Youth Activity Scheduler (yas)

Self-hosted crawler + alerter for youth activity / sports / enrichment websites.
See `docs/superpowers/specs/` for the design spec.

## Quickstart (Docker, prod)

The base compose pulls a pre-built multi-arch image from GHCR
(`ghcr.io/owine/youth-activity-scheduler:latest`, the newest release).
No local build — just pull and run:

```bash
cp .env.example .env
echo "YAS_ANTHROPIC_API_KEY=sk-ant-…" >> .env
docker compose pull
docker compose up -d
curl http://localhost:8080/healthz
```

This runs a single container (`python -m yas all`) with the API and the
background worker in one process.

> **Upgrading from a release before the single-container layout?** Earlier
> versions ran two containers, `yas-api` and `yas-worker`. Compose only
> reconciles services it still knows about, so it will **not** remove them on
> its own — pass `--remove-orphans` once:
>
> ```bash
> docker compose pull
> docker compose up -d --remove-orphans
> docker compose ps          # expect exactly one container
> ```
>
> Forgetting the flag fails safe rather than silently: compose prints an
> `orphan containers` warning, and the new container cannot start because the
> old `yas-api` still holds port 8080 (`Bind for 0.0.0.0:8080 failed: port is
> already allocated`). You are left with the old pair still serving and a
> failed deploy — re-run with the flag. If you publish the API on a different
> port than the old stack did, that collision won't occur and both would run
> at once, so use the flag regardless.

To upgrade later: `docker compose pull && docker compose up -d`.

Available image tags:
- `:latest` — the newest release (default)
- `:1.2.3` / `:1.2` / `:1` — a release, or the newest release in that minor /
  major line. Pin one of these for production.
- `:main` — main HEAD (bleeding edge; ahead of `latest` between releases)
- `:sha-<full>` / `:sha-<short>` — a specific main commit

Releases are cut by publishing a GitHub Release tagged `vX.Y.Z`, normally the
draft release-drafter keeps up to date from merged PR titles. That doesn't
rebuild anything: `.github/workflows/release.yml` retags the exact image `main`
already built and tested for that commit, so `:1.2.3` and that commit's `:sha-`
tag share one digest. The running app reports its commit, not a release number,
at `/healthz` and in the UI footer.

### Local dev (build from source)

For iterating on uncommitted source, layer in `docker-compose.dev.yml` to
swap the `image:` for a local `build: .`:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

### Separate api / worker containers (opt-in)

If you want independent crash domains, or to scale the worker separately, use
the split layout. It replaces the base file rather than layering onto it —
compose can add and modify services but cannot remove one, so there's no way
to switch off `yas` from an overlay:

```bash
docker compose -f docker-compose.split.yml up -d
```

It uses a named volume rather than `./data`, so it needs no macOS overlay.

### Local dev on macOS

Docker Desktop's VirtioFS bind mount doesn't fully honor SQLite's locking
primitives; you'll see sporadic `disk I/O error`. Real Linux deployments are
unaffected. The single-container layout removes cross-process contention, but
one process still holds a connection pool — several connections to the same
file — so keep using the overlay that switches `./data` to a Docker-managed
named volume:

```bash
# pulls from GHCR
docker compose -f docker-compose.yml -f docker-compose.macos.yml up -d

# or build locally + macOS volume override
docker compose \
  -f docker-compose.yml \
  -f docker-compose.macos.yml \
  -f docker-compose.dev.yml \
  up --build

# inspect the db (it's inside the named volume, not on the host)
docker compose -f docker-compose.yml -f docker-compose.macos.yml \
    exec yas sqlite3 /data/activities.db '.tables'
```

## Quickstart (local)

```bash
uv sync
cp .env.example .env
echo "YAS_ANTHROPIC_API_KEY=sk-ant-…" >> .env
mkdir -p data
uv run python -m yas all
```

## Managing sites

Sites and their tracked pages are registered via HTTP. The API is un-authed and
bound to the container network; expose it only on trusted hosts.

```bash
# Register a site with one tracked schedule page.
curl -sS -X POST localhost:8080/api/sites \
  -H 'content-type: application/json' \
  -d '{
    "name": "Example Sports",
    "base_url": "https://example.com/",
    "needs_browser": false,
    "pages": [{"url": "https://example.com/schedule", "kind": "schedule"}]
  }'

curl localhost:8080/api/sites              # list
curl localhost:8080/api/sites/1            # one site with pages
curl -X POST localhost:8080/api/sites/1/crawl-now   # schedule now
curl -X DELETE localhost:8080/api/sites/1  # remove site + pages + offerings
```

`robots.txt` is **ignored by default**. Set `crawl_hints: {"respect_robots": true}`
on a site to opt in.

The scheduler ticks every 30s and crawls pages whose `next_check_at` is in the
past, respecting `site.default_cadence_s` after each successful crawl.

## Discovering pages on a site

If you don't know which exact URLs have programs on them, register the site
with just `base_url` and call `/discover`:

```bash
curl -sS -X POST localhost:8080/api/sites \
  -H 'content-type: application/json' \
  -d '{"name":"Some Club","base_url":"https://example.org/","needs_browser":true}'

curl -sS -X POST localhost:8080/api/sites/1/discover | jq .
```

Discovery checks `/sitemap.xml` and extracts internal links from the seed
page, feeds each candidate's title + meta description to Claude Haiku, and
returns a ranked list of likely program-detail pages. PDFs are surfaced
with `"kind": "pdf"` but are not yet trackable (PDF crawling is a future
phase). HTML candidates can be added to tracking with the existing
`POST /api/sites/{id}/pages` endpoint.

Typical discovery cost: ~$0.02/call. The endpoint is read-only — it never
adds pages automatically. Override defaults per call:

```bash
curl -sS -X POST localhost:8080/api/sites/1/discover \
  -H 'content-type: application/json' \
  -d '{"min_score": 0.7, "max_candidates": 5}'
```

## Managing kids and matches

Kids, watchlists, unavailability blocks, and enrollments are all HTTP-managed.
Matches are computed automatically — any mutation of a kid, offering, block,
or enrollment triggers a rematch. A daily sweep at `YAS_SWEEP_TIME_UTC` (default
`07:00`) re-matches all active kids to catch date-based shifts.

```bash
# Create a household with a home address (geocoded immediately via Nominatim).
curl -sS -X PATCH localhost:8080/api/household -H 'content-type: application/json' \
  -d '{"home_address":"2045 N Lincoln Park W, Chicago, IL","default_max_distance_mi":20}'

# Create a kid. DOB drives age at offering start_date; school schedule drives
# an auto-materialized no-conflict gate during school weekdays.
curl -sS -X POST localhost:8080/api/kids -H 'content-type: application/json' -d '{
  "name":"Sam","dob":"2019-05-01","interests":["baseball"],
  "school_weekdays":["mon","tue","wed","thu","fri"],
  "school_time_start":"08:00","school_time_end":"15:00",
  "school_year_ranges":[{"start":"2026-09-02","end":"2027-06-14"}]
}'

# Read matches, ordered by score desc.
curl 'localhost:8080/api/matches?kid_id=1'

# Add a wildcard watchlist entry — hits bypass all hard gates because
# watchlist entries represent manually-verified programs.
curl -X POST localhost:8080/api/kids/1/watchlist -H 'content-type: application/json' \
  -d '{"pattern":"t*ball*","priority":"high"}'

# Mark an enrollment — status=enrolled creates a linked unavailability block
# so conflicting offerings stop matching.
curl -X POST localhost:8080/api/enrollments -H 'content-type: application/json' \
  -d '{"kid_id":1,"offering_id":42,"status":"enrolled"}'
```

Geocoding: the worker geocodes new location addresses every
`YAS_GEOCODE_TICK_S` (default 5 min). Nominatim is rate-limited to 1 req/s per
policy. Addresses that can't be resolved are recorded in `geocode_attempts` so
they're not retried until they change.

## Alerting

Alerts can be delivered via email (SMTP), Home Assistant webhooks, ntfy.sh, and Pushover.
Channels are configured by storing JSON in household settings.

### Configuring channels

Channels are enabled by setting JSON config in the household via `PATCH /api/household`:

**Email (SMTP):**
```bash
curl -sS -X PATCH localhost:8080/api/household -H 'content-type: application/json' \
  -d '{
    "smtp_config_json": {
      "transport": "smtp",
      "host": "smtp.gmail.com",
      "port": 587,
      "use_tls": true,
      "username": "your-email@gmail.com",
      "from_addr": "your-email@gmail.com",
      "from_name": "Youth Activity Scheduler",
      "to_addrs": ["you@example.com"]
    }
  }'
```

The SMTP password comes from `"password_value"` in the config if set, else from the
`YAS_SMTP_PASSWORD` environment variable. `from_name` is the sender display name shown by
mail clients; it defaults to `Youth Activity Scheduler` when omitted.

**Pushover:**
```bash
curl -sS -X PATCH localhost:8080/api/household -H 'content-type: application/json' \
  -d '{
    "pushover_config_json": {
      "user_key": "your-pushover-user-key"
    }
  }'
```

Set environment variable `YAS_PUSHOVER_API_TOKEN` to enable Pushover delivery.

**Home Assistant:**
```bash
curl -sS -X PATCH localhost:8080/api/household -H 'content-type: application/json' \
  -d '{
    "ha_config_json": {
      "webhook_url": "https://your-ha-instance/api/webhook/yas-alerts"
    }
  }'
```

**ntfy.sh:**
```bash
curl -sS -X PATCH localhost:8080/api/household -H 'content-type: application/json' \
  -d '{
    "ntfy_config_json": {
      "topic": "my-yas-alerts",
      "base_url": "https://ntfy.sh"
    }
  }'
```

### Testing email delivery locally

Use the Mailpit SMTP server sidecar for local email testing. Run:

```bash
docker compose -f docker-compose.yml \
               $([ $(uname) = Darwin ] && echo '-f docker-compose.macos.yml') \
               -f docker-compose.smoke.yml \
               up -d
```

Configure SMTP to point to Mailpit:
```bash
curl -sS -X PATCH localhost:8080/api/household -H 'content-type: application/json' \
  -d '{
    "smtp_config_json": {
      "transport": "smtp",
      "host": "mailpit",
      "port": 1025,
      "secure": false
    }
  }'
```

View sent emails in the Mailpit web UI at http://localhost:8025.

### Previewing digests

Preview what a daily digest would contain (without sending) via:

```bash
curl -sS 'localhost:8080/api/digest/preview?kid_id=1' | jq .
```

Response includes `subject`, `body_plain`, and `body_html` fields.

## Web UI

A read-only React dashboard ships in this repo under `frontend/`. In production, FastAPI serves the built bundle at `/`.

### Dev loop (two terminals)

```bash
# Terminal 1: backend
docker compose up -d  # or: python -m yas api

# Terminal 2: frontend with hot reload
cd frontend
# Corepack pins pnpm to the version in package.json's packageManager field.
# Node 25+ no longer bundles it, so install it once from npm.
# .nvmrc pins Node — fnm auto-switches on cd.
npm install -g corepack && corepack enable pnpm
pnpm install
pnpm run dev
# Open http://localhost:5173 — Vite proxies /api to :8080
```

### Theme

Matches your OS light/dark mode by default. Click the sun/moon/monitor icon in the top bar to override; the choice is saved to localStorage.

### Build

```bash
cd frontend && pnpm run build      # emits frontend/dist/
# dev.yml supplies the `build:`; the base file only pulls from GHCR.
docker compose -f docker-compose.yml -f docker-compose.dev.yml build yas
```

### End-to-end tests

```bash
./scripts/e2e_phase5a.sh           # builds, seeds, runs Playwright, tears down
```

### What's in 5a / 5b

- 5a (this slice): read-only Inbox, Kid matches, Watchlist, Sites, Settings
- 5b: Add Site wizard, alert ack/dismiss, settings editing, notifier config UI

## Configuration

All app settings load from environment variables prefixed `YAS_` (Pydantic
`BaseSettings`). Defaults live in `src/yas/config.py`.

### Minimum to run a container

```bash
docker run -e YAS_ANTHROPIC_API_KEY=sk-ant-... \
  -p 8080:8080 -v yas-data:/data \
  ghcr.io/owine/youth-activity-scheduler:latest
```

### Required

| Var | Purpose |
|---|---|
| `YAS_ANTHROPIC_API_KEY` | LLM calls (extraction, discovery, digest top-line). No default — startup fails if unset. |

### Set by the Dockerfile (already baked in)

| Var | Default | Purpose |
|---|---|---|
| `YAS_DATABASE_URL` | `sqlite+aiosqlite:////data/activities.db` | DB connection string |
| `YAS_DATA_DIR` | `/data` | Data root |
| `YAS_GIT_SHA` | commit SHA at build (or `unknown`) | Reported by `/healthz`; the error-reporting `release` |

Override only if you know why (e.g., pointing at an external Postgres).

### Optional (defaults in `src/yas/config.py`)

**HTTP / logging**

| Var | Default |
|---|---|
| `YAS_HOST` | `0.0.0.0` |
| `YAS_PORT` | `8080` |
| `YAS_LOG_LEVEL` | `INFO` (`DEBUG`/`WARNING`/`ERROR`) |

**Worker**

| Var | Default |
|---|---|
| `YAS_WORKER_HEARTBEAT_INTERVAL_S` | `10` |
| `YAS_WORKER_HEARTBEAT_STALENESS_S` | `60` |

**Crawl scheduler**

| Var | Default |
|---|---|
| `YAS_CRAWL_SCHEDULER_ENABLED` | `true` |
| `YAS_CRAWL_SCHEDULER_TICK_S` | `30` |
| `YAS_CRAWL_SCHEDULER_BATCH_SIZE` | `10` |

**LLM extraction**

| Var | Default |
|---|---|
| `YAS_LLM_EXTRACTION_MODEL` | `claude-haiku-5-5` |

**Geocoder**

| Var | Default |
|---|---|
| `YAS_GEOCODE_ENABLED` | `true` |
| `YAS_GEOCODE_TICK_S` | `300` |
| `YAS_GEOCODE_BATCH_SIZE` | `20` |
| `YAS_GEOCODE_NOMINATIM_MIN_INTERVAL_S` | `1.0` |

**Daily sweep**

| Var | Default |
|---|---|
| `YAS_SWEEP_ENABLED` | `true` |
| `YAS_SWEEP_TIME_UTC` | `07:00` |

**Site discovery**

| Var | Default |
|---|---|
| `YAS_DISCOVERY_ENABLED` | `true` |
| `YAS_DISCOVERY_MAX_CANDIDATES` | `50` |
| `YAS_DISCOVERY_MAX_RETURNED` | `20` |
| `YAS_DISCOVERY_MIN_SCORE` | `0.5` |
| `YAS_DISCOVERY_HEAD_FETCH_CONCURRENCY` | `10` |
| `YAS_DISCOVERY_HEAD_FETCH_TIMEOUT_S` | `10` |

**Alerting**

| Var | Default |
|---|---|
| `YAS_ALERTS_ENABLED` | `true` |
| `YAS_ALERT_DELIVERY_TICK_S` | `60` |
| `YAS_ALERT_COALESCE_NORMAL_S` | `600` |
| `YAS_ALERT_MAX_PUSHES_PER_HOUR` | `5` |
| `YAS_ALERT_DIGEST_TIME_UTC` | `07:00` |
| `YAS_ALERT_DETECTOR_TIME_UTC` | `09:00` |
| `YAS_ALERT_STAGNANT_SITE_DAYS` | `30` |
| `YAS_ALERT_NO_MATCHES_KID_DAYS` | `7` |
| `YAS_ALERT_COUNTDOWN_PAST_DUE_GRACE_S` | `86400` |
| `YAS_ALERT_DIGEST_EMPTY_SKIP` | `true` |

### Channel secrets (set only if you configured that channel)

| Var | Effect when unset |
|---|---|
| `YAS_SMTP_PASSWORD` | SMTP email channel disabled at runtime |
| `YAS_FORWARDEMAIL_API_TOKEN` | ForwardEmail channel disabled |
| `YAS_NTFY_AUTH_TOKEN` | ntfy falls back to anonymous |
| `YAS_PUSHOVER_USER_KEY` | Pushover channel disabled |
| `YAS_PUSHOVER_APP_TOKEN` | Pushover channel disabled |

### User-named channel secrets

Channel JSON config can reference an env var by name (e.g., SMTP config sets
`password_env: "MY_SMTP_PASS"` → channel reads `$MY_SMTP_PASS` at runtime).
Whatever name you put in the config must be set in the container's
environment, otherwise the channel silently fails to construct. Same
pattern for ForwardEmail (`api_token_env`), ntfy (`auth_token_env`), and
Pushover (`user_key_env`, `app_token_env`).

### Error reporting (optional)

Errors go to a Sentry-protocol endpoint (a self-hosted GlitchTip). These use the Sentry
SDK's unprefixed names; with none set, nothing is initialised. Details, including what
gets reported and source-map upload, are in [docs/observability.md](docs/observability.md).

| Var | Purpose |
|---|---|
| `SENTRY_DSN` | Backend DSN |
| `SENTRY_BROWSER_DSN` | Browser DSN: a separate project, since it is rendered into public HTML |
| `SENTRY_ENVIRONMENT` | Event environment (default `production`) |

## Development

```bash
uv run pytest          # tests
uv run ruff check .    # lint
uv run ruff format .   # format
uv run mypy src        # typecheck
```

## Project layout

```
src/yas/
  config.py          pydantic-settings
  logging.py         structlog setup
  __main__.py        CLI entrypoint (api|worker|all)
  db/                SQLAlchemy models + session
  crawl/             fetcher, change detector, extractor, reconciler, scheduler, pipeline
  llm/               Pydantic schemas, prompt builder, AnthropicClient
  matching/          pure gates + scoring + watchlist + aliases, async matcher orchestrator
  unavailability/    school-block and enrollment-block materializers
  geo/               haversine distance, Nominatim client, geocode enricher
  web/               FastAPI app
  web/routes/        HTTP endpoints (sites, kids, watchlist, unavailability, enrollments, matches, household)
  worker/            background loops (heartbeat, crawl scheduler, daily sweep, geocode enricher)
alembic/             DB migrations
scripts/             manual smoke scripts
tests/               pytest suite
```
