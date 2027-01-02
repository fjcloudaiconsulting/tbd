"""TBD-671: a bulk update's confirm on REAL MySQL.

Run with BULK_UPDATE_MYSQL_URL=mysql+aiomysql://... pointing at a disposable
database already at ``alembic upgrade head``. Under REPEATABLE READ a plain
read answers from the snapshot the confirm's first query took, while its row
locks and writes see the latest data. SQLite has neither, so only this shows
that a tag another session adds in between survives the merge, and that two
confirms do not deadlock on their accounts. It also covers the TBD-820 tools:
overlapping bulk deletes, a convert confirm racing a REST amount edit, two
promote confirms of one row, and a transactions_update_series confirm raced
against series generation and against a REST series edit, which must leave
the series coherent. The fixture deletes the rows it writes.
"""
from __future__ import annotations

import asyncio
import datetime
import os
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agent import registry
from app.models import Account, AccountType, Organization
from app.models.category import Category, CategoryType
from app.models.feature_override import OrgFeatureOverride
from app.models.recurring import Frequency, RecurringTransaction
from app.models.tag import Tag, TransactionTag
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Role, User
from app.schemas.recurring import RecurringUpdate
from app.schemas.transaction import TransactionUpdate
from app.services import recurring_service, transaction_service
from tests.agent.test_actions import P_START, _confirm, _invoke

URL = os.environ.get("BULK_UPDATE_MYSQL_URL")
if not URL:
    # CI sets REQUIRED=1, so a missing URL there is red, never a skip.
    if os.environ.get("BULK_UPDATE_MYSQL_REQUIRED") == "1":
        raise RuntimeError("BULK_UPDATE_MYSQL_URL is required here")
    pytestmark = pytest.mark.skipif(True, reason="BULK_UPDATE_MYSQL_URL not set")


@pytest_asyncio.fixture
async def factory():
    eng = create_async_engine(URL)
    f = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    f.orgs = []
    try:
        yield f
    finally:
        async with eng.begin() as conn:
            for org_id in f.orgs:
                for table in ("transactions", "recurring_transactions", "tags", "category_rules",
                              "accounts", "account_types", "categories",
                              "agent_pending_actions", "users", "org_feature_overrides"):
                    await conn.execute(text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org_id})
                await conn.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org_id})
        await eng.dispose()


async def _seed(factory) -> dict:
    async with factory() as db:
        org = Organization(name=f"Bulk {uuid.uuid4()}", billing_cycle_day=1, primary_currency="EUR")
        db.add(org)
        await db.flush()
        factory.orgs.append(org.id)
        user = User(org_id=org.id, username=f"u{uuid.uuid4().hex[:12]}",
                    email=f"{uuid.uuid4().hex[:12]}@example.com", password_hash="x",
                    role=Role.MEMBER, is_active=True, email_verified=True)
        kind = AccountType(org_id=org.id, name="Checking", slug="checking", is_system=False)
        c1, c2 = (Category(org_id=org.id, name=n, type=CategoryType.EXPENSE) for n in ("Food", "Fun"))
        other = Tag(org_id=org.id, name="added elsewhere", name_normalized="added elsewhere")
        db.add_all([user, kind, c1, c2, other,
                    OrgFeatureOverride(org_id=org.id, feature_key="ai.agent", value=True)])
        await db.flush()
        accts = [Account(org_id=org.id, name=n, account_type_id=kind.id, balance=Decimal("100.00"), currency="EUR")
                 for n in ("Main", "Second")]
        db.add_all(accts)
        await db.flush()
        # Rows 1 and 2 on accounts A, B; rows 3 and 4 on B, A.
        txs = [Transaction(org_id=org.id, account_id=accts[k].id, category_id=c1.id, description=d,
                           amount=Decimal("5.00"), type=TransactionType.EXPENSE,
                           status=TransactionStatus.SETTLED, date=P_START, settled_date=P_START)
               for k, d in ((0, "SHOP ONE"), (1, "SHOP TWO"), (1, "SHOP THREE"), (0, "SHOP FOUR"))]
        for tx in txs:  # one flush each: the ids follow this order
            db.add(tx)
            await db.flush()
        await db.commit()
        return {"user": user.id, "org": org.id, "c1": c1.id, "c2": c2.id, "other": other.id,
                "accts": [x.id for x in accts],
                "txs": [t.id for t in txs[:2]], "crossed": [t.id for t in txs[2:]]}


