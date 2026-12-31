"""Member removal, invitation revocation (TBD-375) and the last-owner check on
every path that has one (TBD-916) under REAL row locks.

Run with MEMBER_REMOVAL_MYSQL_URL=mysql+aiomysql://... pointing at a disposable
database already at ``alembic upgrade head``. SQLite has no row locks and no
REPEATABLE READ snapshot, so it cannot show a stale "still active" read or a
deadlock on the audit row's foreign keys. The fixture deletes the rows these
tests write.

In the staged tests another transaction holds the first lock, the request
blocks on it, and only then does the holder go on.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app._time import utcnow_naive
from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.audit_event import AuditEvent
from app.models.invitation import Invitation
from app.models.user import Organization, Role, User
from app.rate_limit import limiter
from app.routers import admin_orgs, admin_users, org_members
from app.security import create_invitation_token
from app.services import admin_org_members_service, audit_service, invitation_service

URL = os.environ.get("MEMBER_REMOVAL_MYSQL_URL")
if not URL:
    # CI sets REQUIRED=1, so a missing URL there is red, never a skip.
    if os.environ.get("MEMBER_REMOVAL_MYSQL_REQUIRED") == "1":
        raise RuntimeError("MEMBER_REMOVAL_MYSQL_URL is required here")
    pytestmark = pytest.mark.skipif(True, reason="MEMBER_REMOVAL_MYSQL_URL not set")

_CREATED_ORGS: list[int] = []


@pytest_asyncio.fixture
async def factory():
    # A short lock wait, so a self-block fails in seconds and not after 50.
    eng = create_async_engine(
        URL, connect_args={"init_command": "SET SESSION innodb_lock_wait_timeout = 5"}
    )
    _CREATED_ORGS.clear()
    limiter.reset()
    try:
        yield async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    finally:
        async with eng.begin() as conn:
            for org_id in _CREATED_ORGS:
                # A merge's audit row names no org, only its actor.
                users = select(User.id).where(User.org_id == org_id)
                await conn.execute(delete(AuditEvent).where(
                    or_(AuditEvent.target_org_id == org_id, AuditEvent.actor_user_id.in_(users))
                ))
                await conn.execute(delete(Invitation).where(Invitation.org_id == org_id))
                await conn.execute(delete(User).where(User.org_id == org_id))
                await conn.execute(delete(Organization).where(Organization.id == org_id))
        await eng.dispose()
        limiter.reset()


@pytest.fixture(autouse=True)
def sent(monkeypatch):
    out: list[str] = []

    async def fake_send(to, **kwargs):
        out.append(to)
        return True

    monkeypatch.setattr(org_members, "send_member_removed_email", fake_send)
    return out


@pytest_asyncio.fixture
async def org(factory):
    """An owner, two admins, a platform superadmin and a pending invitation."""
    tag = uuid.uuid4().hex[:8]
    async with factory() as db:
        row = Organization(name=f"removal-{tag}", billing_cycle_day=1)
        db.add(row)
        await db.flush()
        _CREATED_ORGS.append(row.id)
        users = [
            User(org_id=row.id, username=f"r{tag}{i}", email=f"r{tag}{i}@example.com",
                 password_hash="x", role=role, is_active=True, email_verified=True)
            for i, role in enumerate((Role.OWNER, Role.ADMIN, Role.ADMIN, Role.MEMBER))
        ]
        users[3].is_superadmin = True
        db.add_all(users)
        await db.flush()
        inv = Invitation(
            org_id=row.id, email=f"i{tag}@example.com", open_email=f"i{tag}@example.com",
            role=Role.MEMBER, created_by=users[0].id,
            expires_at=utcnow_naive() + invitation_service.INVITATION_TTL,
        )
        db.add(inv)
        await db.commit()
    return SimpleNamespace(
        id=row.id, owner=users[0], admin=users[1], other=users[2], platform=users[3],
        inv=inv, tag=tag,
    )


def _delete(factory, actor_id: int, path: str) -> asyncio.Task:
    return _request(factory, actor_id, "DELETE", f"/orgs{path}")


def _request(factory, actor_id: int, method: str, path: str, json=None) -> asyncio.Task:
    """The request as ``actor_id``, whose row is loaded on the request session as
    in production: that read opens the snapshot a later plain read would use."""
    app = FastAPI()
    app.state.limiter = limiter

    async def db_override():
        async with factory() as db:
            yield db

    async def actor(request: Request, db: AsyncSession = Depends(get_db)) -> User:
        request.state.auth_method = "jwt"
        return (await db.execute(select(User).where(User.id == actor_id))).scalar_one()

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = actor
    app.dependency_overrides[get_session_factory] = lambda: factory
    for module in (org_members, admin_orgs, admin_users):
        app.include_router(module.router)

    async def call() -> int:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return (await client.request(method, f"/api/v1{path}", json=json)).status_code

    return asyncio.create_task(call())


async def _assert_blocked(task: asyncio.Task) -> None:
    done, _ = await asyncio.wait({task}, timeout=1)
    assert not done, "the request did not wait for the other transaction"


async def _events(factory, org) -> list[AuditEvent]:
    async with factory() as db:
        return list(await db.scalars(
            select(AuditEvent).where(AuditEvent.target_org_id == org.id).order_by(AuditEvent.id)
        ))


@pytest.mark.asyncio
async def test_a_removal_that_waited_for_another_one_changes_nothing(factory, org, sent) -> None:
    """Kills: a plain read of the target (its snapshot still says active, so a
    second row and a second email) and the user row locked before the org's."""
    async with factory() as first:
        owner = await first.get(User, org.owner.id)
        await invitation_service._lock_org(first, org.id)
        second = _delete(factory, org.owner.id, f"/members/{org.other.id}")
        await _assert_blocked(second)
        assert await invitation_service.remove_member(
            first, org_id=org.id, current_user=owner, target_user_id=org.other.id
        )
        await first.commit()
    assert await second == 204
    assert await _events(factory, org) == []
    assert sent == []


