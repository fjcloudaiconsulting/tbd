"""A started plan in the forecast and in Budgets (TBD-899, TBD-900): for the
same period both show the plan with the same amount, or neither shows it."""
from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category
from app.models.forecast_plan import ForecastItemType, ForecastPlan
from app.models.scenario import Scenario
from app.models.settings import OrgSetting
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization
from app.schemas.budget import BudgetCreate
from app.services import billing_service, budget_service, forecast_plan_service
from app.services.exceptions import ConflictError
from app.services.settings_service import FORECAST_INPUT_GRANULARITY_KEY
from tests.routers.test_plan_lifecycle import (  # noqa: F401  (fixtures)
    FLIGHTS_PERIOD,
    PERIOD_START,
    TODAY,
    _client,
    _draft,
    _enable_plans,
    _goals,
    _periods,
    factory,
    w,
)

D = Decimal


async def _start(factory, w, **fields) -> int:
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, **fields)
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert res.status_code == 200, res.text
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=4)
        return (await db.get(Scenario, pid)).category_id


async def _forecast(factory, org: int, start: datetime.date, fill=forecast_plan_service.populate_from_sources) -> dict:
    """Master expense category -> planned, after ``fill``."""
    async with factory() as db:
        plan = await fill(db, org, start)
        parents = dict((await db.execute(select(Category.id, Category.parent_id))).all())
        out: dict[int, Decimal] = {}
        for i in plan.items:
            if i.type == ForecastItemType.EXPENSE.value:
                m = parents[i.category_id] or i.category_id
                out[m] = out.get(m, D(0)) + i.planned_amount
        return out


async def _budgets(factory, org: int, start: datetime.date) -> dict:
    async with factory() as db:
        return {b.category_id: b.amount for b in await budget_service.list_budgets(db, org, start)}


async def _spend(factory, w, category_id: int, amount: str, day: datetime.date) -> None:
    async with factory() as db:
        db.add(Transaction(
            org_id=w["org"], account_id=w["main"], category_id=category_id, description="By hand",
            amount=D(amount), type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED,
            date=day, settled_date=day))
        await db.commit()


@pytest.mark.parametrize("granularity", ["master", "subcategory"])
@pytest.mark.parametrize(("cap", "goals", "usual", "flights"), [
    (None, [0], None, "600"),
    (None, [1], "100", "100"),
    (None, [2], None, None),  # a savings goal is a transfer
    ("300", [], "300", "300"),
    ("300", [0, 1, 2], "400", "1000"),
], ids=["lump", "monthly", "savings", "cap", "everything"])
async def test_the_forecast_and_the_budget_show_the_same_amount(
        factory, w, granularity, cap, goals, usual, flights):  # noqa: F811
    async with factory() as db:
        db.add(OrgSetting(org_id=w["org"], key=FORECAST_INPUT_GRANULARITY_KEY, value=granularity))
        await db.commit()
    master = await _start(factory, w, monthly_budget=cap, goals=[_goals(w)[i] for i in goals])
    for start in _periods(5):
        amount = flights if start == FLIGHTS_PERIOD else usual
        expected = {} if amount is None else {master: D(amount)}
        assert await _forecast(factory, w["org"], start) == expected, start
        assert await _budgets(factory, w["org"], start) == expected, start


async def test_a_forecast_made_from_a_draft_gets_the_plan_on_refresh(factory, w):  # noqa: F811
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        assert await _forecast(factory, w["org"], PERIOD_START) == {}
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    async with factory() as db:
        master = (await db.get(Scenario, pid)).category_id
    assert await _forecast(
        factory, w["org"], PERIOD_START, forecast_plan_service.refresh_from_sources) == {master: D("400")}


async def test_spending_in_the_plans_category_does_not_change_its_planned_amount(factory, w):  # noqa: F811
    """Neither what is spent this period nor an average of earlier months: the
    plan's own amount covers both, and its Budget does not follow them."""
    master = await _start(factory, w)
    await _spend(factory, w, master, "90", TODAY)
    await _spend(factory, w, master, "900", PERIOD_START - datetime.timedelta(days=10))
    for start in _periods(2):
        assert await _forecast(factory, w["org"], start) == {master: D("400")}
        assert await _budgets(factory, w["org"], start) == {master: D("400")}


