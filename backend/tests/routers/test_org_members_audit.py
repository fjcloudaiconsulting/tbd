"""TBD-375: the audit rows of a real member removal and invitation revocation,
and the one email a removed member gets.

The two routes share the harness of ``test_org_members``. The concurrent cases
need InnoDB row locks: ``tests/services/test_member_removal_mysql.py``.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import get_db
from app.deps import get_session_factory
from app.models.audit_event import AuditEvent, AuditOutcome
from app.models.invitation import Invitation
from app.models.user import Organization, Role, User
from app.services import audit_service, email_service, invitation_service
from app.security import create_invitation_token
from tests.routers.test_org_members import (  # noqa: F401 - fixtures
    _user_factory, make_app, reset_limiter, session_factory,
)

ORG = "Example Household"
REMOVER = {"username": "zoe-remover", "first_name": "Zoe", "last_name": "Remover",
           "email": "zoe@example.com"}
EVENTS = ("org.member.removed", "org.invitation.revoked")


@pytest.fixture(autouse=True)
def sent(monkeypatch):
    """Every email that leaves the service, below the per-template senders."""
    out: list[dict] = []

    async def fake_send(to, subject, body_html, body_text=None):
        out.append({"to": to, "text": f"{subject}\n{body_html}\n{body_text}"})
        return True

    monkeypatch.setattr(email_service, "send_email", fake_send)
    return out


async def _seed(factory, **target) -> dict:
    """An owner who acts, a second member, and a pending invitation."""
    async with factory() as db:
        org = Organization(name=ORG, billing_cycle_day=1)
        db.add(org)
        await db.flush()
        owner = User(org_id=org.id, password_hash="x", role=Role.OWNER, is_active=True,
                     email_verified=True, **REMOVER)
        member = User(org_id=org.id, username="mia", email="mia@example.com", password_hash="x",
                      email_verified=True, **{"role": Role.ADMIN, "is_active": True, **target})
        db.add_all([owner, member])
        await db.flush()
        inv = await invitation_service.create_invitation(
            db, org_id=org.id, created_by=owner.id, email="ian@example.com", role=Role.MEMBER,
        )
        await db.commit()
        return {"org": org.id, "owner": owner.id, "member": member.id, "inv": inv.id}


async def _rows(factory) -> list[AuditEvent]:
    async with factory() as db:
        return list(await db.scalars(select(AuditEvent).where(AuditEvent.event_type.in_(EVENTS))))


async def _changed(factory, ids) -> tuple[bool, bool]:
    """(member removed, invitation revoked), as stored."""
    async with factory() as db:
        member = await db.get(User, ids["member"])
        inv = await db.get(Invitation, ids["inv"])
        return not member.is_active, inv.revoked_at is not None


def _paths(ids) -> dict[str, str]:
    return {
        "org.member.removed": f"/api/v1/orgs/members/{ids['member']}",
        "org.invitation.revoked": f"/api/v1/orgs/invitations/{ids['inv']}",
    }


def _no_independent_session():
    raise AssertionError("the success row must ride on the request session")


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", EVENTS)
async def test_a_real_change_writes_one_success_row(session_factory, monkeypatch, event_type):
    """Kills: no row, other keys, a row staged after the commit, a raw client
    address, and ``record_audit_event`` (its session factory raises here)."""
    monkeypatch.setenv("CLIENT_IP_HEADER", "cf-connecting-ip")
    ids = await _seed(session_factory)
    app = make_app(session_factory, _user_factory(Role.OWNER))
    app.dependency_overrides[get_session_factory] = lambda: _no_independent_session
    with TestClient(app) as client:
        res = client.delete(
            _paths(ids)[event_type], headers={"cf-connecting-ip": "203.0.113.77"}
        )
    assert res.status_code == 204, res.text

    (row,) = await _rows(session_factory)
    assert row.event_type == event_type
    assert row.outcome == AuditOutcome.SUCCESS
    assert (row.actor_user_id, row.actor_email) == (ids["owner"], REMOVER["email"])
    assert (row.target_org_id, row.target_org_name) == (ids["org"], ORG)
    assert row.ip_address == "203.0.113.77"
    assert row.detail == {
        "org.member.removed": {
            "target_user_id": ids["member"],
            "target_email": "mia@example.com",
            "target_role": "admin",
        },
        "org.invitation.revoked": {
            "invitation_id": ids["inv"],
            "target_email": "ian@example.com",
            "target_role": "member",
        },
    }[event_type]


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", EVENTS)
async def test_a_failing_commit_leaves_no_row_and_sends_nothing(session_factory, sent, event_type):
    """Only the REQUEST session's commit fails, so a row written on a session
    of its own would survive. Kills that, and an email sent before the commit."""
    ids = await _seed(session_factory)
    app = make_app(session_factory, _user_factory(Role.OWNER))

    async def broken_db():
        async with session_factory() as db:
            async def fail():
                raise RuntimeError("commit failed")
            db.commit = fail
            yield db

    app.dependency_overrides[get_db] = broken_db
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.delete(_paths(ids)[event_type]).status_code == 500
    assert await _rows(session_factory) == []
    assert await _changed(session_factory, ids) == (False, False)
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", EVENTS)
async def test_a_failing_audit_write_undoes_the_change(
    session_factory, monkeypatch, sent, event_type
):
    """The other half of "together": kills commit, then audit, then commit."""
    ids = await _seed(session_factory)

    def fail(*args, **kwargs):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(audit_service, "add_audit_event_to_session", fail)
    app = make_app(session_factory, _user_factory(Role.OWNER))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.delete(_paths(ids)[event_type]).status_code == 500
    assert await _changed(session_factory, ids) == (False, False)
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", EVENTS)
async def test_a_repeat_writes_no_second_row(session_factory, sent, event_type):
    ids = await _seed(session_factory)
    app = make_app(session_factory, _user_factory(Role.OWNER))
    with TestClient(app) as client:
        first = client.delete(_paths(ids)[event_type])
        emails_after_first = len(sent)
        second = client.delete(_paths(ids)[event_type])
    assert (first.status_code, second.status_code) == (204, 204)
    assert len(await _rows(session_factory)) == 1
    assert len(sent) == emails_after_first


@pytest.mark.asyncio
async def test_revoking_an_accepted_invitation_writes_no_row(session_factory):
    ids = await _seed(session_factory)
    async with session_factory() as db:
        await invitation_service.accept_invitation(
            db, token=create_invitation_token(ids["inv"], "ian@example.com"),
            username="ian", password="strong-pw-1234",
        )
        await db.commit()
    app = make_app(session_factory, _user_factory(Role.OWNER))
    with TestClient(app) as client:
        assert client.delete(_paths(ids)["org.invitation.revoked"]).status_code == 204
    assert await _rows(session_factory) == []
    assert await _changed(session_factory, ids) == (False, False)


@pytest.mark.asyncio
async def test_the_removed_member_gets_one_email_that_does_not_name_the_remover(
    session_factory, sent
):
    ids = await _seed(session_factory)
    app = make_app(session_factory, _user_factory(Role.OWNER))
    with TestClient(app) as client:
        assert client.delete(_paths(ids)["org.member.removed"]).status_code == 204
    (mail,) = sent
    assert mail["to"] == "mia@example.com"
    assert ORG in mail["text"]
    for value in REMOVER.values():
        assert value.lower() not in mail["text"].lower()


@pytest.mark.asyncio
async def test_a_refusal_and_a_revocation_send_no_email(session_factory, sent):
    ids = await _seed(session_factory, is_superadmin=True)
    app = make_app(session_factory, _user_factory(Role.OWNER))
    with TestClient(app) as client:
        assert client.delete(_paths(ids)["org.member.removed"]).status_code == 409
        assert client.delete(_paths(ids)["org.invitation.revoked"]).status_code == 204
    assert sent == []
    assert [r.event_type for r in await _rows(session_factory)] == ["org.invitation.revoked"]


@pytest.mark.asyncio
async def test_a_failing_email_changes_nothing(session_factory, monkeypatch):
    """TestClient re-raises a background task's error, so an unguarded send is red."""
    async def fail(*args, **kwargs):
        raise RuntimeError("mail provider down")

    monkeypatch.setattr(email_service, "send_email", fail)
    ids = await _seed(session_factory)
    app = make_app(session_factory, _user_factory(Role.OWNER))
    with TestClient(app) as client:
        assert client.delete(_paths(ids)["org.member.removed"]).status_code == 204
    assert len(await _rows(session_factory)) == 1
    assert await _changed(session_factory, ids) == (True, False)
