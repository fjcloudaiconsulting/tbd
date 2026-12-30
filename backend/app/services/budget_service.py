"""Budget service — CRUD and spend computation.

Budgets are allocated at the master category level per billing period.
Spend is computed by summing settled expenses and pending card purchases
across all subcategories of that master within the period dates.
"""

import datetime
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category
from app.models.forecast_plan import ForecastItemType, ForecastPlan, PlanStatus
from app.models.scenario import Scenario, ScenarioStatus
from app.models.transaction import Transaction, TransactionType
from app.schemas.budget import (
    BudgetBulkCreate,
    BudgetCreate,
    BudgetRebalanceItem,
    BudgetResponse,
    BudgetUpdate,
)
from app.services import billing_service, currency_service
from app.services.billing_service import (
    ensure_future_periods,
    period_spend_window_end,
    plan_future_periods,
    resolve_period,
    resolve_period_for_read,
)
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app.services.transaction_filters import (
    org_currency_filter,
    reportable_transaction_filter,
    spent_in_window_filter,
)


async def _compute_spent(
    db: AsyncSession, org_id: int, master_category_id: int,
    period_start: datetime.date, period_end: datetime.date | None,
    currency_scope: dict | None = None,
) -> Decimal:
    """Sum what is spent in a master category and all its subcategories: settled
    expenses and pending card purchases (TBD-860), each in the period it settles
    or is expected to (``spent_in_window_filter``).

    ``period_end`` is the **spend window end**, not the period row's stored
    ``end_date``. Every caller resolves it through
    ``billing_service.period_spend_window_end`` before calling in (TBD-240 §4):
    this helper runs once per budget row, so deriving the window here would be
    an N+1. Its signature is deliberately unchanged so the derivation stays at
    exactly one altitude per request.

    ``currency_scope`` (TBD-325 PR 2) is a PARAMETER for the same reason
    ``period_end`` is: this helper runs once per budget row, so resolving the
    scope here would be an N+1 on a list of budgets. Every entry point below
    resolves it once and threads it in. ``None`` means unscoped, which is what
    the existing tests that call this directly get by default.
    """
    sub_ids_result = await db.execute(
        select(Category.id).where(
            Category.parent_id == master_category_id, Category.org_id == org_id
        )
    )
    sub_ids = [r[0] for r in sub_ids_result.all()]
    all_cat_ids = [master_category_id] + sub_ids

    # Transfer halves are persisted as type=expense with a non-null
    # linked_transaction_id; excluding them keeps budget spent aligned with
    # the dashboard donut when a transfer is tagged under a budgeted category.
    #
    # `period_end=None` means UNBOUNDED for settled rows, and after TBD-240 it
    # no longer means "the period is open": an open period with a later period
    # on the roster is bounded at that period's start minus one day, floored at
    # today. (A pending card purchase always has an end: see the filter.)
    #
    # For every caller that resolves its bound through
    # `billing_service.period_spend_window_end`, `None` now narrows to exactly
    # one case — the TRUE ROSTER TAIL, where there is no later period a
    # future-dated settled row could belong to (§2.2).
    #
    # The D4 stranded fallback is the exception, so the claim is not
    # universal: `update_budget` passes the stored
    # `Budget.period_end` snapshot when no period row exists at the budget's
    # `period_start`, and that snapshot is NULL for a budget created while its
    # period was open. On that (production-unreachable) path `None` still
    # carries the old, weaker "no known bound" meaning.
    spent = await db.scalar(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.org_id == org_id,
        Transaction.category_id.in_(all_cat_ids),
        Transaction.type == TransactionType.EXPENSE,
        spent_in_window_filter(org_id, period_start, period_end),
        reportable_transaction_filter(),
        # TBD-325 PR 2. Currency lives only on ``accounts.currency`` --
        # ``transactions`` has no currency column -- so without this the bar
        # sums EUR and USD into one unlabelled number. There is no FX in the
        # system, so the only honest answer is to scope to the org's primary
        # currency rather than convert.
        org_currency_filter(org_id, currency_scope),
    ))
    return Decimal(str(spent))


