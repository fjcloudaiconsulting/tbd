"""Scheduler jobs commit first and email after their session closes (TBD-454).

Every emailing job runs through the real ``run_all_due``, because the runner
owns the session: calling ``job.run`` directly would not show when the session
closes. The database is a file, so the fake sender's own connection sees only
COMMITTED rows. A shared in-memory connection would see the uncommitted ones
and pass either way.
"""
from __future__ import annotations

import datetime
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base
from app.models.account import Account, AccountType
from app.models.audit_event import AuditEvent
from app.models.billing import BillingPeriod
from app.models.notification import Notification
from app.models.user import Organization, Role, User
from app.services import notification_service
from app.services.scheduler import audit as sched_audit
from app.services.scheduler import runner
from app.services.scheduler.jobs import cc_statement_close, recurring_generation
from app.services.scheduler.jobs.billing_close import BillingCloseJob
from app.services.scheduler.jobs.billing_reminder import BillingReminderJob
from app.services.scheduler.jobs.cc_statement_close import CcStatementCloseJob
from app.services.scheduler.jobs.recurring_generation import RecurringGenerationJob

TODAY = datetime.date(2026, 7, 25)
# Two members get email, one opted out of every non-security email.
MAILED = ["a@test.io", "b@test.io"]
MEMBERS = 3


@dataclass
class _Send:
    to: str
    title: str
    body: str
    open_sessions: int
    committed_rows: int


class _Outbox:
    """Fake Mailgun: records the state of the world at the moment of each send."""

    def __init__(self, factory):
        self.factory = factory
        self.open_sessions = 0
        self.sends: list[_Send] = []
        self.fail = False

    @asynccontextmanager
    async def session(self):
        """The runner's ``session_factory``, counted."""
        self.open_sessions += 1
        try:
            async with self.factory() as db:
                yield db
        finally:
            self.open_sessions -= 1

    async def send(self, to, *, title, body, link_url=None):
        async with self.factory() as db:
            rows = await db.scalar(select(func.count()).select_from(Notification))
        self.sends.append(_Send(to, title, body, self.open_sessions, rows))
        if self.fail:
            raise RuntimeError("mailgun down")
        return True


