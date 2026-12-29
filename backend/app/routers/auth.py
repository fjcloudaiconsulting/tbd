import asyncio
import re
import secrets
import time
import hmac as _hmac
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import anyio
import httpx
import logging
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, Cookie, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, null, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app.database import get_db
from app.auth import attempts
from app.auth.pat import require_interactive_session
from app.auth.second_factor import (
    consume_recovery_code,
    reauth_password,
    require_second_factor,
    verify_totp_once,
)
from app.auth.stepup import STEPUP_ACTIONS, consume_stepup, issue_stepup, stepup_valid
from app.deps import get_current_user, get_current_user_optional, get_session_factory
from app.services.feature_gate import Feature, resolve_features
from app.models.account import AccountType, SYSTEM_ACCOUNT_TYPES
from app.models.category import Category, CategoryType, SYSTEM_CATEGORIES
from app.models.user import AVATAR_URL_MAX_LENGTH, Organization, Role, User
from app.models.subscription import Subscription, Plan
from app.services import subscription_service
from app.services.user_service import normalize_email
from app.schemas.auth import (
    USERNAME_MAX_LENGTH,
    USERNAME_MIN_LENGTH,
    USERNAME_PATTERN,
    ForgotPasswordRequest,
    LoginRequest,
    MfaChallengeResponse,
    MfaDisableRequest,
    MfaEmailCodeRequest,
    MfaEmailFallbackRequest,
    MfaEmailVerifyRequest,
    MfaEnableRequest,
    MfaEnableResponse,
    MfaRecoveryRequest,
    MfaRegenerateRequest,
    MfaSetupRequest,
    MfaSetupResponse,
    MfaVerifyRequest,
    RegisterRequest,
    ResendVerificationPublicRequest,
    ResetPasswordRequest,
    SignupCompleteRequest,
    SignupStartRequest,
    StepUpInitiateRequest,
    TokenResponse,
    UsernameCheckResponse,
    UserResponse,
    VerifyEmailRequest,
    VerifyResponse,
)
from app.schemas.email_address import google_sign_in_allowed
from app.config import settings as app_settings
from app import state_db
from app.security import (
    MFA_EMAIL_TOKEN_TTL_SECONDS,
    PASSWORD_RESET_TTL_SECONDS,
    SIGNUP_JTI_SCOPE,
    create_access_token,
    create_email_verification_token,
    create_mfa_challenge_token,
    create_mfa_email_token,
    create_password_reset_token,
    create_refresh_token,
    decode_refresh_jti_sid,
    decode_signup_token,
    decode_token,
    default_session_ttl_seconds,
    get_org_session_ttl_seconds,
    hash_password,
    mfa_email_code_hmac,
    reset_email_digest,
    run_bcrypt,
    session_cutoff,
    token_cutoff,
    verify_password_or_dummy,
    wait_out_cutoff,
)
from app.captcha import verify_captcha
from app.models.notification import NotificationCategory
from app.rate_limit import get_client_ip, limiter, rate_limit_key
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides
from app.services import audit_service, notification_service, signup_service
from app.services.email_service import send_mfa_email_code, send_password_reset_email, send_verification_email
from app.services.notification_templates import (
    user_mfa_disabled as _tpl_user_mfa_disabled,
    user_mfa_email_fallback_enabled as _tpl_user_mfa_email_fallback_enabled,
    user_mfa_enabled as _tpl_user_mfa_enabled,
    user_mfa_recovery_codes_regenerated as _tpl_user_mfa_recovery_codes_regenerated,
    user_password_reset as _tpl_user_password_reset,
)
from app.services.mfa_service import (
    MfaConfigError,
    encrypt_secret,
    generate_qr_base64,
    generate_recovery_codes,
    generate_totp_secret,
    get_totp_uri,
    hash_recovery_code,
)
from app import logs

GOOGLE_OAUTH_TIMEOUT = httpx.Timeout(10.0)

# Aggregate ceiling for the two-call Google exchange (token POST then
# userinfo GET). ``GOOGLE_OAUTH_TIMEOUT`` above is a *per-phase* bound —
# connect / write / read / pool each get 10s, sequentially within one
# request, and ``read`` applies per socket read — so the pair's permitted
# envelope is ~60s and up, and a drip-feeding server is unbounded. That
# is the ~30s hang users reported. 20.0s deliberately narrows the
# envelope to roughly 40x the normal end-to-end latency of the pair
# (well under 500ms in practice) while sitting below the reported hang,
# so the bound is observable when it fires.
#
# This IS a narrowing, and no value here can be shown "non-narrowing":
# per-phase also permits a connect and a write per call, so e.g. 3s
# connect + 9s read then 8s read violates no per-phase bound and still
# trips 20s. The judgement is that such an exchange is already broken
# from the user's point of view. Do not restate this constant as
# provably safe.
#
# The one relationship a test does pin is a floor, not a proof: raising
# ``GOOGLE_OAUTH_TIMEOUT`` without raising this constant would let a
# single per-phase read budget outrun the aggregate, so healthy-but-slow
# exchanges start failing as ``?sso_error=token``. Raise both together.
GOOGLE_OAUTH_TOTAL_TIMEOUT_S = 20.0

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _user_response(user: User, org: Organization, sub: Subscription | None = None, plan: Plan | None = None) -> UserResponse:
    return UserResponse(
        id=user.id,
        username=user.username,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        phone=user.phone,
        avatar_url=user.avatar_url,
        email_verified=user.email_verified,
        pending_email=user.pending_email,
        role=user.role.value,
        org_id=org.id,
        org_name=org.name,
        billing_cycle_day=org.billing_cycle_day,
        is_superadmin=user.is_superadmin,
        is_active=user.is_active,
        is_founder=user.is_founder,
        mfa_enabled=user.mfa_enabled,
        mfa_email_fallback=user.mfa_email_fallback,
        password_set=user.password_set,
        onboarded_at=user.onboarded_at.isoformat() if user.onboarded_at else None,
        allow_manual_balance_adjustment=org.allow_manual_balance_adjustment,
        subscription_status=sub.status.value if sub else None,
        subscription_plan=plan.slug if plan else None,
        trial_end=sub.trial_end.isoformat() if sub and sub.trial_end else None,
    )


def _suggest_username(first_name: str | None, last_name: str | None, email: str) -> str:
    """Generate a username suggestion from name or email."""
    parts = [p for p in [first_name, last_name] if p]
    if parts:
        slug = re.sub(r"[^a-z0-9]+", ".", " ".join(parts).lower().strip()).strip(".")
        if slug:
            return slug
    return email.split("@")[0].lower()


async def _find_available_username(db: AsyncSession, base: str) -> str:
    """Return base username if available, otherwise append a number."""
    candidate = base
    for i in range(100):
        exists = await db.scalar(
            select(User.id).where(User.username == candidate)
        )
        if not exists:
            return candidate
        candidate = f"{base}{i + 1}"
    return f"{base}{hash(base) % 10000}"


# DB-03: org names are globally unique (``uq_organizations_name_normalized``),
# so a predictable default name could be claimed ahead of its owner. A default
# name carries a random suffix, and a collision retries with a fresh one.
_DEFAULT_ORG_NAME_ATTEMPTS = 5


def _default_org_name(username: str) -> str:
    return f"{username}'s Organization {secrets.token_hex(3)}"


async def _create_org_with_defaults(
    db: AsyncSession, org_name: str | None, *, username: str
) -> Organization:
    """Create an organization and seed system account types + categories.

    ``org_name`` None means the default name for ``username`` (DB-03): each
    attempt inserts inside a savepoint, so a name already taken rolls back
    only that attempt. A name the caller chose is tried once and a taken one
    answers 409, like a rename.

    Delegates the seed to ``org_bootstrap_service.seed_org_defaults`` so
    the same logic backs both initial registration and the post-reset
    re-seed in ``org_data_service.reset_org_data``. Idempotent on the
    seed side; this caller path inserts a fresh org so no preexisting
    defaults can collide.
    """
    attempts = 1 if org_name is not None else _DEFAULT_ORG_NAME_ATTEMPTS
    for attempt in range(attempts):
        org = Organization(name=org_name if org_name is not None else _default_org_name(username))
        try:
            async with db.begin_nested():
                db.add(org)
                await db.flush()
            break
        except IntegrityError:
            if org_name is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="An organization with that name already exists",
                )
            if attempt == attempts - 1:
                raise
    from app.services.org_bootstrap_service import seed_org_defaults
    await seed_org_defaults(db, org_id=org.id)
    return org


async def _is_first_user_setup(db: AsyncSession) -> bool:
    """True when the ``users`` table is EMPTY — the ONLY bootstrap condition.

    Single source of truth for: ``/auth/status``'s ``needs_setup``,
    ``register``'s ``email_verified=``, and
    ``is_superadmin=`` at BOTH grant sites (``register`` and
    ``google_callback``).

    ⚠ It does NOT gate ``email_verified=`` on the Google path. That constructor
    hardcodes ``True`` and must keep doing so — a Google identity is verified
    by the ``verified_email`` guard at the top of the callback, not by
    first-ness. Rekeying it to this predicate would create every Google account
    after the first as unverified, and ``/login`` 403s unverified accounts
    unconditionally, so Google sign-in would become one-account-per-install.

    Before TBD-365 the two grant sites keyed on ``count(is_superadmin) == 0``
    instead. That predicate is strictly WEAKER — an empty table implies no
    superadmin, but not the reverse — so it stayed true on any install whose
    superadmins had all been deleted, and the next public self-signup (or the
    next Google sign-in, which has no captcha gate) silently received
    superadmin. Collapsing to this predicate can therefore only ever DENY a
    grant the old code made in that degraded state; no legitimate install
    loses its bootstrap.

    NEVER add ``User.is_active.is_(True)`` here. It re-arms exactly the hazard
    TBD-365 removed, the instant any user is soft-deleted, through a filter
    that reads like tidiness. Explicitly rejected in the TBD-365 DoD and
    fenced by ``tests/auth/test_superadmin_bootstrap_predicate.py``.
    """
    return await db.scalar(select(func.count()).select_from(User)) == 0


@router.get("/status")
async def auth_status(
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user_optional),
):
    """Boot-time signals the frontend reads before rendering /register
    or /setup.

    ``needs_setup`` toggles the first-run admin bootstrap path.

    ``captcha_required`` mirrors the backend's enforcement gate so the
    Turnstile widget renders only when the server will actually demand
    a token. Exposing the flag here (instead of relying on a build-time
    ``NEXT_PUBLIC_*``) makes a backend ``CAPTCHA_REQUIRED=false`` flip a
    real rollback — the next page load drops both the verify check and
    the widget render together.

    ``billing_ui_enabled`` gates the customer-facing plan / trial /
    billing surface (trial banner, settings billing page + tab,
    landing-page trial copy). Same flip-to-rollback contract as
    ``captcha_required`` — backend False hides the surface on the next
    page load, backend True restores it.

    ``feature_reports_v2`` gates the Reports v2 surface (nav item,
    ``/reports/*`` routes). Same flip-to-rollback contract as the other
    feature flags here — when False the frontend hides the nav item and
    every ``/reports`` route returns 404; when True the surface lights
    up. The backend's own ``/api/v1/reports/*`` routes are independently
    gated via the ``require_reports_v2_enabled`` router dependency, so
    flipping this flag while the backend is False is a no-op.

    ``features`` exposes the resolved on/off state for each named feature
    flag.  When the caller presents a valid bearer token the flags are
    resolved per-org (the operator chain OrgSetting → SystemSetting →
    env-floor, masked by the org's own ``orgpref.<name>`` opt-out).  Without a
    token both per-org lookups are skipped and resolution falls through to
    global SystemSetting → env-floor only.

    Batched via ``resolve_features``: five features each reading two keys is
    fifteen round trips one-at-a-time, on an endpoint hit by every cold load.
    """
    org_id: int | None = user.org_id if user else None
    needs_setup = await _is_first_user_setup(db)
    resolved = await resolve_features(
        [
            Feature.REPORTS,
            Feature.PLANS,
            Feature.CUSTOM_DASHBOARD,
            Feature.FORECAST,
            Feature.BUDGETS,
        ],
        org_id,
        db,
    )
    return {
        "needs_setup": needs_setup,
        # INF-05. Only ever true while needs_setup is, which is already public.
        "setup_token_required": needs_setup and not _setup_token_exempt(),
        "captcha_required": app_settings.captcha_required,
        "billing_ui_enabled": app_settings.billing_ui_enabled,
        "feature_reports_v2": app_settings.feature_reports_v2,
        "features": {
            "reports": resolved[Feature.REPORTS],
            "plans": resolved[Feature.PLANS],
            "custom_dashboard": resolved[Feature.CUSTOM_DASHBOARD],
            "forecast": resolved[Feature.FORECAST],
            "budgets": resolved[Feature.BUDGETS],
        },
    }


@router.get("/check-username", response_model=UsernameCheckResponse)
@limiter.limit("20/minute")
async def check_username(
    request: Request,
    username: str = Query(
        min_length=USERNAME_MIN_LENGTH,
        max_length=USERNAME_MAX_LENGTH,
        pattern=USERNAME_PATTERN,
    ),
    db: AsyncSession = Depends(get_db),
):
    """Check if a username is available and suggest alternatives."""
    exists = await db.scalar(
        select(User.id).where(User.username == username)
    )
    if not exists:
        return UsernameCheckResponse(available=True)
    suggestion = await _find_available_username(db, username)
    return UsernameCheckResponse(available=False, suggestion=suggestion)


def _setup_token_exempt() -> bool:
    """INF-05: only development and test skip the bootstrap token. An allowlist,
    so an unset, misspelled or new APP_ENV (``staging``) still needs it."""
    return app_settings.app_env in ("development", "test")


BOOTSTRAP_LOCK_NAME = "tbd_bootstrap"
BOOTSTRAP_LOCK_TIMEOUT_S = 10


@asynccontextmanager
async def _bootstrap_lock(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Run cold setup and its commit on the MySQL connection holding the named lock."""
    bind = db.bind
    if bind is None or bind.dialect.name != "mysql":
        yield db
        return

    # End the preliminary read so the locked transaction gets a fresh snapshot.
    await db.rollback()
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with engine.connect() as conn:
        try:
            got = await conn.scalar(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": BOOTSTRAP_LOCK_NAME, "timeout": BOOTSTRAP_LOCK_TIMEOUT_S},
            )
        except BaseException:
            await conn.invalidate()
            raise
        if got != 1:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Setup is busy, please try again",
            )
        try:
            # GET_LOCK survives rollback. Give the bound session its own transaction.
            await conn.rollback()
            async with AsyncSession(bind=conn, expire_on_commit=False) as locked_db:
                yield locked_db
        finally:
            # Dispose an uncertain lock without replacing the registration outcome.
            with anyio.CancelScope(shield=True):
                try:
                    released = await conn.scalar(
                        text("SELECT RELEASE_LOCK(:name)"), {"name": BOOTSTRAP_LOCK_NAME}
                    )
                except Exception:
                    released = None
                if released != 1:
                    _LOGGER.warning("auth.bootstrap_lock_release_failed")
                    try:
                        await conn.invalidate()
                    except Exception:
                        _LOGGER.warning("auth.bootstrap_lock_invalidate_failed")


def _setup_complete() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "setup_complete",
            "message": "This install is already set up. Sign up from the sign-up page.",
        },
    )


def _setup_token_ok(supplied: str | None) -> bool:
    """INF-05: the first user must present ``SETUP_TOKEN`` outside development
    and test. An unset token refuses setup, so an install never boots with an
    open bootstrap.
    """
    if _setup_token_exempt():
        return True
    expected = app_settings.setup_token
    if not expected:
        _LOGGER.warning("auth.setup_token_unset")
        return False
    return _hmac.compare_digest((supplied or "").encode(), expected.encode())


@router.post("/register", response_model=UserResponse, status_code=201)
@limiter.limit("5/hour")
async def register(
    request: Request,
    body: RegisterRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """First-user setup only (TBD-654). Everyone else signs up through
    ``/signup/start`` and ``/signup/complete``.

    Once any user exists every request gets the same 403 ``setup_complete``,
    before anything reads the body's email or username, so this route says
    nothing about any account. On an empty install there is no account to
    attack, so it skips the captcha (the operator has no widget yet), and
    outside development and test it demands ``SETUP_TOKEN`` instead (INF-05).
    The check and the user's commit run under ``_bootstrap_lock``, so two
    concurrent setups make one superadmin and one ``setup_complete``.
    """
    if not await _is_first_user_setup(db):
        raise _setup_complete()

    async with _bootstrap_lock(db) as db:
        is_first_user_setup = await _is_first_user_setup(db)
        if not is_first_user_setup:
            raise _setup_complete()
        if not _setup_token_ok(body.setup_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "setup_token_invalid",
                    "message": "The setup token is missing or wrong. Use the SETUP_TOKEN set on the server.",
                },
            )

        email_norm = normalize_email(body.email)
        org = await _create_org_with_defaults(db, body.org_name or None, username=body.username)

        user = User(
            org_id=org.id,
            username=body.username,
            email=email_norm,
            first_name=body.first_name,
            last_name=body.last_name,
            password_hash=await run_bcrypt(hash_password, body.password),
            role=Role.OWNER,
            is_superadmin=is_first_user_setup,
            is_founder=True,
            # TBD-344: the bootstrap account is verified at creation. The column is
            # `server_default="0"` with no Python default, so omitting it here made
            # EVERY user unverified, and `/login` below 403s an unverified user
            # unconditionally. That broke both documented register-then-login
            # callers — the first-user `/setup` bootstrap (README, CONTRIBUTING) and
            # `seed.py` — on 100% of fresh installs. The operator of a brand-new
            # install has no mailbox wired up yet and no second account to let them
            # back in, so the one account that cannot be locked out is this one.
            #
            # ⚠ ONE predicate, `_is_first_user_setup` (user_count == 0), drives
            # this AND `is_superadmin` above AND the captcha bypass. Until TBD-365
            # the superadmin grant keyed on `count(is_superadmin) == 0` instead,
            # so on any deployment whose superadmins had been deleted the next
            # public self-signup from the open internet received superadmin, a
            # verified email, and an immediately usable session. Only an EMPTY
            # `users` table earns the bypass, because only then is there provably
            # no one else to attack.
            #
            # The fix is at the mint, not at the check: `/login`'s gate is
            # untouched, and no environment or role exempts anyone from it.
            email_verified=is_first_user_setup,
        )
        db.add(user)
        try:
            await db.flush()
            await subscription_service.create_trial(db, org.id)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Registration conflict, please try again",
            ) from exc
        await db.refresh(user)
        await db.refresh(org)

    # Send verification email in background — don't block registration
    token = create_email_verification_token(user.id, user.email)
    background_tasks.add_task(send_verification_email, user.email, token)

    # TBD-291: registration SUCCESS was unaudited from the day this endpoint
    # shipped, while its two neighbours were not — `auth.register.captcha_failed`
    # above records every refusal, and `user.login.success` records every login.
    # That asymmetry makes the refusal RATE uncomputable from `audit_events`: you
    # can count rejections exactly and successes not at all, so the denominator
    # has to be reconstructed from the `users` table by a separate query.
    #
    # It is not academic. TBD-291 read 33 `captcha_failed` rows as a seven-week
    # registration outage and recommended halting ad spend. They were a Tor-based
    # bot campaign being refused correctly, and the single genuine blocked user in
    # the set was the row dismissed as noise. A success counter would not have
    # settled that on its own — only `actor_email` and `ip_address` did — but the
    # missing denominator is what let a wrong reading survive two prod queries.
    #
    # Emitted after the commit and the trial-subscription write, so the row exists
    # only when the account really does.
    #
    # NOT a copy of `user.login.success`'s shape: every other auth audit event in
    # this module passes `target_org_name=None`, and this one populates it. That is
    # deliberate — the org name is a sortable column and it survives the org being
    # deleted, both of which matter for a row whose job is to be counted months
    # later. It does make `auth.register.success` the only auth event carrying one.
    #
    # TBD-365: `detail` records ONE DECISION against TWO INDEPENDENTLY-READ
    # OUTCOMES. That asymmetry is the whole point and must survive edits:
    #   * `is_first_user`             <- `is_first_user_setup`, the PREDICATE.
    #   * `granted_superadmin`        <- `user.is_superadmin`, READ OFF THE ROW.
    #   * `email_verified_on_create`  <- `user.email_verified`, READ OFF THE ROW.
    #
    # INVARIANT: all three are equal on every correct row. Restating the local
    # in the two outcome slots would make that a comparison of a variable with
    # itself, which detects nothing. Bound to the row, a rekey of EITHER
    # constructor keyword breaks the equality and the row reports it:
    #
    #   WHERE event_type = 'auth.register.success' AND NOT (
    #     JSON_EXTRACT(detail,'$.is_first_user')
    #         = JSON_EXTRACT(detail,'$.granted_superadmin')
    #     AND JSON_EXTRACT(detail,'$.granted_superadmin')
    #         = JSON_EXTRACT(detail,'$.email_verified_on_create'))
    #
    # ⚠ Written as two ANDed comparisons on purpose. SQL does NOT chain
    # comparisons the way Python does: `a = b = c` parses as `(a = b) = c`,
    # which compares an integer against a JSON value and matches EVERY row —
    # a runbook query that reports the whole table as corrupt.
    #
    # Pre-TBD-365 rows may legitimately disagree (the two predicates were
    # different questions then); post-TBD-365 rows cannot. The equality IS the
    # era marker, so no separate era literal is needed.
    #
    # ⚠ Reading the row here is safe ONLY because `database.py:89` sets
    # `expire_on_commit=False` and `db.refresh(user)` ran above. Flip that and
    # these two attribute reads raise MissingGreenlet after the commit.
    #
    # ⚠ The AST fence in `tests/auth/test_superadmin_bootstrap_predicate.py`
    # pins the (file, function) writer set; it CANNOT see a second grant
    # condition added INSIDE this function. This row can. The two layers must
    # fail independently — do not rebind these to the local.
    #
    # `captcha_required` records which era the row belongs to. With the gate off
    # there are no refusals to count, so the denominator changes meaning between
    # environments with nothing on the row saying so; carrying the effective
    # setting keeps the two eras separable in one query.
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.register.success",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=org.id,
        target_org_name=org.name,
        # See the `auth.register.captcha_failed` call above: contextvars, not the
        # raw header, or an oversized inbound `X-Request-Id` silently drops the row
        # and the client suppresses itself from the denominator.
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={
            "method": "password",
            "is_first_user": is_first_user_setup,
            "granted_superadmin": user.is_superadmin,
            # TBD-344 recorded which predicate minted the verification bypass;
            # TBD-365 rebound it to the STORED value. It is an outcome, not a
            # restatement — see the invariant above.
            "email_verified_on_create": user.email_verified,
            "captcha_required": app_settings.captcha_required,
        },
    )

    return _user_response(user, org)


# ── Email-first sign-up (TBD-654) ───────────────────────────────────────────


def _setup_required() -> HTTPException:
    # The first user comes only from /setup, which uses /register.
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": "setup_required", "message": "Finish setting up this install first."},
    )


@router.post("/signup/start", status_code=202)
@limiter.limit("5/hour")
async def signup_start(
    request: Request,
    body: SignupStartRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Step 1: mail a signup link, or the right notice, to the address.

    The answer is the same 202 for every address that passes the captcha, and
    nothing is stored. Which email goes out depends on the account state
    (``signup_service.plan_start``); it is queued, never awaited here, so the
    response time does not show the state either.
    """
    if await _is_first_user_setup(db):
        raise _setup_required()
    email_norm = normalize_email(body.email)
    captcha_result = await verify_captcha(body.captcha_token, get_client_ip(request))
    if not captcha_result.ok:
        # Same event as register's, so the TBD-291 funnel stays whole. See the
        # register call for why request_id comes from the log context.
        await audit_service.record_audit_event(
            session_factory,
            event_type="auth.register.captcha_failed",
            actor_user_id=None,
            actor_email=email_norm,
            target_org_id=None,
            target_org_name=None,
            request_id=logs.CONTEXT.get({}).get("request_id"),
            ip_address=get_client_ip(request),
            outcome="failure",
            detail={
                "reason": captcha_result.reason,
                "provider_error_codes": list(captcha_result.provider_error_codes),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "captcha_failed",
                "message": "Could not verify you are human. Please try again.",
            },
        )

    try:
        path, send = await signup_service.plan_start(db, email_norm)
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if send is not None:
        background_tasks.add_task(send)

    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.signup.started",
        actor_user_id=None,
        actor_email=email_norm,
        target_org_id=None,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={"path": path},
    )
    return {"detail": "Check your email to continue signing up."}


