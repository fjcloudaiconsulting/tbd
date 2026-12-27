"""Google sign-in matches the account by Google's stable id (TBD-778).

Every test drives the real endpoints and reads the outcome back in a fresh
session. FENCE tests name the wrong implementation they kill.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pyotp
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import state_db
from app.auth.stepup import STEPUP_ACTIONS
from app.config import settings as app_settings
from app.models import Base
from app.models.audit_event import AuditEvent
from app.models.user import Organization, Role, User
from app.routers import auth as auth_module
from app.security import (
    create_email_verification_token,
    create_invitation_token,
    create_mfa_email_token,
    create_password_reset_token,
    hash_password,
)
from app.services import admin_org_members_service, invitation_service, user_merge_service
from app.services.mfa_service import encrypt_secret, generate_totp_secret, hash_recovery_code

from tests.routers.test_auth_google_callback_first_run import (  # noqa: F401  (fixtures + helpers)
    _audit_rows,
    _drive_callback,
    _make_app,
    _seed_default_plan,
    google_config,
    reset_limiter,
)

EMAIL = "alice@example.com"
SUB = "100000000000000000001"
OTHER_SUB = "100000000000000000002"
PASSWORD = "starting-password-1"
RECOVERY_CODE = "recovery-code-1"
FAILED = "auth.google.callback.failed"
STEPUP_FAILED = "auth.google.sso_stepup.callback.failed"


# ── helpers ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    """A file database, so every session has its own connection. On the shared
    in-memory one, the audit row's commit would also commit a link that the
    handler forgot to commit."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def mfa_key(monkeypatch):
    monkeypatch.setattr(app_settings, "mfa_encryption_key", Fernet.generate_key().decode())


def _google(monkeypatch, *, email: str = EMAIL, **payload: Any) -> None:
    """Google answers with this profile. Pass ``id=...`` to send an id."""
    body = {
        "email": email, "verified_email": True, "given_name": "Gina", "family_name": "Google",
        "picture": "https://example.test/g.png", **payload,
    }

    class _Response:
        status_code = 200

        def __init__(self, data: dict[str, Any]):
            self._data = data

        def json(self) -> dict[str, Any]:
            return self._data

    class _Client:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def post(self, *_a: Any, **_k: Any) -> _Response:
            return _Response({"access_token": "fake-google-token"})

        async def get(self, *_a: Any, **_k: Any) -> _Response:
            return _Response(body)

    monkeypatch.setattr(auth_module.httpx, "AsyncClient", _Client)


async def _seed(factory, *, email: str = EMAIL, **fields: Any) -> int:
    """A verified user with a complete profile, so that a sign-in has nothing
    to backfill and only the link itself can cause a write."""
    values: dict[str, Any] = {
        "username": email.split("@")[0], "email": email, "first_name": "Alice",
        "last_name": "Example", "avatar_url": "https://example.test/a.png",
        "password_hash": hash_password(PASSWORD), "role": Role.OWNER,
        "is_active": True, "email_verified": True, **fields,
    }
    async with factory() as db:
        if "org_id" not in values:
            org = Organization(name=f"Org of {email}", billing_cycle_day=1)
            db.add(org)
            await db.flush()
            values["org_id"] = org.id
        user = User(**values)
        db.add(user)
        await db.commit()
        return user.id


async def _row(factory, user_id: int) -> User:
    async with factory() as db:
        return (await db.execute(select(User).where(User.id == user_id))).scalar_one()


async def _count(factory, model) -> int:
    async with factory() as db:
        return await db.scalar(select(func.count()).select_from(model)) or 0


def _session_families() -> int:
    """Sessions live in ``state_db``'s own database, not in the test's."""
    with state_db._engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(state_db._F)).scalar_one()


def _columns(user: User) -> dict[str, Any]:
    return {c.name: getattr(user, c.name) for c in User.__table__.columns if c.name != "updated_at"}


def _sign_in(factory):
    with TestClient(_make_app(factory)) as client:
        return _drive_callback(client)


def _signed_in_as(res) -> int:
    """The user id in the access token of a successful redirect."""
    from app.security import decode_token

    fragment = parse_qs(urlsplit(res.headers["location"]).fragment)
    assert "token" in fragment, res.headers["location"]
    return int(decode_token(fragment["token"][0])["sub"])


