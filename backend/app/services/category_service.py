"""Category mutation guards and the C0 contract (move, batch-move,
delete-with-migration, invariant guards).

PR #150 introduced ``validate_category_type_change`` to close the
type-compatibility invariant on PUT (rename/type change). The C0 spec
(2026-05-09) extends the service-layer responsibility to:

- Live-reference move: re-parent a subcategory under a different master
  by writing a single ``categories`` row plus an audit row. No
  ``transactions``, ``recurring_transactions``, or ``forecast_plan_items``
  rows are touched.
- Batch move: identical semantics, batched into one
  ``async with db.begin():`` transaction. Atomic.
- Delete with migration: when the source category has dependent rows the
  caller supplies a target and the service bulk-rewrites the FKs in one
  txn before deleting the source.
- Floor enforcement (Invariants 1 + 4): every org maintains the 1+1+1+1
  floor (>= 1 income master, >= 1 income subcategory, >= 1 expense
  master, >= 1 expense subcategory). Deletes that would drop the org
  below the floor are rejected.
- Master-with-children guard (section 4.7).
- BOTH-source migration target compatibility (section 4.6).
- Cross-master subcategory name uniqueness on move (section 4.5).

Audit events are staged in-transaction via
``audit_service.add_audit_event_to_session`` so the audit row commits
iff the business write commits. Bootstrap-seed inserts are NOT audited
(too noisy; runs without a human actor).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import logging
from sqlalchemy import and_, delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.category_rule import CategoryRule
from app.models.forecast_plan import ForecastItemType, ForecastPlanItem
from app.models.recurring import RecurringTransaction
from app.models.scenario import PlanGoal, Scenario
from app.models.transaction import Transaction, TransactionType
from app.schemas.category import (
    BatchMoveItem,
    BatchMoveResult,
    CategoryDeleteResult,
    CategoryMoveResult,
)
from app.services import audit_service
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app.services.plan_lifecycle_service import lock_plans
from app.services.transaction_service import lock_templates

logger = logging.getLogger(__name__)


# --- Existing type-compatibility guard helpers ------------------------------


def _txn_type_compatible(cat_type: CategoryType, tx_type: TransactionType) -> bool:
    """Mirrors transaction_service._category_type_matches.

    Inlined here to keep this module independent of transaction_service's
    import surface. BOTH always matches; EXPENSE/INCOME match exactly.
    TRANSFER never reaches this path on the create/update guards.
    """
    if cat_type == CategoryType.BOTH:
        return True
    if tx_type == TransactionType.INCOME:
        return cat_type == CategoryType.INCOME
    if tx_type == TransactionType.EXPENSE:
        return cat_type == CategoryType.EXPENSE
    return False


def _recurring_type_compatible(cat_type: CategoryType, recurring_type: str) -> bool:
    """RecurringTransaction.type is a plain string Enum (`income`/`expense`/
    `transfer`). A transfer takes BOTH only, as its legs share the category."""
    if cat_type == CategoryType.BOTH:
        return True
    if recurring_type == "income":
        return cat_type == CategoryType.INCOME
    if recurring_type == "expense":
        return cat_type == CategoryType.EXPENSE
    return False


def _forecast_item_type_compatible(
    cat_type: CategoryType, item_type: ForecastItemType,
) -> bool:
    if cat_type == CategoryType.BOTH:
        return True
    if item_type == ForecastItemType.INCOME:
        return cat_type == CategoryType.INCOME
    if item_type == ForecastItemType.EXPENSE:
        return cat_type == CategoryType.EXPENSE
    return False


async def _count_incompatible_for_category(
    db: AsyncSession,
    org_id: int,
    category_id: int,
    new_type: CategoryType,
) -> tuple[int, int, int]:
    """Count rows directly referencing ``category_id`` that would be
    incompatible under ``new_type``.

    Returns ``(transactions, recurring, forecast_items)``. Every query is
    scoped to ``org_id`` for multi-tenant safety.
    """
    tx_filters = [
        Transaction.org_id == org_id,
        Transaction.category_id == category_id,
    ]
    if new_type == CategoryType.EXPENSE:
        tx_filters.append(Transaction.type == TransactionType.INCOME)
        tx_count = await db.scalar(
            select(func.count()).select_from(Transaction).where(*tx_filters)
        ) or 0
    elif new_type == CategoryType.INCOME:
        tx_filters.append(Transaction.type == TransactionType.EXPENSE)
        tx_count = await db.scalar(
            select(func.count()).select_from(Transaction).where(*tx_filters)
        ) or 0
    else:
        tx_count = 0

    rec_filters = [
        RecurringTransaction.org_id == org_id,
        RecurringTransaction.category_id == category_id,
    ]
    # TBD-600: a transfer template is incompatible with any one-sided type.
    if new_type == CategoryType.EXPENSE:
        rec_filters.append(RecurringTransaction.type.in_(("income", "transfer")))
        rec_count = await db.scalar(
            select(func.count()).select_from(RecurringTransaction).where(*rec_filters)
        ) or 0
    elif new_type == CategoryType.INCOME:
        rec_filters.append(RecurringTransaction.type.in_(("expense", "transfer")))
        rec_count = await db.scalar(
            select(func.count()).select_from(RecurringTransaction).where(*rec_filters)
        ) or 0
    else:
        rec_count = 0

    fpi_filters = [
        ForecastPlanItem.org_id == org_id,
        ForecastPlanItem.category_id == category_id,
    ]
    if new_type == CategoryType.EXPENSE:
        fpi_filters.append(ForecastPlanItem.type == ForecastItemType.INCOME)
        fpi_count = await db.scalar(
            select(func.count()).select_from(ForecastPlanItem).where(*fpi_filters)
        ) or 0
    elif new_type == CategoryType.INCOME:
        fpi_filters.append(ForecastPlanItem.type == ForecastItemType.EXPENSE)
        fpi_count = await db.scalar(
            select(func.count()).select_from(ForecastPlanItem).where(*fpi_filters)
        ) or 0
    else:
        fpi_count = 0

    return tx_count, rec_count, fpi_count


async def _has_transfer_leg_reference(
    db: AsyncSession, org_id: int, category_id: int,
) -> bool:
    """Any transaction with this category that is part of a REAL transfer
    pair is a hard lock on narrowing the category away from ``BOTH``.

    TBD-292: this used to count ``linked_transaction_id IS NOT NULL``, which
    is not a transfer marker -- ``reconciliation_service._apply_match``
    writes that column ONE-WAY on every reconcile match. One matched
    duplicate therefore froze its category at ``BOTH`` forever, with the
    message "referenced by a transfer pair", false on both counts.

    Polarity is FAIL-CLOSED, matching
    ``transaction_service._transfer_collapse_clause`` and NOT
    ``transaction_filters.balance_contribution_filter``: the question here is
    "are these two rows ONE transfer pair?", so a self-link (one row, not a
    pair) and an unresolvable link are NOT pairs and do not lock. The
    opposite polarity in the frozen balance filter is deliberate -- same
    column, a different question. Do not harmonise them.
    """
    partner = aliased(Transaction)
    count = await db.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.org_id == org_id,
            Transaction.category_id == category_id,
            Transaction.linked_transaction_id.is_not(None),
            exists().where(
                and_(
                    partner.id == Transaction.linked_transaction_id,
                    partner.linked_transaction_id == Transaction.id,
                    partner.id != Transaction.id,
                    partner.org_id == Transaction.org_id,
                )
            ),
        )
    ) or 0
    return count > 0


async def validate_category_type_change(
    db: AsyncSession,
    cat: Category,
    new_type: CategoryType,
) -> None:
    """Reject a Category.type change that would retroactively break
    existing references. (See module docstring for full rules.)
    """
    if new_type == cat.type:
        return
    if new_type == CategoryType.BOTH:
        return

    if cat.type == CategoryType.BOTH:
        if await _has_transfer_leg_reference(db, cat.org_id, cat.id):
            raise ValidationError(
                "Cannot change category type: this category is referenced "
                "by a transfer pair, which requires both income and expense."
            )

    target_ids = [cat.id]
    if cat.parent_id is None:
        child_ids = (await db.scalars(
            select(Category.id).where(
                Category.parent_id == cat.id,
                Category.org_id == cat.org_id,
            )
        )).all()
        target_ids.extend(child_ids)

    if cat.type == CategoryType.BOTH and cat.parent_id is None:
        for child_id in target_ids[1:]:
            if await _has_transfer_leg_reference(db, cat.org_id, child_id):
                raise ValidationError(
                    "Cannot change category type: a child category is "
                    "referenced by a transfer pair, which requires both "
                    "income and expense."
                )

    total_tx = total_rec = total_fpi = 0
    for cid in target_ids:
        tx, rec, fpi = await _count_incompatible_for_category(
            db, cat.org_id, cid, new_type,
        )
        total_tx += tx
        total_rec += rec
        total_fpi += fpi

    if total_tx == 0 and total_rec == 0 and total_fpi == 0:
        return

    parts: list[str] = []
    if total_tx:
        parts.append(
            f"{total_tx} transaction{'s' if total_tx != 1 else ''}"
        )
    if total_rec:
        parts.append(
            f"{total_rec} recurring template{'s' if total_rec != 1 else ''}"
        )
    if total_fpi:
        parts.append(
            f"{total_fpi} forecast plan item{'s' if total_fpi != 1 else ''}"
        )
    if len(parts) == 1:
        summary = parts[0]
    elif len(parts) == 2:
        summary = " and ".join(parts)
    else:
        summary = ", ".join(parts[:-1]) + ", and " + parts[-1]
    raise ValidationError(
        f"Cannot change category type to {new_type.value}: "
        f"{summary} reference this category with an incompatible type."
    )


# --- C0 helpers -------------------------------------------------------------


def normalize_category_name(name: str) -> str:
    """Normalize a category name for collision detection.

    ``" ".join(name.strip().lower().split())`` per section 4.5 of the spec:
    strip, lowercase, collapse internal whitespace runs to a single
    space.
    """
    return " ".join(name.strip().lower().split())


@dataclass
class _DependentBreakdown:
    """Income/expense breakdown across the three dependent tables."""

    income_count: int
    expense_count: int
    transaction_count: int
    recurring_count: int
    forecast_item_count: int
    # TBD-601: plans and plan goals on the category. Typeless, so they need a
    # migration target but never decide its type.
    plan_link_count: int = 0

    @property
    def total(self) -> int:
        return (
            self.transaction_count + self.recurring_count
            + self.forecast_item_count + self.plan_link_count
        )

    @property
    def is_empty(self) -> bool:
        return self.total == 0


async def _dependent_breakdown(
    db: AsyncSession, *, org_id: int, category_id: int,
) -> _DependentBreakdown:
    """Compute the income/expense breakdown across the three dependent tables.

    Used by section 4.6 BOTH-source migration target compatibility.
    """
    tx_income = await db.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.org_id == org_id,
            Transaction.category_id == category_id,
            Transaction.type == TransactionType.INCOME,
        )
    ) or 0
    tx_expense = await db.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.org_id == org_id,
            Transaction.category_id == category_id,
            Transaction.type == TransactionType.EXPENSE,
        )
    ) or 0
    rec_income = await db.scalar(
        select(func.count())
        .select_from(RecurringTransaction)
        .where(
            RecurringTransaction.org_id == org_id,
            RecurringTransaction.category_id == category_id,
            RecurringTransaction.type == "income",
        )
    ) or 0
    rec_expense = await db.scalar(
        select(func.count())
        .select_from(RecurringTransaction)
        .where(
            RecurringTransaction.org_id == org_id,
            RecurringTransaction.category_id == category_id,
            RecurringTransaction.type == "expense",
        )
    ) or 0
    # TBD-600: a transfer template counts on BOTH sides, as its legs do (one
    # income, one expense row), so it needs a BOTH migration target.
    rec_transfer = await db.scalar(
        select(func.count())
        .select_from(RecurringTransaction)
        .where(
            RecurringTransaction.org_id == org_id,
            RecurringTransaction.category_id == category_id,
            RecurringTransaction.type == "transfer",
        )
    ) or 0
    fpi_income = await db.scalar(
        select(func.count())
        .select_from(ForecastPlanItem)
        .where(
            ForecastPlanItem.org_id == org_id,
            ForecastPlanItem.category_id == category_id,
            ForecastPlanItem.type == ForecastItemType.INCOME,
        )
    ) or 0
    fpi_expense = await db.scalar(
        select(func.count())
        .select_from(ForecastPlanItem)
        .where(
            ForecastPlanItem.org_id == org_id,
            ForecastPlanItem.category_id == category_id,
            ForecastPlanItem.type == ForecastItemType.EXPENSE,
        )
    ) or 0

    plan_links = 0
    for model in (Scenario, PlanGoal):
        plan_links += await db.scalar(
            select(func.count())
            .select_from(model)
            .where(model.org_id == org_id, model.category_id == category_id)
        ) or 0

    income = tx_income + rec_income + rec_transfer + fpi_income
    expense = tx_expense + rec_expense + rec_transfer + fpi_expense
    return _DependentBreakdown(
        income_count=income,
        expense_count=expense,
        transaction_count=tx_income + tx_expense,
        recurring_count=rec_income + rec_expense + rec_transfer,
        forecast_item_count=fpi_income + fpi_expense,
        plan_link_count=plan_links,
    )


async def _count_dependents(
    db: AsyncSession, *, org_id: int, category_id: int,
) -> tuple[int, int, int]:
    """Return ``(transactions, recurring, forecast_items)`` counts pointing
    at ``category_id``.
    """
    tx_count = await db.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.org_id == org_id,
            Transaction.category_id == category_id,
        )
    ) or 0
    rec_count = await db.scalar(
        select(func.count())
        .select_from(RecurringTransaction)
        .where(
            RecurringTransaction.org_id == org_id,
            RecurringTransaction.category_id == category_id,
        )
    ) or 0
    fpi_count = await db.scalar(
        select(func.count())
        .select_from(ForecastPlanItem)
        .where(
            ForecastPlanItem.org_id == org_id,
            ForecastPlanItem.category_id == category_id,
        )
    ) or 0
    return tx_count, rec_count, fpi_count


async def _floor_counts_for_org(
    db: AsyncSession, *, org_id: int,
) -> dict[str, int]:
    """Return the four floor counts for an org.

    Keys: ``income_masters``, ``income_subs``, ``expense_masters``,
    ``expense_subs``. Subcategory counts are computed by joining child
    rows back to their master and counting by ``master.type``. ``BOTH``
    subcategories never satisfy either floor (per Invariant 1).
    """
    income_masters = await db.scalar(
        select(func.count())
        .select_from(Category)
        .where(
            Category.org_id == org_id,
            Category.parent_id.is_(None),
            Category.type == CategoryType.INCOME,
        )
    ) or 0
    expense_masters = await db.scalar(
        select(func.count())
        .select_from(Category)
        .where(
            Category.org_id == org_id,
            Category.parent_id.is_(None),
            Category.type == CategoryType.EXPENSE,
        )
    ) or 0

    # Subcategory counts: distinguish by the master's type, not the
    # subcategory's own type column. Per the codebase invariant
    # "child.type == master.type" they are equal in healthy state, but
    # the floor's source of truth is the master's type so degenerate
    # rows can't cheat the floor.
    Master = Category.__table__.alias("master")  # type: ignore[attr-defined]
    income_subs = await db.scalar(
        select(func.count())
        .select_from(Category)
        .join(Master, Category.parent_id == Master.c.id)
        .where(
            Category.org_id == org_id,
            Category.parent_id.is_not(None),
            Master.c.org_id == org_id,
            Master.c.type == CategoryType.INCOME,
        )
    ) or 0
    expense_subs = await db.scalar(
        select(func.count())
        .select_from(Category)
        .join(Master, Category.parent_id == Master.c.id)
        .where(
            Category.org_id == org_id,
            Category.parent_id.is_not(None),
            Master.c.org_id == org_id,
            Master.c.type == CategoryType.EXPENSE,
        )
    ) or 0

    return {
        "income_masters": income_masters,
        "income_subs": income_subs,
        "expense_masters": expense_masters,
        "expense_subs": expense_subs,
    }


async def assert_min_floor_for_org(
    db: AsyncSession, *, org_id: int,
) -> None:
    """Raise ``ValidationError`` listing dimensions below the 1+1+1+1 floor.

    Used by the migration backfill check after ``seed_org_defaults`` runs
    on under-floor orgs. If the seed cannot satisfy the floor (some
    master exists with the wrong type, etc.), the migration aborts.
    """
    counts = await _floor_counts_for_org(db, org_id=org_id)
    deficits = [k for k, v in counts.items() if v < 1]
    if deficits:
        raise ValidationError(
            f"Org {org_id} below category floor after seed: "
            f"{', '.join(sorted(deficits))} all need >= 1. counts={counts}"
        )


async def assert_min_floor_after_delete(
    db: AsyncSession, *, org_id: int, category: Category,
) -> None:
    """Raise ``ConflictError('last_in_type', ...)`` if removing ``category``
    would drop the org below the 1+1+1+1 floor.

    Three dimensions to consider:
    1. Master delete: if the master is INCOME or EXPENSE, the count of
       masters of that type drops by 1; reject if it would hit 0.
    2. Master delete: every child of the master drops out of the
       subcategory floor for that type. Reject if it would hit 0.
    3. Subcategory delete: the subcategory's master determines the type;
       reject if removing it leaves zero subs of the master's type.
    """
    counts = await _floor_counts_for_org(db, org_id=org_id)

    if category.parent_id is None:
        # Master delete.
        if category.type == CategoryType.INCOME:
            if counts["income_masters"] <= 1:
                raise ConflictError("last_in_type")
            child_count = await db.scalar(
                select(func.count())
                .select_from(Category)
                .where(
                    Category.org_id == org_id,
                    Category.parent_id == category.id,
                )
            ) or 0
            if child_count >= counts["income_subs"] and counts["income_subs"] > 0:
                # Removing this master also removes all its children, which
                # are the only income subs. Reject.
                if counts["income_subs"] - child_count < 1:
                    raise ConflictError("last_in_type")
        elif category.type == CategoryType.EXPENSE:
            if counts["expense_masters"] <= 1:
                raise ConflictError("last_in_type")
            child_count = await db.scalar(
                select(func.count())
                .select_from(Category)
                .where(
                    Category.org_id == org_id,
                    Category.parent_id == category.id,
                )
            ) or 0
            if counts["expense_subs"] - child_count < 1:
                raise ConflictError("last_in_type")
        # CategoryType.BOTH masters do not contribute to either floor and
        # have no floor-triggered protection here. (Master-with-children
        # protection still applies via the section 4.7 has_children guard.)
    else:
        # Subcategory delete. Floor depends on the master's type.
        master = await db.scalar(
            select(Category).where(
                Category.id == category.parent_id,
                Category.org_id == org_id,
            )
        )
        if master is None:
            return  # parent vanished; let the caller decide.
        if master.type == CategoryType.INCOME:
            if counts["income_subs"] <= 1:
                raise ConflictError("last_in_type")
        elif master.type == CategoryType.EXPENSE:
            if counts["expense_subs"] <= 1:
                raise ConflictError("last_in_type")
        # BOTH master's children do not contribute to either floor.


def _floor_detail(scope: str, type_: str) -> dict:
    return {"detail": "last_in_type", "scope": scope, "type": type_}


async def _floor_conflict_detail(
    db: AsyncSession, *, org_id: int, category: Category,
) -> dict:
    """Build the structured 409 detail for a last_in_type rejection.

    Called by routers AFTER the ConflictError has been raised by
    ``assert_min_floor_after_delete`` so the response carries the
    discriminator the frontend expects.
    """
    if category.parent_id is None:
        if category.type == CategoryType.INCOME:
            return _floor_detail("master", "income")
        if category.type == CategoryType.EXPENSE:
            return _floor_detail("master", "expense")
        return _floor_detail("master", category.type.value)
    master = await db.scalar(
        select(Category).where(
            Category.id == category.parent_id,
            Category.org_id == org_id,
        )
    )
    if master is None:
        return _floor_detail("subcategory", "unknown")
    return _floor_detail("subcategory", master.type.value)


def _floor_violation_detail(scope: str, type_: str) -> dict:
    """Structured 409 detail for a floor_violation (type-change) rejection.

    Distinct from ``last_in_type`` (delete-time): same dimensions, but the
    operation is a type change rather than a removal. The frontend
    renders a tailored message ("Cannot change category type: this is the
    only ...") off this discriminator.
    """
    return {"detail": "floor_violation", "scope": scope, "type": type_}


async def assert_min_floor_after_type_change(
    db: AsyncSession, *, org_id: int, category: Category, new_type: CategoryType,
) -> None:
    """Reject a type change that would drop the org below the 1+1+1+1 floor.

    Mirrors the defensive pattern of ``assert_min_floor_after_delete``,
    applied to type changes (Invariant 1, cross-referenced with
    Invariant 4). Three dimensions:

    1. Master with a floor-contributing type (INCOME or EXPENSE) whose
       new type no longer satisfies that floor. The master count of the
       OLD type drops by 1; reject if it would hit 0.
    2. Same master: every child currently inherits the OLD type via the
       ``child.type == master.type`` invariant. After cascade the
       children's master.type changes too, so the subcategory floor for
       the OLD type drops by ``child_count``. Reject if it would hit 0.
    3. Subcategory whose new type no longer matches the master.type for
       a floor-contributing type. (In practice the PUT router rejects
       sub-type changes that don't match the master, so this branch is
       defense in depth.)

    Raises ``ConflictError('floor_violation::<scope>::<type>')`` so the
    router can build the structured 409 detail.

    BOTH does not satisfy either floor on its own (Invariant 1), so a
    transition INCOME -> BOTH or EXPENSE -> BOTH is treated identically
    to changing away from the old type for floor purposes.
    """
    if new_type == category.type:
        return

    counts = await _floor_counts_for_org(db, org_id=org_id)

    # Whether the OLD type still satisfies the floor under the new type.
    # INCOME -> EXPENSE / BOTH: the OLD INCOME masters count drops by 1.
    # INCOME -> INCOME (no-op already returned above). BOTH -> EXPENSE /
    # INCOME: BOTH never contributed to either floor, so no change.
    old_type_loses_one = category.type in (CategoryType.INCOME, CategoryType.EXPENSE)
    new_type_keeps_old_floor = (
        category.type == new_type
        # An INCOME master changing to BOTH no longer satisfies the
        # INCOME floor. Same for EXPENSE -> BOTH.
    )

    if not old_type_loses_one or new_type_keeps_old_floor:
        return

    if category.parent_id is None:
        # Master type change.
        if category.type == CategoryType.INCOME:
            if counts["income_masters"] <= 1:
                raise ConflictError(
                    f"floor_violation::master::{category.type.value}"
                )
            # Cascade: children would no longer count toward income_subs.
            child_count = await db.scalar(
                select(func.count())
                .select_from(Category)
                .where(
                    Category.org_id == org_id,
                    Category.parent_id == category.id,
                )
            ) or 0
            if counts["income_subs"] - child_count < 1:
                raise ConflictError(
                    f"floor_violation::subcategory::{category.type.value}"
                )
        elif category.type == CategoryType.EXPENSE:
            if counts["expense_masters"] <= 1:
                raise ConflictError(
                    f"floor_violation::master::{category.type.value}"
                )
            child_count = await db.scalar(
                select(func.count())
                .select_from(Category)
                .where(
                    Category.org_id == org_id,
                    Category.parent_id == category.id,
                )
            ) or 0
            if counts["expense_subs"] - child_count < 1:
                raise ConflictError(
                    f"floor_violation::subcategory::{category.type.value}"
                )
        return

    # Subcategory type change. The subcategory's master.type still drives
    # the floor, but if the sub diverges from its master's type the row
    # no longer "matches" healthy state. The router rejects mismatched
    # sub-type changes upstream (line ~305 of routers/categories.py), so
    # this branch is defensive: when the sub IS converging to a new
    # parent type via a future move, we still want to refuse if the
    # convergence drops the floor for the OLD inherited type.
    master = await db.scalar(
        select(Category).where(
            Category.id == category.parent_id,
            Category.org_id == org_id,
        )
    )
    if master is None:
        return
    if master.type == CategoryType.INCOME and new_type != CategoryType.INCOME:
        if counts["income_subs"] <= 1:
            raise ConflictError("floor_violation::subcategory::income")
    elif master.type == CategoryType.EXPENSE and new_type != CategoryType.EXPENSE:
        if counts["expense_subs"] <= 1:
            raise ConflictError("floor_violation::subcategory::expense")


def _parse_floor_violation_detail(detail: str) -> dict:
    """Parse the ``floor_violation::scope::type`` ConflictError encoding."""
    parts = detail.split("::", 2)
    if len(parts) < 3:
        return {"detail": "floor_violation"}
    return _floor_violation_detail(parts[1], parts[2])


# --- Move -------------------------------------------------------------------


async def _resolve_for_move(
    db: AsyncSession, *, org_id: int, subcategory_id: int, target_parent_id: int,
) -> tuple[Category, Category, Category]:
    """Load the subcategory, its current master, and the target master.

    Validates: subcategory is a subcategory (parent_id IS NOT NULL),
    target is a master (parent_id IS NULL), both belong to org_id, types
    are compatible (the subcategory's type must match the target's
    type (child.type == master.type invariant), no name collision under
    the target.

    Raises ``NotFoundError``, ``ValidationError``, or ``ConflictError``.
    Returns ``(subcategory, source_master, target_master)``.
    """
    sub = await db.scalar(
        select(Category).where(
            Category.id == subcategory_id, Category.org_id == org_id,
        )
    )
    if sub is None:
        raise NotFoundError("Category")
    if sub.parent_id is None:
        raise ValidationError(
            "Cannot move a master category. Only subcategories can be moved."
        )

    target = await db.scalar(
        select(Category).where(
            Category.id == target_parent_id, Category.org_id == org_id,
        )
    )
    if target is None:
        raise NotFoundError("Target category")
    if target.parent_id is not None:
        raise ValidationError(
            "Move target must be a master category (top-level)."
        )

    if target.id == sub.parent_id:
        raise ValidationError(
            "Subcategory is already under this master; the move is a no-op."
        )

    # Type compatibility: child.type must equal master.type.
    if sub.type != target.type:
        raise ValidationError(
            f"type_mismatch: source subcategory is {sub.type.value}, "
            f"target master is {target.type.value}."
        )

    source_master = await db.scalar(
        select(Category).where(
            Category.id == sub.parent_id, Category.org_id == org_id,
        )
    )
    if source_master is None:
        # The subcategory's parent has been deleted out from under it.
        # Treat as not-found; the row is in a degenerate state and the
        # user should file a different ticket.
        raise NotFoundError("Source master")

    # Cross-master subcategory name collision (section 4.5).
    target_normalized = normalize_category_name(sub.name)
    siblings = (await db.scalars(
        select(Category).where(
            Category.parent_id == target.id,
            Category.org_id == org_id,
            Category.id != sub.id,
        )
    )).all()
    for sibling in siblings:
        if normalize_category_name(sibling.name) == target_normalized:
            raise ConflictError(
                f"name_collision::{target.id}::{sibling.id}::"
                f"{sibling.name}::{target_normalized}"
            )

    return sub, source_master, target


async def _budget_actuals_shifted(
    db: AsyncSession, *, org_id: int, source_master_id: int, target_master_id: int,
    sub_id: int,
) -> bool:
    """True if at least one current-period Budget row on either master
    has actuals attribution that changes due to the move.

    A move shifts attribution iff:
    - the source master has a Budget row in any period whose actuals
      include rows from ``sub_id``, OR
    - the target master has a Budget row in the same period.

    For the C0 contract we use a coarse approximation: actuals are
    "shifted" iff the moving subcategory has any transactions in any
    open billing period AND either master has a Budget row covering
    that period. We simplify to: any transaction on the sub AND a
    Budget exists for either master (any period). That keeps the
    side-effect surface honest without joining against billing
    periods, which the tests don't require.
    """
    has_tx = await db.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.org_id == org_id,
            Transaction.category_id == sub_id,
        )
    ) or 0
    if not has_tx:
        return False
    has_budget = await db.scalar(
        select(func.count())
        .select_from(Budget)
        .where(
            Budget.org_id == org_id,
            Budget.category_id.in_([source_master_id, target_master_id]),
        )
    ) or 0
    return has_budget > 0


async def _move_result_for(
    db: AsyncSession, *, org_id: int, sub: Category, source_master: Category,
    target: Category,
) -> CategoryMoveResult:
    """Compute the post-move (or pre-move, identical because the move is
    live-reference) ``CategoryMoveResult`` payload.
    """
    tx_count, rec_count, fpi_count = await _count_dependents(
        db, org_id=org_id, category_id=sub.id,
    )
    shifted = await _budget_actuals_shifted(
        db, org_id=org_id,
        source_master_id=source_master.id,
        target_master_id=target.id,
        sub_id=sub.id,
    )
    return CategoryMoveResult(
        category_id=sub.id,
        source_master_id=source_master.id,
        target_master_id=target.id,
        affected_transaction_count=tx_count,
        affected_recurring_count=rec_count,
        affected_forecast_item_count=fpi_count,
        budget_actuals_shifted=shifted,
    )


async def preview_move(
    db: AsyncSession,
    *,
    org_id: int,
    subcategory_id: int,
    target_parent_id: int,
) -> CategoryMoveResult:
    """Read-only move preview (section 4.1).

    Issues SELECTs only. Does NOT write to ``categories``,
    ``audit_events``, or any dependent table. Does NOT log
    events (the preview is a UX helper, not a business event).
    """
    sub, source_master, target = await _resolve_for_move(
        db, org_id=org_id,
        subcategory_id=subcategory_id,
        target_parent_id=target_parent_id,
    )
    return await _move_result_for(
        db, org_id=org_id, sub=sub, source_master=source_master, target=target,
    )


async def move_subcategory(
    db: AsyncSession,
    *,
    org_id: int,
    subcategory_id: int,
    target_parent_id: int,
    actor_user_id: int,
    actor_email: str,
    actor_org_name: str,
    ip_address: Optional[str],
) -> CategoryMoveResult:
    """Move ``subcategory_id`` under ``target_parent_id``.

    Live-reference write: only the ``categories`` row is updated, plus
    one audit row staged on the same session. Dependent rows are NOT
    touched. The router commits the session.
    """
    sub, source_master, target = await _resolve_for_move(
        db, org_id=org_id,
        subcategory_id=subcategory_id,
        target_parent_id=target_parent_id,
    )

    # Compute affected counts BEFORE the update so the audit detail and
    # the response body carry the correct figures (the move is
    # live-reference so the counts on the sub itself don't change, but
    # we read them now to keep one snapshot).
    result = await _move_result_for(
        db, org_id=org_id, sub=sub, source_master=source_master, target=target,
    )

    # Apply the move.
    sub.parent_id = target.id
    db.add(sub)

    audit_service.add_audit_event_to_session(
        db,
        event_type="category.moved",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=org_id,
        target_org_name=actor_org_name,
        ip_address=ip_address,
        outcome="success",
        detail={
            "category_id": sub.id,
            "name": sub.name,
            "source_master_id": source_master.id,
            "source_master_name": source_master.name,
            "target_master_id": target.id,
            "target_master_name": target.name,
            "affected_transaction_count": result.affected_transaction_count,
            "affected_recurring_count": result.affected_recurring_count,
            "affected_forecast_item_count": result.affected_forecast_item_count,
            "budget_actuals_shifted": result.budget_actuals_shifted,
        },
    )

    logger.info(
        "category.moved",
        extra={
            "category_id": sub.id,
            "source_master_id": source_master.id,
            "target_master_id": target.id,
            "affected_transaction_count": result.affected_transaction_count,
        },
    )

    return result


async def batch_move_subcategories(
    db: AsyncSession,
    *,
    org_id: int,
    moves: list[BatchMoveItem],
    actor_user_id: int,
    actor_email: str,
    actor_org_name: str,
    ip_address: Optional[str],
) -> BatchMoveResult:
    """Atomic batch move (section 3.C).

    All moves succeed or none do. The transaction boundary is owned by
    ``async with db.begin():``; the service does NOT call
    ``await db.commit()`` inside the block (the context manager owns the
    commit/rollback decision).

    Pre-flight validation is done BEFORE opening the transaction so the
    expensive UPDATE phase only runs once we know everything is valid.
    Pre-flight raises domain exceptions which the router maps to HTTP
    statuses; if pre-flight passes the writes happen inside one
    ``db.begin()`` block.
    """
    if not moves:
        raise ValidationError("No moves provided")

    # Pre-flight: resolve every move, collecting per-move data and the
    # subset of validations that can be done without writes. This is the
    # SAME validation ``_resolve_for_move`` performs, but we batch it so
    # all 422/400/404/409 errors fail fast before any UPDATE.
    #
    # We capture every value the WRITE phase needs as plain ints/strs so
    # we can release the read-side autobegin before opening db.begin(),
    # without later attribute access reattaching to the dropped txn.
    resolved_ids: list[tuple[int, int]] = []  # (sub_id, target_id)
    per_move_results: list[CategoryMoveResult] = []
    seen_targets_by_normalized_name: dict[tuple[int, str], int] = {}
    for move in moves:
        sub, source_master, target = await _resolve_for_move(
            db, org_id=org_id,
            subcategory_id=move.subcategory_id,
            target_parent_id=move.target_parent_id,
        )
        # Cross-batch collision: two moves can't both land at the same
        # target with the same normalized name even if neither
        # individually collides with an existing sibling.
        key = (target.id, normalize_category_name(sub.name))
        if key in seen_targets_by_normalized_name:
            raise ConflictError(
                f"name_collision::{target.id}::"
                f"{seen_targets_by_normalized_name[key]}::"
                f"{sub.name}::{key[1]}"
            )
        seen_targets_by_normalized_name[key] = sub.id
        resolved_ids.append((sub.id, target.id))

        result = await _move_result_for(
            db, org_id=org_id, sub=sub,
            source_master=source_master, target=target,
        )
        per_move_results.append(result)

    # Release any read-side autobegin so ``db.begin()`` below can own
    # the transaction boundary cleanly. Pre-flight is read-only; nothing
    # to commit, nothing to roll back semantically.
    await db.rollback()

    # Now write inside a single transaction boundary. Per spec 3.C, no
    # manual commit inside this block.
    async with db.begin():
        for sub_id, target_id in resolved_ids:
            await db.execute(
                update(Category)
                .where(
                    Category.id == sub_id,
                    Category.org_id == org_id,
                )
                .values(parent_id=target_id)
            )

        audit_service.add_audit_event_to_session(
            db,
            event_type="category.batch_moved",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=org_id,
            target_org_name=actor_org_name,
            ip_address=ip_address,
            outcome="success",
            detail={
                "moves": [
                    {
                        "category_id": r.category_id,
                        "source_master_id": r.source_master_id,
                        "target_master_id": r.target_master_id,
                        "affected_transaction_count": r.affected_transaction_count,
                        "affected_recurring_count": r.affected_recurring_count,
                        "affected_forecast_item_count": r.affected_forecast_item_count,
                    }
                    for r in per_move_results
                ],
                "total_subcategories": len(per_move_results),
            },
        )
        # No await db.commit(); db.begin() context manager owns the
        # boundary per section 3.C.

    logger.info(
        "category.batch_moved",
        extra={
            "total_subcategories": len(per_move_results),
        },
    )

    return BatchMoveResult(moves=per_move_results)


# --- Delete with migration (or without dependents) -------------------------


def _check_target_compatibility_for_delete(
    *,
    source: Category,
    target: Category,
    breakdown: _DependentBreakdown,
) -> None:
    """Validate the migration target's type against the source's
    dependent-row breakdown (section 4.6).

    Raises ``ValidationError`` with a structured detail whose first
    token is ``type_mismatch::`` so the router can build the response
    body. (We use a poor-person's structured-error encoding inside the
    exception's detail string; the router parses on `::`.)
    """
    src_type = source.type
    tgt_type = target.type

    if src_type != CategoryType.BOTH:
        # Standard rule: INCOME source -> INCOME or BOTH; EXPENSE source
        # -> EXPENSE or BOTH.
        if src_type == CategoryType.INCOME and tgt_type == CategoryType.EXPENSE:
            raise ValidationError(
                f"type_mismatch::{src_type.value}::{tgt_type.value}::"
                f"{breakdown.income_count}::{breakdown.expense_count}"
            )
        if src_type == CategoryType.EXPENSE and tgt_type == CategoryType.INCOME:
            raise ValidationError(
                f"type_mismatch::{src_type.value}::{tgt_type.value}::"
                f"{breakdown.income_count}::{breakdown.expense_count}"
            )
        return

    # BOTH-source: dispatch on the dependent-row breakdown.
    income_only = breakdown.income_count > 0 and breakdown.expense_count == 0
    expense_only = breakdown.expense_count > 0 and breakdown.income_count == 0
    mixed = breakdown.income_count > 0 and breakdown.expense_count > 0

    if income_only and tgt_type == CategoryType.EXPENSE:
        raise ValidationError(
            f"type_mismatch::{src_type.value}::{tgt_type.value}::"
            f"{breakdown.income_count}::{breakdown.expense_count}"
        )
    if expense_only and tgt_type == CategoryType.INCOME:
        raise ValidationError(
            f"type_mismatch::{src_type.value}::{tgt_type.value}::"
            f"{breakdown.income_count}::{breakdown.expense_count}"
        )
    if mixed and tgt_type != CategoryType.BOTH:
        raise ValidationError(
            f"type_mismatch::{src_type.value}::{tgt_type.value}::"
            f"{breakdown.income_count}::{breakdown.expense_count}"
        )


def _partition_rules_for_migration(
    source_rules: list[CategoryRule], *, target_tokens: set[str],
) -> tuple[list[CategoryRule], list[CategoryRule]]:
    """Partition a source category's rules for delete-with-migration.

    ``category_rules`` is unique per org on ``normalized_token``. When a
    source rule's token is already owned by the target, the target is the
    surviving category: its rule wins and the source's is dropped. All other
    source rules re-point to the target.

    Returns ``(to_migrate, to_drop)``. ``target_tokens`` is the set of
    tokens the target already owns; it is treated as authoritative.
    """
    to_migrate: list[CategoryRule] = []
    to_drop: list[CategoryRule] = []
    seen = set(target_tokens)
    for rule in source_rules:
        if rule.normalized_token in seen:
            to_drop.append(rule)
        else:
            to_migrate.append(rule)
            seen.add(rule.normalized_token)
    return to_migrate, to_drop


@dataclass
class CategoryDeletePlan:
    """What :func:`delete_category_with_migration` does, decided read-only
    (TBD-666): the agent preview renders this plan and the delete applies it.
    ``target`` is ``None`` on the no-dependents path, where every source rule
    is dropped and nothing migrates."""

    cat: Category
    breakdown: _DependentBreakdown
    target: Optional[Category] = None
    item_moves: list[ForecastPlanItem] = field(default_factory=list)
    # (source item, the target's item it folds into)
    item_merges: list[tuple[ForecastPlanItem, ForecastPlanItem]] = field(default_factory=list)
    rules_to_migrate: list[CategoryRule] = field(default_factory=list)
    rules_to_drop: list[CategoryRule] = field(default_factory=list)


async def plan_category_delete(
    db: AsyncSession,
    *,
    org_id: int,
    category_id: int,
    target_category_id: Optional[int],
) -> CategoryDeletePlan:
    """The guards of :func:`delete_category_with_migration`, in its order,
    and the rows it migrates or drops. Issues SELECTs only.

    Order of guards (each fires before the next):

    1. Category must exist (404).
    2. Master-with-children: 409 has_children (section 4.7).
    3. Last-in-type: 409 (Invariant 4).
    4. Dependent row count drives the migration-target requirement:
       - has dependents AND no target: 422 migration_target_required.
       - has dependents AND target supplied: validate target exists,
         is in org, is not the source, is not a descendant; 400 on
         failure. Then check type compatibility (section 4.6).
       - no dependents: target is ignored if supplied; falls through
         to 204.
    """
    cat = await db.scalar(
        select(Category).where(
            Category.id == category_id, Category.org_id == org_id,
        )
    )
    if cat is None:
        raise NotFoundError("Category")

    # Master-with-children guard (section 4.7); fires BEFORE last-in-type and
    # BEFORE dependent-row check.
    if cat.parent_id is None:
        children = (await db.scalars(
            select(Category).where(
                Category.parent_id == cat.id, Category.org_id == org_id,
            )
        )).all()
        if children:
            child_payload = ":".join(
                f"{c.id}|{c.name}" for c in children
            )
            raise ConflictError(f"has_children::{child_payload}")

    # Last-in-type (Invariant 4).
    await assert_min_floor_after_delete(db, org_id=org_id, category=cat)

    # Dependent-row breakdown.
    breakdown = await _dependent_breakdown(
        db, org_id=org_id, category_id=cat.id,
    )

    source_rules = list((await db.scalars(
        select(CategoryRule).where(CategoryRule.category_id == cat.id)
    )).all())
    if breakdown.is_empty:
        # No dependents: 204 path. Migration target ignored.
        return CategoryDeletePlan(cat=cat, breakdown=breakdown, rules_to_drop=source_rules)

    # Dependents present. Migration target required.
    if target_category_id is None:
        raise ValidationError(
            f"migration_target_required::{breakdown.transaction_count}::"
            f"{breakdown.recurring_count}::{breakdown.forecast_item_count}::"
            f"{breakdown.plan_link_count}"
        )

    if target_category_id == cat.id:
        raise ValidationError("Migration target cannot equal the source category.")

    target = await db.scalar(
        select(Category).where(
            Category.id == target_category_id, Category.org_id == org_id,
        )
    )
    if target is None:
        raise ValidationError("Migration target not found in this org.")

    # Descendant guard. Two-level depth means the only way for `target`
    # to be a descendant of `cat` is if `target.parent_id == cat.id`.
    if target.parent_id == cat.id:
        raise ValidationError(
            "Migration target cannot be a descendant of the category being deleted."
        )

    # Type compatibility (section 4.6).
    _check_target_compatibility_for_delete(
        source=cat, target=target, breakdown=breakdown,
    )

    plan = CategoryDeletePlan(cat=cat, breakdown=breakdown, target=target)
    # Re-point source items that don't collide; for those that do, the
    # source's planned_amount sums into the target's existing item and the
    # source item is dropped. Both are unique per (plan, type), so the
    # mapping is 1:1. Skipped when the source has no forecast items (the
    # common transaction/recurring-only delete).
    if breakdown.forecast_item_count:
        target_items_by_key = {
            (it.plan_id, it.type): it
            for it in (await db.scalars(
                select(ForecastPlanItem).where(
                    ForecastPlanItem.org_id == org_id,
                    ForecastPlanItem.category_id == target.id,
                )
            )).all()
        }
        for item in await db.scalars(
            select(ForecastPlanItem).where(
                ForecastPlanItem.org_id == org_id,
                ForecastPlanItem.category_id == cat.id,
            )
        ):
            existing = target_items_by_key.get((item.plan_id, item.type))
            if existing is None:
                plan.item_moves.append(item)
            else:
                plan.item_merges.append((item, existing))

    # ``category_rules`` is unique per org on ``normalized_token`` (see
    # uq_category_rules_org_token). For any source rule whose token the
    # target already owns, the target is the surviving category.
    target_tokens = set((await db.scalars(
        select(CategoryRule.normalized_token).where(
            CategoryRule.category_id == target.id,
        )
    )).all())
    plan.rules_to_migrate, plan.rules_to_drop = _partition_rules_for_migration(
        source_rules, target_tokens=target_tokens,
    )
    return plan


async def delete_category_with_migration(
    db: AsyncSession,
    *,
    org_id: int,
    category_id: int,
    target_category_id: Optional[int],
    actor_user_id: int,
    actor_email: str,
    actor_org_name: str,
    ip_address: Optional[str],
) -> tuple[CategoryDeleteResult, bool]:
    """Delete ``category_id`` with optional migration target.

    Returns ``(result, had_dependents)``. The caller (router) uses
    ``had_dependents`` to choose the response shape:
    - True: 200 with ``CategoryDeleteResult`` body.
    - False: 204 with no body.

    The guards and the rows touched are :func:`plan_category_delete`.
    """
    plan = await plan_category_delete(
        db, org_id=org_id, category_id=category_id, target_category_id=target_category_id,
    )
    cat, target = plan.cat, plan.target
    if target is None:
        return await _delete_category_no_dependents(
            db, cat=cat, org_id=org_id,
            actor_user_id=actor_user_id, actor_email=actor_email,
            actor_org_name=actor_org_name,
            ip_address=ip_address,
        ), False

    # Execute the migration + delete in one txn boundary OWNED BY THE
    # CALLER. The router calls ``await db.commit()`` once after the
    # service returns. We do not open a nested ``db.begin()`` here
    # because the caller's session is already inside the request-scoped
    # transactional context; nesting would over-restrict.

    # Plans, then templates, then their rows, as every series write
    # (``lock_templates``): the updates below touch all three.
    await lock_plans(db, org_id)
    await lock_templates(db, org_id, await db.scalars(
        select(RecurringTransaction.id).where(
            RecurringTransaction.org_id == org_id,
            RecurringTransaction.category_id == cat.id,
        )
    ))
    tx_updated = await db.execute(
        update(Transaction)
        .where(
            Transaction.org_id == org_id,
            Transaction.category_id == cat.id,
        )
        # As ``SERIES_INDEX``: lock no row of another category on the way.
        .with_hint("FORCE INDEX (ix_transactions_category)", dialect_name="mysql")
        .values(category_id=target.id)
    )
    rec_updated = await db.execute(
        update(RecurringTransaction)
        .where(
            RecurringTransaction.org_id == org_id,
            RecurringTransaction.category_id == cat.id,
        )
        .values(category_id=target.id)
    )
    # TBD-601: plans and their goals follow the category, as transactions do.
    migrated_plan_links = 0
    for model in (Scenario, PlanGoal):
        res = await db.execute(
            update(model)
            .where(model.org_id == org_id, model.category_id == cat.id)
            .values(category_id=target.id)
        )
        migrated_plan_links += res.rowcount or 0
    # Forecast plan items carry a unique constraint on
    # (plan_id, category_id, type) (uq_forecast_item_plan_cat_type), so a
    # blind FK rewrite collides whenever the target already owns an item for
    # the same plan+type: those fold into the target's item (see the plan).
    for item in plan.item_moves:
        item.category_id = target.id
    for item, existing in plan.item_merges:
        existing.planned_amount += item.planned_amount
        await db.delete(item)

    # Re-point the source's learned auto-categorization rules to the target
    # so removing a category does not silently drop its learning state; a
    # rule whose token the target already owns is dropped (see the plan).
    # This runs in the same transaction as the migration above.
    for rule in plan.rules_to_migrate:
        rule.category_id = target.id
    for rule in plan.rules_to_drop:
        # Collision: target already has a rule for this token; keep it,
        # drop the source's duplicate.
        await db.delete(rule)
    migrated_rules = len(plan.rules_to_migrate)
    dropped_rules = len(plan.rules_to_drop)
    await db.flush()

    # Delete the source's Budget row, if any (section 5: both delete paths
    # delete the source's Budget row to avoid orphans). Budgets are NOT
    # migrated to the target; this is intentional, pending a separate
    # decision on how to merge per-period budget rows across categories.
    await db.execute(
        delete(Budget).where(
            Budget.org_id == org_id,
            Budget.category_id == cat.id,
        )
    )

    # Delete the source category row. Not ``db.delete(cat)``: that loads
    # ``cat.transactions`` first, from a snapshot older than the lock waits
    # above, and then fails on a row that a series stop or delete has removed.
    await db.execute(
        delete(Category).where(Category.id == cat.id, Category.org_id == org_id)
    )

    migrated_tx = tx_updated.rowcount or 0
    migrated_rec = rec_updated.rowcount or 0
    migrated_fpi = len(plan.item_moves) + len(plan.item_merges)

    audit_service.add_audit_event_to_session(
        db,
        event_type="category.deleted",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=org_id,
        target_org_name=actor_org_name,
        ip_address=ip_address,
        outcome="success",
        detail={
            "category_id": cat.id,
            "name": cat.name,
            "type": cat.type.value,
            "is_master": cat.parent_id is None,
            "parent_id": cat.parent_id,
            "migration_target_id": target.id,
            "migrated_transaction_count": migrated_tx,
            "migrated_recurring_count": migrated_rec,
            "migrated_forecast_item_count": migrated_fpi,
            "migrated_plan_link_count": migrated_plan_links,
            "migrated_rule_count": migrated_rules,
            "deleted_rule_count": dropped_rules,
        },
    )

    logger.info(
        "category.deleted",
        extra={
            "category_id": cat.id,
            "migration_target_id": target.id,
            "migrated_transaction_count": migrated_tx,
            "migrated_recurring_count": migrated_rec,
            "migrated_forecast_item_count": migrated_fpi,
            "migrated_plan_link_count": migrated_plan_links,
            "migrated_rule_count": migrated_rules,
            "deleted_rule_count": dropped_rules,
        },
    )

    return CategoryDeleteResult(
        deleted_category_id=cat.id,
        migration_target_id=target.id,
        migrated_transaction_count=migrated_tx,
        migrated_recurring_count=migrated_rec,
        migrated_forecast_item_count=migrated_fpi,
        migrated_plan_link_count=migrated_plan_links,
        migrated_rule_count=migrated_rules,
        deleted_rule_count=dropped_rules,
    ), True


async def _delete_category_no_dependents(
    db: AsyncSession,
    *,
    cat: Category,
    org_id: int,
    actor_user_id: int,
    actor_email: str,
    actor_org_name: str,
    ip_address: Optional[str],
) -> CategoryDeleteResult:
    """No-dependents delete path. The 204 path."""
    rule_deleted = await db.execute(
        delete(CategoryRule).where(CategoryRule.category_id == cat.id)
    )
    await db.execute(
        delete(Budget).where(
            Budget.org_id == org_id, Budget.category_id == cat.id,
        )
    )
    await db.delete(cat)

    deleted_rules = rule_deleted.rowcount or 0

    audit_service.add_audit_event_to_session(
        db,
        event_type="category.deleted",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=org_id,
        target_org_name=actor_org_name,
        ip_address=ip_address,
        outcome="success",
        detail={
            "category_id": cat.id,
            "name": cat.name,
            "type": cat.type.value,
            "is_master": cat.parent_id is None,
            "parent_id": cat.parent_id,
            "migration_target_id": None,
            "migrated_transaction_count": 0,
            "migrated_recurring_count": 0,
            "migrated_forecast_item_count": 0,
            "deleted_rule_count": deleted_rules,
        },
    )

    logger.info(
        "category.deleted",
        extra={
            "category_id": cat.id,
            "migration_target_id": None,
            "migrated_transaction_count": 0,
        },
    )

    return CategoryDeleteResult(
        deleted_category_id=cat.id,
        migration_target_id=None,
        migrated_transaction_count=0,
        migrated_recurring_count=0,
        migrated_forecast_item_count=0,
        deleted_rule_count=deleted_rules,
    )
