"""TBD-880: the calculated figures a budget or forecast suggestion starts from.

The agent fences (``test_read_tools``: F-R7 no writes, F-R10 wrapped names) run
both tools for the open period. This file holds the figures, the next period
(with and without a row), the rows that already exist and the refusals.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from dateutil.relativedelta import relativedelta
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.main import validation_handler
from app.models import Base
from app.models.account import Account, AccountType
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.forecast_plan import ForecastItemType, ForecastPlan, ForecastPlanItem, ItemSource, PlanStatus
from app.models.recurring import Frequency, RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization, Role, User
from app.routers import budgets as budgets_router, forecast_plans as forecast_plans_router
from app.services import budget_draft_service, forecast_plan_service, suggestion_base_service as svc
from app.services.billing_service import ensure_future_periods
from app.services.exceptions import ValidationError
from app.services.settings_service import FORECAST_INPUT_GRANULARITY_KEY
from tests.test_planning_tool_toggles import _make_app, _write_org_row
from tests.services.test_budget_draft import (  # noqa: F401  (fixture)
    CURRENT_MONTH_START, NEXT_PERIOD_START, _seed, session_factory,
)

D = Decimal


async def _add(factory, *rows):
    async with factory() as db:
        db.add_all(rows)
        await db.commit()
        return [r.id for r in rows]


async def _category(factory, name, parent_id=None, type=CategoryType.EXPENSE, org_id=1) -> int:
    return (await _add(factory, Category(
        org_id=org_id, name=name, slug=name.lower(), type=type, parent_id=parent_id)))[0]


def _monthly(seed, category_id, amount, type="expense", due=NEXT_PERIOD_START):
    return RecurringTransaction(
        org_id=1, account_id=seed["account_id"], category_id=category_id, description="r",
        amount=D(amount), type=type, frequency=Frequency.MONTHLY,
        next_due_date=due + datetime.timedelta(days=4), auto_settle=False, is_active=True)


async def _counts(factory) -> dict[str, int]:
    async with factory() as db:
        return {t.name: await db.scalar(select(func.count()).select_from(t))
                for t in Base.metadata.sorted_tables}


async def _budgets(factory, start=NEXT_PERIOD_START, org_id=1):
    async with factory() as db:
        return await svc.budget_base(db, org_id, period_start=start)


async def _forecast(factory, start=NEXT_PERIOD_START, org_id=1):
    async with factory() as db:
        return await svc.forecast_base(db, org_id, period_start=start)


async def _plan(factory, status, *items) -> int:
    """The next period's plan; ``items`` are (category_id, type, amount, source)."""
    async with factory() as db:
        await ensure_future_periods(db, 1)
        period_id = await db.scalar(
            select(BillingPeriod.id).where(BillingPeriod.start_date == NEXT_PERIOD_START))
    plan_id = (await _add(factory, ForecastPlan(org_id=1, billing_period_id=period_id, status=status)))[0]
    await _add(factory, *(
        ForecastPlanItem(plan_id=plan_id, org_id=1, category_id=c, type=t, planned_amount=D(a), source=s)
        for c, t, a, s in items))
    return plan_id


async def test_the_next_period_needs_no_row_and_nothing_is_written(session_factory):
    """Wrong implementation: ``ensure_future_periods`` (as ``draft-next`` does)
    or ``get_or_create_plan``, which add periods or an empty plan on a read."""
    seed = await _seed(session_factory)
    async with session_factory() as db:
        (await db.get(Organization, 1)).primary_currency = "USD"
        await db.commit()
    await _add(session_factory, Account(
        org_id=1, account_type_id=seed["account_type_id"], name="eur", balance=D("0"), currency="EUR"))
    before = await _counts(session_factory)
    budgets, forecast = await _budgets(session_factory), await _forecast(session_factory)
    assert await _counts(session_factory) == before
    assert before["billing_periods"] == 1

    groceries = seed["cats"]["groceries"]
    assert budgets.period_start == NEXT_PERIOD_START
    assert budgets.currency_scope == forecast.currency_scope
    assert (budgets.currency_scope.currency, budgets.currency_scope.excluded_currencies) == ("USD", ["EUR"])
    assert [(r.category_id, r.average_amount, r.months_averaged, r.calculated_amount)
            for r in budgets.suggestions] == [(groceries, D("300.00"), 3, D("300.00"))]
    assert (forecast.period_start, forecast.plan_id, forecast.plan_status) == (NEXT_PERIOD_START, None, None)
    assert [(r.category_id, r.type, r.calculated_amount, r.source) for r in forecast.suggestions] == [
        (groceries, "expense", D("300.00"), "history")]