async def test_two_confirms_crossing_accounts_do_not_deadlock(factory, monkeypatch):
    """FENCE. Wrong implementation: locking each account only when its row is
    updated. One confirm then holds A and waits for B while the other holds B
    and waits for A, and MySQL kills one of them."""
    s = await _seed(factory)
    staged = [await _invoke(factory, s["user"], "transactions_bulk_update", {"ids": ids, "status": "pending"})
              for ids in (s["txs"], s["crossed"])]
    real = transaction_service.update_transaction

    async def slow(*args, **kw):
        out = await real(*args, **kw)
        await asyncio.sleep(1)  # the other confirm reaches its first row
        return out

    monkeypatch.setattr(transaction_service, "update_transaction", slow)
    done = await asyncio.gather(*(_confirm(factory, s["user"], x["action_id"]) for x in staged))
    assert [d["status"] for d in done] == ["done", "done"]
    async with factory() as db:
        balances = (await db.scalars(select(Account.balance).where(Account.id.in_(s["accts"])))).all()
    assert balances == [Decimal("110.00")] * 2


async def test_a_tag_added_after_the_confirms_snapshot_survives(factory, monkeypatch):
    """FENCE. Wrong implementation: merging onto a plain read of the row's
    tags. The confirm's snapshot predates the other session's commit, so the
    merge would not know the tag and replacing the set would delete it, with
    no Change on the card saying so."""
    s = await _seed(factory)
    staged = await _invoke(factory, s["user"], "transactions_bulk_update",
                           {"ids": s["txs"], "category_id": s["c2"], "tags": ["new tag"]})
    real, seen = registry.check_gates, []

    async def gates(db, *args, **kw):
        out = await real(db, *args, **kw)
        # Inside the confirm, past its first read: another session tags a row.
        await db.execute(select(TransactionTag))
        async with factory() as elsewhere:
            elsewhere.add(TransactionTag(transaction_id=s["txs"][0], tag_id=s["other"]))
            await elsewhere.commit()
        seen.append((await db.execute(select(TransactionTag.tag_id).where(
            TransactionTag.transaction_id == s["txs"][0]))).all())
        return out

    monkeypatch.setattr(registry, "check_gates", gates)
    done = await _confirm(factory, s["user"], staged["action_id"])
    assert done["status"] == "done"
    assert seen == [[]], "the confirm's snapshot already saw the tag: this proves nothing"
    async with factory() as db:
        rows = (await db.execute(
            select(TransactionTag.transaction_id, Tag.name_normalized).join(Tag, Tag.id == TransactionTag.tag_id)
            .where(TransactionTag.transaction_id.in_(s["txs"]))
        )).all()
        assert set((await db.scalars(select(Transaction.category_id).where(
            Transaction.id.in_(s["txs"])))).all()) == {s["c2"]}
    first, second = s["txs"]
    assert sorted(rows) == [(first, "added elsewhere"), (first, "new tag"), (second, "new tag")]


async def _outcome(factory, uid, action_id) -> str:
    """Confirm, reporting a stale or refused end as its code instead of raising.
    An ``internal`` failure is the signal this file exists for, so it raises."""
    try:
        return (await _confirm(factory, uid, action_id))["status"]
    except registry.ToolError as exc:
        assert exc.code != "internal"
        return exc.code


