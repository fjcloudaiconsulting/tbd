"""TBD-512: turning auto-settle on leaves payments due before that day pending.

``recurring_transactions.auto_settle_from`` holds the day auto-settle was
switched on. The sweep (``due_auto_settle_units``) and generation
(``_create_occurrence``) settle nothing due before it. NULL means no bound: a
series that was on before the column existed, or was created with it on, settles
everything due, as it always did.

Every row has its own amount, so a balance says WHICH rows settled.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from app.models.recurring import RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.schemas.recurring import RecurringUpdate
from app.schemas.transaction import PromoteToRecurringRequest
from app.services import recurring_service, transaction_service

from tests.services.test_recurring_transfers import (  # noqa: F401  (fixtures)
    AMOUNT, TODAY, _balances, _create, _rows, db, seed,
)

pytestmark = pytest.mark.asyncio

PENDING, SETTLED = TransactionStatus.PENDING, TransactionStatus.SETTLED
DAY = datetime.timedelta(days=1)
OLD = datetime.date(2026, 6, 5)
NEXT_CYCLE = datetime.date(2026, 8, 5)  # past the open cycle: generation writes nothing


async def _expense(db, seed, **over) -> RecurringTransaction:
    return await _create(db, seed, **{
        "type": "expense", "to_account_id": None, "category_id": seed["food"],
        "description": "Rent", "next_due_date": NEXT_CYCLE, **over,
    })


async def _update(db, seed, r, today=TODAY, **fields) -> RecurringTransaction:
    return await recurring_service.update_recurring(
        db, seed["org_id"], r.id, RecurringUpdate(**fields), today=today,
    )


async def _add(db, seed, rid, due, amount, **over) -> Transaction:
    tx = Transaction(**{
        "org_id": seed["org_id"], "account_id": seed["main"], "category_id": seed["food"],
        "description": "Rent", "amount": Decimal(amount), "type": TransactionType.EXPENSE,
        "status": PENDING, "date": due, "recurring_id": rid, **over,
    })
    db.add(tx)
    await db.commit()
    return tx


async def _add_pair(db, seed, exp_rid, inc_rid, exp_due, inc_due) -> tuple[Transaction, Transaction]:
    over = {"category_id": seed["transfer"]}
    exp = await _add(db, seed, exp_rid, exp_due, "250.00", **over)
    inc = await _add(db, seed, inc_rid, inc_due, "250.00", **over,
                     account_id=seed["savings"], type=TransactionType.INCOME)
    exp.linked_transaction_id, inc.linked_transaction_id = inc.id, exp.id
    await db.commit()
    return exp, inc


async def _generate(db, seed, today=TODAY) -> dict:
    return await recurring_service.generate_due_transactions(db, seed["org_id"], today=today)


async def _statuses(db, seed) -> dict[datetime.date, TransactionStatus]:
    return {t.date: t.status for t in await _rows(db, seed["org_id"])}


async def _moved(db, seed, before) -> tuple[Decimal, Decimal]:
    after = await _balances(db, seed)
    return tuple(after[seed[a]] - before[seed[a]] for a in ("main", "savings"))


# ── the reported bug ───────────────────────────────────────────────────────


async def test_switching_on_leaves_older_pending_rows_and_the_balance_alone(db, seed):
    """FENCE. Wrong implementations: no lower bound (all three due rows settle,
    -81.00), and a bound that excludes the day itself (nothing settles)."""
    r = await _expense(db, seed)
    for due, amount in ((OLD, "11.00"), (TODAY - DAY, "23.00"), (TODAY, "47.00"), (TODAY + DAY, "95.00")):
        await _add(db, seed, r.id, due, amount)
    before = await _balances(db, seed)

    await _update(db, seed, r, auto_settle=True)
    out = await _generate(db, seed)

    assert await _moved(db, seed, before) == (Decimal("-47.00"), 0)
    assert await _statuses(db, seed) == {
        OLD: PENDING, TODAY - DAY: PENDING, TODAY: SETTLED, TODAY + DAY: PENDING,
    }
    assert out["settled"] == 1

    # Later runs settle what comes due, and still not the old rows.
    await _generate(db, seed, TODAY + DAY)
    assert await _moved(db, seed, before) == (Decimal("-142.00"), 0)


async def test_generation_writes_an_occurrence_due_before_the_switch_as_pending(db, seed):
    """FENCE. Wrong implementation: a bound in the sweep only. The schedule is a
    week behind, and generation itself wrote Jul 3 as settled."""
    r = await _expense(db, seed, frequency="weekly", next_due_date=TODAY - 7 * DAY)
    before = await _balances(db, seed)

    await _update(db, seed, r, auto_settle=True)
    out = await _generate(db, seed)

    statuses = await _statuses(db, seed)
    assert (statuses[TODAY - 7 * DAY], statuses[TODAY]) == (PENDING, SETTLED)
    assert await _moved(db, seed, before) == (-AMOUNT, 0)
    assert (out["generated"], out["settled"]) == (5, 1)


async def test_a_series_with_no_bound_settles_everything_due(db, seed):
    """FENCE. Wrong implementation: NULL read as "from today"."""
    r = await _expense(
        db, seed, auto_settle=True, frequency="weekly", next_due_date=TODAY - 7 * DAY,
    )
    assert r.auto_settle_from is None
    await _add(db, seed, r.id, OLD, "11.00")
    before = await _balances(db, seed)

    await _generate(db, seed)

    statuses = await _statuses(db, seed)
    assert [statuses[d] for d in (OLD, TODAY - 7 * DAY, TODAY)] == [SETTLED] * 3
    assert await _moved(db, seed, before) == (-(Decimal("11.00") + 2 * AMOUNT), 0)


# ── when the bound is written ──────────────────────────────────────────────


async def test_the_bound_follows_the_switch(db, seed):
    """FENCE. Wrong implementations: never cleared, or the first day kept when
    auto-settle is turned on again."""
    r = await _expense(db, seed)
    assert r.auto_settle_from is None
    assert (await _update(db, seed, r, auto_settle=True)).auto_settle_from == TODAY
    assert (await _update(db, seed, r, TODAY + DAY, auto_settle=False)).auto_settle_from is None
    again = TODAY + 9 * DAY
    assert (await _update(db, seed, r, again, auto_settle=True)).auto_settle_from == again


@pytest.mark.parametrize("bound", [None, OLD])
@pytest.mark.parametrize("fields", [
    {"auto_settle": True}, {"description": "Flat"}, {"is_active": True},
])
async def test_an_update_that_is_not_a_switch_keeps_the_bound(db, seed, bound, fields):
    """FENCE. Wrong implementation: today on every ``auto_settle: true``, which
    would hold back the unsettled rows of a series that was already on."""
    r = await _expense(db, seed, auto_settle=True)
    r.auto_settle_from = bound
    r.is_active = "is_active" not in fields
    await db.commit()
    assert (await _update(db, seed, r, **fields)).auto_settle_from == bound


async def test_a_new_series_has_no_bound(db, seed):
    """GUARD. Creating a series with auto-settle on is not a switch."""
    assert (await _expense(db, seed, auto_settle=True)).auto_settle_from is None
    tx = await _add(db, seed, None, TODAY, "11.00")
    await transaction_service.promote_to_recurring(
        db, seed["org_id"], tx.id,
        PromoteToRecurringRequest(frequency="monthly", next_due_date=NEXT_CYCLE, auto_settle=True),
        today=TODAY,
    )
    promoted = await db.get(RecurringTransaction, tx.recurring_id)
    assert (promoted.auto_settle, promoted.auto_settle_from) == (True, None)


# ── what "due" means ───────────────────────────────────────────────────────


async def test_an_old_row_moved_past_the_switch_settles_on_its_expected_date(db, seed):
    """FENCE. Wrong implementation: the bound read against ``date`` instead of
    the expected settlement the sweep goes by (TBD-791)."""
    r = await _expense(db, seed)
    await _add(db, seed, r.id, OLD, "11.00", settled_date=TODAY + DAY)
    await _update(db, seed, r, auto_settle=True)
    before = await _balances(db, seed)

    await _generate(db, seed)
    assert await _moved(db, seed, before) == (0, 0)
    await _generate(db, seed, TODAY + DAY)
    assert await _moved(db, seed, before) == (Decimal("-11.00"), 0)


async def test_a_pair_is_due_with_its_later_leg(db, seed):
    """FENCE. Wrong implementation: the bound applied to each row, which drops
    the earlier leg and leaves the later one waiting for it forever."""
    r = await _create(db, seed, next_due_date=NEXT_CYCLE)
    await _add_pair(db, seed, r.id, r.id, OLD, OLD)
    await _add_pair(db, seed, r.id, r.id, TODAY - DAY, TODAY + DAY)
    await _update(db, seed, r, auto_settle=True)
    before = await _balances(db, seed)

    await _generate(db, seed)
    assert await _moved(db, seed, before) == (0, 0)
    await _generate(db, seed, TODAY + DAY)
    assert await _moved(db, seed, before) == (-AMOUNT, AMOUNT)
    statuses = await _statuses(db, seed)
    assert statuses == {OLD: PENDING, TODAY - DAY: SETTLED, TODAY + DAY: SETTLED}


@pytest.mark.parametrize("bounds, settles", [
    ((None, TODAY), False), ((TODAY, None), False),
    ((OLD, TODAY), False), ((TODAY, OLD), False),
    ((None, OLD), True), ((None, None), True),
])
async def test_a_pair_across_two_series_obeys_the_later_bound(db, seed, bounds, settles):
    """FENCE. Wrong implementations: one leg's bound, the first one set, or the
    earlier of the two. Two pending rows of different series can be paired."""
    ids = []
    for bound in bounds:
        r = await _expense(db, seed, auto_settle=True)
        r.auto_settle_from = bound
        ids.append(r.id)
    await _add_pair(db, seed, *ids, TODAY - DAY, TODAY - DAY)
    before = await _balances(db, seed)

    await _generate(db, seed)
    assert await _moved(db, seed, before) == ((-AMOUNT, AMOUNT) if settles else (0, 0))


@pytest.mark.parametrize("bound, moved", [(TODAY, 0), (None, AMOUNT)])
async def test_the_open_leg_of_a_half_settled_pair_goes_by_its_own_date(db, seed, bound, moved):
    """FENCE. The user settled the expense leg by hand today, and the income leg
    was due before the switch: it stays pending like any older payment. With no
    bound the sweep completes the pair, whatever date the settled leg carries.
    Wrong implementation: the settled leg's date counted as the pair's due date."""
    r = await _create(db, seed, next_due_date=NEXT_CYCLE, auto_settle=True)
    r.auto_settle_from = bound
    exp, _inc = await _add_pair(db, seed, r.id, r.id, OLD, OLD)
    exp.status, exp.settled_date = SETTLED, TODAY if bound else TODAY + DAY
    await db.commit()
    before = await _balances(db, seed)

    await _generate(db, seed)
    assert await _moved(db, seed, before) == (0, moved)