def _invalid_signup_token() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "code": "invalid_signup_token",
            "message": "This link has expired or was already used.",
        },
    )


def _org_name_taken() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "org_name_taken", "message": "An organization with that name already exists."},
    )


def _signup_retry() -> HTTPException:
    # A collision that is gone by the time it is classified; the link is not spent.
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Registration conflict, please try again",
    )


async def _signup_conflict(db: AsyncSession, email: str, username: str) -> HTTPException | None:
    """The 409 a sign-up for ``email`` and ``username`` meets, if any.

    The caller holds the inbox, so ``account_exists`` reveals nothing new.
    The username compares case-insensitively, as MySQL's collation does at
    the INSERT, so SQLite and MySQL answer the same 409.
    """
    if await db.scalar(select(User.id).where(User.email == email)):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "account_exists", "message": "This email already has an account. Sign in instead."},
        )
    if await db.scalar(select(User.id).where(func.lower(User.username) == username.lower())):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "username_taken",
                "message": "That username is taken.",
                "suggestion": await _find_available_username(db, username),
            },
        )
    return None


@router.post("/signup/complete", response_model=TokenResponse)
@limiter.limit("10/minute")
async def signup_complete(
    request: Request,
    body: SignupCompleteRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Step 2: create the account the signup link proved the inbox for, and
    sign the person in.

    The rows flush BEFORE the link's ``jti`` is claimed, so a name conflict,
    even one lost in a race, answers 409 and leaves the link usable, and two
    concurrent completes make one account and one clean 4xx. ``claim_token``
    commits on its own engine: a failure after it burns the link, and the
    person starts again.
    """
    if await _is_first_user_setup(db):
        raise _setup_required()
    claims = decode_signup_token(body.token)
    if claims is None:
        raise _invalid_signup_token()
    conflict = await _signup_conflict(db, claims.email, body.username)
    if conflict is not None:
        raise conflict

    try:
        org = await _create_org_with_defaults(db, body.org_name or None, username=body.username)
    except (HTTPException, IntegrityError) as exc:
        # HTTPException: a chosen name is taken. IntegrityError: every default
        # name attempt collided. A parallel complete with the same link (a
        # double click) also lands here, so account_exists is checked first,
        # after a rollback so the re-read sees what that request committed.
        await db.rollback()
        fallback = _org_name_taken() if isinstance(exc, HTTPException) else _signup_retry()
        raise (await _signup_conflict(db, claims.email, body.username) or fallback) from exc
    user = User(
        org_id=org.id,
        username=body.username,
        email=claims.email,
        first_name=body.first_name,
        last_name=body.last_name,
        password_hash=await run_bcrypt(hash_password, body.password),
        role=Role.OWNER,
        # Never a grant site: setup is over (checked above), and the first
        # user comes only from /setup. Fenced in test_superadmin_bootstrap_predicate.
        is_superadmin=False,
        is_founder=True,
        # The signup token proved the inbox before this row existed.
        email_verified=True,
        password_set=True,
    )
    db.add(user)
    try:
        await db.flush()
        await subscription_service.create_trial(db, org.id)
    except IntegrityError:
        await db.rollback()
        raise await _signup_conflict(db, claims.email, body.username) or _signup_retry()

    remaining = max(claims.exp - int(time.time()), 0)
    try:
        first_use = await state_db.claim_token(SIGNUP_JTI_SCOPE, claims.jti, remaining + 60)
    except SQLAlchemyError as exc:
        await db.rollback()
        raise _attempt_store_unavailable() from exc
    if not first_use:
        await db.rollback()
        raise _invalid_signup_token()
    await db.commit()
    await db.refresh(user)
    await db.refresh(org)
    tokens = await _issue_tokens(user, response, db)

    # Register's event, so the TBD-291 funnel and the TBD-365 query count
    # these sign-ups too. The outcomes are read off the row (see register).
    # Here is_first_user is always False while the row is verified: the
    # TBD-365 equality holds for method="password" rows only.
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.register.success",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=org.id,
        target_org_name=org.name,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={
            "method": "email_link",
            "is_first_user": False,
            "granted_superadmin": user.is_superadmin,
            "email_verified_on_create": user.email_verified,
            "captcha_required": app_settings.captcha_required,
        },
    )
    return tokens


def _attempt_store_unavailable() -> HTTPException:
    # The attempt counters live in the same database as the sessions; a
    # failure to count is never a pass (BE-02).
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
    )


async def _revoke_sessions(user_id: int) -> None:
    """Delete every refresh-session family of ``user_id`` after a committed
    credential change (BE-04). The whole-second cutoff written with the change
    already refuses every earlier token, so a store failure here is logged,
    not raised: the change itself must not turn into a 5xx."""
    try:
        await state_db.session_revoke_user(user_id)
    except SQLAlchemyError:
        _LOGGER.warning("auth.sessions.revoke_user_failed", exc_info=True)


async def _revoke_other_sessions(request: Request, user_id: int) -> None:
    """Delete every session family of ``user_id`` except the one(s) the
    caller's own refresh cookie names (BE-04: MFA enable / disable end the
    user's other sessions and keep this one). Runs BEFORE the change commits
    and fails closed: here nothing else would end those sessions."""
    keep: set[str] = set()
    for raw in _extract_refresh_cookies(request):
        payload = decode_token(raw)
        if (
            payload is not None
            and payload.get("type") == "refresh"
            and payload.get("sub") == str(user_id)
            and isinstance(payload.get("sid"), str)
        ):
            keep.add(payload["sid"])
    try:
        await state_db.session_revoke_user(user_id, frozenset(keep))
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc


async def _require_session_store() -> None:
    """Probe the session store before any credential check, so every
    branch answers the same 503 while it is unreachable (INFRA-121,
    INFRA-132). A database that refuses writes is caught one step
    earlier: the login rate limit's MySQL upsert fails closed first."""
    try:
        await state_db.session_store_probe()
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc


@router.post("/login", response_model=TokenResponse | MfaChallengeResponse)
@limiter.limit("10/minute")
async def login(
    request: Request,
    body: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    await _require_session_store()
    # Per-account failure budgets beside the per-IP limit (BE-02). The only
    # one that answers 429 is the login AS TYPED, checked before the lookup:
    # it fills the same way for a real login and an unknown one.
    try:
        retry_after = await attempts.login_retry_after(body.login)
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=attempts.TOO_MANY_LOGIN_ATTEMPTS_DETAIL,
            headers={"Retry-After": str(retry_after)},
        )
    # Accept username or email
    result = await db.execute(
        select(User).where(
            or_(User.username == body.login, User.email == body.login)
        )
    )
    user = result.scalar_one_or_none()
    user_id = user.id if user is not None else None
    # The account's own budget, keyed on the user id, so no other spelling
    # of the login, rename or email change reopens it. While it is full the
    # real password is NOT checked: the dummy bcrypt runs and the answer is
    # the same 401 an unknown login gets. Answering 429 here would say that
    # this login exists and which spellings belong to one account.
    try:
        account_full = await attempts.password_retry_after(user_id, body.login) is not None
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    stored_hash = user.password_hash if user is not None and not account_full else None

    if not await run_bcrypt(verify_password_or_dummy, body.password, stored_hash):
        try:
            filled = await attempts.record_password_failure(body.login, user_id)
        except SQLAlchemyError as exc:
            raise _attempt_store_unavailable() from exc
        if filled and user is not None:
            await attempts.audit_window_filled(
                session_factory,
                request=request,
                event_type="auth.login.locked",
                user_id=user.id,
                user_email=user.email,
                user_org_id=user.org_id,
                failures=attempts.LOGIN_FAILURES_PER_ACCOUNT,
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )
    try:
        await attempts.clear_password_failures(user.id, body.login)
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated",
        )

    if not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "email_not_verified",
                "message": "Please verify your email to sign in.",
            },
        )

    # A sign-in in the second after a credential change waits for it, so
    # the tokens minted below are not refused by that change's cutoff (BE-04).
    await wait_out_cutoff(user)

    # If MFA is enabled, return a challenge token instead of access tokens.
    # The login.success audit fires AFTER MFA completes (in /mfa/*), not
    # here, so the analytics count reflects "user actually signed in" not
    # "user passed first factor".
    if user.mfa_enabled:
        mfa_token = create_mfa_challenge_token(user.id)
        return MfaChallengeResponse(mfa_token=mfa_token)

    access_token = create_access_token(user.id, user.org_id, user.role.value)
    # PR 2: write the session family row BEFORE
    # set_cookie. Fails closed (503) on unreachable session store so we never
    # emit a cookie that has no corresponding session row.
    #
    # 2026-05-18 session-stability refactor: resolve the per-org TTL
    # once and use it for the JWT exp, the cookie Max-Age, AND the
    # session expiry so the org-level "Maximum session
    # duration" setting actually controls the session.
    ttl_seconds = await get_org_session_ttl_seconds(db, user.org_id)
    refresh_token, _jti, _sid = await _issue_refresh_session(
        user.id, ttl_seconds=ttl_seconds
    )

    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=ttl_seconds,
        path="/",
    )
    _clear_legacy_refresh_cookie(response)

    await _record_login_success(
        session_factory, user=user, request=request, method="password"
    )

    return TokenResponse(access_token=access_token)


# 2026-05-19: structured logging for every terminal refresh rejection.
# Ops needs to know WHICH of the seven 401 paths fired without seeing
# raw tokens — the screenshot from 2026-05-19T07:10 produced 401s with
# no distinguishing signal in the uvicorn access log.
#
# ``reason`` is a stable enum string; ``jti_h`` / ``sid_h`` are 8-char
# SHA-256 prefixes (sufficient for correlation, useless for replay).
# Never log raw jti/sid/cookie values — telemetry retention varies and
# raw refresh-token claims are a session-takeover vector.
_LOGGER = logging.getLogger(__name__)


def _hash_for_log(value: str | None) -> str | None:
    """8-char SHA-256 prefix of a refresh-token claim, safe to log.

    Returns None for None input. 8 hex chars (32 bits) is enough for
    ops to correlate the same jti across log lines on a single tab
    over a few minutes; not enough to reverse to the original jti
    even with the source code in hand.
    """
    if not value:
        return None
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def _log_refresh_rejected(
    reason: str,
    *,
    jti: str | None = None,
    sid: str | None = None,
    extra: dict | None = None,
) -> None:
    """One log event per terminal refresh-cookie rejection with a
    stable ``reason`` enum. Ops correlates by ``request_id`` (already
    bound by ``RequestContextMiddleware``) + ``jti_h``/``sid_h`` to
    distinguish the eleven 401 paths.

    Gated by ``settings.auth_debug_logging`` (env ``AUTH_DEBUG_LOGGING``,
    default ``false``). Production stays quiet under normal operation;
    operators flip the flag on during incident triage to capture the
    reason field, flip it off again once diagnosis is in hand. The
    underlying terminal 401 still fires either way — only the
    diagnostic event is gated."""
    if not app_settings.auth_debug_logging:
        return
    detail = {
        "reason": reason,
        "jti_h": _hash_for_log(jti),
        "sid_h": _hash_for_log(sid),
    }
    if extra:
        detail.update(extra)
    _LOGGER.info("auth.refresh.rejected", extra={**logs.safe_extra(detail)})


def _log_google_callback_phase(
    phase: str,
    *,
    duration_ms: float,
    extra: dict | None = None,
) -> None:
    """One log breadcrumb per Google-callback phase, with the
    per-phase duration in milliseconds.

    The 2026-05-19 incident hung somewhere between the userinfo fetch and
    the redirect, but none of those steps emitted a log line, so ops could
    not tell which ``await`` was stuck (uvicorn's access log only fires at
    response time). These breadcrumbs make the phase sequence visible: the
    last phase logged before silence is the await that hung.

    ``request_id`` is already bound on the log context by
    ``RequestContextMiddleware``, so every breadcrumb carries it for
    per-sign-in correlation without threading it through here.

    Gated by ``settings.auth_debug_logging`` (env ``AUTH_DEBUG_LOGGING``,
    default false) — production stays quiet under normal operation;
    operators flip the flag on during incident triage to capture the phase
    durations, then off again. PII guard: phase names and durations only —
    never a raw Google token and never a raw email (the new-user email
    already rides the audit_events row, matching that privacy posture).
    """
    if not app_settings.auth_debug_logging:
        return
    detail: dict = {"phase": phase, "duration_ms": round(duration_ms, 1)}
    if extra:
        detail.update(extra)
    _LOGGER.info("auth.google.callback.phase", extra={**logs.safe_extra(detail)})


SESSION_EXPIRED_DETAIL = "Session expired — please sign in again"

# Standard 503 response detail returned from any issue / rotation site
# when the session store is unreachable. The auth-session story fails CLOSED: we
# refuse to issue a refresh JWT that has no corresponding session row,
# because such a JWT would 401 forever on /refresh. See
# specs/2026-05-17-backend-session-model.md §7.1.
SESSION_REDIS_UNAVAILABLE_DETAIL = "Authentication temporarily unavailable"


