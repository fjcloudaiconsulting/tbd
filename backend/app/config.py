import ipaddress
import logging
import os

from pydantic import ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

logger = logging.getLogger(__name__)

# Cloudflare Turnstile's always-pass test secret, which .env.example ships for dev.
TURNSTILE_ALWAYS_PASS_SECRET = "1x0000000000000000000000000000000AA"
# All of Cloudflare's published Turnstile test secrets (always pass, always fail, token spent).
TURNSTILE_TEST_SECRETS = frozenset(
    {
        TURNSTILE_ALWAYS_PASS_SECRET,
        "2x0000000000000000000000000000000AA",
        "3x0000000000000000000000000000000AA",
    }
)

# INF-04: the only APP_ENV values the settings accept; unset means production.
APP_ENVS = ("production", "development", "test")

# INF-03: every secret-bearing setting. In production none may hold a value from
# ``_PUBLIC_SECRET_VALUES`` or one starting "dev-only".
SECRET_FIELDS = (
    "jwt_secret_key",
    "mfa_recovery_hmac_key",
    "api_token_hmac_key",
    "api_token_hmac_key_prev",
    "mfa_encryption_key",
    "ai_credential_encryption_key",
    "ai_credential_encryption_key_prev",
    "mailgun_api_key",
    "mailgun_webhook_signing_key",
    "google_client_secret",
    "platform_ai_openrouter_api_key",
    "setup_token",
)
# Secret values committed to this public repository for dev, CI and tests. Anyone can read them,
# so production refuses them. tests/test_public_secret_defaults.py scans docker-compose*.yml,
# .env.example, compose.smoke.yaml, the workflows and tests/conftest.py and fails on a literal
# missing here. Never remove an entry when its source changes: git history keeps the value public.
_PUBLIC_SECRET_VALUES = frozenset(
    value.casefold()
    for value in {
        "change-me-generate-a-real-secret",  # .env.example, the field default
        "dev-only-shared-api-token-hmac-key-not-for-prod",  # docker-compose.yml
        "dev-only-mcp-jwt-secret-never-the-backend-value",  # docker-compose.yml, mcp
        "dev-only-mcp-mfa-recovery-hmac-key-unused-here",  # docker-compose.yml, mcp
        "ci-migration-smoke-jwt-key-not-a-real-secret",  # ci.yml, Backend Migrations
        "ci-migration-smoke-mfa-key-distinct-01",  # ci.yml, Backend Migrations
        "ci-migration-smoke-pat-key-distinct-02",  # ci.yml, Backend Migrations
        "test-jwt-secret-that-is-long-enough-for-pytest-1234567890",  # tests/conftest.py
        "smoke-jwt-key-not-a-real-secret-0000000000",  # compose.smoke.yaml before per-run keys
        "smoke-pat-key-not-a-real-secret-11111111111",  # compose.smoke.yaml before per-run keys
    }
)

# Database passwords committed for the dev compose stack (.env.example, the database_url default)
# and CI's service container. Production refuses a DSN that uses one. The release smoke
# generates its own per run (compose.smoke.yaml); "smoke" and "smoke-root" are its old literals.
_PUBLIC_DB_PASSWORDS = frozenset({"pfv2_secret", "root_secret", "ci_root_secret", "smoke", "smoke-root"})


