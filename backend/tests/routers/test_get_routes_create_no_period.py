"""The Dashboard, forecast and budget GETs never commit a ``BillingPeriod``.

Each route is called for an org with no period, then again after the period
the auto-create would have made really exists. The row count catches the write
(the body alone passes against the old code); the equal bodies prove that
dropping the write changed no response.

``GET /api/v1/forecast-plans`` is absent on purpose: it get-or-creates a
``ForecastPlan``, whose ``billing_period_id`` is NOT NULL, so it is a write.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Account, AccountType, Category, Organization
from app.models.base import Base
from app.models.billing import BillingPeriod
from app.models.category import CategoryType
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Role, User
from app.routers.budgets import router as budgets_router
from app.routers.forecast import router as forecast_router
from app.routers.forecast_plans import router as forecast_plans_router
from app.routers.transactions import router as transactions_router
from app.services import billing_service
from tests.factories import make_test_app

FORECAST = "/api/v1/forecast"
ACCOUNT_BALANCES = "/api/v1/forecast/account-balances"
CURRENT_PLAN = "/api/v1/forecast-plans/current"
SPENDING = "/api/v1/transactions/spending-by-category"
BUDGETS = "/api/v1/budgets"
UNKNOWN = "?period_start=2019-03-07"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed(factory) -> tuple[int, int]:
    """An org with no period and one expense settled today, plus another org
    whose open period must never be picked up."""
    today = datetime.date.today()
    async with factory() as db:
        # Not 1: that is also the fallback for a missing cycle day.
        org = Organization(name="No period", billing_cycle_day=15)
        other = Organization(name="Other", billing_cycle_day=1)
        db.add_all([org, other])
        await db.flush()
        user = User(
            org_id=org.id, username="owner", email="owner@example.com",
            password_hash="x", role=Role.OWNER, is_active=True, email_verified=True,
        )
        checking = AccountType(org_id=org.id, name="Checking", slug="checking", is_system=True)
        food = Category(org_id=org.id, name="Food", slug="food", type=CategoryType.EXPENSE)
        db.add_all([
            user, checking, food,
            BillingPeriod(org_id=other.id, start_date=datetime.date(2020, 1, 1)),
        ])
        await db.flush()
        account = Account(
            org_id=org.id, name="Main", account_type_id=checking.id,
            balance=Decimal("1000.00"), currency="EUR", is_default=True,
        )
        db.add(account)
        await db.flush()
        db.add(Transaction(
            org_id=org.id, account_id=account.id, category_id=food.id,
            description="groceries", amount=Decimal("8.00"), type=TransactionType.EXPENSE,
            status=TransactionStatus.SETTLED, date=today, settled_date=today,
        ))
        await db.commit()
        return org.id, user.id


async def _period_count(factory, org_id: int) -> int:
    async with factory() as db:
        return await db.scalar(
            select(func.count()).select_from(BillingPeriod)
            .where(BillingPeriod.org_id == org_id)
        )


@pytest.mark.parametrize("url, sums_expense", [
    (FORECAST, True),
    (FORECAST + UNKNOWN, True),
    (ACCOUNT_BALANCES, False),
    (CURRENT_PLAN, False),
    (SPENDING, True),
    (SPENDING + UNKNOWN, True),
    (BUDGETS, False),
])
async def test_get_commits_no_period_and_answers_as_if_one_were_open(
    session_factory, url, sums_expense,
):
    org_id, user_id = await _seed(session_factory)

    async def _user(factory) -> User:
        async with factory() as db:
            return await db.get(User, user_id)

    app = make_test_app(
        session_factory,
        routers=[budgets_router, forecast_router, forecast_plans_router, transactions_router],
        current_user=_user,
    )
    with TestClient(app) as client:
        without_period = client.get(url)
        assert without_period.status_code == 200, without_period.text
        assert await _period_count(session_factory, org_id) == 0, f"GET {url} committed a period"

        async with session_factory() as db:
            await billing_service.get_current_period(db, org_id)
        assert await _period_count(session_factory, org_id) == 1
        with_period = client.get(url)

    assert with_period.status_code == 200, with_period.text
    assert without_period.json() == with_period.json()
    if sums_expense:
        # The expense is in the window, so an all-zero stand-in fails too.
        assert Decimal(without_period.json()["executed_expense"]) == Decimal("8.00")