def _to_response(budget: Budget, spent: Decimal) -> BudgetResponse:
    remaining = budget.amount - spent
    # TBD-556: percent_used is undefined at amount 0, so "over" cannot be
    # derived from it. over_budget is the explicit signal every surface reads.
    pct = float(spent / budget.amount * 100) if budget.amount > 0 else 0.0
    return BudgetResponse(
        id=budget.id,
        category_id=budget.category_id,
        category_name=budget.category.name if budget.category else "",
        amount=budget.amount,
        spent=spent,
        remaining=remaining,
        percent_used=round(pct, 1),
        over_budget=spent > budget.amount,
        period_start=budget.period_start,
        period_end=budget.period_end,
    )


# ── CRUD ──────────────────────────────────────────────────────────────────────

async def list_budgets(
    db: AsyncSession, org_id: int, period_start: datetime.date | None = None,
    *, today: datetime.date | None = None,
) -> list[BudgetResponse]:
    """List budgets for a billing period with spend computation.
    If period_start is None, uses the current open period.

    ``today`` is injectable (TBD-240 D6) because the spend window floors at the
    wall clock; no production caller threads it, every consumer is
    request-scoped. Resolved once here: with no open period it also picks the
    cycle to list, and that cycle and the floor must share one clock.
    """
    today = today if today is not None else datetime.date.today()
    try:
        # Read-only: listing budgets must not create a period.
        period = await resolve_period_for_read(db, org_id, period_start, today=today)
    except ValidationError:
        return []

    result = await db.execute(
        select(Budget)
        .where(
            Budget.org_id == org_id,
            Budget.period_start == period.start_date,
        )
        .order_by(Budget.category_id)
    )
    budgets = list(result.scalars().all())

    for b in budgets:
        await db.refresh(b, ["category"])

    # Hoisted ABOVE the loop on purpose (TBD-240 §4): the window is a property
    # of the period, not of the budget row, and deriving it per row would add
    # one `MIN(start_date)` seek per budget.
    window_end = await period_spend_window_end(db, org_id, period, today=today)

    # Hoisted above the loop for the same reason as ``window_end`` (TBD-325
    # PR 2): the scope is a property of the ORG, not of the budget row, so
    # resolving it per row would be one extra query per budget.
    currency_scope = await currency_service.resolve_currency_scope(db, org_id=org_id)

    plan_cat_ids = set((await db.scalars(select(Scenario.category_id).where(
        Scenario.org_id == org_id, Scenario.status != ScenarioStatus.DRAFT,
        Scenario.category_id.is_not(None),
    ))).all())

    responses = []
    for b in budgets:
        spent = await _compute_spent(
            db, org_id, b.category_id, period.start_date, window_end, currency_scope
        )
        # TBD-900: a started plan keeps a 0 Budget in a period with nothing due
        # (the rollover needs the row). It says nothing until money is spent.
        if not b.amount and not spent and b.category_id in plan_cat_ids:
            continue
        responses.append(_to_response(b, spent))

    return responses


async def is_hidden(
    db: AsyncSession, org_id: int, budget: Budget, *, today: datetime.date | None = None,
) -> bool:
    """Whether ``list_budgets`` leaves this row out: a started plan's empty Budget."""
    return not budget.amount and budget.id not in {
        b.id for b in await list_budgets(db, org_id, budget.period_start, today=today)}


async def _add_named_period(
    db: AsyncSession, org_id: int, period_start: datetime.date, today: datetime.date | None
) -> None:
    """Add the stubs only when ``period_start`` is one ensure_future_periods would add (TBD-919).

    A saved period needs nothing, and a date that is not a planned period is
    refused by ``resolve_period`` without writing anything.
    """
    if await billing_service._find_period_by_start(db, org_id, period_start) is not None:
        return
    current = await resolve_period_for_read(
        db, org_id, None, today=today or datetime.date.today())
    planned = {s for s, _ in await plan_future_periods(db, org_id, current.start_date)}
    if current.id is None:
        planned.add(current.start_date)  # no open period: get_current_period creates this one
    if period_start in planned:
        await ensure_future_periods(db, org_id=org_id)