async def _assert_refused(factory, res, *, code: str, reason: str) -> None:
    assert res.status_code == 307, res.text
    assert res.headers["location"] == f"http://localhost/login?sso_error={code}"
    assert not any(
        h.startswith("refresh_token=") for h in res.headers.get_list("set-cookie")
    ), "a refused sign-in set a refresh cookie"
    rows = await _audit_rows(factory, event_type=FAILED)
    assert [r.detail for r in rows] == [{"reason": reason}]
    assert await _audit_rows(factory, event_type="user.login.success") == []


# ── first link, id match, refusal ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_sign_in_links_the_id_on_an_email_match(
    session_factory, google_config, monkeypatch
) -> None:
    """FENCE. Kills: the id is never stored; the link is written but not
    committed (this user has nothing else to update)."""
    user_id = await _seed(session_factory)
    _google(monkeypatch, id=SUB)
    assert _signed_in_as(_sign_in(session_factory)) == user_id
    assert (await _row(session_factory, user_id)).google_sub == SUB


@pytest.mark.asyncio
async def test_a_new_google_sign_up_stores_the_id(
    session_factory, google_config, monkeypatch
) -> None:
    """FENCE. Kills: only the existing-user branch stores the id."""
    await _seed_default_plan(session_factory)
    await _seed(session_factory, email="somebody@example.com")
    _google(monkeypatch, email="new@example.com", id=SUB)
    user_id = _signed_in_as(_sign_in(session_factory))
    row = await _row(session_factory, user_id)
    assert (row.email, row.google_sub) == ("new@example.com", SUB)


@pytest.mark.asyncio
async def test_later_sign_ins_match_on_the_id_when_the_google_email_changed(
    session_factory, google_config, monkeypatch
) -> None:
    """FENCE. Kills: the lookup by email alone (it would create a second user)."""
    await _seed_default_plan(session_factory)
    user_id = await _seed(session_factory, google_sub=SUB)
    _google(monkeypatch, email="renamed@example.com", id=SUB)
    assert _signed_in_as(_sign_in(session_factory)) == user_id
    assert await _count(session_factory, User) == 1
    assert (await _row(session_factory, user_id)).email == EMAIL


@pytest.mark.asyncio
async def test_the_id_owner_wins_over_the_email_owner(
    session_factory, google_config, monkeypatch
) -> None:
    """FENCE. Kills: the email is looked up first."""
    id_owner = await _seed(session_factory, google_sub=SUB)
    email_owner = await _seed(session_factory, email="renamed@example.com")
    _google(monkeypatch, email="renamed@example.com", id=SUB)
    assert _signed_in_as(_sign_in(session_factory)) == id_owner
    assert (await _row(session_factory, email_owner)).google_sub is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mfa_enabled", [False, True], ids=["no-mfa", "mfa"])
@pytest.mark.parametrize("is_active", [True, False], ids=["active", "deactivated"])
async def test_an_email_match_with_another_id_is_refused(
    session_factory, google_config, monkeypatch, mfa_enabled, is_active
) -> None:
    """FENCE. Kills: the email match wins; the id is relinked; the check runs
    after the profile backfill or the password discard. The row is unverified
    with a blank profile, so every one of those writes would show."""
    user_id = await _seed(
        session_factory, google_sub=SUB, email_verified=False, first_name=None,
        last_name=None, avatar_url=None, mfa_enabled=mfa_enabled, is_active=is_active,
    )
    before = _columns(await _row(session_factory, user_id))
    families = _session_families()
    _google(monkeypatch, id=OTHER_SUB)
    res = _sign_in(session_factory)
    await _assert_refused(
        session_factory, res, code="account_mismatch", reason="account_mismatch"
    )
    assert (await _audit_rows(session_factory, event_type=FAILED))[0].actor_email == EMAIL
    assert _columns(await _row(session_factory, user_id)) == before
    assert await _count(session_factory, User) == 1
    assert _session_families() == families


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {}, {"id": ""}, {"id": None}, {"id": 100000000000000000001}, {"id": [SUB]},
    {"id": "1" * 256}, {"id": f"{SUB} "}, {"id": f"{SUB}\n"}, {"id": "１２３"},
], ids=["missing", "empty", "null", "int", "list", "too-long", "space", "newline", "non-ascii"])
@pytest.mark.parametrize("known", [True, False], ids=["existing-email", "new-email"])
async def test_a_sign_in_without_a_usable_id_is_refused(
    session_factory, google_config, monkeypatch, payload, known
) -> None:
    """FENCE. Kills: ``str(id)`` coercion, linking an empty value, and falling
    back to the email when Google sends no id."""
    await _seed_default_plan(session_factory)
    user_id = await _seed(session_factory)
    _google(monkeypatch, email=EMAIL if known else "new@example.com", **payload)
    res = _sign_in(session_factory)
    await _assert_refused(session_factory, res, code="userinfo", reason="no_subject")
    assert await _count(session_factory, User) == 1
    assert (await _row(session_factory, user_id)).google_sub is None


