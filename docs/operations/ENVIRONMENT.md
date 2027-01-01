# Environment Variables

Source of truth for every environment variable that The Better Decision (pfv)
reads. If a variable is not listed here, it is not officially supported and may
be removed or renamed without notice.

## Audience

Anyone deploying, operating, or running pfv locally:

- Local developers (`docker compose` + `./tbd`)
- CI maintainers (GitHub Actions secrets, smoke tests)
- Production operators (cloud-infra `clusters/hetzner/tbd-prod/`)

## Table of contents

1. [Quick start](#quick-start)
2. [Variable reference (by component)](#variable-reference-by-component)
3. [Feature flags and runtime modes](#feature-flags-and-runtime-modes)
4. [Secrets vs non-secrets](#secrets-vs-non-secrets)
5. [Deployment paths](#deployment-paths)
6. [Common failure modes](#common-failure-modes)
7. [Related files](#related-files)

---

## Quick start

### Local development

Minimum to bring up the stack with `docker compose up`:

```bash
cp .env.example .env
# Open .env and set JWT_SECRET_KEY to a real 32+ char secret:
#   python -c "import secrets; print(secrets.token_urlsafe(64))"
./tbd start
```

The rest of `.env.example` is pre-populated with safe local-dev defaults.

### Production

Production env vars live in cloud-infra `clusters/hetzner/tbd-prod/` (plain
env in the manifests, secrets in SOPS-encrypted `*.secret.yaml`); see
[Secrets vs non-secrets](#secrets-vs-non-secrets). Merging a change there is
the deploy.

---

## Variable reference (by component)

Columns: name, required, default, where to set (Local / CI / Prod),
sensitive, purpose, failure mode if missing.

### Backend (FastAPI)

Loaded by `backend/app/config.py` via pydantic-settings (`.env` file +
process env). Every value has an env override; the name in the table is
the env-var name (uppercased).

| Variable | Required | Default | Local | CI | Prod | Sensitive | Purpose | Failure mode if missing |
|---|---|---|---|---|---|---|---|---|
| `APP_NAME` | no | `"The Better Decision"` | `.env` | conftest | tbd-prod manifest | no | Display name in emails and Swagger title. | Default used. |
| `APP_ENV` | yes | `production` | `.env` (`development`; dev compose also defaults the backend and mcp to it) | conftest, and `development` on the CI image smokes and migrations job | tbd-prod manifest (`production`) | no | Selects dev vs prod code paths (CORS, cookies, MFA fallback, lifespan migrations). | Defaults to `production` (INF-04, fail-safe): a workload that forgets it gets every production check, and a dev or CI run that forgets it refuses its committed dev secrets. Every process logs `config.app_env_unset` at import. Any value other than exactly `production`, `development` or `test` (for example `prod`, `Production` or `staging`) refuses to boot with `APP_ENV must be one of: production, development, test`, since it would otherwise skip every production check. `backend/tests/test_app_env_config.py` fails when a compose service or CI run that loads the settings does not set it. |
| `TBD_APP_VERSION` | no | `dev` | unset | unset | unset (reports `dev`) | no | Release version reported by `/health` (`version`). Baked into the published GHCR images at build time from the Dockerfile `ARG`; Builds without build args report `dev`. | Falls back to `dev`. |
| `TBD_APP_REVISION` | no | `dev` | unset | unset | unset (reports `dev`) | no | Git revision reported by `/health` (`revision`). Baked at build time like `TBD_APP_VERSION`. | Falls back to `dev`. |
| `LOG_LEVEL` | no | `INFO` | `.env` | conftest | tbd-prod manifest | no | Log level of the `app` loggers; other libraries log at INFO or above whatever this is. JSON lines on stdout. | Defaults to `INFO`. |
| `DATABASE_URL` | yes | `mysql+aiomysql://pfv2:pfv2_secret@mysql:3306/pfv2` | `.env` | conftest sets a placeholder | tbd-prod secret (also on the migrate init container) | yes (prod) | Async SQLAlchemy DSN of the app. Migrations use it too unless `MIGRATIONS_DATABASE_URL` is set. With `APP_ENV=production` every process refuses to boot when its password is one committed here (`pfv2_secret`, `root_secret`, `ci_root_secret`), and so on the default; the message names the variable only. | Backend cannot reach MySQL; lifespan and Alembic fail. |
| `MIGRATIONS_DATABASE_URL` | no | unset (falls back to `DATABASE_URL`) | unset (one local user) | unset | not yet; the migrate init container once the `tbd_migrate` user exists (TBD-655) | yes (prod) | Async SQLAlchemy DSN for migrations, so they can run as a user with DDL rights while the app's `DATABASE_URL` user keeps data rights only. Read by `alembic/env.py`, by `scripts/migrate.py` (the migrations image) and so by the dev lifespan's `alembic upgrade head`. Resolved in `backend/app/migration_url.py`. Refused in production with a committed dev or CI password, like `DATABASE_URL`. | Unset or blank: migrations use `DATABASE_URL`, as before. |
| `DB_POOL_SIZE` | no | `5` | `.env` | unset | tbd-prod manifest (optional override) | no | SQLAlchemy pool size per replica. See K8S-3 (PR #251). | Default 5 used. |
| `DB_MAX_OVERFLOW` | no | `10` | `.env` | unset | tbd-prod manifest (optional override) | no | SQLAlchemy max overflow per replica. See K8S-3 (PR #251). | Default 10 used. |
| `RATE_LIMIT_DB_POOL_SIZE` | no | `2` | unset | unset | unset (optional override) | no | Pool size of the sync rate-limit engine (`backend/app/rate_limit_db.py`), one per process. Must be at least 1. | Default 2 used; below 1 refuses to boot. |
| `RATE_LIMIT_DB_MAX_OVERFLOW` | no | `5` | unset | unset | unset (optional override) | no | Max overflow of the sync rate-limit engine. Must be at least 0. | Default 5 used; below 0 refuses to boot. |
| `STATE_DB_POOL_SIZE` | no | `2` | unset | unset | unset (optional override) | no | Pool size of the sync session-state engine (`backend/app/state_db.py`), one per process. Its executor has `STATE_DB_POOL_SIZE + STATE_DB_MAX_OVERFLOW` threads. Must be at least 1. | Default 2 used; below 1 refuses to boot. |
| `STATE_DB_MAX_OVERFLOW` | no | `5` | unset | unset | unset (optional override) | no | Max overflow of the sync session-state engine. Must be at least 0. | Default 5 used; below 0 refuses to boot. |
| `JWT_SECRET_KEY` | yes | none (placeholder rejected) | `.env` | conftest sets a long fixture value | tbd-prod secret (also on the migrate init container) | yes | HS256 key for access / refresh / reset / step-up / invite / verify-email tokens. Also keyed by recovery-code HMAC and MFA Fernet derivation, and the AI-key fingerprint (TBD-719; display only, so a rotation just changes newly computed values and each credential's stored one is rewritten on its next revalidate or key rotation). | Backend refuses to boot (`field_validator` rejects placeholder; min length 32). In production it also refuses a value committed to this repository (see [Secrets vs non-secrets](#secrets-vs-non-secrets)). |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | no | `15` | `.env` | unset | inherit default | no | Access-token lifetime. | Default 15. |
| `SESSION_LIFETIME_DAYS` | no | `30` | `.env` | unset | inherit default | no | Session TTL in days — drives the refresh cookie `Max-Age`, the refresh JWT `exp` claim, the session row TTL, AND the absolute-lifetime check, all in lockstep. Per-org override via `OrgSetting(key="session_lifetime_days")` (set from the Security settings page; 1-365, validated). Validator enforces `1 <= v <= 365`; out-of-range values refuse to boot. Unified into a single TTL by the 2026-05-18 session-stability refactor — previously split between `REFRESH_IDLE_TTL_DAYS` (idle) and `SESSION_LIFETIME_DAYS` (absolute), which left the org setting decorative for any value above the idle TTL. | Default 30. |
| `COOKIE_SECURE` | yes for prod | `true` | `.env` set to `false` for HTTP | `false` via conftest | tbd-prod manifest (`true`) | no | Marks refresh / step-up / sso-state cookies `Secure`. | If `true` on HTTP, browsers drop the cookie and login loops. |
| `AUTH_DEBUG_LOGGING` | no | `false` | `.env` | `true` via conftest autouse | unset (defaults to `false`) | no | Gates the `auth.refresh.rejected` log events emitted at every terminal-401 raise site in `/auth/refresh`. Default `false` keeps INFO logs quiet under normal operation. Flip to `true` during incident triage to capture the `reason` enum, then back to `false` once the diagnosis is in hand. The 401 itself is NOT gated — only the diagnostic emission. | Operator can't distinguish the eleven 401 paths in logs until the flag is on. |
| `MAILGUN_API_KEY` | no | `""` | `.env` (empty for console logging) | unset | tbd-prod secret | yes | Mailgun API key. When empty, `send_email` logs subject/recipient only. | Email sends are silently skipped (dev-mode logger). |
| `MAILGUN_DOMAIN` | with `MAILGUN_API_KEY` | `""` | `.env` | unset | tbd-prod manifest (`m.thebetterdecision.com`) | no | Mailgun sending domain. | Mailgun call URL is malformed; send fails. |
| `MAILGUN_REGION` | no | `""` | `.env` (empty for US) | unset | tbd-prod manifest (`eu`) | no | `eu` selects `api.eu.mailgun.net`. Empty selects the US endpoint. | Wrong region returns Mailgun 401 / 404. |
| `EMAIL_FROM` | no | `"The Better Decision <noreply@thebetterdecision.com>"` | `.env` | unset | tbd-prod manifest | no | RFC-5322 `From:` header for outbound mail. | Default sender used. |
| `APP_URL` | yes | `http://localhost` | `.env` | unset | tbd-prod manifest (`https://app.thebetterdecision.com`) | no | Base URL embedded in password-reset, email-verify, MFA, invite, and Google SSO callback links. | Email links point at localhost. |
| `MFA_ENCRYPTION_KEY` | yes if MFA used | `""` | `.env` (Fernet key) | unset | tbd-prod secret | yes | Fernet key for `users.mfa_secret_encrypted` at rest. | TOTP enroll / verify returns 500. |
| `MFA_RECOVERY_HMAC_KEY` | no | `""` | unset | unset | tbd-prod secret when adopted | no | Optional dedicated HMAC key for recovery-code hashing. Unset (default) = hash under the `JWT_SECRET_KEY`-derived key, fully backward compatible. When set, new/regenerated recovery hashes key off this secret so rotating `JWT_SECRET_KEY` no longer invalidates them; existing hashes still verify via permanent jwt-derived + raw-jwt fallbacks. Validated only when set: `>=32` chars and MUST differ from `JWT_SECRET_KEY` (rejected at boot otherwise). Decoupling is asymptotic — 0% of existing hashes protected on flip-on, growing only as users regenerate. See `specs/mfa-recovery-hmac-key-decouple.md`. | None (unset = today's behavior). |
| `API_TOKEN_HMAC_KEY` | yes for prod | `""` | unset | unset | tbd-prod secret | yes | HMAC-SHA256 pepper for hashing superadmin Personal Access Tokens (`pat_…`) at rest, used DIRECTLY (never `derive_hmac_key`) so it is decoupled from `JWT_SECRET_KEY` rotation — the same lesson as `MFA_RECOVERY_HMAC_KEY`, but load-bearing here because a rotation would 401 the whole automation fleet. Validated when set: `>=32` chars and MUST differ from `JWT_SECRET_KEY`. **Required in production**: an explicit `model_validator` refuses to boot if unset when `APP_ENV=production`. Unset off-prod falls back to a `JWT_SECRET_KEY`-derived key for dev convenience only. See `specs/2026-07-21-superadmin-api-tokens-design.md`. | Prod: backend refuses to boot. Dev: PAT hashes key off the jwt-derived fallback. |
| `API_TOKEN_HMAC_KEY_PREV` | no | `""` | unset | unset | tbd-prod secret during rotation | yes | Verify-only previous pepper for graceful `API_TOKEN_HMAC_KEY` rotation: a presented token is matched against the primary hash then this prev hash, so a two-deploy rotation (mint under new, verify under new-or-prev) never 401s live tokens. Clear once all tokens minted under the old key have expired or been re-minted. | Tokens minted under the old key stop verifying the moment the key rotates. |
| `MCP_JWT_SECRET_KEY` | yes for `./tbd prod` | none | dev compose hardcodes its own | unset | not yet (deploy follow-up) | yes | Feeds `JWT_SECRET_KEY` of the `mcp` component (TBD-561) in `docker-compose.prod.yml`. The component's OWN secret: it satisfies the boot validator and can neither verify nor mint a backend session. Never copy the backend's value. | `./tbd prod` refuses to start (compose `:?`). |
| `MCP_MFA_RECOVERY_HMAC_KEY` | yes for `./tbd prod` | none | dev compose hardcodes its own | unset | not yet (deploy follow-up) | yes | Feeds `MFA_RECOVERY_HMAC_KEY` of the `mcp` component (unused there, required by the boot validator; `>=32` chars, differs from its JWT secret). Never copy the backend's value. | `./tbd prod` refuses to start (compose `:?`). |
| `API_TOKEN_DEFAULT_EXPIRY_DAYS` | no | `30` | unset | unset | inherit default | no | Default token lifetime pre-selected in the mint UI. | Default 30. |
| `API_TOKEN_MAX_EXPIRY_DAYS` | no | `90` | unset | unset | inherit default | no | Server-enforced hard cap on token lifetime at mint (`expires_in_days > max` → 422; never client-trusted). | Default 90. |
| `AI_CREDENTIAL_ENCRYPTION_KEY` | yes when AI providers used | `""` | `.env` (Fernet key) | unset | tbd-prod secret | yes | Fernet key for `org_ai_credentials.encrypted_api_key` / `encrypted_bearer_token`. MUST differ from `MFA_ENCRYPTION_KEY`; lifespan KEK guard fatal-logs `config.ai_credential_key_reuses_mfa_key` and refuses to boot on collision (except `APP_ENV=test`). | All `/api/v1/settings/ai-providers` writes return 500. |
| `AI_CREDENTIAL_ENCRYPTION_KEY_PREV` | no | `""` | unset | unset | tbd-prod secret during rotation | yes | Previous-rotation Fernet key. Decrypt falls back to it when current key fails. Clear after re-encrypting all rows. | Existing rows can't be decrypted post-rotation until cleared. |
| `AI_NATIVE_ENABLED` | no | `false` | `.env` `false` | `.env` `false` | tbd-prod manifest `false` | no | Master env gate for platform (hosted) AI. Off: no org can turn platform AI on, and the platform model catalog and spend-watch jobs stay idle. Named after the `native` provider stub removed in TBD-584. | Platform AI unavailable to every org. |
| `MCP_OAUTH_ENABLED` | no | `false` | dev compose `true` | unset | unset (stays `false` until the pen-test) | no | Turns on the MCP OAuth authorization server (TBD-587): the two `/.well-known/oauth-*` documents, `/api/v1/oauth/register`, `/token` and the consent API. Read per request. | Every one of those routes answers the plain 404 of an unknown path. |
| `AI_NATIVE_CURRENT_CONSENT_VERSION` | no | `"ai-terms-2026-12"` | unset | unset | unset | no | The AI Terms version an organization must have accepted. Leave it unset: the code default is the version `/ai-terms` publishes, and a pin here drifts. POSTs to `/api/v1/settings/ai-providers/consent` must carry this exact `consent_version` string — any mismatch (older OR newer) returns 400 `code=consent_version_outdated` with the current version in the response body. Bump to force every org to re-consent on the next admin-UI mount; existing rows are never auto-upgraded (spec §3.5). | A stale value would block all consent writes; a mistakenly-bumped value would force surprise re-prompts. |
| `PLATFORM_AI_OPENROUTER_API_KEY` | no | `""` | unset | unset | not bound yet (wired at go-live, from a Secret) | yes | House key for platform-provided AI (TBD-586), the only platform provider. Set on the **backend** component only: the mcp process refuses to boot when it is set. | Empty = platform AI off (fail closed). |
| `GOOGLE_CLIENT_ID` | yes for SSO | `""` | `.env` (OAuth client id) | unset | tbd-prod secret | yes | Google OAuth2 client id. | SSO endpoints 503; button (if forcibly shown) crashes the redirect. |
| `SETUP_TOKEN` | yes outside development and test, until the first user exists | `""` | unset (dev skips the check) | unset (tests skip the check) | production secret | yes | INF-05 first-user bootstrap secret. With `APP_ENV=production` and no user yet, `POST /api/v1/auth/register` (the `/setup` page) must carry it, compared in constant time; `/api/v1/auth/status` then reports `setup_token_required: true` so the page shows the field. Google sign-in cannot create that first user (`?sso_error=setup_required`). Development and test skip this check. Once any user exists it is never read by the route. Set it to 32 to 256 printable ASCII characters without whitespace, such as a token generated by `openssl rand -hex 32`. | Unset refuses first-user setup (403 `setup_token_invalid`, log `auth.setup_token_unset`); a live install with users is unaffected. An invalid length or character stops the backend at boot. |
| `CAPTCHA_REQUIRED` | no | `true` with `APP_ENV=production`, `false` otherwise (INF-05) | `.env` `false` | unset (defaults to `false`) | tbd-prod manifest `true` (backend and scheduler); the release smoke sets `false` | no | Master switch for the sign-up bot gate. When `true`, `/api/v1/auth/signup/start` refuses any request without a token verified by the provider. Exposed to the frontend via `/api/v1/auth/status` so a backend flip is a real rollback on the next page load. First-run setup (`/api/v1/auth/register`, only while `user_count == 0`) has no captcha and requires `SETUP_TOKEN` outside development and test. | Bot signups not blocked when `false`. An explicit `false` is the rollback lever during a provider outage: production boots and logs `config.production_open_default` (`reason=captcha_not_required`) at startup. When required in production, the API (backend and scheduler, the workloads that run `app.main`) refuses to boot while `CAPTCHA_SECRET` is empty or a Cloudflare Turnstile test secret, or `CAPTCHA_EXPECTED_HOSTNAME` or `CAPTCHA_EXPECTED_ACTION` is unset; it logs `config.production_captcha_open` with the variable names, never a value. The migrate job and mcp do not check (they get no `CAPTCHA_*` value). |
| `CAPTCHA_PROVIDER` | no | `"turnstile"` | `.env` | `.env` | tbd-prod manifest | no | Label only today (no dispatch logic). Reserved for a second provider later. | Mislabeled events / metrics; no functional impact. |
| `CAPTCHA_SECRET` | yes when `CAPTCHA_REQUIRED=true` | `""` | `.env` (Cloudflare test secret `1x0000000000000000000000000000000AA`) | unset | tbd-prod secret (real Cloudflare siteverify secret) | yes | The provider's siteverify shared secret. Never logged. The Turnstile dev test secret always returns success on any token. | Production with the captcha required refuses to boot on an empty value or any of Cloudflare's three Turnstile test secrets (`TURNSTILE_TEST_SECRETS`); rollback by setting `CAPTCHA_REQUIRED=false`. |
| `CAPTCHA_VERIFY_URL` | no | `https://challenges.cloudflare.com/turnstile/v0/siteverify` | `.env` (default) | `.env` (default) | tbd-prod manifest (same default) | no | Provider siteverify endpoint. Override only when swapping providers. | Wrong URL means 404 / 4xx and the gate fails closed. |
| `CAPTCHA_VERIFY_TIMEOUT_S` | no | `5.0` | `.env` (5) | `.env` (5) | tbd-prod manifest (5) | no | **Per-phase** httpx timeout for the siteverify POST — httpx expands the bare float to connect / write / read / pool, and `read` is charged per socket read, so on its own it bounds no total. Pair it with `CAPTCHA_VERIFY_TOTAL_TIMEOUT_S` below. Below ~3s risks false negatives under provider latency spikes; above ~10s holds the request worker too long. | Too low: legit signups fail closed under load. Too high: backend worker tied up. Must be `> 0` and `<=` `CAPTCHA_VERIFY_TOTAL_TIMEOUT_S` — **enforced at construction, so a violating pair is boot-fatal** rather than silently making the aggregate the binding bound. |
| `CAPTCHA_VERIFY_TOTAL_TIMEOUT_S` | no | `20.0` | `.env` (20) | `.env` (20) | tbd-prod manifest (20) | no | **Aggregate** ceiling for one siteverify call (TBD-328), wrapping only the awaited POST. Closes the gap `CAPTCHA_VERIFY_TIMEOUT_S` cannot: a provider dribbling one byte just under the per-phase read budget would otherwise hold a worker indefinitely on the synchronous, public, pre-auth `/api/v1/auth/signup/start` path. Tripping it fails closed with `reason=timeout` and logs `captcha.verify.timeout` (with `timeout_s`, `total_timeout_s`, and `bound`), same event as a per-phase trip. **Read `bound` first when triaging:** `aggregate` means every phase stayed inside its budget while the call as a whole did not (the drip feed); `per_phase` means one phase stalled. Different Cloudflare remediations. | Must be `> 0` and `>=` `CAPTCHA_VERIFY_TIMEOUT_S`. **Enforced at construction — a violating pair refuses to boot**, because it would otherwise fail 100% of signups closed on a healthy-looking app whose only symptom is a captcha timeout an operator reads as a provider outage. Too high and the availability bound this exists for is toothless. |
| `CAPTCHA_EXPECTED_HOSTNAME` | no | `""` | `.env` empty (skipped in dev) | unset | tbd-prod manifest (`app.thebetterdecision.com`) | no | Pins the `hostname` field of the verify response. Empty disables the check (provider's widget-domain allowlist still applies). | Tokens issued from a different origin are still accepted when empty, so production with the captcha required refuses to boot on it. |
| `CAPTCHA_EXPECTED_ACTION` | no | `""` | `.env` empty | unset | tbd-prod manifest (`register`) | no | Pins the `action` field of the verify response (set client-side via the Turnstile widget options). Defense-in-depth pairing for the hostname pin. | Tokens issued for a different action would be accepted when empty, so production with the captcha required refuses to boot on it. |
| `BILLING_UI_ENABLED` | no | `false` | `.env` `false` | unset (defaults to `false`) | tbd-prod manifest `false` (flip to `true` when payment platform is wired) | no | Master switch for the customer-facing plan / trial / billing surface. When `false`, the trial banner, settings Billing tab, and `/settings/billing` plan grid are hidden; `/settings/billing` renders an explanatory empty state. Admin / operator views under `/admin/*` and `/system/*` are unaffected. Exposed via `/api/v1/auth/status` so a backend flip becomes a customer-facing change on the next page load. The one backend gate: while `false`, the owner self-service plan change `PUT /api/v1/subscriptions/plan` answers 403 (operators still move orgs through the admin console). The rest of `/api/v1/subscriptions` and `/api/v1/plans` stays reachable. | Trial / billing UI visible to customers when `true` before payment is live. Flip to `false` to hide. |
| `FEATURE_REPORTS_V2` | no | `false` | `.env` `false` | unset (defaults to `false`) | tbd-prod manifest `true` | no | Master switch for the Reports v2 backend. When `false`, every route under `/api/v1/reports/*` returns 404 via a router-level dependency. Spec `specs/2026-05-22-reports-v2-flexible-canvas.md` §11. The frontend has no separate flag. | Reports surface unreachable from any client when `false`. Reports listing / CRUD / query unavailable. |
| `TBD_CAPTCHA_SITE_KEY` | yes when `CAPTCHA_REQUIRED=true` | `1x00000000000000000000BB` (Turnstile always-pass test key) | `.env` (test key) | `.env` (test key) | tbd-prod manifest (real Cloudflare site key) | no | Runtime site key the widget renders against. Changing the value needs a redeploy only. Widget render is gated on both `captcha_required` from `/api/v1/auth/status` AND a non-empty site key, so an empty value here means no widget renders even when the backend asks for one. | Empty in prod + `CAPTCHA_REQUIRED=true` → users can never obtain a token, every sign-up start attempt is rejected with `captcha_failed`. |
| `GOOGLE_CLIENT_SECRET` | yes for SSO | `""` | `.env` | unset | tbd-prod secret | yes | Google OAuth2 client secret. | SSO token exchange fails with `invalid_client`. |
| `BACKEND_CORS_ORIGINS` | yes | `http://localhost:3000` | `.env` (`http://localhost`) | unset | tbd-prod manifest: `https://app.thebetterdecision.com` only. Never list the apex or `www` origins (FE-01) | no | Comma-separated allowlist for `Access-Control-Allow-Origin`. CORS here allows credentials, and the `SameSite=Lax` refresh cookie is sent on any same-site request, so every listed origin can mint access tokens for a signed-in visitor. List only origins that serve the app itself. In production the app is same-origin with the API (`TBD_API_URL=""`), so it needs no CORS grant at all, and the apex static site makes no API calls (`scripts/build-apex.sh` fails the build on any `/api/v1` reference). Its CSP reports go out through `report-uri`, which needs no CORS. | Only a cross-origin frontend (`TBD_API_URL` set to another origin) breaks with a CORS error. Listing the apex or `www` turns a compromise of the marketing site into account takeover. In production a `*` or `http://` origin is logged at startup as `config.production_open_default` (`reason=cors_origin_insecure`, INF-05). |
| `DEFAULT_PLAN_SLUG` | no | `pro` | `.env` (optional) | unset | inherit default | no | Default subscription plan slug at first-user creation. | Default `pro` used (beta posture). |
| `TRIAL_DURATION_DAYS` | no | `14` | `.env` (optional) | unset | inherit default | no | Trial duration assigned at first-user creation. | Default 14 used. |
| `OFX_PARSE_MAX_CONCURRENT` | no | `4` | `.env` (optional) | unset | inherit default | no | Global ceiling on simultaneous OFX statement parses (child processes) in one backend process. OFX files parse in a hard-killable child process so a pathological / adversarial upload cannot pin a CPU core after the request returns; this bounds how many can run at once. Per-replica (compute-only isolation, horizontally-scale-safe). Over the ceiling → HTTP 429 after `OFX_PARSE_QUEUE_WAIT_S`. | Default 4. Raise for more import throughput at the cost of more peak CPU/RAM; lower to protect a small box. |
| `OFX_PARSE_MAX_PER_ORG` | no | `2` | `.env` (optional) | unset | inherit default | no | Per-org ceiling on concurrent OFX parses, so one org cannot occupy every global slot and starve others. Over-cap → HTTP 429 immediately (non-blocking). Set `0` to disable the per-org cap (global cap still applies). Keep this STRICTLY BELOW `OFX_PARSE_MAX_CONCURRENT` to preserve cross-org fairness: setting it equal to or above the global ceiling lets a single org monopolize every parse slot. | Default 2. |
| `OFX_PARSE_QUEUE_WAIT_S` | no | `5.0` | `.env` (optional) | unset | inherit default | no | Bounded wait (seconds) for a free GLOBAL slot before returning HTTP 429, instead of queueing unbounded. `0` = reject immediately when full. The per-org cap always rejects immediately regardless of this value. | Default 5s. Too high holds request workers waiting; too low returns 429 under transient bursts. |
| `OFX_PARSE_TIMEOUT_S` | no | `10.0` | `.env` (optional) | unset | inherit default | no | Wall-clock parse budget (seconds). On overrun the parser child process is terminated (SIGTERM→SIGKILL) so CPU is actually reclaimed, and the request gets HTTP 400. | Default 10s. Raise to allow larger statements; too high lets a runaway hold a slot longer. |
| `OFX_MAX_ROWS` | no | `10000` | `.env` (optional) | unset | inherit default | no | Post-parse transaction-count cap for an OFX file → HTTP 413 on excess. Restored to 10 000 now that parsing is isolated + killable (was temporarily lowered to 2 000 as a pre-isolation DoS stopgap). | Default 10 000. Files above the cap must be split by date range. Import confirm accepts at most `MAX_CONFIRM_ROWS` (10 000, `app/schemas/import_schemas.py`) rows, so raising this past 10 000 needs that constant raised too. |
| `EXPORT_MAX_ROWS` | no | `2000000` | `.env` (optional) | unset | inherit default | no | Pre-flight `COUNT(*)` ceiling across every table the export registry includes (TBD-222). Above it `scripts/export_org.py` refuses and points the operator at the `privacy@` email channel. | Default 2 000 000. A refusal is safe: no partial artifact is produced. |
| `EXPORT_MAX_BYTES` | no | `1073741824` | `.env` (optional) | unset | inherit default | no | Cumulative encoded-output ceiling for one export, checked incrementally and aborted the moment it is crossed. A row count does NOT bound bytes (`transactions.description` is free text; several columns are unbounded JSON), and bytes is what exhausts a 512 MB single-instance box. | Default 1 GiB. On abort with `--out` the `.part` file is UNLINKED, so nothing is left at or beside the destination; with `--stdout` the bytes already redirected are trailer-less and fail verification by design. |
| `PFV_RUNTIME` | removed | unset | unset | unset | unset | no | No longer read (INF-01). `app_platform` used to make `rate_limit.get_client_ip` trust the previous platform's connecting-IP header. That header is now ignored everywhere. Use `CLIENT_IP_HEADER`. Safe to remove from any manifest that still sets it. | None. |
| `CLIENT_IP_HEADER` | yes for k3s prod | unset | unset | unset | `cf-connecting-ip` in the cloud-infra backend, MCP server and frontend manifests | no | Header `rate_limit.get_client_ip` trusts for the visitor's IP when it holds one valid IP. The MCP server (`app.mcp_main`) reads it too: its per-IP failed-auth ceiling keys on `get_client_ip`. The frontend `proxy.ts` access log (`remote_addr`) follows the same rule. Set only where the origin accepts our Cloudflare zone exclusively (Authenticated Origin Pulls, INFRA-93). A Cloudflare-ranges firewall is not enough: a Worker on another zone can set `x-real-ip`, which Cloudflare forwards as `CF-Connecting-IP`. | Unset behind Cloudflare: rate limits, `audit_events.ip_address` and the MCP failed-auth ceiling key on Cloudflare edge IPs (agents behind one edge share one failed-auth budget). Set without Authenticated Origin Pulls: callers can pick their own IP. |
| `FORWARDED_ALLOW_IPS` | no | `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,127.0.0.1,::1` (also the backend and MCP images' `ENV`) | inherit default | unset | cloud-infra backend and MCP server manifests: the cluster's pod network only (INF-01) | no | Peers whose `X-Forwarded-For` and `X-Forwarded-Proto` are believed, in the backend and the MCP server. uvicorn reads the variable itself: the image and compose commands pass no `--forwarded-allow-ips`, which would override it. `rate_limit.get_client_ip` takes its own `X-Forwarded-For` walk from the same value (`Settings.forwarded_allow_ips`), so one variable narrows both. Comma-separated IP addresses or CIDR networks; a valid `CLIENT_IP_HEADER` still wins. | Unset: the default (every private range and loopback). A malformed entry (a typo, host bits set, `*`) stops the process at startup with `invalid settings: forwarded_allow_ips`. |
| `PFV_MIGRATE_OK_OFF_MAIN` | no | unset | shell / `.env` only when needed | unset | unset | no | Escape hatch for the lifespan + `./tbd migrate` branch guard. Allows migrations from a non-`main` checkout. | Without it, lifespan and `./tbd migrate` refuse to run on a feature branch. |

#### Backend MySQL container (local dev only)

These are consumed by the `mysql` service in `docker-compose.yml`, not by
the Python backend. They must match the credentials embedded in
`DATABASE_URL`.

| Variable | Required | Default | Local | Sensitive | Purpose |
|---|---|---|---|---|---|
| `MYSQL_ROOT_PASSWORD` | yes | `root_secret` | `.env` | yes (locally trivial) | MySQL root password (init only). |
| `MYSQL_DATABASE` | yes | `pfv2` | `.env` | no | Schema created at init. |
| `MYSQL_USER` | yes | `pfv2` | `.env` | no | App-level MySQL user created at init. Must match `DATABASE_URL`. |
| `MYSQL_PASSWORD` | yes | `pfv2_secret` | `.env` | yes (locally trivial) | `MYSQL_USER`'s password. Must match `DATABASE_URL`. |

Production MySQL runs in-cluster (namespace `data`); credentials live in
`DATABASE_URL` (a SOPS secret) and not in any per-mysql-container env. See
[cloud-infra `clusters/hetzner/data/`](https://github.com/fjcloudaiconsulting/cloud-infra/tree/main/clusters/hetzner/data).

#### Backend seed helpers (`./tbd seed`)

Only consumed by `backend/seed.py`. Optional; defaults give the `demo /
demo1234` user documented in CONTRIBUTING.md.

| Variable | Default | Purpose |
|---|---|---|
| `SEED_USERNAME` | `demo` | Username of the seeded user. |
| `SEED_EMAIL` | `demo@example.com` | Email of the seeded user. |
| `SEED_PASSWORD` | `demo1234` | Password of the seeded user. |
| `SEED_FIRST_NAME` | `Demo` | First name of the seeded user. |
| `SEED_LAST_NAME` | `User` | Last name of the seeded user. |
| `SEED_ORG` | `Demo Household` | Org name created for the seeded user. |
| `SEED_ANCHOR_DATE` | today | Date the whole dataset is generated relative to, ISO `YYYY-MM-DD`. Pin it to reproduce a dataset exactly. Raises on a malformed value rather than falling back to today. The API only accepts billing periods that start at most 3653 days ago or 366 days ahead. The seed's periods start up to about three months before the anchor and must all fit that range: otherwise the seed stops partway, after it has already reset the org's old data. |
| `SEED_RANDOM_SEED` | `20260101` | Integer seed for the dataset's RNG. Same anchor + same seed on a fresh DB gives an identical dataset. |

### Frontend (Next.js)

All frontend config is read at runtime (`TBD_*`, via
`frontend/lib/runtime-config.ts`): the root layout serialises it into
`window.__TBD_CONFIG__` per request, so ONE image serves every environment and
changing a value needs a redeploy or restart, not a rebuild. Never use
`NEXT_PUBLIC_*` (CI fails on it). The apex static export (`TBD_BUILD_TARGET=apex`,
`TBD_APP_URL`, `TBD_APEX_URL`, `TBD_GA_*`) is a separate artifact whose
inputs are build-time by nature; `next.config.apex.ts` inlines them.

| Variable | Required | Default | Local | CI | Prod | Sensitive | Purpose | Failure mode if missing |
|---|---|---|---|---|---|---|---|---|
| `TBD_API_URL` | no | `""` | `.env` (empty for same-origin via nginx) | unset | tbd-prod manifest (empty for same-origin via ingress) | no | Prefix prepended to fetch URLs in `lib/api.ts`. Empty means same-origin. | Cross-origin deployments lose API access if missing and not same-origin. |
| `TBD_SITE_URL` | no | empty (no canonical headers emitted) | `.env` (`https://app.thebetterdecision.com`) | unset | inherit `.env.example` or set explicitly | no | Canonical URL used in SEO metadata (sitemap, robots, OG image URLs). | Canonical tags and OG URLs are omitted. |
| `TBD_GOOGLE_SSO_ENABLED` | yes when SSO is wired | `false` | `.env` (`true` to show the button) | unset | tbd-prod manifest (`true`) | no | `GoogleSSOButton`, `LoginPageBody`, and `RegisterPageBody` render the "Sign in with Google" button only when this is exactly the string `"true"`. | Button is hidden; users have no SSO entry point. |
| `TBD_APP_VERSION` | no | `dev` | unset | unset | unset | no | Stamped into feedback widget payloads as `app_version`. | Falls back to `dev`. |
| `BACKEND_INTERNAL_URL` | no | unset | unset | unset | unset | no | No longer read by the frontend (TBD-624): server components make no backend requests. Safe to remove from any manifest that still sets it. | None. |
| `HOSTNAME` | yes | unset | unset | unset | tbd-prod manifest (`0.0.0.0`) | no | Forces Next standalone server to bind on all interfaces inside the container. | Next binds to the container hostname only and the pod's probes and Service cannot reach it. |
| `NODE_ENV` | implicit | `production` in built image, `development` under `next dev` | container default | container default | container default | no | Switches CSP `unsafe-eval`, dev-only error logging, hot reload. | Production behavior assumed when unset (Next default). |

### Migrate init container

The `migrate` init container of the backend pod (the `migrations` image) runs
`python /app/scripts/migrate.py` before the backend starts. Its env is
declared separately from the backend container in the same manifest.

| Variable | Required | Where | Purpose |
|---|---|---|---|
| `APP_ENV` | yes | tbd-prod manifest (`production`) | Selects prod code paths. |
| `DATABASE_URL` | yes | tbd-prod secret | Migration target when `MIGRATIONS_DATABASE_URL` is unset. Same Secret key as the backend container. |
| `MIGRATIONS_DATABASE_URL` | no | tbd-prod secret (once added, TBD-655) | Migration target with the migrations user's DDL rights. Wins over `DATABASE_URL`. |
| `API_TOKEN_HMAC_KEY` | yes | tbd-prod secret | Required in production by `Settings()` at import, same reason. |
| `JWT_SECRET_KEY` | yes | tbd-prod secret | Required because `backend/app/config.py` instantiates `Settings()` at import; the JWT validator refuses the placeholder. Without this the migrate container crashes before alembic runs. See PR #202. |

---

## Feature flags and runtime modes

Most env vars above are config. The variables below are flags / switches
that change application behavior at runtime. Treat them as part of the
deploy contract.

| Variable | Component | What it does | Reference |
|---|---|---|---|
| `CLIENT_IP_HEADER=cf-connecting-ip` | backend, MCP server, frontend | `get_client_ip` (the backend, and the MCP server's failed-auth ceiling) and the frontend access log read the visitor's IP from that header (k3s behind Cloudflare). Safe only with Authenticated Origin Pulls (INFRA-93). | INFRA-83, INFRA-97, INF-02, `backend/app/rate_limit.py`, `backend/app/mcp_main.py`, `frontend/proxy.ts` |
| `PFV_MIGRATE_OK_OFF_MAIN=1` | backend (lifespan + `./tbd migrate`) | Escape hatch for the branch guard that refuses to run migrations from a non-`main` checkout. Off-by-default. | `tbd` CLI, `backend/app/main.py` |
| `PFV_DEPDRIFT_SKIP=1` | `./tbd` CLI | Skips the host-vs-container `pnpm-lock.yaml` SHA check on `./tbd start`. | `tbd` CLI line 48, PR #249 |
| `PFV_DEPDRIFT_HOST_HASH`, `PFV_DEPDRIFT_CONTAINER_HASH` | `./tbd` CLI (tests only) | Test seam for the drift guard. Not for human use. | `tbd` CLI |
| `TBD_GOOGLE_SSO_ENABLED=true` | frontend (runtime) | Shows the "Sign in with Google" button on `/login`, `/register`, and step-up flows. Hidden otherwise. | PR #229 |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `RATE_LIMIT_DB_POOL_SIZE`, `RATE_LIMIT_DB_MAX_OVERFLOW`, `STATE_DB_POOL_SIZE`, `STATE_DB_MAX_OVERFLOW` | backend | SQLAlchemy pool sizing of the three engines each backend process opens (async app, sync rate-limit, sync session-state). Peak connections per process = `(DB_POOL_SIZE + DB_MAX_OVERFLOW) + (RATE_LIMIT_DB_POOL_SIZE + RATE_LIMIT_DB_MAX_OVERFLOW) + (STATE_DB_POOL_SIZE + STATE_DB_MAX_OVERFLOW)`, 29 at the defaults (15 + 7 + 7). Keep `replicas *` that total under the DB user's and server's connection caps. | PR #251 (K8S-3), TBD-785 |
| `COOKIE_SECURE` | backend | When `true`, cookies are flagged `Secure` and browsers refuse to send them over HTTP. Must be `false` for local-dev HTTP and `true` for prod HTTPS. | `backend/app/config.py` |
| `AUTH_DEBUG_LOGGING=true` | backend | Enables the `auth.refresh.rejected` structured log event at every terminal-401 raise site in `/auth/refresh`. Each event carries a stable `reason` enum and 8-char SHA-256 prefixes of jti/sid (raw values are never logged). Flip on during incident triage; disable when done. The 401 still fires regardless of the flag — only the diagnostic emission is gated. | `backend/app/routers/auth.py` (`_log_refresh_rejected`), `backend/app/config.py` |
| `APP_ENV=production` | backend | Disables lifespan migrations (delegates to the `migrate` init container), opens production-only auth paths. | `backend/app/main.py`, `backend/app/routers/auth.py` |
| `MCP_OAUTH_ENABLED=true` | backend | Serves the MCP OAuth authorization server. Off, its routes 404 like unknown paths; existing OAuth access tokens still work on `/mcp` until they expire (1 hour), refresh does not. | `backend/app/routers/oauth.py` |
| `MAILGUN_API_KEY=""` | backend | When empty, `send_email` logs the recipient and subject and returns without calling Mailgun. Use for local dev. | `backend/app/services/email_service.py` |

---

## Secrets vs non-secrets

Production values live in cloud-infra `clusters/hetzner/tbd-prod/`: plain env
in the manifests, secrets in SOPS-encrypted `*.secret.yaml` (see the cloud-infra
[runbook](https://github.com/fjcloudaiconsulting/cloud-infra/blob/main/docs/runbooks.md),
"Write or rotate a Kubernetes Secret").

These are secrets (never plain env):

- `DATABASE_URL`
- `MIGRATIONS_DATABASE_URL` (when set)
- `JWT_SECRET_KEY`
- `MFA_ENCRYPTION_KEY`
- `MFA_RECOVERY_HMAC_KEY` (only when adopted; optional)
- `API_TOKEN_HMAC_KEY` (required in production)
- `API_TOKEN_HMAC_KEY_PREV` (when rotating the PAT pepper)
- `AI_CREDENTIAL_ENCRYPTION_KEY`
- `AI_CREDENTIAL_ENCRYPTION_KEY_PREV` (when rotating)
- `PLATFORM_AI_OPENROUTER_API_KEY` (backend only, never on mcp)
- `MAILGUN_API_KEY`
- `MAILGUN_WEBHOOK_SIGNING_KEY`
- `CAPTCHA_SECRET`
- `SETUP_TOKEN` (needed only until the first user exists)
- `GOOGLE_CLIENT_ID`
- `GOOGLE_CLIENT_SECRET`

The manifests read each one they set through `secretKeyRef`. When adding a variable, check whether it is a secret before making it plain env.

With `APP_ENV=production`, `Settings()` (backend, mcp and the migrate job) refuses to boot when any
secret setting holds a value committed to this public repository (the dev compose defaults, the
`.env.example` placeholder, the CI and test fixtures) or one starting `dev-only` (INF-03,
`_PUBLIC_SECRET_VALUES` in `backend/app/config.py`, fenced by
`backend/tests/test_public_secret_defaults.py`). There is no exception: the release smoke, which
boots the published images in production mode, generates its `JWT_SECRET_KEY` and
`API_TOKEN_HMAC_KEY` in each container at start (`compose.smoke.yaml`), and the values it used to
commit are refused like the others.

The same processes refuse a `DATABASE_URL` or `MIGRATIONS_DATABASE_URL` whose password is a dev or
CI database password committed here (`_PUBLIC_DB_PASSWORDS`, fenced by
`backend/tests/test_public_db_password.py`), whether in the DSN's password or in a `password` or
`passwd` query argument. The release smoke generates its database password per run into its
`smoke-db` volume, and its old literals are refused too. `./tbd prod` rehearses production, so it
needs a `.env` whose `MYSQL_PASSWORD`, `MYSQL_ROOT_PASSWORD` and `DATABASE_URL` are not the
`.env.example` values (on an existing volume, change the MySQL users' passwords too, or start from
`./tbd reset`). It also needs a real captcha setup or an explicit `CAPTCHA_REQUIRED=false`: an
older `.env` that omits the line now gets the production default (`true`), and the API refuses to
boot on the Turnstile test secret.

---

## Deployment paths

### Local development

1. `cp .env.example .env`
2. Edit `.env`:
   - Set `JWT_SECRET_KEY` to a real 32+ char secret.
   - Leave Mailgun blank for console-logged email.
   - Leave Google blank unless you have real OAuth credentials.
   - `TBD_GOOGLE_SSO_ENABLED=false` unless you do (otherwise the
     button errors out on click).
3. `./tbd start`
4. `docker compose` reads `.env` via `env_file: .env` on the backend
   service. The frontend service gets `TBD_API_URL` inline from `docker-compose.yml`.

### CI (GitHub Actions)

Tests run inside `backend/tests/conftest.py`, which sets `DATABASE_URL`,
`APP_ENV=development`, and a fixture `JWT_SECRET_KEY` directly. CI does
NOT consume `.env`. The steps that load the settings outside pytest (the
image import smokes and the Backend Migrations job) set `APP_ENV=development`
themselves, since unset means production (INF-04).

The `release` job in `.github/workflows/ci.yml` deploys nothing (see
[`DEPLOYMENT.md`](DEPLOYMENT.md)). No workflow uses smoke credentials and
there are no GitHub secrets for them. The post-deploy smoke (cloud-infra `post-deploy-smoke.yml`, INFRA-114)
runs `backend/scripts/smoke-test.sh`; where its credentials live is in infra private ops notes (owner-held).

### Production

Production env and secrets live in cloud-infra `clusters/hetzner/tbd-prod/`.
Merging a change there is the deploy (Flux applies it); see
[`DEPLOYMENT.md`](DEPLOYMENT.md).

Frontend `TBD_*` vars are runtime only: changing one rolls the same
image with the new env, with no rebuild.

---

## Common failure modes

### "Google SSO button doesn't appear in production"

Symptom: `/login` and `/register` render without the "Sign in with
Google" button. Cause: `TBD_GOOGLE_SSO_ENABLED` is not set (or not exactly the
string `"true"`) in the running frontend. Fix: confirm the variable is in the
`frontend` env of cloud-infra `clusters/hetzner/tbd-prod/frontend.yaml` with
value `"true"`, and on the running pod
(`kubectl -n tbd-prod exec deploy/frontend -- printenv TBD_GOOGLE_SSO_ENABLED`),
then merge the fix there. No rebuild is needed. Also check the manifest has
`TBD_API_URL`, `TBD_GOOGLE_SSO_ENABLED` and `TBD_CAPTCHA_SITE_KEY` rather than
the old `NEXT_PUBLIC_*` keys.

### "Audit log shows ingress IP not user IP in production"

Symptom: `audit_events.ip_address` records Cloudflare edge or `10.42.x.x`
addresses. Cause: `CLIENT_IP_HEADER=cf-connecting-ip` is missing from the
cloud-infra `tbd-prod` backend manifest (or, for the frontend access log's
`remote_addr`, from the frontend manifest). Fix it there, then verify by hitting
any audited endpoint and inspecting the newest `audit_events` row in prod
MySQL.

### "Rate-limited endpoints return 500"

Symptom: every rate-limited endpoint (login, register, password reset)
returns 500. Cause: the limiter counts in the MySQL `rate_limits` table
(INFRA-121), so MySQL is unreachable or the `rate_limits` table is missing
(migration `085_rate_limits` not applied). The rest of the app fails with it.

### "Frontend can't reach the API in production"

Symptom: every fetch returns 404 or hits the wrong host. Cause:
`TBD_API_URL` is set to a value other than the empty string
when the frontend is same-origin with the backend (the production
default). Fix: leave `TBD_API_URL=""` in the frontend manifest so
fetch URLs become relative and route through Traefik
back to the `backend` Service.

### "Email sending fails silently"

Symptom: password reset / verify / invite emails never arrive. Cause:
`MAILGUN_API_KEY` empty (dev-mode logger only), or
`MAILGUN_DOMAIN` / `MAILGUN_REGION` mismatch. Fix in prod: confirm all
three are populated in the `tbd-prod` backend manifest and secret and that `MAILGUN_REGION=eu`
matches the configured Mailgun account region. A US-region key paired
with `MAILGUN_REGION=eu` returns Mailgun 401.

### "Backend refuses to boot with `JWT_SECRET_KEY` error"

Symptom: backend crashloops with `ValueError: JWT_SECRET_KEY must be set
to a real secret`. Cause: the env var is missing, still equals the
placeholder, or is shorter than 32 chars. Fix: regenerate
(`python -c "import secrets; print(secrets.token_urlsafe(64))"`) and set
in `.env` (local) or in the `tbd-prod` secret (prod). The
`migrate` init container also needs this variable bound (PR #202).

### "Lifespan refuses to migrate on a feature branch"

Symptom: `./tbd start` boots the backend, but lifespan logs
`migrate.skipped reason=non_main_branch`. Cause: branch guard. Fix:
switch to `main` for migrations, or set `PFV_MIGRATE_OK_OFF_MAIN=1` in
`.env` if you genuinely need to run lifespan migrations from the branch.

---

## Related files

- `.env.example` — copy-paste template with placeholder values and inline
  comments matching the Purpose column in this doc.
- cloud-infra `clusters/hetzner/tbd-prod/` — authoritative production env
  (manifests plus SOPS `*.secret.yaml`).
- `docker-compose.yml` — local-dev stack. Frontend env is inline; backend
  pulls from `.env` via `env_file`.
- `docker-compose.prod.yml` — single-host production compose. Not used by
  the current production deploy.
- `backend/app/config.py` — pydantic-settings `Settings` model. Source of
  truth for backend env names, defaults, and validators.
- `backend/app/rate_limit.py` — `CLIENT_IP_HEADER` consumer; its trusted proxies come from `FORWARDED_ALLOW_IPS` (`backend/app/config.py`).
- `backend/Dockerfile`, `backend/Dockerfile.mcp` — the images' `FORWARDED_ALLOW_IPS` default.
- `backend/app/security.py` — `JWT_SECRET_KEY` consumer.
- `backend/app/services/email_service.py` — Mailgun env consumer.
- `frontend/proxy.ts` + `lib/security-headers.ts` — per-request CSP, `TBD_API_URL` origin
  allowlist (via `lib/security-headers.ts`).
- `frontend/components/auth/GoogleSSOButton.tsx` — gates on
  `TBD_GOOGLE_SSO_ENABLED`.
- `pfv` (CLI) — `PFV_DEPDRIFT_*` and `PFV_MIGRATE_OK_OFF_MAIN` consumers.
- `.github/workflows/ci.yml` (`release` job) — release-please and image promotion
  (no deploy).
- `CONTRIBUTING.md` — local-dev setup walkthrough.
