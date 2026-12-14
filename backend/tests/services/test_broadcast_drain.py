"""Tests for the Mailgun BATCH send-drain engine (2026-07-19 batch revision,
spec ``2026-07-18-admin-email-broadcast-design.md`` R1-R5 / MA1-MA7).

The drain now iterates BATCHES, not rows: each batch is claimed to ``sent``
BEFORE one ``send_batch`` Mailgun call (R2, claim-before-send), and a non-2xx
result reverts exactly that batch ``sent → failed``. ``send_batch`` is mocked
throughout (``app.services.broadcast_service.send_batch``); no real Mailgun.

Covers, with pacing monkeypatched to 0:
- single batch: every ``pending`` → ``sent``, ``send_batch`` called ONCE, its
  ``to_list`` == all recipient emails, ``recipient_variables`` keys == ``to_list``,
  counters + ``status=completed``;
- multi-batch: ``broadcast_batch_size`` = 2 with 5 recipients → ``send_batch``
  called 3 times, pacing awaited BETWEEN batches, all ``sent``;
- rejected batch: one batch is CONCLUSIVELY refused → those rows ``failed``,
  the rest ``sent``, drain still ``completed``; a later ``resume`` re-batches the
  failed rows (below the attempts cap) and, on success, they become ``sent``;
- indeterminate batch (TBD-330): an UNANSWERED send leaves its rows ``sent``
  with the reason in ``error``, and ``resume`` will not re-send them; the
  resume predicate additionally refuses any row a Mailgun webhook has already
  reported on (``delivery_status IS NOT NULL``), in the SELECT *and* in the
  claim UPDATE;
- lapsed user (Ruling 9): a user flipped inactive post-materialization is
  ``skipped`` and EXCLUDED from ``send_batch``'s ``to_list``;
- concurrency (Ruling 14a): ``launch_drain`` twice for the same id runs ONE
  drain — the distinct addresses across every ``send_batch`` call equal the
  distinct pending recipients (the in-process registry blocks the 2nd launch);
- attempts cap (Ruling 14b): a ``failed`` row at ``broadcast_max_attempts`` is
  not re-batched by ``resume``;
- claim-before-send (R2): rows are already ``sent`` in the DB by the time
  ``send_batch`` is invoked (the mock inspects the DB mid-call);
- drain-raise observed (Ruling 14e): an unhandled drain error is logged by the
  done-callback, the task is removed from ``_DRAIN_TASKS`` and the broadcast
  ``status`` is ``failed``.

Uses an in-memory aiosqlite engine (same fixture pattern as the other broadcast
service tests) so no running MySQL / docker-compose stack is required.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import json

import pytest
import pytest_asyncio
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.email_broadcast import (
    SEGMENT_ACTIVE_VERIFIED,
    BroadcastStatus,
    EmailBroadcast,
    EmailBroadcastRecipient,
    RecipientStatus,
)
from app.models.user import Organization, Role, User
from app.security import hash_password
from app.services import broadcast_service
from app.services.email_service import BatchSendResult, SendDisposition
from tests.broadcast_drains import quiesce_broadcast_drains

# ``send_batch`` returns a TYPED result, not a bool (TBD-330). Every mock
# here hands back one of these three. A stale mock still returning a bare
# ``True`` raises ``AttributeError`` on ``.disposition`` rather than silently
# reading as a success — that loudness is the whole point of the typed shape.
ACCEPTED = BatchSendResult(SendDisposition.ACCEPTED)
REJECTED = BatchSendResult(SendDisposition.REJECTED, "mailgun refused it")
INDETERMINATE = BatchSendResult(
    SendDisposition.INDETERMINATE, "no answer from Mailgun within the deadline"
)


@pytest_asyncio.fixture
async def session_factory():
    """⚠ UNFENCED DEFENSIVE CODE (TBD-358). Read this before trusting it.

    The quiesce below must run BEFORE ``engine.dispose()``, and on a fixture
    that finalizes BEFORE the autouse ``_clean_registries`` — pytest sets
    autouse fixtures up first and so tears them down LAST, i.e. after this
    engine is gone, which is why the cancel lives here and not there.

    But nothing tests that. Measured: inverting these two lines, or deleting
    the quiesce outright, leaves this file 22/22 GREEN. An earlier version of
    this docstring pointed at
    ``tests/routers/test_admin_broadcasts.py::
    test_session_factory_quiesces_pending_drains_before_disposing`` as "the
    fence for the equivalent ordering". That was FALSE, and it is exactly the
    shape of claim that gets believed on sight: that fence lives in the router
    module and drives the ROUTER module's context manager. It cannot see this
    finalizer at all.

    Left unfenced deliberately, rather than mirrored with a near-duplicate
    ordering fence, because there is no defect behind it. Measured on
    unmodified ``main``, counting ``Event loop is closed`` per run: this file
    alone leaks 0, twice; the router file alone leaks 4, twice. Every launch
    site in THIS file already awaits its own task explicitly, so the quiesce
    is redundancy against a FUTURE test that forgets to — worth keeping, not
    worth a second copy of the router suite's fence machinery. If a test here
    ever does leak, fence it then, and mirror ``_broadcast_session_factory``
    plus ``_spy_broadcast_session_factory`` from the router module to do it.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(Engine, "connect")
    def _fk_on(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await quiesce_broadcast_drains()
        await engine.dispose()


@pytest.fixture(autouse=True)
def _fast_pacing(monkeypatch):
    """No real sleeping between batches."""
    monkeypatch.setattr(broadcast_service.settings, "broadcast_pacing_seconds", 0)


@pytest.fixture(autouse=True)
def _clean_registries():
    """Isolate the module-level drain registries between tests.

    ⚠ Clearing is ISOLATION, never cleanup (TBD-358) — ``_DRAIN_TASKS`` holds
    the only strong reference to a live drain task, so clearing it while a
    task is pending is exactly what the set exists to prevent. The
    cancel-and-await lives in ``session_factory``'s finalizer, which runs
    before this one and while the engine is still alive.
    """
    broadcast_service._ACTIVE_DRAINS.clear()
    broadcast_service._DRAIN_TASKS.clear()
    yield
    broadcast_service._ACTIVE_DRAINS.clear()
    broadcast_service._DRAIN_TASKS.clear()


async def _seed(session_factory, recipients, *, subject="Hi", body="Hi {first_name},"):
    """Create an Org, one User per recipient spec, a SENDING broadcast, and a
    recipient row per user.

    ``recipients`` is a list of dicts with keys: ``first_name`` (str|None),
    ``is_active`` (bool), ``email_verified`` (bool), optional ``attempts``,
    optional ``status`` (a ``RecipientStatus``, default ``PENDING``),
    optional ``delivery_status`` (str|None, default None — the state of a
    row no Mailgun webhook has reported on yet), optional ``error`` (str|None,
    default None — a verdict left behind by a PREVIOUS drain attempt).
    Returns ``(broadcast_id, [user_ids], [recipient_ids])``.
    """
    async with session_factory() as db:
        org = Organization(name="TestOrg", billing_cycle_day=1)
        db.add(org)
        await db.flush()

        users = []
        for i, spec in enumerate(recipients):
            user = User(
                username=f"user{i}",
                email=f"user{i}@x.io",
                first_name=spec.get("first_name", f"User{i}"),
                password_hash=hash_password("pw-1234567"),
                org_id=org.id,
                role=Role.MEMBER if i else Role.OWNER,
                is_active=spec.get("is_active", True),
                email_verified=spec.get("email_verified", True),
            )
            users.append(user)
        db.add_all(users)
        await db.flush()

        broadcast = EmailBroadcast(
            subject=subject,
            body_template=body,
            segment=SEGMENT_ACTIVE_VERIFIED,
            status=BroadcastStatus.SENDING,
        )
        db.add(broadcast)
        await db.flush()

        recipient_rows = []
        for user, spec in zip(users, recipients):
            r = EmailBroadcastRecipient(
                broadcast_id=broadcast.id,
                user_id=user.id,
                email=user.email,
                first_name=user.first_name,
                status=spec.get("status", RecipientStatus.PENDING),
                attempts=spec.get("attempts", 0),
                delivery_status=spec.get("delivery_status"),
                error=spec.get("error"),
            )
            recipient_rows.append(r)
        db.add_all(recipient_rows)
        broadcast.total_recipients = len(recipient_rows)
        await db.commit()

        return (
            broadcast.id,
            [u.id for u in users],
            [r.id for r in recipient_rows],
        )


async def _get_broadcast(session_factory, broadcast_id):
    async with session_factory() as db:
        return (
            await db.execute(
                select(EmailBroadcast).where(EmailBroadcast.id == broadcast_id)
            )
        ).scalar_one()


async def _recipient_statuses(session_factory, broadcast_id):
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(EmailBroadcastRecipient.email, EmailBroadcastRecipient.status)
                .where(EmailBroadcastRecipient.broadcast_id == broadcast_id)
                .order_by(EmailBroadcastRecipient.id)
            )
        ).all()
    return {email: status for email, status in rows}


