"""Fences for the operator password-reset trigger (TBD-191).

``POST /api/v1/admin/users/{user_id}/password-reset`` mints the same token
``auth.forgot_password`` mints and queues the same mail, at the address on
``users.email`` -- never ``pending_email``. It writes NO user column: the
account's sessions stay valid and only the user, clicking, completes the
reset through the unchanged ``/auth/reset-password``.

⚠ ``send_password_reset_email`` is patched in ``app.routers.admin_users``'s
namespace, not in ``app.services.email_service``: the router binds the name
at import, so patching the service module captures nothing.
"""
from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.api_token import ApiToken
from app.models.audit_event import AuditEvent
from app.models.rate_limit_override import RateLimitOverride
from app.models.user import Organization, Role, User
from app.rate_limit import limiter
from app.routers.admin_users import router as admin_users_router
from app.security import (
    create_access_token,
    decode_token,
    hash_password,
    reset_email_digest,
)
from app.services.api_token_service import hash_api_token
from tests.factories import make_test_app


TARGET_EMAIL = "ada@acme.io"
REASON = "lost access, confirmed by phone"
UTC = timezone.utc


# ── infrastructure ──────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield made
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def reset_limiter():
    """The route carries 10/hour and several tests issue more than one call;
    without a per-test reset the budgets bleed together and 429."""
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def sent_mail(monkeypatch) -> list[tuple[str, str]]:
    """Capture ``send_password_reset_email`` from the ROUTER's namespace."""
    from app.routers import admin_users as admin_users_module

    captured: list[tuple[str, str]] = []

    async def fake_send(to: str, token: str) -> bool:
        captured.append((to, token))
        return True

    monkeypatch.setattr(admin_users_module, "send_password_reset_email", fake_send)
    return captured


async def _seed(
    factory,
    *,
    email: str = TARGET_EMAIL,
    email_verified: bool = True,
    is_active: bool = True,
    is_superadmin: bool = False,
    pending_email: str | None = None,
    username: str = "ada",
    org_name: str = "Acme Co",
) -> tuple[int, int]:
    """Seed one org + one target user. Returns ``(user_id, org_id)``."""
    async with factory() as db:
        org = Organization(name=org_name, billing_cycle_day=1)
        db.add(org)
        await db.flush()
        user = User(
            org_id=org.id,
            username=username,
            email=email,
            password_hash=hash_password("irrelevant"),
            role=Role.OWNER,
            is_superadmin=is_superadmin,
            is_active=is_active,
            email_verified=email_verified,
            pending_email=pending_email,
            password_set=True,
        )
        db.add(user)
        await db.commit()
        return user.id, org.id


async def _seed_actor(factory, org_id: int) -> User:
    """The acting superadmin, detached for the ``get_current_user`` override."""
    async with factory() as db:
        actor = User(
            org_id=org_id,
            username="root",
            email="root@platform.example",
            password_hash=hash_password("irrelevant"),
            role=Role.OWNER,
            is_superadmin=True,
            is_active=True,
            email_verified=True,
        )
        db.add(actor)
        await db.commit()
        await db.refresh(actor)
        db.expunge(actor)
        return actor


def _app(factory, actor: User) -> FastAPI:
    app = make_test_app(
        factory,
        routers=[admin_users_router],
        current_user=actor,
        override_session_factory=True,
    )
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    return app


def _post(client, user_id: int, body: dict | None = None):
    return client.post(
        f"/api/v1/admin/users/{user_id}/password-reset",
        json={"reason": REASON} if body is None else body,
    )


async def _row(factory, user_id: int) -> dict:
    """Re-read the target as scalars on a fresh session: identity-map reads
    would compare an ORM object to itself and pass tautologically."""
    async with factory() as db:
        res = await db.execute(
            select(
                User.sessions_invalidated_at,
                User.password_changed_at,
                User.pending_email,
            ).where(User.id == user_id)
        )
        cutoff, changed, pending = res.one()
        return {
            "sessions_invalidated_at": cutoff,
            "password_changed_at": changed,
            "pending_email": pending,
        }


async def _audit(factory, event_type: str | None = None) -> list[AuditEvent]:
    async with factory() as db:
        stmt = select(AuditEvent).order_by(AuditEvent.id)
        if event_type is not None:
            stmt = stmt.where(AuditEvent.event_type == event_type)
        return list((await db.execute(stmt)).scalars().all())


# ── success ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_success_response_mail_and_token(factory, sent_mail):
    """200, the response carries exactly ``user_id`` and ``email`` -- no
    token or link field anywhere -- and the queued token is the same
    password_reset token ``auth.forgot_password`` mints."""
    user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, user_id)

    assert res.status_code == 200, res.text
    payload = res.json()
    assert set(payload) == {"user_id", "email"}, (
        f"the response must be user_id + email only; a token or link in it "
        f"is a credential leak. got={sorted(payload)}"
    )
    assert payload["user_id"] == user_id
    assert payload["email"] == TARGET_EMAIL

    assert len(sent_mail) == 1, f"expected one dispatch, got {sent_mail!r}"
    recipient, token = sent_mail[0]
    assert recipient == TARGET_EMAIL

    claims = decode_token(token)
    assert claims is not None
    assert claims["type"] == "password_reset"
    assert claims["sub"] == str(user_id)
    assert claims["email_digest"] == reset_email_digest(TARGET_EMAIL)
    # The digest is keyed, so the raw address and the token itself must not
    # appear in the response body either.
    assert token not in json.dumps(payload)