async def test_the_figures_are_the_same_once_the_next_period_has_a_row(session_factory):
    await _seed(session_factory)
    unsaved = await _budgets(session_factory), await _forecast(session_factory)
    async with session_factory() as db:
        await ensure_future_periods(db, 1)
    assert (await _budgets(session_factory), await _forecast(session_factory)) == unsaved


@pytest.mark.parametrize("granularity", ["master", "subcategory"])
async def test_a_new_recurring_bill_raises_the_budget_and_rolls_up_to_its_master(session_factory, granularity):
    """Wrong implementation: the average alone, which has not seen the bill yet;
    or a row for the subcategory, which cannot have a budget."""
    seed = await _seed(session_factory)
    groceries = seed["cats"]["groceries"]
    box = await _category(session_factory, "Box", parent_id=groceries)
    await _add(session_factory, _monthly(seed, box, "50.00"))
    await _write_org_row(session_factory, 1, FORECAST_INPUT_GRANULARITY_KEY, granularity)
    [row] = (await _budgets(session_factory)).suggestions
    assert row.includes_recurring
    assert (row.category_id, row.average_amount, row.planned_amount, row.calculated_amount) == (
        groceries, D("300.00"), D("350.00"), D("350.00"))


@pytest.mark.parametrize("granularity", ["master", "subcategory"])
async def test_what_the_period_already_has_is_reported_as_committed(session_factory, granularity):
    """Settled and pending count, on the master and on its subcategory; another
    period's row, an income row and a skipped occurrence do not."""
    seed = await _seed(session_factory)
    groceries = seed["cats"]["groceries"]
    box = await _category(session_factory, "Box", parent_id=groceries)
    await _write_org_row(session_factory, 1, FORECAST_INPUT_GRANULARITY_KEY, granularity)

    def tx(category_id, amount, status, on=NEXT_PERIOD_START, type=TransactionType.EXPENSE, **kw):
        return Transaction(
            org_id=1, account_id=seed["account_id"], category_id=category_id, description="x", amount=D(amount),
            type=type, status=status, date=on, settled_date=on, **kw)

    settled, pending = TransactionStatus.SETTLED, TransactionStatus.PENDING
    await _add(
        session_factory,
        tx(groceries, "10.00", settled), tx(groceries, "20.00", pending), tx(box, "5.00", settled),
        tx(groceries, "400.00", settled, on=CURRENT_MONTH_START),
        tx(groceries, "800.00", settled, type=TransactionType.INCOME),
        tx(groceries, "900.00", pending, reconciliation_state="skipped"))
    [row] = (await _budgets(session_factory)).suggestions
    assert row.committed_amount == D("35.00")
    rows = {(r.category_id, r.type): r.committed_amount for r in (await _forecast(session_factory)).suggestions}
    income = {(groceries, "income"): D("800.00")}
    assert rows == income | (
        {(groceries, "expense"): D("35.00")} if granularity == "master"
        else {(groceries, "expense"): D("30.00"), (box, "expense"): D("5.00")})


