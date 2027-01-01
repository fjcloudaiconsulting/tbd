from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.transaction import TransactionStatus
from app.models.user import Organization
from app.services import notification_templates
from app.services.scheduler import runner
from app.services.scheduler.base import OUTCOME_NOOP, OUTCOME_SUCCESS
from app.services.scheduler.jobs import recurring_generation
from app.services.scheduler.jobs.recurring_generation import RecurringGenerationJob

from tests.services.test_auto_settle_from import _add, _add_pair, _expense
from tests.services.test_recurring_transfers import (  # noqa: F401  (seed: fixture)
    AMOUNT, TODAY, _balances, _create, _rows, seed,
)

DAY = datetime.timedelta(days=1)
DUE = datetime.date(2026, 7, 20)
PENDING, SETTLED = TransactionStatus.PENDING, TransactionStatus.SETTLED


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def test_not_due_when_no_templates(session_factory, monkeypatch):
    job = RecurringGenerationJob()
    async with session_factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org); await db.commit(); await db.refresh(org)
        assert await job.is_due(db, org, datetime.date(2026, 7, 4)) is False


async def test_run_noop_writes_no_audit_and_no_notify(session_factory, monkeypatch):
    job = RecurringGenerationJob()
    calls = {"audit": 0, "notify": 0}
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.generate_due_transactions",
        _fake_generate(generated=0, settled=0),
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.record_run",
        _counter(calls, "audit"),
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.dispatch_notification_to_org_members",
        _counter(calls, "notify"),
    )
    async with session_factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org); await db.commit(); await db.refresh(org)
        res = await job.run(db, org, datetime.date(2026, 7, 4))
    assert res.outcome == OUTCOME_NOOP
    assert calls == {"audit": 0, "notify": 0}


async def test_run_success_records_and_notifies(session_factory, monkeypatch):
    job = RecurringGenerationJob()
    calls = {"audit": 0, "notify": 0}
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.generate_due_transactions",
        _fake_generate(generated=2, settled=1),
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.record_run",
        _counter(calls, "audit", returns=42),
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.dispatch_notification_to_org_members",
        _counter(calls, "notify"),
    )
    async with session_factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org); await db.commit(); await db.refresh(org)
        res = await job.run(db, org, datetime.date(2026, 7, 4))
    assert res.outcome == OUTCOME_SUCCESS
    assert res.counts == {"generated": 2, "settled": 1, "pending": 0, "backfilled": 0}
    assert calls == {"audit": 1, "notify": 1}


# ─────────────────────────────────────────────────────────────────────────────
# TBD-284 — ONE TICK, ONE CLOCK.
# ─────────────────────────────────────────────────────────────────────────────

async def test_run_threads_the_ticks_clock_into_generation(session_factory, monkeypatch):
    """FENCE — ``run`` must hand the tick's ``today`` to the generation service.

    ``run`` used to call ``generate_due_transactions(db, org.id)`` with no
    ``today``, so the service re-read the wall clock. A tick that starts at
    23:59:59 then decides "there is work" against one day and MATERIALISES THE
    ROWS against the next -- a money row in the wrong billing period.

    The asserted value is a date the wall clock can never equal, so this fence
    cannot rot into a tautology and cannot become a date bomb.

    Wrong implementation killed: ``generate_due_transactions(db, org.id)``
    -> the fake records None and this goes red on the value.
    """
    seen: list = []
    job = RecurringGenerationJob()
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.generate_due_transactions",
        _fake_generate(generated=1, settled=0, sink=seen),
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.record_run",
        _counter({"a": 0}, "a", returns=1),
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.dispatch_notification_to_org_members",
        _counter({"n": 0}, "n"),
    )
    tick_day = datetime.date(2099, 3, 17)
    async with session_factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org); await db.commit(); await db.refresh(org)
        await job.run(db, org, tick_day)

    assert seen == [tick_day], (
        f"generation ran against {seen!r}, not the tick's clock {tick_day!r}"
    )


