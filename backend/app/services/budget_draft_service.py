"""Deterministic next-period budget draft.

Proposes a budget for each expense category from its trailing spend
average over the plan tier's lookback window (complete months). The next
period has no actuals, so the projection is simply the average (via the
shared ``_project_period_spend`` helper). No LLM dispatch and no
``ai.budget`` entitlement gate — this is pure arithmetic over aggregates.
Applying a draft CREATES budget rows (every suggestion has
``current_amount == 0``).
"""
from __future__ import annotations

import datetime
from decimal import Decimal

import logging
from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.schemas.budget_draft import BudgetDraftResponse
from app.schemas.budget_rebalance import BudgetDeltaSuggestion
from app.services import currency_service, spending_service
from app.services.billing_service import ensure_future_periods, resolve_period
from app.services.budget_rebalance_service import (
    CENT,
    _CategoryFact,
    _project_period_spend,
)
from app.services.transaction_filters import (
    effective_period_date_expr,
    org_currency_filter,
    reportable_transaction_filter,
)

logger = logging.getLogger(__name__)


async def _gather_draft_facts(
    db: AsyncSession, org_id: int, period_start: datetime.date,
    currency_scope: dict | None = None,
) -> tuple[list[_CategoryFact], int]:
    """Per-master-expense-category trailing spend facts + the lookback used.

    Rolls each master category's own settled expense together with its
    subcategories' (a fresh draft has no per-child budgets, so a simple
    master+subs rollup can't double-count). The window is the org's
    lookback of complete calendar months before the current month (mirrors
    the rebalance ``_gather_facts`` window), and ``current_mo_actual`` is 0
    because the drafted period has not started. Aggregates only — no
    transaction-level data leaves this function.

    ``currency_scope`` (TBD-325 PR 2) arrives from the entry point rather than
    being resolved here, so the draft costs one scope query per request and not
    one per aggregate. ``None`` means unscoped.
    """
    today = datetime.date.today()
    current_month_start = today.replace(day=1)
    lookback_upper = min(current_month_start, period_start)
    lookback_months, avg_divisor = await spending_service.resolve_history_lookback(
        db, org_id, window_end_exclusive=lookback_upper,
        currency_scope=currency_scope,
    )
    lookback_lower = lookback_upper - relativedelta(months=lookback_months)
    # Last calendar month the window covers — the run/span rule's end.
    last_month = lookback_upper - relativedelta(months=1)
    window_last_ym = (last_month.year, last_month.month)

    masters = (
        await db.execute(
            select(Category.id, Category.name)
            .where(
                Category.org_id == org_id,
                Category.type == CategoryType.EXPENSE,
                Category.parent_id.is_(None),
            )
            .order_by(Category.id)
        )
    ).all()
    if not masters:
        return [], lookback_months
    master_ids = [m[0] for m in masters]
    names = {m[0]: m[1] for m in masters}

    sub_rows = (
        await db.execute(
            select(Category.id, Category.parent_id).where(
                Category.org_id == org_id,
                Category.parent_id.in_(master_ids),
            )
        )
    ).all()
    parent_to_subs: dict[int, list[int]] = {mid: [] for mid in master_ids}
    all_ids: set[int] = set(master_ids)
    for sub_id, parent_id in sub_rows:
        parent_to_subs.setdefault(parent_id, []).append(sub_id)
        all_ids.add(sub_id)

    rows = (
        await db.execute(
            select(
                Transaction.category_id,
                effective_period_date_expr(),
                Transaction.amount,
            )
            .where(
                Transaction.org_id == org_id,
                Transaction.category_id.in_(all_ids),
                Transaction.type == TransactionType.EXPENSE,
                Transaction.status == TransactionStatus.SETTLED,
                reportable_transaction_filter(),
                # TBD-325 PR 2. Currency lives only on ``accounts.currency``,
                # so an unscoped average is EUR and USD added together. No FX
                # in the system, so scope rather than convert.
                org_currency_filter(org_id, currency_scope),
                effective_period_date_expr() >= lookback_lower,
                effective_period_date_expr() < lookback_upper,
            )
        )
    ).all()
    # Per-row (not GROUPed) so the (year, month) buckets feed
    # spending_service.budget_average's active-run rule — the same trailing
    # average the rebalance and the forecast plan use. Python bucketing
    # keeps the query portable between MySQL and SQLite.
    monthly_by_cat: dict[int, dict[tuple[int, int], Decimal]] = {}
    for cid, eff_dt, amount in rows:
        # A COALESCE can come back as a string on some drivers
        # (projection_kernel._as_date).
        if isinstance(eff_dt, str):
            eff_dt = datetime.date.fromisoformat(eff_dt[:10])
        bucket = monthly_by_cat.setdefault(cid, {})
        ym = (eff_dt.year, eff_dt.month)
        bucket[ym] = bucket.get(ym, Decimal("0")) + Decimal(str(amount or 0))

    facts: list[_CategoryFact] = []
    for mid in master_ids:
        merged: dict[tuple[int, int], Decimal] = {}
        for cid in (mid, *parent_to_subs.get(mid, [])):
            for ym, v in monthly_by_cat.get(cid, {}).items():
                merged[ym] = merged.get(ym, Decimal("0")) + v
        res = spending_service.budget_average(
            merged, window_last_ym, lookback_months, avg_divisor
        )
        avg, months_averaged = (
            res if res is not None else (Decimal("0"), 0)
        )
        facts.append(
            _CategoryFact(
                category_id=mid,
                category_name=names[mid],
                budget_amount=Decimal("0"),
                last_3mo_total=sum(merged.values(), Decimal("0")),
                last_3mo_avg=avg.quantize(CENT),
                current_mo_actual=Decimal("0"),
                months_averaged=months_averaged,
            )
        )
    return facts, lookback_months


