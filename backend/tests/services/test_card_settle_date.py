"""TBD-858: settling a card purchase must not move it to the day of the click.

"Settled" on a card means the purchase is on the bill, which the user confirms
days or weeks later. Budgets and card statements both read
``coalesce(settled_date, date)``, so the old today stamp moved the spending to
another budget month and the payment to another bill.
"""
from datetime import date, timedelta

import pytest

from app.models import Account, AccountType, Transaction
from app.models.transaction import TransactionStatus
from app.schemas.transaction import TransactionUpdate
from app.services import transaction_service
from app.services.exceptions import ValidationError
from tests.services.test_bulk_update_dates import (  # noqa: F401  (fixture)
    _bulk, _get, _pending, _seed, _transfer, db_session,
)

BOUGHT = date(2026, 5, 1)


async def _card_seed(db) -> dict:
    """The shared seed with its ``src`` account turned into a card."""
    seed = await _seed(db)
    card = AccountType(org_id=seed["org_id"], name="Card", slug="credit_card", is_system=True)
    db.add(card)
    await db.flush()
    (await db.get(Account, seed["src_id"])).account_type_id = card.id
    await db.commit()
    return seed


async def _update(db, seed, tx_id, **fields) -> Transaction:
    await transaction_service.update_transaction(
        db, seed["org_id"], tx_id, TransactionUpdate(**fields)
    )
    return await _get(db, tx_id)


@pytest.mark.parametrize("expected, settles_on", [
    (None, BOUGHT),
    (date(2026, 5, 4), date(2026, 5, 4)),  # already arrived: kept
    (date(2099, 1, 1), BOUGHT),  # still ahead, yet it is on the bill now
])
async def test_card_purchase_settles_on_its_own_dates(db_session, expected, settles_on):
    seed = await _card_seed(db_session)
    tx = await _pending(db_session, seed, settled=expected)

    row = await _update(db_session, seed, tx, status="settled")

    assert row.status == TransactionStatus.SETTLED
    assert (row.date, row.settled_date) == (BOUGHT, settles_on)


async def test_a_date_sent_by_the_caller_wins(db_session):
    seed = await _card_seed(db_session)
    tx = await _pending(db_session, seed, settled=date(2026, 5, 4))
    row = await _update(
        db_session, seed, tx, status="settled", settled_date=date(2026, 5, 9))
    assert row.settled_date == date(2026, 5, 9)


async def test_clearing_the_expected_date_while_settling_falls_back_to_the_purchase(db_session):
    seed = await _card_seed(db_session)
    tx = await _pending(db_session, seed, settled=date(2026, 5, 4))
    row = await _update(db_session, seed, tx, status="settled", settled_date=None)
    assert row.settled_date == BOUGHT


async def test_the_purchase_date_and_account_of_the_same_edit_count(db_session):
    """The rule reads the row as edited: its new date, its new account."""
    seed = await _card_seed(db_session)
    tx = await _pending(db_session, seed)
    row = await _update(db_session, seed, tx, status="settled", date=date(2026, 5, 7))
    assert (row.date, row.settled_date) == (date(2026, 5, 7), date(2026, 5, 7))

    moved = await _pending(db_session, seed)
    row = await _update(
        db_session, seed, moved, status="settled", account_id=seed["third_id"])
    assert row.settled_date == date.today()  # no longer on a card


async def test_bulk_settle_keeps_each_card_purchase_on_its_date(db_session):
    seed = await _card_seed(db_session)
    first = await _pending(db_session, seed)
    second = await _pending(db_session, seed, tx_date=date(2026, 4, 20))

    updated, skipped, notes = await _bulk(db_session, seed, [first, second], status="settled")

    assert (updated, skipped, notes) == (2, [], [])
    assert (await _get(db_session, first)).settled_date == BOUGHT
    assert (await _get(db_session, second)).settled_date == date(2026, 4, 20)


async def test_a_future_card_purchase_still_cannot_settle(db_session):
    seed = await _card_seed(db_session)
    tx = await _pending(db_session, seed, tx_date=date.today() + timedelta(days=5))
    with pytest.raises(ValidationError):
        await _update(db_session, seed, tx, status="settled")


async def test_other_accounts_still_settle_today(db_session):
    seed = await _seed(db_session)
    plain = await _pending(db_session, seed, settled=date(2026, 5, 4))
    row = await _update(db_session, seed, plain, status="settled")
    assert row.settled_date == date.today()


async def test_a_transfer_leg_on_a_card_still_settles_today(db_session):
    """A payment to the card settles when the money moves, not when planned."""
    seed = await _card_seed(db_session)
    leg, _ = await _transfer(db_session, seed)
    await _update(db_session, seed, leg, status="pending")
    row = await _update(db_session, seed, leg, status="settled")
    assert row.settled_date == date.today()
