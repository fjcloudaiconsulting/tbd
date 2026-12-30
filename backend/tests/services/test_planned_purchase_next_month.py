"""TBD-864: a purchase planned for next month, on any account type.

The user enters it as pending with next month's date. It must not move any
figure of this month, and it must be in next month's forecast.
"""
from datetime import date
from decimal import Decimal

import pytest

from app.models import Account, AccountType, Transaction
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.transaction import TransactionStatus, TransactionType
from app.services import (
    account_balance_forecast_service, budget_service, forecast_service, spending_service,
)
from tests.services.test_bulk_update_dates import _seed, db_session  # noqa: F401  (fixture)

TODAY = date(2026, 12, 26)
DEC, JAN = date(2026, 12, 1), date(2027, 1, 1)


async def _figures(db, org_id: int, start: date) -> dict:
    budgets = await budget_service.list_budgets(db, org_id, start, today=TODAY)
    return {
        "budget": [b.spent for b in budgets],
        "forecast": await forecast_service.compute_forecast(
            db, org_id, period_start=start, today=TODAY),
        "donut": await spending_service.compute_spending_by_category(
            db, org_id, period_start=start, today=TODAY),
        "balances": await account_balance_forecast_service.compute_account_balance_forecast(
            db, org_id, period_start=start, today=TODAY),
    }


@pytest.mark.parametrize("january_on_roster", [True, False])
@pytest.mark.parametrize("slug", ["checking", "savings", "cash", "credit_card"])
async def test_planned_purchase_counts_only_in_its_own_month(db_session, slug, january_on_roster):
    db = db_session
    seed = await _seed(db)
    org_id = seed["org_id"]
    kind = AccountType(org_id=org_id, name="Kind", slug=slug, is_system=True)
    db.add(kind)
    await db.flush()
    (await db.get(Account, seed["src_id"])).account_type_id = kind.id
    db.add(BillingPeriod(org_id=org_id, start_date=DEC, end_date=None))
    if january_on_roster:
        db.add(BillingPeriod(org_id=org_id, start_date=JAN, end_date=date(2027, 1, 31)))
    db.add(Budget(
        org_id=org_id, category_id=seed["groceries_id"], amount=Decimal("500"),
        period_start=DEC, period_end=date(2026, 12, 31),
    ))
    await db.commit()

    async def plan(day: date, amount: str) -> None:
        db.add(Transaction(
            org_id=org_id, account_id=seed["src_id"], category_id=seed["groceries_id"],
            description="planned", amount=Decimal(amount), type=TransactionType.EXPENSE,
            status=TransactionStatus.PENDING, date=day,
        ))
        await db.commit()

    december = await _figures(db, org_id, DEC)
    assert december["budget"] == [Decimal("0")]

    await plan(JAN, "70")
    await plan(date(2027, 1, 10), "7")

    # A card purchase is spent, not pending, in its own month (TBD-860).
    half = "executed" if slug == "credit_card" else "pending"

    assert await _figures(db, org_id, DEC) == december
    if january_on_roster:
        january = await _figures(db, org_id, JAN)
        assert Decimal(january["forecast"][f"{half}_expense"]) == Decimal("77")
        assert [Decimal(c[half]) for c in january["forecast"]["categories"]] == [Decimal("77")]
        assert Decimal(january["forecast"]["forecast_expense"]) == Decimal("77")
        assert sum(Decimal(a["pending_delta"]) for a in january["balances"]["accounts"]) == Decimal("-77")

    # Control: the last day of December does count in December.
    await plan(date(2026, 12, 31), "5")
    after = await _figures(db, org_id, DEC)
    assert Decimal(after["forecast"][f"{half}_expense"]) == Decimal("5")
