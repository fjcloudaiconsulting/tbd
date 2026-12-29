"""TBD-881: the bulk plan-item save guard under REAL MySQL row locks.

Run with PLAN_SAVE_GUARD_MYSQL_URL=mysql+aiomysql://... pointing at a
disposable database already at ``alembic upgrade head``. SQLite serialises
writers, so only InnoDB shows two saves holding the plan row lock in turn:
one passes the ``expected_amount`` check and commits; the other re-reads
under the lock and gets 409 ``forecast_item_changed`` — never a 500 from an
uncaught IntegrityError. The fixture deletes the rows it writes.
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

from app.models.billing import BillingPeriod
from app.models.category import Category, CategoryType
from app.models.forecast_plan import (
    ForecastItemType,
    ForecastPlan,
    ForecastPlanItem,
    PlanStatus,
)
from app.models.user import Organization
from app.schemas.forecast_plan import (
    BulkUpsertItem,
    BulkUpsertRequest,
    ForecastPlanItemCreate,
)
from app.services import forecast_plan_service
from app.services.exceptions import ConflictError

URL = os.environ.get("PLAN_SAVE_GUARD_MYSQL_URL")
if not URL:
    # CI sets REQUIRED=1, so a missing URL there is red, never a skip.
    if os.environ.get("PLAN_SAVE_GUARD_MYSQL_REQUIRED") == "1":
        raise RuntimeError("PLAN_SAVE_GUARD_MYSQL_URL is required here")
    pytestmark = pytest.mark.skipif(True, reason="PLAN_SAVE_GUARD_MYSQL_URL not set")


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
                for table in ("forecast_plan_items", "forecast_plans", "categories",
                              "billing_periods", "organizations"):
                    if table == "organizations":
                        await conn.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org_id})
                    else:
                        await conn.execute(text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org_id})
        await eng.dispose()


async def _seed(factory) -> dict:
    """Org + open period + draft plan with one item (Rent, 100.00)."""
    out: dict = {}
    async with factory() as db:
        org = Organization(name=f"race-{uuid.uuid4()}", billing_cycle_day=1)
        db.add(org)
        await db.flush()
        factory.orgs.append(org.id)
        period = BillingPeriod(org_id=org.id, start_date=datetime.date(2026, 5, 1))
        db.add(period)
        rent = Category(org_id=org.id, name="Rent", type=CategoryType.EXPENSE)
        fun = Category(org_id=org.id, name="Fun", type=CategoryType.EXPENSE)
        db.add_all([rent, fun])
        await db.flush()
        plan = ForecastPlan(org_id=org.id, billing_period_id=period.id, status=PlanStatus.DRAFT)
        db.add(plan)
        await db.flush()
        item = ForecastPlanItem(plan_id=plan.id, org_id=org.id, category_id=rent.id,
                                type=ForecastItemType.EXPENSE, planned_amount=Decimal("100.00"))
        db.add(item)
        await db.commit()
        out.update(org_id=org.id, plan_id=plan.id, rent_id=rent.id, fun_id=fun.id, item_id=item.id)
    return out


def _body(category_id: int, amount: str, expected) -> BulkUpsertRequest:
    return BulkUpsertRequest(items=[BulkUpsertItem(
        category_id=category_id, type="expense",
        planned_amount=Decimal(amount), expected_amount=expected)])


async def _race(factory, *calls):
    """Every session takes a plain read first — like every real request,
    which reads the user — so REPEATABLE READ holds a stale snapshot; then
    all sessions release on one event and call bulk_upsert together."""
    gate = asyncio.Barrier(len(calls) + 1)

    async def run(sess, call):
        await sess.execute(select(Organization.id).limit(1))  # opens the snapshot
        await gate.wait()  # release only once every session has its snapshot
        return await call(sess)

    sessions = [factory() for _ in calls]
    try:
        tasks = [asyncio.create_task(run(s, c)) for s, c in zip(sessions, calls)]
        await gate.wait()
        return await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for s in sessions:
            await s.close()


async def test_two_saves_expecting_the_same_amount_one_wins_one_409s(factory):
    seed = await _seed(factory)
    results = await _race(
        factory,
        lambda s: forecast_plan_service.bulk_upsert(
            s, seed["org_id"], seed["plan_id"],
            _body(seed["rent_id"], "110.00", Decimal("100.00"))),
        lambda s: forecast_plan_service.bulk_upsert(
            s, seed["org_id"], seed["plan_id"],
            _body(seed["rent_id"], "120.00", Decimal("100.00"))),
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ConflictError)]
    assert len(ok) == 1 and len(conflicts) == 1, results
    assert conflicts[0].code == "forecast_item_changed"
    winner = next(i.planned_amount for i in ok[0].items if i.category_id == seed["rent_id"])
    async with factory() as db:
        row = await db.get(ForecastPlanItem, seed["item_id"])
        assert row.planned_amount == winner  # the winner's amount, not the loser's


async def test_two_null_expected_saves_one_creates_one_409s(factory):
    """Both saves see the Fun item as absent; the loser's re-read under the
    lock (or the unique key) must be a 409, not a 500."""
    seed = await _seed(factory)
    results = await _race(
        factory,
        lambda s: forecast_plan_service.bulk_upsert(
            s, seed["org_id"], seed["plan_id"], _body(seed["fun_id"], "40.00", None)),
        lambda s: forecast_plan_service.bulk_upsert(
            s, seed["org_id"], seed["plan_id"], _body(seed["fun_id"], "40.00", None)),
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ConflictError)]
    assert len(ok) == 1 and len(conflicts) == 1, results
    assert conflicts[0].code == "forecast_item_changed"
    async with factory() as db:
        rows = (await db.scalars(select(ForecastPlanItem).where(
            ForecastPlanItem.plan_id == seed["plan_id"],
            ForecastPlanItem.category_id == seed["fun_id"]))).all()
        assert len(rows) == 1 and rows[0].planned_amount == Decimal("40.00")


@pytest.mark.parametrize("other", ["single", "bulk"])
async def test_adding_an_item_another_save_just_added_is_never_a_500(factory, other):
    """TBD-892: the single add takes no plan lock, so it can meet the unique key."""
    seed = await _seed(factory)

    def single(amount):
        return lambda s: forecast_plan_service.upsert_item(
            s, seed["org_id"], seed["plan_id"], ForecastPlanItemCreate(
                category_id=seed["fun_id"], type="expense", planned_amount=Decimal(amount)))

    second = single("50.00") if other == "single" else (
        lambda s: forecast_plan_service.bulk_upsert(
            s, seed["org_id"], seed["plan_id"], _body(seed["fun_id"], "50.00", None)))
    results = await _race(factory, single("40.00"), second)
    ok = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ConflictError)]
    assert len(ok) == 1 and len(conflicts) == 1, results
    assert conflicts[0].code == "forecast_item_changed"
    async with factory() as db:
        rows = (await db.scalars(select(ForecastPlanItem.planned_amount).where(
            ForecastPlanItem.plan_id == seed["plan_id"],
            ForecastPlanItem.category_id == seed["fun_id"]))).all()
        assert len(rows) == 1 and rows[0] in (Decimal("40.00"), Decimal("50.00"))
