"""The calculated figures a budget or forecast suggestion starts from (TBD-880).

READ-ONLY, with no AI: category names and totals for the open period or the
next one. ``draft-next`` and ``populate`` compute the same figures but add
billing periods or plan rows; nothing here does.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category
from app.models.forecast_plan import ForecastItemType, ForecastPlan, ForecastPlanItem, ItemSource, PlanStatus
from app.models.transaction import Transaction, TransactionStatus
from app.schemas.suggestion_base import (
    BudgetSuggestionBase,
    BudgetSuggestionRow,
    ExistingBudgetRow,
    ExistingForecastRow,
    ForecastSuggestionBase,
    ForecastSuggestionRow,
)
from app.services.billing_service import (
    planning_period_end,
    resolve_suggestion_period,
)
from app.services.budget_draft_service import _gather_draft_facts
from app.services.forecast_plan_service import GroupSources, compute_group_sources, plan_populate
from app.services.transaction_filters import (
    effective_period_date_expr,
    org_currency_filter,
    reportable_transaction_filter,
)

ZERO = Decimal("0.00")


async def _categories(db: AsyncSession, org_id: int) -> dict[int, tuple[str, int | None]]:
    rows = await db.execute(
        select(Category.id, Category.name, Category.parent_id).where(Category.org_id == org_id)
    )
    return {cid: (name, parent_id) for cid, name, parent_id in rows.all()}


async def _committed(
    db: AsyncSession, org_id: int, period: BillingPeriod, scope: dict, *,
    planning_end: datetime.date, today: datetime.date,
) -> dict[tuple[int, str], Decimal]:
    """What each (category, type) already has in the period, settled or pending."""
    # Only spending in a lapsed open period extends through today.
    end = period.end_date or max(today, planning_end)
    on = effective_period_date_expr()
    rows = await db.execute(
        select(Transaction.category_id, Transaction.type, func.sum(Transaction.amount))
        .where(
            Transaction.org_id == org_id,
            Transaction.status.in_([TransactionStatus.SETTLED, TransactionStatus.PENDING]),
            on >= period.start_date, on <= end,
            reportable_transaction_filter(),
            org_currency_filter(org_id, scope),
        )
        .group_by(Transaction.category_id, Transaction.type)
    )
    return {(cid, getattr(t, "value", t)): Decimal(str(total)) for cid, t, total in rows.all()}


async def budget_base(
    db: AsyncSession, org_id: int, *, period_start: datetime.date | None = None,
) -> BudgetSuggestionBase:
    """Per master expense category: its average, what is planned for the period,
    what it already has there and the highest of the three. A category budgeted
    there, on itself or on a legacy subcategory row, is under ``existing`` and
    never suggested."""
    today = datetime.date.today()
    period = await resolve_suggestion_period(db, org_id, period_start, today=today)
    categories = await _categories(db, org_id)

    def master(category_id: int) -> int:
        return categories[category_id][1] or category_id

    # No items: the plan's own amounts must not hide a category from Budgets.
    end = await planning_period_end(db, org_id, period)
    rows, scope = await plan_populate(db, org_id, period, [], today=today, planning_end=end)
    planned: dict[int, Decimal] = {}
    recurring: set[int] = set()
    for category_id, item_type, amount, source in rows:
        if item_type == ForecastItemType.EXPENSE:
            planned[master(category_id)] = planned.get(master(category_id), ZERO) + amount
            if source == ItemSource.RECURRING:
                recurring.add(master(category_id))
    committed: dict[int, Decimal] = {}
    by_category = await _committed(db, org_id, period, scope, planning_end=end, today=today)
    for (category_id, item_type), amount in by_category.items():
        if item_type == ForecastItemType.EXPENSE.value:
            committed[master(category_id)] = committed.get(master(category_id), ZERO) + amount
    facts, _ = await _gather_draft_facts(db, org_id, period.start_date, scope)
    fact_of = {f.category_id: f for f in facts}

    def figures(category_id: int) -> dict:
        fact = fact_of.get(category_id)
        return {
            "category_id": category_id,
            "category_name": categories[category_id][0],
            "average_amount": fact.last_3mo_avg if fact else ZERO,
            "months_averaged": fact.months_averaged if fact else 0,
            "planned_amount": planned.get(category_id, ZERO),
            "includes_recurring": category_id in recurring,
            "committed_amount": committed.get(category_id, ZERO),
        }

    budgets = (await db.execute(
        select(Budget.id, Budget.category_id, Budget.amount)
        .where(Budget.org_id == org_id, Budget.period_start == period.start_date)
        .order_by(Budget.id)
    )).all()
    budgeted = {master(category_id) for _, category_id, _ in budgets}

    suggestions = []
    for category_id in fact_of:
        row = figures(category_id)
        calculated = max(row["average_amount"], row["planned_amount"], row["committed_amount"])
        if category_id not in budgeted and calculated > 0:
            suggestions.append(BudgetSuggestionRow(**row, calculated_amount=calculated))
    return BudgetSuggestionBase(
        period_start=period.start_date,
        currency_scope=scope,
        suggestions=suggestions,
        # shortcut: figures are per master, so a legacy subcategory budget shows
        # zeros. Work out its own if production turns out to have such rows.
        existing=[
            ExistingBudgetRow(**figures(category_id), budget_id=budget_id, amount=amount)
            for budget_id, category_id, amount in budgets
        ],
    )


async def forecast_base(
    db: AsyncSession, org_id: int, *, period_start: datetime.date | None = None,
) -> ForecastSuggestionBase:
    """The items ``populate`` would add to the period's plan, and the items the
    plan already has. An active plan is read-only, so it gets no suggestions."""
    today = datetime.date.today()
    period = await resolve_suggestion_period(db, org_id, period_start, today=today)
    # An unsaved period has no id, so it has no plan either.
    plan = None if period.id is None else await db.scalar(select(ForecastPlan).where(
        ForecastPlan.org_id == org_id, ForecastPlan.billing_period_id == period.id))
    items = [] if plan is None else list((await db.scalars(
        select(ForecastPlanItem).where(ForecastPlanItem.plan_id == plan.id, ForecastPlanItem.org_id == org_id)
        .order_by(ForecastPlanItem.id)
    )).all())
    end = await planning_period_end(db, org_id, period)
    rows, scope = await plan_populate(db, org_id, period, items, today=today, planning_end=end)
    if plan is not None and plan.status == PlanStatus.ACTIVE:
        rows = []
    categories = await _categories(db, org_id)
    # One row takes each amount, as in ``_compute_actuals_batch``: the category's
    # own row if there is one of that type, else its master's. The granularity
    # mode cannot decide it, as a plan keeps its items across a mode switch.
    keys = {(i.category_id, i.type.value) for i in items} | {(c, t.value) for c, t, _, _ in rows}
    committed: dict[tuple[int, str], Decimal] = {}
    by_category = await _committed(db, org_id, period, scope, planning_end=end, today=today)
    for key, amount in by_category.items():
        if key not in keys:
            key = (categories[key[0]][1] or key[0], key[1])
        committed[key] = committed.get(key, ZERO) + amount

    sources: dict[tuple[int, str], GroupSources] = {}
    for item_type in {i.type.value for i in items}:
        for key, group in (await compute_group_sources(
            db, org_id, period.start_date, end, currency_scope=scope, today=today,
            group_key=lambda c, t=item_type: c if (c, t) in keys else categories[c][1] or c,
        )).items():
            if key[1] == item_type:
                sources[key] = group

    def recurring_minimum(item: ForecastPlanItem) -> Decimal:
        now = sources.get((item.category_id, item.type.value))
        return now.recurring + max(now.history, now.own_rows) if now and now.recurring > 0 else ZERO

    def named(category_id: int, item_type: ForecastItemType) -> dict:
        name, parent_id = categories[category_id]
        return {"category_id": category_id, "category_name": name,
                "parent_id": parent_id, "type": item_type.value,
                "committed_amount": committed.get((category_id, item_type.value), ZERO)}

    return ForecastSuggestionBase(
        period_start=period.start_date,
        currency_scope=scope,
        plan_id=plan.id if plan else None,
        plan_status=plan.status.value if plan else None,
        suggestions=[
            ForecastSuggestionRow(**named(c, t), calculated_amount=amount, source=source.value)
            for c, t, amount, source in rows
        ],
        existing=[
            ExistingForecastRow(
                **named(i.category_id, i.type), item_id=i.id,
                planned_amount=i.planned_amount, source=i.source.value,
                recurring_minimum=recurring_minimum(i))
            for i in items
        ],
    )