async def test_notification_reports_backfilled_rows(session_factory, monkeypatch):
    """fence (TBD-285) — the scheduler notification names back-dated rows.

    On the scheduler path nobody clicks Generate, so this body is the signal.
    Kills: a sentence that is always on (red at 0), never on (red at 2), a
    job that does not carry the count to the template (red at 2), "1 of them
    are" (red at 1), and a count missing from the audit detail / JobResult.
    """
    bodies: list[str] = []
    details: list[dict] = []
    results = []

    async def _dispatch(*a, **k):
        bodies.append(k["body"])

    async def _record(**k):
        details.append(k["detail"])
        return 1

    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.record_run", _record,
    )
    monkeypatch.setattr(
        "app.services.scheduler.jobs.recurring_generation.dispatch_notification_to_org_members",
        _dispatch,
    )
    job = RecurringGenerationJob()
    async with session_factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org); await db.commit(); await db.refresh(org)
        for backfilled in (2, 1, 0):
            monkeypatch.setattr(
                "app.services.scheduler.jobs.recurring_generation.generate_due_transactions",
                _fake_generate(generated=3, settled=0, backfilled=backfilled),
            )
            results.append(await job.run(db, org, datetime.date(2026, 7, 4)))

    assert len(bodies) == 3
    assert "2 of them are dated before the current billing cycle." in bodies[0]
    assert "1 of them is dated before the current billing cycle." in bodies[1]
    assert "dated before the current billing cycle" not in bodies[2]
    assert [d["backfilled"] for d in details] == [2, 1, 0]
    assert [r.counts["backfilled"] for r in results] == [2, 1, 0]


# ─────────────────────────────────────────────────────────────────────────────
# TBD-927 — a due auto-settle row is work, even with nothing left to write.
# ─────────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def db(tmp_path):
    """A file database, so what one session sees of another is committed.
    ``seed`` uses it too."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def ticks(db, monkeypatch):
    """``await ticks(day)`` runs one scheduler tick, as the runner does, and
    returns the (title, body) notifications it sent."""
    sent: list[tuple[str, str]] = []

    async def _record(**k):
        assert k["outcome"] == OUTCOME_SUCCESS, k["detail"]
        return 1

    async def _dispatch(*a, **k):
        sent.append((k["title"], k["body"]))

    monkeypatch.setattr(runner, "record_run", _record)
    monkeypatch.setattr(recurring_generation, "record_run", _record)
    monkeypatch.setattr(recurring_generation, "dispatch_notification_to_org_members", _dispatch)

    async def _tick(day):
        sent.clear()
        await runner.run_all_due(
            day, session_factory=_sessions(db), registry=[RecurringGenerationJob()],
        )
        return list(sent)
    return _tick


def _sessions(db):
    return async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)


async def _is_due(db, seed, day) -> bool:
    async with _sessions(db)() as s:
        return await RecurringGenerationJob().is_due(s, await s.get(Organization, seed["org_id"]), day)


@pytest.mark.parametrize("over", [{}, {"occurrence_count": 1}], ids=["open", "last instalment"])
@pytest.mark.parametrize("transfer", [False, True])
async def test_the_scheduler_settles_a_row_on_its_due_date(db, seed, ticks, transfer, over):
    """FENCE. The reported bug: the first tick of the cycle writes the row as
    pending, and no later tick of that cycle looked at it again.

    Wrong implementations: ``is_due`` asks only what is left to write (nothing
    settles on the due date), or looks only at series that still have an
    occurrence to deliver (the last instalment never settles)."""
    create = _create if transfer else _expense
    await create(db, seed, auto_settle=True, next_due_date=DUE, **over)
    before = await _balances(db, seed)

    assert len(await ticks(TODAY)) == 1
    assert {t.status for t in await _rows(db, seed["org_id"])} == {PENDING}
    assert await ticks(DUE - DAY) == []
    assert await _balances(db, seed) == before

    assert await ticks(DUE) == [(
        "Recurring transactions settled",
        "We settled 1 scheduled transaction(s) that reached their due date. "
        "Review them on your transactions page.",
    )]
    rows = await _rows(db, seed["org_id"])
    assert {(t.status, t.settled_date) for t in rows} == {(SETTLED, DUE)}
    moved = await _balances(db, seed)
    assert moved[seed["main"]] == before[seed["main"]] - AMOUNT
    assert moved[seed["savings"]] == before[seed["savings"]] + (AMOUNT if transfer else 0)

    assert not await _is_due(db, seed, DUE)
    assert await ticks(DUE + DAY) == []
    assert await _balances(db, seed) == moved


@pytest.mark.parametrize("case, due_on", [
    ("unmoved", DUE),
    ("moved later", DUE + 4 * DAY),
    ("moved earlier", DUE - 4 * DAY),
    ("pair with one leg later", DUE + 2 * DAY),
    ("series paused", DUE),
    ("skipped", None),
    ("already settled", None),
    ("auto-settle off", None),
    ("due before auto-settle was turned on", None),
])
async def test_is_due_agrees_with_the_sweep(db, seed, ticks, case, due_on):
    """FENCE. With nothing left to write, the job is due exactly on the days its
    run settles something: a looser ``is_due`` reports work on every tick
    forever, a stricter one leaves the row pending.

    Wrong implementations: a second predicate that misses the expected
    settlement, the waiting leg of a pair, a skipped row, or
    ``auto_settle_from``; the sweep not asked at all."""
    r = await _expense(db, seed, auto_settle=case != "auto-settle off")
    if case == "pair with one leg later":
        await _add_pair(db, seed, r.id, r.id, DUE, DUE + 2 * DAY)
    else:
        await _add(db, seed, r.id, DUE, "11.00", **{
            "moved later": {"settled_date": DUE + 4 * DAY},
            "moved earlier": {"settled_date": DUE - 4 * DAY},
            "skipped": {"reconciliation_state": "skipped"},
            "already settled": {"status": SETTLED, "settled_date": DUE},
        }.get(case, {}))
    if case == "due before auto-settle was turned on":
        r.auto_settle_from = DUE + DAY
    r.is_active = case != "series paused"
    await db.commit()

    for n in range(-5, 8):
        day = DUE + n * DAY
        assert await _is_due(db, seed, day) is (day == due_on), day
        assert len(await ticks(day)) == (day == due_on), day


async def test_is_due_ignores_another_orgs_due_row(db, seed):
    """FENCE. Wrong implementation: the sweep asked without this org's id."""
    r = await _expense(db, seed, auto_settle=True)
    await _add(db, seed, r.id, DUE, "11.00")
    other = Organization(name="Third", billing_cycle_day=1)
    db.add(other)
    await db.commit()
    assert await _is_due(db, seed, DUE)
    assert not await _is_due(db, {"org_id": other.id}, DUE)