@pytest.mark.asyncio
async def test_a_revocation_that_waited_for_the_accept_changes_nothing(factory, org) -> None:
    """Kills: a plain read of the invitation (an accepted one gets revoked, with
    a row saying so) and the invitation row locked before the org's."""
    async with factory() as accepting:
        await invitation_service._lock_org(accepting, org.id)
        revoke = _delete(factory, org.owner.id, f"/invitations/{org.inv.id}")
        await _assert_blocked(revoke)
        await invitation_service.accept_invitation(
            accepting, token=create_invitation_token(org.inv.id, org.inv.email),
            username=f"n{org.tag}", password="strong-pw-1234",
        )
        await accepting.commit()
    assert await revoke == 204
    assert await _events(factory, org) == []
    async with factory() as db:
        inv = await db.get(Invitation, org.inv.id)
    assert inv.accepted_at is not None and inv.revoked_at is None


@pytest.mark.asyncio
async def test_a_removal_does_not_deadlock_with_the_members_own_write(factory, org, sent) -> None:
    """The member's request holds its FK lock on the member and then needs the
    one on the org. Kills an exclusive org lock in the removal."""
    async with factory() as own:
        await own.execute(
            select(User.id).where(User.id == org.other.id).with_for_update(read=True)
        )
        removal = _delete(factory, org.owner.id, f"/members/{org.other.id}")
        await _assert_blocked(removal)
        audit_service.add_audit_event_to_session(
            own, event_type="test.own_write", actor_user_id=org.other.id,
            actor_email=org.other.email, target_org_id=org.id, target_org_name=None,
            request_id=None, ip_address=None, outcome="success",
        )
        await own.commit()
    assert await removal == 204
    assert [e.event_type for e in await _events(factory, org)] == [
        "test.own_write", "org.member.removed",
    ]
    assert sent == [org.other.email]


@pytest.mark.asyncio
async def test_two_admins_removing_each_other_do_not_deadlock(factory, org) -> None:
    """Each audit row locks its actor, the other request's target. Kills
    locking the target alone.

    The owner gets the highest id of the three: the owners are locked too, in id
    order, and with a lower id both requests would queue there and never overlap."""
    async with factory() as db:
        (await db.get(User, org.owner.id)).role = Role.ADMIN
        (await db.get(User, org.other.id)).role = Role.OWNER
        await db.commit()
    pair = (org.owner.id, org.admin.id)
    assert max(pair) < org.other.id
    for _ in range(10):
        async with factory() as db:
            for user_id in pair:
                (await db.get(User, user_id)).is_active = True
            await db.commit()
        assert await asyncio.gather(
            _delete(factory, pair[0], f"/members/{pair[1]}"),
            _delete(factory, pair[1], f"/members/{pair[0]}"),
        ) == [204, 204]
    assert len(await _events(factory, org)) == 20