async def _issue_refresh_session(
    user_id: int,
    *,
    ttl_seconds: int | None = None,
    session_created_at: datetime | None = None,
    sid: str | None = None,
) -> tuple[str, str, str]:
    """Mint a refresh JWT AND atomically persist its session family row +
    family-set entry. Returns ``(token, jti, sid)``.

    ``ttl_seconds`` controls the JWT ``exp``, the cookie ``Max-Age`` the
    caller writes alongside, AND the session expiry — all three
    in lockstep. Callers with org context should resolve it via
    ``await get_org_session_ttl_seconds(db, user.org_id)`` so the
    per-org "Maximum session duration" setting actually controls the
    session. When ``None`` the system default applies.

    Fails CLOSED on unreachable / broken session store by raising
    ``HTTPException(503)`` — callers MUST let that propagate so no
    ``Set-Cookie`` is emitted for a session that has no session row.

    Used by every fresh-session issue path: login password branch,
    ``_issue_tokens`` (MFA branches), Google callback, and
    ``org_members.accept_invitation``. The ``/refresh`` rotation site
    uses :func:`_rotate_refresh_session` instead.
    """
    if ttl_seconds is None:
        ttl_seconds = default_session_ttl_seconds()
    token, jti, session_id = create_refresh_token(
        user_id,
        ttl_seconds=ttl_seconds,
        session_created_at=session_created_at,
        sid=sid,
    )
    try:
        await state_db.session_issue(
            jti, session_id, user_id, ttl_seconds
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc
    return token, jti, session_id


async def _rotate_refresh_session(
    user_id: int,
    old_jti: str,
    sid: str,
    *,
    ttl_seconds: int | None = None,
    session_created_at: datetime | None = None,
) -> tuple[str, str, str, str]:
    """Mint a successor refresh JWT (same ``sid``, fresh ``jti``) and run
    the atomic Lua rotation script (spec §4.2 step 5).

    Returns ``(token, new_jti, sid, lua_result)`` where ``lua_result``
    is one of ``"ok"``, ``"session_revoked"``, ``"already_rotated"``,
    or ``"jti_collision"``. The router dispatches on the value per
    §5.1 step 6:

    * ``"ok"`` — issue cookie. No audit row: a routine rotation happens on
      every refresh of every session (BE-10).
    * ``"session_revoked"`` — concurrent logout deleted the family
      set; router returns 401, no audit (terminal — frontend redirects).
    * ``"already_rotated"`` — concurrent ``/refresh`` won the race;
      router re-probes the grace key, emits a catch-up Set-Cookie for
      the winner's successor jti via
      ``_issue_catchup_refresh_cookie`` (2026-05-19 fix), and emits
      ``auth.session.grace_accept {via_already_rotated: true}``.
    * ``"jti_collision"`` — 128-bit RNG collision (cosmic). The router
      regenerates ``jti`` and retries once.

    On the ``ok`` path the new primary key is in the session store and the old
    primary has been replaced by a 30s grace key written inside the
    Lua transaction. On any non-``ok`` return the JWT is still freshly
    minted but no store writes happened — the router must NOT emit
    its Set-Cookie because no session row exists for the new jti.

    Fails CLOSED on unreachable session store by raising ``HTTPException(503)``.

    ``ttl_seconds`` aligns the new JWT ``exp``, the new cookie
    ``Max-Age``, and the new session expiry. When ``None`` the
    system default applies; callers that know the org should resolve
    via ``get_org_session_ttl_seconds`` and pass it explicitly so the
    per-org session-length setting takes effect at the rotation site.
    """
    if ttl_seconds is None:
        ttl_seconds = default_session_ttl_seconds()
    token, new_jti, session_id = create_refresh_token(
        user_id,
        ttl_seconds=ttl_seconds,
        session_created_at=session_created_at,
        sid=sid,
    )
    try:
        result = await state_db.session_rotate(
            old_jti,
            new_jti,
            session_id,
            user_id,
            ttl_seconds,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc
    return token, new_jti, session_id, result

# Emitted when the request carries refresh cookies for two or more
# distinct user accounts (e.g. a legacy account-A cookie shadowing a
# current account-B cookie after an account switch). Auto-selecting
# either would silently authenticate the wrong identity, so the only
# safe response is to force a clean re-login.
AMBIGUOUS_SESSION_DETAIL = "Ambiguous session — please sign in again"


class RefreshBothMissError(Exception):
    """Raised by ``_validate_single_refresh_token`` for the SPECIFIC
    both-miss case ONLY: the refresh JWT decoded, the user is
    live, ``jti`` + ``sid`` are present and passed the cutoff check, but
    BOTH the primary key ``auth:session:{jti}`` AND the grace key
    ``auth:session:grace:{jti}`` are absent.

    This is deliberately NOT an ``HTTPException`` so it is impossible to
    confuse with the four OTHER terminal 401s that share the
    ``"Session has been invalidated"`` detail string
    (``iat_before_cutoff``, ``missing_jti_or_sid``, ``row_binding_mismatch``,
    ``family_member_missing``). Only this both-miss shape is a candidate
    for reuse detection; a forged-JWT / cutoff / binding / missing-claim
    401 must NEVER reach the reuse Lua.

    Carries the token's ``jti`` + ``sid`` plus a SNAPSHOT of the resolved
    user id / email / org id (plain scalars, captured before any await or
    rollback per the audit-on-failure pattern) so ``/refresh`` can run the
    fail-safe family-revoke and write the audit row without re-loading the
    user.
    """

    def __init__(
        self,
        *,
        jti: str,
        sid: str,
        user_id: int,
        user_email: str,
        user_org_id: int | None,
    ) -> None:
        super().__init__("refresh both-miss (primary + grace absent)")
        self.jti = jti
        self.sid = sid
        self.user_id = user_id
        self.user_email = user_email
        self.user_org_id = user_org_id

# Legacy refresh-cookie path used before PR #211 (commit 70ddd26,
# 2026-05-11) widened the cookie path to ``/``. Cookies set at this
# narrower path cannot be cleared by ``delete_cookie(path="/")`` because
# cookie removal requires an exact path match. Users carrying a pre-PR
# cookie therefore retain it alongside any post-PR ``Path=/`` cookie,
# and the browser sends BOTH on every request to ``/api/v1/auth/refresh``
# (the legacy path is more specific, so RFC 6265 orders it first).
# Whichever value Starlette's cookie parser picks may not be the one
# the user expects, producing spurious 401s. Every response that issues
# or clears the canonical ``Path=/`` cookie also emits a
# ``Path=/api/v1/auth/refresh`` delete so the legacy cookie is actively
# retired. Remove this cleanup once all pre-PR #211 cookies have aged
# out naturally — the legacy cookie's max_age was 7 days when it was
# written, so any browser that has hit /auth/refresh since 2026-05-18
# no longer carries one.
LEGACY_REFRESH_COOKIE_PATH = "/api/v1/auth/refresh"


def _clear_legacy_refresh_cookie(response: Response) -> None:
    """Emit a Set-Cookie that retires any pre-PR #211 ``refresh_token``
    cookie at the old ``Path=/api/v1/auth/refresh``. Safe to call
    alongside ``set_cookie(..., path="/")``: the two operate on
    distinct path-scoped cookie jars in the browser.
    """
    response.delete_cookie("refresh_token", path=LEGACY_REFRESH_COOKIE_PATH)


async def _issue_catchup_refresh_cookie(
    response: Response,
    *,
    user: User,
    successor_jti: str | None,
    sid: str,
    session_start: datetime | None,
    ttl_seconds: int,
) -> str:
    """Emit a Set-Cookie pointing at an EXISTING successor primary key.

    Used by the two ``/refresh`` grace branches that previously returned
    an access token without touching the refresh cookie — leaving the
    browser holding a jti that had been rotated past, and locking it
    out 30s later when the grace key expired. See architect note on PR
    #314 follow-up (2026-05-19).

    Contract:
      * ``successor_jti`` is read from ``grace_row["successor_jti"]``,
        the new primary jti written by the rotation winner inside the
        Lua transaction. Never derive it from a freshly-minted local
        ``new_jti`` — that would be the loser's perspective, not the
        winner's, and the stored head for it does not exist.
      * Verifies the successor primary key is alive in the session store AND binds
        back to the same ``(user_id, sid)`` as the request. Mismatch
        or miss fails closed: logs ``catchup_successor_unavailable``
        and raises ``401`` — same terminal-401 shape the frontend
        classifier already handles. We never emit a Set-Cookie for a
        jti whose session row is gone, because that would just re-create
        the bug class one rotation later.
      * Mints a fresh JWT for the successor jti using
        ``create_refresh_token(..., jti=successor_jti)``. No store
        write — the row already exists from the winning rotation.
      * Preserves the original ``sid`` and ``session_created_at`` so
        the absolute-lifetime check still measures from the original
        login, not from the catch-up moment.

    Returns the encoded JWT string (for tests / future logging hooks).
    """
    if not successor_jti or not isinstance(successor_jti, str):
        _log_refresh_rejected(
            "catchup_successor_unavailable",
            jti=None,
            sid=sid,
            extra={"sub": user.id, "reason_detail": "missing_or_invalid_successor"},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        )

    try:
        successor_row = await state_db.session_validate(successor_jti)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc

    if (
        successor_row is None
        or successor_row.get("user_id") != user.id
        or successor_row.get("sid") != sid
    ):
        _log_refresh_rejected(
            "catchup_successor_unavailable",
            jti=successor_jti,
            sid=sid,
            extra={
                "sub": user.id,
                "successor_row_missing": successor_row is None,
                "successor_user_mismatch": (
                    successor_row is not None
                    and successor_row.get("user_id") != user.id
                ),
                "successor_sid_mismatch": (
                    successor_row is not None
                    and successor_row.get("sid") != sid
                ),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        )

    # PR #308 made the family set the authoritative revocation contract:
    # a jti must be a member of ``auth:session:by_sid:{sid}`` to be
    # treated as a live session. The primary row + binding match above
    # are necessary but not sufficient — corrupted/partial session store state
    # could leave the row in place after the family was revoked, and
    # the next primary-path /refresh would reject the catch-up cookie
    # as ``family_member_missing``. Verify membership here so the
    # browser never receives a cookie the very next request would 401.
    try:
        is_family_member = await state_db.session_family_member(
            sid, successor_jti
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc
    if not is_family_member:
        _log_refresh_rejected(
            "catchup_successor_unavailable",
            jti=successor_jti,
            sid=sid,
            extra={
                "sub": user.id,
                "successor_family_member_missing": True,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        )

    token, _jti, _sid = create_refresh_token(
        user.id,
        ttl_seconds=ttl_seconds,
        session_created_at=session_start,
        sid=sid,
        jti=successor_jti,
    )

    response.set_cookie(
        key="refresh_token",
        value=token,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=ttl_seconds,
        path="/",
    )
    _clear_legacy_refresh_cookie(response)
    return token


def _extract_refresh_cookies(request: Request) -> list[str]:
    """Return ALL ``refresh_token`` cookie values from the request's
    Cookie header, in arrival order.

    Starlette's cookie parser collapses duplicate names to a single value
    (last one wins per dict semantics). After the PR #211 cookie-path
    migration a single browser may carry both a legacy
    ``Path=/api/v1/auth/refresh`` cookie and a current ``Path=/`` cookie,
    sent together as two ``refresh_token=`` entries in the Cookie header.
    Walking the raw header lets ``_validate_refresh_cookie`` try every
    value and accept the first that validates, rather than gambling on
    whichever single value the parser picks.
    """
    cookie_header = request.headers.get("cookie") or ""
    values: list[str] = []
    if not cookie_header:
        return values
    # Cookie names cannot contain ``=`` per RFC 6265; ``partition`` is
    # therefore unambiguous. Cookie values may contain ``=`` (JWT base64
    # padding) — that is why we partition rather than split.
    for part in cookie_header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == "refresh_token":
            values.append(value)
    return values


async def _validate_single_refresh_token(
    refresh_token: str,
    db: AsyncSession,
) -> tuple[User, dict, datetime | None, str, int, dict]:
    """Validate ONE refresh-token JWT value. Returns
    ``(user, payload, session_start, redis_state, ttl_seconds, session_row)``
    or raises ``HTTPException(401)``.

    ``redis_state`` is ``"primary"`` when the active session key
    ``auth:session:{jti}`` is present, or ``"grace"`` when only the
    rotation grace key ``auth:session:grace:{jti}`` is present AND the
    session family ``auth:session:by_sid:{sid}`` still exists. PR 3
    introduces this state so ``/refresh`` and ``/verify`` can absorb
    cross-tab rotation races without forcing a logout — see
    ``specs/2026-05-17-backend-session-model.md`` §5.1 step 4 / §5.2.

    ``session_row`` is the resolved stored payload — the primary row's
    ``{user_id, sid}`` on the primary branch, OR the grace row's
    ``{user_id, sid, successor_jti}`` on the grace branch. ``/refresh``
    uses ``successor_jti`` to issue a catch-up Set-Cookie that points
    the browser at the live successor primary key — the 2026-05-19
    fix for the stale-cookie / locked-out-after-grace-expiry bug.

    The validation chain:
      1. JWT decode + ``type == "refresh"``
      2. user exists + ``is_active``
      3. ``iat < token_cutoff(user)`` rejects tokens issued before the
         user's last logout / password change / password reset
      4. absolute session lifetime (per-org ``session_lifetime_days``
         setting or system default) — raises with detail
         ``SESSION_EXPIRED_DETAIL`` so callers can recognize and act
         (e.g. ``/refresh`` clears the cookie; ``/verify`` does not)

    Note: this helper never writes a cookie. Cookie management is the
    caller's responsibility so the no-Set-Cookie invariant on ``/verify``
    is absolute.
    """
    payload = decode_token(refresh_token)
    if payload is None or payload.get("type") != "refresh":
        _log_refresh_rejected("invalid_token_decode")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    user_id = int(payload["sub"])
    jti = payload.get("jti")
    sid = payload.get("sid")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        _log_refresh_rejected(
            "user_not_found_or_inactive",
            jti=jti,
            sid=sid,
            extra={"sub": user_id},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )

    # Reject tokens issued before the user's session cutoff
    # (logout / password change / password reset)
    iat = payload.get("iat")
    if iat is not None:
        token_issued_at = datetime.fromtimestamp(iat, tz=timezone.utc)
        if token_issued_at < token_cutoff(user):
            _log_refresh_rejected(
                "iat_before_cutoff",
                jti=jti,
                sid=sid,
                extra={
                    "sub": user_id,
                    "iat": iat,
                    "cutoff": int(token_cutoff(user).timestamp()),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been invalidated",
            )

    # PR 2 (specs/2026-05-17-backend-session-model.md §5.1 step 3 +
    # step 4): both ``jti`` and ``sid`` are mandatory on every refresh
    # JWT issued after PR 2 ships. Legacy tokens (no jti / no sid) are
    # rejected with the same 401 string the cutoff check uses so the
    # frontend's terminal-vs-transient classifier needs no change. The
    # planned reauth break is operator-decision Q7 (spec §11): pre-launch,
    # before any external user held a session, one forced reauth wave beat
    # carrying a backcompat shim for the old non-jti validation path.
    if not jti or not sid:
        _log_refresh_rejected(
            "missing_jti_or_sid",
            jti=jti,
            sid=sid,
            extra={"sub": user_id},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        )

    # Head-jti probe. Miss => fall back to grace key (spec §5.1
    # step 4 + §5.2). If both miss => 401. session store unreachable => 503; we
    # never silently accept the JWT, because that would defeat the
    # per-session story. See spec §7.1.
    redis_state: str = "primary"
    try:
        session_row = await state_db.session_validate(jti)
        if session_row is None:
            # PR 3: grace fallback. The primary key has been rotated out
            # but the grace key (30s TTL) may still be alive — that's
            # the cross-tab race the rotation grace window exists to
            # absorb. The grace row carries the same ``user_id`` and
            # ``sid`` so the resolver can still bind back to JWT claims.
            # Defence-in-depth: ALSO verify the family set still exists
            # (concurrent logout deletes it before the grace TTL).
            grace_row = await state_db.session_grace(jti)
            if grace_row is not None:
                if await state_db.session_family_exists(sid):
                    session_row = grace_row
                    redis_state = "grace"
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from exc
    if session_row is None:
        # Both-miss: primary AND grace absent after the jti/sid presence
        # + cutoff checks passed. This is the ONLY 401 shape that is a
        # candidate for reuse detection, so surface it DISTINCTLY (not as
        # the generic ``HTTPException``) — ``/refresh`` runs the fail-safe
        # revoke Lua on it, ``/verify`` converts it back to a plain 401.
        # Snapshot the user scalars now, before any further await, so the
        # downstream audit write survives even if the request session is
        # later rolled back (audit-on-failure pattern).
        _log_refresh_rejected(
            "redis_primary_and_grace_missing",
            jti=jti,
            sid=sid,
            extra={"sub": user.id},
        )
        raise RefreshBothMissError(
            jti=jti,
            sid=sid,
            user_id=user.id,
            user_email=user.email,
            user_org_id=user.org_id,
        )

    # Architect P2 finding on PR #306: existence of the session row is a
    # necessary but not sufficient success condition. The row stores
    # ``{user_id, sid}`` precisely so the resolver can verify the JWT
    # claims still bind to it; if any of the following diverge, the
    # session must be rejected as corrupt:
    #
    #   * the JWT's ``sub`` (user_id) does not match the row's
    #     ``user_id`` — could be: a forged JWT signed with a stolen
    #     key, an admin merged two users, or (in theory) the
    #     impossible-but-defended-against ``jti`` collision the PR 3
    #     Lua ``NX`` guard exists to catch;
    #   * the JWT's ``sid`` (session family) does not match the row's
    #     ``sid`` — could be: a leaked refresh cookie reused after the
    #     family was reissued under a different ``sid``, or key-level
    #     corruption from a future migration / replica lag.
    #
    # In either case we want the same terminal 401 the missing-key
    # path produces; the frontend's classifier needs no new code path.
    row_user_id = session_row.get("user_id")
    row_sid = session_row.get("sid")
    if row_user_id != user.id or row_sid != sid:
        _log_refresh_rejected(
            "row_binding_mismatch",
            jti=jti,
            sid=sid,
            extra={
                "sub": user.id,
                "row_user_id": row_user_id,
                "row_sid_h": _hash_for_log(row_sid) if isinstance(row_sid, str) else None,
                "redis_state": redis_state,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        )

    # Architect P1 finding on PR #308: family-set membership is the
    # authoritative revocation contract, not primary-key existence.
    # The Lua rotation script enforces ``SISMEMBER by_sid {jti}`` on
    # ``/refresh`` (spec §4.2 step 5 check 1), but ``/verify`` does
    # NOT run the Lua, so without this check a verify call could
    # accept a primary key whose family set has already been deleted
    # by Round A of a concurrent logout.
    #
    # The window is small but real:
    #   * Logout Round A deletes ``auth:session:by_sid:{sid}``.
    #   * Logout Round B deletes the primary + grace keys for every
    #     jti, but is a separate MULTI/EXEC; a connection drop
    #     between the two rounds leaves primary keys orphaned.
    #   * Any ``/verify`` arriving in that window with the
    #     pre-logout cookie used to silently succeed.
    #
    # Apply only on the primary path; the grace path (above) already
    # gates on ``session_family_exists``. The membership check is
    # stronger than family-exists because it also catches the
    # impossible-but-NX-defended ``jti`` collision where two sessions
    # share a ``sid`` but only one ``jti`` is in the family set.
    if redis_state == "primary":
        try:
            in_family = await state_db.session_family_member(sid, jti)
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
            ) from exc
        if not in_family:
            _log_refresh_rejected(
                "family_member_missing",
                jti=jti,
                sid=sid,
                extra={"sub": user.id},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been invalidated",
            )

    # Resolve the per-org session TTL once — used BOTH for the absolute-
    # lifetime check below AND propagated to the caller so /refresh
    # rotation can write the new cookie / JWT / family expiry in lockstep.
    # Single helper call avoids drift between the validation ceiling
    # and the issue-site ceiling.
    ttl_seconds = await get_org_session_ttl_seconds(db, user.org_id)

    # Enforce absolute session lifetime against the resolved TTL.
    session_created_at = payload.get("session_created_at")
    session_start: datetime | None = None
    if session_created_at:
        session_start = datetime.fromtimestamp(session_created_at, tz=timezone.utc)
        if datetime.now(timezone.utc) - session_start > timedelta(seconds=ttl_seconds):
            _log_refresh_rejected(
                "absolute_lifetime_expired",
                jti=jti,
                sid=sid,
                extra={
                    "sub": user.id,
                    "ttl_seconds": ttl_seconds,
                    "age_seconds": int(
                        (datetime.now(timezone.utc) - session_start).total_seconds()
                    ),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=SESSION_EXPIRED_DETAIL,
            )

    return user, payload, session_start, redis_state, ttl_seconds, session_row


async def _validate_refresh_cookie(
    refresh_tokens: list[str],
    db: AsyncSession,
) -> tuple[User, dict, datetime | None, str, int, dict]:
    """Validate the provided refresh-token cookie values and pick one.

    Rules:
      - No tokens at all → ``401 "No refresh token"``.
      - All tokens fail validation → re-raise the last failure so single-
        cookie error semantics are preserved when only one cookie was
        actually presented.
      - At least one token validates AND every successful token resolves
        to the SAME ``user.id`` → pick the newest token (highest ``iat``)
        for that user and return it.
      - Successful tokens map to MORE THAN ONE distinct ``user.id`` →
        raise ``401 AMBIGUOUS_SESSION_DETAIL``. Auto-selecting either
        would silently authenticate the wrong identity (an attacker who
        could plant a second valid refresh cookie could otherwise switch
        the active account on the next refresh). The route caller is
        responsible for clearing both canonical and legacy cookies on
        this path; ``/verify`` lets the exception propagate without
        touching cookies (no-Set-Cookie invariant).

    Walking every ``refresh_token`` value found in the Cookie header is
    necessary because Starlette's parser collapses duplicate names to a
    single value (last wins) — after the PR #211 path migration a
    browser may carry both a legacy ``Path=/api/v1/auth/refresh`` cookie
    and a current ``Path=/`` cookie, and the legacy one may be the one
    the parser surfaces.
    """
    if not refresh_tokens:
        # 2026-05-19: log the no-cookie case explicitly. The overnight
        # logout symptom (the 2026-05-19T07:10 incident) had the
        # browser stop sending the refresh cookie at some point; this
        # reason code is what lets ops distinguish "cookie missing"
        # from "cookie present but invalid".
        _log_refresh_rejected("no_refresh_token")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No refresh token",
        )

    successes: list[tuple[User, dict, datetime | None, str, int, dict]] = []
    last_exc: HTTPException | None = None
    transient_exc: HTTPException | None = None
    both_miss_exc: RefreshBothMissError | None = None
    for token in refresh_tokens:
        try:
            successes.append(await _validate_single_refresh_token(token, db))
        except RefreshBothMissError as exc:
            # Both-miss (primary + grace gone past leeway). Remember the
            # FIRST one, but do NOT act on it here: a LATER cookie in the
            # list may still validate, in which case this stale value must
            # be ignored (no reuse fired for a stale cookie when a valid
            # one coexists). The reuse decision happens ONCE, in
            # ``_refresh_impl`` / ``/verify``, only if NO cookie validates.
            if both_miss_exc is None:
                both_miss_exc = exc
        except HTTPException as exc:
            last_exc = exc
            # 2026-05-19: remember the FIRST 5xx (transport / session store
            # unavailable) we saw across the cookie list. When a
            # legacy + current cookie pair is present, a session store
            # transport failure on the valid cookie followed by an
            # invalid-token rejection on the stale one would otherwise
            # let the 401 win as the final ``last_exc`` — terminal
            # logout instead of recoverable retry. Prefer the 5xx.
            if exc.status_code >= 500 and transient_exc is None:
                transient_exc = exc

    if not successes:
        # Preference when NOTHING validated:
        #   1. a 5xx (transient / session store unavailable) — recoverable, the
        #      frontend retries on a fresh connection; misclassifying it
        #      as a 401 would force a real logout for an infra blip.
        #   2. a both-miss — re-raise so ``/refresh`` can run fail-safe
        #      reuse detection (``/verify`` converts it to a plain 401).
        #   3. any other terminal 401.
        if transient_exc is not None:
            raise transient_exc
        if both_miss_exc is not None:
            raise both_miss_exc
        assert last_exc is not None  # loop ran at least once
        raise last_exc

    distinct_user_ids = {tup[0].id for tup in successes}
    if len(distinct_user_ids) > 1:
        _log_refresh_rejected(
            "ambiguous_session_multiple_users",
            extra={"distinct_user_count": len(distinct_user_ids)},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=AMBIGUOUS_SESSION_DETAIL,
        )

    # Single user, possibly multiple valid tokens. Prefer the newest by
    # ``iat`` so a stale legacy cookie never out-votes the current one
    # for the same user.
    successes.sort(key=lambda tup: tup[1].get("iat", 0), reverse=True)
    return successes[0]


def _refresh_rate_limit_key(request: Request) -> str:
    """Bucket for ``POST /refresh`` (BE-10): the session family (``sid``) of
    the refresh cookie, which every rotation keeps, so one session gets 30 a
    minute wherever it calls from and sessions behind one address
    do not share a budget. Of several cookies, the newest by ``iat`` (the one
    ``_validate_refresh_cookie`` prefers). A request with no cookie that
    verifies as a refresh token carrying a ``sid`` (none, garbage, forged,
    expired, another token type) is bucketed per IP instead. The stored key
    is hashed (``rate_limit_db``)."""
    best: tuple[int, str] | None = None
    for token in _extract_refresh_cookies(request):
        payload = decode_token(token)
        if payload is None or payload.get("type") != "refresh":
            continue
        sid = payload.get("sid")
        if not isinstance(sid, str) or not sid:
            continue
        iat = payload.get("iat")
        iat = iat if isinstance(iat, int) else 0
        if best is None or iat > best[0]:
            best = (iat, sid)
    if best is None:
        return rate_limit_key(request)
    return f"refresh-session:{best[1]}"


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit("30/minute", key_func=_refresh_rate_limit_key)
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Rotate the refresh cookie + issue a fresh access token.

    Shares the full validation chain with ``/verify`` via
    ``_validate_refresh_cookie``. On session-lifetime expiry this endpoint
    additionally clears the stale cookie before returning 401; ``/verify``
    deliberately does not (it must never emit Set-Cookie).

    PR 3 dispatch (spec §5.1 step 6):

    - If the validation chain says ``redis_state == "grace"`` we're on
      the grace branch already (primary key gone, grace key alive,
      family set alive). Issue an access token AND emit a catch-up
      Set-Cookie pointing at ``grace_row["successor_jti"]`` (the
      2026-05-19 fix) so the browser converges on the live primary
      and isn't locked out 30s later when the grace key expires. No
      store writes on this path — the winning rotation already wrote
      the successor row. Emit ``auth.session.grace_accept``.
    - Otherwise run the Lua rotation script and dispatch on its return:
      ``ok`` issues a new cookie via the normal rotation flow;
      ``session_revoked`` returns 401; ``already_rotated`` re-probes
      grace + family set then emits a catch-up Set-Cookie for the
      winner's successor jti (same catch-up helper); ``jti_collision``
      regenerates and retries once, with a 503 on the second collision.

    NOTE: FastAPI does NOT merge cookies set on the injected ``response``
    parameter into the JSONResponse it builds from a raised HTTPException
    (the same gotcha the SSO callback works around by writing cookies
    onto a directly-returned RedirectResponse). For the session-expiry
    path we therefore return a JSONResponse directly so the
    delete-cookie header actually reaches the browser.

    A route-local ``asyncio.wait_for`` bounds the entire handler at
    ``settings.refresh_handler_timeout_s`` (default 25 s). If anything
    in the call chain (state-engine pool checkout, MySQL pool checkout,
    pre_ping on a stale socket, etc.) hangs longer than that, the
    handler returns 503 with ``SESSION_REDIS_UNAVAILABLE_DETAIL`` and
    emits ``auth.refresh.handler_timeout`` so operators can correlate.
    Without this bound, a wedged dependency blocks the request
    silently until the frontend's reactive-recovery abort fires at
    45 s with no matching backend access log — the smoking-gun
    signature operators previously had no observability into.
    """
    try:
        return await asyncio.wait_for(
            _refresh_impl(request, response, db, session_factory),
            timeout=app_settings.refresh_handler_timeout_s,
        )
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "auth.refresh.handler_timeout",
            extra={"timeout_s": app_settings.refresh_handler_timeout_s},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        )


async def _refresh_impl(
    request: Request,
    response: Response,
    db: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
):
    """Body of ``/auth/refresh``, extracted so the route handler can
    apply a route-local ``asyncio.wait_for(...)`` ceiling. The full
    spec lives on the public ``refresh()`` handler above; do not
    duplicate it here."""
    refresh_tokens = _extract_refresh_cookies(request)
    try:
        user, payload, session_start, redis_state, ttl_seconds, session_row = await _validate_refresh_cookie(
            refresh_tokens, db
        )
    except RefreshBothMissError as exc:
        # Fail-safe reuse detection. Runs the atomic classify+revoke Lua
        # ONCE, for the resolved both-miss token. Always ends in a
        # terminal 401 (or 503 if the session store is unreachable); on confirmed
        # reuse it also revokes the whole family and audits.
        return await _handle_refresh_reuse(request, session_factory, exc)
    except HTTPException as exc:
        # Two terminal paths clear BOTH the canonical and the legacy
        # cookie so the browser stops sending them: absolute session
        # expiry (a normal end-of-session signal) and ambiguous session
        # (request carried valid refresh cookies for >1 distinct user;
        # the only safe response is to force a clean re-login). Other
        # 401s leave the cookie in place — they may be transient
        # (e.g. invalid-but-recoverable) or carry their own meaning.
        if exc.detail in (SESSION_EXPIRED_DETAIL, AMBIGUOUS_SESSION_DETAIL):
            from fastapi.responses import JSONResponse

            cleared = JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
            )
            cleared.delete_cookie("refresh_token", path="/")
            _clear_legacy_refresh_cookie(cleared)
            return cleared
        raise

    # PR 2 rotation: preserve the predecessor's ``sid`` so the family
    # link survives across the rotation chain (per-session logout in
    # PR 4 walks ``auth:session:by_sid:{sid}``). The validation chain
    # has already verified that ``jti`` and ``sid`` are present.
    old_jti = payload["jti"]
    sid = payload["sid"]

    access_token = create_access_token(user.id, user.org_id, user.role.value)

    # ── Grace-path early return (spec §5.1 step 4) ──────────────────────
    # The validator already confirmed the grace key + family set are both
    # alive AND the JWT's sid matches the grace row's sid (the user_id /
    # sid mismatch check on the row catches forged JWTs). Issue a
    # catch-up Set-Cookie pointing at the live successor primary so the
    # browser stops sending the stale jti (the 2026-05-19 fix for
    # post-grace lockout — see ``_issue_catchup_refresh_cookie``).
    if redis_state == "grace":
        await _issue_catchup_refresh_cookie(
            response,
            user=user,
            successor_jti=session_row.get("successor_jti"),
            sid=sid,
            session_start=session_start,
            ttl_seconds=ttl_seconds,
        )
        await _record_session_grace_accept(
            session_factory,
            user=user,
            request=request,
            old_jti=old_jti,
            sid=sid,
            via_already_rotated=False,
        )
        return TokenResponse(access_token=access_token)

    # ── Normal rotation path: Lua script is the authority ───────────────
    new_refresh_token, _new_jti, _sid, lua_result = await _rotate_refresh_session(
        user.id,
        old_jti,
        sid,
        ttl_seconds=ttl_seconds,
        session_created_at=session_start,
    )

    if lua_result == state_db.SESSION_ROTATE_JTI_COLLISION:
        # 128-bit collision — regenerate jti once and retry. If the second
        # attempt also collides, the RNG is broken: 503 + log flag.
        new_refresh_token, _new_jti, _sid, lua_result = await _rotate_refresh_session(
            user.id,
            old_jti,
            sid,
            ttl_seconds=ttl_seconds,
            session_created_at=session_start,
        )
        if lua_result == state_db.SESSION_ROTATE_JTI_COLLISION:
            await _record_session_rotated_failed(
                session_factory,
                user=user,
                request=request,
                old_jti=old_jti,
                sid=sid,
                reason="double_jti_collision",
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
            )

    if lua_result == state_db.SESSION_ROTATE_REVOKED:
        # Concurrent /logout deleted the family set. Terminal 401 — the
        # frontend's classifier already handles this string.
        _log_refresh_rejected(
            "lua_session_revoked",
            jti=old_jti,
            sid=sid,
            extra={"sub": user.id},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        )

    if lua_result == state_db.SESSION_ROTATE_ALREADY_ROTATED:
        # Concurrent /refresh won the race. The winner just wrote the
        # grace key inside their Lua transaction — re-probe it, confirm
        # the family set still exists, AND emit a catch-up Set-Cookie
        # pointing at the winner's ``successor_jti`` so the browser
        # converges on the live primary (2026-05-19 fix — without this,
        # the loser walks away holding a jti whose session row has been
        # rotated past, and locks out 30s later).
        try:
            grace_row = await state_db.session_grace(old_jti)
            family_alive = await state_db.session_family_exists(sid)
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
            ) from exc
        if (
            grace_row is None
            or not family_alive
            or grace_row.get("sid") != sid
            or grace_row.get("user_id") != user.id
        ):
            # Lua said "already_rotated" so the winner SHOULD have left
            # a grace key behind, but by the time we re-probe it's
            # gone (TTL expired, concurrent logout, etc.). Log which
            # part failed so ops can tell normal-grace-expiry apart
            # from "family revoked between rotation and re-probe".
            _log_refresh_rejected(
                "already_rotated_grace_revalidation_failed",
                jti=old_jti,
                sid=sid,
                extra={
                    "sub": user.id,
                    "grace_row_missing": grace_row is None,
                    "family_alive": family_alive,
                    "grace_sid_mismatch": (
                        grace_row is not None
                        and grace_row.get("sid") != sid
                    ),
                    "grace_user_mismatch": (
                        grace_row is not None
                        and grace_row.get("user_id") != user.id
                    ),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been invalidated",
            )
        # 2026-05-19 fix: emit a catch-up Set-Cookie pointing at the
        # winner's successor primary so the browser stops sending the
        # losing jti. ``grace_row["successor_jti"]`` is the new jti the
        # winning Lua transaction wrote — NOT the loser's local
        # ``new_jti`` (which has no session row).
        await _issue_catchup_refresh_cookie(
            response,
            user=user,
            successor_jti=grace_row.get("successor_jti"),
            sid=sid,
            session_start=session_start,
            ttl_seconds=ttl_seconds,
        )
        await _record_session_grace_accept(
            session_factory,
            user=user,
            request=request,
            old_jti=old_jti,
            sid=sid,
            via_already_rotated=True,
        )
        return TokenResponse(access_token=access_token)

    # lua_result == "ok"
    response.set_cookie(
        key="refresh_token",
        value=new_refresh_token,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=ttl_seconds,
        path="/",
    )
    _clear_legacy_refresh_cookie(response)
    # No audit row for a routine rotation (BE-10): one per refresh of every
    # live session buried the events that matter. Grace acceptances, reuse
    # detection and rotation failures above are still audited.
    return TokenResponse(access_token=access_token)


@router.post("/verify", response_model=VerifyResponse)
@limiter.limit("120/minute")
async def verify(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Server-side session verification for RSC consumers.

    Validates the refresh cookie without rotating it. Returns the same
    ``UserResponse`` shape as ``/auth/me`` plus a fresh access token.

    Invariants (load-bearing for RSC callers):
    - never emits ``Set-Cookie`` — even on session-lifetime expiry, the
      stale cookie is left in place (it will expire by its own ``max_age``)
    - no audit log on success

    Shares the full validation chain with ``/auth/refresh`` via
    ``_validate_refresh_cookie`` so the security contract cannot drift
    between the two endpoints. Walks every ``refresh_token`` value in the
    Cookie header (PR #211 cookie-shadow guard).
    """
    refresh_tokens = _extract_refresh_cookies(request)
    # /verify never emits Set-Cookie — even when ``redis_state == "grace"``.
    # We deliberately discard ``session_row``: catching up the cookie here
    # would violate the no-Set-Cookie invariant RSC callers rely on. The
    # /refresh endpoint is the only place that advances the browser's
    # cookie state. See the 2026-05-19 catch-up fix.
    try:
        user, _payload, _session_start, _redis_state, _ttl_seconds, _session_row = await _validate_refresh_cookie(
            refresh_tokens, db
        )
    except RefreshBothMissError as exc:
        # /verify is READ-ONLY: it never rotates, never revokes, and MUST
        # NEVER run the reuse-detection Lua (that could revoke a family
        # from a plain verification call). Convert the both-miss straight
        # to the same terminal 401 /verify has always returned. The reuse
        # fail-safe is exclusively a /refresh concern.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been invalidated",
        ) from exc

    await db.refresh(user, ["organization"])
    await subscription_service.check_trial_expiry(db, user.org_id)
    pair = await subscription_service.get_subscription_with_plan(db, user.org_id)
    sub, plan = pair if pair else (None, None)
    user_resp = _user_response(user, user.organization, sub, plan)

    access_token = create_access_token(user.id, user.org_id, user.role.value)

    return VerifyResponse(
        user=user_resp,
        access_token=access_token,
        token_type="bearer",
    )


@router.get("/me", response_model=UserResponse)
async def me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await db.refresh(current_user, ["organization"])
    # Reconcile trial expiry so user context stays in sync with /subscriptions
    await subscription_service.check_trial_expiry(db, current_user.org_id)
    pair = await subscription_service.get_subscription_with_plan(db, current_user.org_id)
    sub, plan = pair if pair else (None, None)
    return _user_response(current_user, current_user.organization, sub, plan)


@router.post("/logout")
@limiter.limit("120/minute")
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Per-session logout — revoke by ``sid`` family (spec §5.3).

    PR 4 of the backend-session-model series. Closes the 2026-05-16
    false-logout incident class: today's handler writes
    ``sessions_invalidated_at = now`` which is global (kills every
    session for the user on every device). The new handler revokes
    ONLY the session family identified by the refresh cookie's ``sid``,
    leaving other devices / browser profiles authenticated.

    Steps (mirror spec §5.3 verbatim):

    1. Read every refresh cookie via ``_extract_refresh_cookies``.
       Decode each value just enough to extract its ``sid`` (and ``jti``
       for diagnostics) — no validation chain, this endpoint accepts
       anonymous logout as a successful cookie clear (200 + both
       delete-cookie headers), but since TBD-353 it does NOT write an
       audit row for one.
    2. Collect the distinct ``sid`` values (typical case: one).
    3. For each ``sid`` run the atomic family-revoke from
       :func:`state_db.session_revoke_family`. Round A's
       ``DEL auth:session:by_sid:{sid}`` is what closes the
       architect's PR #301 follow-up race — a concurrent ``/refresh``
       Lua script will see ``SISMEMBER`` return 0 and refuse to write
       a successor.
    4. Clear the refresh cookie at both ``Path=/`` and the legacy path.
    5. Emit ``auth.session.terminated`` audit with detail
       ``{sid_count, jti_count}``, outcome=success — but ONLY when the
       call identified a session family or an actor. A fully anonymous
       logout still clears the cookie and still returns 200; it writes a
       log line instead of a row (TBD-353, amending spec §5.3
       step 5, which said outcome=success even when 0).

    Critically does NOT touch ``sessions_invalidated_at`` — that field
    is the global-invalidation cutoff and stays reserved for the five
    sites enumerated in spec §6 (password reset / change, email
    change, invitation accept / role swap, admin deactivate). The
    grep-style regression test in
    ``tests/auth/test_sessions_invalidated_at_allowlist.py`` pins that
    invariant.

    Session-store-unavailable behaviour (spec §7.1): if the family revoke
    raises (``SQLAlchemyError``), still clear the
    cookie and return 200 — the user-visible effect (cookie out of
    the browser) is the goal, the orphan ``jti`` rows age out on
    their own TTL. The audit detail flags ``redis_partial_revoke``
    so ops can disambiguate the degraded path from the happy path.
    """
    # ── 1. Collect every refresh cookie + decode for sid/jti ────────────
    # Walk the raw Cookie header so duplicate ``refresh_token`` entries
    # (Path=/ + the legacy Path=/api/v1/auth/refresh after PR #211) are
    # both inspected. Each value is decoded ONLY to read its claims; the
    # full validation chain is skipped on logout, so a POST-CUTOFF token
    # still identifies a session family that should be cleaned up.
    #
    # ⚠ An EXPIRED one does not, and that is deliberate (TBD-353 — this
    # comment used to claim otherwise). ``decode_refresh_jti_sid`` calls
    # ``jwt.decode`` with default options, so ``exp`` IS verified and an
    # expired cookie raises straight into the ``except`` below. Nothing
    # is lost: the JWT ``exp``, the cookie ``Max-Age``, the family expiry, the primary
    # key TTL and the family-set TTL are all the same ``ttl_seconds``
    # written together, so an expired jti has no live session row to
    # revoke, and any family still alive is named by an unexpired head
    # cookie that decodes fine. Do NOT "fix" this with
    # ``options={"verify_exp": False}``: it would revoke nothing in any
    # reachable state while turning a dead credential into a working
    # force-logout against a live family.
    refresh_tokens = _extract_refresh_cookies(request)
    sids: list[str] = []
    jtis_seen: list[str] = []
    seen_sids: set[str] = set()
    for raw in refresh_tokens:
        try:
            jti, sid = decode_refresh_jti_sid(raw)
        except Exception as exc:  # noqa: BLE001 — corrupt/expired JWT is fine
            # Stays deliberately broad: an unexpected exception type must
            # not 500 a logout, which has to succeed. Logged rather than
            # silently swallowed so the expired-cookie case the comment
            # above describes is observable instead of invisible.
            _LOGGER.debug(
                "auth.logout.refresh_cookie_undecodable",
                extra={
                    "error_type": type(exc).__name__,
                },
            )
            continue
        jtis_seen.append(jti)
        if sid not in seen_sids:
            seen_sids.add(sid)
            sids.append(sid)

    # Best-effort identification of the calling user for the audit row.
    # The Authorization header is the most reliable signal because the
    # access token carries ``sub``; falling back to the refresh JWT's
    # ``sub`` is acceptable when the bearer is missing (the user clicked
    # log-out from a tab whose access token expired). Decoding errors
    # are swallowed — anonymous logout is still a clean cookie clear.
    actor_user_id: int | None = None
    actor_email: str = ""
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token:
        try:
            payload = decode_token(token)
            # Only an access token names the actor: any validly signed JWT
            # (an OAuth state, mfa or reset token) carries a ``sub`` too.
            sub = (
                payload.get("sub")
                if payload and payload.get("type") == "access"
                else None
            )
            if sub is not None:
                actor_user_id = int(sub)
        except Exception:
            actor_user_id = None
    if actor_user_id is None:
        for raw in refresh_tokens:
            try:
                payload = decode_token(raw)
            except Exception:
                continue
            if payload is None or payload.get("type") != "refresh":
                continue
            sub = payload.get("sub")
            if sub is not None:
                try:
                    actor_user_id = int(sub)
                except (TypeError, ValueError):
                    continue
                break
    if actor_user_id is not None:
        try:
            row = await db.execute(select(User).where(User.id == actor_user_id))
            user = row.scalar_one_or_none()
            if user is not None:
                actor_email = user.email
        except Exception:
            actor_email = ""

    # ── 2 + 3. Atomic family revoke per distinct sid ────────────────────
    jti_count = 0
    redis_partial_revoke = False
    for sid in sids:
        try:
            revoked = await state_db.session_revoke_family(sid)
            jti_count += len(revoked)
        except SQLAlchemyError:
            # Fail-open for logout per spec §7.1: clearing the cookie is
            # the user-visible effect, orphan keys age out on their own
            # TTL. Flag in the audit detail so ops can spot the
            # degraded path.
            redis_partial_revoke = True

    # ── 4. Clear the cookie at Path=/ AND the legacy path ──────────────
    response.delete_cookie("refresh_token", path="/")
    _clear_legacy_refresh_cookie(response)

    # ── 5. Audit, but only when the call identified something ──────────
    request_id = logs.CONTEXT.get({}).get("request_id")
    detail: dict[str, Any] = {
        "sid_count": len(sids),
        "jti_count": jti_count,
    }
    if redis_partial_revoke:
        detail["redis_partial_revoke"] = True
    # ⚠ TBD-353. The row is written only when the call identified
    # SOMETHING — a session family, or an actor. A row carrying
    # ``actor_user_id=None, sid_count=0, jti_count=0`` names no subject,
    # and writing one on every anonymous POST was the unbounded-insert
    # primitive this ticket exists to remove. The rate limit above
    # throttles it per address; it cannot remove it: the limiter key
    # (``rate_limit_key``) collapses IPv6 only to its /64, and a routed
    # IPv6 /48 is still 65536 buckets.
    #
    # ⚠ It is NOT true that the dropped row "records nothing an operator
    # can act on" -- an earlier draft said that and it was too strong.
    # The row was the FORCED-LOGOUT trace: a cross-site
    # ``<form method=POST>`` here sends no refresh cookie (SameSite=Lax)
    # but the browser still honours both delete-cookie headers, so the
    # victim IS logged out, anonymously, with ``sid_count=0``. What makes
    # dropping it adequate is that THE SIGNAL MOVES to the log line
    # below: same ``ip_address``, same ``request_id``, same rate, same
    # request. A retention downgrade, not a lost observation.
    #
    # ⚠ ``jtis_seen`` is deliberately NOT a third term.
    # ``decode_refresh_jti_sid`` raises unless BOTH claims are present,
    # so the jti append and the sid append happen in the same iteration:
    # ``jtis_seen`` non-empty implies ``sids`` non-empty. A third term
    # would be dead, and a dead term in a security guard asserts a case
    # exists.
    #
    # The cookie clear above is unconditional and stays that way — the
    # user-visible contract (200 + both delete-cookie headers) is
    # unchanged. Only the row goes.
    if sids or actor_user_id is not None:
        await audit_service.record_audit_event(
            session_factory,
            event_type="auth.session.terminated",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=None,
            target_org_name=None,
            request_id=request_id,
            ip_address=get_client_ip(request),
            outcome="success",
            detail=detail,
        )
    else:
        _LOGGER.info(
            "auth.session.terminated.anonymous",
            extra={
                "request_id": request_id,
            },
        )

    body: dict[str, Any] = {"detail": "Logged out"}
    if redis_partial_revoke:
        body["redis_partial_revoke"] = True
    return body


# ── Password Reset ───────────────────────────────────────────────────────────


@router.post("/forgot-password")
@limiter.limit("5/minute")
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Send a password reset email. Always returns 200 to prevent email enumeration."""
    result = await db.execute(select(User).where(User.email == normalize_email(body.email)))
    user = result.scalar_one_or_none()

    if user and user.is_active:
        token = create_password_reset_token(user.id, user.email)
        background_tasks.add_task(send_password_reset_email, user.email, token)

    return {"detail": "If that email exists, a reset link has been sent"}


# used_tokens scope of a password-reset token's jti (TBD-654).
PASSWORD_RESET_SCOPE = "password_reset"


@router.post("/reset-password")
@limiter.limit("10/minute")
async def reset_password(
    request: Request,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Reset password using a valid reset token."""
    payload = decode_token(body.token)
    if payload is None or payload.get("type") != "password_reset":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token",
        )

    user_id = int(payload["sub"])
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token",
        )

    # Reject tokens issued before the last password change
    if user.password_changed_at:
        token_iat = datetime.fromtimestamp(payload.get("iat", 0), tz=timezone.utc).replace(tzinfo=None)
        if token_iat < user.password_changed_at:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired reset token",
            )

    # TBD-654. The token is bound to the address it was mailed to, so a link
    # sent before an email change no longer works after it, and it resets the
    # password once: its jti is claimed here, after every check and before
    # any write. A token without both claims predates them and is refused.
    # The address travels as a keyed digest, compared in constant time.
    token_digest = payload.get("email_digest")
    reset_jti = payload.get("jti")
    if (
        not isinstance(reset_jti, str)
        or not reset_jti
        or not isinstance(token_digest, str)
        or not _hmac.compare_digest(
            token_digest.encode("utf-8", "surrogatepass"),
            reset_email_digest(user.email).encode(),
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token",
        )
    try:
        first_use = await state_db.claim_token(
            PASSWORD_RESET_SCOPE, reset_jti, PASSWORD_RESET_TTL_SECONDS + 60
        )
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if not first_use:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token",
        )

    # Whole-second cutoff past this second (BE-04): every token minted
    # before the reset is refused, whatever MySQL's rounding does.
    cutoff = session_cutoff()
    user.password_hash = await run_bcrypt(hash_password, body.new_password)
    # Flip `password_set` so an SSO user who reset via token lands in
    # the standard branch on every future /users/me/password call and
    # the UI stops offering "Set a Password". Without this flip the
    # account has working local credentials but the row still claims
    # no password has ever been chosen. (Finding 2 from PR #138.)
    user.password_set = True
    # The mailbox proof starts the credentials over, the Google link included:
    # the next Google sign-in with this email links again. ``null()``, not
    # None: it is written even when the row was loaded before it was linked.
    user.google_sub = null()
    user.password_changed_at = cutoff
    user.sessions_invalidated_at = cutoff
    # Opens the 72-hour window in which the email-code MFA fallback is
    # refused (BE-03): this reset was proven through the mailbox alone.
    user.password_reset_at = cutoff
    await db.commit()
    await _revoke_sessions(user.id)

    # A reset is the way out of a full per-account login window (BE-02):
    # the owner can sign in with the new password straight away. Best-effort,
    # the reset itself is committed.
    try:
        await attempts.clear_password_failures(user.id, user.username, user.email)
    except SQLAlchemyError:
        _LOGGER.warning("auth.reset_password.clear_login_failures_failed", exc_info=True)

    # Audit AFTER the business commit succeeds. This is the
    # account-takeover path (a completed forgot-password flow), so the
    # security notification uses this row as its trigger source. Mirrors
    # the mfa_enable / user.password.changed shape. Everything below is
    # best-effort: a failure here must never break a completed reset.
    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type="user.password.reset",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=None,
    )

    # Dispatch the in-app security notification AFTER the audit row
    # commits (audit IS the trigger — skip the notification when audit
    # failed so the forensic trail stays consistent). Self-target: the
    # user whose password was just reset.
    if audit_event_id is not None:
        # Snapshot the recipient BEFORE the best-effort dispatch: on failure
        # the wrapper rolls back, which expires ORM instances, so a later
        # ``user.email`` read would lazy-load and re-raise as a 500.
        recipient_user_id = user.id
        recipient_email = user.email
        title, notif_body, link_url = _tpl_user_password_reset()
        await notification_service.dispatch_notification_best_effort(
            db,
            user_id=user.id,
            category=NotificationCategory.SECURITY,
            event_type="user.password.reset",
            title=title,
            body=notif_body,
            link_url=link_url,
            audit_event_id=audit_event_id,
        )

        # Dual-channel: email the account address AFTER the in-app row
        # commits (outside its savepoint). Force-on + best-effort — a
        # raising mailer never fails the reset or rolls back the in-app
        # row.
        await notification_service.send_security_email_best_effort(
            db,
            user_id=recipient_user_id,
            email=recipient_email,
            event_type="user.password.reset",
            title=title,
            body=notif_body,
            link_url=link_url,
        )

    return {"detail": "Password has been reset"}


# ── Email Verification ───────────────────────────────────────────────────────


async def _promote_pending_email(
    request: Request,
    db: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user: User,
    pending_email: str,
    admin_initiated: bool = False,
) -> dict:
    """Promote a proven `pending_email` onto `users.email` (TBD-361).

    Reached only from ``verify_email``'s promoting branch, i.e. only when a
    valid, unexpired token's ``email`` claim matched the row's live
    ``pending_email`` exactly. This is the moment the account's identity
    actually changes, which is why the session cutoff and the completion
    audit event both live here rather than at request time.

    ``admin_initiated`` carries the redeemed token's claim provenance
    (TBD-362): True when an OPERATOR moved the claim via
    ``POST /api/v1/admin/users/{id}/email-change`` rather than the account
    holder moving it themselves.
    """
    # TBD-362. CLAIM PROVENANCE. The admin endpoint refuses a target that is
    # already verified, but it reads `email_verified` at TRIGGER time and the
    # claim redeems up to 24 hours later. FOUR arms can verify the row in
    # between -- the registration link (the bootstrap arm below, which
    # deliberately does NOT clear `pending_email`), Google sign-in on the
    # existing row, invitation accept, and admin merge -- so without this
    # check the operator's link stays armed and promotes onto a now-verified,
    # now-loginable account. That defeats the endpoint's whole safety
    # argument, which is that its accepted population owns no data.
    #
    # ⚠ MUST be gated on `admin_initiated`. A verified user changing their
    # own address via `PUT /users/me` reaches here with `email_verified`
    # already True and legitimately; an ungated check breaks that flow
    # entirely.
    #
    # ⚠ This function is itself a FIFTH site that verifies an existing row.
    # It is excluded from the four arms only because it sets
    # `pending_email = None` in the same transaction (and
    # `_abandon_pending_email` clears it on the IntegrityError path), so no
    # claim can survive it. A refactor that stops clearing reopens the arm.
    #
    # Abandon rather than leave armed: a claim that can never promote would
    # otherwise sit clickable for the rest of its 24h TTL. The refusal is
    # SILENT by accepted decision (spec §5b) -- no row names the admin claim
    # that just died; the operator sees the claim gone on next load.
    if admin_initiated and user.email_verified:
        await _abandon_pending_email(db, user_id=user.id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    # Re-check uniqueness. The advisory check ran when the claim was made,
    # and up to 24 hours can pass before it is proven, so somebody else may
    # have taken the address in between.
    #
    # ⚠ COLLATION-DEPENDENT, and the SQLite shards cannot see the half that
    # matters. `users.email` is pinned to `utf8mb4_0900_ai_ci`
    # (040_users_email_case_insensitive); SQLite compares binary. Mixed-case
    # `users.email` rows genuinely exist in production because the old
    # request path wrote `body.email` raw, so for a legacy `Foo@Bar.com`
    # against a claim `foo@bar.com` MySQL matches here and SQLite does not --
    # and on SQLite the UNIQUE index misses too, so the IntegrityError
    # backstop below never fires either. That residual is covered by
    # migration 040; the exact-case collision is what the fences pin.
    # A suspended account must not rotate its recovery address
    # mid-investigation -- that would also destabilise `actor_email` in the
    # audit trail. Scoped to the PROMOTING branch only: applying it to the
    # bootstrap arm would change existing behaviour for a case with no
    # defect. Generic 400, like every other refusal here, so the endpoint
    # keeps disclosing nothing about why.
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    taken = await db.scalar(
        select(User).where(User.email == pending_email, User.id != user.id)
    )
    if taken is not None:
        await _abandon_pending_email(db, user_id=user.id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "That address is now in use by another account, so the "
                "change was cancelled. Request it again with a different "
                "address."
            ),
        )

    # Snapshot everything the post-commit audit needs BEFORE the commit:
    # afterwards the instance is expired and `user.organization` would
    # lazy-load, turning a best-effort dispatch into a 500.
    old_email = user.email
    org_id = user.org_id
    # ⚠ Explicit SELECT, never `user.organization`. `verify_email` loads the
    # user with a plain `select(User)`, so the relationship is unloaded and
    # touching it here lazy-loads -- which under asyncio raises
    # MissingGreenlet and 500s the promotion. Caught by the fences, not by
    # review.
    org_row = await db.scalar(
        select(Organization).where(Organization.id == user.org_id)
    )
    org_name = org_row.name if org_row is not None else None
    user.email = pending_email
    user.pending_email = None
    user.email_verified = True
    # The Google link belonged to the old address; the next Google sign-in with
    # the new one links again. ``null()`` as in ``reset_password``.
    user.google_sub = null()
    # Identity changed, so every token minted under the OLD address dies.
    #
    # ⚠ NOT FLOORED to whole seconds. Every validator compares with a strict
    # `<` (deps.py, and _validate_refresh_cookie) and `create_access_token`
    # already floors `iat`, so a cutoff floored to T.0 fails to invalidate a
    # token minted at T.2 whose `iat` is T -- `T < T` is False and the token
    # survives an identity change. Left unfloored, MySQL's fsp-0 rounding
    # floors a sub-.5 fraction just the same, so the cutoff is the NEXT whole
    # second (`session_cutoff`, BE-04), and the families are deleted too. If
    # this endpoint is ever changed to mint a session, adopt
    # `invitation_service.accept_invitation`'s pattern WHOLESALE: its comment
    # requires BOTH columns floored, because `token_cutoff` maxes two.
    user.sessions_invalidated_at = session_cutoff()

    user_id_snapshot = user.id
    try:
        await db.commit()
    except IntegrityError:
        # Lost the race between the SELECT above and this commit. Only
        # reachable on MySQL, where the unique index is case-insensitive.
        #
        # ⚠ The rollback EXPIRES `user`, so the abandon path re-reads the row
        # rather than touching the instance we hold -- and its own commit can
        # fail too, so it guards itself.
        await db.rollback()
        await _abandon_pending_email(db, user_id=user.id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "That address is now in use by another account, so the "
                "change was cancelled. Request it again with a different "
                "address."
            ),
        )

    await _revoke_sessions(user_id_snapshot)

    # Additive discriminator. Both branches used to return an identical
    # body, so the verify-email page could not tell a first-time
    # verification from a promotion -- and after a promotion the session is
    # dead (the cutoff above), so offering "Go to dashboard" sends the user
    # into a 401. Additive, so no existing client breaks.
    await _record_email_promoted(
        request,
        db,
        session_factory,
        user_id=user_id_snapshot,
        old_email=old_email,
        new_email=pending_email,
        org_id=org_id,
        org_name=org_name,
    )
    return {"detail": "Email verified", "email_changed": True}


async def _record_email_promoted(
    request: Request,
    db: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    old_email: str,
    new_email: str,
    org_id: int | None,
    org_name: str | None,
) -> None:
    """The COMPLETION half of the email-change audit trail (TBD-361).

    The request-time row in ``users.update_profile`` is
    ``user.email.change_requested`` and asserts only that someone asked. This
    is the row that says it happened, and it is written here because here is
    where it did.

    Both "changed" notices belong here for the same reason: at request time
    the old address had not lost anything yet and the new address was not yet
    the login email, so sending either then would have been false. The
    request-time channel is the cancel-able alert to the address that still
    controls the account.

    Best effort throughout, on the same ground as every other post-commit
    audit dispatch in this module: the promotion already committed, and a
    notification failure must not turn a completed change into a 500 on a
    link click.
    """
    from app.services.notification_templates import (
        user_email_changed,
        user_email_changed_new_address,
        user_email_changed_old_address,
    )

    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type="user.email.changed",
        actor_user_id=user_id,
        # The OLD address, so a "who was this" lookup after a malicious swap
        # can still recover the original.
        actor_email=old_email,
        target_org_id=org_id,
        target_org_name=org_name,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={"old_email": old_email, "new_email": new_email},
    )
    if audit_event_id is None:
        return

    title, body, link_url = user_email_changed(new_email=new_email)
    await notification_service.dispatch_notification_best_effort(
        db,
        user_id=user_id,
        category=NotificationCategory.SECURITY,
        event_type="user.email.changed",
        title=title,
        body=body,
        link_url=link_url,
        audit_event_id=audit_event_id,
    )

    # OLD address first: it is the inbox a hijack victim still controls, and
    # this is the last moment it can be reached, since it is no longer on the
    # account after this point.
    alert_title, alert_body, alert_link = user_email_changed_old_address(
        new_email=new_email
    )
    await notification_service.send_security_email_best_effort(
        db,
        user_id=user_id,
        email=old_email,
        event_type="user.email.changed",
        title=alert_title,
        body=alert_body,
        link_url=alert_link,
    )
    confirm_title, confirm_body, confirm_link = user_email_changed_new_address(
        old_email=old_email
    )
    await notification_service.send_security_email_best_effort(
        db,
        user_id=user_id,
        email=new_email,
        event_type="user.email.changed",
        title=confirm_title,
        body=confirm_body,
        link_url=confirm_link,
    )


async def _abandon_pending_email(db: AsyncSession, *, user_id: int) -> None:
    """Drop a claim that can no longer be promoted, best effort.

    Clearing lets the user request a different address immediately instead of
    being stuck behind a claim that will 409 forever. Best effort because the
    caller is already raising a 409: failing to clear is worse reported as a
    500 than left for the next request to overwrite.
    """
    try:
        row = await db.scalar(select(User).where(User.id == user_id))
        if row is not None and row.pending_email is not None:
            row.pending_email = None
            await db.commit()
    except Exception:  # noqa: BLE001 - never mask the 409 with a 500
        await db.rollback()


@router.post("/verify-email")
@limiter.limit("10/minute")
async def verify_email(
    request: Request,
    body: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Verify email address using a verification token."""
    payload = decode_token(body.token)
    if payload is None or payload.get("type") != "email_verify":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    user_id = int(payload["sub"])
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    # S-P2-1: the token binds the email it was issued for.
    #
    # TWO legitimate shapes since TBD-361:
    #
    #   * BOOTSTRAP — a token minted for the address the account already
    #     holds. `register`, `resend_verification` and
    #     `resend_verification_public` all mint from `user.email`, so this
    #     arm must keep working; dropping it would break every first-time
    #     verification on the install, and NO pending_email test would catch
    #     it because `pending_email` is NULL in all of them.
    #   * PROMOTION — a token minted for a claimed address held in
    #     `pending_email`, which this endpoint promotes.
    #
    # Compared EXACTLY, never casefolded. Values are normalised at every
    # write site, so a legitimate token's claim is byte-identical to the
    # stored value; casefolding here would instead accept a token whose
    # claim DIFFERS from what we stored, which weakens S-P2-1 rather than
    # hardening it.
    #
    # What each arm refuses:
    #   * current-address arm — the original S-P2-1 replay: a link mailed to
    #     an address the account has since moved away from must not launder
    #     it back into `email_verified`.
    #   * pending arm, pinned to the LIVE column value — replay of a
    #     superseded or cancelled claim. Claim b@x, change to c@x, and the
    #     b@x link is inert, with no revocation list to maintain.
    #   * `not token_email` — pre-S-P2-1 tokens carrying no claim at all,
    #     which would otherwise verify whatever the row currently holds.
    #   * together with `sub` — cross-account promotion. `sub` pins the user,
    #     `email` pins the address; neither alone does.
    token_email = payload.get("email")
    if not token_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )
    promoting = (
        user.pending_email is not None and token_email == user.pending_email
    )
    if not promoting and token_email != user.email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    # TBD-657. An UNVERIFIED row only becomes verified by someone who knows
    # its password. Otherwise an attacker who registered the victim's address
    # with their own password P gets it verified by the victim's click and
    # then logs in with P. Keyed on ROW STATE and placed after the token
    # binding (a bad token stays an undifferentiated 400, no password oracle)
    # and before `promoting` so admin-initiated promotion is covered too.
    # Nothing is written on a refusal, so a pending claim survives it.
    #
    # A wrong password draws from the account's password budget, the one
    # `/login` uses (TBD-735); asking without one is how the page learns a
    # password is needed, so it is not counted.
    if not user.email_verified:
        if not body.password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "password_required",
                    "message": "Enter your password to confirm this email address.",
                },
            )
        await reauth_password(
            session_factory,
            request=request,
            user=user,
            password=body.password,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "password_incorrect",
                "message": "Enter your password to confirm this email address.",
            },
        )

    if not promoting:
        # Bootstrap: verify the address the account already holds. No
        # identity change, so deliberately NO session cutoff and no
        # `pending_email` clear — an unrelated claim in flight is none of
        # this path's business.
        user.email_verified = True
        await db.commit()
        return {"detail": "Email verified"}

    # TBD-362. Read the claim provenance off the signed payload. `.get` with
    # a bool coercion, because a token minted before TBD-362 shipped carries
    # no such key and must fail OPEN into the user-initiated path — which is
    # the right direction, since no admin-initiated token existed then.
    return await _promote_pending_email(
        request,
        db,
        session_factory,
        user=user,
        pending_email=token_email,
        admin_initiated=bool(payload.get("admin_initiated")),
    )


@router.post("/resend-verification", dependencies=[Depends(load_rate_limit_overrides)])
@limiter.limit(dynamic_limit("auth.resend_verification", "3/hour"))
async def resend_verification(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resend verification email for the current user."""
    if current_user.email_verified:
        return {"detail": "Email already verified"}

    token = create_email_verification_token(current_user.id, current_user.email)
    await send_verification_email(current_user.email, token)
    return {"detail": "Verification email sent"}


@router.post("/resend-verification-public")
@limiter.limit("3/hour")
async def resend_verification_public(
    request: Request,
    body: ResendVerificationPublicRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Unauthenticated resend used by the login screen when an unverified
    user is blocked by the email gate (L1.8). Returns the same response
    shape regardless of whether the login matches a real, active,
    unverified user — no enumeration."""
    GENERIC_OK = {
        "detail": "If that account exists and is unverified, a new email has been sent."
    }

    result = await db.execute(
        select(User).where(or_(User.username == body.login, User.email == body.login))
    )
    user = result.scalar_one_or_none()
    if user is None or not user.is_active or user.email_verified:
        return GENERIC_OK

    token = create_email_verification_token(user.id, user.email)
    # Queued, never awaited: an inline send would make the response time show
    # which logins are unverified accounts (TBD-654).
    background_tasks.add_task(send_verification_email, user.email, token)
    return GENERIC_OK


# ── MFA ─────────────────────────────────────────────────────────────────────


async def _resolve_mfa_user(
    mfa_token: str, db: AsyncSession
) -> tuple[User, str, str | None]:
    """Validate an MFA challenge token; return the user, the challenge's
    ``jti`` and the Google id still to be linked, if any.

    Before any code is looked at (BE-02), refuses a user who has used their
    second-factor failure budget (429 until the window ends) and a challenge
    that has used its own (it is burned: sign in again)."""
    payload = decode_token(mfa_token)
    if payload is None or payload.get("type") != "mfa_challenge":
        raise HTTPException(status_code=401, detail="Invalid or expired MFA token")
    jti = payload.get("jti")
    if not isinstance(jti, str) or not jti:
        # A challenge minted before BE-02 has no jti and cannot be made
        # single-use; it is at most 5 minutes old, so sign in again.
        raise HTTPException(status_code=401, detail="Invalid or expired MFA token")
    user_id = int(payload["sub"])
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid or expired MFA token")
    # Reject if MFA was disabled after the challenge token was issued
    if not user.mfa_enabled:
        raise HTTPException(status_code=401, detail="MFA is no longer enabled for this account")
    # A challenge from before a password reset or change dies with it (BE-04).
    iat = payload.get("iat")
    if not isinstance(iat, int) or datetime.fromtimestamp(iat, tz=timezone.utc) < token_cutoff(user):
        raise HTTPException(status_code=401, detail="Invalid or expired MFA token")
    try:
        retry_after = await attempts.mfa_user_retry_after(user.id)
        exhausted = await attempts.mfa_challenge_exhausted(jti)
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=attempts.TOO_MANY_MFA_ATTEMPTS_DETAIL,
            headers={"Retry-After": str(retry_after)},
        )
    if exhausted:
        raise HTTPException(status_code=401, detail=attempts.MFA_CHALLENGE_SPENT_DETAIL)
    return user, jti, payload.get("google_sub")


EMAIL_FALLBACK_OFF_DETAIL = (
    "Email codes are turned off for this account. "
    "Use your authenticator app or a recovery code."
)
EMAIL_FALLBACK_PAUSED_DETAIL = (
    "Email codes are unavailable for 72 hours after a password reset. "
    "Use your authenticator app or a recovery code."
)
# How long after a reset through the emailed link the email code stays
# refused, opt-in or not (BE-03).
EMAIL_FALLBACK_RESET_LOCK = timedelta(hours=72)


def _require_email_fallback(user: User, *, now: datetime | None = None) -> None:
    """Refuse the emailed code for an account whose owner has not turned the
    fallback on (BE-03): with TOTP enrolled, the mailbox alone must not stand
    in for the authenticator. Also refused for 72 hours after a password
    reset through the emailed link, so the sign-in after a reset takes TOTP
    or a recovery code. An MFA account without a TOTP secret keeps it, as the
    only code-based factor it would have (``mfa_enable`` needs a TOTP code, so
    the app does not create one). 400 like the other challenge-leg refusals
    that are not a wrong code."""
    if not user.totp_secret:
        return
    if not user.mfa_email_fallback:
        raise HTTPException(status_code=400, detail=EMAIL_FALLBACK_OFF_DETAIL)
    reset_at = user.password_reset_at
    if reset_at is None:
        return
    if reset_at.tzinfo is None:  # stored naive UTC
        reset_at = reset_at.replace(tzinfo=timezone.utc)
    if (now or datetime.now(timezone.utc)) < reset_at + EMAIL_FALLBACK_RESET_LOCK:
        raise HTTPException(status_code=400, detail=EMAIL_FALLBACK_PAUSED_DETAIL)


async def _second_factor_failed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    request: Request,
    jti: str,
    user_id: int,
    user_email: str,
    user_org_id: int,
) -> None:
    """Count a wrong second factor against the user and the challenge, and
    audit the failure that fills the user's window (BE-02). Takes scalars:
    a lost recovery-code race has already rolled the session back."""
    try:
        filled = await attempts.record_mfa_failure(user_id, jti)
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if filled:
        await attempts.audit_window_filled(
            session_factory,
            request=request,
            event_type="auth.mfa.locked",
            user_id=user_id,
            user_email=user_email,
            user_org_id=user_org_id,
            failures=attempts.MFA_FAILURES_PER_USER,
        )


async def _second_factor_passed(user_id: int, jti: str) -> None:
    """Spend the challenge (single-use, BE-02) and empty the user's failure
    window. A challenge already spent or burned is a 401."""
    try:
        claimed = await attempts.claim_mfa_challenge(jti)
        if claimed:
            await attempts.clear_mfa_failures(user_id)
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if not claimed:
        raise HTTPException(status_code=401, detail="Invalid or expired MFA token")


async def _finish_google_link(
    db: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    request: Request,
    user: User,
    google_sub: str | None,
) -> None:
    """Link the Google account whose sign-in started this challenge, now that
    the second factor has passed. The caller commits, after the session exists.

    A 401 when the row changed since: no session, and the rollback gives a used
    recovery code back."""
    if google_sub is None:
        return
    email = user.email  # The rollback below expires ``user``.
    if await _link_google_sub(db, user, google_sub):
        return
    await db.rollback()
    await _record_google_callback_failure(
        session_factory, request=request, reason="account_mismatch", actor_email=email
    )
    raise HTTPException(status_code=401, detail="Invalid or expired MFA token")


async def _issue_tokens(
    user: User,
    response: Response,
    db: AsyncSession,
) -> TokenResponse:
    """Issue access + refresh tokens and set the refresh cookie.

    Shared by every MFA-completion branch (``/mfa/verify``,
    ``/mfa/recovery``, ``/mfa/email-verify``). Becomes async with PR 2
    because the session family write happens BEFORE
    ``set_cookie`` — fail-closed semantics in spec §7.1.

    Requires ``db`` so the per-org session TTL can be resolved once
    and applied to the JWT exp, the cookie Max-Age, AND the session store
    primary-key TTL in lockstep (2026-05-18 session-stability fix).
    """
    await wait_out_cutoff(user)  # BE-04, as in ``login``
    access_token = create_access_token(user.id, user.org_id, user.role.value)
    ttl_seconds = await get_org_session_ttl_seconds(db, user.org_id)
    refresh_token, _jti, _sid = await _issue_refresh_session(
        user.id, ttl_seconds=ttl_seconds
    )
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=ttl_seconds,
        path="/",
    )
    _clear_legacy_refresh_cookie(response)
    return TokenResponse(access_token=access_token)


