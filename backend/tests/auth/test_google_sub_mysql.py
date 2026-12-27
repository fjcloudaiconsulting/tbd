"""TBD-778: the Google id column and its link, on REAL MySQL.

Run with GOOGLE_SUB_MYSQL_URL=mysql+aiomysql://... pointing at a disposable
database already at ``alembic upgrade head``. SQLite cannot show the column's
collation, the matched-row count of an UPDATE that changes nothing, or two
transactions on one row. The fixture deletes the rows these tests write.
"""
from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, null, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.user import Organization, Role, User
from app.routers.auth import _find_google_user, _link_google_sub

URL = os.environ.get("GOOGLE_SUB_MYSQL_URL")
if not URL:
    # CI sets REQUIRED=1, so a missing URL there is red, never a skip.
    if os.environ.get("GOOGLE_SUB_MYSQL_REQUIRED") == "1":
        raise RuntimeError("GOOGLE_SUB_MYSQL_URL is required here")
    pytestmark = pytest.mark.skipif(True, reason="GOOGLE_SUB_MYSQL_URL not set")

_CREATED_ORGS: list[int] = []


@pytest_asyncio.fixture
async def factory():
    eng = create_async_engine(URL)
    _CREATED_ORGS.clear()
    try:
        yield async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    finally:
        async with eng.begin() as conn:
            for org_id in _CREATED_ORGS:
                await conn.execute(delete(User).where(User.org_id == org_id))
                await conn.execute(delete(Organization).where(Organization.id == org_id))
        await eng.dispose()


async def _user(f, google_sub: str | None = None) -> int:
    tag = uuid.uuid4().hex[:12]
    async with f() as db:
        org = Organization(name=f"google-{tag}", billing_cycle_day=1)
        db.add(org)
        await db.flush()
        user = User(
            org_id=org.id, username=f"g{tag}", email=f"g{tag}@example.com", password_hash="x",
            role=Role.OWNER, is_active=True, email_verified=True, google_sub=google_sub,
        )
        db.add(user)
        _CREATED_ORGS.append(org.id)
        await db.commit()
        return user.id


async def _stored(f, user_id: int) -> str | None:
    async with f() as db:
        return await db.scalar(select(User.google_sub).where(User.id == user_id))


@pytest.mark.asyncio
async def test_ids_that_differ_in_case_are_different_accounts(factory) -> None:
    sub = f"Case{uuid.uuid4().hex}"
    upper, lower = await _user(factory, sub), await _user(factory, sub.lower())
    async with factory() as db:
        assert await db.scalar(text(
            "SELECT collation_name FROM information_schema.columns WHERE table_schema = DATABASE()"
            " AND table_name = 'users' AND column_name = 'google_sub'"
        )) == "ascii_bin"
        assert (await _find_google_user(db, sub, "nobody@example.com")).id == upper
        assert (await _find_google_user(db, sub.lower(), "nobody@example.com")).id == lower


@pytest.mark.asyncio
async def test_one_id_links_one_row(factory) -> None:
    sub = uuid.uuid4().hex
    await _user(factory, sub)
    with pytest.raises(IntegrityError):
        await _user(factory, sub)


@pytest.mark.asyncio
async def test_linking_the_same_id_again_counts_as_linked(factory) -> None:
    """The second of two parallel callbacks changes nothing: MySQL must report
    the row as matched, or that sign-in would be refused."""
    sub, user_id = uuid.uuid4().hex, await _user(factory)
    async with factory() as first, factory() as second:
        a, b = await first.get(User, user_id), await second.get(User, user_id)
        assert await _link_google_sub(first, a, sub)
        await first.commit()
        assert await _link_google_sub(second, b, sub)
        await second.commit()
    assert await _stored(factory, user_id) == sub


@pytest.mark.asyncio
@pytest.mark.parametrize("link_first", [True, False], ids=["link-first", "email-change-first"])
async def test_a_link_and_an_email_change_never_leave_the_old_account_linked(
    factory, link_first
) -> None:
    """Both transactions read the row before either writes (REPEATABLE READ)."""
    sub, user_id = uuid.uuid4().hex, await _user(factory)
    async with factory() as linking, factory() as changing:
        link_row = await linking.get(User, user_id)
        change_row = await changing.get(User, user_id)
        change_row.email = f"new-{change_row.email}"
        change_row.google_sub = null()  # as ``_promote_pending_email`` writes it
        if link_first:
            assert await _link_google_sub(linking, link_row, sub)
            await linking.commit()
            await changing.commit()
        else:
            await changing.commit()
            assert not await _link_google_sub(linking, link_row, sub)
            await linking.rollback()
    assert await _stored(factory, user_id) is None