@pytest.mark.asyncio
async def test_success_writes_the_triggered_audit_row(factory, sent_mail):
    user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        assert _post(client, user_id).status_code == 200

    rows = await _audit(factory, "admin.user.password_reset.triggered")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row.outcome.value == "success"
    assert row.actor_email == "root@platform.example"
    # target_org_id is read off the TARGET: /admin/audit's only org filter
    # is that column, so a NULL row is invisible to org-scoped queries.
    assert row.target_org_id == org_id
    assert row.target_org_name == "Acme Co"
    assert row.detail["target_user_id"] == user_id
    assert row.detail["target_email"] == TARGET_EMAIL
    assert row.detail["reason"] == REASON


@pytest.mark.asyncio
async def test_success_writes_no_user_column(factory, sent_mail):
    """Sessions stay valid: neither the session cutoff nor the password
    timestamp may move. Both are seeded non-NULL so "unchanged" is a real
    comparison, not NULL-against-NULL."""
    user_id, org_id = await _seed(factory)
    async with factory() as db:
        u = await db.get(User, user_id)
        u.sessions_invalidated_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        u.password_changed_at = datetime(2026, 2, 2, 12, 0, 0, tzinfo=UTC)
        await db.commit()
    before = await _row(factory, user_id)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        assert _post(client, user_id).status_code == 200

    assert await _row(factory, user_id) == before


@pytest.mark.asyncio
async def test_mail_goes_to_users_email_never_pending_email(factory, sent_mail):
    """A live ``pending_email`` claim is a self-asserted, unproven address;
    mailing a credential there is account takeover."""
    user_id, org_id = await _seed(factory, pending_email="attacker@evil.example")
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, user_id)

    assert res.status_code == 200, res.text
    assert res.json()["email"] == TARGET_EMAIL
    assert [to for to, _ in sent_mail] == [TARGET_EMAIL], sent_mail


# ── refusals ────────────────────────────────────────────────────────────────


_REFUSAL_CASES = [
    # (id, seed kwargs, expected code)
    ("superadmin_target", {"is_superadmin": True}, "target_is_superadmin"),
    ("inactive_target", {"is_active": False}, "user_inactive"),
    ("unverified_target", {"email_verified": False}, "email_not_verified"),
]


@pytest.mark.asyncio
async def test_missing_target_is_404_and_audited(factory, sent_mail):
    user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)
    target_id = user_id + 9999

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, target_id)

    assert res.status_code == 404, res.text
    assert res.json()["detail"]["code"] == "user_not_found", res.text
    assert sent_mail == []

    rows = await _audit(factory, "admin.user.password_reset.failed")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row.outcome.value == "failure"
    assert row.detail["code"] == "user_not_found"
    assert row.detail["target_user_id"] == target_id
    assert row.detail["target_email"] is None
    assert row.detail["reason"] == REASON


@pytest.mark.parametrize(
    "seed_kwargs,expected_code",
    [(c[1], c[2]) for c in _REFUSAL_CASES],
    ids=[c[0] for c in _REFUSAL_CASES],
)
@pytest.mark.asyncio
async def test_refusals_are_409_audited_and_send_no_mail(
    factory, sent_mail, seed_kwargs, expected_code
):
    user_id, org_id = await _seed(factory, **seed_kwargs)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, user_id)

    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == expected_code, res.text
    assert sent_mail == []

    rows = await _audit(factory, "admin.user.password_reset.failed")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row.outcome.value == "failure"
    assert row.actor_email == "root@platform.example"
    assert row.target_org_id == org_id
    assert row.detail["code"] == expected_code
    assert row.detail["target_user_id"] == user_id
    assert row.detail["target_email"] == TARGET_EMAIL
    assert row.detail["reason"] == REASON


@pytest.mark.asyncio
async def test_an_inactive_superadmin_gets_target_is_superadmin(
    factory, sent_mail
):
    """Order matters: the superadmin refusal is checked BEFORE the inactive
    one, so a deactivated platform operator reports the more severe reason."""
    user_id, org_id = await _seed(
        factory, is_superadmin=True, is_active=False
    )
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, user_id)

    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "target_is_superadmin", res.text


# ── body validation: 422 is unaudited by construction ────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        {},                                        # reason missing
        {"reason": "abc"},                         # too short (min 4)
        {"reason": "x" * 201},                     # too long (max 200)
        {"reason": REASON, "surprise": "field"},   # extra field
        {"reason": "    "},                        # whitespace only
        {"reason": "  ab  "},                      # too short after trim
    ],
    ids=[
        "missing",
        "too_short",
        "too_long",
        "extra_field",
        "whitespace_only",
        "padded_short",
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_body_422s_before_the_handler(
    factory, sent_mail, body
):
    """Schema refusals never reach the handler: no audit row, no mail."""
    user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, user_id, body)

    assert res.status_code == 422, res.text
    assert sent_mail == []
    assert await _audit(factory) == []


