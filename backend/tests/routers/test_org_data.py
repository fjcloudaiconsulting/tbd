"""Router tests for L3.1 — POST /api/v1/orgs/data/reset.

Service-layer behavior is pinned in
``tests/services/test_org_data_service.py``. This file pins the auth
gate (owner-only via ``require_org_owner``), the typed-confirm
contract, response shape, and the structured audit-log emissions.
"""
from __future__ import annotations

from collections.abc import AsyncIterator

import json

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models import Base
from app.models.audit_event import AuditEvent
from app.models.notification import Notification, NotificationCategory
from app.models.subscription import (
    BillingInterval,
    Plan,
    Subscription,
    SubscriptionStatus,
)
from app.models.user import Organization, Role, User
from app.routers import org_data as org_data_module
from app.routers.org_data import router as org_data_router
from app.security import hash_password


# ── Fixture: in-memory aiosqlite + FK enforcement ──────────────────────────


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


# ── Test app builder ───────────────────────────────────────────────────────


def make_app(session_factory, current_user_resolver):
    app = FastAPI()

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    async def override_current_user(request: Request) -> User:
        request.state.auth_method = "jwt"  # interactive-session guard (spec §7)
        return await current_user_resolver(session_factory)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user
    app.include_router(org_data_router)
    return app


# ── Seed helpers ───────────────────────────────────────────────────────────


ORG_NAME = "Acme Household"


async def _seed(factory) -> dict:
    """One org with owner + admin + member, all in the same org."""
    async with factory() as db:
        plan = Plan(slug="free", name="Free")
        db.add(plan)
        org = Organization(name=ORG_NAME, billing_cycle_day=1)
        db.add(org)
        await db.commit()
        owner = User(
            org_id=org.id, username="owner", email="o@acme.io",
            password_hash=hash_password("pw-1234567"),
            role=Role.OWNER, is_superadmin=False, is_active=True,
            email_verified=True,
        )
        admin = User(
            org_id=org.id, username="admin", email="a@acme.io",
            password_hash=hash_password("pw-1234567"),
            role=Role.ADMIN, is_superadmin=False, is_active=True,
            email_verified=True,
        )
        member = User(
            org_id=org.id, username="member", email="m@acme.io",
            password_hash=hash_password("pw-1234567"),
            role=Role.MEMBER, is_superadmin=False, is_active=True,
            email_verified=True,
        )
        db.add_all([owner, admin, member])
        await db.commit()
        sub = Subscription(
            org_id=org.id, plan_id=plan.id,
            status=SubscriptionStatus.ACTIVE,
            billing_interval=BillingInterval.MONTHLY,
        )
        db.add(sub)
        await db.commit()
        return {
            "org_id": org.id,
            "owner_id": owner.id,
            "admin_id": admin.id,
            "member_id": member.id,
        }


def _resolver_for(role: Role):
    async def resolve(session_factory):
        async with session_factory() as db:
            return (
                await db.execute(select(User).where(User.role == role))
            ).scalar_one()
    return resolve


# ── Audit-event capture ────────────────────────────────────────────────────


class _RenderedLogs:
    """``(event, fields)`` for every line the app logged, as rendered (the head keys stay in
    ``fields``): what production prints, context and extras included."""

    def __init__(self, log_lines):
        self._lines = log_lines

    @property
    def events(self) -> list[tuple[str, dict]]:
        return [(line["msg"], line) for line in self._lines()]


@pytest.fixture
def capture_logger(log_lines):
    return _RenderedLogs(log_lines)


# ── Auth gate ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reset_owner_succeeds(session_factory):
    await _seed(session_factory)
    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 200
    body = res.json()
    assert "deleted_rows_by_table" in body
    assert isinstance(body["deleted_rows_by_table"], dict)


@pytest.mark.asyncio
async def test_reset_admin_forbidden(session_factory):
    await _seed(session_factory)
    app = make_app(session_factory, _resolver_for(Role.ADMIN))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_reset_member_forbidden(session_factory):
    await _seed(session_factory)
    app = make_app(session_factory, _resolver_for(Role.MEMBER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_reset_unauthenticated_rejected(session_factory):
    # Build the app WITHOUT the get_current_user override so the real
    # auth dep runs. FastAPI's HTTPBearer dep returns 403 on missing
    # Authorization header (not 401) — same as every other authed
    # endpoint in this app. The point is "no auth → no access".
    await _seed(session_factory)
    app = FastAPI()

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.include_router(org_data_router)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code in (401, 403)


# ── Phrase validation ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_phrase", [
    f"RESET {ORG_NAME.lower()}",   # wrong case
    "RESET Wrong",                 # wrong name
    "RESET",                       # too short
    ORG_NAME,                      # missing the verb
    "",                            # empty
])
async def test_reset_wrong_phrase_400(session_factory, bad_phrase):
    await _seed(session_factory)
    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": bad_phrase},
        )
    assert res.status_code == 400, f"phrase {bad_phrase!r} unexpectedly accepted"


@pytest.mark.asyncio
async def test_reset_phrase_trimmed(session_factory):
    await _seed(session_factory)
    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"   RESET {ORG_NAME}  "},
        )
    assert res.status_code == 200


# ── Audit log emissions ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reset_logs_audit_event(session_factory, capture_logger):
    seed = await _seed(session_factory)
    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 200

    success_events = [e for e in capture_logger.events if e[0] == "org.data.reset"]
    assert len(success_events) == 1
    payload = success_events[0][1]
    assert payload["actor_user_id"] == seed["owner_id"]
    assert "o@acme.io" not in json.dumps(payload)
    assert payload["actor_role"] == "owner"
    assert payload["org_id"] == seed["org_id"]
    assert payload["org_name"] == ORG_NAME
    assert isinstance(payload["deleted_rows_by_table"], dict)


