"""TBD-755 PR2 concurrency fences for binding a bank row to an occurrence, on REAL MySQL.

Run with OCCURRENCE_BIND_MYSQL_URL=mysql+aiomysql://... pointing at a
disposable database already at ``alembic upgrade head``. They need InnoDB row
locks, the UNIQUE ``bound_bank_tx_id`` and REPEATABLE READ, none of which
SQLite reproduces. Each fence races two real connections and then checks the
money: exactly one bank amount per bank row in ``accounts.balance``, and never
two occurrences on one due date. A loser may see InnoDB 1213 (the accepted
residuals); it is retried once, as a client resuming the request would.
"""
from __future__ import annotations

import asyncio
import datetime
import os
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import logs, tracing
from app.agent import recurring_tools, scenario_tools
from app.models.account import Account, AccountType
from app.models.category import Category, CategoryType
from app.models.import_batch import ImportBatch, ImportBatchStatus, ImportSourceFormat
from app.models.recurring import RecurringTransaction
from app.models.scenario import PlanGoal, Scenario, ScenarioStatus, ScenarioType
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization, User
from app.schemas.import_reconciliation import (
    ReconcileBatchRequest,
    ReconciliationState,
    ReconciliationTransition,
)
from app.schemas.import_schemas import ImportConfirmRequest, ImportConfirmRow
from app.schemas.recurring import RecurringCreate, RecurringUpdate
from app.schemas.transaction import PromoteToRecurringRequest, TransactionUpdate
from app.services import (
    category_service,
    import_service,
    org_data_service,
    plan_lifecycle_service,
    reconciliation_service,
    recurring_service,
    transaction_service,
)
from app.services.exceptions import ConflictError
from tests.services._mysql_retry import _retry_once

URL = os.environ.get("OCCURRENCE_BIND_MYSQL_URL")
if not URL:
    # CI sets REQUIRED=1, so a missing URL there is red, never a skip.
    if os.environ.get("OCCURRENCE_BIND_MYSQL_REQUIRED") == "1":
        raise RuntimeError("OCCURRENCE_BIND_MYSQL_URL is required here")
    pytestmark = pytest.mark.skipif(True, reason="OCCURRENCE_BIND_MYSQL_URL not set")

JUN_1 = datetime.date(2026, 6, 1)
JUN_29 = datetime.date(2026, 6, 29)
JUL_1 = datetime.date(2026, 7, 1)
MAY_29 = datetime.date(2026, 5, 29)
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
                await conn.execute(
                    text("UPDATE transactions SET linked_transaction_id = NULL, "
                         "bound_bank_tx_id = NULL WHERE org_id = :o"), {"o": org_id},
                )
                for table in ("plan_goals", "scenarios", "transactions",
                              "recurring_transactions", "import_batches",
                              "accounts", "categories", "account_types", "users"):
                    await conn.execute(
                        text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org_id}
                    )
                await conn.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org_id})
        await eng.dispose()


async def _seed(factory, *, next_due: datetime.date, generate_today: datetime.date | None) -> dict:
    async with factory() as db:
        org = Organization(name=f"Bind {uuid.uuid4()}", billing_cycle_day=1)
        db.add(org)
        await db.flush()
        _CREATED_ORGS.append(org.id)
        user = User(username=f"u{uuid.uuid4().hex[:12]}", email=f"{uuid.uuid4().hex[:12]}@example.com",
                    password_hash="x", org_id=org.id, is_superadmin=False)
        atype = AccountType(org_id=org.id, name="Checking", slug="checking", is_system=True)
        db.add_all([user, atype])
        await db.flush()
        account = Account(org_id=org.id, account_type_id=atype.id, name="Checking",
                          balance=Decimal("0"), currency="EUR")
        category = Category(org_id=org.id, name="General", slug="general", is_system=True,
                            type=CategoryType.BOTH)
        db.add_all([account, category])
        await db.flush()
        batch = ImportBatch(org_id=org.id, account_id=account.id,
                            source_format=ImportSourceFormat.CSV, file_name="seed.csv",
                            created_by_user_id=user.id, status=ImportBatchStatus.OPEN,
                            row_count=0, accepted_count=0, pending_count=0)
        db.add(batch)
        await db.commit()
        r = await recurring_service.create_recurring(
            db, org.id,
            RecurringCreate(account_id=account.id, category_id=category.id, description="Energy",
                            amount=Decimal("107.00"), type="expense", frequency="monthly",
                            next_due_date=next_due),
            today=JUN_1,
        )
        if generate_today:
            await recurring_service.generate_due_transactions(db, org.id, today=generate_today)
        return {"org_id": org.id, "user_id": user.id, "account_id": account.id,
                "category_id": category.id, "recurring_id": r.id, "batch_id": batch.id}


def _bind_body(seed, *, amount: str, on: datetime.date, due: datetime.date,
               occurrence_id: int | None) -> ImportConfirmRequest:
    return ImportConfirmRequest(
        account_id=seed["account_id"], default_category_id=seed["category_id"],
        file_name="bank.csv", source_format="csv", idempotency_key=uuid.uuid4().hex,
        rows=[ImportConfirmRow(
            row_number=1, date=on, description="Energy", amount=Decimal(amount), type="expense",
            action="bind_occurrence", bind_recurring_id=seed["recurring_id"],
            bind_due_date=due, bind_occurrence_id=occurrence_id,
        )],
    )


async def _confirm(factory, seed, body, today):
    async def go():
        async with factory() as db:
            return await import_service.execute_import(
                db, seed["org_id"], body, user_id=seed["user_id"], today=today,
            )
    return await _retry_once(go)