async def _recipient_rows(session_factory, broadcast_id):
    """``{email: EmailBroadcastRecipient}`` — for fences that need to read
    ``error`` / ``attempts`` / ``delivery_status``, not just ``status``."""
    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(EmailBroadcastRecipient)
                    .where(EmailBroadcastRecipient.broadcast_id == broadcast_id)
                    .order_by(EmailBroadcastRecipient.id)
                )
            )
            .scalars()
            .all()
        )
    return {r.email: r for r in rows}


@pytest.mark.asyncio
async def test_drain_single_batch_sends_all_pending(session_factory, monkeypatch):
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert all(s == RecipientStatus.SENT for s in statuses.values())

    # One Mailgun batch call covering all three recipients.
    assert send_mock.await_count == 1
    call = send_mock.await_args
    to_list = call.args[0]
    recipient_variables = call.args[4]
    assert set(to_list) == {"user0@x.io", "user1@x.io", "user2@x.io"}
    # MA2: the recipient-variables map keys exactly match ``to_list``.
    assert set(recipient_variables.keys()) == set(to_list)
    # Body tokens (not a per-recipient render) are passed through.
    assert "%recipient.first_name_html%" in call.args[2]
    assert "%recipient.first_name_text%" in call.args[3]

    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 3
    assert b.failed_count == 0
    assert b.skipped_count == 0
    assert b.status == BroadcastStatus.COMPLETED
    assert b.completed_at is not None


@pytest.mark.asyncio
async def test_drain_multi_batch_paces_between_batches(session_factory, monkeypatch):
    """``broadcast_batch_size`` = 2 with 5 recipients → 3 batches, ``send_batch``
    called 3 times, and pacing awaited BETWEEN batches (2 sleeps, never after the
    last)."""
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    monkeypatch.setattr(broadcast_service.settings, "broadcast_batch_size", 2)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(broadcast_service.asyncio, "sleep", sleep_mock)

    broadcast_id, _users, _recips = await _seed(
        session_factory, [{}, {}, {}, {}, {}]
    )

    await broadcast_service._drain(session_factory, broadcast_id)

    # Three batches: [0,1] [2,3] [4].
    assert send_mock.await_count == 3
    batch_sizes = [len(c.args[0]) for c in send_mock.await_args_list]
    assert batch_sizes == [2, 2, 1]
    # Pacing awaited strictly BETWEEN batches: 3 batches → 2 sleeps.
    assert sleep_mock.await_count == 2

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert all(s == RecipientStatus.SENT for s in statuses.values())
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 5
    assert b.status == BroadcastStatus.COMPLETED