@pytest.mark.asyncio
async def test_the_reason_is_trimmed_before_the_length_check(factory, sent_mail):
    """Padding never reaches the audit row: the stored reason is the
    trimmed value."""
    user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        res = _post(client, user_id, {"reason": "  locked out  "})

    assert res.status_code == 200, res.text
    rows = await _audit(factory, "admin.user.password_reset.triggered")
    assert len(rows) == 1, rows
    assert rows[0].detail["reason"] == "locked out"


# ── authorization ───────────────────────────────────────────────────────────


def _real_auth_app(factory) -> FastAPI:
    """The REAL ``get_current_user``, like test_admin_email_change_authz:
    ``make_test_app(current_user=...)`` stamps auth_method="jwt"
    unconditionally, so a PAT refusal could never fire under it."""
    app = make_test_app(
        factory, routers=[admin_users_router], override_session_factory=True
    )
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    return app


async def _seed_caller(factory, *, is_superadmin: bool) -> User:
    async with factory() as db:
        org = Organization(name="Caller Org", billing_cycle_day=1)
        db.add(org)
        await db.flush()
        u = User(
            org_id=org.id,
            username="caller",
            email="caller@example.com",
            password_hash=hash_password("irrelevant"),
            role=Role.OWNER,
            is_superadmin=is_superadmin,
            is_active=True,
            email_verified=True,
        )
        db.add(u)
        await db.commit()
        await db.refresh(u)
        db.expunge(u)
        return u


@pytest.mark.asyncio
async def test_a_non_platform_caller_is_403(factory, sent_mail):
    """An org OWNER holds no platform role; users.reset_credentials is
    superadmin-only today."""
    target_id, _org_id = await _seed(factory)
    caller = await _seed_caller(factory, is_superadmin=False)
    jwt = create_access_token(caller.id, caller.org_id, caller.role.value)

    with TestClient(_real_auth_app(factory)) as client:
        res = client.post(
            f"/api/v1/admin/users/{target_id}/password-reset",
            headers={"Authorization": f"Bearer {jwt}"},
            json={"reason": REASON},
        )

    assert res.status_code == 403, res.text
    assert sent_mail == []
    assert await _audit(factory) == []


@pytest.mark.asyncio
async def test_a_pat_is_refused(factory, sent_mail):
    """A superadmin-owned WRITE PAT still fails require_interactive_session."""
    target_id, _org_id = await _seed(factory)
    owner = await _seed_caller(factory, is_superadmin=True)
    plaintext = "pat_" + secrets.token_urlsafe(32)
    async with factory() as db:
        db.add(
            ApiToken(
                token_hash=hash_api_token(plaintext),
                token_prefix=plaintext[:14],
                name="tbd-191-authz",
                scope="write",
                created_by_user_id=owner.id,
                created_by_email=owner.email,
                expires_at=datetime.now(UTC).replace(tzinfo=None)
                + timedelta(days=30),
            )
        )
        await db.commit()

    with TestClient(_real_auth_app(factory)) as client:
        res = client.post(
            f"/api/v1/admin/users/{target_id}/password-reset",
            headers={"Authorization": f"Bearer {plaintext}"},
            json={"reason": REASON},
        )

    assert res.status_code == 403, res.text
    assert sent_mail == []
    assert await _audit(factory) == []


# ── rate limit ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_bucket_is_shared_across_user_ids(factory, sent_mail):
    """``{user_id}`` is a path parameter: a plain ``limit`` would bucket per
    concrete path and give every victim a private budget. The abuse this
    bound stops -- a stolen operator session mass-mailing resets -- varies
    user_id by definition, so the 11th request must 429 across DIFFERENT ids.
    Missing targets still count: the limiter runs before the handler."""
    _user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)

    with TestClient(_app(factory, actor)) as client:
        statuses = [
            _post(client, 99000 + i).status_code for i in range(11)
        ]

    assert statuses[:10] == [404] * 10, statuses
    assert statuses[10] == 429, statuses


@pytest.mark.asyncio
async def test_the_limit_honours_a_dynamic_override(factory, sent_mail):
    """An active override row on the actor's org replaces the 10/hour
    default -- the catalogue pattern ``admin_users.password_reset`` is what
    makes the endpoint addressable."""
    _user_id, org_id = await _seed(factory)
    actor = await _seed_actor(factory, org_id)
    async with factory() as db:
        db.add(
            RateLimitOverride(
                org_id=actor.org_id,
                endpoint_pattern="admin_users.password_reset",
                max_requests=2,
                period_seconds=3600,
            )
        )
        await db.commit()

    with TestClient(_app(factory, actor)) as client:
        statuses = [_post(client, 99000 + i).status_code for i in range(3)]

    assert statuses == [404, 404, 429], statuses