@pytest.mark.parametrize("granularity", ["master", "subcategory"])
@pytest.mark.parametrize("item_on_sub", [False, True])
async def test_an_items_committed_amount_is_what_the_plan_counts_as_its_actual(
    session_factory, granularity, item_on_sub,
):
    """Wrong implementation: grouping by the current mode alone. A plan keeps
    its items across a mode switch, and the plan page rolls a subcategory's
    spend up only when that subcategory has no item of its own."""
    seed = await _seed(session_factory)
    groceries = seed["cats"]["groceries"]
    box = await _category(session_factory, "Box", parent_id=groceries)
    await _write_org_row(session_factory, 1, FORECAST_INPUT_GRANULARITY_KEY, granularity)
    item = box if item_on_sub else groceries
    await _plan(session_factory, PlanStatus.DRAFT, (item, ForecastItemType.EXPENSE, "310.00", ItemSource.HISTORY))
    await _add(session_factory, Transaction(
        org_id=1, account_id=seed["account_id"], category_id=box, description="x", amount=D("950.00"),
        type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED, date=NEXT_PERIOD_START,
        settled_date=NEXT_PERIOD_START))
    out = await _forecast(session_factory)
    async with session_factory() as db:
        plan = await forecast_plan_service.get_or_create_plan(db, 1, NEXT_PERIOD_START)
    assert [(r.category_id, r.committed_amount) for r in out.existing] == [(item, D("950.00"))]
    assert [i.actual_amount for i in plan.items] == [D("950.00")]


@pytest.mark.parametrize("has_next", [False, True])
async def test_a_period_left_open_too_long_counts_what_was_spent_until_today(session_factory, has_next):
    """Wrong implementation: ``plan_populate``'s one month, which plans one
    month but misses money the budget page already counts as spent."""
    seed = await _seed(session_factory, months_back=())
    start = CURRENT_MONTH_START - relativedelta(months=2)
    async with session_factory() as db:
        (await db.scalar(select(BillingPeriod))).start_date = start
        await db.commit()
        if has_next:
            await ensure_future_periods(db, 1)
    today = datetime.date.today()
    groceries = seed["cats"]["groceries"]
    await _add(session_factory, _monthly(seed, groceries, "310.00", due=start), Transaction(
        org_id=1, account_id=seed["account_id"], category_id=groceries, description="x", amount=D("950.00"),
        type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED, date=today, settled_date=today))
    [row] = (await _budgets(session_factory, start)).suggestions
    assert (row.planned_amount, row.committed_amount, row.calculated_amount) == (
        D("310.00"), D("950.00"), D("950.00"))
    [item] = (await _forecast(session_factory, start)).suggestions
    assert (item.calculated_amount, item.committed_amount) == (D("310.00"), D("950.00"))


@pytest.mark.parametrize(("old_day", "new_day"), [(1, 15), (15, 1)])
async def test_cycle_change_counts_each_payment_in_exactly_one_period(session_factory, old_day, new_day):
    """The open period may be shorter or longer than a month. Check both
    planned and committed amounts before and after the next row exists."""
    seed = await _seed(session_factory, months_back=())
    groceries = seed["cats"]["groceries"]
    current = CURRENT_MONTH_START.replace(day=old_day)
    next_start = NEXT_PERIOD_START.replace(day=new_day)
    async with session_factory() as db:
        (await db.scalar(select(BillingPeriod))).start_date = current
        (await db.get(Organization, 1)).billing_cycle_day = new_day
        await db.commit()
    await _add(session_factory, *(Transaction(
        org_id=1, account_id=seed["account_id"], category_id=groceries, description="x", amount=D(amount),
        type=TransactionType.EXPENSE, status=TransactionStatus.PENDING, date=on, settled_date=on)
        for amount, on in (("950.00", next_start - datetime.timedelta(days=1)), ("400.00", next_start))))

    async def read():
        return [await base(session_factory, start)
                for base in (_budgets, _forecast) for start in (current, next_start)]

    before = await _counts(session_factory)
    unsaved = await read()
    assert await _counts(session_factory) == before
    assert [[r.committed_amount for r in base.suggestions] for base in unsaved] == [
        [D("950.00")], [D("400.00")], [D("950.00")], [D("400.00")]]
    assert [base.suggestions[0].calculated_amount for base in unsaved] == [D("950.00"), D("400.00")] * 2
    async with session_factory() as db:
        await ensure_future_periods(db, 1)
    assert await read() == unsaved

    # A preview must agree with the rows the two write paths actually save.
    for apply in (forecast_plan_service.populate_from_sources, forecast_plan_service.refresh_from_sources):
        async with session_factory() as db:
            plan = await apply(db, 1, period_start=current)
        assert [item.planned_amount for item in plan.items] == [D("950.00")]


