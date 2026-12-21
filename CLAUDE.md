# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`yas` — a self-hosted crawler + matcher + alerter for youth activity / sports / enrichment
websites. It crawls registered site pages, extracts program offerings with Claude Haiku,
matches them against kid profiles, and alerts via email / ntfy / Pushover / Home Assistant.
Python 3.15 backend (FastAPI + SQLAlchemy async + SQLite), React 19 SPA frontend.

The runtime is pinned exactly in `.python-version` and the Dockerfile's `base` stage, which
Renovate bumps together as the `python runtime` group. `requires-python = ">=3.14"` is a floor,
and mypy's `python_version = "3.14"` checks against it, so code must stay 3.14-compatible.

## Commands

### Backend (repo root, `uv`)

```bash
uv sync                        # install (dev deps included by default)
uv run pytest                  # full suite (asyncio_mode=auto; no @pytest.mark.asyncio needed)
uv run pytest --no-cov tests/unit/test_gates.py::test_age_upper_bound_inclusive   # single test
uv run pytest --no-cov -k watchlist     # by keyword
uv run ruff check .            # lint (line-length 100, E/F/W/I/B/UP/SIM/RUF)
uv run ruff format .           # format
uv run mypy src                # typecheck — strict, src/yas only
uv run alembic upgrade head    # apply migrations manually
uv run alembic revision -m "..."   # new migration (versions are named NNNN_slug.py)
```

`pytest` addopts measure branch coverage with a `--cov-fail-under` floor, so any partial
run exits non-zero on coverage alone: pass `--no-cov` when running a subset. Raise the floor
when total coverage rises (it sits 2 points under the total, so it catches a real drop
without failing on noise).

Tests read settings through `pydantic-settings`, which loads `.env`. `YAS_ANTHROPIC_API_KEY`
must be set (CI uses `sk-test-nonop` — no real key is needed; LLM calls are faked).

### Frontend (`frontend/`, `pnpm`)

```bash
npm install -g corepack && corepack enable pnpm   # Node 25+ no longer bundles Corepack
pnpm install                      # Node pinned by .nvmrc, pnpm by packageManager
pnpm run dev                      # Vite on :5173, proxies /api /healthz /readyz to :8080
pnpm run typecheck                # tsc --noEmit
pnpm run lint                     # eslint, --max-warnings 0
pnpm run format:check             # prettier
pnpm run test                     # vitest run (happy-dom + MSW)
pnpm vitest run src/lib/format.test.ts    # single test file
pnpm run build                    # tsc -b && vite build → dist/
pnpm exec playwright test         # e2e; needs a live API at PLAYWRIGHT_BASE_URL (default :8080)
```

### Running the app

```bash
uv run python -m yas all      # api + worker in one process — what the image ships
uv run python -m yas api      # FastAPI only
uv run python -m yas worker   # background loops only
uv run python -m yas migrate  # apply schema and exit

docker compose up -d          # one `yas` container; pulls ghcr.io/owine/…:latest (newest release)
./scripts/e2e_phase5a.sh      # full docker e2e: build, seed, playwright, teardown
```

The shipped compose runs **one container** in `all` mode. `api` and `worker` modes remain: CI's
`e2e` job runs `python -m yas api` with `YAS_STATIC_DIR`, and `docker-compose.split.yml` uses
both for the opt-in two-container layout. That split file is **standalone — used instead of
`docker-compose.yml`, not layered onto it**, because compose can add and modify services but
cannot remove one, so an overlay could not switch off `yas`.

On macOS, layer in `-f docker-compose.macos.yml` — VirtioFS bind mounts break SQLite locking
and produce sporadic `disk I/O error`; the overlay swaps `./data` for a named volume. One
container removes cross-*process* contention but SQLAlchemy still pools several connections to
the same file, so the overlay stays until someone reproduces its absence.

`docker-compose.yml` targets prod: it pins `image: ghcr.io/...:latest` with **no `build:`**. So
any script that must exercise local source has to layer in `-f docker-compose.dev.yml` (last —
it overrides `image:` with `build: .`). Omit it and `docker compose build` prints
`No services to build` and exits 0, `up` pulls the newest release, and the run silently
validates GHCR instead of your working tree. `scripts/lib.sh::assert_local_build` asserts a
`build:` on each **named service** for exactly this reason — a whole-config check would pass on
a phantom service that a stale override added, since compose adds services an override names
but the base lacks rather than erroring.