async def test_a_budget_made_from_the_forecast_counts_the_plan_once(factory, w):  # noqa: F811
    master = await _start(factory, w)
    assert await _forecast(factory, w["org"], PERIOD_START) == {master: D("400")}
    async with factory() as db:
        plan = await db.scalar(select(ForecastPlan))
        await forecast_plan_service.activate_plan(db, w["org"], plan.id)
        await budget_service.create_budgets_from_forecast(db, w["org"], PERIOD_START)
    assert await _budgets(factory, w["org"], PERIOD_START) == {master: D("400")}
    async with factory() as db:  # and the same without the row Start made
        await db.execute(delete(Budget).where(Budget.period_start == PERIOD_START))
        await db.commit()
        await budget_service.create_budgets_from_forecast(db, w["org"])
    assert await _budgets(factory, w["org"], PERIOD_START) == {master: D("400")}


async def test_an_empty_plan_budget_shows_once_money_is_spent_on_it(factory, w):  # noqa: F811
    master = await _start(factory, w, monthly_budget=None, goals=[_goals(w)[0]])
    async with factory() as db:  # a 0 Budget that is no plan's stays in the list
        db.add(Budget(org_id=w["org"], category_id=w["other_cat"], amount=D(0), period_start=PERIOD_START))
        await db.commit()
    assert await _budgets(factory, w["org"], PERIOD_START) == {w["other_cat"]: D(0)}
    await _spend(factory, w, master, "50", TODAY)
    assert await _budgets(factory, w["org"], PERIOD_START) == {w["other_cat"]: D(0), master: D(0)}


async def _create(db, org: int, category_id: int, amount: str) -> Decimal:
    return (await budget_service.create_budget(db, org, BudgetCreate(category_id=category_id, amount=D(amount)))).amount


async def test_creating_over_a_hidden_plan_budget_sets_it_once(factory, w):  # noqa: F811
    """The list hides that row, so a refusal would name a budget nobody sees.
    The first create wins, also over a session that loaded the row before it."""
    master = await _start(factory, w, monthly_budget=None, goals=[_goals(w)[0]])
    async with factory() as stale:
        kept = await stale.scalar(select(Budget).where(
            Budget.category_id == master, Budget.period_start == PERIOD_START))
        assert kept.amount == 0
        async with factory() as db:
            assert await _create(db, w["org"], master, "60") == D("60")
        with pytest.raises(ConflictError):
            await _create(stale, w["org"], master, "90")
    assert await _budgets(factory, w["org"], PERIOD_START) == {master: D("60")}


async def test_a_create_that_loses_after_its_checks_changes_nothing(factory, w, monkeypatch):  # noqa: F811
    master = await _start(factory, w, monthly_budget=None, goals=[_goals(w)[0]])
    real = budget_service.is_hidden

    async def beaten(db, org_id, budget, **k):
        hidden = await real(db, org_id, budget, **k)
        monkeypatch.setattr(budget_service, "is_hidden", real)
        async with factory() as other:
            await _create(other, org_id, master, "60")
        return hidden

    monkeypatch.setattr(budget_service, "is_hidden", beaten)
    async with factory() as db:
        with pytest.raises(ConflictError):
            await _create(db, w["org"], master, "90")
    assert await _budgets(factory, w["org"], PERIOD_START) == {master: D("60")}


async def test_creating_over_a_zero_budget_the_list_shows_is_refused(factory, w):  # noqa: F811
    """An ordinary 0 budget, and a plan's once money is spent on it."""
    master = await _start(factory, w, monthly_budget=None, goals=[_goals(w)[0]])
    await _spend(factory, w, master, "50", TODAY)
    async with factory() as db:
        db.add(Budget(org_id=w["org"], category_id=w["other_cat"], amount=D(0), period_start=PERIOD_START))
        await db.commit()
    for category_id in (master, w["other_cat"]):
        async with factory() as db:
            with pytest.raises(ConflictError):
                await _create(db, w["org"], category_id, "75")
    assert await _budgets(factory, w["org"], PERIOD_START) == {master: D(0), w["other_cat"]: D(0)}


async def test_a_plan_stays_out_of_another_org_and_of_periods_before_it_started(factory, w):  # noqa: F811
    await _start(factory, w)
    before = PERIOD_START - datetime.timedelta(days=1)
    async with factory() as db:
        other = await db.scalar(select(Organization.id).where(Organization.name == "other"))
        db.add_all([
            BillingPeriod(org_id=other, start_date=PERIOD_START),
            BillingPeriod(org_id=w["org"], start_date=before.replace(day=1), end_date=before),
        ])
        await db.commit()
    assert await _forecast(factory, other, PERIOD_START) == {}
    assert await _forecast(factory, w["org"], before.replace(day=1)) == {}