async def test_run_settles_the_amount_saved_after_is_due(db, seed, ticks):
    """GUARD. ``is_due`` reads the rows unlocked in the session ``run`` then
    uses. An edit committed in between must reach the balance: ``run`` may not
    settle the copy ``is_due`` read."""
    r = await _expense(db, seed, auto_settle=True)
    tx = await _add(db, seed, r.id, DUE, "11.00")
    before = await _balances(db, seed)
    job = RecurringGenerationJob()
    async with _sessions(db)() as s:
        org = await s.get(Organization, seed["org_id"])
        assert await job.is_due(s, org, DUE)
        tx.amount = Decimal("47.00")
        await db.commit()
        await job.run(s, org, DUE)
    assert (await _balances(db, seed))[seed["main"]] == before[seed["main"]] - Decimal("47.00")


def test_a_run_that_wrote_something_keeps_its_wording():
    """GUARD. The settle-only copy is for runs that wrote nothing."""
    title, body, _ = notification_templates.scheduler_recurring_generated(generated=2, settled=1)
    assert title == "Recurring transactions generated"
    assert body == (
        "We added 2 scheduled transaction(s) to your ledger (1 already settled). "
        "Review them on your transactions page."
    )


def _fake_generate(*, generated, settled, sink=None, backfilled=0):
    # ``today`` defaults to None ON PURPOSE (TBD-284). If the job stops passing
    # the tick's clock, this fake still accepts the call and records None, so
    # the fence fails on the VALUE. A fake with a REQUIRED ``today`` would go
    # red with a TypeError for any signature change and green for a job that
    # passed the WRONG date -- which is the failure this ticket is about.
    async def _f(db, org_id, today=None):
        if sink is not None:
            sink.append(today)
        return {"generated": generated, "settled": settled, "pending": 0,
                "backfilled": backfilled, "period_end": "2026-07-31"}
    return _f


def _counter(store, key, returns=None):
    async def _f(*a, **k):
        store[key] += 1
        return returns
    return _f