@pytest_asyncio.fixture
async def outbox(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/jobs.db")

    @event.listens_for(engine.sync_engine, "savepoint")
    def _begin_first(conn, _name):
        # pysqlite opens no transaction before a SAVEPOINT, so RELEASE would
        # commit the row and every assertion below would be about nothing.
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    box = _Outbox(factory)
    monkeypatch.setattr(sched_audit, "async_session", factory)
    monkeypatch.setattr(notification_service, "send_notification_email", box.send)
    yield box
    await engine.dispose()


async def _seed_org(factory) -> int:
    """Billing day 25, open period one cycle behind TODAY, three members."""
    async with factory() as db:
        org = Organization(name="Acme", billing_cycle_day=25)
        db.add(org)
        await db.flush()
        db.add(BillingPeriod(org_id=org.id, start_date=datetime.date(2026, 6, 25)))
        for name in ("a", "b", "muted"):
            user = User(
                org_id=org.id, username=name, email=f"{name}@test.io", password_hash="x",
                role=Role.MEMBER, is_active=True, email_verified=True,
            )
            db.add(user)
            await db.flush()
            if name == "muted":
                prefs = notification_service._default_preferences(user.id)
                prefs.email_org_activity = prefs.email_cc_statement = False
                db.add(prefs)
        await db.commit()
        return org.id


async def _seed_card(factory, org_id: int, name: str, owed: str) -> int:
    async with factory() as db:
        kind = await db.scalar(select(AccountType).where(AccountType.org_id == org_id))
        if kind is None:
            kind = AccountType(org_id=org_id, name="Credit Card", slug="credit_card", is_system=True)
            db.add(kind)
            await db.flush()
        card = Account(
            org_id=org_id, name=name, account_type_id=kind.id, balance=Decimal("0.00"),
            currency="EUR", is_active=True, close_day=20, opening_balance=Decimal(owed),
            created_at=datetime.datetime(2020, 1, 1),
        )
        db.add(card)
        await db.commit()
        return card.id


async def _count(factory, model, *where) -> int:
    async with factory() as db:
        return await db.scalar(select(func.count()).select_from(model).where(*where))


async def _tick(box: _Outbox, job, today: datetime.date = TODAY) -> None:
    await runner.run_all_due(today, session_factory=box.session, registry=[job])


async def _setup_cc_close(factory, org_id, monkeypatch):
    await _seed_card(factory, org_id, "Amex Gold", "-240.00")


async def _setup_nothing(factory, org_id, monkeypatch):
    return None


async def _setup_recurring(factory, org_id, monkeypatch):
    async def due(self, db, org, today):
        return True

    async def generate(db, org_id, today):
        return {"generated": 2, "settled": 1}

    monkeypatch.setattr(RecurringGenerationJob, "is_due", due)
    monkeypatch.setattr(recurring_generation, "generate_due_transactions", generate)


@pytest.mark.parametrize("fail", [False, True], ids=["mailgun_up", "mailgun_down"])
@pytest.mark.parametrize(
    ("job", "today", "setup"),
    [
        (CcStatementCloseJob(), TODAY, _setup_cc_close),
        (BillingCloseJob(), TODAY, _setup_nothing),
        (BillingReminderJob(), datetime.date(2026, 7, 23), _setup_nothing),
        (RecurringGenerationJob(), TODAY, _setup_recurring),
    ],
    ids=lambda v: getattr(v, "job_type", None),
)
async def test_job_emails_go_out_after_the_session_closes(outbox, monkeypatch, job, today, setup, fail):
    """Kills: sending inside the session, deferring and then dropping the
    emails, ignoring the email preference, one failed send stopping the rest."""
    org_id = await _seed_org(outbox.factory)
    await setup(outbox.factory, org_id, monkeypatch)
    outbox.fail = fail

    await _tick(outbox, job, today)

    assert sorted(s.to for s in outbox.sends) == MAILED
    assert [s.open_sessions for s in outbox.sends] == [0, 0]
    # Every in-app row was already committed when the first email went out.
    assert [s.committed_rows for s in outbox.sends] == [MEMBERS, MEMBERS]
    assert await _count(outbox.factory, Notification) == MEMBERS
    assert await _count(
        outbox.factory, AuditEvent, AuditEvent.event_type == f"scheduler.{job.job_type}.failure"
    ) == 0


async def test_failed_send_does_not_rearm_the_statement_close_alert(outbox):
    """Commit first, then a dead Mailgun: the marker and the in-app rows stay,
    and the next tick has nothing to do."""
    org_id = await _seed_org(outbox.factory)
    await _seed_card(outbox.factory, org_id, "Amex Gold", "-240.00")
    outbox.fail = True
    job = CcStatementCloseJob()

    await _tick(outbox, job)

    assert [s.committed_rows for s in outbox.sends] == [MEMBERS, MEMBERS]
    marker = AuditEvent.event_type == sched_audit.CC_CLOSED_EVENT_TYPE
    assert await _count(outbox.factory, AuditEvent, marker) == 1

    outbox.fail = False
    await _tick(outbox, job)

    assert len(outbox.sends) == 2
    assert await _count(outbox.factory, Notification) == MEMBERS
    assert await _count(outbox.factory, AuditEvent, marker) == 1


async def test_statement_close_emails_only_for_cards_that_owe(outbox):
    """The ``owed > 0`` rule and the no-amount email body survive the deferral."""
    org_id = await _seed_org(outbox.factory)
    await _seed_card(outbox.factory, org_id, "Owing Card", "-240.00")
    await _seed_card(outbox.factory, org_id, "Paid Card", "0.00")

    await _tick(outbox, CcStatementCloseJob())

    assert sorted(s.to for s in outbox.sends) == MAILED
    assert all(s.title.startswith("Owing Card") for s in outbox.sends)
    assert not any("240" in s.title + s.body for s in outbox.sends)
    assert await _count(outbox.factory, Notification) == 2 * MEMBERS
    assert await _count(outbox.factory, Notification, Notification.body.contains("240.00")) == MEMBERS


async def test_a_card_that_rolled_back_sends_no_email(outbox, monkeypatch):
    """A card whose commit fails must not mail: its in-app rows are gone.
    Kills: adding to the outgoing list before the commit succeeded."""
    org_id = await _seed_org(outbox.factory)
    await _seed_card(outbox.factory, org_id, "Bad Card", "-10.00")
    await _seed_card(outbox.factory, org_id, "Good Card", "-20.00")
    real = cc_statement_close.dispatch_notification_to_org_members
    failed: list[bool] = []

    async def then_fail_the_commit(db, **kwargs):
        written = await real(db, **kwargs)
        if kwargs["title"].startswith("Bad Card"):
            async def deadlock():
                del db.commit  # once
                failed.append(True)
                raise RuntimeError("deadlock")
            db.commit = deadlock
        return written

    monkeypatch.setattr(cc_statement_close, "dispatch_notification_to_org_members", then_fail_the_commit)
    await _tick(outbox, CcStatementCloseJob())

    assert failed == [True]
    assert sorted(s.to for s in outbox.sends) == MAILED
    assert all(s.title.startswith("Good Card") for s in outbox.sends)
    assert await _count(outbox.factory, Notification) == MEMBERS