@pytest.mark.asyncio
async def test_reset_failure_logs_failed_event(monkeypatch, session_factory, capture_logger):
    seed = await _seed(session_factory)
    app = _make_app_with_factory(session_factory, _resolver_for(Role.OWNER))

    from app.services import org_data_service

    async def boom(*a, **kw):
        raise RuntimeError("simulated DB failure with SECRET")
    monkeypatch.setattr(org_data_service, "reset_org_data", boom)

    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 500

    failed = [e for e in capture_logger.events if e[0] == "org.data.reset.failed"]
    assert len(failed) == 1
    payload = failed[0][1]
    assert payload["actor_user_id"] == seed["owner_id"]
    assert "o@acme.io" not in json.dumps(payload)
    assert payload["org_id"] == seed["org_id"]
    assert payload["error_type"] == "RuntimeError"
    # The class, never the message (which could quote a row value).
    assert payload["error"] == "RuntimeError"
    assert "SECRET" not in json.dumps(capture_logger.events)

    async with session_factory() as db:
        row = (await db.scalars(select(AuditEvent).where(AuditEvent.event_type == "org.data.reset.failed"))).one()
    audit = {column.key: getattr(row, column.key) for column in AuditEvent.__table__.columns}
    assert "SECRET" not in json.dumps(audit, default=str)
    assert row.actor_email == "o@acme.io"
    assert row.detail is not None
    assert row.detail["error"] == "RuntimeError"


# ── Concurrent-reset guard (residual-risk follow-up to PR #134) ─────────────


@pytest.mark.asyncio
async def test_reset_returns_409_if_lock_already_held(session_factory):
    """Second reset POST while a first one is in flight returns 409
    with a structured error so the frontend can surface a clear
    'another reset is running' message.
    """
    from app.services import org_reset_lock_service
    seed = await _seed(session_factory)

    # Plant a fresh lock manually to simulate an in-flight reset.
    async with session_factory() as db:
        acquired = await org_reset_lock_service.acquire_reset_lock(
            db, org_id=seed["org_id"], user_id=seed["owner_id"],
        )
    assert acquired is not None  # acquire returns the lease token now

    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 409
    body = res.json()
    assert body["detail"]["code"] == "reset_already_running"
    assert "another reset" in body["detail"]["message"].lower()


@pytest.mark.asyncio
async def test_reset_releases_lock_on_success(session_factory):
    """A successful reset must release the lock so the user can run
    another reset later (the canonical workflow).
    """
    from app.services import org_reset_lock_service
    seed = await _seed(session_factory)

    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 200

    async with session_factory() as db:
        assert await org_reset_lock_service.is_reset_locked(
            db, org_id=seed["org_id"]
        ) is False


# ── PR4: org.data_reset fanout to org admins ──────────────────────────────


def _make_app_with_factory(session_factory, current_user_resolver):
    """App builder that ALSO overrides ``get_session_factory`` so the
    real ``record_audit_event`` writes into the test sqlite (and returns
    a real audit_event_id, which the PR4 fanout gates on)."""
    app = FastAPI()

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    async def override_current_user(request: Request) -> User:
        request.state.auth_method = "jwt"  # interactive-session guard (spec §7)
        return await current_user_resolver(session_factory)

    def override_session_factory():
        return session_factory

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user
    app.dependency_overrides[get_session_factory] = override_session_factory
    app.include_router(org_data_router)
    return app


@pytest.mark.asyncio
async def test_reset_fans_out_org_admin_notification(session_factory):
    """A successful org-data reset fans out an ``org.data_reset`` in-app
    notification to every active org admin (OWNER + ADMIN), NOT the
    plain MEMBER, with the audit id for correlation."""
    seed = await _seed(session_factory)
    app = _make_app_with_factory(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 200

    async with session_factory() as db:
        notifs = (
            await db.execute(
                select(Notification).where(
                    Notification.event_type == "org.data_reset"
                )
            )
        ).scalars().all()
        audit_rows = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "org.data.reset"
                )
            )
        ).scalars().all()

    # OWNER + ADMIN receive it; the plain MEMBER does not.
    recipients = {n.user_id for n in notifs}
    assert recipients == {seed["owner_id"], seed["admin_id"]}
    assert all(n.category == NotificationCategory.ORG_ADMIN for n in notifs)
    assert all("o@acme.io" in n.body for n in notifs)
    assert len(audit_rows) == 1
    assert all(n.audit_event_id == audit_rows[0].id for n in notifs)


@pytest.mark.asyncio
async def test_reset_releases_lock_on_failure(monkeypatch, session_factory):
    """On a 500 from the reset path, the lock must still be released
    so the user isn't stuck with a forever-busy org.
    """
    from app.services import org_data_service, org_reset_lock_service
    seed = await _seed(session_factory)

    async def boom(db, *, org_id, batch_size=500):
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(org_data_service, "reset_org_data", boom)

    app = make_app(session_factory, _resolver_for(Role.OWNER))
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/orgs/data/reset",
            json={"confirm_phrase": f"RESET {ORG_NAME}"},
        )
    assert res.status_code == 500

    async with session_factory() as db:
        assert await org_reset_lock_service.is_reset_locked(
            db, org_id=seed["org_id"]
        ) is False