async def create_budget(
    db: AsyncSession, org_id: int, body: BudgetCreate,
    period_start: datetime.date | None = None,
    *, today: datetime.date | None = None,
) -> BudgetResponse:
    """Create a budget for a period. Only master categories allowed.

    An explicit ``period_start`` may name the not-yet-saved period a budget
    suggestion offers (TBD-919): its stub is materialized on demand so
    ``resolve_period`` can find it.

    ``today`` reaches ``resolve_period`` (TBD-299): that call's fallback arm
    reaches ``get_current_period``, which auto-creates. A caller that has
    resolved a clock and drops it there anchors the org's very first
    ``BillingPeriod``, a money-row anchor, to a second, independent clock read.
    """
    cat_result = await db.execute(
        select(Category).where(Category.id == body.category_id, Category.org_id == org_id)
    )
    cat = cat_result.scalar_one_or_none()
    if cat is None:
        raise ValidationError("Invalid category")
    if cat.parent_id is not None:
        raise ValidationError("Budgets can only be set for master categories, not subcategories")

    # Materialize the named period's stubs only when it is one they would add.
    if period_start is not None:
        await _add_named_period(db, org_id, period_start, today)
    period = await resolve_period(db, org_id, period_start, today=today)

    budget = await db.scalar(
        select(Budget).where(
            Budget.org_id == org_id,
            Budget.category_id == body.category_id,
            Budget.period_start == period.start_date,
        )
    )
    if budget is None:
        budget = Budget(
            org_id=org_id,
            category_id=body.category_id,
            amount=body.amount,
            period_start=period.start_date,
            # RAW `end_date`, never the derived window (TBD-240 D5). This column
            # means "what the period's end was", refreshed only by `close_period`;
            # freezing a clock-dependent value into it would be a new lie in the
            # same column that TBD-241 just made honest.
            period_end=period.end_date,
        )
        db.add(budget)
    else:
        # Creating over a hidden row sets it. Guarded in the UPDATE: of two
        # concurrent creates the first wins, whatever this session has loaded.
        claimed = await is_hidden(db, org_id, budget, today=today) and (await db.execute(
            update(Budget).where(Budget.id == budget.id, Budget.amount == 0).values(amount=body.amount)
        )).rowcount
        if not claimed:
            raise ConflictError("Budget already exists for this category in the current period")
    await db.commit()
    await db.refresh(budget, ["category"])

    window_end = await period_spend_window_end(db, org_id, period, today=today)
    currency_scope = await currency_service.resolve_currency_scope(db, org_id=org_id)
    spent = await _compute_spent(
        db, org_id, budget.category_id, period.start_date, window_end, currency_scope
    )
    return _to_response(budget, spent)