def _parse_forwarded_allow_ips(
    value: str,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """``FORWARDED_ALLOW_IPS`` as networks: comma-separated, trimmed, empty entries dropped.

    Stricter than uvicorn, which turns an entry it cannot parse into a literal that
    matches no peer, and trusts every peer for a bare ``*``: here both refuse to boot.
    """
    entries = [e.strip() for e in value.split(",") if e.strip()]
    try:
        return tuple(ipaddress.ip_network(e) for e in entries)
    except ValueError:
        raise ValueError(
            "FORWARDED_ALLOW_IPS must be comma-separated IP addresses or CIDR networks "
            "with no host bits set; '*' and other literals are refused."
        ) from None


class Settings(BaseSettings):
    # App
    app_name: str = "The Better Decision"
    # INF-04: unset means production, so a workload that forgets APP_ENV gets the production checks
    # instead of Swagger and lifespan migrations. Dev compose, CI and conftest set it explicitly.
    app_env: str = "production"
    log_level: str = "INFO"
    # Baked at image build time (backend/Dockerfile ARGs, env TBD_APP_VERSION /
    # TBD_APP_REVISION); /health reports them. "dev" outside a published image.
    tbd_app_version: str = "dev"
    tbd_app_revision: str = "dev"

    # Database
    database_url: str = "mysql+aiomysql://pfv2:pfv2_secret@mysql:3306/pfv2"

    # SQLAlchemy connection pool sizing. Each backend process opens three
    # pools (the async app engine and the sync rate-limit and session-state
    # engines), so its peak DB connections = (db_pool_size + db_max_overflow)
    # + (rate_limit_db_pool_size + rate_limit_db_max_overflow)
    # + (state_db_pool_size + state_db_max_overflow), 29 at the defaults,
    # and the total is replicas times that. Keep it well under the DB
    # user's and server's connection caps. Override via env vars.
    db_pool_size: int = 5
    db_max_overflow: int = 10
    rate_limit_db_pool_size: int = 2
    rate_limit_db_max_overflow: int = 5
    state_db_pool_size: int = 2
    state_db_max_overflow: int = 5

    # Pool recycle MUST stay under the App Platform → droplet VPC's
    # idle-connection drop interval. Once a pooled connection sits
    # idle longer than that, the kernel TCP socket on the App-side is
    # dead but the pool doesn't know — pre_ping fires, blocks reading
    # from the dead socket until the kernel TCP RTO (tens of seconds),
    # and every endpoint that touches the DB hangs. 280 s is a
    # conservative ceiling well under the typical 300 s NAT timeout.
    db_pool_recycle: int = 280

    # connect_timeout is passed through to ``aiomysql.connect()`` and
    # bounds initial handshake. Sized for cold-start under transient
    # VPC blips — too tight breaks legitimate slow connects without
    # buying back user-visible latency.
    #
    # Per-operation read/write timeouts are NOT exposed here:
    # aiomysql 0.2.0 (pinned in pyproject.toml) doesn't accept
    # them. Stale-socket bounds live at ``db_pool_recycle`` (rotate
    # before NAT drop) and at the route-local handler timeout.
    db_connect_timeout: int = 10

    # Auth
    jwt_secret_key: str = "change-me-generate-a-real-secret"
    jwt_access_token_expire_minutes: int = 15
    jwt_algorithm: str = "HS256"
    # Dedicated HMAC key for MFA recovery-code hashing. Optional: when unset
    # (the default), recovery codes hash under the jwt_secret_key-derived key
    # exactly as before. When set, NEW/regenerated recovery hashes key off this
    # secret instead, so rotating jwt_secret_key no longer invalidates them.
    # See specs/mfa-recovery-hmac-key-decouple.md. This is an operational
    # rotation-decoupling knob, not a key-separation upgrade — purpose
    # derivation already separates recovery codes from JWT signing.
    mfa_recovery_hmac_key: str = ""
    # Session TTL (days) — drives the refresh cookie ``Max-Age``, the
    # refresh JWT ``exp`` claim, the session row TTL, AND the
    # absolute-lifetime check. Single TTL since the 2026-05-18 session-
    # stability refactor: the previous split between ``refresh_idle_ttl_days``
    # and ``session_lifetime_days`` left the org-configurable setting
    # decorative for any value above the idle TTL. Now a per-org override
    # via ``OrgSetting(key="session_lifetime_days", value=…)`` extends or
    # shortens the cookie, the JWT, and the absolute check in lockstep.
    # System default applies when no org override exists.
    session_lifetime_days: int = 30

    # Cookies — True in production (HTTPS), False in dev (HTTP)
    cookie_secure: bool = True

    # Auth diagnostic logging. When True, ``/auth/refresh`` emits a
    # structured ``auth.refresh.rejected`` event at every terminal-401
    # raise site with a stable ``reason`` enum and 8-char hash prefixes
    # of jti/sid (PII guard — raw values never leave the process).
    # Default OFF in production to keep INFO-level logs quiet under
    # normal operation; flip to True during incident triage and back
    # off once the diagnosis is in hand.
    auth_debug_logging: bool = False

    # Absolute ceiling on the wall-clock time the ``/auth/refresh``
    # handler may spend before the route returns 503. Each session-store
    # call is bounded by 2 s socket timeouts and a 1 s lock wait
    # (``rate_limit_db._build_engine``); this ceiling sits above the
    # deepest /refresh branch so normal slow paths still
    # complete, and below the frontend's 45 s reactive-recovery
    # abort so a wedged handler always surfaces as a clean 503 the
    # browser can retry on instead of a silent hang with no log.
    refresh_handler_timeout_s: float = 25.0

    # Email (Mailgun)
    mailgun_api_key: str = ""
    mailgun_domain: str = ""
    mailgun_region: str = ""  # "eu" for EU endpoint, empty for US
    email_from: str = "The Better Decision <noreply@thebetterdecision.com>"
    app_url: str = "http://localhost"  # used for email links

    # MFA
    mfa_encryption_key: str = ""  # Fernet key for encrypting TOTP secrets

    # AI credentials (BYO provider keys, PR1 of AI tier train)
    # Fernet key for encrypting per-org provider API keys in
    # ``org_ai_credentials.encrypted_api_key`` (and ``encrypted_bearer_token``,
    # which only rows of the removed ollama provider hold).
    # MUST be a different Fernet key from ``mfa_encryption_key`` — the
    # lifespan KEK guard refuses to boot when the two SHA-256 hashes match.
    # ``_PREV`` is the previous-rotation key; decrypt falls back to it
    # when the current key fails, enabling lazy rotation in place.
    ai_credential_encryption_key: str = ""
    ai_credential_encryption_key_prev: str = ""
    # Master env gate for platform (hosted) AI. The ``native`` provider
    # stub it was named after was removed in TBD-584.
    ai_native_enabled: bool = False
    # MCP OAuth authorization server (TBD-587). Off: every route in
    # ``app.routers.oauth`` answers 404 like an unknown path. Stays off in
    # production until the server has had its own pen-test.
    mcp_oauth_enabled: bool = False
    # Pinned ToS version for the native-provider consent flow. POSTs to
    # /api/v1/settings/ai-providers/consent must carry this exact
    # consent_version string — any mismatch (older OR newer) returns
    # 400 code=consent_version_outdated. Bump this value when shipping
    # a new ToS to force every org to re-consent on the next admin-UI
    # mount; existing consent rows are never auto-upgraded (spec §3.5).
    # The string is included in the error response so the frontend can
    # re-prompt with the current version. It is the version /ai-terms
    # publishes (frontend/lib/aiTerms.ts), pinned to it through
    # frontend/tests/fixtures/ai-terms-version.json (TBD-592). Leave the env
    # var unset in deployments: a pin there silently diverges from the page.
    ai_native_current_consent_version: str = "ai-terms-2026-10"

    # TBD-586: the house key for platform-provided AI (OpenRouter only). Set on
    # the ``backend`` component ONLY: ``mcp_main`` refuses to boot when it is
    # set (the MCP process never dispatches). Empty = platform AI off.
    platform_ai_openrouter_api_key: str = ""

    # Wall-clock bound on a single LLM dispatch call inside
    # ``ai_dispatch``. The per-provider HTTP adapters carry their own
    # coarse connect/read timeouts (10 s validate, 30-60 s chat), but a
    # slow or hung provider can still pin a dispatch worker for the full
    # adapter budget. This tighter wall-clock ceiling wraps every adapter
    # call in ``asyncio.wait_for`` so a single call can never exceed it.
    # On timeout the dispatcher records a system-failure ledger row and
    # raises ``AIDispatchFailed("provider_timeout")`` (5xx). Architect-
    # mandated reliability bound (AI tier decision, 2026-05-22).
    #
    # NOTE: this bounds a SINGLE provider attempt, not the whole dispatch.
    # ``call_llm_structured`` wraps each attempt in ``_with_dispatch_timeout``
    # *inside* the retry loop (``STRUCTURED_OUTPUT_MAX_RETRIES`` + 1 = up to
    # 3 attempts), so the worst-case wall clock for a structured dispatch is
    # ~3x this value (~90 s at 30 s). That still sits under DO/Cloudflare's
    # 100 s origin-response ceiling, so the request is not truncated upstream.
    #
    # The original 5 s ceiling proved too tight in production: a single
    # structured-output completion for a real provider routinely exceeds
    # 5 s, so every attempt flat-lined at ~5000 ms and all AI features
    # returned the "temporarily unavailable" empty state. 30 s/attempt
    # covers a real round-trip while still bounding a hung provider well
    # under the adapter's coarse read budget. Tunable via
    # ``AI_DISPATCH_TIMEOUT_S``.
    ai_dispatch_timeout_s: float = 30.0

    # Google SSO
    google_client_id: str = ""
    google_client_secret: str = ""

    # CORS
    backend_cors_origins: str = "http://localhost:3000"

    # INF-01: the peers whose X-Forwarded-For / X-Forwarded-Proto are believed.
    # uvicorn reads the same variable itself (no --forwarded-allow-ips on the
    # command line), and the backend and MCP images set this default as ENV, so
    # one value sets both uvicorn's trust and rate_limit.get_client_ip's own
    # X-Forwarded-For walk. A deployment narrows it to its proxies' addresses.
    forwarded_allow_ips: str = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,127.0.0.1,::1"

    # Founding-members program (2026-06-22).
    # Throttle for the per-user last_active_at stamp: only re-stamp when the
    # stored value is older than this many seconds (≤1 write/user/window).
    last_active_stamp_throttle_seconds: int = 3600

    # Billing
    default_plan_slug: str = "pro"  # "pro" during beta, "free" when billing goes live
    trial_duration_days: int = 14

    # INF-05: the first-user bootstrap secret. With no user yet and any APP_ENV
    # but development or test, ``POST /auth/register`` (the /setup page) must
    # carry it, and an empty value refuses setup outright.
    setup_token: str = ""

    # CAPTCHA (registration bot gate)
    # When ``captcha_required`` is True the ``/api/v1/auth/signup/start`` handler
    # calls ``app.captcha.verify_captcha`` BEFORE any DB work or email send,
    # and refuses registration on any non-OK result (rejection, timeout,
    # mismatch). When False the verify call short-circuits to ok=disabled and
    # registration proceeds without a captcha token.
    #
    # Flipping ``captcha_required`` is the rollback path during a provider
    # outage — frontend reads the same flag from ``/api/v1/auth/status`` so a
    # backend flip-to-False also drops the widget-render gate on the next
    # page load.
    #
    # ``captcha_secret`` is provider-specific (Cloudflare Turnstile siteverify
    # secret today). Never logged. Provider test secret
    # ``1x0000000000000000000000000000000AA`` always returns success and is
    # safe in dev / CI.
    captcha_required: bool = False
    captcha_provider: str = "turnstile"
    captcha_secret: str = ""
    captcha_verify_url: str = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    captcha_verify_timeout_s: float = 5.0
    # Aggregate ceiling for ONE siteverify call (TBD-328).
    #
    # ``captcha_verify_timeout_s`` above is a *per-phase* bound: httpx
    # expands a bare float to connect / write / read / pool, and ``read``
    # is charged per socket read rather than per response. A provider
    # dribbling one byte just under the read budget therefore keeps the
    # call alive with no aggregate bound at all — the shape TBD-179
    # verified against a real drip-feed server on the Google OAuth
    # exchange and TBD-266 closed on the Mailgun sends. This site is
    # worse than either: the verify is inline on the synchronous, public,
    # pre-auth ``POST /api/v1/auth/signup/start``, so an unbounded call parks
    # a worker per registration attempt on an unauthenticated endpoint.
    #
    # A *setting* rather than the module constant TBD-179 and TBD-266
    # used, deliberately. Those constants were right there because their
    # per-phase partner (``GOOGLE_OAUTH_TIMEOUT``, ``MAILGUN_TIMEOUT``)
    # is a module constant too, so the pair moves together in one commit.
    # Here the per-phase bound is already operator-tunable, and splitting
    # one policy across an env var and a literal fails silently and
    # fail-closed: raising ``CAPTCHA_VERIFY_TIMEOUT_S`` during a provider
    # slowdown would make an invisible literal the binding constraint and
    # refuse every registration, with the operator's only remediation
    # lever as the cause. Both halves live in one mechanism instead.
    #
    # ⚠ Do NOT "simplify" this back to a module constant in
    # ``app/captcha.py``. That cleanup looks like a tidy-up and is the
    # exact regression the paragraph above describes: it re-splits one
    # policy across an env var and a literal, and the resulting failure
    # is silent, fail-closed, and points the operator at their own
    # remediation lever as the cause. Argue with the reason, not with
    # the shape. (A fence asserting the *absence* of such a constant was
    # tried and deleted in review — it matched on the name, so a mutant
    # that reintroduced the split under any other name sailed past it.
    # The behavioural fences in
    # ``tests/test_captcha_aggregate_timeout.py`` catch it properly:
    # they monkeypatch the setting and assert the bound moves with it,
    # so a bound reading anything else goes red regardless of naming.)
    #
    # Verify is ONE call, so the floor is one per-phase read budget, not
    # two as in TBD-179's two-call exchange. 20.0 is a deliberate
    # narrowing and no value here can be shown "non-narrowing": per-phase
    # also permits a connect and a write, so e.g. 3s connect + 9s read +
    # 8s read violates no per-phase bound and still trips 20s. The
    # judgement is that a siteverify taking longer than 20s has already
    # failed from the registering human's point of view. Do not restate
    # this value as provably safe. Raising the per-phase bound without
    # raising this one starts failing healthy signups closed: a public
    # registration endpoint refusing real humans with ``captcha_failed``,
    # which no ordinary captcha test would notice because every one of
    # them answers instantly.
    #
    # That relationship — ``0 < per_phase <= total`` — is enforced by
    # ``_validate_captcha_timeouts`` below, not by a unit test reading
    # these defaults. Such a test existed and was deleted in review: once
    # the validator runs at construction, a violating default makes the
    # module-scope ``settings = Settings()`` raise, so the assertion can
    # never be reached in a state where it would fail. The validator
    # covers these defaults AND the env overrides a defaults-only check
    # is blind to, which is the case that actually reaches production.
    captcha_verify_total_timeout_s: float = 20.0
    # Optional defense-in-depth pins. Empty string disables the check (the
    # provider's domain allowlist on the widget still applies).
    captcha_expected_hostname: str = ""
    captcha_expected_action: str = ""

    # Billing UI (customer-facing plan / trial / billing surface)
    # When ``billing_ui_enabled`` is False (the pre-payment default), the
    # customer-facing billing surface is hidden: the trial banner returns
    # null, the settings Billing tab is filtered out of the nav, and
    # ``/settings/billing`` renders an explanatory empty state instead of
    # the plan grid. Admin / operator views under ``/admin/*`` and
    # ``/system/*`` are unaffected.
    #
    # The flag is exposed via ``/api/v1/auth/status`` (same shape as
    # ``captcha_required``) so a backend flip becomes a real customer-
    # facing change on the next page load. Flip to True when the payment
    # platform is wired.
    #
    # One backend gate: while the flag is off, the owner self-service
    # ``PUT /api/v1/subscriptions/plan`` answers 403 (no payment is taken
    # yet; operators use the admin console). The rest of
    # ``/api/v1/subscriptions`` and ``/api/v1/plans`` stays reachable; the
    # gated frontend components just don't call them when the flag is off.
    billing_ui_enabled: bool = False

    # Reports v2 (flexible canvas + AST query engine)
    # When ``feature_reports_v2`` is False (the pre-launch default), the
    # ``/api/v1/reports/*`` router-level dependency
    # ``require_reports_v2_enabled`` raises a hard 404 on every route,
    # and the surface is
    # effectively invisible. Flip to True once the frontend lands. See
    # ``specs/2026-05-22-reports-v2-flexible-canvas.md`` §11.
    feature_reports_v2: bool = False

    # Plans (forecast-driven plan builder)
    # When ``feature_plans`` is False (the pre-launch default), the
    # ``/api/v1/scenarios/*`` router-level dependency ``require_feature``
    # raises a hard 404 on every route and the frontend hides the nav
    # item. Flip to True (or override via SystemSetting / OrgSetting)
    # once the frontend lands.
    feature_plans: bool = False

    # Custom Dashboard (W4 customizable dashboard — gridstack.js canvas)
    # Ships ON by default (global flip). The ``/api/v1/dashboard/*`` router
    # and the frontend nav resolve through the feature gate, so a per-org
    # OrgSetting of ``"off"`` (or a global SystemSetting of ``"off"``) is the
    # supported rollback: it flips the flag off for that org and the frontend
    # falls back to LegacyDashboard, which is kept for exactly this reason.
    feature_custom_dashboard: bool = True

    # Planning tools — Forecast and Budgets (TBD-197)
    # Ship ON for every existing and new org. Unlike reports/plans these are
    # table stakes, not opt-in surfaces: turning one off is a deliberate
    # per-org choice made by that org's OWN admin (an ``orgpref.<name>=off``
    # OrgSetting row masked in ``feature_gate.resolve_feature``), not a
    # rollout flag. These floors exist so an operator can still close the
    # surface fleet-wide in an incident.
    feature_forecast: bool = True
    feature_budgets: bool = True

    # Scheduled Tasks (recurring org operations — billing-period close, recurring transactions, etc.)
    # When ``scheduler_enabled`` is False, the tick loop does not run and no
    # scheduled tasks execute. When True, the tick loop runs with an interval
    # of ``scheduler_tick_seconds`` and acquires a distributed lock with TTL
    # ``scheduler_lock_ttl_seconds`` to prevent concurrent runs across replicas.
    scheduler_enabled: bool = True
    scheduler_tick_seconds: int = 900
    scheduler_lock_ttl_seconds: int = 600
    # Rollout guard: cap how many orgs may perform real work (a job that closes a
    # billing period, generates recurring transactions, or emails members) in a
    # single tick. A fresh deploy or long-downtime catch-up would otherwise mutate
    # and email every org at once; the cap drains the backlog across ticks instead
    # (skipped orgs stay due and are picked up next tick). Set to 0 (or any value
    # <= 0) for no cap (pre-guard burst behavior).
    scheduler_max_orgs_per_tick: int = 25

    # OFX statement-import parsing isolation + concurrency (DoS mitigation).
    # OFX files are parsed in a hard-killable child process
    # (``app.services.import_ofx_service``): on timeout the process is
    # terminated so a pathological / adversarial file cannot pin a CPU core
    # after the request returns. These knobs bound the blast radius on the
    # single-replica prod box. Each replica runs its own executor + child
    # processes (compute-only isolation), so the caps are per-replica and
    # horizontally-scale-safe.
    #
    # ``ofx_parse_max_concurrent``: global ceiling on simultaneous OFX
    #   parses (child processes) in this process.
    # ``ofx_parse_max_per_org``: per-org ceiling — one org cannot occupy
    #   every slot. Over-cap → HTTP 429 immediately.
    # ``ofx_parse_queue_wait_s``: bounded wait for a free GLOBAL slot before
    #   returning 429 (smooths transient bursts; 0 = reject immediately).
    # ``ofx_parse_timeout_s``: wall-clock parse budget; on overrun the child
    #   is terminated and the request gets HTTP 400.
    # ``ofx_max_rows``: post-parse transaction cap → HTTP 413. Restored to
    #   10 000 now that parsing is isolated + killable (was temporarily
    #   lowered to 2 000 as a pre-isolation DoS stopgap).
    ofx_parse_max_concurrent: int = 4
    ofx_parse_max_per_org: int = 2
    ofx_parse_queue_wait_s: float = 5.0
    ofx_parse_timeout_s: float = 10.0
    ofx_max_rows: int = 10_000

    # Superadmin email broadcast (spec 2026-07-18).
    # ``broadcast_max_recipients``: hard backstop cap — POST /{id}/send
    # refuses a recomputed segment count above this outright, guarding
    # against a segment-query bug blasting far more people than plausible.
    # ``broadcast_pacing_seconds``: sleep between sends in the drain loop.
    # ``broadcast_max_attempts``: ``resume`` only retries recipient rows
    # with ``attempts`` below this, so a permanently bad address isn't
    # hammered on every resume.
    # ``broadcast_batch_size``: recipients per Mailgun batch-sending call
    # (2026-07-19 batch-sending revision, MA6). Hard-capped at 1000
    # (Mailgun's per-call limit) where the value is consumed by the drain,
    # not here — this default is already at the cap.
    broadcast_max_recipients: int = 10000
    broadcast_pacing_seconds: float = 1.0
    broadcast_max_attempts: int = 3
    broadcast_batch_size: int = 1000

    # Mailgun delivery webhooks (spec 2026-07-20).
    # ``mailgun_webhook_signing_key``: the domain's HTTP webhook signing key
    # (distinct from ``mailgun_api_key``), used to HMAC-verify inbound
    # POST /api/v1/webhooks/mailgun events. Empty (the default) means the
    # endpoint FAILS CLOSED — every request is rejected with 404 and no
    # delivery status is ever recorded (Ruling W1).
    # ``mailgun_webhook_timestamp_tolerance_s``: freshness window for the
    # signature's ``timestamp`` field; requests older (or newer) than this
    # many seconds are rejected as stale, mitigating replay.
    mailgun_webhook_signing_key: str = ""
    mailgun_webhook_timestamp_tolerance_s: int = 900

    # Superadmin Personal Access Tokens (PAT).
    # ``api_token_hmac_key``: dedicated HMAC pepper for hashing PAT
    # plaintext (analogous to ``mfa_recovery_hmac_key``, but REQUIRED in
    # production rather than optional — a PAT's blast radius on leak is
    # much wider than a recovery code, so there is no jwt-derived
    # fallback allowed in prod). Unset is fine in dev, where hashing
    # falls back to ``derive_hmac_key(b"api_token")``.
    # ``api_token_hmac_key_prev``: previous-rotation key, verify-only —
    # ``token_hash_candidates`` includes it so tokens minted under the
    # old key keep validating during a rotation window.
    api_token_hmac_key: str | None = None
    api_token_hmac_key_prev: str | None = None
    api_token_default_expiry_days: int = 30
    api_token_max_expiry_days: int = 90
    # Throttle window for the per-request ``last_used_at`` / ``last_used_ip``
    # stamp (spec §8): a PAT hitting the API in a tight loop must not write a
    # row on every request. Mirrors ``last_active_stamp_throttle_seconds``.
    api_token_last_used_throttle_seconds: int = 300

    # ── Org data export (TBD-222) ──────────────────────────────────────
    # ``export_max_rows``: pre-flight COUNT(*) ceiling across included
    # tables. Above it the CLI refuses and points at the privacy@ channel.
    # ⚠ ``export_max_bytes``: a row count does NOT bound bytes —
    # ``transactions.description`` is free text and several columns are
    # unbounded JSON. Checked incrementally against cumulative encoded
    # output and aborted the moment it is crossed. Bytes is what kills a
    # 512 MB single-instance box, so bytes is what to count.
    export_max_rows: int = 2_000_000
    export_max_bytes: int = 1_073_741_824  # 1 GiB

    @field_validator("forwarded_allow_ips")
    @classmethod
    def _validate_forwarded_allow_ips(cls, v: str) -> str:
        _parse_forwarded_allow_ips(v)
        return v

    @field_validator("session_lifetime_days")
    @classmethod
    def _validate_session_lifetime_days(cls, v: int) -> int:
        if not (1 <= v <= 365):
            raise ValueError(
                "SESSION_LIFETIME_DAYS must be between 1 and 365 (inclusive)."
            )
        return v

    @field_validator("rate_limit_db_pool_size", "state_db_pool_size")
    @classmethod
    def _validate_side_pool_size(cls, v: int, info: ValidationInfo) -> int:
        if v < 1:
            raise ValueError(f"{info.field_name.upper()} must be at least 1.")
        return v

    @field_validator("rate_limit_db_max_overflow", "state_db_max_overflow")
    @classmethod
    def _validate_side_pool_overflow(cls, v: int, info: ValidationInfo) -> int:
        if v < 0:
            raise ValueError(f"{info.field_name.upper()} must be at least 0.")
        return v

    @field_validator("broadcast_max_attempts")
    @classmethod
    def _validate_broadcast_max_attempts(cls, v: int) -> int:
        # The drain's claim requires attempts < max (TBD-637); 0 would claim
        # nothing and stall every broadcast in "sending".
        if v < 1:
            raise ValueError("BROADCAST_MAX_ATTEMPTS must be at least 1.")
        return v

    @field_validator("jwt_secret_key")
    @classmethod
    def _validate_jwt_secret(cls, v: str) -> str:
        if v == "change-me-generate-a-real-secret":
            raise ValueError(
                "JWT_SECRET_KEY must be set to a real secret, not the placeholder. "
                "Generate one via: python -c 'import secrets; print(secrets.token_urlsafe(64))'"
            )
        if len(v) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters")
        return v

    @model_validator(mode="after")
    def _validate_mfa_recovery_hmac_key(self) -> "Settings":
        # Optional: empty (or whitespace-only) is the backward-compatible no-op
        # path — recovery codes keep hashing under the jwt-derived key. When a
        # real value is provided, validate it. Cross-field (needs
        # jwt_secret_key), so this is a model-level validator.
        key = self.mfa_recovery_hmac_key.strip()
        # Normalize the stored value so downstream truthiness ("is it set?")
        # can't be fooled by whitespace-only input.
        self.mfa_recovery_hmac_key = key
        if not key:
            return self
        if len(key) < 32:
            raise ValueError("MFA_RECOVERY_HMAC_KEY must be at least 32 characters")
        if key == self.jwt_secret_key:
            raise ValueError(
                "MFA_RECOVERY_HMAC_KEY must differ from JWT_SECRET_KEY — reusing "
                "the JWT secret re-couples recovery-code hashing to it and "
                "defeats the decoupling. Generate a distinct secret via: "
                "python -c 'import secrets; print(secrets.token_urlsafe(64))'"
            )
        return self

    @model_validator(mode="after")
    def _validate_setup_token(self) -> "Settings":
        # INF-05. Optional (empty refuses setup outside dev and test), but a set
        # value must be strong and exactly what the operator will type: a
        # stray newline from a secret file would make setup unreachable.
        token = self.setup_token
        if token:
            if token != token.strip():
                raise ValueError("SETUP_TOKEN must not start or end with whitespace")
            if len(token) < 32:
                raise ValueError("SETUP_TOKEN must be at least 32 characters")
            if len(token) > 256:
                raise ValueError("SETUP_TOKEN must be at most 256 characters")
        return self

    @model_validator(mode="after")
    def _validate_api_token_hmac_key(self) -> "Settings":
        key = self.api_token_hmac_key
        if key:
            if len(key) < 32:
                raise ValueError("API_TOKEN_HMAC_KEY must be at least 32 characters")
            if key == self.jwt_secret_key:
                raise ValueError(
                    "API_TOKEN_HMAC_KEY must differ from JWT_SECRET_KEY — reusing "
                    "the JWT secret re-couples PAT hashing to it and defeats the "
                    "decoupling. Generate a distinct secret via: "
                    "python -c 'import secrets; print(secrets.token_urlsafe(64))'"
                )
        elif self.app_env == "production":
            raise ValueError("API_TOKEN_HMAC_KEY is required in production")
        if key and self.app_env == "production" and key.startswith("dev-only"):
            # TBD-561: docker-compose.yml's shared dev default is public.
            raise ValueError("API_TOKEN_HMAC_KEY is the dev compose default; set a real secret")

        # ``api_token_hmac_key_prev`` is verify-only (rotation aid) so it has
        # no prod-required branch — only validate when present, but apply the
        # SAME two checks as the primary key so a weak or accidentally-jwt-
        # reused PREV value can't quietly widen the accepted-token surface.
        prev_key = self.api_token_hmac_key_prev
        if prev_key:
            if len(prev_key) < 32:
                raise ValueError(
                    "API_TOKEN_HMAC_KEY_PREV must be at least 32 characters"
                )
            if prev_key == self.jwt_secret_key:
                raise ValueError(
                    "API_TOKEN_HMAC_KEY_PREV must differ from JWT_SECRET_KEY — "
                    "reusing the JWT secret re-couples PAT hashing to it and "
                    "defeats the decoupling. Generate a distinct secret via: "
                    "python -c 'import secrets; print(secrets.token_urlsafe(64))'"
                )
        return self

    @model_validator(mode="after")
    def _check_app_env(self) -> "Settings":
        # INF-04: unset, APP_ENV means production (the fail-safe default); every process says so,
        # because a dev or CI run that forgot it now refuses its dev secrets. At import this
        # precedes logs.configure() and reaches stderr through logging's last resort. Any other
        # value ("prod", "Production", "staging") would skip every production check, so it refuses.
        if "app_env" not in self.model_fields_set:
            logger.warning("config.app_env_unset", extra={"default": self.app_env})
        elif self.app_env not in APP_ENVS:
            raise ValueError(f"APP_ENV must be one of: {', '.join(APP_ENVS)}")
        return self

    @model_validator(mode="after")
    def _validate_production_secrets_not_public(self) -> "Settings":
        # INF-03. One key signs every token type, so a production boot on a committed value hands
        # anyone who reads the repo every session. The message names the field, never the value.
        # Applies to mcp_main too: it builds the same Settings.
        if self.app_env != "production":
            return self
        for name in SECRET_FIELDS:
            value = (getattr(self, name) or "").strip().casefold()
            if value in _PUBLIC_SECRET_VALUES or value.startswith("dev-only"):
                raise ValueError(
                    f"{name.upper()} is a value committed to this public repository; "
                    "set a real secret"
                )
        return self

    @model_validator(mode="after")
    def _validate_production_db_password_not_public(self) -> "Settings":
        # The dev compose password is public, so a production DSN that still uses it is open to
        # anyone who can reach the database. MIGRATIONS_DATABASE_URL is read where the migrate
        # job reads it (app.migration_url). The message names the variable, never the value.
        if self.app_env != "production":
            return self
        dsns = {
            "DATABASE_URL": self.database_url,
            "MIGRATIONS_DATABASE_URL": os.getenv("MIGRATIONS_DATABASE_URL", ""),
        }
        for name, dsn in dsns.items():
            try:
                url = make_url(dsn.strip())
            except ArgumentError:
                continue  # not a URL; the connection fails on its own
            # The MySQL drivers also take the password as a query argument.
            passwords = {url.password or ""}
            for key in ("password", "passwd"):
                value = url.query.get(key, ())
                passwords.update((value,) if isinstance(value, str) else value)
            if passwords & _PUBLIC_DB_PASSWORDS:
                raise ValueError(
                    f"{name} uses a database password committed to this public repository; "
                    "set a real one"
                )
        return self

    @model_validator(mode="after")
    def _require_captcha_by_default_in_production(self) -> "Settings":
        # INF-05: unset, CAPTCHA_REQUIRED is on in production. An explicit false stays the rollback
        # lever during a provider outage, and the API logs config.production_open_default for it.
        if self.app_env == "production" and "captcha_required" not in self.model_fields_set:
            self.captcha_required = True
        return self

    @model_validator(mode="after")
    def _validate_captcha_timeouts(self) -> "Settings":
        # Enforce ``0 < per_phase <= total`` on the LIVE values, not on the
        # field defaults (TBD-328 review). Both are operator-tunable env
        # vars, and the only prior check read
        # ``Settings.model_fields[...].default`` — blind to every override,
        # which is the only way the pair can actually go wrong in prod.
        #
        # Measured before this validator existed:
        #   CAPTCHA_VERIFY_TIMEOUT_S=30 CAPTCHA_VERIFY_TOTAL_TIMEOUT_S=0
        #     -> accepted (per_phase=30.0 total=0.0)
        #   CAPTCHA_VERIFY_TOTAL_TIMEOUT_S=-5
        #     -> accepted
        # and ``asyncio.timeout(0.0)`` / ``asyncio.timeout(-5.0)`` trip
        # immediately, so ``verify_captcha`` returns REASON_TIMEOUT on
        # every call. Because the gate is fail-closed on a public,
        # pre-auth endpoint, that is 100% signup failure while the app
        # boots clean and healthy — no crashloop, no alert, nothing in
        # the logs but a captcha timeout the operator will read as a
        # Cloudflare outage. A typo, or a templating bug rendering an
        # unset var as the empty-ish "0", is enough.
        #
        # Boot-fatal is the right severity here and is safe for the
        # production migrate step: it gets no CAPTCHA_* value, and the
        # defaults below satisfy this check. Contrast the 2026-07-21 break,
        # where #558 made API_TOKEN_HMAC_KEY prod-required and the job HAD
        # no binding for it. Keep it that way: giving the migrate job a
        # CAPTCHA_* value would put it back in this validator's blast radius
        # for no gain.
        per_phase = self.captcha_verify_timeout_s
        total = self.captcha_verify_total_timeout_s
        if per_phase <= 0:
            raise ValueError(
                "CAPTCHA_VERIFY_TIMEOUT_S must be greater than 0. Required: "
                "0 < CAPTCHA_VERIFY_TIMEOUT_S <= CAPTCHA_VERIFY_TOTAL_TIMEOUT_S; "
                f"got CAPTCHA_VERIFY_TIMEOUT_S={per_phase}, "
                f"CAPTCHA_VERIFY_TOTAL_TIMEOUT_S={total}. A non-positive "
                "per-phase budget makes httpx fail every siteverify "
                "immediately, and the captcha gate is fail-closed: "
                "registration would refuse everyone."
            )
        if total < per_phase:
            raise ValueError(
                "CAPTCHA_VERIFY_TOTAL_TIMEOUT_S must be greater than or equal "
                "to CAPTCHA_VERIFY_TIMEOUT_S. Required: "
                "0 < CAPTCHA_VERIFY_TIMEOUT_S <= CAPTCHA_VERIFY_TOTAL_TIMEOUT_S; "
                f"got CAPTCHA_VERIFY_TIMEOUT_S={per_phase}, "
                f"CAPTCHA_VERIFY_TOTAL_TIMEOUT_S={total}. The aggregate is a "
                "ceiling over the whole call; setting it below one per-phase "
                "budget makes the narrower bound invisible and fails healthy "
                "signups closed."
            )
        return self

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.backend_cors_origins.split(",")]

    @property
    def forwarded_allow_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        return _parse_forwarded_allow_ips(self.forwarded_allow_ips)

    model_config = {"env_file": ".env", "extra": "ignore"}