def _oauth_state_matches(cookie_value: str | None, state_value: str | None) -> bool:
    """Constant-time CSRF state check for the two OAuth callbacks.

    ⚠ Compares BYTES, not ``str``. ``secrets.compare_digest`` raises
    ``TypeError`` when either ``str`` operand contains a non-ASCII
    character, and ``state`` is an attacker-controlled query parameter --
    so the naive ``compare_digest(cookie_value, state_value)`` turns a
    state mismatch into a 500 for anyone who sends ``?state=<non-ascii>``.

    ⚠ A True result does NOT authenticate the caller. ``oauth_state`` is
    an unsigned random nonce (see ``google_login``), so a caller can set
    both halves themselves. It proves only that the two halves of one
    round trip agree, which is enough to drop drive-by traffic and is
    exactly as much as the callers below rely on (TBD-353).
    """
    if not cookie_value or not state_value:
        return False
    return secrets.compare_digest(
        cookie_value.encode("utf-8"), state_value.encode("utf-8")
    )


# Two event names, because the suppressed callback failures split into two
# populations that an operator must be able to separate (TBD-353 review).
#
#  * ``unverified_state`` -- the ``state`` did NOT round-trip. Forged
#    drive-by traffic is indistinguishable from it, so it is noise and an
#    operator is right to filter it out in bulk.
#  * ``invalid_state_payload`` -- the ``state`` DID round-trip and the
#    payload inside it was junk. Only reachable on the step-up callback,
#    past ``state_ok``, on the four branches between the shape parse and
#    the ``User`` lookup. It is NOT drive-by noise: a caller who supplies
#    both halves of the nonce and then sweeps the ``user_id`` slot lands
#    here, and the redirect still discriminates an existing id from a
#    missing one. Before TBD-353 that sweep left a durable audit row; the
#    trace now lives under this name so it stays alertable instead of
#    being swept up with the forged-GET noise.
#
# ⚠ Emitting both under one name is the defect this split fixes -- do not
# re-merge them, and do not widen ``unverified_state`` to cover a path
# where ``state_ok`` is true.
_UNVERIFIED_STATE_EVENT = "auth.oauth.callback.unverified_state"
_INVALID_STATE_PAYLOAD_EVENT = "auth.oauth.callback.invalid_state_payload"