async def suggest_next_period_budget(
    db: AsyncSession, org_id: int, *, period_start: datetime.date
) -> BudgetDraftResponse:
    """Draft budgets for the given (next) period from trailing spend.

    One suggestion per expense category with spend history, skipping any
    category that already has a budget in the target period. Returns
    ``empty_no_history`` when nothing can be drafted.
    """
    await ensure_future_periods(db, org_id=org_id)
    period = await resolve_period(db, org_id, period_start)

    # Resolved ONCE here, at the entry point, and threaded down (TBD-325 PR 2).
    currency_scope = await currency_service.resolve_currency_scope(db, org_id=org_id)

    facts, lookback_months = await _gather_draft_facts(
        db, org_id, period.start_date, currency_scope
    )

    existing_rows = (
        await db.execute(
            select(Budget.category_id).where(
                Budget.org_id == org_id,
                Budget.period_start == period.start_date,
            )
        )
    ).all()
    existing_ids = {r[0] for r in existing_rows}

    suggestions: list[BudgetDeltaSuggestion] = []
    for f in facts:
        if f.category_id in existing_ids:
            continue
        projected = _project_period_spend(f)  # == last_3mo_avg (actual is 0)
        if projected <= 0:
            continue
        suggestions.append(
            BudgetDeltaSuggestion(
                category_id=f.category_id,
                category_name=f.category_name,
                current_amount=Decimal("0.00"),
                suggested_amount=projected,
                delta_amount=projected,
                reasoning=(
                    f"Based on about {projected:.2f} per month over the "
                    f"last {f.months_averaged} month"
                    + ("s" if f.months_averaged != 1 else "")
                    + "."
                ),
            )
        )

    if not suggestions:
        return BudgetDraftResponse(
            status="empty_no_history",
            period_start=period.start_date,
            summary=(
                "Not enough recent spending history to draft a budget for "
                "this period. Add a few months of categorized transactions "
                "first, or seed from a forecast plan."
            ),
        )

    return BudgetDraftResponse(
        status="ok",
        period_start=period.start_date,
        suggestions=suggestions,
        summary=(
            "Draft budgets projected from up to your last "
            f"{lookback_months} months of spending."
        ),
    )