async def test_two_bulk_deletes_over_one_transfer_do_not_deadlock(factory):
    """FENCE. Wrong implementation: locking the halves of a transfer in
    request order, so two confirms each hold one leg and wait on the other's.
    One ascending FOR UPDATE per plan means one confirm waits cleanly, then
    re-plans or goes stale -- never a 1213."""
    s = await _seed(factory)
    async with factory() as db:
        exp = Transaction(
            org_id=s["org"], account_id=s["accts"][0], category_id=s["c1"],
            description="MOVE OUT", amount=Decimal("5.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.SETTLED, date=P_START, settled_date=P_START,
        )
        inc = Transaction(
            org_id=s["org"], account_id=s["accts"][1], category_id=s["c1"],
            description="MOVE IN", amount=Decimal("5.00"), type=TransactionType.INCOME,
            status=TransactionStatus.SETTLED, date=P_START, settled_date=P_START,
        )
        db.add_all([exp, inc])
        await db.flush()
        exp.linked_transaction_id = inc.id
        inc.linked_transaction_id = exp.id
        await db.commit()
        pair = (exp.id, inc.id)
    staged = [
        await _invoke(factory, s["user"], "transactions_bulk_delete",
                      {"ids": [pair[0], s["txs"][0]]}),
        await _invoke(factory, s["user"], "transactions_bulk_delete",
                      {"ids": [pair[1], s["txs"][1]]}),
    ]
    outcomes = await asyncio.gather(
        *(_outcome(factory, s["user"], x["action_id"]) for x in staged)
    )
    assert "done" in outcomes
    assert all(o in {"done", "preview_stale", "not_found", "conflict", "invalid_arguments"}
               for o in outcomes)
    async with factory() as db:
        survivors = set((await db.scalars(
            select(Transaction.id).where(Transaction.org_id == s["org"]))).all())
        balances = dict((await db.execute(
            select(Account.id, Account.balance).where(Account.id.in_(s["accts"])))).all())
    gone = {pair[0], pair[1], *s["txs"], *s["crossed"]} - survivors
    # The transfer halves can only go together, in one plan's cascade, and at
    # least one confirm applied; nothing outside the union vanished.
    assert {pair[0], pair[1]} <= gone
    assert gone <= {pair[0], pair[1], s["txs"][0], s["txs"][1]}
    assert set(s["crossed"]) <= survivors
    # Reverts ran exactly once per deleted settled row.
    reverts = {pair[0]: (s["accts"][0], Decimal("5.00")),
               pair[1]: (s["accts"][1], Decimal("-5.00")),
               s["txs"][0]: (s["accts"][0], Decimal("5.00")),
               s["txs"][1]: (s["accts"][1], Decimal("5.00"))}
    expected = {s["accts"][0]: Decimal("100.00"), s["accts"][1]: Decimal("100.00")}
    for tid, (aid, delta) in reverts.items():
        if tid in gone:
            expected[aid] += delta
    assert balances == expected


async def test_a_convert_confirm_racing_a_rest_amount_edit_stays_consistent(factory):
    """FENCE. Wrong implementation: the staged partner amount executed as
    previewed while a REST edit moved the source's amount, leaving the legs
    unequal. Re-preview under the row lock keeps the pair consistent or the
    confirm goes stale with no partner written."""
    s = await _seed(factory)
    src = s["txs"][0]
    staged = await _invoke(
        factory, s["user"], "transactions_convert_to_transfer",
        {"transaction_id": src, "destination_account_id": s["accts"][1],
         "recategorize": False},
    )

    async def rest_edit():
        async with factory() as db:
            await asyncio.sleep(0.2)
            await transaction_service.update_transaction(
                db, s["org"], src, TransactionUpdate(amount=Decimal("8.00")))

    confirm, _ = await asyncio.gather(
        _outcome(factory, s["user"], staged["action_id"]), rest_edit())
    assert confirm in {"done", "preview_stale", "not_found", "conflict", "invalid_arguments"}
    async with factory() as db:
        source = await db.get(Transaction, src)
        partner = (await db.scalars(
            select(Transaction).where(
                Transaction.org_id == s["org"], Transaction.linked_transaction_id == src,
            )
        )).one_or_none()
    if partner is None:
        assert source.linked_transaction_id is None
    else:
        assert source.linked_transaction_id == partner.id
        assert partner.amount == source.amount
        assert partner.account_id == s["accts"][1]


async def test_two_promote_confirms_of_one_row_create_one_template(factory):
    """FENCE. Wrong implementation: the already-recurring guard outside the
    row lock, so both confirms insert a template. The loser's re-preview or
    its locked candidate check refuses; exactly one template may exist."""
    s = await _seed(factory)
    src = s["txs"][0]
    args = {"transaction_id": src, "frequency": "monthly",
            "next_due_date": P_START.isoformat()}
    staged = [
        await _invoke(factory, s["user"], "transactions_promote_to_recurring", args),
        await _invoke(factory, s["user"], "transactions_promote_to_recurring", args),
    ]
    outcomes = await asyncio.gather(
        *(_outcome(factory, s["user"], x["action_id"]) for x in staged)
    )
    assert sorted(outcomes) == ["done", "invalid_arguments"]
    async with factory() as db:
        templates = (await db.scalars(
            select(RecurringTransaction).where(RecurringTransaction.org_id == s["org"])
        )).all()
        source = await db.get(Transaction, src)
    assert len(templates) == 1
    assert source.recurring_id == templates[0].id


async def _series_rows(factory, s) -> tuple[int, int]:
    """A monthly series due at P_START and one pending occurrence after it,
    on the seed's account and category. Returns (template_id, row_id)."""
    async with factory() as db:
        rec = RecurringTransaction(org_id=s["org"], account_id=s["accts"][0],
                                   category_id=s["c1"], description="RENT",
                                   amount=Decimal("5.00"), type=TransactionType.EXPENSE,
                                   frequency=Frequency.MONTHLY, next_due_date=P_START)
        db.add(rec)
        await db.flush()
        occ = Transaction(org_id=s["org"], account_id=s["accts"][0], category_id=s["c1"],
                          description="RENT", amount=Decimal("5.00"), type=TransactionType.EXPENSE,
                          status=TransactionStatus.PENDING,
                          date=P_START + datetime.timedelta(days=10), recurring_id=rec.id)
        db.add(occ)
        await db.commit()
        return rec.id, occ.id


def _slow_update_transaction(monkeypatch):
    """The confirm keeps its template/row locks while it sleeps inside the
    committed service call's uncommitted transaction, so the racer reaches
    its own locks mid-flight."""
    real = transaction_service.update_transaction

    async def slow(*args, **kw):
        out = await real(*args, **kw)
        await asyncio.sleep(1)
        return out

    monkeypatch.setattr(transaction_service, "update_transaction", slow)


async def test_update_series_confirm_racing_generation_stays_coherent(factory, monkeypatch):
    """FENCE. The confirm locks the series template before its row; generation
    locks it too. Wrong order (row before template, or no template lock)
    deadlocks or duplicates the due occurrence on MySQL."""
    s = await _seed(factory)
    rec_id, occ_id = await _series_rows(factory, s)
    staged = await _invoke(factory, s["user"], "transactions_update_series",
                           {"transaction_id": occ_id, "series_scope": "future", "amount": "12.00"})
    _slow_update_transaction(monkeypatch)

    async def generate():
        async with factory() as db:
            return await recurring_service.generate_due_transactions(db, s["org"])

    out, gen = await asyncio.gather(_outcome(factory, s["user"], staged["action_id"]), generate())
    assert out in {"done", "preview_stale", "not_found", "conflict", "invalid_arguments"}
    async with factory() as db:
        rows = (await db.scalars(select(Transaction).where(
            Transaction.recurring_id == rec_id))).all()
        tpl = await db.get(RecurringTransaction, rec_id)
    dates = [t.date for t in rows]
    assert len(dates) == len(set(dates)), "generation wrote the same date twice"
    assert tpl.next_due_date > P_START, "generation ran but left the frontier behind what it wrote"
    assert tpl.amount in (Decimal("5.00"), Decimal("12.00"))


async def test_update_series_confirm_racing_a_rest_series_edit_stays_coherent(factory, monkeypatch):
    """FENCE. The confirm and update_recurring both take the series' template
    lock; whichever runs second re-syncs the pending rows to the new amount,
    so every pending row must end at the template's amount."""
    s = await _seed(factory)
    rec_id, occ_id = await _series_rows(factory, s)
    staged = await _invoke(factory, s["user"], "transactions_update_series",
                           {"transaction_id": occ_id, "series_scope": "future", "amount": "12.00"})
    _slow_update_transaction(monkeypatch)

    async def rest_edit():
        async with factory() as db:
            return await recurring_service.update_recurring(
                db, s["org"], rec_id, RecurringUpdate(amount=Decimal("20.00")))

    out, _ = await asyncio.gather(_outcome(factory, s["user"], staged["action_id"]), rest_edit())
    assert out in {"done", "preview_stale", "not_found", "conflict", "invalid_arguments"}
    async with factory() as db:
        tpl = await db.get(RecurringTransaction, rec_id)
        pending = (await db.scalars(select(Transaction).where(
            Transaction.recurring_id == rec_id,
            Transaction.status == TransactionStatus.PENDING))).all()
    assert tpl.amount in (Decimal("12.00"), Decimal("20.00"))
    assert all(t.amount == tpl.amount for t in pending), \
        "one serial order of the two edits must leave every pending row on the series' amount"