@pytest.mark.asyncio
@pytest.mark.parametrize("email", [EMAIL, "renamed@example.com"], ids=["same-email", "renamed"])
async def test_a_deactivated_id_match_is_refused(
    session_factory, google_config, monkeypatch, email
) -> None:
    """FENCE. Kills: the id match skips the deactivated guard, or an inactive
    owner is ignored and a second account is created."""
    await _seed_default_plan(session_factory)
    await _seed(session_factory, google_sub=SUB, is_active=False)
    _google(monkeypatch, email=email, id=SUB)
    res = _sign_in(session_factory)
    await _assert_refused(session_factory, res, code="deactivated", reason="deactivated")
    assert await _count(session_factory, User) == 1


def _rival_before_link(monkeypatch, factory, user_id: int, **values: Any) -> None:
    """Commit ``values`` on the row between the handler's lookup and its link."""
    link = auth_module._link_google_sub

    async def _raced(db, user, subject):
        async with factory() as rival:
            await rival.execute(update(User).where(User.id == user_id).values(**values))
            await rival.commit()
        return await link(db, user, subject)

    monkeypatch.setattr(auth_module, "_link_google_sub", _raced)


@pytest.mark.asyncio
@pytest.mark.parametrize("rival", [
    {"google_sub": OTHER_SUB}, {"email": "moved@example.com"}, {"is_active": False},
], ids=["other-id", "email-changed", "deactivated"])
async def test_a_link_that_lost_the_race_is_refused(
    session_factory, google_config, monkeypatch, rival
) -> None:
    """FENCE. Kills: an unconditional link write."""
    user_id = await _seed(session_factory)
    _google(monkeypatch, id=SUB)
    _rival_before_link(monkeypatch, session_factory, user_id, **rival)
    res = _sign_in(session_factory)
    await _assert_refused(
        session_factory, res, code="account_mismatch", reason="account_mismatch"
    )
    row = await _row(session_factory, user_id)
    assert row.google_sub == rival.get("google_sub")
    for name, value in rival.items():
        assert getattr(row, name) == value


@pytest.mark.asyncio
async def test_a_double_callback_with_one_id_links_once_and_both_sign_in(
    session_factory, google_config, monkeypatch
) -> None:
    """GUARD. The second of two parallel callbacks finds its own id stored."""
    user_id = await _seed(session_factory)
    _google(monkeypatch, id=SUB)
    _rival_before_link(monkeypatch, session_factory, user_id, google_sub=SUB)
    assert _signed_in_as(_sign_in(session_factory)) == user_id


# ── MFA: the link waits for the second factor ───────────────────────────────


async def _seed_mfa(factory) -> tuple[int, str]:
    # No first name: the callback commits a profile backfill before the second
    # factor, so a link written that early would be committed with it.
    secret = generate_totp_secret()
    user_id = await _seed(
        factory, first_name=None, mfa_enabled=True, totp_secret=encrypt_secret(secret),
        mfa_email_fallback=True, recovery_codes=hash_recovery_code(RECOVERY_CODE),
    )
    return user_id, secret


def _complete(client: TestClient, route: str, mfa_token: str, user_id: int, secret: str):
    body: dict[str, str] = {"mfa_token": mfa_token}
    if route == "verify":
        body["code"] = pyotp.TOTP(secret).now()
    elif route == "recovery":
        body["code"] = RECOVERY_CODE
    else:
        body["code"] = "123456"
        body["email_token"] = create_mfa_email_token(user_id, "123456")[0]
    return client.post(f"/api/v1/auth/mfa/{route}", json=body)