def _log_unverified_callback(
    request: Request, *, reason: str, state_ok: bool
) -> None:
    """Observability stand-in for the audit row we deliberately skip.

    Emitted on every OAuth-callback failure path that writes no
    ``audit_events`` row. ``state_ok`` selects the event name (see the
    two constants above) and is also carried in the payload, so the two
    populations are separable by name *and* by field.

    ``state_ok`` is keyword-only and has no default on purpose: a new
    suppressed path has to state which population it belongs to rather
    than inheriting the wrong label by omission.
    """
    _LOGGER.info(
        _INVALID_STATE_PAYLOAD_EVENT if state_ok else _UNVERIFIED_STATE_EVENT,
        extra={
            "reason": reason,
            "state_ok": state_ok,
            # The template, never the concrete path.
            "route": getattr(request.scope.get("route"), "path", None),
        },
    )


# Per-string cap for any value copied from the request into a retained
# ``audit_events`` detail (TBD-353 review). Mirrors ``_MAX_FIELD_LEN`` in
# ``routers/security.py``, the sibling public writer that already solved
# this: ``google_error_description`` is an unbounded attacker-controlled
# query parameter, and with a matching ``oauth_state`` cookie a caller
# reaches the RETAINED write path at the route's full budget. Bounding the
# row count without bounding the row SIZE just changes the units of the
# same inflation.
_MAX_AUDIT_DETAIL_FIELD_LEN = 512


def _bounded_detail_value(value: Any) -> Any:
    """Truncate a string detail value; pass anything else through.

    Deliberately narrow. ``security.py::_bounded`` DROPS non-scalars
    because its input is a whole untrusted JSON body behind an allowlist;
    here every caller builds ``detail_extra`` itself from named locals, so
    the only untrusted values are strings and dropping a caller-built
    non-string would silently lose a field we chose to record.
    """
    if isinstance(value, str):
        return value[:_MAX_AUDIT_DETAIL_FIELD_LEN]
    return value


async def _record_google_callback_failure(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    request: Request,
    reason: str,
    actor_email: str | None = None,
    event_type: str = "auth.google.callback.failed",
    detail_extra: dict[str, Any] | None = None,
) -> None:
    """Persist a Google SSO callback failure as an audit row.

    Distinct from ``_record_login_success`` because we have no
    authenticated ``User`` yet — at this stage of the flow the actor
    user id is unknown, and the email is only known after the
    userinfo call lands. ``audit_events.actor_email`` is non-nullable
    so we fall back to an empty string when Google hasn't returned
    one yet.

    ``detail_extra`` lets the caller attach extra fields (e.g., the
    raw ``google_error`` and ``google_error_description`` Google
    returned on a cancelled consent) without forcing every call site
    to construct the full detail dict.

    ⚠ Every string in ``detail_extra`` is truncated to
    ``_MAX_AUDIT_DETAIL_FIELD_LEN``. Those fields are copied straight out
    of the query string, and the rows this helper writes on a
    state-consistent call are RETAINED, so an uncapped multi-KB
    ``error_description`` is an inflation primitive in bytes rather than
    in rows. Truncate here, at the one shared writer, rather than at each
    call site (TBD-353 review).
    """
    request_id = logs.CONTEXT.get({}).get("request_id")
    detail: dict[str, Any] = {"reason": reason}
    if detail_extra:
        detail.update(
            {k: _bounded_detail_value(v) for k, v in detail_extra.items()}
        )
    await audit_service.record_audit_event(
        session_factory,
        event_type=event_type,
        actor_user_id=None,
        actor_email=actor_email or "",
        target_org_id=None,
        target_org_name=None,
        request_id=request_id,
        ip_address=get_client_ip(request),
        outcome="failure",
        detail=detail,
    )


def _google_json_object(resp: Any) -> dict[str, Any] | None:
    """Decode a Google 200 body, or ``None`` when it isn't a JSON object.

    Every reader downstream -- ``tokens['access_token']``,
    ``google_user.get(...)`` -- assumes a dict. A 200 carrying HTML, an
    empty body, or a JSON scalar/array therefore became an uncaught
    KeyError / TypeError / AttributeError and a bare 500: no audit row,
    and the platform error splash instead of the friendly banner. The
    ``google_user`` case raises *outside* the ``try``, on the main line
    after the exchange, where no ``except`` clause could ever have
    reached it -- which is why the fix is validation and not catching.

    Returns rather than raises, deliberately. Both call sites sit inside
    a ``try`` whose only two clauses are pinned narrow by the
    non-timeout-exception fences; a value the caller branches on adds no
    exception surface at all, so those fences stay valid without being
    re-derived.

    ``except (ValueError, RecursionError)`` and nothing wider. httpx's
    ``.json()`` is ``json.loads(self.content)``, and its body-dependent
    failures are exactly three: ``json.JSONDecodeError`` and
    ``UnicodeDecodeError`` (both ``ValueError``) plus
    ``RecursionError``, which the decoder raises on a deeply nested
    body and which derives from ``RuntimeError``, not ``ValueError``.
    Roughly 40 KB of ``[`` is enough. This shipped as
    ``except ValueError`` on the strength of a two-name claim that was
    wrong, so that body escaped both call sites and produced the bare
    500 with no audit row this helper exists to prevent. Anything else
    out of ``.json()`` is our bug and must keep propagating.
    """
    try:
        payload = resp.json()
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _google_str_field(payload: dict[str, Any], key: str, default: str = "") -> str:
    """Read a string field off an untrusted Google body.

    ``_google_json_object`` validates the *container*. This validates
    the *field*, and the two are not the same guard: ``.get(key, "")``
    substitutes its default only for a **missing key**, never for an
    explicit ``null``, a list or a number. Those flowed into
    ``.strip()``, ``" ".join(...)`` and ``len(...)`` on the main line
    *after* the ``try``, where no ``except`` clause reaches, and raised
    ``AttributeError`` / ``TypeError``: the same uncaught 500 with no
    audit row, on a body that passes the shape guard.

    A non-string is treated as absent rather than as its own failure
    class. For ``email`` that lands the request on the existing
    ``no_email`` branch (login) or ``email_mismatch`` (step-up), which
    already audit and redirect correctly and already handle the ``null``
    spelling of the same thing; a new reason would be a second word for
    one operator move. For ``given_name`` / ``family_name`` /
    ``picture`` it is not a failure at all — a wrong-typed display name
    or avatar is a missing optional field, and blocking a sign-in over
    one would be worse than dropping it.
    """
    value = payload.get(key)
    return value if isinstance(value, str) and value else default


def _google_token_body_detail(tokens: dict[str, Any] | None) -> dict[str, Any]:
    """Forensic detail for a token response we could not use.

    The ONLY place that reads a field off an untrusted Google token
    body. Emits a shape word and, when present, the OAuth2 ``error``
    code, truncated. Never the body and never any other field: a
    partially-valid token payload carries access_token / refresh_token /
    id_token, and this dict is persisted to ``audit_events.detail`` and
    rendered in /admin/audit.

    ``unusable_access_token`` is not pedantry. httpx encodes header
    values with ``value.encode("ascii")`` while building the request,
    and that build happens *inside* the bounded block, so a non-ASCII
    token would raise ``UnicodeEncodeError`` past both ``except``
    clauses. (An ASCII-but-illegal value with embedded CRLF needs no
    check: h11 raises ``httpx.LocalProtocolError``, an
    ``httpx.HTTPError`` subclass, which is already handled.)

    Three shape words, not two. ``bad_access_token_type`` is the token
    that is *present* but is a number, a list or a nested object. It
    used to report ``no_access_token``, which told an operator Google
    returned no token when Google returned one — different first move:
    "no token" points at credentials and consent, "wrong type" points
    at whatever is rewriting the body between us and Google. ``null``
    stays ``no_access_token``, because JSON has no other way to spell
    an unset field, and so does ``""``, which is the right type and
    merely empty.
    """
    if tokens is None:
        return {"body": "not_object"}
    value = tokens.get("access_token")
    detail: dict[str, Any]
    if value is not None and not isinstance(value, str):
        detail = {"body": "bad_access_token_type"}
    elif isinstance(value, str) and value and not value.isascii():
        detail = {"body": "unusable_access_token"}
    else:
        detail = {"body": "no_access_token"}
    error = tokens.get("error")
    if isinstance(error, str) and error:
        detail["google_error"] = error[:64]
    return detail


