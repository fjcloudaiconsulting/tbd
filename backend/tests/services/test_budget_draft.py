"""AI next-period budget draft (deterministic projection).

``suggest_next_period_budget`` proposes a next-period budget per expense
category from its trailing complete-month spend average over the plan
tier's lookback window (next period has no actuals, so the projection is
the average). No LLM, no entitlement gate — pure arithmetic. Offline:
in-memory sqlite.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from dateutil.relativedelta import relativedelta
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.account import Account, AccountType
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization
from app.services import budget_draft_service as svc
from app.services.billing_service import ensure_future_periods

# Anchor to the container's current month so the trailing lookback window
# ([current_month_start - n, current_month_start)) captures the seeded
# history deterministically.
TODAY = datetime.date.today()
CURRENT_MONTH_START = TODAY.replace(day=1)
NEXT_PERIOD_START = (CURRENT_MONTH_START + datetime.timedelta(days=32)).replace(day=1)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed(
    factory,
    *,
    months_back: tuple[int, ...] = (1, 2, 3),
    amount: Decimal = Decimal("300.00"),
) -> dict:
    org_id = 1
    async with factory() as db:
        db.add(Organization(id=org_id, name="org", billing_cycle_day=1))
        await db.commit()
        db.add(BillingPeriod(org_id=org_id, start_date=CURRENT_MONTH_START, end_date=None))
        await db.commit()
        groceries = Category(org_id=org_id, name="Groceries", slug="g", type=CategoryType.EXPENSE)
        db.add(groceries)
        await db.commit()
        at = AccountType(org_id=org_id, name="Checking", slug="checking")
        db.add(at)
        await db.flush()
        acct = Account(
            org_id=org_id, account_type_id=at.id, name="checking",
            balance=Decimal("1000.00"), currency="USD",
        )
        db.add(acct)
        await db.commit()
        cats = {"groceries": groceries.id}
        # A settled expense of $300 in each of the given trailing months.
        for n in months_back:
            d = (CURRENT_MONTH_START - datetime.timedelta(days=1))
            for _ in range(n - 1):
                d = (d.replace(day=1) - datetime.timedelta(days=1))
            settled = d.replace(day=15)
            db.add(Transaction(
                org_id=org_id, account_id=acct.id, category_id=groceries.id,
                description="x", amount=amount,
                type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED,
                settled_date=settled, date=settled,
            ))
        await db.commit()
        return {"org_id": org_id, "cats": cats, "account_id": acct.id,
                "account_type_id": at.id}


@pytest.mark.asyncio
async def test_draft_projects_next_period_from_trailing_average(session_factory):
    seed = await _seed(session_factory)
    org_id = seed["org_id"]
    async with session_factory() as db:
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "ok"
    assert out.period_start == NEXT_PERIOD_START
    by_cat = {s.category_id: s for s in out.suggestions}
    g = by_cat[seed["cats"]["groceries"]]
    # $900 over the org's 3 months of history → $300 average → projected
    # next-period budget.
    assert g.suggested_amount == Decimal("300.00")
    assert g.current_amount == Decimal("0.00")
    assert g.delta_amount == Decimal("300.00")
    assert "over the last 3 months" in g.reasoning
    assert "up to your last 3 months" in out.summary


@pytest.mark.asyncio
async def test_draft_skips_categories_already_budgeted_in_target(session_factory):
    seed = await _seed(session_factory)
    org_id = seed["org_id"]
    async with session_factory() as db:
        await ensure_future_periods(db, org_id)
        # A budget already exists for groceries in the target period.
        db.add(Budget(
            org_id=org_id, category_id=seed["cats"]["groceries"],
            amount=Decimal("123.00"), period_start=NEXT_PERIOD_START, period_end=None,
        ))
        await db.commit()
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert all(s.category_id != seed["cats"]["groceries"] for s in out.suggestions)


@pytest.mark.asyncio
async def test_draft_with_no_history_is_empty(session_factory):
    seed = await _seed(session_factory, months_back=())
    org_id = seed["org_id"]
    async with session_factory() as db:
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "empty_no_history"
    assert out.suggestions == []


@pytest.mark.asyncio
async def test_draft_for_a_new_org_divides_by_its_history_months(session_factory):
    """One month of history inside the lookback window divides by the
    org's one month of history, not by the window: $300 last month
    suggests $300, not $300 / 3 = $100."""
    seed = await _seed(session_factory, months_back=(1,))
    org_id = seed["org_id"]
    async with session_factory() as db:
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "ok"
    by_cat = {s.category_id: s for s in out.suggestions}
    g = by_cat[seed["cats"]["groceries"]]
    assert g.suggested_amount == Decimal("300.00")
    assert "over the last 1 month." in g.reasoning


@pytest.mark.asyncio
async def test_draft_with_no_expense_categories_returns_empty(session_factory):
    """A1: an org with no top-level expense categories must return
    ``empty_no_history`` — the early exit used to return a bare list and
    the caller's tuple unpack blew up into a 500."""
    org_id = 1
    async with session_factory() as db:
        db.add(Organization(id=org_id, name="org", billing_cycle_day=1))
        await db.commit()
        db.add(BillingPeriod(
            org_id=org_id, start_date=CURRENT_MONTH_START, end_date=None
        ))
        await db.commit()
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "empty_no_history"
    assert out.suggestions == []