def _challenge(res) -> str:
    return parse_qs(urlsplit(res.headers["location"]).fragment)["mfa_token"][0]


ROUTES = ("verify", "recovery", "email-verify")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_mfa_users_are_linked_only_after_the_second_factor(
    session_factory, google_config, monkeypatch, route
) -> None:
    """FENCE. Kills: a link written on the first factor alone; a completion
    route that forgets to link or to commit."""
    user_id, secret = await _seed_mfa(session_factory)
    _google(monkeypatch, id=SUB)
    with TestClient(_make_app(session_factory)) as client:
        challenge = _challenge(_drive_callback(client))
        assert (await _row(session_factory, user_id)).google_sub is None
        res = _complete(client, route, challenge, user_id, secret)
    assert res.status_code == 200, res.text
    assert (await _row(session_factory, user_id)).google_sub == SUB


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_an_mfa_link_that_lost_the_race_gets_no_session(
    session_factory, google_config, monkeypatch, route
) -> None:
    """FENCE. Kills: ignoring the link's result, and committing the used
    recovery code before the link is decided."""
    user_id, secret = await _seed_mfa(session_factory)
    _google(monkeypatch, id=SUB)
    with TestClient(_make_app(session_factory)) as client:
        challenge = _challenge(_drive_callback(client))
        async with session_factory() as rival:
            await rival.execute(
                update(User).where(User.id == user_id).values(google_sub=OTHER_SUB)
            )
            await rival.commit()
        families = _session_families()
        res = _complete(client, route, challenge, user_id, secret)
    assert res.status_code == 401, res.text
    assert "refresh_token" not in res.headers.get("set-cookie", "")
    assert _session_families() == families
    row = await _row(session_factory, user_id)
    assert row.google_sub == OTHER_SUB
    assert row.recovery_codes == hash_recovery_code(RECOVERY_CODE)
    failures = await _audit_rows(session_factory, event_type=FAILED)
    assert [(r.detail, r.actor_email) for r in failures] == [
        ({"reason": "account_mismatch"}, EMAIL)
    ]
    assert await _audit_rows(session_factory, event_type="user.login.success") == []


@pytest.mark.asyncio
async def test_a_password_challenge_never_links(session_factory, google_config) -> None:
    """GUARD. Only a Google sign-in carries an id into the challenge."""
    user_id, secret = await _seed_mfa(session_factory)
    with TestClient(_make_app(session_factory)) as client:
        login = client.post("/api/v1/auth/login", json={"login": EMAIL, "password": PASSWORD})
        res = _complete(client, "verify", login.json()["mfa_token"], user_id, secret)
    assert res.status_code == 200, res.text
    assert (await _row(session_factory, user_id)).google_sub is None


# ── cold install: the lookup is repeated under the bootstrap lock ───────────


@pytest.mark.asyncio
async def test_the_first_account_of_an_install_stores_the_id(
    session_factory, google_config, monkeypatch
) -> None:
    monkeypatch.setattr(app_settings, "app_env", "development")
    await _seed_default_plan(session_factory)
    _google(monkeypatch, id=SUB)
    user_id = _signed_in_as(_sign_in(session_factory))
    assert (await _row(session_factory, user_id)).google_sub == SUB


@pytest.mark.asyncio
@pytest.mark.parametrize("winner, outcome", [
    ({"email": "renamed@example.com", "google_sub": SUB}, "signed-in"),
    ({"email": EMAIL, "google_sub": OTHER_SUB}, "refused"),
    ({"email": EMAIL}, "linked"),
], ids=["same-id", "same-email-other-id", "same-email-no-id"])
async def test_an_account_created_while_waiting_for_the_lock_is_checked_again(
    session_factory, google_config, monkeypatch, winner, outcome
) -> None:
    """FENCE. Kills: repeating only the email lookup under the lock, or
    deciding the refusal before it."""
    monkeypatch.setattr(app_settings, "app_env", "development")
    await _seed_default_plan(session_factory)
    _google(monkeypatch, id=SUB)
    created: list[int] = []

    @asynccontextmanager
    async def lock(db):
        created.append(await _seed(session_factory, **winner))
        yield db

    monkeypatch.setattr(auth_module, "_bootstrap_lock", lock)
    res = _sign_in(session_factory)
    assert await _count(session_factory, User) == 1
    if outcome == "refused":
        await _assert_refused(
            session_factory, res, code="account_mismatch", reason="account_mismatch"
        )
        return
    assert _signed_in_as(res) == created[0]
    assert (await _row(session_factory, created[0])).google_sub == SUB


