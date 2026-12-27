"""TBD-881, the HTTP half: the forecast bulk items 409 and the new
``POST /api/v1/budgets/bulk`` status surface. Service internals live in
tests/services/test_bulk_save_guards.py.
"""
from __future__ import annotations

import datetime
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.main import app as full_app
from app.models import Base
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.forecast_plan import (
    ForecastItemType,
    ForecastPlan,
    ForecastPlanItem,
    PlanStatus,
)
from app.models.user import Organization, Role, User
from app.routers.budgets import router as budgets_router
from app.routers.forecast_plans import router as forecast_plans_router
from app.security import hash_password
from app.services.exceptions import ConflictError, NotFoundError, ValidationError


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed(factory) -> dict:
    async with factory() as db:
        org = Organization(name="org", billing_cycle_day=1)
        other = Organization(name="other", billing_cycle_day=1)
        db.add_all([org, other])
        await db.flush()
        user = User(
            org_id=org.id, username="member", email="m@x.example",
            password_hash=hash_password("pw-1234567"), role=Role.MEMBER,
            is_superadmin=False, is_active=True, email_verified=True,
        )
        db.add(user)
        period = BillingPeriod(
            org_id=org.id, start_date=datetime.date.today().replace(day=1),
        )
        db.add(period)
        await db.flush()
        rent = Category(org_id=org.id, name="Rent", type=CategoryType.EXPENSE)
        fun = Category(org_id=org.id, name="Fun", type=CategoryType.EXPENSE)
        groceries = Category(org_id=org.id, name="Groceries", type=CategoryType.EXPENSE)
        foreign = Category(org_id=other.id, name="Foreign", type=CategoryType.EXPENSE)
        db.add_all([rent, fun, groceries, foreign])
        await db.flush()
        sub = Category(
            org_id=org.id, name="Parking", type=CategoryType.EXPENSE,
            parent_id=rent.id,
        )
        plan = ForecastPlan(
            org_id=org.id, billing_period_id=period.id, status=PlanStatus.DRAFT,
        )
        db.add(plan)
        await db.flush()
        item = ForecastPlanItem(
            plan_id=plan.id, org_id=org.id, category_id=rent.id,
            type=ForecastItemType.EXPENSE, planned_amount=Decimal("100.00"),
        )
        budget = Budget(
            org_id=org.id, category_id=groceries.id, amount=Decimal("300.00"),
            period_start=period.start_date,
        )
        db.add_all([item, budget, sub])
        await db.commit()
        return {
            "user_id": user.id, "org_id": org.id, "plan_id": plan.id,
            "item_id": item.id, "rent_id": rent.id, "fun_id": fun.id,
            "groceries_id": groceries.id, "sub_id": sub.id,
            "foreign_id": foreign.id, "period_start": period.start_date.isoformat(),
        }


def _make_app(factory, user_id: int) -> FastAPI:
    app = FastAPI()

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            yield s

    async def override_user() -> User:
        async with factory() as db:
            return (await db.execute(select(User).where(User.id == user_id))).scalar_one()

    def override_factory():
        return factory

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_factory] = override_factory
    app.dependency_overrides[get_current_user] = override_user
    app.include_router(budgets_router)
    app.include_router(forecast_plans_router)

    for exc_class in (NotFoundError, ValidationError, ConflictError):
        app.add_exception_handler(exc_class, full_app.exception_handlers[exc_class])
    return app


# ── POST /forecast-plans/{plan_id}/items/bulk ─────────────────────────────


@pytest.mark.asyncio
async def test_a_stale_item_is_a_409_and_the_plan_is_untouched(session_factory):
    ids = await _seed(session_factory)
    async with session_factory() as db:
        (await db.get(ForecastPlanItem, ids["item_id"])).planned_amount = Decimal("150.00")
        await db.commit()

    with TestClient(_make_app(session_factory, ids["user_id"])) as client:
        res = client.post(
            f"/api/v1/forecast-plans/{ids['plan_id']}/items/bulk",
            json={"items": [
                {"category_id": ids["rent_id"], "type": "expense",
                 "planned_amount": "110.00", "expected_amount": "100.00"},
            ]},
        )
    assert res.status_code == 409
    assert res.json()["code"] == "forecast_item_changed"
    async with session_factory() as db:
        assert (await db.get(ForecastPlanItem, ids["item_id"])).planned_amount == Decimal("150.00")


@pytest.mark.asyncio
async def test_bulk_items_without_expected_amount_still_upsert(session_factory):
    ids = await _seed(session_factory)
    with TestClient(_make_app(session_factory, ids["user_id"])) as client:
        res = client.post(
            f"/api/v1/forecast-plans/{ids['plan_id']}/items/bulk",
            json={"items": [
                {"category_id": ids["rent_id"], "type": "expense", "planned_amount": "110.00"},
                {"category_id": ids["fun_id"], "type": "expense", "planned_amount": "40.00"},
            ]},
        )
    assert res.status_code == 200
    assert len(res.json()["items"]) == 2


# ── POST /api/v1/budgets/bulk ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bulk_budgets_created_together(session_factory):
    ids = await _seed(session_factory)
    with TestClient(_make_app(session_factory, ids["user_id"])) as client:
        res = client.post("/api/v1/budgets/bulk", json={"items": [
            {"category_id": ids["rent_id"], "amount": "900.00"},
            {"category_id": ids["fun_id"], "amount": "80.00"},
        ]})
    assert res.status_code == 201
    assert {r["category_id"] for r in res.json()} == {ids["rent_id"], ids["fun_id"]}
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 3


@pytest.mark.asyncio
async def test_one_existing_budget_is_a_409_and_no_row_is_written(session_factory):
    ids = await _seed(session_factory)
    with TestClient(_make_app(session_factory, ids["user_id"])) as client:
        res = client.post("/api/v1/budgets/bulk", json={"items": [
            {"category_id": ids["rent_id"], "amount": "900.00"},
            {"category_id": ids["groceries_id"], "amount": "300.00"},
        ]})
    assert res.status_code == 409
    assert res.json()["code"] == "budget_exists"
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 1


@pytest.mark.asyncio
async def test_foreign_and_sub_categories_and_duplicates_are_refused(session_factory):
    """Same ValidationError the single create raises: 400 like it."""
    ids = await _seed(session_factory)
    with TestClient(_make_app(session_factory, ids["user_id"])) as client:
        for items in (
            [{"category_id": ids["foreign_id"], "amount": "10.00"}],
            [{"category_id": ids["sub_id"], "amount": "10.00"}],
            [{"category_id": ids["rent_id"], "amount": "10.00"},
             {"category_id": ids["rent_id"], "amount": "20.00"}],
        ):
            res = client.post("/api/v1/budgets/bulk", json={"items": items})
            assert res.status_code == 400, (items, res.status_code, res.json())
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 1
