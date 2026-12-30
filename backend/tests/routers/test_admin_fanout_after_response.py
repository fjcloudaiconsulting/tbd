"""The three org-admin fan-out routes answer first and email afterwards (TBD-331).

One send may take ``MAILGUN_SEND_TOTAL_TIMEOUT_S`` (20 s) and the browser gives
up on these calls after 10 s, so a send inside the handler turned a rename, plan
change or data reset that had succeeded into "Request timed out. Try again."

``get_db`` is NOT overridden here, only the factory under it: its ``function``
scope is what closes the session before the background task runs. The database
is a file, so the fake sender's own connection sees only COMMITTED rows.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database
from app.deps import get_current_user, get_session_factory
from app.models import Base
from app.models.notification import Notification
from app.models.subscription import BillingInterval, Plan, Subscription, SubscriptionStatus
from app.models.user import Organization, Role, User
from app.routers.admin_orgs import router as admin_orgs_router
from app.routers.org_data import router as org_data_router
from app.routers.orgs import router as orgs_router
from app.services import notification_service

ORG_ID = 1
NEW_PLAN_ID = 2
# Owner and admin get the email; a second admin opted out of it but keeps the
# in-app row; the member gets neither.
MAILED = ["owner@test.io", "admin@test.io"]
IN_APP_ROWS = 3

ROUTES = {
    "rename": ("PATCH", f"/api/v1/orgs/{ORG_ID}/rename", {"name": "Acme Two"}),
    "plan": ("PUT", f"/api/v1/admin/orgs/{ORG_ID}/subscription", {"plan_id": NEW_PLAN_ID}),
    "reset": ("POST", "/api/v1/orgs/data/reset", {"confirm_phrase": "RESET Acme"}),
}


class _World:
    """What happened, in order, and the state of the world at each send."""

    def __init__(self, factory):
        self.factory = factory
        self.open_sessions = 0
        self.timeline: list[str] = []
        self.at_send: list[tuple[int, int]] = []

    @asynccontextmanager
    async def request_session(self):
        """The factory under ``get_db``, counted."""
        self.open_sessions += 1
        try:
            async with self.factory() as db:
                yield db
        finally:
            self.open_sessions -= 1

    async def send_email(self, to, *, title, body, link_url=None):
        async with self.factory() as db:
            rows = await db.scalar(select(func.count()).select_from(Notification))
        self.timeline.append(to)
        self.at_send.append((self.open_sessions, rows))
        return True


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/fanout.db")

    @event.listens_for(engine.sync_engine, "savepoint")
    def _begin_first(conn, _name):
        # pysqlite opens no transaction before a SAVEPOINT, so RELEASE would
        # commit the row and the committed-rows check would be about nothing.
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    world = _World(async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False))
    async with world.factory() as db:
        db.add_all([
            Organization(id=ORG_ID, name="Acme", billing_cycle_day=1),
            Plan(id=1, slug="free", name="Free"),
            Plan(id=NEW_PLAN_ID, slug="pro", name="Pro"),
        ])
        await db.flush()
        db.add(Subscription(
            org_id=ORG_ID, plan_id=1, status=SubscriptionStatus.ACTIVE,
            billing_interval=BillingInterval.MONTHLY,
        ))
        for name, role in (
            ("owner", Role.OWNER), ("admin", Role.ADMIN), ("muted", Role.ADMIN), ("member", Role.MEMBER),
        ):
            user = User(
                org_id=ORG_ID, username=name, email=f"{name}@test.io", password_hash="x",
                role=role, is_superadmin=role is Role.OWNER, is_active=True, email_verified=True,
            )
            db.add(user)
            await db.flush()
            if name == "muted":
                prefs = notification_service._default_preferences(user.id)
                prefs.email_org_admin = False
                db.add(prefs)
        await db.commit()

    monkeypatch.setattr(database, "async_session", world.request_session)
    monkeypatch.setattr(notification_service, "send_notification_email", world.send_email)
    yield world
    await engine.dispose()


def _client(world: _World) -> TestClient:
    app = FastAPI()

    async def owner(request: Request) -> User:
        request.state.auth_method = "jwt"
        async with world.factory() as db:
            return (await db.execute(select(User).where(User.role == Role.OWNER))).scalar_one()

    app.dependency_overrides[get_current_user] = owner
    app.dependency_overrides[get_session_factory] = lambda: world.factory
    for router in (orgs_router, admin_orgs_router, org_data_router):
        app.include_router(router)

    async def recording(scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.body" and not message.get("more_body"):
                world.timeline.append("response")
            await send(message)

        await app(scope, receive, record)

    return TestClient(recording)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.asyncio
async def test_response_goes_out_before_the_first_email(world, route):
    method, url, payload = ROUTES[route]

    res = _client(world).request(method, url, json=payload)

    assert res.status_code == 200, res.text
    assert world.timeline == ["response", *MAILED]
    # No request session held, and the in-app rows already committed.
    assert world.at_send == [(0, IN_APP_ROWS)] * len(MAILED)
