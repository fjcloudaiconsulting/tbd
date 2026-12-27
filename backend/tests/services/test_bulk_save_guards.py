"""TBD-881: the bulk-save guards.

``forecast_plan_service.bulk_upsert`` takes an optional ``expected_amount``
per row (key presence decides the semantics: absent = unconditional upsert
as before, null = the item must not exist yet, a value = the item must
currently be exactly this amount) and ``budget_service.create_budgets_bulk``
refuses the whole call when a budget already exists. Any refusal writes
nothing.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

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
from app.models.user import Organization
from app.schemas.budget import BudgetBulkCreate, BudgetCreate
from app.schemas.forecast_plan import BulkUpsertItem, BulkUpsertRequest
from app.services import budget_service, forecast_plan_service
from app.services.exceptions import ConflictError, ValidationError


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


async def _seed(factory) -> dict:
    """Org + open period + draft plan with one item (Rent, 100.00) + one
    existing budget (Groceries) + a subcategory + a foreign org's category."""
    out: dict = {}
    async with factory() as db:
        org = Organization(name="org", billing_cycle_day=1)
        other = Organization(name="other", billing_cycle_day=1)
        db.add_all([org, other])
        await db.flush()
        period = BillingPeriod(
            org_id=org.id, start_date=datetime.date(2026, 5, 1),
            end_date=datetime.date(2026, 5, 31),
        )
        db.add(period)
        rent = Category(org_id=org.id, name="Rent", type=CategoryType.EXPENSE)
        groceries = Category(org_id=org.id, name="Groceries", type=CategoryType.EXPENSE)
        fun = Category(org_id=org.id, name="Fun", type=CategoryType.EXPENSE)
        db.add_all([rent, groceries, fun])
        await db.flush()
        sub = Category(
            org_id=org.id, name="Parking", type=CategoryType.EXPENSE,
            parent_id=rent.id,
        )
        foreign = Category(org_id=other.id, name="Foreign", type=CategoryType.EXPENSE)
        db.add_all([sub, foreign])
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
            period_start=period.start_date, period_end=period.end_date,
        )
        db.add_all([item, budget, sub, foreign])
        await db.commit()
        out.update(
            org_id=org.id, period_start=period.start_date, plan_id=plan.id,
            rent_id=rent.id, groceries_id=groceries.id, fun_id=fun.id,
            sub_id=sub.id, foreign_id=foreign.id, item_id=item.id,
            budget_id=budget.id,
        )
    return out


def _bulk(*rows) -> BulkUpsertRequest:
    return BulkUpsertRequest(items=list(rows))


def _row(category_id: int, amount: str, **kw) -> BulkUpsertItem:
    return BulkUpsertItem(
        category_id=category_id, type="expense",
        planned_amount=Decimal(amount), **kw,
    )


# ── bulk_upsert expected_amount ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_changed_item_refuses_and_writes_nothing(session_factory):
    """The suggestion saw 100.00; someone set it to 150.00 in between."""
    seed = await _seed(session_factory)
    async with session_factory() as db:
        item = await db.get(ForecastPlanItem, seed["item_id"])
        item.planned_amount = Decimal("150.00")
        await db.commit()

        with pytest.raises(ConflictError) as exc:
            await forecast_plan_service.bulk_upsert(
                db, seed["org_id"], seed["plan_id"],
                _bulk(_row(seed["rent_id"], "110.00", expected_amount=Decimal("100.00")),
                      _row(seed["fun_id"], "40.00", expected_amount=None)),
            )
        await db.rollback()
    assert exc.value.code == "forecast_item_changed"
    async with session_factory() as db:
        item = await db.get(ForecastPlanItem, seed["item_id"])
        assert item.planned_amount == Decimal("150.00")  # not overwritten
        assert (await db.scalars(select(ForecastPlanItem).where(
            ForecastPlanItem.plan_id == seed["plan_id"]))).all() == [item]


@pytest.mark.asyncio
async def test_null_expected_on_an_existing_item_refuses(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ConflictError) as exc:
            await forecast_plan_service.bulk_upsert(
                db, seed["org_id"], seed["plan_id"],
                _bulk(_row(seed["rent_id"], "110.00", expected_amount=None)),
            )
    assert exc.value.code == "forecast_item_changed"


