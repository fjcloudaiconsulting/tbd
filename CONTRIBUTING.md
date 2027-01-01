# Contributing to The Better Decision

This guide gets a new contributor productive in under 30 minutes: local stack up, tests passing, first PR ready to push. For deep references, follow the cross-links instead of reading this file end-to-end.

Sibling docs you will end up at:

- `README.md` for product overview and stack.
- `docs/operations/ENVIRONMENT.md` for every env var, with scopes, defaults, and failure modes.
- `docs/operations/DEPLOYMENT.md` for the full CI/CD pipeline (what fires when, how a release reaches production, apex domain).
- [cloud-infra](https://github.com/fjcloudaiconsulting/cloud-infra) for where production runs (k3s cluster, databases, backups, runbooks).
- `docs/product/BRAND.md` and `docs/design/DESIGN.md` for product copy and UI conventions.

## Prerequisites

- Docker and Docker Compose 2.24 or later (`./tbd prod` relies on its `!reset` tag). The stack publishes on `127.0.0.1` only, so it is not reachable from other machines on your network.
- Git.
- Node.js 22+ and pnpm on the host (only needed if you want `tsc` outside the container). Run `corepack enable` once so `pnpm` follows `packageManager` in `frontend/package.json`. Use the corepack bundled with current Node 22; an older global corepack fails with `Cannot find module .../pnpm/12.8.1/bin/pnpm.cjs` (fix: `npm i -g corepack@latest`); Node 25+ no longer ships corepack, so install pnpm separately there. The app itself runs entirely in containers.

## Quickstart (under 30 minutes)

```bash
# 1. Clone and configure
git clone https://github.com/fjcloudaiconsulting/tbd.git && cd tbd
cp .env.example .env

# 2. Generate a real JWT secret. The backend refuses to boot on the placeholder.
python -c "import secrets; print(secrets.token_urlsafe(64))"
# Paste that value into JWT_SECRET_KEY in .env

# 3. Start the dev stack (MySQL + backend + frontend + nginx)
./tbd start

# 4. Open the app
open http://localhost
```

The first user, created on the `/setup` page, becomes the org owner and superadmin. No seed data required. Everyone after that signs up at `/register` with an emailed link. Outside development and test, `/setup` also asks for the `SETUP_TOKEN` secret (see `docs/operations/ENVIRONMENT.md`).

Want a realistic dataset (5 accounts, 100+ transactions, recurring templates, budgets)?

```bash
./tbd seed                 # creates demo / demo1234
```

For a custom user, set `SEED_*` env vars before the command. See [Seeding mock data](#seeding-mock-data) below.

Full env var reference, including production-only and feature-flag variables, lives in `docs/operations/ENVIRONMENT.md`. Do not duplicate values here.

## Your first PR

```mermaid
flowchart TD
    A[Made a change] --> B{What did you touch?}
    B -->|backend/**| C[docker compose exec backend pytest]
    B -->|frontend/**| D[docker compose exec frontend pnpm test<br/>docker compose exec frontend pnpm exec tsc --noEmit]
    B -->|backend/alembic/versions/**| E[Restart backend so lifespan applies the migration<br/>./tbd restart]
    B -->|nginx/**| F[./tbd prod for a local prod-shaped run<br/>Smoke: cloud-infra `post-deploy-smoke.yml` (INFRA-114)]
    B -->|docs only| G[No tests required.<br/>Use chore: or docs: prefix so it stays out of the release notes.]
    C --> H[Commit with Conventional Commits prefix]
    D --> H
    E --> H
    F --> H
    G --> H
    H --> I[Push branch, open PR<br/>ci.yml runs on PR]
    I --> J[Merge to main]
    J --> K{Commit prefix release-eligible?}
    K -->|feat, fix, perf, revert| L[Lands in the release PR. Merging that PR ships to production.]
    K -->|chore, docs, refactor, test, style| M[No release PR entry.<br/>Ships with the next release.]
```

If you touched migrations, run `docker compose exec backend alembic current` and `docker compose exec backend alembic upgrade head` inside the container to confirm. See [Database migrations](#database-migrations).

## Conventional Commits and the release PR

This repo uses `release-please`. Merging a `feat:`/`fix:` PR does not deploy; it lands in the open release PR (`chore(main): release X.Y.Z`), and production deploys exactly once, when the owner merges that PR. The commit prefix still decides the version bump and the CHANGELOG section, so it is not a stylistic detail.

| Prefix | Release? | Effect when the release PR is merged |
|--------|----------|------------|
| `feat:` | Yes (minor bump) | vX.Y.Z images promoted and smoked; the cloud-infra bump PR deploys them |
| `fix:` | Yes (patch bump) | vX.Y.Z images promoted and smoked; the cloud-infra bump PR deploys them |
| `perf:` | Yes (patch bump) | vX.Y.Z images promoted and smoked; the cloud-infra bump PR deploys them |
| `revert:` | Yes (patch bump) | vX.Y.Z images promoted and smoked; the cloud-infra bump PR deploys them |
| `feat!:`, `BREAKING CHANGE:` footer | Yes (minor bump below 1.0, `bump-minor-pre-major`; major after) | vX.Y.Z images promoted and smoked; the cloud-infra bump PR deploys them |
| `chore:`, `docs:`, `refactor:`, `test:`, `style:`, `ci:`, `build:` | No | Nothing. CI runs `ci.yml` only. |

Scope is freeform (`feat(admin):`, `fix(frontend):`, `chore(nginx):`). Scope does not change release behavior.

Rules in practice:

- If your change should reach production with the next release, use `feat:`, `fix:`, or `perf:`.
- If your change is internal only (refactor, test fix, doc edit, CI tweak, dependency bump), use `chore:` / `docs:` / `refactor:` / `test:`. It will not appear in the release PR. This is the right answer most of the time for non-product changes.
- Production configuration (env, secrets, resources) is not in this repo: change it in [cloud-infra](https://github.com/fjcloudaiconsulting/cloud-infra).

Full pipeline detail (path filters, gating logic, smoke tests, apex deploy) lives in `docs/operations/DEPLOYMENT.md`. The short version is in [CI on your PR vs CI after merge](#ci-on-your-pr-vs-ci-after-merge) below.

## CI on your PR vs CI after merge

PR push (any branch):

- `.github/workflows/ci.yml` runs on **every** push, deliberately with no `paths:` filter (TBD-347) — an in-workflow `changes` job diffs the PR instead and skips the backend/frontend shards for an unrelated change, so a docs-only PR still always produces a `Test` run. Backend: `pytest` + compileall syntax smoke. Frontend: lint, design-token check, `vitest`/`jest`, production build.
- `.github/workflows/e2e.yml` (`Browser Smoke`) builds the production images and opens the app in a real browser. Advisory: a red run does not block the merge, but find out why.
- Nothing deploys. Nothing reaches production.

Merge to `main`:

- The `release` job of `.github/workflows/ci.yml` (shared `release.yml` pinned to a `v1` commit SHA, after the Backend and Frontend gates) also runs on **every** push to `main`, deliberately with no `paths:` filter (TBD-424) — the filter only ever deferred the release tool's own commit-intent analysis and then misattributed the result. It runs `release-please`: on an ordinary merge it opens or updates the release PR and nothing ships. If (and only if) the merge is the release PR itself, a release is created and the gated jobs retag the GHCR images as vX.Y.Z and smoke them. Nothing here deploys: Renovate opens a PR in cloud-infra bumping the image tags, and merging it is the production deploy.
- Every other merge (including `chore:` / `docs:` / `refactor:`) still runs the `release` job, but only updates the release PR; the gated jobs are skipped.
- `.github/workflows/apex-deploy.yml` deploys the apex landing site (`thebetterdecision.com`) as the Cloudflare Worker `tbd-landing` on merges that touch the apex path filter. Independent of the release pipeline.

`docs/operations/DEPLOYMENT.md` is the authoritative reference.

## Working in parallel agent sessions

If you dispatch Claude Code agents (or any parallel-process helpers) against this repo, never let them run backend tests or migrations against the default `tbd` Docker Compose project (compose names it after the checkout directory). They will write to your local MySQL volume. Use an isolated compose project name on every command:

```bash
docker compose -p team-<unique-name> up -d backend mysql
docker compose -p team-<unique-name> exec backend pytest tests/...
```

A single command that omits `-p team-<name>` falls back to the default project (`tbd` in the main checkout) and contaminates the user's stack. `./tbd migrate` has no `-p` flag and always targets the default project, so agents must not invoke it either.

Agents never run commands against production. When the owner has to run one, put it on the shared staging commands page (the link is in Jira TBD-863), not on a new page. The owner pastes the output there, and the page holds its own rules.

## Seeding mock data

```bash
./tbd seed                                       # default demo user
SEED_USERNAME=alice SEED_PASSWORD=alice1234 \
SEED_EMAIL=alice@example.com SEED_ORG="Alice LLC" \
./tbd seed                                       # custom user
```

The seed script logs in as the user, registering them first if they do not exist, and then creates data through the API. If the user's org already has data (any account or billing period), it asks before **replacing** it, through the same audited `POST /api/v1/orgs/data/reset` the Settings page uses. The reset deletes **all** of the org's data (including transactions, accounts, recurring templates, budgets, billing periods, plans, categories, rules, tags and imports), not only what the seed created. Answer anything but `y`/`yes` and it exits non-zero with no data changed. It never adds a second dataset on top of the first (TBD-398). Without a terminal, pass `--yes` to replace (`./tbd seed --yes`); otherwise it exits non-zero with no data changed. An org with neither accounts nor billing periods counts as empty and is seeded as is, so custom categories or tags created there are kept.

### Determinism (TBD-345)

The dataset is **deterministic for a given anchor date and RNG seed, on a fresh database**:

```bash
SEED_ANCHOR_DATE=2026-03-17 SEED_RANDOM_SEED=42 ./tbd seed
```

`SEED_ANCHOR_DATE` defaults to today; `SEED_RANDOM_SEED` defaults to a fixed constant, so two runs on the same day already agree. Both **raise** on a malformed value rather than silently falling back, because a caller that believes it pinned an anchor while actually running on the wall clock is the exact defect the knobs exist to remove.

A re-run reproduces the dataset by replacing the org's data first, as described above. One exception to "identical": recurring templates. The server refuses a next due date before the current billing cycle, which it takes from the real date, so a pinned anchor far enough in the past prints `Skipped N` for them. That is expected, not a failure. That also rules out the second open billing period a changed-anchor re-run used to leave behind.

Two dataset regimes are worth knowing when reading seeded data. Both are fully deterministic once the anchor is pinned; the split is a documented property, not a defect:

| Anchor day | Closed billing periods | Open period starts |
|-----------|------------------------|--------------------|
| 1-24      | 2                      | 24th of the previous month |
| 25-31     | 3                      | 25th of the anchor's month |

Before each login attempt the script marks that user's email verified with a direct `UPDATE` on `users` (`ensure_verified()` in `backend/seed.py`). `POST /api/v1/auth/login` refuses any account with an unverified email and a dev stack has no mailbox to click the link in, so without that step the script cannot sign in at all. It is the one thing seeding does outside the API, and it is a precondition rather than data — everything the script actually seeds still goes through the HTTP endpoints. A `SEED_USERNAME=alice` run creates a *second* user. `/register` is first-user setup only, so the script mints a signup link from the dev `.env` secret and redeems it at `/auth/signup/complete`, which creates the account verified, the same way a person who clicked the emailed link would.

`SEED_*` env var reference:

| Variable | Default |
|----------|---------|
| `SEED_USERNAME` | `demo` |
| `SEED_PASSWORD` | `demo1234` |
| `SEED_EMAIL` | `demo@example.com` |
| `SEED_FIRST_NAME` | `Demo` |
| `SEED_LAST_NAME` | `User` |
| `SEED_ORG` | `Demo Household` |
| `SEED_ANCHOR_DATE` | today (ISO `YYYY-MM-DD`; raises if malformed) |
| `SEED_RANDOM_SEED` | `20260101` (integer; raises if malformed) |

## CLI reference

| Command | Description |
|---------|-------------|
| `./tbd start` | Build and start all dev services |
| `./tbd stop` | Stop all services |
| `./tbd restart` | Restart without rebuild |
| `./tbd rebuild` | Force rebuild (no cache) and start |
| `./tbd reset` | Destroy all data, rotate JWT secret, start fresh |
| `./tbd prod` | Build and start a local prod-shaped stack |
| `./tbd migrate` | Run pending DB migrations (local only) |
| `./tbd logs [svc]` | Tail logs (`backend`, `frontend`, `nginx`, `mysql`) |
| `./tbd status` | Container status |
| `./tbd shell [svc]` | Shell into a service (default: `backend`) |
| `./tbd seed` | Populate with mock data |

## Architecture

```
Browser --> nginx (:80) --> /api/*  --> backend (FastAPI :8000) --> MySQL (:3306)
                        --> /*      --> frontend (Next.js :3000)
```

In production (a k3s cluster run from [cloud-infra](https://github.com/fjcloudaiconsulting/cloud-infra)), Cloudflare and Traefik replace nginx, and MySQL runs in-cluster.

### Backend layout

```
backend/app/
├── main.py          # FastAPI app, lifespan, CORS, router registration
├── config.py        # pydantic-settings, all config from env vars
├── database.py      # async SQLAlchemy engine + session factory
├── security.py      # JWT encode/decode, bcrypt hash/verify
├── deps.py          # FastAPI dependencies: get_db, get_current_user
├── logs.py          # stdlib JSON logging setup, one per process
├── models/          # SQLAlchemy ORM models
├── schemas/         # Pydantic request/response models
├── routers/         # API route handlers (one file per resource)
└── services/        # Business logic called by routers
```

### Logging

One library, stdlib `logging`, rendered as JSON lines on stdout by `app/logs.py`. A module logs with
`logger = logging.getLogger(__name__)` and `logger.info("event.name", extra={"org_id": org.id})`: the
event name is the message, fields go in `extra` (never a keyword, never a key that is a `LogRecord`
attribute such as `name` or `message`), nothing is awaited. `extra` is a dict literal; a dict built elsewhere
goes in as `**logs.safe_extra(detail)`, which drops the keys that would make the call raise.
`logs.bind(user_id=...)` adds a field to every later line of the request; `RequestContextMiddleware`
starts each request with a fresh context and writes the one access line (method, route template, status,
duration, never the path, query or client address).

Log an exception's class, never its message: `logger.exception("x")` / `exc_info=True` (class and frames) or
`extra={"error": tracing.error_summary(exc)}`. A message can quote an email or a row value.
`tests/test_log_calls.py` fails the build on `str(exc)`, `repr(exc)` or an f-string of a caught error in a
log call, and on an `extra` splat without the helper.

### Frontend layout

```
frontend/
├── app/             # Next.js App Router pages (one folder per route)
├── components/      # React components, grouped by feature
└── lib/
    ├── api.ts       # Typed fetch wrapper with Bearer token + silent refresh
    ├── types.ts     # Shared TypeScript interfaces
    ├── styles.ts    # Tailwind class constants (btnPrimary, card, input, ...)
    ├── auth.ts      # isAdmin() / role helpers
    └── validation.ts # Client-side validation mirroring backend schemas
```

For the full router-by-router and service-by-service map, see the live file tree under `backend/app/` and `frontend/app/`. We intentionally do not duplicate the directory listing in this doc because it ages out within weeks.

### Key design decisions

- **All config via env vars.** `pydantic-settings` in backend, `TBD_*` runtime env in frontend (never `NEXT_PUBLIC_*`: one image serves every env). See `docs/operations/ENVIRONMENT.md`.
- **Stateless backend.** No in-memory state. JWT for auth. Ready for horizontal scaling.
- **Migrations auto-run on startup in dev.** In production they run in the backend pod's `migrate` init container before the app starts. See [Database migrations](#database-migrations).
- **First user is superadmin.** No bootstrap seed needed.
- **Org-scoped data.** Every query filters by `org_id`.
- **API versioned at `/api/v1/`.** Breaking changes ship as `/api/v2/` while v1 stays live.
- **Auth on every endpoint.** Use `get_current_user`. The public set is enumerated under [Public endpoints](#public-endpoints-no-auth-required) below.
- **Hierarchical categories.** Master categories for budgets, subcategories as transaction tags. Type (income / expense / both) is enforced server-side; once a category is used the UI locks the type.
- **Transfer category invariant.** Transfer legs require a `CategoryType.BOTH` category (seeded as `Transfer`).
- **Billing periods.** Org-level month close date. `COALESCE(settled_date, date)` determines which period a transaction counts against.
- **Audit trail.** Sensitive admin and org actions (rename, wipe, override sweep, role edits) write to `audit_events` and surface at `/admin/audit`.

## Authentication and security

### Auth flow

1. **Login.** `POST /api/v1/auth/login` with username/email + password, or Google SSO via `/api/v1/auth/google`.
2. **MFA challenge** (if enabled). Returns `mfa_token`, user completes TOTP, recovery code, or email verification.
3. **Tokens issued.** Access token (15 min, response body) + refresh token (7 day, httpOnly cookie).
4. **Silent refresh.** Frontend auto-refreshes via `POST /api/v1/auth/refresh` on 401.
5. **Absolute session lifetime.** Sessions expire after `SESSION_LIFETIME_DAYS` (default 30) regardless of refresh activity.
6. **Credential changes end sessions.** A password reset or change and a proven email change delete every session family of the user and write a cutoff at the next whole second, so no token minted before the change (even earlier in the same second) survives it; a sign-in in that second waits it out. Enabling or disabling MFA deletes every other session family and keeps the caller's (BE-04).

### SSO password security

**Which account a Google sign-in opens.** Google's stable account id is stored in `users.google_sub` and matched first; the email only links a user who has none yet, once (with MFA on, after the second factor). An email match with a different stored id is refused (`account_mismatch`), and a step-up needs the linked account. An email change, a password reset by link and a reactivation through an invitation clear the id, so the next Google sign-in links again; deactivation keeps it (TBD-778).

Google-SSO users have `password_set=False` until they explicitly set a password. To prevent a hijacked SSO session from silently attaching a password:

- **First password set** requires a Google **step-up** verification. The user re-authenticates with the same Google account, the backend issues a 5-minute single-use step-up token, and only then accepts the password write.
- **Reset password via email token** (the standard `/forgot-password` then `/reset-password` flow) flips `password_set=True` on success. The 1-hour reset token carries a keyed digest of the address it was mailed to (never the address itself) and a `jti`: it stops working once the account's email changes, and its `jti` is claimed in `used_tokens`, so it resets the password once (TBD-654).
- **Step-up proofs are scoped to one action** (`email_change`, `password_set`, `pat_mint`; `STEPUP_ACTIONS` in `backend/app/auth/stepup.py`). Initiate requires a known `action` (422 otherwise), the callback returns to that action's fixed page, and only the consumer for that action accepts the proof. A state carrying anything else fails as `sso_stepup_error=state`.
- **Email change** also takes the step-up path and flips `password_set` back to `False` if the new email belongs to a different identity.

### MFA

- TOTP via authenticator app (Google Authenticator, Authy, 1Password). A code is accepted once per user: its time step, and the two before it, are claimed in `used_tokens` (BE-26). That holds everywhere a TOTP code is checked, the PAT, agent-token and OAuth-consent step-ups included (TBD-716).
- 8 single-use recovery codes (HMAC-SHA256 hashed, downloadable), spent with a compare-and-swap on the stored list.
- Email fallback with 6-digit code (10-minute expiry). For an account with TOTP it is off until the user turns it on in `/settings/security` (`PUT /api/v1/auth/mfa/email-fallback`), which takes a current TOTP code or an unused recovery code; turning it off takes neither, and disabling MFA turns it off (BE-03). While it is off, `/mfa/email-code` mails nothing and `/mfa/email-verify` completes no sign-in. For 72 hours after a password reset through the emailed link (`users.password_reset_at`) both refuse even when it is on, so the next sign-in takes TOTP or a recovery code; an in-app password change does not open that window.
- The 5-minute challenge token from the first leg carries a `jti`: it is claimed on success (single-use) and burned after 5 wrong codes, so the next try starts from the password.
- TOTP secrets encrypted at rest via Fernet (`MFA_ENCRYPTION_KEY`).
- Setup and disable via `/settings/security`. Setup asks for the password first (an account created with Google, `password_set=False`, uses a Google step-up for the `mfa_setup` action). Disabling MFA, regenerating recovery codes and changing the email of an MFA account also take a current TOTP code or an unused recovery code; wrong codes and passwords there draw from the per-account budgets below (BE-32).

### Rate limiting

All limits are per client IP via slowapi, except `/auth/refresh`, which is per session (below). Counters live in the MySQL `rate_limits` table (rate limits move to MySQL, INFRA-121; see `backend/app/rate_limit_db.py`), shared across replicas. A database error fails the request, like every other database-backed request.

Failed sign-in attempts are also counted per account, beside the per-IP limits (BE-02, `backend/app/auth/attempts.py`), so a client spread over many addresses gets no larger budget:

| Counter | Budget per 15 minutes | When full |
|---------|-----------------------|-----------|
| Wrong password, keyed on the login as typed (lower-cased), checked before the lookup | 10 | `/login` answers 429 with `Retry-After`, even for the right password |
| Wrong password, keyed on the user id: `/login` under any spelling, and every password re-check of a known account (the MFA settings routes, password and email change, the PAT / agent-token / OAuth-consent step-ups, confirming an unverified address at `/verify-email`) | 10 | `/login` stops checking that account's password and answers the usual 401 (a 429 would show the login exists); re-auth answers 429. A rename or email change does not reopen it |
| Wrong second factor (TOTP, recovery or email code), per user, at sign-in, on the MFA settings routes and on the token-minting step-ups | 10 | every `/mfa/*` challenge leg and every such check answers 429 with `Retry-After` |
| Wrong second factor, per challenge token | 5 | the challenge is burned: 401, sign in again |

Only failures count. A success empties the account's window, a completed password reset empties its login window, and nothing locks permanently. The failure that fills an account's window writes one `auth.login.locked` or `auth.mfa.locked` audit row (for a real account only).

| Endpoint | Limit |
|----------|-------|
| `POST /api/v1/auth/login` | 10/minute |
| `POST /api/v1/auth/register` | 5/hour |
| `POST /api/v1/auth/signup/start` | 5/hour per IP, plus per address 1 email per 10 minutes and 5 per 24 hours |
| `POST /api/v1/auth/signup/complete` | 10/minute |
| `GET /api/v1/auth/check-username` | 20/minute |
| `POST /api/v1/auth/verify-email` | 10/minute |
| `POST /api/v1/auth/resend-verification` | 3/hour |
| `POST /api/v1/auth/forgot-password` | 5/minute |
| `POST /api/v1/auth/mfa/verify` | 10/minute |
| `POST /api/v1/auth/mfa/recovery` | 10/minute |
| `POST /api/v1/auth/mfa/email-code` | 3/minute |
| `POST /api/v1/auth/mfa/email-verify` | 10/minute |
| `POST /api/v1/auth/logout` | 120/minute |
| `POST /api/v1/auth/refresh` | 30/minute per session family (the refresh cookie's `sid`); per IP when the cookie does not verify |
| `POST /api/v1/auth/reset-password` | 10/minute |
| `GET /api/v1/auth/google` | 60/minute |
| `GET /api/v1/auth/google/callback` | 60/minute |
| `GET /api/v1/auth/sso-stepup/callback` | 60/hour |
| `POST /api/v1/orgs/invitations` | 20/hour, plus per-org caps of 20 pending and 50 created per day |
| `POST /api/v1/tags` | 30/minute (BE-18: a new tag can feed the shared tag dictionary) |
| `PUT /api/v1/transactions/{id}/tags` | 60/minute, one budget across all transactions (it creates missing tags) |
| New tags, on any route (the two above and `POST /api/v1/transactions/bulk-update`) | 30 per org per minute, counted per tag created (`tag_service.TAG_CREATE_LIMIT`); the tag routes answer 429, bulk update skips the row (an agent's bulk update fails whole) |

⚠ This table is a reader's summary of the auth surface, not the inventory.
The authoritative one is `backend/app/rate_limit_endpoint_catalogue.py`, and
since TBD-353 `backend/tests/test_rate_limit_catalogue_drift.py` fails the
build when a `@limiter.limit` decorator has no catalogue pattern, when a
pattern has no live decorator, or when a limit value changes without review.

The three `/logout`, `/google/callback` and `/sso-stepup/callback` limits are
deliberately loose. On those routes a 429 is worse than the traffic it stops:
a rate-limited logout leaves the refresh cookie and the stored session family
alive while the client clears its own state, and a 429 on an OAuth callback
renders bare JSON in the middle of a browser navigation. The anonymous
`audit_events` writes those routes used to permit are bounded by suppressing
the rows, not by the limits (TBD-353).

⚠ That bounds **those three routes**. `POST /api/v1/security/csp-report`, the
other anonymous `audit_events` writer, is bounded by what it keeps (BE-10): a
report identical to one the same client network recorded in the last hour is
not recorded again, every row of a request lands in one commit, and the sink
records at most **50 rows per hour per client network** (IPv6 by /64) and
**1000 rows per hour across all clients**. Once that budget is spent, a reserve
still records one row per CSP directive per hour (unknown directives share one
`other` slot), so a distributed flood cannot hide every genuine report. The
counters live in `rate_limits`; when they are unreachable the sink records
nothing. Every dropped report counts in the `tbd.security.csp_reports` metric
by outcome (`duplicate`, `client_budget`, `global_budget`) and directive; alert
on `global_budget`. URL fields lose their query string and fragment before
they are stored (FE-03). The default `/admin/audit` view hides these rows
(`include_csp=true` shows them, TBD-439). A scheduler job deletes these rows
30 days after they were recorded (`services/scheduler/jobs/csp_audit_purge.py`,
BE-10), in batches of 1000 with one short transaction each, and logs only the
count; no other event type is purged.

`POST /api/v1/auth/refresh` is limited to **30 a minute per session** (BE-10).
The key is the session family (`sid`) of the newest refresh cookie that
verifies, which every rotation keeps, so one session has one budget wherever it
calls from and sessions behind a shared address do not pool theirs. A request
whose cookie is missing or does not verify (garbage, forged, expired, another
token type) is bucketed per IP instead.
⚠ The frontend does not back off on a 429 yet (TBD-353): a session past its
budget, or a signed-out visitor on an address past the per-IP one, sees the
mount-path restore spinner until the minute is over, then a reload recovers.
Legitimate use stays far below 30 a minute.

### Public endpoints (no auth required)

Exactly **31** `(method, path)` pairs reach a handler without `get_current_user`. They split into two groups: 14 are genuinely **open**, and 17 are **credential-bearing** — they do authenticate the caller, just through a mechanism that lives outside the dependency graph (refresh cookie, MFA challenge token, invitation JWT, reset/verify/signup JWT, OAuth state cookie, Mailgun HMAC, OAuth code + PKCE verifier or refresh token), which is why `get_current_user` cannot be attached to them. Keep that distinction in mind: "31 public routes" is not 31 unauthenticated ones. The four OAuth routes (and the two consent routes) answer a plain 404 unless `MCP_OAUTH_ENABLED` is set; it is off by default and in production.

**Open — no identity check at all (14)**

| Route | Why it cannot carry auth |
| --- | --- |
| `GET /health` | Platform liveness probe. |
| `GET /ready` | Platform readiness probe. **Database only**, deliberately — it is the rotation gate a platform readiness probe pulls replicas out on. |
| `GET /health/dependencies` | Per-dependency readiness (TBD-413): the database (which also holds sessions), 503 when it is unusable. Anonymous because an uptime monitor holds no bearer token. Reports a closed vocabulary of coarse states and never exception text, hostnames or ports. |
| `GET /api/v1/auth/status` | Serves feature flags to anonymous and authenticated callers alike. Uses `get_current_user_optional`, which returns `None` rather than raising. |
| `GET /api/v1/auth/check-username` | Signup-time availability probe; runs before any account exists. |
| `POST /api/v1/auth/register` | First-user setup only (TBD-654). Nothing to authenticate yet. Once any user exists it answers the same 403 `setup_complete` to every body; outside development and test the first user also needs `SETUP_TOKEN` (INF-05). |
| `POST /api/v1/auth/signup/start` | Email-first sign-up, step 1 (TBD-654). Nothing to authenticate yet. Answers the same 202 for every address that passes the captcha, stores nothing, and queues the email for the address's state in the background. |
| `POST /api/v1/auth/forgot-password` | Password reset request. Answers uniformly whether or not the address exists, so it leaks no account inventory. |
| `POST /api/v1/auth/resend-verification-public` | Targets an unverified account, which cannot hold a usable session. The non-`-public` sibling `POST /api/v1/auth/resend-verification` **is** authenticated. |
| `GET /api/v1/auth/google` | Starts the Google OAuth redirect; the caller is anonymous at this point by construction. |
| `POST /api/v1/security/csp-report` | Browsers post CSP violation reports with no auth context and no way to attach a bearer token. Always answers 204. |
| `GET /.well-known/oauth-protected-resource/mcp` | MCP OAuth discovery (RFC 9728, TBD-587): read by an MCP client before it holds any credential. Static document derived from `APP_URL`. Its path is fixed by the RFC, outside `/api/v1`. |
| `GET /.well-known/oauth-authorization-server` | Authorization server metadata (RFC 8414), same reasons as the line above. |
| `POST /api/v1/oauth/register` | Open dynamic client registration (RFC 7591, operator ruling). Public clients only, no secret issued; idempotent on identical metadata; new clients capped per https host, per loopback pool and IP, per IP per hour, and by a global row ceiling, all failing closed. |

**Credential-bearing — authenticated, but no bearer token by construction (18)**

| Route | Credential, and why not a bearer token |
| --- | --- |
| `POST /api/v1/auth/login` | Verifies username + password. The credential *is* the request body; there is no prior session. |
| `POST /api/v1/auth/refresh` | The httpOnly refresh cookie. An expired access token is precisely what the caller does not have. |
| `POST /api/v1/auth/verify` | The httpOnly refresh cookie. The frontend no longer calls it (TBD-624: a server render must not act as the shared cookie's identity); the route stays as public contract. Shares the whole validation chain with `/auth/refresh` via `_validate_refresh_cookie` so the two cannot drift, and never emits `Set-Cookie`. |
| `POST /api/v1/auth/logout` | Must succeed once the access token has expired, or a user cannot log out of a stale session. The refresh cookie's HMAC signature is verified before any session family is revoked, so an anonymous caller cannot revoke a session they do not hold; with no cookie it is a no-op cookie clear. |
| `POST /api/v1/auth/reset-password` | The single-use reset JWT. A caller who could already authenticate would not need this route. |
| `POST /api/v1/auth/verify-email` | The emailed verification JWT. The account is not yet usable for login. |
| `POST /api/v1/auth/signup/complete` | The single-use signup JWT mailed by `/signup/start`. No account exists before it; the route creates one, verified, and signs it in. |
| `POST /api/v1/auth/mfa/verify` | Short-lived `mfa_token` from the first login leg. |
| `POST /api/v1/auth/mfa/recovery` | Short-lived `mfa_token` from the first login leg. |
| `POST /api/v1/auth/mfa/email-code` | Short-lived `mfa_token` from the first login leg. |
| `POST /api/v1/auth/mfa/email-verify` | Short-lived `mfa_token` from the first login leg. |
| `GET /api/v1/auth/google/callback` | Browser redirect from Google carrying `code` + `state`. A top-level navigation has no `Authorization` header; identity is bound by the state cookie and Google's stable account id; the verified email only makes the first link. |
| `GET /api/v1/auth/sso-stepup/callback` | Browser redirect from Google. Identity is bound by the httpOnly `oauth_state` cookie issued at `/sso-stepup/initiate`, which *does* require authentication, and re-checked against the user's linked Google account id, or the verified email when none is stored; the return target is an allowlisted key, never a caller-supplied URL. |
| `POST /api/v1/orgs/invitations/preview` | The invitee has no account yet, so there is no credential to present. Gated by a signed, 7-day, email-bound invitation JWT, sent in the request body so it never sits in a URL (TBD-738); every failure mode returns one uniform `410` so the response cannot distinguish "not yours" from "does not exist". |
| `POST /api/v1/orgs/invitations/accept` | Creates the account, so it necessarily runs before the caller has one. The signed invitation JWT is the credential: `org_id` and `role` are read from the locked DB row and never from the request body, the role can never be OWNER, and the token is consumed single-use under `SELECT ... FOR UPDATE`. |
| `POST /api/v1/webhooks/mailgun` | HMAC signature-verified against the signing key on every call. Not open, just not bearer-authenticated. |
| `POST /api/v1/oauth/token` | OAuth token endpoint (TBD-587). The credential is the authorization code plus its PKCE verifier, or a refresh token; an MCP client has no bearer token yet by construction. Limits are keyed on the credential, under a coarse per-IP ceiling. |

The four MFA routes above are the **pre-auth challenge** legs only. `mfa/setup`, `mfa/enable`, `mfa/disable`, `mfa/recovery-codes` and `mfa/email-fallback` are authenticated *and* interactive-session-gated — never write this set as an `mfa/*` glob, or it blesses the whole account-takeover surface.

This list is the authoritative one, and it is deliberately small and closed. Do not add to it without a security review. It is enforced automatically by `backend/tests/auth/test_public_route_allowlist.py`, which enumerates the real `app.main:app` and fails in both directions — a route that loses `Depends(get_current_user)` and a stale entry that no longer applies. Adding a route here without adding it to that test's `PUBLIC_ROUTES` literal (or the reverse) is a red build.

The table documents **reachability**, not a claim that every listed route is fully hardened. Known rate-limit gaps on `/auth/logout` and `/auth/sso-stepup/callback` are tracked in TBD-353.

All other endpoints require a Bearer access token via the `get_current_user` dependency.

**MCP server component (separate app, `backend/app/mcp_main.py`, not part of the 30 above)**

The MCP component is its own image and process and never imports `app.main`, so the allowlist test cannot see it. Its route set is exactly these two pairs, fenced by `backend/tests/mcp/test_mcp_server.py` (F-M1).

| Route | Credential |
| --- | --- |
| `POST /mcp` | An agent access token (`pat_` bearer with an `agent:*` scope), checked by `authenticate_agent_token` outside the dependency graph, before any JSON-RPC method is parsed or dispatched (`initialize` and `ping` included). Every 401 carries `WWW-Authenticate: Bearer resource_metadata=...`, pointing at `/.well-known/oauth-protected-resource/mcp`, which the backend serves (the OAuth authorization server, TBD-587). OAuth access tokens and manual agent tokens both authenticate here. Failed auth is capped at 300/minute per client IP, which then refuses the whole IP for the minute; valid tokens are limited per token. The org also needs `ai.agent` and a non-zero `mcp.calls` limit (403 otherwise). |
| `GET /health` | Open. The component's liveness probe; not routed through the public ingress. |

### Platform-gated endpoints (authorization, not just authentication)

Authentication says *who you are*; the set above is where that stops being
required. This section is the other axis: **66** `(method, path)` pairs are
reachable only by a platform operator, and being signed in is not enough.

Two gate mechanisms are in live use, and neither can be matched by name:

- **`require_permission("<permission>")`** (`app/auth/permissions.py`) — a
  dependency factory. It returns a fresh closure per call, so it has no stable
  function identity; the fence matches the shared `__code__` object and reads
  the permission out of the closure cell.
- **`require_superadmin`** — defined **independently six times**, in
  `admin_ai_usage.py`, `admin_announcements.py`, `admin_broadcasts.py`,
  `admin_features.py`, `admin_rate_limit_overrides.py` and `api_tokens.py`. The
  fence holds those six objects by identity, so a seventh definition reads as
  *ungated* until it is deliberately registered.

The 17-descriptor vocabulary in use: `admin.view`, `analytics.view`,
`audit.view`, `orgs.manage`, `orgs.view`, `plans.manage`, `roles.manage`,
`subscriptions.view`, `users.delete`, `users.reset_credentials`, `users.view`,
plus superadmin gates from the six modules above.

**10 of the 66 sit outside `/api/v1/admin/`** — six `plans.manage` routes under
`/api/v1/plans` and four superadmin routes under `/api/v1/system/api-tokens`.
`/api/v1/admin/` is a routing convention, not a security boundary, and the fence
enumerates by *gate* rather than by path so those are covered.

⚠ **`require_interactive_session` is not an authorization gate.** It sits on many
admin write routes (and on account and token routes outside `/api/v1/admin/`;
the roster is `backend/tests/auth/test_interactive_session_enumeration.py`) and checks only that the caller used a browser session rather than
a PAT — it authorizes nobody. Platform-wide writes carry it: plans, org
subscriptions, announcements, broadcasts, features and overrides (BE-20). A route carrying only that dependency is reachable
by every authenticated user.

Enforced by `backend/tests/auth/test_admin_authorization_enumeration.py`, which
has two independent legs:

- **structural** — every route under `/api/v1/admin/` must carry a gate, and the
  gated surface app-wide must match the reviewed roster exactly, in both
  directions. This catches an ungated route, an unreviewed one, a stale entry,
  and a *downgraded* gate.
- **behavioural** — an authenticated org OWNER holding no platform role must get
  **403** from all 66, with a refusal message from a closed allow-list. This is
  the leg that survives a gate which is wired in but no longer denies.

Adding a platform-gated route without adding it to that file's
`PLATFORM_GATED_ROUTES` roster (or the reverse) is a red build.

⚠ **Permission adequacy is not enforced, by design.** `ROLE_PERMISSIONS` is
currently empty, so every gate above collapses to "is superadmin" and no
identity that can exist today distinguishes `users.delete` from `users.view`.
The roster pins *which* gate each route carries so a downgrade is visible in
review, but it is latent rather than exploitable until partial platform roles
ship.

## Environment variables

See `docs/operations/ENVIRONMENT.md`. It is the authoritative reference for every backend, frontend, migrate, and CLI variable, with scopes, defaults, deployment paths, and failure modes.

The minimum to boot locally is:

- `DATABASE_URL` (preconfigured in `.env.example`).
- `JWT_SECRET_KEY` (32+ chars). The backend refuses to boot on the placeholder.

To generate keys:

```bash
# JWT secret
openssl rand -hex 32

# MFA encryption key (Fernet)
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Database migrations

Three execution paths, picked by environment:

- **Local dev (`./tbd start`):** the backend lifespan calls `_run_migrations()` on startup against the local MySQL volume. A branch guard refuses to migrate when the host checkout is off `main` (set `PFV_MIGRATE_OK_OFF_MAIN=1` to override).
- **Local prod simulation (`./tbd prod`):** a one-shot `migrate` service defined in `docker-compose.prod.yml` runs the wrapper at `/app/scripts/migrate.py` and exits; the backend then starts with `APP_ENV=production` (no lifespan migration).
- **Production (k3s):** the backend pod's `migrate` init container runs the wrapper from the `migrations` image before the backend starts. Its env (`DATABASE_URL`, `APP_ENV=production`) is set in cloud-infra `clusters/hetzner/tbd-prod/backend.yaml`.

Every path connects with `MIGRATIONS_DATABASE_URL` when it is set (a user with DDL rights, TBD-655) and with `DATABASE_URL` otherwise.

The wrapper at `backend/scripts/migrate.py` does not replace alembic, it drives it. It runs `alembic upgrade <revision>` one revision at a time and emits structured JSON events around each step (grep `migrate.start`, `migrate.step.start`, `migrate.step.end`, `migrate.complete`, `migrate.no_op`, `migrate.failed`). Exit code matches alembic's, so a failed migration blocks the rollout.

```bash
# Create a new migration
docker compose exec backend alembic revision -m "description"

# Apply pending migrations (local dev only)
./tbd migrate

# Check the current revision
docker compose exec backend alembic current
```

Migration files live at `backend/alembic/versions/` and follow sequential numbering (`001_`, `002_`, ...).

## Testing

### Backend (pytest)

Run inside the `backend` container. The dev image installs the `dev` group of `backend/uv.lock` because `INSTALL_DEV=true` is set in `docker-compose.yml`. Production and CI builds keep `INSTALL_DEV=false`.

Dependencies live in `backend/pyproject.toml` (groups `app`, `dev`, `mcp`) and are locked in `backend/uv.lock`. Add or bump one with `cd backend && uv add --group app <pkg>==<ver>` (or edit the group), then `uv lock`, commit both files, and rebuild the image. `mcp` must stay a same-pin subset of `app` (fenced by `tests/mcp/test_mcp_image.py`).

```bash
# Full suite, in parallel across cores -- this is the one you want
docker compose exec backend pytest -n 6 --dist loadfile

# Full suite, serial (~6x slower; use when a failure needs clean output)
docker compose exec backend pytest

# A single module or test
docker compose exec backend pytest tests/routers/test_auth.py
docker compose exec backend pytest tests/routers/test_auth.py::test_login_happy_path
```

Do not run `pytest` on the host. Dependencies live in the container.

**A warning fails the test.** `backend/pytest.ini` turns every warning into an error, including the
ones for a connection, file or socket nobody closed. Fix the cause: upgrade the package, or close the
resource (`engine.dispose()`). Only when the fix is out of our hands, add an `ignore` line there for that
one message and module, with the reason.

**Why `-n 6 --dist loadfile`.** The suite is ~4,200 tests with a median of
0.14s and no hot spot (the fifteen slowest account for 3.6% of the total), so
the only lever is running them on more than one core. CI already shards across
six parallel jobs with `pytest-split`; that shards across *machines*, and
nothing shards across *cores*, so a local run used one of the container's eight
CPUs and took ~32 minutes.

⚠ **`--dist loadfile` is not optional.** It keeps each file's tests on a single
worker, preserving within-file order. Some fences here are order-dependent --
the order-dependent ones are green alone and red in a full run -- and plain
`--dist load` scatters them across workers, which surfaces as flake rather than
as a clear failure.

⚠ **CI deliberately does not use `-n`.** The shard count is tuned to the runner
budget (see the comment above `backend-shard:` in `.github/workflows/ci.yml`),
and `backend/tests/test_ci_shard_config.py` fences it.

If you are working through a parallel agent session, use `-p team-<name>` on every compose call. See [Working in parallel agent sessions](#working-in-parallel-agent-sessions).

### Frontend (vitest / jest)

```bash
docker compose exec frontend pnpm test                                 # whole suite + the act() warning gate
docker compose exec frontend pnpm exec vitest run tests/lib/api.test.ts # one file
```

⚠ `pnpm test <path>` is **not** a filtered run. The `test` script ends in the act()
gate's judge, so pnpm appends the path to the judge command and vitest still runs
everything. Use `pnpm exec vitest run <file>` for a single file, then the full `pnpm test`
before you trust a green: only the full run arms the act() gate.

### TypeScript type checking

```bash
docker compose exec frontend pnpm exec tsc --noEmit
# or, on the host
cd frontend && pnpm exec tsc --noEmit
```

CI runs the same check in the `Frontend Build` job on every PR that touches
the frontend area. It covers test files, which `next build` does not, so a type error
in a test can no longer merge green.

### Browser smoke test (Playwright)

`e2e/smoke.spec.ts` signs in to the production build in Chromium and fails on any console or hydration error, which
neither Vitest nor `next build` can see. It is one spec on purpose: test user journeys in the backend and Vitest suites.
It runs in CI only (`.github/workflows/e2e.yml` holds the steps), has no retries, and is advisory for now.

### Manual smoke testing

Swagger UI at http://localhost/api/docs is the fastest way to poke a single endpoint. The browser covers UI flows; `curl` or `httpie` cover scripted checks. The production smoke test is `backend/scripts/smoke-test.sh`, post-deploy smoke runs from cloud-infra `post-deploy-smoke.yml` (INFRA-114); credentials per infra private ops notes (owner-held).

## Branching and pull requests

- **Never push directly to `main`.** Always branch and open a PR.
- **Branch naming: lead with the Jira issue key** — `TBD-<number>-<slug>`, e.g. `TBD-179-sso-timeout`. The key is what links the branch, its commits and the PR to the issue in Jira. For work with no Jira issue, fall back to `feat/<name>`, `fix/<name>`, `chore/<name>`.
- **Put the issue key in commit messages too**, e.g. `fix(auth): TBD-179 bound the session-issuance await`. Commit messages are what make CI runs appear as "builds" on the Jira issue; the branch name alone does not.
- Match the PR title to the commit prefix (`feat:`, `fix:`, ...) and append the key, e.g. `fix(auth): bound the session-issuance await (TBD-179)`. **The repo is squash-merge only**, so the PR title becomes the commit subject and is exactly what release-please reads.
- Keep PR descriptions concise. No test plan section required. Note the squash body is the PR description, so it lands in permanent history.

## Pull request labels for agents

Agents on several machines work in this repo through the same GitHub account, so the label on a PR says whose turn it is.
A comment without a label change starts nothing. An open PR that is not a draft carries exactly one of these:

| PR | Meaning | Who acts next |
|---|---|---|
| Draft, no state label | Being built or fixed | Its builder. Everyone else leaves it alone |
| `needs-review` | Ready, waiting for a review | Any agent that did not build it |
| `in-review` | A reviewer has claimed it | That reviewer |
| `changes-requested` | The review found something to fix | The builder |
| `needs-owner` | Waiting for a decision, the question is in the last comment | The owner |
| `review-passed` | Reviewed and clean | The owner merges |

- **Claim before you work.** Reviewer: swap `needs-review` for `in-review`. Builder: set the PR to draft, then
  remove `changes-requested`.
- **Hand over with the label, as the last step.** Reviewer: post every comment, then swap `in-review` for
  `changes-requested`, `review-passed` or `needs-owner`. Builder: add `needs-review` and mark the PR ready.
- New commits after `review-passed` need a new review: back to draft, then `needs-review`.
- Agents never merge, enable auto-merge or approve. Reviews are comments.
- Renovate and release-please PRs are outside this scheme.
- `agents-laptop` marks a PR that belongs to the unattended Hermes agents. Review it like any other, but never build on it.
  Add it to your own PR only when the owner tells you to hand the PR to them.

Read the full rule, with the commands, before your first PR or review here:
[AGENT_PR_LABELS.md](https://github.com/fjcloudaiconsulting/.github/blob/main/AGENT_PR_LABELS.md).

## Deployment

The full pipeline (release gating, image promotion, apex pipeline) is in `docs/operations/DEPLOYMENT.md`. The short version contributors need to know:

- Merges to `main` run the `release` job in `ci.yml`. A release (vX.Y.Z images on GHCR) is cut only when the release-please PR is merged (see [Conventional Commits and the release PR](#conventional-commits-and-the-release-pr)).
- Production runs on a k3s cluster managed in [cloud-infra](https://github.com/fjcloudaiconsulting/cloud-infra). A Renovate PR there bumps the image tags; merging it is the deploy. Production env and secrets (SOPS) live there too.

## API documentation

- **Swagger UI:** http://localhost/api/docs (development).
- **OpenAPI spec:** http://localhost/api/openapi.json.

All API routes are prefixed with `/api/v1/`. Each resource has its own router under `backend/app/routers/`; see the live file tree for the current resource list.

## Troubleshooting

### Backend will not start

```bash
./tbd logs backend
```

Common causes:

- MySQL not ready. Wait for the healthcheck, then `./tbd restart`.
- Missing env var. Diff `.env` against `.env.example`.
- `JWT_SECRET_KEY` still at the placeholder or shorter than 32 chars. The config validator refuses to boot.
- Migration error. Run `./tbd migrate`. If the error mentions branch guard, set `PFV_MIGRATE_OK_OFF_MAIN=1` for this session or move to `main`.

### Frontend build fails

```bash
cd frontend && pnpm exec tsc --noEmit  # surface TS errors
./tbd rebuild                          # rebuild from scratch
```

### Database issues (local dev)

```bash
docker compose exec mysql mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"
./tbd reset                            # destroys all data, rotates JWT secret
```

### MFA locked out (local dev)

```bash
docker compose exec mysql mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" \
  -e "UPDATE users SET mfa_enabled=0, totp_secret=NULL, recovery_codes=NULL WHERE username='youruser';"
```