@pytest.mark.asyncio
async def test_drain_failed_batch_then_resume(session_factory, monkeypatch):
    """A batch Mailgun CONCLUSIVELY REJECTED marks those rows ``failed``
    while the rest are ``sent`` and the drain still completes; a later ``resume``
    re-batches the failed rows (below cap) and, on success, they become
    ``sent``.

    TBD-330 narrowed this test's premise. It used to say "returns False",
    which covered both a conclusive refusal and an unanswered send; only the
    first licenses ``failed``. The unanswered case is fenced separately by
    ``test_indeterminate_batch_stays_sent_and_resume_leaves_it_alone``.
    """
    monkeypatch.setattr(broadcast_service.settings, "broadcast_batch_size", 2)

    async def _fail_first_batch(to_list, *_a, **_k):
        # Batch [user0, user1] is refused; batch [user2] succeeds.
        return ACCEPTED if "user0@x.io" not in to_list else REJECTED

    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(side_effect=_fail_first_batch)
    )
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert statuses["user0@x.io"] == RecipientStatus.FAILED
    assert statuses["user1@x.io"] == RecipientStatus.FAILED
    assert statuses["user2@x.io"] == RecipientStatus.SENT
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 1
    assert b.failed_count == 2
    # A failed batch never halts the drain; no pending rows remain → completed.
    assert b.status == BroadcastStatus.COMPLETED

    # Resume: the two failed rows (attempts=1, below cap) are re-batched and now
    # succeed.
    resume_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", resume_mock)

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert all(s == RecipientStatus.SENT for s in statuses.values())
    # Only the failed pair was re-batched (user2 already sent, not re-listed).
    assert resume_mock.await_count == 1
    assert set(resume_mock.await_args.args[0]) == {"user0@x.io", "user1@x.io"}
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 3
    assert b.failed_count == 0
    assert b.status == BroadcastStatus.COMPLETED


@pytest.mark.asyncio
async def test_drain_skips_lapsed_user_excluded_from_batch(session_factory, monkeypatch):
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    # user index 1 is deactivated AFTER materialization (row still PENDING).
    broadcast_id, user_ids, _recips = await _seed(session_factory, [{}, {}, {}])
    async with session_factory() as db:
        await db.execute(
            update(User).where(User.id == user_ids[1]).values(is_active=False)
        )
        await db.commit()

    await broadcast_service._drain(session_factory, broadcast_id)

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert statuses["user1@x.io"] == RecipientStatus.SKIPPED
    assert statuses["user0@x.io"] == RecipientStatus.SENT
    assert statuses["user2@x.io"] == RecipientStatus.SENT

    # The lapsed user is EXCLUDED from the batch's ``to_list`` and vars map.
    assert send_mock.await_count == 1
    to_list = send_mock.await_args.args[0]
    recipient_variables = send_mock.await_args.args[4]
    assert "user1@x.io" not in to_list
    assert set(to_list) == {"user0@x.io", "user2@x.io"}
    assert set(recipient_variables.keys()) == set(to_list)

    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 2
    assert b.skipped_count == 1
    assert b.status == BroadcastStatus.COMPLETED


@pytest.mark.asyncio
async def test_launch_drain_twice_runs_single_drain(session_factory, monkeypatch):
    """``launch_drain`` twice for the same id → one drain; the distinct addresses
    across every ``send_batch`` call equal the distinct pending recipients (the
    registry blocks the 2nd launch, so no address is sent twice)."""
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    broadcast_id, _users, _recips = await _seed(
        session_factory, [{}, {}, {}, {}]
    )

    broadcast_service.launch_drain(session_factory, broadcast_id)
    # Second launch for the same id must be an idempotent no-op (registry).
    broadcast_service.launch_drain(session_factory, broadcast_id)

    tasks = list(broadcast_service._DRAIN_TASKS)
    assert len(tasks) == 1
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)  # let the done-callback flush

    # Every distinct address appears exactly once across all batch calls.
    all_addresses = [addr for c in send_mock.await_args_list for addr in c.args[0]]
    assert sorted(all_addresses) == [
        "user0@x.io",
        "user1@x.io",
        "user2@x.io",
        "user3@x.io",
    ]
    assert len(all_addresses) == len(set(all_addresses))  # no double-send

    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 4
    assert b.status == BroadcastStatus.COMPLETED
    # Registry cleaned up by the done-callback.
    assert broadcast_id not in broadcast_service._ACTIVE_DRAINS


@pytest.mark.asyncio
async def test_resume_does_not_rebatch_failed_at_cap(session_factory, monkeypatch):
    """A ``failed`` row already at ``broadcast_max_attempts`` is not re-batched
    by ``resume``.

    G2 — REGRESSION GUARD, not a fence. ``delivery_status`` is seeded
    explicitly as ``None`` so the attempts cap is what is under test here:
    TBD-330 added a second suppressing term to the same predicate, and a
    reader must be able to see at a glance that this row is being held back
    by the cap and not by that term.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    max_attempts = broadcast_service.settings.broadcast_max_attempts
    # user0 FAILED at the cap (must NOT be re-batched); user1 FAILED below cap.
    broadcast_id, _users, _recips = await _seed(
        session_factory,
        [
            {
                "status": RecipientStatus.FAILED,
                "attempts": max_attempts,
                "delivery_status": None,
            },
            {
                "status": RecipientStatus.FAILED,
                "attempts": 1,
                "delivery_status": None,
            },
        ],
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert statuses["user0@x.io"] == RecipientStatus.FAILED  # capped, untouched
    assert statuses["user1@x.io"] == RecipientStatus.SENT
    # Only the below-cap row was batched.
    assert send_mock.await_count == 1
    assert set(send_mock.await_args.args[0]) == {"user1@x.io"}
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 1
    assert b.failed_count == 1
    # No pending rows remain (capped row is FAILED), so the broadcast is done.
    assert b.status == BroadcastStatus.COMPLETED


@pytest.mark.asyncio
async def test_resume_leaves_pending_at_cap_and_stays_sending(session_factory, monkeypatch):
    """A ``pending`` row already at the cap is not re-batched and keeps the
    broadcast in ``sending`` (there is still an un-sent recipient).

    G2 — REGRESSION GUARD, not a fence. See the sibling above for why
    ``delivery_status`` is seeded explicitly.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    max_attempts = broadcast_service.settings.broadcast_max_attempts
    broadcast_id, _users, _recips = await _seed(
        session_factory,
        [
            {"attempts": max_attempts, "delivery_status": None},
            {"attempts": 0, "delivery_status": None},
        ],
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert statuses["user0@x.io"] == RecipientStatus.PENDING  # capped, untouched
    assert statuses["user1@x.io"] == RecipientStatus.SENT
    assert send_mock.await_count == 1
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 1
    # A pending (capped) row remains, so the broadcast stays SENDING.
    assert b.status == BroadcastStatus.SENDING


@pytest.mark.asyncio
async def test_claim_before_send(session_factory, monkeypatch):
    """R2: the whole survivor set is claimed ``sent`` and COMMITTED before the
    Mailgun call — so a poller (here, the ``send_batch`` mock itself) opening a
    fresh session mid-call already sees the rows as ``sent``."""
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}, {}])

    observed: list[RecipientStatus] = []

    async def _inspect(to_list, *_a, **_k):
        async with session_factory() as poll_db:
            rows = (
                await poll_db.execute(
                    select(EmailBroadcastRecipient.status).where(
                        EmailBroadcastRecipient.broadcast_id == broadcast_id
                    )
                )
            ).scalars().all()
        observed.extend(rows)
        return ACCEPTED

    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(side_effect=_inspect)
    )

    await broadcast_service._drain(session_factory, broadcast_id)

    # Every row was already ``sent`` at the instant ``send_batch`` was invoked.
    assert observed == [RecipientStatus.SENT] * 3
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.sent_count == 3
    assert b.status == BroadcastStatus.COMPLETED