async def test_the_budget_figure_is_never_below_the_existing_draft(session_factory):
    """One month of history: populate wants two, the draft button wants one."""
    await _seed(session_factory, months_back=(1,))
    async with session_factory() as db:
        await ensure_future_periods(db, 1)
        draft = await budget_draft_service.suggest_next_period_budget(db, 1, period_start=NEXT_PERIOD_START)
    [row] = (await _budgets(session_factory)).suggestions
    assert (row.planned_amount, row.includes_recurring) == (0, False)
    assert row.calculated_amount == draft.suggestions[0].suggested_amount == D("300.00")


@pytest.mark.parametrize("on_sub", [False, True])
async def test_a_budgeted_category_is_existing_and_never_suggested(session_factory, on_sub):
    """``on_sub``: a legacy budget on a subcategory still covers its master."""
    seed = await _seed(session_factory)
    category = seed["cats"]["groceries"]
    if on_sub:
        category = await _category(session_factory, "Box", parent_id=category)
    [budget_id] = await _add(session_factory, Budget(
        org_id=1, category_id=category, amount=D("120.00"), period_start=NEXT_PERIOD_START))
    out = await _budgets(session_factory)
    assert out.suggestions == []
    assert [(r.budget_id, r.category_id, r.amount) for r in out.existing] == [
        (budget_id, category, D("120.00"))]
    # The open period has no budget, so the same category is suggested there.
    assert len((await _budgets(session_factory, CURRENT_MONTH_START)).suggestions) == 1


async def test_plan_items_are_existing_and_the_rest_is_suggested(session_factory):
    seed = await _seed(session_factory)
    salary = await _category(session_factory, "Salary", type=CategoryType.INCOME)
    await _add(session_factory, _monthly(seed, salary, "3000.00", "income"))
    plan_id = await _plan(session_factory, PlanStatus.DRAFT, (
        seed["cats"]["groceries"], ForecastItemType.EXPENSE, "77.00", ItemSource.MANUAL))
    before = await _counts(session_factory)
    out = await _forecast(session_factory)
    assert await _counts(session_factory) == before
    assert (out.plan_id, out.plan_status) == (plan_id, "draft")
    assert [(r.category_id, r.planned_amount, r.source) for r in out.existing] == [
        (seed["cats"]["groceries"], D("77.00"), "manual")]
    assert [(r.category_id, r.type, r.calculated_amount, r.source) for r in out.suggestions] == [
        (salary, "income", D("3000.00"), "recurring")]


async def test_an_active_plan_gets_no_suggestions(session_factory):
    seed = await _seed(session_factory)
    salary = await _category(session_factory, "Salary", type=CategoryType.INCOME)
    await _plan(session_factory, PlanStatus.ACTIVE, (
        salary, ForecastItemType.INCOME, "10.00", ItemSource.MANUAL))
    out = await _forecast(session_factory)
    assert out.plan_status == "active"
    assert (len(out.existing), out.suggestions) == (1, [])
    # The plan's status says nothing about budgets.
    assert [r.category_id for r in (await _budgets(session_factory)).suggestions] == [
        seed["cats"]["groceries"]]


@pytest.mark.parametrize("read", [_budgets, _forecast])
@pytest.mark.parametrize("has_rows", [False, True])
async def test_only_the_open_period_and_the_next_one(session_factory, read, has_rows):
    await _seed(session_factory)
    past = CURRENT_MONTH_START - relativedelta(months=1)
    await _add(session_factory, BillingPeriod(
        org_id=1, start_date=past, end_date=CURRENT_MONTH_START - datetime.timedelta(days=1)))
    if has_rows:
        async with session_factory() as db:
            await ensure_future_periods(db, 1)
    assert (await read(session_factory, None)).period_start == CURRENT_MONTH_START
    for start in (past, NEXT_PERIOD_START + relativedelta(months=1), NEXT_PERIOD_START + datetime.timedelta(days=1)):
        with pytest.raises(ValidationError):
            await read(session_factory, start)