async def _state(factory, seed):
    async with factory() as db:
        balance = await db.scalar(select(Account.balance).where(Account.id == seed["account_id"]))
        rows = (await db.execute(
            select(Transaction).where(Transaction.org_id == seed["org_id"])
        )).scalars().all()
    return balance, rows


def _counted(rows) -> Decimal:
    """What the balance must be: every SETTLED row not one-way-linked away."""
    total = Decimal("0")
    for t in rows:
        if t.status != TransactionStatus.SETTLED or t.reconciliation_state in ("skipped", "rejected"):
            continue
        if t.linked_transaction_id is not None and t.bind_prev_status is not None:
            continue
        total += t.amount if t.type == TransactionType.INCOME else -t.amount
    return total


async def test_two_confirms_race_for_one_occurrence(factory):
    """The pre-lock and the UNIQUE back-pointer: one binds, the other row is
    imported plain. Never both bound, never a row lost."""
    seed = await _seed(factory, next_due=JUN_1, generate_today=JUN_1)
    async with factory() as db:
        occ_id = await db.scalar(select(Transaction.id).where(
            Transaction.recurring_id == seed["recurring_id"], Transaction.date == JUN_1))

    results = await asyncio.gather(
        _confirm(factory, seed, _bind_body(seed, amount="365.00", on=MAY_29, due=JUN_1,
                                           occurrence_id=occ_id), JUN_1),
        _confirm(factory, seed, _bind_body(seed, amount="300.00", on=MAY_29, due=JUN_1,
                                           occurrence_id=occ_id), JUN_1),
    )

    assert sorted(r.bound_count for r in results) == [0, 1]
    assert sorted(len(r.bind_fallbacks) for r in results) == [0, 1]
    balance, rows = await _state(factory, seed)
    assert balance == _counted(rows) == Decimal("-665.00")
    assert sum(1 for t in rows if t.bound_bank_tx_id is not None) == 1


def _seam(monkeypatch, module, name: str, task: str, event: asyncio.Event, *,
          hold: asyncio.Event | None = None) -> None:
    """Wrap ``module.name`` for the asyncio task named ``task`` only. Without
    ``hold``, set ``event`` on entry: that side has reached this call. With
    ``hold``, set ``event`` once the call returns, then wait for ``hold`` with
    the transaction and its row locks still open."""
    original = getattr(module, name)

    async def seam(*args, **kwargs):
        mine = asyncio.current_task().get_name() == task
        if mine and hold is None:
            event.set()
        result = await original(*args, **kwargs)
        if mine and hold is not None and not event.is_set():
            event.set()
            await hold.wait()
        return result

    monkeypatch.setattr(module, name, seam)


@pytest.mark.parametrize("first", ["bind", "generate"])
async def test_create_path_bind_races_generation(factory, monkeypatch, first):
    """Template lock: generation and the bind never both write 1 July.

    The interleaving is forced, not left to the scheduler (TBD-818). The first
    side stops holding the template lock with its 1 July work uncommitted, and
    is let go only once the second side's transaction is on its way to the
    template. Only the template ``FOR UPDATE`` then shows the second side the
    moved frontier; a plain read would write 1 July again.
    """
    seed = await _seed(factory, next_due=JUL_1, generate_today=None)
    held, go = asyncio.Event(), asyncio.Event()
    if first == "bind":
        _seam(monkeypatch, import_service, "_apply_confirm_rows", "bind", held, hold=go)
        # Generation's last read before it locks the templates.
        _seam(monkeypatch, recurring_service, "frontier_lower_bound", "generate", go)
    else:
        _seam(monkeypatch, recurring_service, "_create_occurrence", "generate", held, hold=go)
        _seam(monkeypatch, import_service, "lock_templates", "bind", go)

    async def bind():
        async with factory() as db:
            return await import_service.execute_import(
                db, seed["org_id"],
                _bind_body(seed, amount="365.00", on=JUN_29, due=JUL_1, occurrence_id=None),
                user_id=seed["user_id"], today=JUN_29,
            )

    async def generate():
        async with factory() as db:
            await recurring_service.generate_due_transactions(db, seed["org_id"], today=JUL_1)

    sides = {"bind": bind, "generate": generate}
    second = "generate" if first == "bind" else "bind"
    tasks: list[asyncio.Task] = []
    try:
        async with asyncio.timeout(30):
            tasks.append(asyncio.create_task(sides[first](), name=first))
            await held.wait()
            tasks.append(asyncio.create_task(sides[second](), name=second))
            done = dict(zip((first, second), await asyncio.gather(*tasks)))
    finally:
        # A stalled side would otherwise keep its locks and hang the fixture's cleanup.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert go.is_set()

    balance, rows = await _state(factory, seed)
    series = [t for t in rows if t.recurring_id == seed["recurring_id"]]
    assert len(series) == 1
    if first == "bind":
        assert done["bind"].bound_count == 1 and done["bind"].bind_fallbacks == []
        assert series[0].bound_bank_tx_id is not None
    else:
        # Generation wrote 1 July; the bind sees the frontier moved and imports plain.
        assert done["bind"].bound_count == 0 and len(done["bind"].bind_fallbacks) == 1
        assert series[0].bound_bank_tx_id is None
    # One bank row either way, and only its 365.00 in the balance.
    assert len([t for t in rows if t.recurring_id is None]) == 1
    assert balance == _counted(rows) == Decimal("-365.00")