@pytest.mark.asyncio
async def test_null_expected_on_a_new_item_creates_it(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        resp = await forecast_plan_service.bulk_upsert(
            db, seed["org_id"], seed["plan_id"],
            _bulk(_row(seed["fun_id"], "40.00", expected_amount=None)),
        )
    assert {i.category_id for i in resp.items} == {seed["rent_id"], seed["fun_id"]}


@pytest.mark.asyncio
async def test_a_matching_expected_amount_upserts(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        resp = await forecast_plan_service.bulk_upsert(
            db, seed["org_id"], seed["plan_id"],
            _bulk(_row(seed["rent_id"], "120.00", expected_amount=Decimal("100.00"))),
        )
    assert next(i for i in resp.items if i.category_id == seed["rent_id"]).planned_amount == Decimal("120.00")


@pytest.mark.asyncio
async def test_no_expected_amount_behaves_as_before(session_factory):
    """The key absent is today's unconditional upsert: existing callers."""
    seed = await _seed(session_factory)
    async with session_factory() as db:
        resp = await forecast_plan_service.bulk_upsert(
            db, seed["org_id"], seed["plan_id"],
            _bulk(_row(seed["rent_id"], "120.00")),
        )
    assert next(i for i in resp.items if i.category_id == seed["rent_id"]).planned_amount == Decimal("120.00")


# ── create_budgets_bulk ───────────────────────────────────────────────────


def _body(*items, period_start=None) -> BudgetBulkCreate:
    return BudgetBulkCreate(period_start=period_start, items=list(items))


@pytest.mark.asyncio
async def test_bulk_budgets_happy_path(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        resp = await budget_service.create_budgets_bulk(
            db, seed["org_id"],
            _body(
                BudgetCreate(category_id=seed["rent_id"], amount=Decimal("900.00")),
                BudgetCreate(category_id=seed["fun_id"], amount=Decimal("80.00")),
            ),
            today=datetime.date(2026, 5, 10),
        )
    assert [r.amount for r in resp] == [Decimal("900.00"), Decimal("80.00")]
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 3  # + the seeded one


@pytest.mark.asyncio
async def test_one_existing_budget_refuses_the_whole_list(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ConflictError) as exc:
            await budget_service.create_budgets_bulk(
                db, seed["org_id"],
                _body(
                    BudgetCreate(category_id=seed["rent_id"], amount=Decimal("900.00")),
                    BudgetCreate(category_id=seed["groceries_id"], amount=Decimal("300.00")),
                ),
                today=datetime.date(2026, 5, 10),
            )
    assert exc.value.code == "budget_exists"
    assert str(seed["groceries_id"]) in exc.value.detail
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 1  # only the seeded one


@pytest.mark.asyncio
async def test_another_orgs_category_is_refused(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ValidationError):
            await budget_service.create_budgets_bulk(
                db, seed["org_id"],
                _body(BudgetCreate(category_id=seed["foreign_id"], amount=Decimal("10.00"))),
                today=datetime.date(2026, 5, 10),
            )
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 1


@pytest.mark.asyncio
async def test_a_subcategory_is_refused(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ValidationError) as exc:
            await budget_service.create_budgets_bulk(
                db, seed["org_id"],
                _body(BudgetCreate(category_id=seed["sub_id"], amount=Decimal("10.00"))),
                today=datetime.date(2026, 5, 10),
            )
    assert "master categories" in str(exc.value)


@pytest.mark.asyncio
async def test_a_duplicate_category_in_the_request_is_refused(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ValidationError):
            await budget_service.create_budgets_bulk(
                db, seed["org_id"],
                _body(
                    BudgetCreate(category_id=seed["rent_id"], amount=Decimal("900.00")),
                    BudgetCreate(category_id=seed["rent_id"], amount=Decimal("950.00")),
                ),
                today=datetime.date(2026, 5, 10),
            )
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 1


@pytest.mark.asyncio
async def test_an_integrity_error_with_a_competing_budget_names_it(session_factory, monkeypatch):
    """The concurrent create landed between the check and the commit: the
    post-rollback re-read finds it and the refusal is the same 409."""
    from sqlalchemy.exc import IntegrityError

    seed = await _seed(session_factory)

    async def competing_insert():
        async with session_factory() as other:
            other.add(Budget(
                org_id=seed["org_id"], category_id=seed["fun_id"],
                amount=Decimal("80.00"), period_start=seed["period_start"],
            ))
            await other.commit()
        raise IntegrityError("INSERT INTO budgets ...", {}, Exception("Duplicate entry"))

    async with session_factory() as db:
        monkeypatch.setattr(db, "commit", competing_insert)
        with pytest.raises(ConflictError) as exc:
            await budget_service.create_budgets_bulk(
                db, seed["org_id"],
                _body(BudgetCreate(category_id=seed["fun_id"], amount=Decimal("80.00"))),
                today=datetime.date(2026, 5, 10),
            )
    assert exc.value.code == "budget_exists"
    assert str(seed["fun_id"]) in exc.value.detail


@pytest.mark.asyncio
async def test_an_integrity_error_without_a_competing_budget_is_invalid(session_factory, monkeypatch):
    """Nothing now exists (say the category went away): same refusal the
    up-front category check gives."""
    from sqlalchemy.exc import IntegrityError

    seed = await _seed(session_factory)

    async def boom():
        raise IntegrityError("INSERT INTO budgets ...", {}, Exception("Duplicate entry"))

    async with session_factory() as db:
        monkeypatch.setattr(db, "commit", boom)
        with pytest.raises(ValidationError) as exc:
            await budget_service.create_budgets_bulk(
                db, seed["org_id"],
                _body(BudgetCreate(category_id=seed["fun_id"], amount=Decimal("80.00"))),
                today=datetime.date(2026, 5, 10),
            )
    assert "Invalid category" in str(exc.value)
    async with session_factory() as db:
        assert len((await db.scalars(select(Budget))).all()) == 1