# ── step-up ─────────────────────────────────────────────────────────────────


def _step_up(factory, user_id: int):
    action = next(iter(STEPUP_ACTIONS))
    state = f"stepup:{user_id}:nonce:{action}"
    with TestClient(_make_app(factory)) as client:
        client.cookies.set("oauth_state", state)
        return client.get(
            "/api/v1/auth/sso-stepup/callback", params={"code": "dummy", "state": state},
            follow_redirects=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"id": OTHER_SUB}, {}], ids=["other-id", "no-id"])
async def test_step_up_refuses_another_google_account(
    session_factory, google_config, monkeypatch, payload
) -> None:
    """FENCE. Kills: comparing the email only."""
    user_id = await _seed(session_factory, google_sub=SUB)
    _google(monkeypatch, **payload)
    res = _step_up(session_factory, user_id)
    assert res.status_code == 307
    assert res.headers["location"].endswith("?sso_stepup_error=email_mismatch")
    assert (await _row(session_factory, user_id)).stepup_token is None
    rows = await _audit_rows(session_factory, event_type=STEPUP_FAILED)
    assert [r.detail for r in rows] == [{"reason": "account_mismatch"}]


@pytest.mark.asyncio
async def test_step_up_accepts_the_same_id_after_a_google_email_change(
    session_factory, google_config, monkeypatch
) -> None:
    """FENCE. Kills: requiring the email as well, which would lock out a user
    whose Google address changed."""
    user_id = await _seed(session_factory, google_sub=SUB)
    _google(monkeypatch, email="renamed@example.com", id=SUB)
    res = _step_up(session_factory, user_id)
    assert "#stepup_token=" in res.headers["location"]
    assert (await _row(session_factory, user_id)).stepup_token is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("email, accepted", [(EMAIL, True), ("other@example.com", False)])
async def test_step_up_of_an_unlinked_user_compares_the_email_and_links_nothing(
    session_factory, google_config, monkeypatch, email, accepted
) -> None:
    user_id = await _seed(session_factory)
    _google(monkeypatch, email=email, id=SUB)
    res = _step_up(session_factory, user_id)
    assert ("#stepup_token=" in res.headers["location"]) is accepted
    assert (await _row(session_factory, user_id)).google_sub is None


# ── what clears the id, and what keeps it ───────────────────────────────────


def _link_during_bcrypt(monkeypatch, module, factory, user_id: int) -> None:
    """A Google sign-in links the row while the handler hashes a password,
    after the handler loaded the row as unlinked."""
    real = module.run_bcrypt

    async def _hash(*args: Any):
        async with factory() as rival:
            await rival.execute(update(User).where(User.id == user_id).values(google_sub=SUB))
            await rival.commit()
        return await real(*args)

    monkeypatch.setattr(module, "run_bcrypt", _hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True], ids=["linked-before", "linked-after-load"])
async def test_a_password_reset_clears_the_id(session_factory, monkeypatch, late) -> None:
    """FENCE. Kills: keeping the id, and a plain ``None`` over a row loaded as
    NULL (no UPDATE is sent, so a link that landed since would survive)."""
    user_id = await _seed(session_factory, google_sub=None if late else SUB)
    if late:
        _link_during_bcrypt(monkeypatch, auth_module, session_factory, user_id)
    with TestClient(_make_app(session_factory)) as client:
        res = client.post("/api/v1/auth/reset-password", json={
            "token": create_password_reset_token(user_id, EMAIL),
            "new_password": "fresh-strong-password",
        })
    assert res.status_code == 200, res.text
    assert (await _row(session_factory, user_id)).google_sub is None


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True], ids=["linked-before", "linked-after-load"])
async def test_an_email_change_clears_the_id(session_factory, monkeypatch, late) -> None:
    """FENCE. Same two wrong implementations as the password reset."""
    new_email = "alice.new@example.com"
    user_id = await _seed(
        session_factory, google_sub=None if late else SUB, pending_email=new_email
    )
    if late:
        promote = auth_module._promote_pending_email

        async def _raced(*args: Any, **kwargs: Any):
            async with session_factory() as rival:
                await rival.execute(update(User).where(User.id == user_id).values(google_sub=SUB))
                await rival.commit()
            return await promote(*args, **kwargs)

        monkeypatch.setattr(auth_module, "_promote_pending_email", _raced)
    with TestClient(_make_app(session_factory)) as client:
        res = client.post(
            "/api/v1/auth/verify-email",
            json={"token": create_email_verification_token(user_id, new_email)},
        )
    assert res.status_code == 200, res.text
    row = await _row(session_factory, user_id)
    assert (row.email, row.google_sub) == (new_email, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True], ids=["linked-before", "linked-after-load"])