@pytest.mark.asyncio
async def test_a_refusal_is_audited_without_waiting_on_its_own_locks(factory, org) -> None:
    """The refused request still holds the locks the independent audit insert
    needs. Kills the audit write before the rollback: the wait times out and
    the row is lost."""
    async with factory() as db:
        (await db.get(User, org.other.id)).is_superadmin = True
        await db.commit()
    assert await _delete(factory, org.owner.id, f"/members/{org.other.id}") == 409
    (row,) = await _events(factory, org)
    assert row.event_type == "org.member.remove.failed"


@pytest.mark.asyncio
async def test_a_refusal_records_the_role_it_was_refused_for(factory, org) -> None:
    """The target became an owner while the request waited. Kills re-reading the
    row for the audit from the request's old snapshot."""
    async with factory() as promoting:
        (await promoting.get(User, org.other.id)).role = Role.OWNER
        await promoting.flush()
        removal = _delete(factory, org.admin.id, f"/members/{org.other.id}")
        await _assert_blocked(removal)
        await promoting.commit()
    assert await removal == 409
    (row,) = await _events(factory, org)
    assert row.detail["reason"] == invitation_service.CODE_OWNER_REMOVAL_REQUIRES_OWNER
    assert row.detail["target_role"] == "owner"


def _change(factory, org, kind: str) -> asyncio.Task:
    """A request that takes ``org.other`` out of the owners."""
    if kind == "remove":
        return _delete(factory, org.owner.id, f"/members/{org.other.id}")
    if kind == "merge":
        return _request(factory, org.platform.id, "POST", "/admin/users/merge",
                        {"source_user_id": org.other.id, "target_user_id": org.admin.id})
    body = {"role": "member"} if kind == "demote" else {"is_active": False}
    return _request(
        factory, org.platform.id, "PATCH", f"/admin/orgs/{org.id}/members/{org.other.id}", body
    )


async def _active_owners(factory, org) -> list[int]:
    async with factory() as db:
        return list(await db.scalars(select(User.id).where(
            User.org_id == org.id, User.role == Role.OWNER, User.is_active.is_(True)
        )))


@pytest.mark.asyncio
@pytest.mark.parametrize("promoted", ["before", "during the wait"])
@pytest.mark.parametrize("kind", ["remove", "demote", "deactivate", "merge"])
async def test_the_last_owner_stays_when_the_request_waited(factory, org, kind, promoted) -> None:
    """The other transaction holds one owner's row, the request waits for it, and
    only then does that owner leave. Kills a count from the request's snapshot, a
    target judged as it was before the wait, and the target locked first."""
    async def promote(db) -> None:
        (await db.get(User, org.other.id)).role = Role.OWNER
        await db.flush()

    if promoted == "before":
        async with factory() as db:
            await promote(db)
            await db.commit()
    async with factory() as first:
        await first.execute(select(User.id).where(User.id == org.owner.id).with_for_update())
        request = _change(factory, org, kind)
        await _assert_blocked(request)
        if promoted != "before":
            await promote(first)
        await admin_org_members_service.update_member(
            first, org_id=org.id, user_id=org.owner.id, actor=org.platform, is_active=False
        )
        await first.commit()
    assert await request == 409
    assert await _active_owners(factory, org) == [org.other.id]


@pytest.mark.asyncio
async def test_two_owners_removing_each_other_leave_one(factory, org) -> None:
    pair = (org.owner.id, org.other.id)
    for _ in range(10):
        async with factory() as db:
            for user_id in pair:
                user = await db.get(User, user_id)
                user.role, user.is_active = Role.OWNER, True
            await db.commit()
        assert sorted(await asyncio.gather(
            _delete(factory, pair[0], f"/members/{pair[1]}"),
            _delete(factory, pair[1], f"/members/{pair[0]}"),
        )) == [204, 409]
        assert len(await _active_owners(factory, org)) == 1
    reasons = [e.detail["reason"] for e in await _events(factory, org) if e.outcome == "failure"]
    assert reasons == [invitation_service.CODE_LAST_ACTIVE_OWNER] * 10


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["deactivate", "merge"])
async def test_an_admin_change_does_not_deadlock_with_the_members_own_write(
    factory, org, kind
) -> None:
    """As for the removal above: the member's request locks the member, then the
    org. Kills an exclusive org lock in the admin paths."""
    async with factory() as own:
        await own.execute(
            select(User.id).where(User.id == org.other.id).with_for_update(read=True)
        )
        change = _change(factory, org, kind)
        await _assert_blocked(change)
        audit_service.add_audit_event_to_session(
            own, event_type="test.own_write", actor_user_id=org.other.id,
            actor_email=org.other.email, target_org_id=org.id, target_org_name=None,
            request_id=None, ip_address=None, outcome="success",
        )
        await own.commit()
    assert await change == 200
