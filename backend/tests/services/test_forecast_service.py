"""forecast_service period-window bucketing uses the effective settled date.

A PENDING transaction dated in May but carrying a June settled-date estimate
must count toward the June forecast window (cash-basis), consistent with the
transactions list and reports.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Account, AccountType, Category, Organization
from app.models.base import Base
from app.models.billing import BillingPeriod
from app.models.category import CategoryType
from app.models.recurring import Frequency, RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.schemas.forecast import ForecastResponse
from app.services import budget_service, forecast_service, recurring_service


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(Engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_org(db_session) -> tuple[Organization, Account, Category]:
    org = Organization(name="T", billing_cycle_day=1)
    db_session.add(org)
    await db_session.flush()
    at = AccountType(org_id=org.id, name="Checking", slug="checking", is_system=True)
    db_session.add(at)
    await db_session.flush()
    acct = Account(org_id=org.id, name="Main", account_type_id=at.id,
                   balance=Decimal("0"), currency="EUR")
    db_session.add(acct)
    await db_session.flush()
    cat = Category(org_id=org.id, name="Food", slug="food", type=CategoryType.EXPENSE)
    db_session.add(cat)
    await db_session.flush()
    # Explicit June 2026 period so the window is deterministic.
    db_session.add(BillingPeriod(
        org_id=org.id, start_date=date(2026, 6, 1), end_date=date(2026, 6, 30),
    ))
    await db_session.commit()
    return org, acct, cat


@pytest.mark.asyncio
async def test_pending_window_buckets_by_effective_settled_date(db_session):
    """A PENDING expense dated 2026-05-31 with settled_date 2026-06-15 counts
    in the June forecast window, not the May one.
    """
    org, acct, cat = await _seed_org(db_session)
    db_session.add(Transaction(
        org_id=org.id, account_id=acct.id, category_id=cat.id,
        description="GBLT", amount=Decimal("459.68"),
        type=TransactionType.EXPENSE, status=TransactionStatus.PENDING,
        date=date(2026, 5, 31), settled_date=date(2026, 6, 15),
    ))
    await db_session.commit()

    fc = await forecast_service.compute_forecast(
        db_session, org.id, period_start=date(2026, 6, 1)
    )
    # GBLT must land in June's pending bucket via its settled date.
    assert float(fc["pending_expense"]) == 459.68


@pytest.mark.asyncio
async def test_pending_card_purchases_are_not_spent_on_day_one(db_session):
    """The reported bug: on the first day of a period, a dashboard holding
    only pending card purchases dated in it must read Spent so far == 0 —
    the same empty answer the Transactions list gives for status=settled.
    A purchase dated later in the month is not spent either."""
    org, acct, cat = await _seed_org(db_session)
    card_type = AccountType(org_id=org.id, name="Card", slug="credit_card", is_system=True)
    db_session.add(card_type)
    await db_session.flush()
    card = Account(org_id=org.id, name="Visa", account_type_id=card_type.id,
                   balance=Decimal("0"), currency="EUR")
    db_session.add(card)
    await db_session.flush()
    db_session.add(BillingPeriod(
        org_id=org.id, start_date=date(2026, 7, 1), end_date=date(2026, 7, 31),
    ))
    db_session.add_all([
        Transaction(
            org_id=org.id, account_id=card.id, category_id=cat.id,
            description="day one", amount=Decimal("302.46"),
            type=TransactionType.EXPENSE, status=TransactionStatus.PENDING,
            date=date(2026, 7, 1),
        ),
        Transaction(
            org_id=org.id, account_id=card.id, category_id=cat.id,
            description="later in the month", amount=Decimal("50.00"),
            type=TransactionType.EXPENSE, status=TransactionStatus.PENDING,
            date=date(2026, 7, 18),
        ),
    ])
    await db_session.commit()

    fc = await forecast_service.compute_forecast(
        db_session, org.id, period_start=date(2026, 7, 1), today=date(2026, 7, 1),
    )
    assert Decimal(fc["executed_expense"]) == Decimal("0")
    # Both purchases stay visible in the period's pending half, once.
    assert Decimal(fc["pending_expense"]) == Decimal("352.46")


@pytest.mark.asyncio
async def test_recurring_card_charges_generated_ahead_are_not_spent(db_session):
    """The reported bug on its real rows: ``generate_due_transactions``
    writes this period's recurring card charges ahead of their due date as
    PENDING with settled_date NULL — even with ``auto_settle`` on, a future
    due date does not settle early. Those generated rows are not spent on
    day one; they sit in the forecast's pending half, each counted once."""
    org, acct, cat = await _seed_org(db_session)
    card_type = AccountType(org_id=org.id, name="Card", slug="credit_card", is_system=True)
    db_session.add(card_type)
    await db_session.flush()
    card = Account(org_id=org.id, name="Visa", account_type_id=card_type.id,
                   balance=Decimal("0"), currency="EUR")
    db_session.add(card)
    await db_session.flush()
    db_session.add(BillingPeriod(
        org_id=org.id, start_date=date(2026, 7, 1), end_date=date(2026, 7, 31),
    ))
    db_session.add_all([
        RecurringTransaction(
            org_id=org.id, account_id=card.id, category_id=cat.id,
            description="Streaming", amount=Decimal("12.99"), type="expense",
            frequency=Frequency.MONTHLY, next_due_date=date(2026, 7, 18),
            auto_settle=False, is_active=True,
        ),
        RecurringTransaction(
            org_id=org.id, account_id=card.id, category_id=cat.id,
            description="Cloud", amount=Decimal("289.47"), type="expense",
            frequency=Frequency.MONTHLY, next_due_date=date(2026, 7, 25),
            auto_settle=True, is_active=True,
        ),
    ])
    await db_session.commit()

    await recurring_service.generate_due_transactions(
        db_session, org.id, today=date(2026, 7, 1),
    )

    rows = (await db_session.execute(
        select(Transaction).where(Transaction.org_id == org.id)
    )).scalars().all()
    assert {r.date for r in rows} == {date(2026, 7, 18), date(2026, 7, 25)}
    for r in rows:
        assert r.status == TransactionStatus.PENDING
        assert r.settled_date is None

    fc = await forecast_service.compute_forecast(
        db_session, org.id, period_start=date(2026, 7, 1), today=date(2026, 7, 1),
    )
    assert Decimal(fc["executed_expense"]) == Decimal("0")
    assert Decimal(fc["pending_expense"]) == Decimal("302.46")

    spent = await budget_service._compute_spent(
        db_session, org.id, cat.id, date(2026, 7, 1), date(2026, 7, 31),
    )
    assert spent == Decimal("0")