@pytest.mark.parametrize(
    "subject",
    [
        pytest.param("Enjoy 50% off this week", id="stray_percent"),
        pytest.param("Hi %recipient.bogus%", id="unknown_recipient_token"),
    ],
)
@pytest.mark.asyncio
async def test_drain_rejects_hazardous_subject_before_sending(
    session_factory, monkeypatch, subject
):
    """MA1 covers the SUBJECT too, not just the bodies.

    Mailgun substitutes recipient-variables across the whole payload, subject
    included, so a stray ``%`` or an unpopulated ``%recipient.X%`` there is
    the same hazard it is in the body. The drain must refuse before any
    Mailgun call happens.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    broadcast_id, _users, _recips = await _seed(
        session_factory, [{}, {}], subject=subject
    )

    with pytest.raises(ValueError):
        await broadcast_service._drain(session_factory, broadcast_id)

    assert send_mock.await_count == 0
    # Nothing was claimed: every row is still pending and retryable.
    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert all(s == RecipientStatus.PENDING for s in statuses.values())
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.status == BroadcastStatus.FAILED


@pytest.mark.asyncio
async def test_drain_skips_batch_when_claim_rowcount_short(
    session_factory, monkeypatch, log_lines
):
    """R2 safety net: if the claim UPDATE does not cover every survivor, the
    batch is rolled back and SKIPPED rather than sent.

    Simulated by advancing one row's status out of the expected set between
    the SELECT and the claim — the claim's ``status IN (expected)`` predicate
    then matches one row fewer than we are about to hand Mailgun, which is
    exactly the 'send to someone we did not claim' hazard.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)

    broadcast_id, _users, recipient_ids = await _seed(session_factory, [{}, {}])

    # Slip a status change in between the SELECT and the claim UPDATE by
    # hooking the segment re-check, which runs in that exact window.
    real_check = broadcast_service._user_still_targetable
    advanced = False

    async def _advance_then_check(db, user_id):
        nonlocal advanced
        result = await real_check(db, user_id)
        if not advanced:
            advanced = True
            async with session_factory() as other:
                await other.execute(
                    update(EmailBroadcastRecipient)
                    .where(EmailBroadcastRecipient.id == recipient_ids[0])
                    .values(status=RecipientStatus.SENT)
                )
                await other.commit()
        return result

    monkeypatch.setattr(
        broadcast_service, "_user_still_targetable", _advance_then_check
    )

    await broadcast_service._drain(session_factory, broadcast_id)

    # The short claim means the batch is never handed to Mailgun.
    assert send_mock.await_count == 0
    logged = [ln for ln in log_lines() if ln["msg"] == "broadcast_batch_claim_mismatch"]
    assert len(logged) == 1 and logged[0]["level"] == "ERROR"
    assert logged[0]["expected"] == 2
    assert logged[0]["actual"] == 1
    # The un-advanced row stayed pending (claim rolled back), so a resume can
    # still pick it up.
    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert statuses["user1@x.io"] == RecipientStatus.PENDING


@pytest.mark.asyncio
async def test_drain_raise_observed_by_done_callback(session_factory, monkeypatch, log_lines):
    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(return_value=ACCEPTED)
    )
    # Force an unhandled drain error: body tokenization happens once, up front,
    # outside any per-batch guard, so a raising build_batch_bodies crashes the
    # whole drain and the wrapper flips status=FAILED + re-raises.
    def _boom(*_a, **_k):
        raise RuntimeError("tokenize exploded")

    monkeypatch.setattr(broadcast_service, "build_batch_bodies", _boom)

    broadcast_id, _users, _recips = await _seed(session_factory, [{}])

    broadcast_service.launch_drain(session_factory, broadcast_id)
    task = next(iter(broadcast_service._DRAIN_TASKS))
    with pytest.raises(RuntimeError, match="tokenize exploded"):
        await task
    await asyncio.sleep(0)  # let the done-callback run

    # Done-callback logged the failure and cleaned up the registries.
    assert [ln["msg"] for ln in log_lines() if ln["level"] == "ERROR"] == ["broadcast_drain_failed"]
    assert task not in broadcast_service._DRAIN_TASKS
    assert broadcast_id not in broadcast_service._ACTIVE_DRAINS
    # The wrapper flipped the broadcast to FAILED before re-raising.
    b = await _get_broadcast(session_factory, broadcast_id)
    assert b.status == BroadcastStatus.FAILED


# ─── TBD-330: an UNANSWERED batch is not a failed batch ─────────────────
#
# ``failed`` is an assertion that Mailgun did not accept the message. The
# drain used to write it for every falsy ``send_batch`` return, including
# the 20s aggregate deadline — a state informationally identical to a crash
# mid-call, which R2 already rules is NOT retried by ``resume``. The result
# was: 1000 rows reverted to ``failed`` with a permanently-NULL
# ``delivery_status``, an operator clicking Resume, and 1000 duplicates.
#
# F2 and F3 are a PAIR and must be read together. F2 alone is satisfied by
# an implementation that never reverts anything; F3 is what kills that.