async def test_reactivation_through_an_invitation_clears_the_id(
    session_factory, monkeypatch, late
) -> None:
    owner_id = await _seed(session_factory, email="owner@example.com")
    org_id = (await _row(session_factory, owner_id)).org_id
    member_id = await _seed(
        session_factory, org_id=org_id, role=Role.MEMBER, is_active=False,
        google_sub=None if late else SUB,
    )

    if late:
        _link_during_bcrypt(monkeypatch, invitation_service, session_factory, member_id)
    async with session_factory() as db:
        inv = await invitation_service.create_invitation(
            db, org_id=org_id, created_by=owner_id, email=EMAIL, role=Role.MEMBER
        )
        await db.commit()
        token = create_invitation_token(inv.id, inv.email)
    async with session_factory() as db:
        await invitation_service.accept_invitation(
            db, token=token, username="alice", password="brand-new-pw-1234"
        )
        await db.commit()
    row = await _row(session_factory, member_id)
    assert (row.is_active, row.google_sub) == (True, None)


@pytest.mark.asyncio
async def test_an_admin_reactivation_keeps_the_id(
    session_factory, google_config, monkeypatch
) -> None:
    """FENCE. Kills: clearing the id on deactivation, after which the admin's
    Reactivate would leave the row open to a link by another Google account."""
    owner_id = await _seed(session_factory, email="owner@example.com")
    owner = await _row(session_factory, owner_id)
    member_id = await _seed(
        session_factory, org_id=owner.org_id, role=Role.MEMBER, google_sub=SUB
    )
    async with session_factory() as db:
        await invitation_service.remove_member(
            db, org_id=owner.org_id, target_user_id=member_id, current_user=owner
        )
        await db.commit()
    for is_active in (True, False, True):
        async with session_factory() as db:
            await admin_org_members_service.update_member(
                db, actor=owner, org_id=owner.org_id, user_id=member_id, is_active=is_active
            )
            await db.commit()
    assert (await _row(session_factory, member_id)).google_sub == SUB
    _google(monkeypatch, id=OTHER_SUB)
    await _assert_refused(
        session_factory, _sign_in(session_factory),
        code="account_mismatch", reason="account_mismatch",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target_sub", [None, OTHER_SUB], ids=["target-unlinked", "target-linked"])
async def test_a_merge_does_not_move_the_id(session_factory, target_sub) -> None:
    """FENCE. Kills: carrying the source's id over to the target."""
    target_id = await _seed(session_factory, google_sub=target_sub)
    org_id = (await _row(session_factory, target_id)).org_id
    source_id = await _seed(
        session_factory, email="duplicate@example.com", org_id=org_id, google_sub=SUB
    )
    async with session_factory() as db:
        await user_merge_service.merge_users(
            db, source_user_id=source_id, target_user_id=target_id
        )
        await db.commit()
    assert (await _row(session_factory, target_id)).google_sub == target_sub
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).where(User.google_sub == SUB)) == 0


@pytest.mark.asyncio
async def test_the_audit_trail_never_carries_the_id(
    session_factory, google_config, monkeypatch
) -> None:
    """GUARD. A refusal and a link say what happened, not which Google id."""
    await _seed(session_factory)
    _google(monkeypatch, id=SUB)
    _sign_in(session_factory)
    _google(monkeypatch, id=OTHER_SUB)
    _sign_in(session_factory)
    async with session_factory() as db:
        rows = (await db.scalars(select(AuditEvent))).all()
    assert len(rows) == 2
    assert not any(s in str(r.detail) for r in rows for s in (SUB, OTHER_SUB))