async def test_a_deadlock_inside_a_savepoint_keeps_the_1213_reachable(factory):
    """TBD-819: the real error shape of a deadlock victim inside a SAVEPOINT.

    Two sessions, each in a transaction with a SAVEPOINT, lock the organization row and the
    account row in opposite order. InnoDB picks one victim and rolls its whole transaction back,
    so the victim's ROLLBACK TO SAVEPOINT fails with 1305. Triage must still see the 1213: in
    the log chain (``original_errno`` on the 1305 link) and in the trace's error summary.
    Ordered with events, no sleeps.
    """
    seed = await _seed(factory, next_due=JUL_1, generate_today=None)
    org_row = text("SELECT id FROM organizations WHERE id = :i FOR UPDATE"), {"i": seed["org_id"]}
    account_row = text("SELECT id FROM accounts WHERE id = :i FOR UPDATE"), {"i": seed["account_id"]}
    holds_first = {"a": asyncio.Event(), "b": asyncio.Event()}

    async def side(name: str, other: str, first, second) -> OperationalError | None:
        async with factory() as db:
            try:
                async with db.begin_nested():
                    await db.execute(*first)
                    holds_first[name].set()
                    await holds_first[other].wait()
                    await db.execute(*second)
            except OperationalError as exc:
                return exc
            finally:
                await db.rollback()
        return None

    try:
        async with asyncio.timeout(30):
            results = await asyncio.gather(
                side("a", "b", org_row, account_row),
                side("b", "a", account_row, org_row),
            )
    finally:
        for event in holds_first.values():
            event.set()

    victims = [exc for exc in results if exc is not None]
    assert len(victims) == 1, "InnoDB must pick exactly one deadlock victim"
    victim = victims[0]
    links = logs._chain(victim)
    assert any(
        link.get("errno") == logs.SAVEPOINT_DOES_NOT_EXIST and link.get("original_errno") == 1213
        for link in links
    ), links
    assert tracing.error_summary(victim).startswith("OperationalError errno=1213")


async def test_bind_races_a_reconcile_match(factory):
    """Occurrence row lock first on both paths: exactly one bank row settles it."""
    seed = await _seed(factory, next_due=JUN_1, generate_today=JUN_1)
    async with factory() as db:
        occ_id = await db.scalar(select(Transaction.id).where(
            Transaction.recurring_id == seed["recurring_id"], Transaction.date == JUN_1))
        other = Transaction(org_id=seed["org_id"], account_id=seed["account_id"],
                            category_id=seed["category_id"], description="Energy",
                            amount=Decimal("300.00"), type=TransactionType.EXPENSE,
                            status=TransactionStatus.SETTLED, date=MAY_29, settled_date=MAY_29,
                            is_imported=True, import_batch_id=seed["batch_id"],
                            reconciliation_state="pending_review")
        db.add(other)
        acct = await db.get(Account, seed["account_id"])
        acct.balance -= Decimal("300.00")
        batch = await db.get(ImportBatch, seed["batch_id"])
        batch.row_count, batch.pending_count = 1, 1
        await db.commit()
        other_id = other.id

    async def match():
        async def go():
            async with factory() as db:
                await reconciliation_service.reconcile_request(
                    db, org_id=seed["org_id"], batch_id=seed["batch_id"],
                    request=ReconcileBatchRequest(transitions=[ReconciliationTransition(
                        transaction_id=other_id, to_state=ReconciliationState.MATCHED,
                        match_with_transaction_id=occ_id,
                    )]),
                )
        try:
            await _retry_once(go)
        except Exception:
            pass  # the loser's 409 is the expected outcome

    await asyncio.gather(
        _confirm(factory, seed, _bind_body(seed, amount="365.00", on=MAY_29, due=JUN_1,
                                           occurrence_id=occ_id), JUN_1),
        match(),
    )

    balance, rows = await _state(factory, seed)
    occ = next(t for t in rows if t.id == occ_id)
    assert occ.bound_bank_tx_id is not None
    assert sum(1 for t in rows if t.bind_prev_status is not None) == 1
    assert balance == _counted(rows) == Decimal("-665.00")


@pytest.mark.parametrize("same_target", [True, False])
async def test_two_matches_of_one_bank_row_settle_one_hand_entry(factory, same_target):
    """TBD-861: both requests hold a snapshot from before either match. The
    loser must read the bank row as the winner left it, not from its snapshot."""
    seed = await _seed(factory, next_due=JUL_1, generate_today=None)
    async with factory() as db:
        common = dict(org_id=seed["org_id"], account_id=seed["account_id"],
                      category_id=seed["category_id"], type=TransactionType.EXPENSE, date=MAY_29)
        entries = [Transaction(**common, description=f"Hand {n}", amount=Decimal("31.00"),
                               status=TransactionStatus.PENDING) for n in range(2)]
        bank = Transaction(**common, description="Bank", amount=Decimal("25.00"),
                           status=TransactionStatus.SETTLED, settled_date=MAY_29, is_imported=True,
                           import_batch_id=seed["batch_id"], reconciliation_state="pending_review")
        db.add_all([*entries, bank])
        (await db.get(Account, seed["account_id"])).balance -= Decimal("25.00")
        batch = await db.get(ImportBatch, seed["batch_id"])
        batch.row_count, batch.pending_count = 2, 2  # stays open after the first match
        await db.commit()
        bank_id, targets = bank.id, [entries[0].id, entries[0 if same_target else 1].id]

    ready = asyncio.Barrier(2)

    async def match(target_id):
        async with factory() as db:
            await db.scalar(select(Transaction).where(Transaction.id == bank_id))
            await ready.wait()
            await reconciliation_service.reconcile_request(
                db, org_id=seed["org_id"], batch_id=seed["batch_id"],
                request=ReconcileBatchRequest(transitions=[ReconciliationTransition(
                    transaction_id=bank_id, to_state=ReconciliationState.MATCHED,
                    match_with_transaction_id=target_id,
                )]),
            )

    results = await asyncio.gather(*(match(t) for t in targets), return_exceptions=True)

    assert sorted(type(r).__name__ for r in results) == ["ConflictError", "NoneType"]
    balance, rows = await _state(factory, seed)
    settled = [t for t in rows if t.id != bank_id and t.status == TransactionStatus.SETTLED]
    assert [t.amount for t in settled] == [Decimal("25.00")]
    assert next(t for t in rows if t.id == bank_id).linked_transaction_id == settled[0].id
    assert balance == Decimal("-25.00")