@pytest.mark.asyncio
async def test_indeterminate_batch_stays_sent_and_resume_leaves_it_alone(
    session_factory, monkeypatch, log_lines
):
    """F2. An INDETERMINATE batch leaves its rows ``sent``, records the
    specific reason in ``error``, and a later resume does not touch them."""
    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(return_value=INDETERMINATE)
    )
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    rows = await _recipient_rows(session_factory, broadcast_id)
    assert [r.status for r in rows.values()] == [RecipientStatus.SENT] * 3
    # Claimed exactly once. Not reverted, so not re-claimable either.
    assert [r.attempts for r in rows.values()] == [1, 1, 1]
    # The typed reason reaches a queryable column, not just the logs. This
    # is the assertion an implementation that merely "does not revert" fails:
    # leaving the rows alone is necessary but not sufficient, the operator
    # still has to be able to find out WHICH batch is unresolved.
    for r in rows.values():
        assert r.error == INDETERMINATE.reason

    # F8: emitted at ERROR, carrying broadcast_id + count, and NO addresses.
    # ``info`` would sort it with ``broadcast_batch_sent`` — an unresolved
    # delivery question must not look like a success.
    lines = log_lines()
    events = [ln for ln in lines if ln["msg"] == "broadcast_batch_indeterminate"]
    assert len(events) == 1 and events[0]["level"] == "ERROR"  # ERROR, never INFO
    assert events[0]["broadcast_id"] == broadcast_id
    assert events[0]["count"] == 3
    # MA5: counts, never addresses (on every rendered line, not just this one).
    for addr in ("user0@x.io", "user1@x.io", "user2@x.io"):
        assert addr not in json.dumps(lines)

    # And the headline: a Resume click cannot re-send them.
    resume_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", resume_mock)

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    assert resume_mock.await_count == 0
    rows = await _recipient_rows(session_factory, broadcast_id)
    assert [r.status for r in rows.values()] == [RecipientStatus.SENT] * 3
    assert [r.attempts for r in rows.values()] == [1, 1, 1]


@pytest.mark.asyncio
async def test_rejected_batch_still_reverts_and_still_resumes(
    session_factory, monkeypatch
):
    """F3 — MANDATORY CONTROL, not a coverage claim.

    Its job is to kill the implementation that passes F2 by never reverting
    anything at all. A CONCLUSIVE rejection (Mailgun parsed the batch and
    refused it, or MA2 refused to issue the request) still has to revert
    ``sent → failed`` and still has to be re-sendable by a resume — that is
    the behaviour TBD-330 must preserve, not remove.

    Note this control CANNOT be green against unmodified ``main`` as the
    spec's fence table assumed: once ``send_batch`` returns a typed result,
    ``main``'s drain reads the object as truthy and never reverts. The
    control's value is unchanged — it constrains this branch's
    implementation from the opposite side of F2 — but it is a fence on the
    new contract, not a replay of the old one.
    """
    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(return_value=REJECTED)
    )
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    rows = await _recipient_rows(session_factory, broadcast_id)
    assert [r.status for r in rows.values()] == [RecipientStatus.FAILED] * 3
    # The typed reason replaces the old generic "send_batch returned a
    # falsy result", which said nothing about WHY.
    for r in rows.values():
        assert r.error == REJECTED.reason

    resume_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", resume_mock)

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    assert resume_mock.await_count == 1
    assert set(resume_mock.await_args.args[0]) == {
        "user0@x.io",
        "user1@x.io",
        "user2@x.io",
    }
    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert all(s == RecipientStatus.SENT for s in statuses.values())


# ─── TBD-330: ``error`` carries the CURRENT attempt's verdict, never a
#     stale one ────────────────────────────────────────────────────────
#
# The whole tri-state design leans on ``error``: an INDETERMINATE batch
# changes no status, no counter and no UI element, so the ONLY way an
# operator learns a batch is unresolved is the query
# ``status='sent' AND error IS NOT NULL`` (that is what the comment on
# ``RecipientResponse.error`` promises).
#
# Which makes a stale ``error`` a correctness bug, not cosmetics. The
# ACCEPTED path writes nothing at all, so unless the CLAIM clears the
# column, this sequence is possible:
#
#   REJECTED  → row ``failed`` + "mailgun refused it"
#   operator fixes the cause, clicks Resume
#   re-claimed → ``sent``
#   ACCEPTED  → nothing written
#   ⇒ final row: ``status='sent'``, ``error='mailgun refused it'``
#
# which is BYTE-IDENTICAL to a genuinely indeterminate row and puts a
# false positive into the one query that is supposed to answer the
# question. The pair below pins both directions: the stale verdict must be
# gone, and the CURRENT attempt's verdict must survive.