@pytest.mark.asyncio
async def test_response_model_validates_and_preserves_wire_shape(db_session):
    """ForecastResponse validates the real compute_forecast payload and, once
    serialised as JSON, reproduces the exact same wire shape the service emits
    today — so adding response_model= to the endpoint is behaviour-preserving.
    """
    org, acct, cat = await _seed_org(db_session)
    # One settled expense and one pending expense so both totals and the
    # per-category breakdown are exercised.
    db_session.add(Transaction(
        org_id=org.id, account_id=acct.id, category_id=cat.id,
        description="Groceries", amount=Decimal("120.50"),
        type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED,
        date=date(2026, 6, 5), settled_date=date(2026, 6, 5),
    ))
    db_session.add(Transaction(
        org_id=org.id, account_id=acct.id, category_id=cat.id,
        description="Pending", amount=Decimal("30.00"),
        type=TransactionType.EXPENSE, status=TransactionStatus.PENDING,
        date=date(2026, 6, 20), settled_date=date(2026, 6, 20),
    ))
    await db_session.commit()

    fc = await forecast_service.compute_forecast(
        db_session, org.id, period_start=date(2026, 6, 1)
    )

    # Model accepts the real payload.
    model = ForecastResponse.model_validate(fc)

    # Serialised JSON is byte-identical to the untyped dict the service
    # returns today (money fields stay strings, dates stay ISO strings).
    dumped = model.model_dump(mode="json")
    assert dumped == fc
