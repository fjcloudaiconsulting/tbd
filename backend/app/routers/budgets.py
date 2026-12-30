import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.deps import get_current_user
from app.models.user import User
from app.schemas.budget import (
    BudgetBulkCreate,
    BudgetCreate,
    BudgetRebalanceRequest,
    BudgetResponse,
    BudgetUpdate,
    CopyBudgetsRequest,
)
from app.schemas.budget_draft import BudgetDraftResponse
from app.schemas.suggestion_base import BudgetSuggestionBase
from app.services import budget_draft_service, budget_service as svc, suggestion_base_service
from app.services.feature_gate import Feature
from app.services.feature_gate import require_feature as require_product_area

# Router-level product gate (TBD-197). An org that switched Budgets off in
# Settings → Planning tools gets a hard 404 on every handler, not a 403:
# the surface is meant to be invisible, and the frontend already hides the nav
# entry and replaces the page with a one-line notice.
#
# Aliased as ``require_product_area`` for consistency with the AI routers,
# which carry BOTH gating systems: ``app.auth.feature_deps.require_feature``
# (AI entitlements, takes a ``str``, 403s) is a different function with the
# same name, and a plain import of either rebinds the other at import time.
router = APIRouter(
    prefix="/api/v1/budgets",
    tags=["budgets"],
    dependencies=[Depends(require_product_area(Feature.BUDGETS))],
)


@router.get("", response_model=list[BudgetResponse])
async def list_budgets(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    period_start: datetime.date | None = Query(default=None),
):
    return await svc.list_budgets(db, current_user.org_id, period_start=period_start)


@router.get("/suggestion-base", response_model=BudgetSuggestionBase)
async def get_budget_suggestion_base(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    period_start: datetime.date | None = Query(default=None),
):
    """Calculated amounts for the open or next period, and its budgets. No AI, no writes."""
    return await suggestion_base_service.budget_base(db, current_user.org_id, period_start=period_start)


@router.post("", response_model=BudgetResponse, status_code=201)
async def create_budget(
    body: BudgetCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    period_start: datetime.date | None = Query(default=None),
):
    return await svc.create_budget(db, current_user.org_id, body, period_start=period_start)


@router.put("/{budget_id}", response_model=BudgetResponse)
async def update_budget(
    budget_id: int,
    body: BudgetUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await svc.update_budget(db, current_user.org_id, budget_id, body)


@router.post(
    "/from-forecast",
    response_model=list[BudgetResponse],
    # TBD-197 — the one CROSS-FEATURE handler on this router. It reads a
    # ForecastPlan, so it carries the Forecast gate IN ADDITION to the router's
    # Budgets gate; either opt-out closes it. Additional, never a replacement:
    # the router-level BUDGETS dep still covers this handler and the other
    # seven. Fenced by F8 (forecast off + budgets on → 404 here, 200 on the
    # list) and F8b (budgets off → 404 on both).
    dependencies=[Depends(require_product_area(Feature.FORECAST))],
)
async def create_from_forecast(
    period_start: datetime.date | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Seed a period's budgets from its finalized forecast plan.

    Copies expense forecast items into Budget rows for the same period.
    ``period_start`` defaults to the current period; pass a future
    period's start to seed the next period from its plan. Skips
    categories that already have a budget — idempotent on repeat
    calls. Returns the full budget list for that period."""
    return await svc.create_budgets_from_forecast(
        db, current_user.org_id, period_start=period_start
    )


@router.post("/copy-from-period", response_model=list[BudgetResponse])
async def copy_from_period(
    body: CopyBudgetsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Seed a target period's budgets from a source period's amounts.

    ``target_period_start`` defaults to the current period; pass a future
    period's start to copy the current period forward. Skips categories
    already budgeted in the target — idempotent. Returns the target
    period's full budget list."""
    return await svc.copy_budgets_from_period(
        db,
        current_user.org_id,
        source_period_start=body.source_period_start,
        target_period_start=body.target_period_start,
    )


@router.post("/draft-next", response_model=BudgetDraftResponse)
async def draft_next_period(
    period_start: datetime.date = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Draft budgets for a (next) period from recent months of spend.

    Projection-only (no LLM): each expense category with spend history
    gets a proposed amount equal to its trailing lookback average, skipping
    categories already budgeted in the target period. Advisory — the
    frontend applies accepted rows by CREATING budgets."""
    return await budget_draft_service.suggest_next_period_budget(
        db, current_user.org_id, period_start=period_start
    )


@router.post("/rebalance", response_model=list[BudgetResponse])
async def rebalance_budgets(
    body: BudgetRebalanceRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await svc.rebalance_budgets(db, current_user.org_id, body.items)


@router.delete("/{budget_id}", status_code=204)
async def delete_budget(
    budget_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await svc.delete_budget(db, current_user.org_id, budget_id)


# ── TBD-881 ───────────────────────────────────────────────────────────────
# One POST creates several budgets, all or nothing: an org member makes one
# bulk call (or one confirmation through the agent) instead of N single
# creates. Same gating as the other writes via the router-level product
# area and get_current_user.
@router.post("/bulk", response_model=list[BudgetResponse], status_code=201)
async def create_budgets_bulk(
    body: BudgetBulkCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await svc.create_budgets_bulk(db, current_user.org_id, body)
