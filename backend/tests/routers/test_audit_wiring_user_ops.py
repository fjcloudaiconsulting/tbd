"""End-to-end audit wiring for the user-facing sensitive operations.

PR2 of the notification train: five sensitive routes that wrote
business state but no `audit_events` row. This file pins the four
user-facing ones; the fifth (admin plan change) lives in
`test_audit_wiring.py` next to the other admin-org audit pins.

Each route is exercised via a real `TestClient`, the business state
mutation is confirmed (so we don't silently break the route), and the
audit row is asserted with the expected `event_type`, `outcome` and
actor identity.

The audit write uses the independent-session pattern (opens its own
session through the engine-wide factory). Tests override
`get_session_factory` onto the same in-memory SQLite factory the
business session uses so the row is visible to the test.

NO `dispatch_notification` is called from any of these routes — that
wiring is PR3 of the notification train. These tests are guardrails
against PR3 (or any later refactor) silently dropping the trigger
source that the notification dispatcher will subscribe to.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone

import pyotp
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import Depends as _Depends
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.config import settings as app_settings
from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models import Base
from app.models.audit_event import AuditEvent, AuditOutcome
from app.models.notification import Notification, NotificationCategory
from app.models.user import Organization, Role, User
from app.rate_limit import limiter
from app.routers.auth import router as auth_router
from app.routers.users import router as users_router
from app.security import hash_password
from app.services.mfa_service import encrypt_secret, generate_totp_secret


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(Engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def reset_limiter():
    """SlowAPI ``Limiter`` is a module-level singleton; without a reset
    a 5/hour counter from one test bleeds into the next."""
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture(autouse=True)
def _mfa_key(monkeypatch):
    """Pin a Fernet key for the MFA encryption helper. Empty by default
    in test settings (matches dev .env), but every mfa_service call
    raises MfaConfigError without one. Used by both the test setup
    (encrypt the seeded TOTP secret) and the route under test (decrypt
    it during /mfa/enable verification)."""
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(app_settings, "mfa_encryption_key", key)


def _make_app(session_factory, user_id: int, *, router):
    """Wire a FastAPI app with all three audit-relevant overrides:

    - ``get_db`` → in-memory SQLite session
    - ``get_current_user`` → user loaded from THE SAME session (so
      handler mutations persist on commit; bug magnet)
    - ``get_session_factory`` → the same factory, so the
      independent-session audit write lands in the test DB
    """
    app = FastAPI()
    # SlowAPI handler chain — both /users/me and /users/me/password are
    # @limiter.limit decorated.
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    # Depends on the same `get_db` so FastAPI's per-request dependency
    # cache hands the same session to override AND to the route.
    async def override_current_user(
        request: Request,
        db: AsyncSession = _Depends(get_db),
    ) -> User:
        request.state.auth_method = "jwt"  # interactive-session guard (spec §7)
        user = await db.get(User, user_id)
        assert user is not None
        await db.refresh(user, ["organization"])
        return user

    def override_session_factory():
        return session_factory

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user
    app.dependency_overrides[get_session_factory] = override_session_factory
    app.include_router(router)
    return app


async def _seed_user(
    session_factory,
    *,
    email: str = "alice@acme.io",
    password: str = "starting-password-1",
    mfa_enabled: bool = False,
    totp_secret: str | None = None,
) -> dict:
    async with session_factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org)
        await db.commit()
        user = User(
            org_id=org.id,
            username="alice",
            email=email,
            password_hash=hash_password(password),
            role=Role.OWNER,
            is_active=True,
            email_verified=True,
            password_set=True,
            mfa_enabled=mfa_enabled,
            totp_secret=totp_secret,
        )
        db.add(user)
        await db.commit()
        return {"user_id": user.id, "org_id": org.id, "email": email}


# ── password change ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_password_change_writes_audit(session_factory):
    """POST /users/me/password (success) writes a
    ``user.password.changed`` audit row that PR3 will use as the
    trigger for the security notification."""
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/users/me/password",
            json={
                "current_password": "starting-password-1",
                "new_password": "brand-new-passw0rd",
            },
        )
    assert res.status_code == 204, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.password.changed"
                )
            )
        ).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.outcome == AuditOutcome.SUCCESS
    assert row.actor_user_id == seed["user_id"]
    assert row.actor_email == seed["email"]
    assert row.target_org_id == seed["org_id"]
    # Target is self — there is no target_user_id column on
    # audit_events. The actor identity carries the user-target signal,
    # and PR3's dispatcher keys off (actor_user_id, event_type).
    assert row.detail is not None
    # Rotation (not initial set) — password_set was True.
    assert row.detail.get("password_set_initial") is False

    # PR3: a security notification row was dispatched to the actor,
    # carrying the audit_event_id for forensic correlation.
    async with session_factory() as db:
        notifs = (
            await db.execute(
                select(Notification).where(
                    Notification.event_type == "user.password.changed"
                )
            )
        ).scalars().all()
    assert len(notifs) == 1
    notif = notifs[0]
    assert notif.user_id == seed["user_id"]
    assert notif.category == NotificationCategory.SECURITY
    assert notif.title == "Your password was changed"
    assert notif.audit_event_id == row.id
    assert notif.link_url == "/settings/security"


@pytest.mark.asyncio
async def test_password_change_failure_writes_no_audit(session_factory):
    """Wrong current_password is rejected with 400 BEFORE the audit
    write — failure-path auditing is intentionally not added in this
    PR (separate scope per the audit-gap-closures task). Pin that no
    spurious row is emitted so this gap closure doesn't sneak failure
    auditing in.
    """
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/users/me/password",
            json={
                "current_password": "wrong-password",
                "new_password": "brand-new-passw0rd",
            },
        )
    assert res.status_code == 400, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.password.changed"
                )
            )
        ).scalars().all()
    assert len(rows) == 0


# ── email change ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_email_change_writes_audit_with_old_email(session_factory):
    """PUT /users/me email change writes ``user.email.change_requested``.

    TBD-361: this endpoint no longer changes anything. It records an
    unproven CLAIM in ``pending_email``; the live address, ``email_verified``
    and the session all survive until the claim is proven. So the row here
    attests to a REQUEST, and its detail carries ``pending_email``.

    ⚠ The completion row (``user.email.changed``, with ``detail.new_email``)
    is written by ``auth.verify_email`` on the promoting branch. Writing it
    here would assert a completed change that may never happen — and its
    ``new_email`` used to read ``current_user.email``, which no longer
    moves, so the row would have claimed the address changed to itself.
    Fenced in ``test_email_change_request_writes_no_completion_row`` below.
    """
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put(
            "/api/v1/users/me",
            json={
                "email": "new-address@acme.io",
                "current_password": "starting-password-1",
            },
        )
    assert res.status_code == 200, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.email.change_requested"
                )
            )
        ).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.outcome == AuditOutcome.SUCCESS
    assert row.actor_user_id == seed["user_id"]
    # actor_email carries the OLD identity — the value the audit row
    # attests to at the time of the event. After the swap, the user's
    # current email is the new one, but the audit row must point at
    # who lost the address.
    assert row.actor_email == "alice@acme.io"
    assert row.target_org_id == seed["org_id"]
    assert row.detail is not None
    assert row.detail["old_email"] == "alice@acme.io"
    assert row.detail["pending_email"] == "new-address@acme.io"
    # And it must NOT claim completion.
    assert "new_email" not in row.detail

    # PR3: security notification dispatched to the actor. The body
    # carries the NEW email (so a recipient receiving this at the OLD
    # address can confirm where the account was moved to).
    async with session_factory() as db:
        notifs = (
            await db.execute(
                select(Notification).where(
                    Notification.event_type == "user.email.change_requested"
                )
            )
        ).scalars().all()
    assert len(notifs) == 1
    notif = notifs[0]
    assert notif.user_id == seed["user_id"]
    assert notif.category == NotificationCategory.SECURITY
    assert notif.title == "An email change was requested"
    assert "new-address@acme.io" in notif.body
    assert notif.audit_event_id == row.id


@pytest.mark.asyncio
async def test_email_change_request_writes_no_completion_row(session_factory):
    """F12. The request must NOT write ``user.email.changed`` (TBD-361).

    Kills leaving the completion event at request time and merely
    re-sourcing its ``new_email`` from the pending value — which is green,
    and still writes a completed-change record for a change that has not
    happened, while mailing the old address "your email was changed to X"
    when it was not.
    """
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put(
            "/api/v1/users/me",
            json={
                "email": "new-address@acme.io",
                "current_password": "starting-password-1",
            },
        )
    assert res.status_code == 200, res.text

    async with session_factory() as db:
        completed = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.email.changed"
                )
            )
        ).scalars().all()
    assert completed == [], (
        "the request path must not assert a completed change; the "
        "completion row belongs on the promotion branch"
    )


@pytest.mark.asyncio
async def test_email_change_no_change_writes_no_audit(session_factory):
    """PUT /users/me without an email field (or with the same email)
    must NOT emit ``user.email.changed`` — otherwise an unrelated
    profile edit would spam the security notification channel."""
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put(
            "/api/v1/users/me",
            json={"first_name": "Alicia"},
        )
    assert res.status_code == 200, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.email.changed"
                )
            )
        ).scalars().all()
    assert len(rows) == 0


# ── username change (TBD-476) ─────────────────────────────────────────────


async def _audit_rows(session_factory, event_type: str | None = None) -> list[AuditEvent]:
    stmt = select(AuditEvent)
    if event_type is not None:
        stmt = stmt.where(AuditEvent.event_type == event_type)
    async with session_factory() as db:
        return list((await db.execute(stmt)).scalars().all())


async def _stored_username(session_factory, user_id: int) -> str:
    async with session_factory() as db:
        return await db.scalar(select(User.username).where(User.id == user_id))


@pytest.mark.asyncio
async def test_username_change_writes_audit_with_old_and_new(session_factory):
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put("/api/v1/users/me", json={"username": "alice-renamed"})
    assert res.status_code == 200, res.text
    assert await _stored_username(session_factory, seed["user_id"]) == "alice-renamed"

    rows = await _audit_rows(session_factory)
    assert [r.event_type for r in rows] == ["user.username.changed"]
    row = rows[0]
    assert row.outcome == AuditOutcome.SUCCESS
    assert row.actor_user_id == seed["user_id"]
    assert row.actor_email == seed["email"]
    assert row.target_org_id == seed["org_id"]
    assert row.target_org_name == "Acme"
    assert row.detail == {"old_username": "alice", "new_username": "alice-renamed"}


@pytest.mark.asyncio
async def test_username_and_email_change_write_one_row_each(session_factory):
    """One request can do both; neither row may displace the other."""
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put(
            "/api/v1/users/me",
            json={
                "username": "alice-renamed",
                "email": "new-address@acme.io",
                "current_password": "starting-password-1",
            },
        )
    assert res.status_code == 200, res.text

    rows = await _audit_rows(session_factory)
    assert sorted(r.event_type for r in rows) == [
        "user.email.change_requested",
        "user.username.changed",
    ]
    [row] = [r for r in rows if r.event_type == "user.username.changed"]
    # The email has not moved yet, so the row names the live address.
    assert row.actor_email == seed["email"]
    assert row.detail == {"old_username": "alice", "new_username": "alice-renamed"}


@pytest.mark.asyncio
async def test_profile_update_without_a_username_change_writes_no_audit(session_factory):
    """Resubmitting the current username is not a change, and the fields
    that are not credentials get no row."""
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put(
            "/api/v1/users/me",
            json={
                "username": "alice",
                "first_name": "Alicia",
                "last_name": "Example",
                "phone": "+31 20 555 0100",
                "avatar_url": "https://example.com/a.png",
            },
        )
    assert res.status_code == 200, res.text
    assert res.json()["first_name"] == "Alicia"
    assert await _audit_rows(session_factory) == []


@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        pytest.param({"username": "no spaces allowed"}, 422, id="invalid-username"),
        pytest.param({"username": "bob"}, 409, id="username-taken"),
        pytest.param(
            {
                "username": "alice-renamed",
                "email": "new-address@acme.io",
                "current_password": "wrong-password",
            },
            400,
            id="reauth-failed",
        ),
        pytest.param(
            {
                "username": "alice-renamed",
                "email": "bob@acme.io",
                "current_password": "starting-password-1",
            },
            409,
            id="email-taken",
        ),
        pytest.param(
            {
                "username": "alice-renamed",
                "email": "\u00e4lice@acme.io",
                "current_password": "starting-password-1",
            },
            422,
            id="email-not-ascii",
        ),
    ],
)
@pytest.mark.asyncio
async def test_refused_username_change_writes_no_audit(
    session_factory, payload, expected_status
):
    """The email checks run after the username is assigned, so a refusal
    there must take the username change, and its row, down with it."""
    seed = await _seed_user(session_factory)
    async with session_factory() as db:
        db.add(
            User(
                org_id=seed["org_id"],
                username="bob",
                email="bob@acme.io",
                password_hash="unused",
                role=Role.MEMBER,
                is_active=True,
                email_verified=True,
            )
        )
        await db.commit()
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    with TestClient(app) as client:
        res = client.put("/api/v1/users/me", json=payload)
    assert res.status_code == expected_status, res.text

    assert await _stored_username(session_factory, seed["user_id"]) == "alice"
    assert await _audit_rows(session_factory, "user.username.changed") == []


@pytest.mark.asyncio
async def test_username_change_whose_commit_fails_writes_no_audit(session_factory):
    """Two renames can race past the "taken" check; the unique index then
    refuses one at commit. Only the business session fails here: the audit
    session stays healthy, so a row written before the commit would show."""
    seed = await _seed_user(session_factory)
    app = _make_app(session_factory, seed["user_id"], router=users_router)
    commits_refused = 0

    async def get_db_with_failing_commit() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:

            async def refuse() -> None:
                nonlocal commits_refused
                commits_refused += 1
                raise IntegrityError("UPDATE users", {}, Exception("duplicate"))

            session.commit = refuse
            yield session

    app.dependency_overrides[get_db] = get_db_with_failing_commit
    with TestClient(app, raise_server_exceptions=False) as client:
        res = client.put("/api/v1/users/me", json={"username": "alice-renamed"})
    assert res.status_code == 500
    assert commits_refused == 1

    assert await _stored_username(session_factory, seed["user_id"]) == "alice"
    assert await _audit_rows(session_factory) == []


# ── MFA enable + disable ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mfa_enable_writes_audit(session_factory):
    """POST /auth/mfa/enable success writes ``user.mfa.enabled``.

    Setup: pre-stash an encrypted TOTP secret on the user (the route
    expects it from a prior /mfa/setup call), then post a TOTP code
    that verifies against the secret.
    """
    secret = generate_totp_secret()
    seed = await _seed_user(
        session_factory,
        totp_secret=encrypt_secret(secret),
        mfa_enabled=False,
    )
    code = pyotp.TOTP(secret).now()

    app = _make_app(session_factory, seed["user_id"], router=auth_router)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/mfa/enable",
            json={"code": code},
        )
    assert res.status_code == 200, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.mfa.enabled"
                )
            )
        ).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.outcome == AuditOutcome.SUCCESS
    assert row.actor_user_id == seed["user_id"]
    assert row.actor_email == seed["email"]
    assert row.target_org_id == seed["org_id"]

    # PR3: security notification dispatched to the actor.
    async with session_factory() as db:
        notifs = (
            await db.execute(
                select(Notification).where(
                    Notification.event_type == "user.mfa.enabled"
                )
            )
        ).scalars().all()
    assert len(notifs) == 1
    notif = notifs[0]
    assert notif.user_id == seed["user_id"]
    assert notif.category == NotificationCategory.SECURITY
    assert notif.title == "Two-factor authentication enabled"
    assert notif.audit_event_id == row.id


@pytest.mark.asyncio
async def test_mfa_disable_writes_audit(session_factory):
    """POST /auth/mfa/disable success writes ``user.mfa.disabled`` —
    the security-critical signal (a real user can react if it wasn't
    them)."""
    secret = generate_totp_secret()
    seed = await _seed_user(
        session_factory,
        totp_secret=encrypt_secret(secret),
        mfa_enabled=True,
    )
    app = _make_app(session_factory, seed["user_id"], router=auth_router)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/mfa/disable",
            json={"password": "starting-password-1", "mfa_code": pyotp.TOTP(secret).now()},
        )
    assert res.status_code == 200, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.mfa.disabled"
                )
            )
        ).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.outcome == AuditOutcome.SUCCESS
    assert row.actor_user_id == seed["user_id"]
    assert row.actor_email == seed["email"]
    assert row.target_org_id == seed["org_id"]

    # PR3: security notification dispatched to the actor. Body
    # encourages re-enable (architect-locked copy).
    async with session_factory() as db:
        notifs = (
            await db.execute(
                select(Notification).where(
                    Notification.event_type == "user.mfa.disabled"
                )
            )
        ).scalars().all()
    assert len(notifs) == 1
    notif = notifs[0]
    assert notif.user_id == seed["user_id"]
    assert notif.category == NotificationCategory.SECURITY
    assert notif.title == "Two-factor authentication disabled"
    assert "re-enabling" in notif.body
    assert notif.audit_event_id == row.id


@pytest.mark.asyncio
async def test_mfa_disable_wrong_password_writes_no_audit(session_factory):
    """Wrong password → 403, MFA stays enabled, no audit row written
    (failure-path auditing is out of scope for this PR)."""
    secret = generate_totp_secret()
    seed = await _seed_user(
        session_factory,
        totp_secret=encrypt_secret(secret),
        mfa_enabled=True,
    )
    app = _make_app(session_factory, seed["user_id"], router=auth_router)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/mfa/disable",
            json={"password": "wrong-password", "mfa_code": pyotp.TOTP(secret).now()},
        )
    assert res.status_code == 403, res.text

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "user.mfa.disabled"
                )
            )
        ).scalars().all()
    assert len(rows) == 0

    # And MFA is still enabled — the business state didn't change.
    async with session_factory() as db:
        user = await db.get(User, seed["user_id"])
        assert user is not None
        assert user.mfa_enabled is True