@pytest.mark.asyncio
async def test_draft_averages_the_active_run_not_the_window(session_factory):
    """Daycare that started two months ago at $1000/month: the active run
    is those two months, so the draft is $1000 — not $2000 spread over
    the org's history divisor."""
    seed = await _seed(
        session_factory, months_back=(1, 2), amount=Decimal("1000.00")
    )
    org_id = seed["org_id"]
    async with session_factory() as db:
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "ok"
    by_cat = {s.category_id: s for s in out.suggestions}
    g = by_cat[seed["cats"]["groceries"]]
    assert g.suggested_amount == Decimal("1000.00")
    assert "over the last 2 months" in g.reasoning


@pytest.mark.asyncio
async def test_draft_dilutes_a_one_off_over_org_history(session_factory):
    """A lone $1200 last month is a one-off, not a monthly run-rate: the
    draft divides it by ``min(lookback, org history months)`` — here 3 —
    suggesting $400 rather than drafting the whole $1200."""
    seed = await _seed(
        session_factory, months_back=(1,), amount=Decimal("1200.00")
    )
    org_id = seed["org_id"]
    # A settled expense 5 months back (outside the lookback window but
    # inside org history) so the org's history is wider than one month.
    old = (CURRENT_MONTH_START - relativedelta(months=5)).replace(day=15)
    async with session_factory() as db:
        db.add(Transaction(
            org_id=org_id, account_id=seed["account_id"],
            category_id=seed["cats"]["groceries"], description="old",
            amount=Decimal("40.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.SETTLED, settled_date=old, date=old,
        ))
        await db.commit()
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "ok"
    by_cat = {s.category_id: s for s in out.suggestions}
    g = by_cat[seed["cats"]["groceries"]]
    assert g.suggested_amount == Decimal("400.00")
    assert "over the last 3 months" in g.reasoning


@pytest.mark.asyncio
async def test_draft_history_months_ignore_income_and_other_currencies(
    session_factory,
):
    """The org-history divisor counts only the rows the sums aggregate —
    scoped-currency expenses. A year of INCOME on the USD account and an
    old EUR expense do not stretch it: USD spend that started last month
    still divides by 1, so $300 suggests $300, not $300 / 3 = $100."""
    seed = await _seed(session_factory, months_back=(1,))
    org_id = seed["org_id"]
    old = (CURRENT_MONTH_START - relativedelta(months=11)).replace(day=15)
    async with session_factory() as db:
        (await db.get(Organization, org_id)).primary_currency = "USD"
        eur = Account(
            org_id=org_id, account_type_id=seed["account_type_id"],
            name="eur", balance=Decimal("0"), currency="EUR",
        )
        db.add(eur)
        await db.flush()
        salary = Category(
            org_id=org_id, name="Salary", slug="salary",
            type=CategoryType.INCOME,
        )
        db.add(salary)
        await db.flush()
        db.add(Transaction(
            org_id=org_id, account_id=seed["account_id"],
            category_id=salary.id, description="salary",
            amount=Decimal("4000.00"), type=TransactionType.INCOME,
            status=TransactionStatus.SETTLED, settled_date=old, date=old,
        ))
        db.add(Transaction(
            org_id=org_id, account_id=eur.id,
            category_id=seed["cats"]["groceries"], description="eur",
            amount=Decimal("500.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.SETTLED, settled_date=old, date=old,
        ))
        await db.commit()
        await ensure_future_periods(db, org_id)
    async with session_factory() as db:
        out = await svc.suggest_next_period_budget(
            db, org_id, period_start=NEXT_PERIOD_START
        )
    assert out.status == "ok"
    by_cat = {s.category_id: s for s in out.suggestions}
    g = by_cat[seed["cats"]["groceries"]]
    assert g.suggested_amount == Decimal("300.00")