class OpenProductionCaptcha(RuntimeError):
    """INF-05: production requires the captcha, but its settings would let any token through."""


def refuse_open_production_captcha(settings_obj: Settings) -> None:
    """INF-05: with the captcha required in production, refuse to boot on an empty or Cloudflare
    test secret, or on an unset hostname or action pin. Names the variables, never a value.

    Not a Settings validator: the migrate job and mcp load the same settings and get no CAPTCHA_*
    value. The API lifespan calls this, so every workload that serves registration refuses.
    """
    if settings_obj.app_env != "production" or not settings_obj.captcha_required:
        return
    secret = settings_obj.captcha_secret.strip()
    checks = (
        ("CAPTCHA_SECRET", not secret or secret in TURNSTILE_TEST_SECRETS),
        ("CAPTCHA_EXPECTED_HOSTNAME", not settings_obj.captcha_expected_hostname.strip()),
        ("CAPTCHA_EXPECTED_ACTION", not settings_obj.captcha_expected_action.strip()),
    )
    open_fields = [name for name, is_open in checks if is_open]
    if open_fields:
        logger.error("config.production_captcha_open", extra={"fields": open_fields})
        raise OpenProductionCaptcha(
            f"{', '.join(open_fields)} must hold real values while the captcha is required in "
            "production; CAPTCHA_REQUIRED=false is the rollback lever"
        )


def warn_open_production_defaults(settings_obj: Settings) -> list[str]:
    """INF-05: log each registration safeguard production runs without; return the reasons.

    A warning, not a refusal: ``CAPTCHA_REQUIRED=false`` is the documented rollback during a
    provider outage. A required captcha that is open refuses instead
    (``refuse_open_production_captcha``). The backend lifespan calls this once per worker.
    """
    if settings_obj.app_env != "production":
        return []
    reasons: list[str] = []
    if not settings_obj.captcha_required:
        reasons.append("captcha_not_required")
    for reason in reasons:
        logger.warning("config.production_open_default", extra={"reason": reason})
    for origin in settings_obj.cors_origins:
        if origin == "*" or origin.startswith("http://"):
            reasons.append("cors_origin_insecure")
            logger.warning(
                "config.production_open_default",
                extra={"reason": "cors_origin_insecure", "origin": origin},
            )
    return reasons


try:
    settings = Settings()
except ValidationError as error:
    # Not str(error): pydantic quotes the rejected input, secret tails included. The field name,
    # or for a model validator (no location) its message, which interpolates no value.
    raise SystemExit(
        "invalid settings: "
        + "; ".join(".".join(map(str, e["loc"])) or e["msg"] for e in error.errors())
    ) from None
