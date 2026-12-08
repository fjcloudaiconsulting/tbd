"""TBD-654 / INF-05 on REAL MySQL: ``_bootstrap_lock`` serialises first-user setup.

Two concurrent holders never overlap, and the lock is released when the body
raises (a refused setup must not wedge the next one). Run with
SIGNUP_MYSQL_URL=mysql+aiomysql://...; SIGNUP_MYSQL_REQUIRED=1 makes a missing
URL a failure instead of a skip. SQLite has no named locks, so there the lock
is a no-op (fenced in test_auth_register_setup_only.py).

Set SIGNUP_BOOTSTRAP_MYSQL_URL to a separate schema migrated to head with
no users. The migration job's primary schema stays available to other tests.
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings as app_settings
from app.models.subscription import Subscription
from app.models.user import User
from app.rate_limit import limiter
from app.routers import auth as auth_module
from tests.routers.test_auth_register_setup_only import REGISTER, _body, _make_app, _seed_default_plan

URL = os.environ.get("SIGNUP_MYSQL_URL")
if not URL:
    if os.environ.get("SIGNUP_MYSQL_REQUIRED") == "1":
        raise RuntimeError("SIGNUP_MYSQL_REQUIRED=1 but SIGNUP_MYSQL_URL is not set")
    pytestmark = pytest.mark.skipif(True, reason="SIGNUP_MYSQL_URL not set")


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    eng = create_async_engine(URL)
    try:
        yield async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_two_holders_never_overlap(factory):
    events: list[str] = []

    async def leg(i: int) -> None:
        async with factory() as db:
            async with auth_module._bootstrap_lock(db):
                events.append(f"in{i}")
                await asyncio.sleep(0.3)
                events.append(f"out{i}")

    await asyncio.gather(leg(0), leg(1))
    first = events[0][-1]
    assert events[1] == f"out{first}", events


@pytest.mark.asyncio
async def test_the_lock_is_released_when_the_body_raises(factory):
    async with factory() as db:
        with pytest.raises(HTTPException):
            async with auth_module._bootstrap_lock(db):
                raise HTTPException(status_code=403)
    # A second holder gets the lock at once rather than waiting out the timeout.
    async with factory() as db:
        await asyncio.wait_for(_enter_and_leave(db), timeout=2)


async def _enter_and_leave(db: AsyncSession) -> None:
    async with auth_module._bootstrap_lock(db):
        pass


@pytest.mark.asyncio
async def test_register_commits_one_first_user_and_handles_completed_setup(monkeypatch):
    bootstrap_url = os.environ.get("SIGNUP_BOOTSTRAP_MYSQL_URL")
    if not bootstrap_url:
        if os.environ.get("SIGNUP_MYSQL_REQUIRED") == "1":
            pytest.fail("SIGNUP_BOOTSTRAP_MYSQL_URL is required for the route test")
        pytest.skip("SIGNUP_BOOTSTRAP_MYSQL_URL not set")
    assert make_url(bootstrap_url).database != make_url(URL).database
    engine = create_async_engine(bootstrap_url, pool_size=2, max_overflow=0)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(app_settings, "app_env", "development")
    monkeypatch.setattr(auth_module, "send_verification_email", lambda *args: None)
    limiter.reset()
    try:
        async with factory() as db:
            total = await db.scalar(select(func.count()).select_from(User))
            assert total == 0, "Bootstrap test must start with no users"
        await _seed_default_plan(factory)

        transport = httpx.ASGITransport(app=_make_app(factory))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first, second = await asyncio.gather(
                client.post(REGISTER, json=_body(username="founder1", email="founder1@example.com")),
                client.post(REGISTER, json=_body(username="founder2", email="founder2@example.com")),
            )
            assert sorted([first.status_code, second.status_code]) == [201, 403]
            refusal = first if first.status_code == 403 else second
            assert refusal.json()["detail"]["code"] == "setup_complete"

            statements = []

            def unexpected_bootstrap_lock(*args, **kwargs):
                pytest.fail("A completed setup must never acquire the bootstrap lock")

            def capture(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)

            monkeypatch.setattr(auth_module, "_bootstrap_lock", unexpected_bootstrap_lock)
            event.listen(engine.sync_engine, "before_cursor_execute", capture)
            try:
                warm_responses = await asyncio.gather(*(
                    client.post(REGISTER, json=_body(username=f"warm{i}"))
                    for i in range(3)
                ))
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", capture)

            for warm in warm_responses:
                assert warm.status_code == 403
                assert warm.json() == refusal.json()
            assert len(statements) == 3
            assert all("count(*)" in statement.lower() for statement in statements)

        async with factory() as db:
            users = (await db.scalars(select(User))).all()
            assert len(users) == 1
            assert users[0].is_superadmin
            trials = (await db.scalars(select(Subscription))).all()
            assert len(trials) == 1
            assert trials[0].org_id == users[0].org_id
    finally:
        limiter.reset()
        await engine.dispose()