async def test_another_organizations_rows_never_appear(session_factory):
    """Org 2 has its own category, budget, plan item and next period."""
    await _seed(session_factory)
    async with session_factory() as db:
        db.add(Organization(id=2, name="other", billing_cycle_day=1))
        await db.commit()
        at = AccountType(org_id=2, name="Checking", slug="checking")
        db.add(at)
        await db.flush()
        account = Account(org_id=2, account_type_id=at.id, name="c", balance=D("0"), currency="EUR")
        db.add_all([account, BillingPeriod(org_id=2, start_date=CURRENT_MONTH_START)])
        await db.commit()
        account_id = account.id
    before = await _budgets(session_factory), await _forecast(session_factory)
    rent, gym = [await _category(session_factory, n, org_id=2) for n in ("Rent", "Gym")]
    async with session_factory() as db:
        await ensure_future_periods(db, 2)
        period_id = await db.scalar(select(BillingPeriod.id).where(
            BillingPeriod.org_id == 2, BillingPeriod.start_date == NEXT_PERIOD_START))
    await _add(
        session_factory,
        Budget(org_id=2, category_id=gym, amount=D("5.00"), period_start=NEXT_PERIOD_START),
        RecurringTransaction(
            org_id=2, account_id=account_id, category_id=rent, description="r", amount=D("900.00"),
            type="expense", frequency=Frequency.MONTHLY, next_due_date=NEXT_PERIOD_START, is_active=True))
    [plan_id] = await _add(session_factory, ForecastPlan(
        org_id=2, billing_period_id=period_id, status=PlanStatus.DRAFT))
    await _add(session_factory, ForecastPlanItem(
        plan_id=plan_id, org_id=2, category_id=gym, type=ForecastItemType.EXPENSE,
        planned_amount=D("5.00"), source=ItemSource.MANUAL))
    assert (await _budgets(session_factory), await _forecast(session_factory)) == before
    # Even a broken row of theirs, on this organization's plan and category.
    ours = await _plan(session_factory, PlanStatus.DRAFT)
    await _add(session_factory, ForecastPlanItem(
        plan_id=ours, org_id=2, category_id=(await _category(session_factory, "Pets")),
        type=ForecastItemType.EXPENSE, planned_amount=D("876.54"), source=ItemSource.MANUAL))
    assert (await _forecast(session_factory)).existing == []
    # Control: org 2 sees its own rows, so the check above is not an empty fixture.
    theirs, plan = await _budgets(session_factory, org_id=2), await _forecast(session_factory, org_id=2)
    assert [r.category_id for r in theirs.suggestions] == [rent]
    assert [r.category_id for r in theirs.existing] == [gym]
    assert ([r.category_id for r in plan.suggestions], [r.category_id for r in plan.existing]) == ([rent], [gym])


@pytest.mark.parametrize("path, key", [
    ("/api/v1/budgets/suggestion-base", "orgpref.budgets"),
    ("/api/v1/forecast-plans/suggestion-base", "orgpref.forecast"),
])
async def test_the_routes_answer_refuse_and_follow_their_product_switch(session_factory, path, key):
    """The switch closes its own route only: the other one still answers."""
    await _seed(session_factory)
    [user_id] = await _add(session_factory, User(
        org_id=1, username="m", email="m@example.com", password_hash="x", role=Role.MEMBER,
        is_active=True, email_verified=True))
    app = _make_app(session_factory, (budgets_router.router, forecast_plans_router.router), user_id)
    app.add_exception_handler(ValidationError, validation_handler)
    other = {"/api/v1/budgets/suggestion-base", "/api/v1/forecast-plans/suggestion-base"} - {path}
    with TestClient(app) as client:
        ok = client.get(path, params={"period_start": NEXT_PERIOD_START.isoformat()})
        assert ok.status_code == 200, ok.text
        assert [r["calculated_amount"] for r in ok.json()["suggestions"]] == ["300.00"]
        assert client.get(path, params={"period_start": "2001-01-01"}).status_code == 400
        await _write_org_row(session_factory, 1, key, "off")
        assert client.get(path).status_code == 404
        assert client.get(other.pop()).status_code == 200