async def create_budgets_bulk(
    db: AsyncSession, org_id: int, body: BudgetBulkCreate,
    *, today: datetime.date | None = None,
) -> list[BudgetResponse]:
    """Create several budgets in one call, all or nothing (TBD-881).

    Every item is validated up front (org's own master categories, same
    messages as ``create_budget``; a repeated category_id in the request
    is a validation error), then a single query checks the period for
    existing budgets. Any existing budget — or the unique constraint on
    commit, for a concurrent create — is a 409 ``budget_exists``.

    An explicit ``period_start`` may name the not-yet-saved period a budget
    suggestion offers (TBD-919): its stub is materialized on demand so
    ``resolve_period`` can find it.
    """
    requested = [item.category_id for item in body.items]
    if len(set(requested)) != len(requested):
        raise ValidationError("Duplicate category_id in items")

    cat_by_id = {
        c.id: c for c in (await db.execute(
            select(Category).where(
                Category.id.in_(requested), Category.org_id == org_id
            )
        )).scalars().all()
    }
    for category_id in requested:
        cat = cat_by_id.get(category_id)
        if cat is None:
            raise ValidationError("Invalid category")
        if cat.parent_id is not None:
            raise ValidationError(
                "Budgets can only be set for master categories, not subcategories"
            )

    # Materialize the named period's stubs only when it is one they would add.
    if body.period_start is not None:
        await _add_named_period(db, org_id, body.period_start, today)
    period = await resolve_period(db, org_id, body.period_start, today=today)

    existing = (await db.execute(
        select(Budget.category_id).where(
            Budget.org_id == org_id,
            Budget.category_id.in_(requested),
            Budget.period_start == period.start_date,
        )
    )).scalars().all()
    if existing:
        raise ConflictError(
            f"Budgets already exist for categories {sorted(set(existing))} "
            "in this period",
            code="budget_exists",
        )

    budgets = [
        Budget(
            org_id=org_id,
            category_id=item.category_id,
            amount=item.amount,
            period_start=period.start_date,
            # RAW `end_date`, never the derived window — see create_budget.
            period_end=period.end_date,
        )
        for item in body.items
    ]
    # Bound before the commit: a rollback expires ``period``, and the
    # except branch below must not lazy-load it.
    period_start = period.start_date
    db.add_all(budgets)
    # A concurrent create between the existence check and the commit hits
    # uq_budget_org_cat_period. After the rollback, re-read what exists:
    # the concurrent budget is a 409 naming it; anything else (say a
    # category deleted meanwhile) is the same validation error the
    # up-front check gives.
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = (await db.execute(
            select(Budget.category_id).where(
                Budget.org_id == org_id,
                Budget.category_id.in_(requested),
                Budget.period_start == period_start,
            )
        )).scalars().all()
        if existing:
            raise ConflictError(
                f"Budgets already exist for categories {sorted(set(existing))} "
                "in this period",
                code="budget_exists",
            )
        raise ValidationError("Invalid category")

    window_end = await period_spend_window_end(db, org_id, period, today=today)
    currency_scope = await currency_service.resolve_currency_scope(db, org_id=org_id)
    responses = []
    for budget in budgets:
        await db.refresh(budget, ["category"])
        spent = await _compute_spent(
            db, org_id, budget.category_id, period.start_date, window_end,
            currency_scope,
        )
        responses.append(_to_response(budget, spent))
    return responses


async def update_budget(
    db: AsyncSession, org_id: int, budget_id: int, body: BudgetUpdate,
    *, today: datetime.date | None = None,
) -> BudgetResponse:
    result = await db.execute(
        select(Budget).where(Budget.id == budget_id, Budget.org_id == org_id)
    )
    budget = result.scalar_one_or_none()
    if budget is None:
        raise NotFoundError("Budget")

    if body.amount is not None:
        budget.amount = body.amount

    await db.commit()
    await db.refresh(budget, ["category"])

    # ── TBD-240 D4 ────────────────────────────────────────────────────────
    #
    # Resolve the budget's OWN period. What this replaces was
    # `get_current_period(...)` plus `period.end_date if period.start_date ==
    # budget.period_start else budget.period_end` — and `get_current_period`
    # returns the row with `end_date IS NULL` by construction, so that first
    # branch handed `_compute_spent` an unconditional `None`. This endpoint was
    # therefore unbounded for the current period on every single call: the very
    # defect this ticket is named for.
    #
    # Neither of the two obvious resolvers is usable here:
    #   * `resolve_period` raises ValidationError on a miss, which would turn a
    #     PUT on a budget with no period row into a 400;
    #   * `get_current_period` auto-creates AND COMMITS a BillingPeriod, so a
    #     read-shaped PUT silently writes a period row. Resolving by
    #     `budget.period_start` removes that side effect for free.
    #
    # The `None` fallback to the stored snapshot is defence in depth. A
    # stranded budget is not reachable today (`org_data_service` deletes every
    # Budget fourteen lines before it deletes the periods, in one transaction,
    # and that is the only `delete(BillingPeriod)` in the codebase); it is kept
    # for TBD-235's boundary move and against direct data surgery.
    period = await billing_service._find_period_by_start(
        db, org_id, budget.period_start
    )
    end = (
        await period_spend_window_end(db, org_id, period, today=today)
        if period is not None
        else budget.period_end
    )
    currency_scope = await currency_service.resolve_currency_scope(db, org_id=org_id)
    spent = await _compute_spent(
        db, org_id, budget.category_id, budget.period_start, end, currency_scope
    )
    return _to_response(budget, spent)