`scripts/smoke_phase2.sh` is the exception: it reads `data/activities.db` from the host via
`sqlite3`, so it needs the base file's `./data` bind mount and cannot use `compose_cmd()` (which
would layer in `macos.yml` on Darwin and swap that for a named volume). It consequently still
runs against the newest release (`:latest`), not main HEAD.

### Releases

`latest` is the **newest release**, not main HEAD. A push to main publishes the multi-arch
image as `sha-<full>` and `sha-<short>` (ci.yml `docker-publish`), then `tag-main` moves `main`
onto it. That job is serialized and forward-only, so an older run that finishes last cannot roll
`main` back, and it is the one job deliberately left out of `ci-pass`. Publishing a
GitHub Release tagged `vX.Y.Z` runs `.github/workflows/release.yml`, which **retags, never
rebuilds**: after requiring the commit be on main and its main CI run's `ci-pass` be green, it
points `X.Y.Z` / `X.Y` / `X` / `latest` at that commit's existing `sha-<full>` digest (image tags
drop the `v`). The floating tags only move forward, so re-running an old release moves `X.Y.Z`
alone.

Release notes come from release-drafter (`.github/release-drafter.yml` extends the shared
`owine/renovate-config` base): every push to main refreshes one **draft** release, sorted by the
Conventional Commit type of each squash-merged PR title, and the draft's version follows from
those types (`feat` minor, `!` major, else patch). Only the **title's** `!` marks a breaking
change; a `BREAKING CHANGE:` footer is ignored. Release by publishing that draft in the UI, which
fires `release: published` as you. Never set `publish: true`: a release published by
`GITHUB_TOKEN` would not trigger release.yml.

Two things follow from retagging. `ci-pass` must keep `docker-publish` in its `needs`: release.yml
reads a green `ci-pass` as "this commit's image exists", and without it a failed publish would
let the walk-back to the nearest built ancestor ship an older image. And the image cannot know
its release number, since it was built before the release existed, so `/healthz`, `/readyz` and
the UI footer report the commit (`YAS_GIT_SHA`), never a semver. `pyproject.toml`'s `version`
is package metadata only; don't bump it for releases.

## Architecture

### Process model

`src/yas/__main__.py` is the single entrypoint with four modes. **Every mode calls
`upgrade_to_head()` before opening the engine** — migrations are programmatic, not a separate
container (`docker-compose.yml` has no migrate service). `alembic/env.py` takes the URL from
`config.attributes["sqlalchemy.url"]` when present, falling back to `Settings`.

In `all` mode one `Fetcher`, one `AnthropicClient`, and one `NominatimClient` are constructed
at startup and shared between the API and the worker. `api` mode builds its own LLM + geocoder
because `/discover` and household geocoding need them.

`all` mode runs uvicorn and the worker as siblings in `_supervise`'s `TaskGroup`, so **either
one failing cancels the other and exits the process non-zero** — `restart: unless-stopped` then
does what a per-container crash used to do. This is load-bearing now that both run in one
container: a bare `create_task` would leave a dead worker unobserved behind a healthy-looking
API, detectable only as `/readyz` reporting `heartbeat_fresh: false`.

`worker/runner.py` runs every background loop as a task in one `asyncio.TaskGroup`: heartbeat,
crawl scheduler, daily sweep, geocode enricher, alert delivery, digest, detector. Each is
individually gated by a `Settings` flag. Each wraps a unit of work in a per-loop
`worker/loop_guard.py::LoopGuard`, so one bad tick doesn't take the process down; a new loop must
do the same. After `MAX_CONSECUTIVE_FAILURES` (5) failures in a row the guard re-raises and the
process exits, so a persistent fault (wedged pool, full disk) still gets the container restarted.
GlitchTip hears only a streak's first failure, then the exit via the uncaught-exception hook.
**The heartbeat is deliberately unguarded**: a failed beat exits at once, since `/healthz`
doesn't check the worker. The daily loops (sweep, digest, detector) mark the day attempted before
running, so a failure retries tomorrow (or on restart), not every 60s; sweep and digest guard each
kid separately, so one kid's failure doesn't skip the rest.