_GOOGLE_SUB_RE = re.compile(r"[\x21-\x7e]{1,255}")


def _google_subject(payload: dict[str, Any]) -> str | None:
    """Google's stable account id, or None when the body has no usable one.

    The v2 userinfo endpoint calls it ``id``; it is the OIDC ``sub``: at most
    255 ASCII characters, case-sensitive. Never coerced from another type: a
    link must rest on the exact value Google sent.
    """
    value = _google_str_field(payload, "id")
    return value if _GOOGLE_SUB_RE.fullmatch(value) else None


async def _find_google_user(db: AsyncSession, subject: str, email: str) -> User | None:
    """The user linked to this Google account, else the one with its email."""
    return await db.scalar(select(User).where(User.google_sub == subject)) or await db.scalar(
        select(User).where(User.email == email)
    )


def _google_sign_in_refusal(user: User | None, subject: str, email: str) -> str | None:
    """Why this Google account may not sign in to ``user`` (None: a new
    account), or None when it may."""
    if user is None or user.google_sub != subject:
        # Found by email, or not at all. DB-01: an accent-insensitive lookup
        # must not sign in the wrong user.
        if not google_sign_in_allowed(email, user.email if user else None):
            return "email_unsupported"
        if user is not None and user.google_sub is not None:
            return "account_mismatch"
    if user is not None and not user.is_active:
        return "deactivated"
    return None


async def _link_google_sub(db: AsyncSession, user: User, subject: str) -> bool:
    """Store Google's id on an unlinked row; the caller commits.

    Conditional, because ``user`` was read earlier: False when the row has
    since been linked to another id, moved to another email or deactivated.
    The caller must then roll back and refuse.
    """
    result = await db.execute(
        update(User)
        .where(
            User.id == user.id,
            User.email == user.email,
            User.is_active.is_(True),
            or_(User.google_sub.is_(None), User.google_sub == subject),
        )
        .values(google_sub=subject)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


SSO_NONCE_COOKIE = "oauth_nonce"
_SSO_NONCE_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _sso_nonce_param(cookie_value: str | None) -> str:
    """``&nonce=<value>`` for the Google success fragment (FE-02), or "" when
    the cookie is absent or not the shape ``google_login`` writes. A cookie
    can be set by a sibling host, so only a bare token is ever echoed: it
    cannot add a second ``token=`` to the fragment."""
    if cookie_value and _SSO_NONCE_RE.fullmatch(cookie_value):
        return f"&nonce={cookie_value}"
    return ""


def _google_error_redirect(
    reason: str,
    *,
    base_path: str = "/login",
    query_key: str = "sso_error",
    cookie_path: str = "/api/v1/auth/google",
) -> RedirectResponse:
    """Build a 307 redirect to the frontend with the failure reason.

    307 (instead of 302) because the user-agent arrived here via a
    top-level GET navigation from Google; 307 preserves the method
    and avoids any chance of a tooling-induced re-POST. The
    ``oauth_state`` cookie is cleared so a retry starts clean.
    """
    resp = RedirectResponse(
        url=f"{app_settings.app_url}{base_path}?{query_key}={reason}",
        status_code=307,
    )
    resp.delete_cookie("oauth_state", path=cookie_path)
    resp.delete_cookie(SSO_NONCE_COOKIE, path=cookie_path)
    return resp


async def _record_google_callback_created_user(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user: User,
    request: Request,
    is_first_user: bool,
    granted_superadmin: bool,
    email_verified_on_create: bool,
) -> None:
    """Persist an ``auth.google.callback.created_user`` audit event.

    TBD-365: reaches first-ness parity with ``auth.register.success`` — this
    is an unauthenticated public ``GET`` that MINTS users, and before TBD-365
    it could mint a *superadmin* with nothing on the row saying so.

    ⚠ The invariant here is TWO-WAY, not three-way: ``is_first_user ==
    granted_superadmin``. ``email_verified_on_create`` sits OUTSIDE it and is
    always ``True``, because Google identities are verified by the
    ``verified_email`` guard at the top of the callback, NOT by any first-ness
    predicate. Do not "restore parity" by rekeying the constructor to a
    first-ness predicate — that is the escalation TBD-365 removed, arriving
    through a tidiness edit.

    ⚠ ``captcha_required`` is deliberately ABSENT. This path never consults
    Turnstile, so a refusal rate computed over a denominator including these
    rows would be wrong (see TBD-291, where 33 rows read as a seven-week
    registration outage).

    ⚠ The two outcome flags are passed in as plain bools rather than read off
    ``user`` inside this function, because this helper opens its OWN session
    from ``session_factory`` and must not depend on an instance owned by the
    request's session. (It is NOT a MissingGreenlet defence: the call site
    reads those attributes post-commit too, and both reads are safe for the
    same reason — ``database.py`` sets ``expire_on_commit=False``.)

    Emitted on the new-user branch of ``/api/v1/auth/google/callback``
    in addition to the existing ``user.login.success`` event, so ops
    can disaggregate "Google identity created a fresh local user"
    from "Google identity logged into an existing local user". No
    token values are persisted, matching ``_record_login_success``.
    """
    request_id = logs.CONTEXT.get({}).get("request_id")
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.google.callback.created_user",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=user.org_id,
        target_org_name=None,
        request_id=request_id,
        ip_address=get_client_ip(request),
        outcome="success",
        detail={
            "method": "google_sso",
            "is_first_user": is_first_user,
            "granted_superadmin": granted_superadmin,
            "email_verified_on_create": email_verified_on_create,
        },
    )


async def _record_login_success(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user: User,
    request: Request,
    method: str,
) -> None:
    """Persist a ``user.login.success`` audit event.

    Fire-and-forget contract — ``record_audit_event`` swallows DB
    errors so a transient audit write failure can never block a
    successful sign-in. ``method`` distinguishes ``password``,
    ``mfa_totp``, ``mfa_recovery``, ``mfa_email``, and ``google_sso``
    so the L4.6 analytics surface can disaggregate later without a
    schema change. PII (e.g. password, TOTP code) is never recorded;
    only the actor identity, request id, and IP travel into the row.
    """
    request_id = logs.CONTEXT.get({}).get("request_id")
    await audit_service.record_audit_event(
        session_factory,
        event_type="user.login.success",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=user.org_id,
        target_org_name=None,
        request_id=request_id,
        ip_address=get_client_ip(request),
        outcome="success",
        detail={"method": method},
    )


# ── PR 3 session-rotation audit events (spec §5.1 step 8) ───────────────────


async def _record_session_grace_accept(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user: User,
    request: Request,
    old_jti: str,
    sid: str,
    via_already_rotated: bool,
) -> None:
    """Persist an ``auth.session.grace_accept`` audit event.

    Emitted on the grace branch — either entered directly because the
    app-side primary-key probe missed but the grace key was alive (the
    typical cross-tab race) or because the Lua rotation script returned
    ``already_rotated`` (the in-flight rotation race where two requests
    pass the app-side GET HIT and only one wins). The
    ``via_already_rotated`` flag lets ops disaggregate the two shapes.
    """
    request_id = logs.CONTEXT.get({}).get("request_id")
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.session.grace_accept",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=user.org_id,
        target_org_name=None,
        request_id=request_id,
        ip_address=get_client_ip(request),
        outcome="success",
        detail={
            "old_jti": old_jti,
            "sid": sid,
            "via_already_rotated": via_already_rotated,
        },
    )


async def _record_session_rotated_failed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user: User,
    request: Request,
    old_jti: str,
    sid: str,
    reason: str,
) -> None:
    """Persist an ``auth.session.rotated.failed`` audit event.

    Emitted on the double-``jti_collision`` 503 path only. Two 128-bit
    collisions in a row signals an RNG problem worth alerting on. The
    log event below mirrors the audit row so log-based alerts
    can fire even if the DB write fails.
    """
    request_id = logs.CONTEXT.get({}).get("request_id")
    logger = logging.getLogger(__name__)
    logger.error(
        "auth.session.rotated.failed",
        extra={
            "user_id": user.id,
            "sid": sid,
            "old_jti": old_jti,
            "reason": reason,
        },
    )
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.session.rotated.failed",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=user.org_id,
        target_org_name=None,
        request_id=request_id,
        ip_address=get_client_ip(request),
        outcome="failure",
        detail={"old_jti": old_jti, "sid": sid, "reason": reason},
    )


async def _handle_refresh_reuse(
    request: Request,
    session_factory: async_sessionmaker[AsyncSession],
    exc: RefreshBothMissError,
):
    """Fail-safe reuse handling for the ``/refresh`` both-miss case.

    Runs the atomic classify+revoke Lua ONCE for the resolved both-miss
    token (see ``state_db.session_detect_reuse_and_revoke`` and its
    module comment for the threat model). This is NOT OAuth single-use:
    it catches an exfiltrated cookie replayed PAST the 30s grace window,
    and it does NOT catch an attacker riding the rotation head WITHIN the
    grace window (inherent to having a grace window at all).

    Dispatch:
      * ``reused`` — the whole family was revoked inline by the Lua.
        Write the ``auth.session.reuse_detected`` audit (NO email, NO
        in-app notification) then return the terminal 401.
      * ``grace`` / ``live`` — a concurrent rotation raced in after the
        validator's probe; benign retry, no revoke, plain 401.
      * ``unknown`` — garbage jti or already-revoked family; plain 401.
      * session store unreachable — 503 (never revoke on uncertainty).
    """
    try:
        outcome = await state_db.session_detect_reuse_and_revoke(
            exc.jti, exc.sid
        )
    except SQLAlchemyError as store_exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=SESSION_REDIS_UNAVAILABLE_DETAIL,
        ) from store_exc

    if outcome[0] == state_db.SESSION_REUSE_REUSED:
        jti_count = outcome[1] if len(outcome) > 1 else 0
        _log_refresh_rejected(
            "reuse_detected_family_revoked",
            jti=exc.jti,
            sid=exc.sid,
            extra={"sub": exc.user_id, "jti_count": jti_count},
        )
        await _record_session_reuse_detected(
            session_factory,
            request=request,
            user_id=exc.user_id,
            user_email=exc.user_email,
            user_org_id=exc.user_org_id,
            old_jti=exc.jti,
            sid=exc.sid,
            jti_count=jti_count,
        )

    # Every classification ends in the same terminal 401 the both-miss
    # case has always returned. For ``reused`` we have already revoked;
    # for ``grace`` / ``live`` / ``unknown`` there is nothing to revoke.
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Session has been invalidated",
    )


async def _record_session_reuse_detected(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    request: Request,
    user_id: int,
    user_email: str,
    user_org_id: int | None,
    old_jti: str,
    sid: str,
    jti_count: int,
) -> None:
    """Persist an ``auth.session.reuse_detected`` audit event.

    Emitted only when the reuse-detection Lua confirmed a consumed
    family member was replayed past the grace window and revoked the
    whole family inline. ``outcome="failure"`` marks it as a security
    event; the detail carries the revoked family size (``jti_count``),
    the offending ``old_jti`` and the ``sid`` so operators can
    reconstruct the family offline in ``/admin/audit``. NO email, NO
    in-app notification — audit only.

    All identifying fields are plain scalars snapshotted onto
    ``RefreshBothMissError`` before this await, so the write survives a
    rolled-back request session (audit-on-failure pattern).
    """
    request_id = logs.CONTEXT.get({}).get("request_id")
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.session.reuse_detected",
        actor_user_id=user_id,
        actor_email=user_email,
        target_org_id=user_org_id,
        target_org_name=None,
        request_id=request_id,
        ip_address=get_client_ip(request),
        outcome="failure",
        detail={"old_jti": old_jti, "sid": sid, "jti_count": jti_count},
    )


MFA_SETUP_STEPUP_DETAIL = (
    "Step-up verification with Google is required to set up two-factor authentication"
)


@router.post(
    "/mfa/setup",
    response_model=MfaSetupResponse,
    dependencies=[Depends(require_interactive_session)],
)
async def mfa_setup(
    body: MfaSetupRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Start MFA enrollment — generate TOTP secret and QR code.

    Re-authenticates first (BE-32): a session alone must not be able to put
    its own authenticator on the account. The password, or for an SSO account
    without one a step-up proof for ``mfa_setup`` (spent here). Enabling then
    needs a code from the secret only this response reveals.
    """
    if current_user.mfa_enabled:
        raise HTTPException(status_code=400, detail="MFA is already enabled")
    if current_user.password_set:
        # 400 like the other settings re-auth gates: a 403 here would read as
        # the interactive-session guard refusing the caller.
        await reauth_password(
            session_factory,
            request=request,
            user=current_user,
            password=body.current_password,
            status_code=400,
            detail="Current password is incorrect",
        )
    elif not stepup_valid(current_user, body.stepup_token, "mfa_setup"):
        raise HTTPException(status_code=400, detail=MFA_SETUP_STEPUP_DETAIL)

    secret = generate_totp_secret()
    uri = get_totp_uri(secret, current_user.email)
    qr_code = generate_qr_base64(uri)

    # Store encrypted secret (not yet enabled)
    try:
        current_user.totp_secret = encrypt_secret(secret)
    except MfaConfigError:
        raise HTTPException(status_code=503, detail="MFA is not available — encryption not configured")
    # Spend the proof with the write; a lost race rolls both back.
    if not current_user.password_set and not await consume_stepup(db, current_user):
        raise HTTPException(status_code=400, detail=MFA_SETUP_STEPUP_DETAIL)
    await db.commit()

    return MfaSetupResponse(qr_code=qr_code, secret=secret, uri=uri)


@router.post(
    "/mfa/enable",
    response_model=MfaEnableResponse,
    dependencies=[Depends(require_interactive_session)],
)
async def mfa_enable(
    body: MfaEnableRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Confirm MFA setup with a TOTP code, activate MFA, return recovery codes."""
    if current_user.mfa_enabled:
        raise HTTPException(status_code=400, detail="MFA is already enabled")
    if not current_user.totp_secret:
        raise HTTPException(status_code=400, detail="Call /mfa/setup first")

    try:
        # Same once-per-step rule as sign-in (BE-26), so the enrolment code
        # cannot be replayed at the login that follows.
        accepted = await verify_totp_once(current_user, body.code)
    except (ValueError, MfaConfigError):
        raise HTTPException(status_code=503, detail="MFA configuration error — contact support")
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if not accepted:
        raise HTTPException(status_code=400, detail="Invalid TOTP code")

    codes = generate_recovery_codes()
    # The user's other sessions end; this one stays (BE-04).
    await _revoke_other_sessions(request, current_user.id)
    current_user.mfa_enabled = True
    current_user.recovery_codes = ",".join(hash_recovery_code(c) for c in codes)
    await db.commit()

    # Audit AFTER the business commit succeeds. This row is the trigger
    # source for the user.mfa.enabled notification.
    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type="user.mfa.enabled",
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        target_org_id=current_user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=None,
    )

    # Dispatch the in-app security notification AFTER the audit row
    # commits. Self-target — the
    # user who flipped MFA on receives the confirmation.
    if audit_event_id is not None:
        # Snapshot the recipient BEFORE the best-effort dispatch: on failure
        # the wrapper rolls back, which expires ORM instances, so a later
        # ``current_user.email`` read would lazy-load and re-raise as a 500.
        recipient_user_id = current_user.id
        recipient_email = current_user.email
        title, body, link_url = _tpl_user_mfa_enabled()
        await notification_service.dispatch_notification_best_effort(
            db,
            user_id=current_user.id,
            category=NotificationCategory.SECURITY,
            event_type="user.mfa.enabled",
            title=title,
            body=body,
            link_url=link_url,
            audit_event_id=audit_event_id,
        )

        # Dual-channel: email the account address AFTER the in-app row
        # commits (outside its savepoint). Force-on + best-effort — a
        # raising mailer never fails the request or rolls back MFA.
        await notification_service.send_security_email_best_effort(
            db,
            user_id=recipient_user_id,
            email=recipient_email,
            event_type="user.mfa.enabled",
            title=title,
            body=body,
            link_url=link_url,
        )

    return MfaEnableResponse(recovery_codes=codes)


@router.post(
    "/mfa/disable",
    dependencies=[Depends(require_interactive_session)],
)
async def mfa_disable(
    body: MfaDisableRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Disable MFA. Requires the password and a current second factor
    (BE-32): the factor being removed has to be presented to remove it."""
    if not current_user.mfa_enabled:
        raise HTTPException(status_code=400, detail="MFA is not enabled")
    await reauth_password(
        session_factory, request=request, user=current_user, password=body.password
    )
    await require_second_factor(
        db, session_factory, request=request, user=current_user, code=body.mfa_code
    )

    # The user's other sessions end; this one stays (BE-04).
    await _revoke_other_sessions(request, current_user.id)
    current_user.mfa_enabled = False
    current_user.totp_secret = None
    current_user.recovery_codes = None
    # A later enrolment starts with the email fallback off again (BE-03).
    current_user.mfa_email_fallback = False
    await db.commit()

    # Audit AFTER the business commit succeeds. This row is the trigger
    # source for the user.mfa.disabled notification —
    # a security-critical signal (the user can react if it wasn't them).
    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type="user.mfa.disabled",
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        target_org_id=current_user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=None,
    )

    # Dispatch the in-app security notification AFTER the audit row
    # commits. MFA-disabled is the louder of the two MFA signals
    # since a stolen credential is now sufficient for full access; the
    # template recommends re-enable.
    if audit_event_id is not None:
        # Snapshot the recipient BEFORE the best-effort dispatch: on failure
        # the wrapper rolls back, which expires ORM instances, so a later
        # ``current_user.email`` read would lazy-load and re-raise as a 500.
        recipient_user_id = current_user.id
        recipient_email = current_user.email
        title, body, link_url = _tpl_user_mfa_disabled()
        await notification_service.dispatch_notification_best_effort(
            db,
            user_id=current_user.id,
            category=NotificationCategory.SECURITY,
            event_type="user.mfa.disabled",
            title=title,
            body=body,
            link_url=link_url,
            audit_event_id=audit_event_id,
        )

        # Dual-channel: email the account address AFTER the in-app row
        # commits (outside its savepoint). MFA-disabled is the louder
        # signal — force-on + best-effort, a raising mailer never fails
        # the request or resurrects MFA.
        await notification_service.send_security_email_best_effort(
            db,
            user_id=recipient_user_id,
            email=recipient_email,
            event_type="user.mfa.disabled",
            title=title,
            body=body,
            link_url=link_url,
        )

    return {"detail": "MFA disabled"}


@router.post(
    "/mfa/recovery-codes",
    response_model=MfaEnableResponse,
    dependencies=[Depends(require_interactive_session)],
)
async def mfa_regenerate_codes(
    body: MfaRegenerateRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Regenerate recovery codes. Requires the password and a current second
    factor (BE-32); a recovery code presented here is spent with the rest."""
    if not current_user.mfa_enabled:
        raise HTTPException(status_code=400, detail="MFA is not enabled")
    await reauth_password(
        session_factory, request=request, user=current_user, password=body.password
    )
    await require_second_factor(
        db, session_factory, request=request, user=current_user, code=body.mfa_code
    )

    codes = generate_recovery_codes()
    current_user.recovery_codes = ",".join(hash_recovery_code(c) for c in codes)
    await db.commit()

    # Audit AFTER the business commit succeeds. Regenerating recovery
    # codes invalidates every prior code, so it is a security-relevant
    # event the user should be able to react to. Mirrors the mfa_enable
    # shape; everything below is best-effort and never fails the request.
    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type="user.mfa.recovery_codes.regenerated",
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        target_org_id=current_user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=None,
    )

    if audit_event_id is not None:
        # Snapshot the recipient BEFORE the best-effort dispatch: on failure
        # the wrapper rolls back, which expires ORM instances, so a later
        # ``current_user.email`` read would lazy-load and re-raise as a 500.
        recipient_user_id = current_user.id
        recipient_email = current_user.email
        title, notif_body, link_url = _tpl_user_mfa_recovery_codes_regenerated()
        await notification_service.dispatch_notification_best_effort(
            db,
            user_id=current_user.id,
            category=NotificationCategory.SECURITY,
            event_type="user.mfa.recovery_codes.regenerated",
            title=title,
            body=notif_body,
            link_url=link_url,
            audit_event_id=audit_event_id,
        )

        # Dual-channel: email the account address AFTER the in-app row
        # commits (outside its savepoint). Force-on + best-effort — a
        # raising mailer never fails the request or rolls back the codes.
        await notification_service.send_security_email_best_effort(
            db,
            user_id=recipient_user_id,
            email=recipient_email,
            event_type="user.mfa.recovery_codes.regenerated",
            title=title,
            body=notif_body,
            link_url=link_url,
        )

    return MfaEnableResponse(recovery_codes=codes)