@pytest.mark.asyncio
async def test_reclaim_clears_the_previous_attempts_error(
    session_factory, monkeypatch
):
    """A rejection reason must not outlive the attempt that produced it.

    Direction 1 of the pair. Seeds the post-REJECTED state directly (three
    ``failed`` rows each carrying a rejection reason), resumes into an
    ACCEPTED send, and asserts the reason is GONE — including via the
    literal unresolved-population query an operator would run.
    """
    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(return_value=ACCEPTED)
    )
    stale = "mailgun refused it"
    broadcast_id, _users, _recips = await _seed(
        session_factory,
        [
            {"status": RecipientStatus.FAILED, "attempts": 1, "error": stale},
            {"status": RecipientStatus.FAILED, "attempts": 1, "error": stale},
            {"status": RecipientStatus.FAILED, "attempts": 1, "error": stale},
        ],
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    rows = await _recipient_rows(session_factory, broadcast_id)
    assert [r.status for r in rows.values()] == [RecipientStatus.SENT] * 3
    assert [r.attempts for r in rows.values()] == [2, 2, 2]
    for r in rows.values():
        assert r.error is None, (
            "the previous attempt's rejection reason survived a successful "
            f"re-send: {r.error!r}"
        )

    # The operator's actual query for "which batches are unresolved?". A
    # stale reason makes this return rows that were in fact delivered
    # cleanly, which is the failure mode that matters.
    async with session_factory() as db:
        unresolved = (
            (
                await db.execute(
                    select(EmailBroadcastRecipient.email).where(
                        EmailBroadcastRecipient.broadcast_id == broadcast_id,
                        EmailBroadcastRecipient.status == RecipientStatus.SENT,
                        EmailBroadcastRecipient.error.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert list(unresolved) == []


@pytest.mark.asyncio
async def test_reclaim_does_not_erase_the_reason_the_current_attempt_wrote(
    session_factory, monkeypatch
):
    """MANDATORY CONTROL — direction 2 of the pair.

    Its job is to kill the implementation that satisfies the test above by
    clearing ``error`` unconditionally in the WRONG place (after the send,
    or on every write). The clear belongs at the CLAIM, which commits
    BEFORE the Mailgun call, so it cannot race the reason the same attempt
    is about to write. Same seeded stale reason, but the resumed send comes
    back INDETERMINATE: the stale string must be gone AND the fresh one
    must be present.

    Without this control, ``.values(error=None)`` placed anywhere at all
    passes — including somewhere that silently discards every reason the
    tri-state design exists to record.
    """
    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(return_value=INDETERMINATE)
    )
    stale = "mailgun refused it"
    broadcast_id, _users, _recips = await _seed(
        session_factory,
        [
            {"status": RecipientStatus.FAILED, "attempts": 1, "error": stale},
            {"status": RecipientStatus.FAILED, "attempts": 1, "error": stale},
        ],
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    rows = await _recipient_rows(session_factory, broadcast_id)
    assert [r.status for r in rows.values()] == [RecipientStatus.SENT] * 2
    for r in rows.values():
        assert r.error == INDETERMINATE.reason
        # Belt and braces: the two strings are genuinely different, so the
        # assertion above cannot be satisfied by the stale value surviving.
        assert r.error != stale


# ─── TBD-330: a row Mailgun has already reported on is never re-sent ────
#
# ``delivery_status`` has exactly one producer, ``mailgun_webhook.map_event``,
# and its value set is closed: delivered / bounced_temporary /
# bounced_permanent / complained, or NULL for "no event recorded". EVERY
# non-NULL value suppresses a re-send — ``delivered`` would duplicate,
# ``bounced_temporary`` would stack a second message on top of Mailgun's own
# internal retry, ``bounced_permanent`` is the fastest way to get a sending
# domain throttled, and ``complained`` is the worst available action. The
# "safe to re-send" set is empty, so the discriminator is NON-NULLNESS, not
# membership in some subset of values.
#
# ⚠ Which is why the term must be ``IS NULL`` and never a value list. A
# ``delivery_status NOT IN ('delivered', ...)`` predicate evaluates to SQL
# NULL for a NULL row, so the row is EXCLUDED and resume sends to nobody —
# a bug that passes any naive "no duplicates" assertion. F4(b) exists for
# exactly that, and asserts the exact ``to_list`` SET rather than a count.


@pytest.mark.asyncio
async def test_resume_sends_only_the_row_no_webhook_has_reported_on(
    session_factory, monkeypatch
):
    """F4. Four ``failed`` rows, one per ``delivery_status`` state, resumed
    in ONE call. The NULL row IS re-sent (the control that keeps the
    predicate from being polarity-flipped); the three reported-on rows are
    not. Asserts the exact address set — the count alone is identical for
    'resumed everybody' and 'resumed the right one'."""
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    broadcast_id, _users, _recips = await _seed(
        session_factory,
        [
            {"status": RecipientStatus.FAILED, "attempts": 1, "delivery_status": None},
            {
                "status": RecipientStatus.FAILED,
                "attempts": 1,
                "delivery_status": "delivered",
            },
            {
                "status": RecipientStatus.FAILED,
                "attempts": 1,
                "delivery_status": "complained",
            },
            {
                "status": RecipientStatus.FAILED,
                "attempts": 1,
                "delivery_status": "bounced_permanent",
            },
        ],
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    assert send_mock.await_count == 1
    assert set(send_mock.await_args.args[0]) == {"user0@x.io"}

    rows = await _recipient_rows(session_factory, broadcast_id)
    # DoD-4 control: the genuinely-unreported row IS still re-sent.
    assert rows["user0@x.io"].status == RecipientStatus.SENT
    assert rows["user0@x.io"].attempts == 2
    # The reported-on rows are untouched — not re-sent, not re-claimed, and
    # (TBD-330 §4) not "reconciled" to some other status either.
    for email in ("user1@x.io", "user2@x.io", "user3@x.io"):
        assert rows[email].status == RecipientStatus.FAILED
        assert rows[email].attempts == 1


@pytest.mark.asyncio
async def test_claim_refuses_a_row_that_gained_delivery_status_mid_flight(
    session_factory, monkeypatch, log_lines
):
    """F5 — the half-fix killer.

    The SELECT, the per-row segment re-check loop (one await plus a commit
    per row, up to 1000 round-trips) and the claim UPDATE are separated by
    real time, during which the webhook sink keeps accepting events. A fix
    that adds the term to the SELECT only is internally consistent and
    passes F4 in full, while leaving the door wide open.

    The existing rowcount-mismatch guard does NOT save a SELECT-only fix:
    without the term on the claim, the UPDATE matches every ``survivor_id``
    regardless of ``delivery_status``, so ``claimed == len(survivor_ids)``,
    the guard never fires, and the just-delivered row is mailed.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)

    broadcast_id, _users, recipient_ids = await _seed(
        session_factory,
        [
            {"status": RecipientStatus.FAILED, "attempts": 1},
            {"status": RecipientStatus.FAILED, "attempts": 1},
        ],
    )

    # Land a ``delivered`` webhook in the window between the SELECT and the
    # claim, by hooking the segment re-check which runs in exactly that gap.
    real_check = broadcast_service._user_still_targetable
    landed = False

    async def _land_webhook_then_check(db, user_id):
        nonlocal landed
        result = await real_check(db, user_id)
        if not landed:
            landed = True
            async with session_factory() as other:
                await other.execute(
                    update(EmailBroadcastRecipient)
                    .where(EmailBroadcastRecipient.id == recipient_ids[0])
                    .values(delivery_status="delivered")
                )
                await other.commit()
        return result

    monkeypatch.setattr(
        broadcast_service, "_user_still_targetable", _land_webhook_then_check
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    # Nothing was handed to Mailgun at all: the claim came up one row short,
    # so the whole batch was rolled back and skipped.
    assert send_mock.await_count == 0
    logged = [ln for ln in log_lines() if ln["msg"] == "broadcast_batch_claim_mismatch"]
    assert len(logged) == 1 and logged[0]["level"] == "ERROR"
    assert logged[0]["expected"] == 2
    assert logged[0]["actual"] == 1

    rows = await _recipient_rows(session_factory, broadcast_id)
    # The delivered row keeps its outcome and is never re-sent.
    assert rows["user0@x.io"].delivery_status == "delivered"
    assert rows["user0@x.io"].attempts == 1
    # The innocent row was NOT consumed: the claim rolled back, so it is
    # still eligible for the next resume. That is the documented liveness
    # cost of putting the term on the claim, not a lost recipient.
    assert rows["user1@x.io"].status == RecipientStatus.FAILED
    assert rows["user1@x.io"].attempts == 1


@pytest.mark.asyncio
async def test_resume_claim_refuses_a_row_that_reached_the_attempts_cap_mid_flight(
    session_factory, monkeypatch, log_lines
):
    """TBD-637 F3. Another pod's resume bumps a row to the cap between this
    drain's SELECT and its claim; the claim must not take it (attempt max+1)."""
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    cap = broadcast_service.settings.broadcast_max_attempts

    broadcast_id, _users, recipient_ids = await _seed(
        session_factory,
        [
            {"status": RecipientStatus.FAILED, "attempts": cap - 1},
            {"status": RecipientStatus.FAILED, "attempts": cap - 1},
        ],
    )

    real_check = broadcast_service._user_still_targetable
    bumped = False

    async def _bump_then_check(db, user_id):
        nonlocal bumped
        result = await real_check(db, user_id)
        if not bumped:
            bumped = True
            async with session_factory() as other:
                await other.execute(
                    update(EmailBroadcastRecipient)
                    .where(EmailBroadcastRecipient.id == recipient_ids[0])
                    .values(attempts=cap)
                )
                await other.commit()
        return result

    monkeypatch.setattr(broadcast_service, "_user_still_targetable", _bump_then_check)

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    assert send_mock.await_count == 0
    rows = await _recipient_rows(session_factory, broadcast_id)
    assert rows["user0@x.io"].status == RecipientStatus.FAILED
    assert rows["user0@x.io"].attempts == cap
    assert rows["user1@x.io"].attempts == cap - 1


@pytest.mark.asyncio
async def test_failed_row_with_a_delivery_status_is_left_exactly_as_it_is(
    session_factory, monkeypatch
):
    """F7. Pins TBD-330 §4 in BOTH directions.

    (a) The ``failed`` + ``delivered`` row must not be re-sent — deleting
        the ``is_(None)`` term reddens this.
    (b) Its ``status`` must ALSO be left alone. The ruling is that no
        reconcile UPDATE ships: ``status`` has exactly one writer (this
        drain) and ``delivery_status`` has exactly one writer (the webhook),
        and a reconcile would add a third writer to ``status`` for a row
        population that is verifiably zero. Adding one reddens this.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    broadcast_id, _users, _recips = await _seed(
        session_factory,
        [
            {
                "status": RecipientStatus.FAILED,
                "attempts": 1,
                "delivery_status": "delivered",
            },
            {"status": RecipientStatus.FAILED, "attempts": 1},
        ],
    )

    await broadcast_service.resume_pending(session_factory, broadcast_id)

    # The paired positive: the NULL row WAS sent, so this is not passing
    # because nothing happened at all.
    assert send_mock.await_count == 1
    assert set(send_mock.await_args.args[0]) == {"user1@x.io"}

    rows = await _recipient_rows(session_factory, broadcast_id)
    assert rows["user0@x.io"].status == RecipientStatus.FAILED
    assert rows["user0@x.io"].delivery_status == "delivered"
    assert rows["user0@x.io"].attempts == 1
    assert rows["user1@x.io"].status == RecipientStatus.SENT


@pytest.mark.asyncio
async def test_fresh_drain_still_sends_rows_with_no_delivery_status(
    session_factory, monkeypatch
):
    """G1 — REGRESSION GUARD, **not a fence**. Do not count it as coverage.

    On the fresh-send path the ``delivery_status IS NULL`` term is vacuous
    by construction: a ``pending`` row was never claimed, so no Mailgun
    message exists for a webhook to report on, so the column is always NULL
    there. The term ships on that path as an invariant only. This guard
    exists solely to catch a future edit that inverts the term's polarity
    and silently stops every fresh send.
    """
    send_mock = AsyncMock(return_value=ACCEPTED)
    monkeypatch.setattr(broadcast_service, "send_batch", send_mock)
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    assert set(send_mock.await_args.args[0]) == {"user0@x.io", "user1@x.io"}
    statuses = await _recipient_statuses(session_factory, broadcast_id)
    assert all(s == RecipientStatus.SENT for s in statuses.values())


# ── drain-task teardown + registry observability (TBD-358) ──────────────


@pytest.mark.asyncio
async def test_quiesce_cancels_and_awaits_a_still_pending_drain(
    session_factory, monkeypatch
):
    """FENCE (TBD-358). Kills the clear-only teardown.

    The named wrong implementation is the one both broadcast test modules
    shipped: an autouse ``_clean_registries`` whose teardown is nothing but
    ``_ACTIVE_DRAINS.clear(); _DRAIN_TASKS.clear()``. ``_DRAIN_TASKS`` exists
    to hold the ONE strong reference that stops the GC collecting a task
    mid-flight (``broadcast_service.py``, Ruling 1), so clearing it while a
    task is pending drops that reference on a live task — the direct cause of
    ``Task was destroyed but it is pending!`` and ``RuntimeError: Event loop
    is closed``. Clearing is strictly worse than doing nothing.

    Non-vacuity, deliberately:

    * The drain is REAL — a real ``launch_drain`` into a real
      ``_run_drain_loop``, blocked at the ``send_batch`` call on an
      ``asyncio.Event`` that is NEVER set. With ``broadcast_pacing_seconds=0``
      and the fast ``AsyncMock`` used everywhere else in this file, a drain
      finishes on its own long before teardown, so a fence built on one would
      be green against the clear-only implementation too.
    * The assertion is ``task.done()`` / ``task.cancelled()``, NOT
      "``_DRAIN_TASKS`` is empty" — the clear-only implementation empties it
      just as thoroughly, which is what makes that check vacuous.
    * It does not go anywhere near the ``Task was destroyed but it is
      pending!`` stderr string: that is emitted by the GC through the loop's
      exception handler at a nondeterministic moment, so keying on it is
      flaky in both directions.
    """
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}])

    entered = asyncio.Event()
    never_released = asyncio.Event()

    async def blocking_send_batch(*_args, **_kwargs):
        entered.set()
        await never_released.wait()
        return ACCEPTED

    monkeypatch.setattr(broadcast_service, "send_batch", blocking_send_batch)

    broadcast_service.launch_drain(session_factory, broadcast_id)
    await asyncio.wait_for(entered.wait(), timeout=5.0)
    task = next(iter(broadcast_service._DRAIN_TASKS))
    assert not task.done(), "precondition: the drain must be provably pending"

    settled = await quiesce_broadcast_drains()

    assert task in settled
    assert task.done(), (
        "the teardown dropped the strong reference to a still-PENDING drain "
        "task instead of cancelling and awaiting it"
    )
    assert task.cancelled()
    assert broadcast_service._DRAIN_TASKS == set()
    assert broadcast_service._ACTIVE_DRAINS == set()


@pytest.mark.asyncio
async def test_launch_on_an_already_active_id_logs_the_skip(
    session_factory, monkeypatch, log_lines
):
    """FENCE (TBD-358, DoD item 2). Kills the SILENT ``_ACTIVE_DRAINS`` return.

    The ruling: the early return itself stays. It is the Ruling 3b
    mutual-exclusion guard and changing it would re-open double-send. What is
    wrong is that it was SILENT — no task, no log, no signal. A stale registry
    entry (one whose task died without its done-callback running, which is
    precisely what the drain-task leak this ticket fixes can produce) then
    turns every later launch for that id into a no-op, and anything
    downstream that assumes "a drain ran" passes VACUOUSLY. So the fix is
    observability, not behaviour.

    The entry is PRE-SEEDED on purpose. Calling ``launch_drain`` twice does
    not reproduce the hazard — that is the healthy concurrent-launch path,
    already covered by ``test_launch_drain_twice_runs_single_drain``, and the
    clearing fixture means a genuinely stale entry never survives into a test.
    The defect is a registry entry with no live task behind it, so the test
    constructs exactly that.

    Read as the rendered line (the ``log_lines`` fixture), which is what production prints.
    """
    stale_id = 4242
    broadcast_service._ACTIVE_DRAINS.add(stale_id)

    broadcast_service.launch_drain(session_factory, stale_id)

    # GUARD (not the fence): the Ruling 3b no-op still holds — no second task.
    assert broadcast_service._DRAIN_TASKS == set()

    skips = [ln for ln in log_lines() if ln["msg"] == "broadcast_drain_already_active"]
    assert skips, "a launch skipped because of the registry must be observable"
    assert skips[0]["broadcast_id"] == stale_id


# ─── TBD-825: a failed send's error text never reaches the row or the logs ──


def _every_column(row: EmailBroadcastRecipient) -> str:
    """Every column of a recipient row, rendered, so a leak cannot hide in one."""
    return json.dumps(
        {c.name: str(getattr(row, c.name)) for c in row.__table__.columns}
    )


@pytest.mark.asyncio
async def test_send_batch_raising_stores_and_logs_only_the_summary(
    session_factory, monkeypatch, log_lines
):
    """(b) The drain's own ``except`` around ``send_batch``: the stored reason
    and the ``broadcast_batch_indeterminate`` record hold the class and the
    status, never the exception's message."""
    from tests.services.test_batch_send_error_redaction import SECRET, _status_error

    monkeypatch.setattr(
        broadcast_service, "send_batch", AsyncMock(side_effect=_status_error(503))
    )
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    rows = await _recipient_rows(session_factory, broadcast_id)
    # Disposition untouched: unknown answer, rows stay ``sent``, not re-sent.
    assert [r.status for r in rows.values()] == [RecipientStatus.SENT] * 2
    for r in rows.values():
        assert r.error == (
            "send_batch raised (HTTPStatusError status=503); Mailgun's answer "
            "is unknown, so these rows are NOT re-sent"
        )
        assert "SECRET" not in _every_column(r)
    lines = log_lines()
    events = [ln for ln in lines if ln["msg"] == "broadcast_batch_indeterminate"]
    assert len(events) == 1
    assert events[0]["reason"] == rows["user0@x.io"].error
    assert SECRET not in json.dumps(lines)


@pytest.mark.asyncio
async def test_real_send_batch_failure_leaves_no_secret_in_row_or_logs(
    session_factory, monkeypatch, log_lines
):
    """(a)+(b) end to end: the real ``send_batch`` classifies a 4xx whose
    message holds SECRET as REJECTED; the rows revert to ``failed`` with the
    summary only, and no log record carries SECRET in its message or extras."""
    from tests.services.test_batch_send_error_redaction import (
        SECRET,
        _install_exploding_transport,
        _prod_mailgun,
        _status_error,
    )

    _prod_mailgun(monkeypatch)
    _install_exploding_transport(monkeypatch, _status_error(400))
    broadcast_id, _users, _recips = await _seed(session_factory, [{}, {}])

    await broadcast_service._drain(session_factory, broadcast_id)

    rows = await _recipient_rows(session_factory, broadcast_id)
    assert [r.status for r in rows.values()] == [RecipientStatus.FAILED] * 2
    for r in rows.values():
        assert r.error == (
            "Mailgun did not accept the batch (HTTPStatusError status=400); "
            "nothing was queued"
        )
        assert "SECRET" not in _every_column(r)
    lines = log_lines()
    assert [ln for ln in lines if ln["msg"] == "broadcast_batch_failed"]
    assert SECRET not in json.dumps(lines)