@pytest.mark.parametrize("unbind", [False, True])
async def test_import_tool_repreview_locks_current_rows_until_execute(factory, unbind):
    """A confirm with an old snapshot must see a concurrent edit and keep the
    rows locked until the REST handler applies the changes on the card."""
    from app.agent import registry

    seed = await _seed(factory, next_due=JUN_1, generate_today=JUN_1)
    async with factory() as db:
        occ = await db.scalar(select(Transaction).where(Transaction.recurring_id == seed["recurring_id"]))
        bank = Transaction(
            org_id=seed["org_id"], account_id=seed["account_id"], category_id=seed["category_id"],
            description="Bank", amount=Decimal("100.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.SETTLED, date=JUN_1, settled_date=JUN_1, is_imported=True,
            import_batch_id=seed["batch_id"], reconciliation_state="pending_review",
        )
        db.add(bank)
        (await db.get(Account, seed["account_id"])).balance -= bank.amount
        batch = await db.get(ImportBatch, seed["batch_id"])
        batch.row_count, batch.pending_count = 1, 1
        await db.commit()
        transition = ReconciliationTransition(
            transaction_id=bank.id, to_state=ReconciliationState.MATCHED, match_with_transaction_id=occ.id,
        )
        if unbind:
            await reconciliation_service.reconcile_request(
                db, org_id=seed["org_id"], batch_id=batch.id,
                request=ReconcileBatchRequest(transitions=[transition]),
            )
            tool = registry.get_tool("transactions_unbind")
            args = tool.args(transaction_id=bank.id)
        else:
            tool = registry.get_tool("imports_reconcile")
            args = tool.args(import_id=batch.id, transitions=[transition])

    async with factory() as db:
        user = await db.get(User, seed["user_id"])
        ctx = registry.ToolContext(db, user, seed["org_id"], "in_app", None)
        stale = await db.get(Transaction, bank.id)
        async with factory() as other:
            edited = await other.get(Transaction, bank.id)
            if unbind:
                edited.bind_prev_amount = Decimal("99.00")
            else:
                edited.amount = Decimal("99.00")
                (await other.get(Account, seed["account_id"])).balance += Decimal("1.00")
            await other.commit()
        assert (stale.bind_prev_amount if unbind else stale.amount) != Decimal("99.00")
        preview = await tool.preview(ctx, args)
        field = "bind_prev_amount" if unbind else "amount"
        change = next(c for c in preview.changes if c.field == field)
        assert (change.before if unbind else change.after) == "99.00"
        for model, key in [(ImportBatch, batch.id), (Transaction, bank.id),
                           (Transaction, occ.id), (Account, seed["account_id"])]:
            async with factory() as other:
                with pytest.raises(OperationalError) as err:
                    await other.scalar(select(model).where(model.id == key).with_for_update(nowait=True))
            assert err.value.orig.args[0] == 3572
        await tool.execute(ctx, args)
    balance, rows = await _state(factory, seed)
    assert balance == _counted(rows)


# ── TBD-926: one lock order, template -> its rows -> account ──


async def _series(factory, *, auto_settle: bool = False) -> dict:
    """A monthly series with three pending rows: 29 June, 29 July and one a month from the real
    today (stop and delete remove only rows from today on). Next due 29 August."""
    seed = await _seed(factory, next_due=JUN_29, generate_today=JUN_1)
    async with factory() as db:
        await recurring_service.generate_due_transactions(db, seed["org_id"], today=JUL_1)
        db.add(Transaction(
            org_id=seed["org_id"], account_id=seed["account_id"], category_id=seed["category_id"],
            description="Energy", amount=Decimal("107.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.PENDING, recurring_id=seed["recurring_id"],
            date=datetime.date.today() + datetime.timedelta(days=30)))
        (await db.get(RecurringTransaction, seed["recurring_id"])).auto_settle = auto_settle
        await db.commit()
        seed["rows"] = list(await db.scalars(
            select(Transaction.id).where(Transaction.org_id == seed["org_id"]).order_by(Transaction.id)))
    assert len(seed["rows"]) == 3
    return seed


async def _race(factory, monkeypatch, hold, first, second, *, nth: int = 1, after: bool = False,
                waits: bool = True) -> None:
    """Stop ``first`` as it enters ``hold`` (owner, name) for the ``nth`` time, or as it leaves it
    with ``after``, with the locks it has by then. Run ``second`` until it waits on one of them
    (or, not ``waits``, to its end), then let ``first`` go on. Opposite lock orders make InnoDB
    abort one side (1213), and that raises here: no retry."""
    held, go = asyncio.Event(), asyncio.Event()
    owner, name = hold
    original, calls = getattr(owner, name), []

    async def paused(*args, **kwargs):
        mine = asyncio.current_task().get_name() == "first"
        if mine:
            calls.append(name)
        stop = mine and len(calls) == nth
        result = await original(*args, **kwargs) if after else None
        if stop:
            held.set()
            await go.wait()
        return result if after else await original(*args, **kwargs)

    monkeypatch.setattr(owner, name, paused)

    async def run(side):
        async with factory() as db:
            await side(db)
            await db.commit()

    tasks = [asyncio.create_task(run(first), name="first")]
    try:
        async with asyncio.timeout(30):
            reached = asyncio.create_task(held.wait())
            await asyncio.wait({reached, tasks[0]}, return_when=asyncio.FIRST_COMPLETED)
            reached.cancel()
            assert held.is_set(), "the first side never reached the hold"
            tasks.append(asyncio.create_task(run(second), name="second"))
            await asyncio.wait({tasks[1]}, timeout=1 if waits else 10)
            assert tasks[1].done() is not waits, "the two sides did not overlap as intended"
            go.set()
            await asyncio.gather(*tasks)
    finally:
        # A stalled side would otherwise keep its locks and hang the fixture's cleanup.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _update_series(seed, **fields):
    return lambda db: recurring_service.update_recurring(
        db, seed["org_id"], seed["recurring_id"], RecurringUpdate(**fields), today=JUL_1)


def _update_row(seed, n: int, **fields):
    return lambda db: transaction_service.update_transaction(
        db, seed["org_id"], seed["rows"][n], TransactionUpdate(**fields), learn=False)


def _generate(seed):
    return lambda db: recurring_service.generate_due_transactions(db, seed["org_id"], today=JUL_1)


# Both edits hold the template when they enter this function, before they touch the other rows.
IN_SERIES_EDIT = (recurring_service, "_propagate_fields_to_series")
IN_ROW_EDIT = (transaction_service, "_propagate_fields_to_series")


async def test_generation_waits_for_a_series_edit(factory, monkeypatch):
    """The ticket's case. The sweep also settles at the amount it waited for."""
    seed = await _series(factory, auto_settle=True)
    await _race(factory, monkeypatch, IN_SERIES_EDIT,
                _update_series(seed, amount=Decimal("120.00")), _generate(seed))
    balance, rows = await _state(factory, seed)
    assert [(t.amount, t.status.value) for t in sorted(rows, key=lambda t: t.id)] == [
        (Decimal("120.00"), "settled"), (Decimal("120.00"), "pending"), (Decimal("120.00"), "pending")]
    assert balance == Decimal("-120.00")


async def test_generation_does_not_settle_a_series_whose_auto_settle_it_saw_turned_off(
    factory, monkeypatch,
):
    """Generation's snapshot is older than the edit it waited for, so the sweep must read
    ``auto_settle`` off the locked template."""
    seed = await _series(factory, auto_settle=True)
    await _race(factory, monkeypatch, IN_SERIES_EDIT,
                _update_series(seed, auto_settle=False, amount=Decimal("120.00")), _generate(seed))
    balance, rows = await _state(factory, seed)
    assert {t.status for t in rows} == {TransactionStatus.PENDING}
    assert balance == Decimal("0.00")


async def test_generation_waits_for_an_occurrence_rename(factory, monkeypatch):
    seed = await _series(factory, auto_settle=True)
    await _race(factory, monkeypatch, IN_ROW_EDIT,
                _update_row(seed, 1, description="Power"), _generate(seed))
    balance, rows = await _state(factory, seed)
    assert {t.description for t in rows} == {"Power"}
    assert balance == _counted(rows) == Decimal("-107.00")


async def test_two_future_edits_of_sibling_occurrences(factory, monkeypatch):
    seed = await _series(factory)
    await _race(factory, monkeypatch, IN_ROW_EDIT,
                _update_row(seed, 0, amount=Decimal("120.00"), series_scope="future"),
                _update_row(seed, 1, amount=Decimal("130.00"), series_scope="future"))
    _, rows = await _state(factory, seed)
    assert [t.amount for t in sorted(rows, key=lambda t: t.id)] == [
        Decimal("120.00"), Decimal("130.00"), Decimal("130.00")]


async def test_two_renames_of_sibling_occurrences(factory, monkeypatch):
    seed = await _series(factory)
    await _race(factory, monkeypatch, IN_ROW_EDIT,
                _update_row(seed, 0, description="Power"), _update_row(seed, 1, description="Light"))
    _, rows = await _state(factory, seed)
    assert {t.description for t in rows} == {"Light"}


async def test_a_save_that_lost_a_race_with_a_rename_does_not_undo_it(factory, monkeypatch):
    """The edit form sends the name back unchanged. By the time the row is free it has another
    name, so the save would rename the series, whose template it did not lock first: refused."""
    seed = await _series(factory)

    async def save(db):
        with pytest.raises(ConflictError):
            await _update_row(seed, 1, description="Energy", amount=Decimal("110.00"))(db)
        await db.rollback()

    await _race(factory, monkeypatch, IN_ROW_EDIT, _update_row(seed, 1, description="Power"), save)
    _, rows = await _state(factory, seed)
    assert {(t.description, t.amount) for t in rows} == {("Power", Decimal("107.00"))}


async def test_a_future_edit_waits_for_a_series_edit(factory, monkeypatch):
    seed = await _series(factory)
    await _race(factory, monkeypatch, IN_SERIES_EDIT,
                _update_series(seed, amount=Decimal("120.00")),
                _update_row(seed, 0, amount=Decimal("130.00"), series_scope="future"))
    _, rows = await _state(factory, seed)
    assert {t.amount for t in rows} == {Decimal("130.00")}


async def test_deleting_a_series_waits_for_a_series_edit(factory, monkeypatch):
    seed = await _series(factory)
    await _race(factory, monkeypatch, IN_SERIES_EDIT,
                _update_series(seed, amount=Decimal("120.00")),
                lambda db: recurring_service.delete_recurring(db, seed["org_id"], seed["recurring_id"]))
    _, rows = await _state(factory, seed)
    assert sorted((t.id, t.recurring_id) for t in rows) == [(i, None) for i in seed["rows"][:2]]


async def test_an_agent_stop_waits_for_a_series_edit(factory, monkeypatch):
    """A confirm runs the preview and the stop in one transaction."""
    seed = await _series(factory)

    async def stop(db):
        await recurring_tools._stop_preview(
            SimpleNamespace(db=db, org_id=seed["org_id"]), SimpleNamespace(recurring_id=seed["recurring_id"]))
        await recurring_service.stop_recurring(db, seed["org_id"], seed["recurring_id"])

    await _race(factory, monkeypatch, IN_SERIES_EDIT, _update_series(seed, amount=Decimal("120.00")), stop)
    _, rows = await _state(factory, seed)
    assert sorted((t.id, t.recurring_id) for t in rows) == [(i, None) for i in seed["rows"][:2]]


async def test_deleting_a_category_waits_for_a_series_edit(factory, monkeypatch):
    seed = await _series(factory)
    target_id, delete_category = await _delete_category(factory, seed)
    await _race(factory, monkeypatch, IN_SERIES_EDIT,
                _update_series(seed, amount=Decimal("120.00")), delete_category)
    _, rows = await _state(factory, seed)
    assert {(t.amount, t.category_id) for t in rows} == {(Decimal("120.00"), target_id)}


async def _delete_category(factory, seed):
    """The category the series' category moves to, and the side that deletes the old one."""
    async with factory() as db:
        target = Category(org_id=seed["org_id"], name="Home", slug="home", type=CategoryType.BOTH)
        db.add(target)
        await db.commit()
        target_id = target.id

    async def delete_category(db):
        await category_service.delete_category_with_migration(
            db, org_id=seed["org_id"], category_id=seed["category_id"], target_category_id=target_id,
            actor_user_id=seed["user_id"], actor_email="a@example.com", actor_org_name="Org",
            ip_address=None)

    return target_id, delete_category


# Generation finds its templates with a plain read and locks them by id. A locking search also
# locks index entries and the gaps between them, ahead of the template another request holds.


async def test_generation_waits_for_a_series_delete(factory, monkeypatch):
    seed = await _series(factory, auto_settle=True)
    await _race(factory, monkeypatch, (recurring_service, "_remove_pending_transactions"),
                lambda db: recurring_service.delete_recurring(db, seed["org_id"], seed["recurring_id"]),
                _generate(seed))
    balance, rows = await _state(factory, seed)
    assert {(t.recurring_id, t.status) for t in rows} == {(None, TransactionStatus.PENDING)}
    assert balance == Decimal("0.00")


async def test_generation_waits_for_a_category_delete(factory, monkeypatch):
    seed = await _series(factory, auto_settle=True)
    await _second_series(factory, seed)
    target_id, delete_category = await _delete_category(factory, seed)
    await _race(factory, monkeypatch, (category_service, "lock_templates"),
                delete_category, _generate(seed), after=True)
    balance, rows = await _state(factory, seed)
    # Generation waited, so it writes the other series' row in the new category.
    assert len(rows) == 3 + 1 and {t.category_id for t in rows} == {target_id}
    assert balance == _counted(rows) == Decimal("-107.00")


async def test_generation_waits_for_an_org_wipe(factory, monkeypatch):
    seed = await _series(factory, auto_settle=True)
    await _race(factory, monkeypatch, (org_data_service, "lock_templates"),
                lambda db: org_data_service.wipe_org_data(db, org_id=seed["org_id"]),
                _generate(seed), after=True)
    assert await _state(factory, seed) == (None, [])


async def test_a_new_series_does_not_wait_for_generation(factory, monkeypatch):
    """Its insert locks the account (foreign key), which the sweep still needs."""
    seed = await _series(factory, auto_settle=True)
    await _race(factory, monkeypatch, (recurring_service, "_settle_due_auto"), _generate(seed),
                lambda db: _create_second(db, seed), waits=False)
    balance, rows = await _state(factory, seed)
    assert balance == _counted(rows) == Decimal("-107.00")


async def test_wiping_an_org_waits_for_a_series_edit(factory, monkeypatch):
    seed = await _series(factory)
    await _race(factory, monkeypatch, IN_SERIES_EDIT, _update_series(seed, amount=Decimal("120.00")),
                lambda db: org_data_service.wipe_org_data(db, org_id=seed["org_id"]))
    assert await _state(factory, seed) == (None, [])


def _create_second(db, seed):
    return recurring_service.create_recurring(
        db, seed["org_id"],
        RecurringCreate(account_id=seed["account_id"], category_id=seed["category_id"],
                        description="Rent", amount=Decimal("50.00"), type="expense",
                        frequency="monthly", next_due_date=JUL_1 + datetime.timedelta(days=27)),
        today=JUL_1)


async def _second_series(factory, seed) -> int:
    async with factory() as db:
        return (await _create_second(db, seed)).id


async def _plan_on_two_series(factory, seed) -> int:
    """An active plan whose first goal is funded by the series with the higher id."""
    other_id = await _second_series(factory, seed)
    assert other_id > seed["recurring_id"]
    async with factory() as db:
        plan = Scenario(org_id=seed["org_id"], user_id=seed["user_id"], name=f"Trip {uuid.uuid4().hex[:6]}",
                        scenario_type=ScenarioType.CUSTOM, status=ScenarioStatus.ACTIVE, currency="EUR",
                        params_json={"scenario_type": "custom", "label": "x", "events": []})
        db.add(plan)
        await db.flush()
        db.add_all([
            PlanGoal(org_id=seed["org_id"], scenario_id=plan.id, name=f"Goal {n}", tier="want",
                     kind="monthly_spend", monthly_amount=Decimal("50.00"), sort_order=n,
                     funding_recurring_id=series_id)
            for n, series_id in enumerate([other_id, seed["recurring_id"]])])
        await db.commit()
        return plan.id


async def test_generation_waits_for_a_plan_wind_down(factory, monkeypatch):
    """A Finish stops several series: it takes all their templates first, in id order."""
    seed = await _series(factory, auto_settle=True)
    plan_id = await _plan_on_two_series(factory, seed)

    async def wind_down(db):
        await plan_lifecycle_service._wind_down(db, await db.get(Scenario, plan_id))

    await _race(factory, monkeypatch, (recurring_service, "stop_recurring_no_commit"),
                wind_down, _generate(seed), nth=2)
    _, rows = await _state(factory, seed)
    assert {t.recurring_id for t in rows} == {None}


async def test_a_category_delete_waits_for_a_plan_finish(factory, monkeypatch):
    """The delete moves the plan to the new category as well, so it takes the plans first."""
    seed = await _series(factory)
    plan_id = await _plan_on_two_series(factory, seed)
    async with factory() as db:
        (await db.get(Scenario, plan_id)).category_id = seed["category_id"]
        await db.commit()
    target_id, delete_category = await _delete_category(factory, seed)

    async def finish(db):
        await plan_lifecycle_service.lock_plans(db, seed["org_id"])
        await plan_lifecycle_service._wind_down(db, await db.get(Scenario, plan_id))

    await _race(factory, monkeypatch, (plan_lifecycle_service, "_wind_down"), finish, delete_category)
    _, rows = await _state(factory, seed)
    assert {(t.recurring_id, t.category_id) for t in rows} == {(None, target_id)}
    async with factory() as db:
        assert (await db.get(Scenario, plan_id)).category_id == target_id


async def test_an_agent_finish_waits_for_a_series_edit(factory, monkeypatch):
    """The preview of a Finish takes the same locks as the Finish it runs before."""
    seed = await _series(factory)
    plan_id = await _plan_on_two_series(factory, seed)

    async def finish(db):
        plan = await db.get(Scenario, plan_id)
        await scenario_tools._wind_down(SimpleNamespace(db=db, org_id=seed["org_id"]), plan)
        await plan_lifecycle_service._wind_down(db, plan)

    await _race(factory, monkeypatch, IN_SERIES_EDIT, _update_series(seed, amount=Decimal("120.00")), finish)
    _, rows = await _state(factory, seed)
    assert sorted((t.id, t.recurring_id) for t in rows) == [(i, None) for i in seed["rows"][:2]]


async def test_generation_waits_for_a_bind_that_creates_the_occurrence(factory, monkeypatch):
    """The bind holds the bank row's account and then needs the template; the sweep needs that
    account. So an import takes the templates it will need before any account."""
    seed = await _series(factory, auto_settle=True)
    bank_day, due = datetime.date(2026, 8, 28), datetime.date(2026, 8, 29)
    body = _bind_body(seed, amount="365.00", on=bank_day, due=due, occurrence_id=None)

    async def bind(db):
        done = await import_service.execute_import(
            db, seed["org_id"], body, user_id=seed["user_id"], today=bank_day)
        assert done.bound_count == 1 and done.bind_fallbacks == []

    await _race(factory, monkeypatch, (reconciliation_service, "bind_bank_row"), bind, _generate(seed))
    balance, rows = await _state(factory, seed)
    assert balance == _counted(rows) == Decimal("-472.00")


# A locking search also locks the rows it passes. Once a series has a dozen settled rows, MySQL
# would rather find its pending ones by status, past those of every other series.


def _settled_history(seed, recurring_id: int) -> list[Transaction]:
    first = datetime.date(2024, 1, 1)
    return [
        Transaction(
            org_id=seed["org_id"], account_id=seed["account_id"], category_id=seed["category_id"],
            description="Old", amount=Decimal("1.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.SETTLED, recurring_id=recurring_id, date=day, settled_date=day)
        for day in (first + datetime.timedelta(days=n) for n in range(60))]


async def _two_series(factory, *, auto_settle: bool = False, transfer: bool = False) -> tuple[dict, dict]:
    """``_series`` and, in the same org, another one with its own category and one due pending
    occurrence. Both have a settled history. Generation has nothing to do for the first."""
    seed = await _series(factory)
    async with factory() as db:
        atype_id = await db.scalar(select(AccountType.id).where(AccountType.org_id == seed["org_id"]))
        savings = Account(org_id=seed["org_id"], account_type_id=atype_id, name="Savings",
                          balance=Decimal("0"), currency="EUR")
        category = Category(org_id=seed["org_id"], name="Sport", slug="sport", type=CategoryType.BOTH)
        db.add_all([savings, category])
        await db.flush()
        common = dict(org_id=seed["org_id"], category_id=category.id, description="Gym", amount=Decimal("20.00"))
        r = RecurringTransaction(
            **common, account_id=seed["account_id"], to_account_id=savings.id if transfer else None,
            type="transfer" if transfer else "expense", frequency="monthly",
            next_due_date=datetime.date(2026, 8, 20), auto_settle=auto_settle)
        db.add(r)
        await db.flush()
        common.update(recurring_id=r.id, status=TransactionStatus.PENDING, date=datetime.date(2026, 6, 20))
        rows = [Transaction(**common, account_id=seed["account_id"], type=TransactionType.EXPENSE)]
        if transfer:
            rows.append(Transaction(**common, account_id=savings.id, type=TransactionType.INCOME))
        db.add_all(rows)
        await db.flush()
        if transfer:
            rows[0].linked_transaction_id, rows[1].linked_transaction_id = rows[1].id, rows[0].id
        other = dict(seed, recurring_id=r.id, category_id=category.id, rows=[t.id for t in rows],
                     savings_id=savings.id)
        db.add_all([*_settled_history(seed, seed["recurring_id"]), *_settled_history(other, r.id)])
        await db.commit()
    return seed, other


@pytest.mark.parametrize("more", ["nothing", "templates", "rows"])
async def test_generation_does_not_wait_for_an_edit_of_a_series_it_does_not_hold(factory, monkeypatch, more):
    """With many ids to lock, MySQL leaves the primary key too: for the whole table of templates,
    and for the rows' status."""
    seed, other = await _two_series(factory, auto_settle=True)
    common = dict(org_id=seed["org_id"], account_id=seed["account_id"], category_id=other["category_id"],
                  description="Gym", amount=Decimal("20.00"))
    async with factory() as db:
        if more == "templates":
            db.add_all([
                RecurringTransaction(**common, type="expense", frequency="monthly", auto_settle=True,
                                     next_due_date=datetime.date(2026, 8, 20)) for _ in range(30)])
        if more == "rows":
            db.add_all([
                Transaction(**common, type=TransactionType.EXPENSE, status=TransactionStatus.PENDING,
                            recurring_id=other["recurring_id"],
                            date=datetime.date(2025, 1, 1) + datetime.timedelta(days=n)) for n in range(30)])
        await db.commit()
        await db.execute(text("ANALYZE TABLE transactions, recurring_transactions"))
    await _race(factory, monkeypatch, IN_ROW_EDIT,
                _update_row(seed, 1, description="Power"), _generate(seed), waits=False)
    _, rows = await _state(factory, seed)
    assert next(t for t in rows if t.id == other["rows"][0]).status == TransactionStatus.SETTLED
    assert {t.description for t in rows if t.id in seed["rows"]} == {"Power"}


def _stop(other):
    return lambda db: recurring_service.stop_recurring(db, other["org_id"], other["recurring_id"])


def _preview_pairs(other):
    """The lock the assistant's preview of a transfer edit takes on the pending pairs."""
    async def preview(db):
        r = await db.get(RecurringTransaction, other["recurring_id"])
        new = {f: getattr(r, f) for f in recurring_tools.UPDATE_FIELDS} | {"amount": Decimal("33.00")}
        _, pairs = await recurring_tools._pair_changes(SimpleNamespace(db=db, org_id=other["org_id"]), r, new)
        assert pairs == 1
    return preview


@pytest.mark.parametrize("transfer,edit", [
    pytest.param(False, lambda o: _update_row(o, 0, description="Club"), id="rename"),
    pytest.param(False, lambda o: _update_row(o, 0, category_id=o["general_id"]), id="category"),
    pytest.param(False, lambda o: _update_row(o, 0, account_id=o["savings_id"]), id="account"),
    pytest.param(False, lambda o: _update_row(o, 0, amount=Decimal("33.00"), series_scope="future"), id="future"),
    pytest.param(False, lambda o: _update_series(o, amount=Decimal("33.00")), id="series"),
    pytest.param(False, lambda o: _update_series(o, next_due_date=datetime.date(2026, 9, 5)), id="next_due"),
    pytest.param(False, _stop, id="stop"),
    pytest.param(True, lambda o: _update_series(o, amount=Decimal("33.00")), id="transfer"),
    pytest.param(True, _preview_pairs, id="transfer_preview"),
])
async def test_edits_of_two_series_do_not_wait_for_each_other(factory, monkeypatch, transfer, edit):
    """They hold different templates, so nothing orders them: one that locks a row of the other's
    series can deadlock with it."""
    seed, other = await _two_series(factory, transfer=transfer)
    await _race(factory, monkeypatch, IN_ROW_EDIT, _update_row(seed, 1, description="Power"),
                edit(dict(other, general_id=seed["category_id"])), waits=False)
    _, rows = await _state(factory, seed)
    assert {t.description for t in rows if t.id in seed["rows"]} == {"Power"}


async def test_deleting_a_category_does_not_wait_for_an_edit_of_another_series(factory, monkeypatch):
    seed, other = await _two_series(factory)
    _, delete_category = await _delete_category(factory, other)
    await _race(factory, monkeypatch, IN_ROW_EDIT,
                _update_row(seed, 1, description="Power"), delete_category, waits=False)


@pytest.mark.parametrize("flush", [1, 2], ids=["holds_its_row", "holds_the_account"])
async def test_generation_and_a_row_being_promoted(factory, monkeypatch, flush):
    """A promote holds its row, inserts a template (which locks the account) and then puts the row
    at the end of the series index. The sweep waits for that account, so it must not hold the gap
    after its own rows there, nor wait for the promoted row, nor hold the templates' gap."""
    seed = await _series(factory, auto_settle=True)
    async with factory() as db:
        db.add_all(_settled_history(seed, seed["recurring_id"]))
        tx = Transaction(org_id=seed["org_id"], account_id=seed["account_id"],
                         category_id=seed["category_id"], type=TransactionType.EXPENSE,
                         description="Gym", amount=Decimal("20.00"),
                         status=TransactionStatus.PENDING, date=JUN_29)
        db.add(tx)
        await db.commit()
        tx_id = tx.id

    await _race(factory, monkeypatch, (AsyncSession, "flush"),
                lambda db: transaction_service.promote_to_recurring(
                    db, seed["org_id"], tx_id,
                    PromoteToRecurringRequest(frequency="monthly", next_due_date=datetime.date(2026, 7, 29)),
                    today=JUL_1),
                _generate(seed), after=flush == 2, waits=flush == 2)
    balance, rows = await _state(factory, seed)
    assert next(t for t in rows if t.id == tx_id).recurring_id not in (None, seed["recurring_id"])
    assert balance == Decimal("-107.00")