Loops commit per unit of work (alert group, kid, geocode) and never make a network call while
their session holds flushed writes: SQLite has one write lock, and holding it across a slow send
fails the heartbeat and API writes with `database is locked` after the 5s busy timeout.

### Crawl pipeline

`crawl/scheduler.py` selects pages whose `next_check_at` has passed, then `crawl/pipeline.py`
runs the stages:

1. `fetcher.py` — httpx, or a remote browser when `site.needs_browser`. The image ships
   **no Chromium and no browser client**: a browser fetch is one httpx POST to Browserless's
   REST `/content` API (`YAS_BROWSERLESS_TOKEN`, `YAS_BROWSERLESS_URL`, a base URL; a
   `wss://` value is mapped to `https://`), which renders the page to `networkidle0` in a
   fresh remote session and returns the HTML. Browserless's own status only says whether it
   rendered: the **site's** status and post-redirect URL arrive in `X-Response-Code` /
   `X-Response-URL`, so a site 404 is a 200 from Browserless. Calls are capped fetcher-wide at
   `YAS_BROWSERLESS_MAX_CONCURRENCY` (the scheduler gathers a whole batch at once, and a
   session past the plan's limit is refused, not queued). Only refusals that cost no render
   retry: 429/502/503/504 and connect-phase transport errors. A 500, a read-side timeout
   (Browserless may already have rendered and billed the page) and a 401/403 (bad token)
   do not. The POST never follows redirects (httpx would resend it as a body-less GET), and
   every Browserless-side failure is a status-less `FetchError`. Without a token those fetches fail. The endpoint carries the token in its
   query string, so `FetchError` text is redacted and unchained: it is stored on the page and
   shown in the UI. `robots.txt` is ignored unless `site.crawl_hints.respect_robots` is true.
2. `change_detector.py` — `content_hash(normalize(html))`. Matching hash short-circuits the
   whole run (no LLM spend).
3. `extractor.py` — checks `extraction_cache` by content hash first; on miss calls the LLM
   via structured tool use (`llm/client.py` prompts Claude to call a `report_offerings` tool,
   validates with `llm/schemas.py`, and computes per-call cost from token usage).
4. `reconciler.py` — pairs extracted offerings with active DB rows one-to-one, in
   tiers from most to least specific on top of name + start date (cohort, slot,
   same days, same time, then name + start date alone; each schedule tier is tried
   with the age range first), so a moved or edited slot is an update of its row,
   and classifies new / updated / withdrawn / unchanged.
   A page can list several slots or age cohorts under one name, so never key rows
   on `(normalized_name, start_date)` alone. Withdrawing a row deletes its match
   rows, since match readers don't filter on offering status.
5. Rematch + alert enqueue, inside the same session as the reconcile.

Failures increment `page.consecutive_failures` and back off exponentially (capped at 4×
`site.default_cadence_s`); the third consecutive failure fires a `crawl_failed` alert.

### Matching

`matching/gates.py`, `scoring.py`, `watchlist.py`, `soft_conflicts.py`, `aliases.py` are
**pure sync functions over already-loaded ORM rows — no I/O, no session**. `matching/matcher.py`
is the only async part, and it hoists per-kid queries (blocks, watchlist, enrollments) out of
the per-offering loop.

Five hard gates must all pass for a match: age, distance, interests, offering active/not-ended,
no unavailability conflict. An offering's `days_of_week` normally means "attends all of these";
when `attends_one_day` is set (the page says "choose a day"), the conflict gate passes if **any**
listed day is free all season, and the enrollment's own `days_of_week` records the pick, which
the enrollment block and the calendar use (`enrollment_materializer.attended_days`). **Watchlist hits bypass every gate** — they represent manually
verified programs. Score is a weighted blend (availability .4, distance .2, registration .2,
price .1, freshness .1) stored alongside a `reasons` JSON blob the UI renders as chips.

Distance normally uses great-circle miles; when `YAS_DRIVE_TIME_ENABLED=true` the matcher
switches to OSRM drive minutes against `kid.max_drive_minutes`, cached in `drive_time_cache`.

Unavailability blocks are *materialized*, not computed on read: `unavailability/school_materializer.py`
turns a kid's school schedule into blocks, and `enrollment_materializer.py` does the same for
enrollments. The matcher filters out an enrollment-sourced block when evaluating the offering
that enrollment points at, so an enrolled kid keeps matching their own program.

### Alerts

`new_match` and `watchlist_hit` alerts come from one place, `matching/matcher.py::_upsert_match`
(via `_alert_match_once`), whether from a crawl tick's rematch or the daily sweep. A match is
alerted the first time it is alert-worthy, on insert or on a later update, and never again once an
alert for that kid and offering was sent or skipped: re-enqueuing on every recompute re-sent "New
match" each time an already-alerted offering was edited. `crawl/pipeline.py` enqueues `crawl_failed` and the
registration countdowns. Everything converges through `alerts/enqueuer.py::dedup_key_for()`,
which derives a deterministic key per alert type, and `_upsert_alert`, which updates an existing
*unsent* row rather than inserting a duplicate. When adding an alert type, add its dedup rule
there — the function raises on unknown types by design.

`alerts/routing.py` maps type → channels; `alerts/channels/` holds the notifier implementations;
`worker/delivery_loop.py` rebuilds notifiers **every tick** so household config changes take
effect within ~60s without a worker restart. Rate limiting lives in `alerts/rate_limit.py`.

Channel secrets can be inlined in the household JSON config or referenced by env-var name
(`password_env`, `api_token_env`, `auth_token_env`, `user_key_env`, `app_token_env`). A named
var that isn't set in the environment makes the channel silently fail to construct.

### Email rendering

`email/registry.py` maps each `AlertType` → `(builder, html template, txt template)`.
`tests/unit/test_email_registry.py` asserts completeness strictly — **a missing entry is a CI
failure, not a runtime fallback**. `AlertType.digest` is deliberately excluded; digests are
assembled by `worker/digest_loop.py` and rendered via `render_digest_payload`.

Rendered output is golden-tested against `tests/golden/email/` and `tests/golden/digest/`.
`tests/golden/_scenarios.py` seeds the DB for both the per-kind unit tests and the goldens, so
the two can't drift. Goldens use a frozen `GOLDEN_NOW`; changing a template means regenerating
the golden files.

### Web layer

`web/app.py` is a factory taking injected `engine` / `settings` / `fetcher` / `llm` / `geocoder`,
which is how tests swap in fakes. Routes live in `web/routes/`, one module per resource plus a
paired `*_schemas.py` for its Pydantic request/response models.

`web/spa_fallback.py` **must be installed last**. It mounts `/assets`, registers an
`/api/{path:path}` 404 guard so unknown API paths return JSON instead of `index.html`, then a
catch-all serving the SPA. Static root is `/app/static` in the image, overridable with
`YAS_STATIC_DIR` for local dev and CI.

### Frontend

TanStack Router (file-based routes in `src/routes/`, `routeTree.gen.ts` is generated — never
hand-edit, it's eslint-ignored) + TanStack Query. All server state goes through `lib/queries.ts`
(reads) and `lib/mutations.ts` (writes, several with optimistic updates + snapshot rollback);
`lib/api.ts` is the thin fetch wrapper that throws `ApiError`. Components are grouped by feature
under `src/components/<feature>/`, with shadcn-style primitives in `src/components/ui/`.
Tailwind v4 (no config file — CSS-first in `src/styles/globals.css`). Unit tests are colocated
`*.test.tsx` files using vitest + Testing Library + MSW (`src/test/handlers.ts`); Playwright
specs live in `e2e/` and run against a real API.

## Conventions

- Database sessions always go through `db/session.py::session_scope` (commit on success,
  rollback on error, `expire_on_commit=False`). SQLite connections get WAL, `foreign_keys=ON`,
  `synchronous=NORMAL`, and a 5s busy timeout.
- Timestamps are UTC-aware via `db/models/_types.py::timestamp_column`. SQLite can hand back
  naive datetimes on read — normalize with `.replace(tzinfo=UTC)` before comparing (see
  `crawl/pipeline.py` around the registration-countdown check).
- Logging is structlog with dotted event names (`pipeline.alerts_enqueued`, `offering.new`)
  and keyword context, never f-strings.
- Error reporting to GlitchTip is **explicit**: structlog never reaches stdlib `logging`, so
  `log.error` alone never reports. A failure that should page calls
  `sentry_sdk.capture_exception`/`capture_message` (crawl sites add
  `**crawl_scope(site, page)`); expected per-site failures (a 404) must not. The per-site
  decision table and privacy settings live in `docs/observability.md`. Tests assert on
  events via the `sentry_events` fixture.
- Enums are `StrEnum` in `db/models/_types.py`; models are one class per file, re-exported
  through `db/models/__init__.py`.
- Design docs go in `docs/superpowers/specs/`, implementation plans in
  `docs/superpowers/plans/`, both named `YYYY-MM-DD-slug.md`.

## Gotchas

- **TypeScript 6 and 7 run side-by-side on purpose.** `typescript` is aliased to
  `@typescript/typescript6` (so anything doing a bare `require("typescript")` — typescript-eslint,
  msw, vitest — gets a working JS API) while `@typescript/native` is aliased to real
  `typescript@7`, which puts the v7 `tsc` on the bin path for `build`. Don't collapse this until
  typescript-eslint supports TS 7.1+.
- **pnpm reads only auth and registry settings from `.npmrc`** — every other key is silently
  ignored, no warning. All project config belongs in `frontend/pnpm-workspace.yaml`; the repo
  has no `.npmrc` at all, and re-adding one for settings would be dead config.
- **pnpm 12 rejects a `pnpm-workspace.yaml` key it does not recognize** with
  `ERR_PNPM_UNRECOGNIZED_WORKSPACE_SETTINGS`, rather than ignoring it as pnpm 11 did. The failure
  is what you want — a misspelled `saveExact` used to drop the policy in silence — but it means a
  key that is valid only in a *newer* pnpm than the pinned one fails the whole command, since the
  pin proves the setting cannot have been meant for another version. So a settings change and the
  `packageManager` bump that makes it legal have to land together, not in either order.
- Supply-chain hardening is split deliberately. The **release-age soak lives in the shared
  Renovate preset** (`github>owine/renovate-config`): 3 days minor/patch, 7 days majors, 0 for
  CVEs and lockfile maintenance. Do **not** add a second pnpm-side soak (`minimumReleaseAge`) —
  the two gates are adversarial, not additive. Renovate's decides when a PR opens, pnpm's would
  decide when a lockfile can be written; whenever pnpm's is stricter, Renovate bumps
  `package.json` to a version pnpm then refuses to resolve, `renovate/artifacts` fails, the
  lockfile goes stale, and `pnpm install --frozen-lockfile` rejects the PR. The 0-day CVE tier
  fails hardest. **Exact pinning** is enforced by `saveExact` in `frontend/pnpm-workspace.yaml`
  plus the preset's `rangeStrategy: pin`; backend deps are pinned exactly too.
- `frontend/pnpm-workspace.yaml` uses the single `allowBuilds` key introduced in pnpm 11, not the
  older `onlyBuiltDependencies` family, and camelCase settings (`preferFrozenLockfile`,
  `saveExact`, `audit.level`) rather than the kebab-case `.npmrc` spellings.
- CI's `ci-pass` job is a stable-named aggregator over all other jobs (except `tag-main`, see
  Releases) and treats `skipped` as success — docs-only PRs skip `docker-build` via the `changes`
  paths-filter and must still merge.
- **The runtime `apt-get install` layer is keyed by `APT_CLOSURE`**, a build arg CI's
  docker-build job computes as a hash of the `name version` set that install resolves to today
  (`apt-get install -s` in the base image). Its packages are unpinned and the `RUN` line never
  changes, so without the key the `type=gha,mode=max` cache would keep serving old builds,
  `stable-security` fixes included, until the `python:*-slim` digest moved; `GIT_SHA` sits below
  that RUN, so it can't bust it. The step parses the last `FROM` and the arguments after
  `apt-get install` up to `&&`: keep one `apt-get install` in the runtime stage, and don't move
  the ARG below the RUN. Local builds leave it empty.
- The HTTP API is unauthenticated by design and intended for trusted networks only.