async def rebalance_budgets(
    db: AsyncSession, org_id: int, items: list[BudgetRebalanceItem],
) -> list[BudgetResponse]:
    """Atomically move allocation between budgets within one period.

    One transaction, nothing flushed before validation completes (TBD-461):

    1. Lock the rows (ascending id is the lock order) with
       ``populate_existing=True`` so a stale identity map cannot hide a
       concurrent change.
    2. Every id must resolve, scoped to this org.
    3. The rows must share one period.
    4. Every row's current amount must match the client's ``expected_amount``.
    5. The changes must net to exactly zero (Decimal, no tolerance).
    6. Assign and commit once, then read the whole period back through
       ``list_budgets`` (one hoisted window, one currency scope).
    """
    ids = [item.budget_id for item in items]
    result = await db.execute(
        select(Budget)
        .where(Budget.id.in_(ids), Budget.org_id == org_id)
        .order_by(Budget.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = list(result.scalars().all())
    if len(rows) != len(ids):
        raise NotFoundError("Budget")

    by_id = {row.id: row for row in rows}
    period_starts = {row.period_start for row in rows}
    if len(period_starts) != 1:
        raise ValidationError("All budgets must be in the same period.")

    for item in items:
        row = by_id[item.budget_id]
        if row.amount != item.expected_amount:
            raise ConflictError(
                "Budgets changed since you opened this.", code="budget_changed"
            )

    if sum(item.amount for item in items) != sum(
        item.expected_amount for item in items
    ):
        raise ValidationError("Changes must net to zero.")

    for item in items:
        by_id[item.budget_id].amount = item.amount

    await db.commit()

    (period_start,) = period_starts
    return await list_budgets(db, org_id, period_start=period_start)


async def delete_budget(db: AsyncSession, org_id: int, budget_id: int) -> None:
    result = await db.execute(
        select(Budget).where(Budget.id == budget_id, Budget.org_id == org_id)
    )
    budget = result.scalar_one_or_none()
    if budget is None:
        raise NotFoundError("Budget")
    await db.delete(budget)
    await db.commit()


async def _get_existing_budget_cat_ids(
    db: AsyncSession, org_id: int, period_start: datetime.date,
) -> set[int]:
    """Set of category_ids that already have a budget for the given period.

    Extracted so the race-handling regression test can monkey-patch this
    to simulate a stale read window (a concurrent caller inserted between
    our check and our commit). In production this is always called once
    inside create_budgets_from_forecast.
    """
    result = await db.execute(
        select(Budget.category_id).where(
            Budget.org_id == org_id,
            Budget.period_start == period_start,
        )
    )
    return {row[0] for row in result.all()}


async def forecast_budget_amounts(
    db: AsyncSession, org_id: int, period: BillingPeriod,
) -> dict[int, Decimal]:
    """Master category id -> the amount :func:`create_budgets_from_forecast`
    inserts for ``period``. Read-only, shared with the agent preview (TBD-666).
    Requires a finalized forecast plan for the selected period."""
    plan_result = await db.execute(
        select(ForecastPlan).where(
            ForecastPlan.org_id == org_id,
            ForecastPlan.billing_period_id == period.id,
        )
    )
    plan = plan_result.scalar_one_or_none()
    if plan is None:
        raise ValidationError(
            "No forecast plan exists for this period. "
            "Create one on the Forecasts page first."
        )
    await db.refresh(plan, ["status", "items"])
    if plan.status != PlanStatus.ACTIVE:
        raise ValidationError("Finalize this period's forecast plan before creating budgets.")

    existing_cat_ids = await _get_existing_budget_cat_ids(db, org_id, period.start_date)

    # TBD-466: budgets are master-only (see create_budget) and a master's
    # spent already includes its subs, so plan items roll up to ONE budget per
    # master: a master's own item and its sub items sum. A master is skipped
    # when the period already budgets it OR any of its subs (legacy sub rows),
    # since either would double count. Existing rows are never rewritten.
    expense_items = [i for i in plan.items if i.type == ForecastItemType.EXPENSE]
    ids = {i.category_id for i in expense_items} | existing_cat_ids
    master_of: dict[int, int] = {}
    if ids:
        rows = await db.execute(
            select(Category.id, Category.parent_id).where(
                Category.id.in_(ids), Category.org_id == org_id
            )
        )
        master_of = {cid: pid if pid is not None else cid for cid, pid in rows.all()}
    budgeted_masters = {master_of.get(cid, cid) for cid in existing_cat_ids}
    amount_by_master: dict[int, Decimal] = {}
    for item in expense_items:
        m = master_of.get(item.category_id, item.category_id)
        if m not in budgeted_masters:
            amount_by_master[m] = amount_by_master.get(m, Decimal("0")) + item.planned_amount
    return amount_by_master


async def create_budgets_from_forecast(
    db: AsyncSession, org_id: int, period_start: datetime.date | None = None,
) -> list[BudgetResponse]:
    """Roll a period's forecast plan expense items up into one Budget row
    per master for that same period. Masters that already have a budget
    (on the master or on any of its subs) are skipped — calling this twice
    is a no-op on the second call.

    ``period_start`` defaults to the current open period (back-compat).
    Pass a future period's start to seed the NEXT period from its plan;
    the next-period BillingPeriod stub is materialized on demand so
    ``resolve_period`` can find it.

    Requires a finalized forecast plan. Returns the full budget list for the period.
    """
    # Only touch the future-stub machinery when explicitly targeting a
    # named period, so the current-period path stays side-effect-free.
    if period_start is not None:
        await ensure_future_periods(db, org_id=org_id)
    period = await resolve_period(db, org_id, period_start)

    amount_by_master = await forecast_budget_amounts(db, org_id, period)

    # Per-row savepoint so a concurrent caller that inserted the same
    # (org, category, period) row between our existing-check and our
    # commit only fails THAT row — not the whole batch. The DB's
    # uq_budget_org_cat_period constraint catches the duplicate; we
    # treat the IntegrityError as "the other request already did this
    # work" and move on. Same pattern as _get_or_create_plan_row in
    # forecast_plan_service.
    from sqlalchemy.exc import IntegrityError
    inserted_any = False
    for master_id, amount in amount_by_master.items():
        try:
            async with db.begin_nested():
                db.add(Budget(
                    org_id=org_id,
                    category_id=master_id,
                    amount=amount,
                    period_start=period.start_date,
                    period_end=period.end_date,
                ))
                await db.flush()
            inserted_any = True
        except IntegrityError:
            # Concurrent insert beat us to this category — fine, skip.
            pass
    if inserted_any:
        await db.commit()

    return await list_budgets(db, org_id, period_start=period.start_date)


async def copy_budgets_from_period(
    db: AsyncSession,
    org_id: int,
    *,
    source_period_start: datetime.date,
    target_period_start: datetime.date | None = None,
) -> list[BudgetResponse]:
    """Seed a target period's budgets by copying a source period's amounts.

    Categories already budgeted in the target are skipped, so a repeat
    call is a no-op (idempotent). ``target_period_start`` defaults to the
    current period; the next-period stub is materialized on demand so
    ``resolve_period`` can find it. Raises ValidationError if the source
    period has no budgets to copy.
    """
    await ensure_future_periods(db, org_id=org_id)
    target = await resolve_period(db, org_id, target_period_start)
    source = await resolve_period(db, org_id, source_period_start)

    source_rows = (
        await db.execute(
            select(Budget).where(
                Budget.org_id == org_id,
                Budget.period_start == source.start_date,
            )
        )
    ).scalars().all()
    if not source_rows:
        raise ValidationError("Source period has no budgets to copy")

    existing_cat_ids = await _get_existing_budget_cat_ids(db, org_id, target.start_date)

    # Per-row savepoint mirrors create_budgets_from_forecast: a concurrent
    # insert of the same (org, category, period) only rolls back THAT row.
    from sqlalchemy.exc import IntegrityError
    inserted_any = False
    for row in source_rows:
        if row.category_id in existing_cat_ids:
            continue
        try:
            async with db.begin_nested():
                db.add(Budget(
                    org_id=org_id,
                    category_id=row.category_id,
                    amount=row.amount,
                    period_start=target.start_date,
                    period_end=target.end_date,
                ))
                await db.flush()
            inserted_any = True
        except IntegrityError:
            pass
    if inserted_any:
        await db.commit()

    return await list_budgets(db, org_id, period_start=target.start_date)