@router.put(
    "/mfa/email-fallback",
    dependencies=[Depends(require_interactive_session)],
)
async def mfa_email_fallback(
    body: MfaEmailFallbackRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Turn the email-code sign-in fallback on or off (BE-03).

    On lets the mailbox stand in for the authenticator, so it takes a current
    TOTP code or an unused recovery code, as the BE-32 changes do; a recovery
    code presented here is spent. Off raises protection and needs only the
    session.
    """
    if not current_user.mfa_enabled or not current_user.totp_secret:
        raise HTTPException(status_code=400, detail="MFA is not enabled")
    if body.enabled:
        await require_second_factor(
            db, session_factory, request=request, user=current_user, code=body.mfa_code
        )
    changed = current_user.mfa_email_fallback != body.enabled
    current_user.mfa_email_fallback = body.enabled
    await db.commit()
    if not changed:
        return {"mfa_email_fallback": body.enabled}

    event_type = (
        "user.mfa.email_fallback.enabled"
        if body.enabled
        else "user.mfa.email_fallback.disabled"
    )
    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type=event_type,
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        target_org_id=current_user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=None,
    )

    # Turning it on is the direction that lowers protection: tell the user,
    # in-app and by email, as for the other MFA changes. Best-effort.
    if body.enabled and audit_event_id is not None:
        # Snapshot the recipient BEFORE the best-effort dispatch: on failure
        # the wrapper rolls back, which expires ORM instances.
        recipient_user_id = current_user.id
        recipient_email = current_user.email
        title, notif_body, link_url = _tpl_user_mfa_email_fallback_enabled()
        await notification_service.dispatch_notification_best_effort(
            db,
            user_id=recipient_user_id,
            category=NotificationCategory.SECURITY,
            event_type=event_type,
            title=title,
            body=notif_body,
            link_url=link_url,
            audit_event_id=audit_event_id,
        )
        await notification_service.send_security_email_best_effort(
            db,
            user_id=recipient_user_id,
            email=recipient_email,
            event_type=event_type,
            title=title,
            body=notif_body,
            link_url=link_url,
        )

    return {"mfa_email_fallback": body.enabled}


@router.post("/mfa/verify", response_model=TokenResponse)
@limiter.limit("10/minute")
async def mfa_verify(
    request: Request,
    body: MfaVerifyRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Verify TOTP code during login to complete authentication."""
    await _require_session_store()
    user, challenge_jti, google_sub = await _resolve_mfa_user(body.mfa_token, db)

    if not user.totp_secret:
        raise HTTPException(status_code=400, detail="MFA not configured")

    try:
        # A code is accepted once per user: a replay is a wrong code (BE-26).
        accepted = await verify_totp_once(user, body.code)
    except (ValueError, MfaConfigError):
        raise HTTPException(status_code=503, detail="MFA configuration error — contact support")
    except SQLAlchemyError as exc:
        raise _attempt_store_unavailable() from exc
    if not accepted:
        await _second_factor_failed(
            session_factory,
            request=request,
            jti=challenge_jti,
            user_id=user.id,
            user_email=user.email,
            user_org_id=user.org_id,
        )
        raise HTTPException(status_code=401, detail="Invalid TOTP code")
    await _second_factor_passed(user.id, challenge_jti)
    await _finish_google_link(db, session_factory, request=request, user=user, google_sub=google_sub)

    tokens = await _issue_tokens(user, response, db)
    await db.commit()  # The Google link, if any. Before the audit, which has an FK to the row.
    await _record_login_success(
        session_factory, user=user, request=request, method="mfa_totp"
    )
    return tokens


@router.post("/mfa/recovery", response_model=TokenResponse)
@limiter.limit("10/minute")
async def mfa_recovery(
    request: Request,
    body: MfaRecoveryRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Use a recovery code during login to complete authentication."""
    await _require_session_store()
    user, challenge_jti, google_sub = await _resolve_mfa_user(body.mfa_token, db)

    if not user.recovery_codes:
        raise HTTPException(status_code=400, detail="No recovery codes available")
    # Scalars for the failure path: a lost race rolls the session back.
    user_id, user_email, user_org_id = user.id, user.email, user.org_id

    # Remove the used code with a compare-and-swap on the stored list, so
    # two concurrent requests carrying one code cannot both get a session
    # (BE-21). Architect P1 finding on PR #306: hold the commit until AFTER
    # the store-backed session-issue inside ``_issue_tokens`` succeeds.
    # Otherwise a store 503 would consume the recovery code (durable side
    # effect on a tiny finite pool) without giving the user a session,
    # forcing them to burn another code on retry.
    if not await consume_recovery_code(db, user, body.code):
        await _second_factor_failed(
            session_factory,
            request=request,
            jti=challenge_jti,
            user_id=user_id,
            user_email=user_email,
            user_org_id=user_org_id,
        )
        raise HTTPException(status_code=401, detail="Invalid recovery code")
    await _second_factor_passed(user_id, challenge_jti)
    await _finish_google_link(db, session_factory, request=request, user=user, google_sub=google_sub)

    tokens = await _issue_tokens(user, response, db)
    await db.commit()
    await _record_login_success(
        session_factory, user=user, request=request, method="mfa_recovery"
    )
    return tokens


@router.post("/mfa/email-code")
@limiter.limit("3/minute")
async def mfa_email_code(
    request: Request,
    body: MfaEmailCodeRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Send a one-time code to the user's email as MFA fallback."""
    user, _jti, _google_sub = await _resolve_mfa_user(body.mfa_token, db)
    _require_email_fallback(user)

    # Generate 6-digit numeric code
    code = f"{secrets.randbelow(1000000):06d}"

    # Stateless until verify: the verify path records the jti in used_tokens
    # on first use, so a replay is a duplicate key (pentest L1).
    email_token, _jti = create_mfa_email_token(user.id, code)

    background_tasks.add_task(send_mfa_email_code, user.email, code)

    # Return the email token — frontend stores it to verify later
    return {"detail": "Code sent", "email_token": email_token}


@router.post("/mfa/email-verify", response_model=TokenResponse)
@limiter.limit("10/minute")
async def mfa_email_verify(
    request: Request,
    body: MfaEmailVerifyRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Verify an email-based MFA code to complete authentication."""
    await _require_session_store()
    user, challenge_jti, google_sub = await _resolve_mfa_user(body.mfa_token, db)
    # Checked again here: a code mailed before the fallback was turned off
    # must not complete a sign-in after it (BE-03).
    _require_email_fallback(user)

    # Validate the email_token and extract the code HMAC
    email_payload = decode_token(body.email_token)
    if email_payload is None or email_payload.get("type") != "mfa_email":
        raise HTTPException(status_code=401, detail="Invalid or expired email code")

    # Ensure the email token belongs to the same user
    if int(email_payload["sub"]) != user.id:
        raise HTTPException(status_code=401, detail="Invalid or expired email code")

    # Legacy tokens (pre-jti) are rejected so users re-request under the
    # single-use flow.
    jti = email_payload.get("jti")
    if jti is None:
        raise HTTPException(status_code=401, detail="Invalid or expired email code")

    # Verify the code matches using HMAC (keyed hash, not brute-forceable).
    # Must happen BEFORE consuming the nonce — otherwise a typo burns the
    # token and forces a resend (one-attempt-only regression).
    expected_hmac = mfa_email_code_hmac(body.code)
    if not _hmac.compare_digest(expected_hmac, email_payload.get("code_hmac", "")):
        await _second_factor_failed(
            session_factory,
            request=request,
            jti=challenge_jti,
            user_id=user.id,
            user_email=user.email,
            user_org_id=user.org_id,
        )
        raise HTTPException(status_code=401, detail="Invalid code")

    # Only consume the jti after the code is proven valid: the first use
    # records it, a replay hits the duplicate key -> 401. The row outlives
    # the token's own expiry. Rate limit (10/min) backs this up.
    try:
        first_use = await state_db.claim_token(
            "mfa_email", jti, MFA_EMAIL_TOKEN_TTL_SECONDS + 60
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="MFA email flow temporarily unavailable",
        ) from exc
    if not first_use:
        raise HTTPException(status_code=401, detail="Invalid or expired email code")
    await _second_factor_passed(user.id, challenge_jti)
    await _finish_google_link(db, session_factory, request=request, user=user, google_sub=google_sub)

    tokens = await _issue_tokens(user, response, db)
    await db.commit()  # The Google link, if any. Before the audit, which has an FK to the row.
    await _record_login_success(
        session_factory, user=user, request=request, method="mfa_email"
    )
    return tokens


# ── Google SSO ───────────────────────────────────────────────────────────────


def _safe_avatar_url(url: str | None) -> str | None:
    """Accept a Google avatar URL only if it fits the column.

    Google profile pictures routinely run 900+ chars and the column is
    sized for AVATAR_URL_MAX_LENGTH, but outlier URLs do exist in the
    wild. Dropping to None on overflow keeps the commit from crashing and
    lets the user upload their own avatar later via profile edit — strictly
    better than storing a truncated, broken URL. Sharing the cap with the
    ProfileUpdate schema means a client can also round-trip whatever we
    stored through PUT /users/me without hitting a 422.
    """
    if not url:
        return None
    if len(url) > AVATAR_URL_MAX_LENGTH:
        return None
    return url


def _validate_google_config() -> None:
    """Raise 501 if Google SSO is not fully configured."""
    if not app_settings.google_client_id or not app_settings.google_client_secret:
        raise HTTPException(status_code=501, detail="Google SSO not configured")


@router.get("/google")
@limiter.limit("60/minute")
async def google_login(request: Request, response: Response):
    """Redirect to Google OAuth consent screen.

    ``request`` is unused by the body and present only because slowapi
    resolves the rate-limit key from a ``Request`` in the wrapped
    signature; without it the decorator raises at call time, not at
    import time.
    """
    _validate_google_config()

    # Generate a CSRF state token and store it in an httpOnly cookie. NOT
    # a signed one -- the value is a bare random nonce, so the callback's
    # state check proves only that the two halves of one round trip agree,
    # never that the caller started at our /google (TBD-353; the comment
    # here used to call the cookie "signed", which was false).
    #
    # The 30-minute TTL covers the user dwelling on Google's "Choose an
    # account" dialog. The previous 10-min budget produced a hard 400 at
    # the callback when users hesitated for ~11 min, which DO App Platform
    # then wrapped in its generic "Error / check logs" page.
    state = secrets.token_urlsafe(32)
    response.set_cookie(
        key="oauth_state",
        value=state,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=1800,  # 30 minutes
        path="/api/v1/auth/google",
    )
    # FE-02. A second random value, kept by the page that started the flow
    # (sessionStorage, from this response body) and echoed back by the
    # callback in the success fragment from this httpOnly cookie. The
    # callback page refuses a fragment whose nonce its own tab did not
    # store, so a link that plants someone else's token is turned away.
    nonce = secrets.token_urlsafe(16)
    response.set_cookie(
        key=SSO_NONCE_COOKIE,
        value=nonce,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=1800,
        path="/api/v1/auth/google",
    )

    params = {
        "client_id": app_settings.google_client_id,
        "redirect_uri": f"{app_settings.app_url}/api/v1/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "prompt": "select_account",
        "state": state,
    }
    return {
        "redirect_url": f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}",
        "nonce": nonce,
    }


@router.get("/google/callback")
@limiter.limit("60/minute")
async def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    oauth_state: str | None = Cookie(default=None),
    oauth_nonce: str | None = Cookie(default=None),
):
    """Handle Google OAuth callback — exchange code for tokens, create or login user.

    IMPORTANT: this handler returns a RedirectResponse directly, so all cookie
    writes (set_cookie / delete_cookie) MUST be applied to the returned response
    object. FastAPI does not merge cookies set on an injected Response parameter
    into a directly-returned Response — they would be silently dropped, which
    is what previously broke the refresh-cookie round-trip for SSO logins.

    ``code`` and ``state`` are typed Optional because Google calls us back
    without a ``code`` in two important cases: (1) the user clicked
    Cancel/Back on the consent screen (``?error=access_denied``), and
    (2) any other provider-side failure (``?error=server_error`` etc.).
    Declaring them required would 422 before we reach the friendly
    redirect, leaving the user staring at App Platform's generic error
    page instead of /login with banner copy.
    """
    # _validate_google_config stays a 501 raise rather than a redirect:
    # missing client_id/client_secret is operator misconfiguration, not
    # a user-recoverable retry. Surfacing it as the real status preserves
    # the alert-worthy signal in DO logs / dashboards.
    _validate_google_config()

    # TBD-353. One state check, evaluated ONCE and consulted by every
    # audit write below. The branch ORDER is deliberately unchanged --
    # only the audit writes are conditioned. Reordering would change what
    # the user sees: a cancelled consent arriving with a nuked cookie
    # would fall through to the state branch and render
    # ``?sso_error=state`` instead of ``?sso_error=cancelled``.
    state_ok = _oauth_state_matches(oauth_state, state)

    # ── Provider-side failure branch ─────────────────────────────────
    # If Google attached ``?error=...`` (the standard OAuth2 error
    # response), the user-facing flow already failed at the consent
    # screen. There is no code to exchange. Skip state validation
    # entirely (we want a friendly message even if the cookie also
    # got nuked) and route to /login with the matching banner code.
    if error is not None:
        google_reason = "cancelled" if error == "access_denied" else "provider_error"
        if state_ok:
            await _record_google_callback_failure(
                session_factory,
                request=request,
                reason=google_reason,
                detail_extra={
                    "google_error": error,
                    "google_error_description": error_description,
                },
            )
        else:
            _log_unverified_callback(
                request, reason=google_reason, state_ok=state_ok
            )
        return _google_error_redirect(google_reason)

    # Malformed callback: neither a code nor an error. Surface to the
    # user as ``token`` so the existing banner copy covers it, but
    # audit the specific reason (``missing_code``) so ops can tell it
    # apart from a real token exchange failure.
    if code is None:
        if state_ok:
            await _record_google_callback_failure(
                session_factory, request=request, reason="missing_code"
            )
        else:
            _log_unverified_callback(
                request, reason="missing_code", state_ok=state_ok
            )
        return _google_error_redirect("token")

    # Validate CSRF state. The cookie miss case is the common one in
    # production — DO App Platform was wrapping the 400 in its generic
    # "Error / check logs" splash, so users saw a broken-app screen
    # instead of "your sign-in expired, try again". Redirect to /login
    # with ?sso_error=state so the frontend can render the right copy.
    if not state_ok:
        # ⚠ No audit row here, deliberately, and this is the load-bearing
        # half of TBD-353 rather than an afterthought. Conditioning only
        # the two branches above would MOVE the anonymous-write primitive
        # rather than remove it: a caller who omits the cookie simply
        # falls through to here and gets an identical unbounded row.
        # Nothing is lost -- ``reason="state"`` is reachable ONLY when the
        # check fails, so that row was anonymous by construction.
        #
        # ⚠ ``state_ok`` is passed rather than hardcoded ``False`` so this
        # site cannot drift into mislabelling itself if the branch ever
        # moves. On ``google_callback`` there is no path past the check
        # that suppresses a row, so this logger only ever emits
        # ``unverified_state`` here.
        _log_unverified_callback(request, reason="state", state_ok=state_ok)
        return _google_error_redirect("state")

    # Exchange authorization code for tokens.
    #
    # One *absolute* deadline shared by both awaited HTTP calls is what
    # makes the bound aggregate: GOOGLE_OAUTH_TIMEOUT caps each phase of
    # each call, but nothing caps their sum, so a drip-feeding provider
    # holds this handler open far past any per-phase budget.
    #
    # Only the two network awaits sit inside the bounded blocks. The
    # non-200 branches, the audit writes, the redirects and the client's
    # own aclose() stay outside, deliberately: a slow non-200 arriving
    # near the deadline would otherwise be cancelled mid-audit and
    # rewritten into reason="timeout" — corrupting the forensic signal
    # exactly during the incident it exists to diagnose, and in some
    # interleavings writing two audit rows for one request.
    #
    # Excluding a region from cancellation does not exclude it from the
    # budget, but every audit write below is immediately followed by a
    # return, so no bounded block is ever entered after one.
    deadline = asyncio.get_running_loop().time() + GOOGLE_OAUTH_TOTAL_TIMEOUT_S
    progress = {"phase": "start"}
    try:
        async with httpx.AsyncClient(timeout=GOOGLE_OAUTH_TIMEOUT) as client:
            async with asyncio.timeout_at(deadline):
                token_resp = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "code": code,
                        "client_id": app_settings.google_client_id,
                        "client_secret": app_settings.google_client_secret,
                        "redirect_uri": f"{app_settings.app_url}/api/v1/auth/google/callback",
                        "grant_type": "authorization_code",
                    },
                )
            if token_resp.status_code != 200:
                await _record_google_callback_failure(
                    session_factory, request=request, reason="token"
                )
                return _google_error_redirect("token")
            # A 200 is not a contract. Validate the body's shape before
            # any reader assumes it, and branch with an ``if`` rather
            # than an ``except``: the audit-and-return below is the same
            # shape as the non-200 branch just above, and adding no new
            # ``except`` clause keeps this ``try``'s caught set exactly
            # what it was.
            #
            # ``access_token`` is hoisted out of the bounded block on
            # purpose. It used to be evaluated as an argument expression
            # to the bounded ``client.get`` below -- the only
            # non-transport-raising expression inside any bounded block
            # at either site. After the hoist those blocks can raise
            # only a transport error or TimeoutError, which is the
            # invariant the aggregate bound was specified with.
            tokens = _google_json_object(token_resp)
            access_token = tokens.get("access_token") if tokens is not None else None
            if (
                not isinstance(access_token, str)
                or not access_token
                or not access_token.isascii()
            ):
                body_detail = _google_token_body_detail(tokens)
                # Ungated: after this guard the failure is a quiet 307
                # rather than a 5xx stack trace, so without the warning
                # the fix would be a net loss of production visibility.
                _LOGGER.warning(
                    "auth.google.callback.invalid_payload",
                    extra={
                        "flow": "login",
                        "phase": "token",
                        **logs.safe_extra(body_detail),
                    },
                )
                await _record_google_callback_failure(
                    session_factory,
                    request=request,
                    reason="token_payload",
                    detail_extra=body_detail,
                )
                return _google_error_redirect("token")
            progress["phase"] = "token_ok"

            # Get user info from Google
            async with asyncio.timeout_at(deadline):
                userinfo_resp = await client.get(
                    "https://www.googleapis.com/oauth2/v2/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            if userinfo_resp.status_code != 200:
                await _record_google_callback_failure(
                    session_factory, request=request, reason="userinfo"
                )
                return _google_error_redirect("userinfo")
            # No ``google_error`` on this branch: the userinfo body has
            # no RFC error contract to read one from, and it does carry
            # PII.
            google_user = _google_json_object(userinfo_resp)
            if google_user is None:
                _LOGGER.warning(
                    "auth.google.callback.invalid_payload",
                    extra={
                        "flow": "login",
                        "phase": "userinfo",
                        "body": "not_object",
                    },
                )
                await _record_google_callback_failure(
                    session_factory,
                    request=request,
                    reason="userinfo_payload",
                    detail_extra={"body": "not_object"},
                )
                return _google_error_redirect("userinfo")
    except TimeoutError:
        # Exactly one name, and never a tuple with httpx.HTTPError.
        # asyncio.TimeoutError *is* builtin TimeoutError, and none of
        # httpx's own timeout classes derive from it, so this clause
        # cannot steal a per-phase httpx timeout — those keep landing
        # below with reason "token".
        #
        # Ungated: _log_google_callback_phase is gated on
        # AUTH_DEBUG_LOGGING (off in production) and its closure is
        # defined after this try/except, so a wedged exchange produces
        # total silence today.
        #
        # Fields are passed FLAT, not under ``extra=``: ``_LOGGER`` is a
        # log stdlib BoundLogger, which treats ``extra`` as an
        # ordinary key and renders it as a nested object, so a log filter
        # on ``flow:"login"`` would not match. Same shape as
        # ``_log_google_callback_phase``'s ``**detail``.
        _LOGGER.warning(
            "auth.google.callback.exchange_timeout",
            extra={
                "timeout_s": GOOGLE_OAUTH_TOTAL_TIMEOUT_S,
                "flow": "login",
                "last_phase": progress["phase"],
            },
        )
        # Audit "timeout" but redirect as "token": "Google rejected the
        # code" and "Google never answered" need different operator
        # remediations, while the existing banner copy is already right
        # for both. Same split the missing_code branch above uses.
        await _record_google_callback_failure(
            session_factory,
            request=request,
            reason="timeout",
            detail_extra={"last_phase": progress["phase"]},
        )
        return _google_error_redirect("token")
    except httpx.HTTPError:
        await _record_google_callback_failure(
            session_factory, request=request, reason="token"
        )
        return _google_error_redirect("token")

    # ── Post-userinfo breadcrumbs (2026-05-19 hang diagnosis) ────────
    # Emit one gated log line per phase from here to the redirect so
    # a future hang pins the exact stuck await (the last phase before
    # silence). ``_phase`` reports the per-step duration; the clock resets
    # each call. All gated behind AUTH_DEBUG_LOGGING, so this is free in
    # normal production operation.
    _phase_marker = {"t": time.monotonic()}

    def _phase(name: str, extra: dict | None = None) -> None:
        now = time.monotonic()
        _log_google_callback_phase(
            name, duration_ms=(now - _phase_marker["t"]) * 1000, extra=extra
        )
        _phase_marker["t"] = now

    _phase("userinfo_ok")

    # ``_google_str_field``, not ``.get(key, "")``: the shape guard
    # above proves this is a dict and nothing about what is in it, and
    # every read from here down is on the main line, past the last
    # ``except``. See the helper.
    email = normalize_email(_google_str_field(google_user, "email"))
    if not email:
        await _record_google_callback_failure(
            session_factory, request=request, reason="no_email"
        )
        return _google_error_redirect("no_email")

    # Only trust Google's verification flag if it's explicitly present.
    # The userinfo payload may expose this as either `verified_email`
    # (OAuth2 v2 endpoint) or `email_verified` (OIDC userinfo) — accept
    # both, default to False otherwise.
    raw = google_user.get("verified_email")
    if raw is None:
        raw = google_user.get("email_verified", False)
    google_verified = bool(raw)
    if not google_verified:
        # Refuse SSO for unverified Google accounts. Prevents an attacker
        # who created an unverified Google account at the victim's email
        # from silently merging with an existing password-based user, and
        # prevents new registrations under unverified addresses.
        await _record_google_callback_failure(
            session_factory,
            request=request,
            reason="unverified",
            actor_email=email,
        )
        return _google_error_redirect("unverified")
    first_name = _google_str_field(google_user, "given_name")
    last_name = _google_str_field(google_user, "family_name")
    subject = _google_subject(google_user)
    if subject is None:
        # Without the id we cannot tell which Google account this is.
        await _record_google_callback_failure(
            session_factory, request=request, reason="no_subject", actor_email=email
        )
        return _google_error_redirect("userinfo")

    user = await _find_google_user(db, subject, email)
    _phase("db_user_lookup_ok")

    failure_reason = _google_sign_in_refusal(user, subject, email)
    setup_candidate = failure_reason is None and user is None and await _is_first_user_setup(db)
    if setup_candidate and not _setup_token_exempt():
        return _google_error_redirect("setup_required")

    async with AsyncExitStack() as bootstrap:
        if setup_candidate:
            db = await bootstrap.enter_async_context(_bootstrap_lock(db))
            # Another setup might have created this account while we waited.
            user = await _find_google_user(db, subject, email)
            failure_reason = _google_sign_in_refusal(user, subject, email)

        # First sign-in of an existing user: link the id once. With MFA on, the
        # link waits for the second factor: the challenge below carries the id.
        needs_link = failure_reason is None and user is not None and user.google_sub is None
        if needs_link and not user.mfa_enabled and not await _link_google_sub(db, user, subject):
            failure_reason = "account_mismatch"
        if failure_reason:
            await db.rollback()
            await bootstrap.aclose()  # The refusal audit uses a separate session.
            await _record_google_callback_failure(
                session_factory,
                request=request,
                reason=failure_reason,
                actor_email=email,
            )
            return _google_error_redirect(failure_reason)

        # Track whether this callback created a new local user. The flag
        # drives two downstream effects: an audit row distinct from the
        # login-success row, and a fragment-only signal to the frontend
        # so it can show the first-run privacy disclosure surface before
        # the standard onboarding wizard.
        created_user = False
        # TBD-365: bound on EVERY path. `created_user = True` is set only in the
        # `else:` branch that also assigns this, so the guards coincide BY
        # CONSTRUCTION, not by luck — this default is what makes a future refactor
        # that moves the read safe rather than a NameError.
        #
        # ⚠ It does not fail closed, and could not: the read sits after
        # `db.commit()` and after the session is issued, so a NameError there would
        # leave the user durably created WITH the flag and a live session, and
        # return a 500. What actually catches a moved READ is the two-way audit
        # invariant (a stale False against a True read off the row). A moved WRITE
        # is invisible to that invariant — both values agree — and is caught
        # instead by the cold-install SSO fence.
        sso_first_user_setup = False

        if user:
            # Existing user — login
            # google_verified is guaranteed True by the guard above.
            mutated = False
            if not user.email_verified:
                user.email_verified = True
                # TBD-651: Google proved control of the email, but nobody proved
                # the stored password belongs to that person (a pre-account
                # attacker may have registered it). Discard it, as the new-user
                # branch does. No credential other than the password can exist on an
                # unverified row (login 403s it); attacker-chosen username, profile
                # and org name can survive.
                user.password_hash = await run_bcrypt(hash_password, secrets.token_urlsafe(32))
                user.password_set = False
                mutated = True
            # Backfill profile fields from Google only when ours are empty so
            # we never overwrite values the user has edited themselves. Useful
            # when a password-registered user later links via Google and our
            # side never had the name/avatar populated.
            if not user.first_name and first_name:
                user.first_name = first_name
                mutated = True
            if not user.last_name and last_name:
                user.last_name = last_name
                mutated = True
            # A wrong-typed picture is the one that mutates ORM state before
            # it fails: a dict has a ``len()`` of 1, so it passes
            # ``_safe_avatar_url`` unchanged, is assigned here, and dies at
            # ``commit``.
            picture = _safe_avatar_url(_google_str_field(google_user, "picture"))
            if not user.avatar_url and picture:
                user.avatar_url = picture
                mutated = True
            if mutated:
                await db.commit()
        else:
            created_user = True
            # New user — register with Google profile
            if setup_candidate:
                sso_first_user_setup = await _is_first_user_setup(db)

            base_username = _suggest_username(first_name, last_name, email)
            username = await _find_available_username(db, base_username)

            org = await _create_org_with_defaults(db, None, username=username)

            user = User(
                org_id=org.id,
                username=username,
                email=email,
                google_sub=subject,
                first_name=first_name,
                last_name=last_name,
                avatar_url=_safe_avatar_url(_google_str_field(google_user, "picture")),
                password_hash=await run_bcrypt(hash_password, secrets.token_urlsafe(32)),
                email_verified=True,  # guaranteed by the verified_email guard
                role=Role.OWNER,
                is_superadmin=sso_first_user_setup,
                is_founder=True,
                # SSO users get a random unguessable hash they cannot use to
                # sign in with. Flag the row so the change-password endpoint
                # accepts a first-time set without `current_password` and so
                # the email-change endpoint takes the step-up path. Flips
                # back to True the moment they set a real password.
                password_set=False,
            )
            db.add(user)
            # Architect P1 finding on PR #306: do NOT commit yet. The session store
            # session write below must succeed BEFORE we commit the new
            # user + trial, otherwise a session store 503 leaves the user durably
            # created without a session — the next Google SSO retry would
            # treat them as existing and skip the ``created_user=true``
            # first-run disclosure branch entirely.
            await db.flush()
            await db.refresh(user)

            # Create trial subscription for the new org (same as register).
            # Still no commit — single transaction across user, trial, and
            # session store session-issue. Flush only so ``Subscription.id`` is
            # populated for the audit row that follows.
            await subscription_service.create_trial(db, org.id)
            await db.flush()

        _phase("user_prepare_ok")

        # Issue tokens (or MFA challenge if enabled)
        await db.refresh(user, ["organization"])
        await wait_out_cutoff(user)  # BE-04, as in ``login``

        if user.mfa_enabled:
            mfa_token = create_mfa_challenge_token(
                user.id, google_sub=subject if needs_link else None
            )
            # FE-03. The challenge rides in the callback page's FRAGMENT, never a
            # query string: a fragment is not sent to any server, so it stays out
            # of access logs, Referer headers and the CSP report sink. The page
            # checks the nonce (FE-02) and hands the challenge to /mfa-verify
            # through sessionStorage, as the password login does.
            resp = RedirectResponse(
                url=(
                    f"{app_settings.app_url}/auth/google/callback"
                    f"#mfa_token={mfa_token}{_sso_nonce_param(oauth_nonce)}"
                ),
                status_code=302,
            )
            resp.delete_cookie("oauth_state", path="/api/v1/auth/google")
            resp.delete_cookie(SSO_NONCE_COOKIE, path="/api/v1/auth/google")
            return resp

        access_token = create_access_token(user.id, user.org_id, user.role.value)
        # PR 2: write the session family row BEFORE
        # set_cookie. Fails closed (503) on unreachable session store.
        #
        # 2026-05-18 session-stability refactor: resolve the per-org TTL
        # so the Google-SSO branch lands the same cookie / JWT / session store
        # TTL as the password-login branch.
        ttl_seconds = await get_org_session_ttl_seconds(db, user.org_id)
        _phase("ttl_resolved")
        refresh_token, _jti, _sid = await _issue_refresh_session(
            user.id, ttl_seconds=ttl_seconds
        )
        _phase("session_issue_ok")

        # Architect P1 finding on PR #306: on the new-user branch above we
        # switched ``db.commit()`` to ``db.flush()`` so the user + trial
        # creation only land in the database AFTER session store has accepted the
        # session. A session store 503 above would have raised before reaching
        # here, rolling back the entire transaction; the next Google SSO
        # retry would correctly see no existing user and re-enter the
        # ``created_user=true`` first-run disclosure branch. Now that
        # ``_issue_refresh_session`` has succeeded, commit the user +
        # trial so they survive past this handler.
        #
        # The existing-user branch already committed any profile change
        # earlier; for it, this commits a first Google link, if any.
        await db.commit()
        _phase("db_commit_ok")

    # Redirect to frontend with the access token in the URL fragment. The
    # fragment stays client-side (not sent to servers, not logged), while
    # the refresh token is set as an HttpOnly cookie so apiFetch can use
    # it on /auth/refresh. Both cookies MUST be set on this returned
    # response — see the handler docstring for the FastAPI caveat.
    #
    # On the new-user branch we append `&created_user=true` AFTER the
    # token in the fragment. The frontend callback page parses the
    # fragment, hands the token to apiFetch, and uses the flag to
    # stash a sessionStorage marker that triggers the first-run
    # privacy disclosure step at the start of the onboarding wizard.
    # The flag rides on the fragment (never the query string) so it
    # is not surfaced in Referer headers or server access logs, on
    # the same privacy posture as the token itself.
    fragment = f"token={access_token}"
    if created_user:
        fragment = f"{fragment}&created_user=true"
    fragment += _sso_nonce_param(oauth_nonce)  # FE-02
    resp = RedirectResponse(
        url=f"{app_settings.app_url}/auth/google/callback#{fragment}",
        status_code=302,
    )
    resp.delete_cookie("oauth_state", path="/api/v1/auth/google")
    resp.delete_cookie(SSO_NONCE_COOKIE, path="/api/v1/auth/google")
    resp.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=ttl_seconds,
        path="/",
    )
    _clear_legacy_refresh_cookie(resp)
    _phase("redirect_built")
    if created_user:
        # Distinct audit event for the "we just created a local user
        # from a Google identity" branch. Sits alongside the
        # `user.login.success` event (still emitted below) so existing
        # login analytics keep working unchanged, while ops/admin can
        # filter on `auth.google.callback.created_user` for the
        # account-creation slice (first-run disclosure rollout, growth
        # metrics, abuse triage). No token values are persisted —
        # only the user id / email / request id, matching the
        # _record_login_success privacy posture.
        await _record_google_callback_created_user(
            session_factory,
            user=user,
            request=request,
            is_first_user=sso_first_user_setup,
            granted_superadmin=bool(user.is_superadmin),
            email_verified_on_create=bool(user.email_verified),
        )
    await _record_login_success(
        session_factory, user=user, request=request, method="google_sso"
    )
    _phase("audit_ok")
    return resp


# ── SSO Step-Up (L1.7, scoped to one action since TBD-390) ────────────────
#
# SSO users without a password (`password_set=False`) cannot satisfy the
# re-auth gates the password branch enforces. Rather than trust the session
# alone (a session compromise would become permanent account takeover), we
# require a fresh round-trip through Google: the frontend initiates with the
# ACTION it needs (`app.auth.stepup.STEPUP_ACTIONS`), Google consents, and the
# callback writes a 5-minute single-use proof for that one action onto the
# `users` row. Only that action's consumer accepts it (`app.auth.stepup`).
#
# Cookie path is scoped to /api/v1/auth/sso-stepup so it never collides
# with the main Google login `oauth_state` cookie at /api/v1/auth/google.


@router.post(
    "/sso-stepup/initiate",
    # TBD-346: the ISSUER of the step-up proof must be at least as protected as
    # the actions it authorizes. Every consumer of ``stepup_token`` is already
    # interactive-only (``users.py`` update_profile / change_password,
    # ``api_tokens.py`` mint_token), so before this a PAT could reach the one
    # link of the chain that was not gated.
    #
    # ⚠ That was NOT an escalation and the PR body should not claim it was: a
    # PAT holder gets back a consent URL string, and converting it to a token
    # needs BOTH a Google consent bound to the user's linked Google account id
    # (the verified email when none is stored) AND the
    # matching ``oauth_state`` cookie -- which lands on the caller's own
    # response, not the victim's browser. Those fail closed in opposite
    # directions for an attacker and for a phished victim. The reason to gate
    # it is that ``test_interactive_session_enumeration`` claims to enumerate
    # this surface COMPLETELY, and the claim was false while the issuer was
    # missing; the day the callback's account or cookie binding is loosened,
    # this becomes the load-bearing path.
    dependencies=[Depends(require_interactive_session), Depends(load_rate_limit_overrides)],
)
# Matches the 10/hour on the mint this proof feeds (``api_tokens.mint_token``)
# and sits above the 5/hour on the two ``users.py`` consumers: an issuer must
# not be looser than its loosest consumer. Per-IP, like every limit in this app
# -- slowapi binds one ``key_func`` per Limiter and there is no per-user bucket
# anywhere. A shared NAT therefore shares the bucket, which is the same cost
# already accepted on the tighter 5/hour credential-change endpoints.
@limiter.limit(dynamic_limit("auth.sso_stepup_initiate", "10/hour"))
async def sso_stepup_initiate(
    request: Request,
    response: Response,
    body: StepUpInitiateRequest,
    current_user: User = Depends(get_current_user),
):
    """Begin a Google step-up flow for the signed-in user, for ONE action.

    Returns the Google consent URL the frontend should navigate to.
    The state cookie embeds the `current_user.id` so the callback can
    verify the same user finished the round-trip and reject any state
    coming back to a different session. State also encodes the action
    (an exact `STEPUP_ACTIONS` key, else 422), which fixes both the proof's
    scope and the page the callback returns to: no open redirect.
    """
    _validate_google_config()

    if body.action not in STEPUP_ACTIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Unknown step-up action",
        )

    nonce = secrets.token_urlsafe(32)
    state = f"stepup:{current_user.id}:{nonce}:{body.action}"
    response.set_cookie(
        key="oauth_state",
        value=state,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=1800,  # 30 minutes — matches /google login TTL so a slow
                      # consent screen never trips the CSRF cookie miss.
        path="/api/v1/auth/sso-stepup",
    )

    params = {
        "client_id": app_settings.google_client_id,
        "redirect_uri": f"{app_settings.app_url}/api/v1/auth/sso-stepup/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
        "state": state,
    }
    return {"redirect_url": f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"}


@router.get("/sso-stepup/callback")
@limiter.limit("60/hour")
async def sso_stepup_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    oauth_state: str | None = Cookie(default=None),
):
    """Finalize a Google step-up. Issues a 5-minute single-use proof.

    Browser-driven redirect from Google: no Authorization header is
    present, so this endpoint cannot use `get_current_user`. Identity
    is bound through the state-cookie + state-string round trip
    (same pattern as the SSO login `google_callback`):

      - state cookie matches the URL `state` (CSRF)
      - state is shaped `stepup:{user_id}:{nonce}:{action}`; `user_id` is
        the target user (looked up directly from the DB) and `action` must
        be a `STEPUP_ACTIONS` key
      - the Google account that completed the consent is the one linked to
        that user, or has the same verified email when none is linked yet
        (no swapping accounts at the consent screen)

    On success, writes a proof scoped to `action` + 5min expiry onto the
    `users` row (``issue_stepup``) and redirects to the action's page with
    the bare token in the URL fragment. Like the SSO login flow, fragments stay client-side
    (not sent to servers, not in access logs).

    ``code`` and ``state`` are typed Optional so the user-cancelled
    consent (``?error=access_denied``) and other provider-side error
    branches reach our friendly redirect instead of FastAPI's 422.
    """
    # Same rationale as in google_callback: a missing client_id/secret
    # is operator misconfiguration, not user-recoverable. Keep as a 501.
    _validate_google_config()

    # Pre-parse the action's page so we can redirect to the right page
    # even when state itself is broken. Falls back to /settings when the
    # shape doesn't parse or slot 3 is not an action.
    def _resolve_return_path(raw_state: str | None) -> str:
        parts = (raw_state or "").split(":")
        if len(parts) == 4:
            return STEPUP_ACTIONS.get(parts[3], "/settings")
        return "/settings"

    # TBD-353: one state check, consulted by every audit write below.
    # Branch order unchanged; only the writes are conditioned.
    state_ok = _oauth_state_matches(oauth_state, state)

    async def _stepup_failure(
        reason: str,
        *,
        ui_code: str | None = None,
        actor_email: str | None = None,
        detail_extra: dict[str, Any] | None = None,
        audit: bool = True,
    ) -> RedirectResponse:
        """Record the audit row and build the friendly redirect.

        ``audit=False`` (TBD-353) keeps the redirect and the cookie
        deletion but drops the ``audit_events`` row, emitting a log
        line in its place. It is passed on two DIFFERENT kinds of path
        and the distinction matters:

        * the ``state`` did not round-trip -- indistinguishable from a
          forged GET, so the row carries no forensic value and is the
          anonymous-write primitive the ticket exists to remove. Logged
          as ``auth.oauth.callback.unverified_state``;
        * the ``state`` DID round-trip but its payload is junk (the four
          branches between the shape parse and the ``User`` lookup).
          Still anonymous -- ``oauth_state`` is an unsigned nonce, so a
          caller supplies both halves -- but NOT drive-by noise. Logged
          as ``auth.oauth.callback.invalid_state_payload`` so the
          user-id sweep stays alertable.

        ⚠ The docstring used to claim ``audit=False`` was used only on
        the first kind. It never was: the four branches below the state
        check take it too, and mislabelling them as forged traffic is
        what the two event names now fix.

        ``ui_code`` defaults to ``reason`` and only differs when the
        audit needs a precise cause the frontend has no copy for (e.g.
        ``timeout``), in which case the redirect reuses an existing
        banner code. Routing that case through here rather than
        building the redirect inline keeps the ``_resolve_return_path``
        target and the ``oauth_state`` cookie deletion. The deletion is
        hygiene, not a retry fix: ``sso_stepup_initiate`` re-issues the
        cookie at the same name and path on every attempt, so a stale
        one is overwritten. It is kept because a single-use CSRF nonce
        should not outlive the exchange it authorised.
        """
        return_path = _resolve_return_path(state)
        if audit:
            await _record_google_callback_failure(
                session_factory,
                request=request,
                reason=reason,
                actor_email=actor_email,
                event_type="auth.google.sso_stepup.callback.failed",
                detail_extra=detail_extra,
            )
        else:
            # ``state_ok`` comes from the enclosing scope, so the event
            # name is always right for the branch that called us: the
            # mismatch branch is ``unverified_state``, and the four
            # post-check payload branches below are
            # ``invalid_state_payload``. Deriving it here rather than
            # taking it as a parameter is what stops a new suppressed
            # branch from labelling itself wrongly.
            _log_unverified_callback(
                request, reason=reason, state_ok=state_ok
            )
        resp = RedirectResponse(
            url=f"{app_settings.app_url}{return_path}?sso_stepup_error={ui_code or reason}",
            status_code=307,
        )
        resp.delete_cookie("oauth_state", path="/api/v1/auth/sso-stepup")
        return resp

    # ── Provider-side failure branch ─────────────────────────────────
    # Google attached ``?error=...`` — the user cancelled at consent or
    # the provider returned its own error. There is no code to exchange.
    # Surface the friendly redirect regardless of state validity.
    if error is not None:
        stepup_reason = "cancelled" if error == "access_denied" else "provider_error"
        return await _stepup_failure(
            stepup_reason,
            detail_extra={
                "google_error": error,
                "google_error_description": error_description,
            },
            audit=state_ok,
        )

    # Malformed callback: neither a code nor an error. Surface the
    # ``token`` UI code (matches the existing copy) but audit the
    # specific ``missing_code`` reason so ops can tell it apart from a
    # real token-exchange failure. The frontend banner copy only keys
    # off the URL ``sso_stepup_error=token`` value.
    if code is None:
        if state_ok:
            await _record_google_callback_failure(
                session_factory,
                request=request,
                reason="missing_code",
                event_type="auth.google.sso_stepup.callback.failed",
            )
        else:
            _log_unverified_callback(
                request, reason="missing_code", state_ok=state_ok
            )
        return_path = _resolve_return_path(state)
        resp = RedirectResponse(
            url=f"{app_settings.app_url}{return_path}?sso_stepup_error=token",
            status_code=307,
        )
        resp.delete_cookie("oauth_state", path="/api/v1/auth/sso-stepup")
        return resp

    if not state_ok:
        # ⚠ audit=False is the load-bearing half of TBD-353: conditioning
        # only the two branches above would MOVE the anonymous-write
        # primitive here rather than remove it. ``reason="state"`` is
        # reachable ONLY when the check fails, so the row it would write
        # is anonymous by construction and nothing legitimate is lost.
        return await _stepup_failure("state", audit=False)

    # State binds the redemption to a specific user_id chosen at
    # initiate time. Without an Authorization header here, the state
    # cookie + state string round trip is the identity proof. The
    # 4-part shape carries the action chosen at initiate, which scopes the
    # proof and picks the return page (validated against `STEPUP_ACTIONS`,
    # so no open redirect and no pre-TBD-390 return key is honoured).
    #
    # ⚠ Every failure below carries ``audit=False`` for the same reason the
    # mismatch above does, and leaving them auditing would have left the
    # TBD-353 fix half done. ``state_ok`` is a SELF-CONSISTENCY check, not
    # an authentication: ``oauth_state`` is an unsigned nonce, so a caller
    # can set the cookie and the query parameter to the same arbitrary junk
    # and sail past it. Everything from here to the ``user`` lookup is then
    # reachable anonymously and, unlike the token-exchange failures further
    # down, costs the caller no outbound request at all -- a strictly
    # cheaper write primitive than the one the ticket names.
    #
    # Nothing legitimate is lost: ``sso_stepup_initiate`` always mints a
    # well-formed 4-part ``stepup:{user_id}:{nonce}:{action}``, so a
    # shape failure cannot originate from a real flow. The missing-user
    # branch is suppressed for a second reason -- it is the user-id
    # enumeration probe, and auditing it would manufacture exactly the
    # inventory signal the branch exists to withhold.
    #
    # ⚠ Suppressed is NOT unobserved. All four log
    # ``auth.oauth.callback.invalid_state_payload`` (via ``_stepup_failure``
    # reading ``state_ok`` from the enclosing scope), a name distinct from
    # the forged-GET ``unverified_state`` precisely so an operator can alert
    # on the sweep without drowning in drive-by noise. They share
    # ``reason="state"``; the event name, not the reason, is the
    # discriminator. Fenced in
    # ``tests/auth/test_anonymous_audit_bounds.py`` F6.
    parts = state.split(":")
    if len(parts) != 4 or parts[0] != "stepup":
        return await _stepup_failure("state", audit=False)
    try:
        state_user_id = int(parts[1])
    except ValueError:
        return await _stepup_failure("state", audit=False)
    action = parts[3]
    if action not in STEPUP_ACTIONS:
        return await _stepup_failure("state", audit=False)

    user = await db.get(User, state_user_id)
    if user is None:
        # Treat a missing user as a bad state rather than 404, so we
        # don't leak which user_ids exist.
        return await _stepup_failure("state", audit=False)

    # Exchange code → tokens → userinfo, identical shape to /google/callback,
    # including the aggregate bound: one absolute deadline shared by both
    # awaited HTTP calls, wrapping the network awaits only. See the
    # matching comment in google_callback for why the non-200 branches,
    # the audit writes and the client's aclose() stay outside the bound.
    deadline = asyncio.get_running_loop().time() + GOOGLE_OAUTH_TOTAL_TIMEOUT_S
    progress = {"phase": "start"}
    try:
        async with httpx.AsyncClient(timeout=GOOGLE_OAUTH_TIMEOUT) as client:
            async with asyncio.timeout_at(deadline):
                token_resp = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "code": code,
                        "client_id": app_settings.google_client_id,
                        "client_secret": app_settings.google_client_secret,
                        "redirect_uri": f"{app_settings.app_url}/api/v1/auth/sso-stepup/callback",
                        "grant_type": "authorization_code",
                    },
                )
            if token_resp.status_code != 200:
                return await _stepup_failure("token", actor_email=user.email)
            # Same two guards as the login site, same hoist out of the
            # bounded block, same "no new ``except`` clause" property.
            # Routed through ``_stepup_failure`` rather than duplicated:
            # that is what inherits this site's own event_type, its
            # ``_resolve_return_path(state)`` target, its
            # ``/api/v1/auth/sso-stepup`` cookie path and its
            # ``actor_email``. ``ui_code`` must be passed explicitly --
            # ``_stepup_failure`` otherwise derives the redirect code
            # from the audit reason and would emit the unmapped
            # ``token_payload``, degrading to the fallback banner.
            tokens = _google_json_object(token_resp)
            access_token = tokens.get("access_token") if tokens is not None else None
            if (
                not isinstance(access_token, str)
                or not access_token
                or not access_token.isascii()
            ):
                body_detail = _google_token_body_detail(tokens)
                _LOGGER.warning(
                    "auth.google.callback.invalid_payload",
                    extra={
                        "flow": "stepup",
                        "phase": "token",
                        **logs.safe_extra(body_detail),
                    },
                )
                return await _stepup_failure(
                    "token_payload",
                    ui_code="token",
                    actor_email=user.email,
                    detail_extra=body_detail,
                )
            progress["phase"] = "token_ok"

            async with asyncio.timeout_at(deadline):
                userinfo_resp = await client.get(
                    "https://www.googleapis.com/oauth2/v2/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            if userinfo_resp.status_code != 200:
                return await _stepup_failure("userinfo", actor_email=user.email)
            google_user = _google_json_object(userinfo_resp)
            if google_user is None:
                _LOGGER.warning(
                    "auth.google.callback.invalid_payload",
                    extra={
                        "flow": "stepup",
                        "phase": "userinfo",
                        "body": "not_object",
                    },
                )
                return await _stepup_failure(
                    "userinfo_payload",
                    ui_code="userinfo",
                    actor_email=user.email,
                    detail_extra={"body": "not_object"},
                )
    except TimeoutError:
        # Flat fields, not ``extra=`` — see the login site's note.
        _LOGGER.warning(
            "auth.google.callback.exchange_timeout",
            extra={
                "timeout_s": GOOGLE_OAUTH_TOTAL_TIMEOUT_S,
                "flow": "stepup",
                "last_phase": progress["phase"],
            },
        )
        # Audit the precise cause, show the user the existing "token"
        # banner. ``ui_code`` keeps the two apart without duplicating
        # the redirect and its cookie deletion.
        return await _stepup_failure(
            "timeout",
            ui_code="token",
            actor_email=user.email,
            detail_extra={"last_phase": progress["phase"]},
        )
    except httpx.HTTPError:
        return await _stepup_failure("token", actor_email=user.email)

    # ``or ""`` rescued only the falsy spellings — an explicit ``null``
    # — and a list or a number is truthy, so both reached ``.strip()``
    # here on the main line, past the last ``except``. Same helper and
    # same reasoning as the login site.
    google_email = _google_str_field(google_user, "email").strip().lower()
    raw = google_user.get("verified_email")
    if raw is None:
        raw = google_user.get("email_verified", False)
    if not bool(raw):
        return await _stepup_failure("unverified", actor_email=google_email or user.email)
    # The user must complete the step-up with the Google account attached to
    # this account: the linked id when there is one (its email may have changed
    # since), else the same email. Nothing is linked here, only at sign-in.
    if user.google_sub is not None:
        if _google_subject(google_user) != user.google_sub:
            return await _stepup_failure(
                "account_mismatch",
                ui_code="email_mismatch",
                actor_email=google_email or user.email,
            )
    elif not google_email or google_email != user.email.strip().lower():
        # Otherwise this would let an attacker who initiated step-up for
        # someone else's user_id swap the email by consenting on their own
        # Google account.
        return await _stepup_failure("email_mismatch", actor_email=google_email or user.email)

    actor_user_id = user.id
    actor_email = user.email
    token = issue_stepup(user, action)
    await db.commit()

    # After the commit: a success row for a proof that never landed would lie.
    # Detail carries the action only, never the token.
    await audit_service.record_audit_event(
        session_factory,
        event_type="auth.google.sso_stepup.callback.succeeded",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=None,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={"action": action},
    )

    resp = RedirectResponse(
        url=f"{app_settings.app_url}{STEPUP_ACTIONS[action]}#stepup_token={token}",
        status_code=302,
    )
    resp.delete_cookie("oauth_state", path="/api/v1/auth/sso-stepup")
    return resp
