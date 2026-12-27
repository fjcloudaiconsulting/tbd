"""LAI.3 — Smart Budget Rebalance router, and AI budget suggestions (TBD-882).

Endpoints: ``POST /api/v1/ai/budget/rebalance`` (described here) and
``POST /api/v1/ai/budget/suggest`` (see ``ai_suggest_service``).

Asks the LLM for category-level budget deltas via
``budget_rebalance_service.suggest_rebalance``. The response is a
SUGGESTION only — the frontend collects user accept/skip per row and
re-uses the existing ``PUT /api/v1/budgets/{id}`` endpoints to apply
the change.

Feature gate: ``ai.budget`` (user-facing 403). The dispatch substrate
also re-checks routing + caps internally; LLM failures are surfaced as
``status=llm_unavailable`` (HTTP 200) so the UI shows an empty state
instead of crashing.
"""
from __future__ import annotations

import logging
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.feature_deps import require_feature
from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.user import User
from app.rate_limit import get_client_ip, limiter, user_rate_limit_key
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides
from app.schemas.ai_suggest import BudgetSuggestResponse, SuggestRequest
from app.schemas.budget_rebalance import BudgetRebalanceResponse
from app.services import (
    ai_routing_service,
    ai_suggest_service,
    audit_service,
    budget_rebalance_service,
)
from app.services.ai_feature_map import ui_to_routing

# ⚠ ALIASED, not imported plain. ``app.auth.feature_deps.require_feature``
# (System 2 — AI entitlements, takes a ``str``, 403s) is already bound above at
# module scope; a bare ``from app.services.feature_gate import require_feature``
# would rebind that name and break the existing ``ai.budget`` dep at import
# time, silently.
from app.services.feature_gate import Feature
from app.services.feature_gate import require_feature as require_product_area
from app import logs

# Source the routing name from the canonical map so it can't drift from the
# entitlement/UI mapping (budget_rebalance_service exposes no ROUTING_KEY).
_ROUTING_KEY = ui_to_routing("budget")


logger = logging.getLogger(__name__)


# The Budgets product gate goes on the APIRouter CONSTRUCTOR, not beside the
# ``ai.budget`` dep on the route decorator. FastAPI solves constructor
# dependencies first, so an org that switched Budgets off gets a 404 rather
# than a 403 advertising an AI upsell for a product area it just turned off.
# This ALSO matters for a Pro org: ``ai.budget`` is True there, so without the
# product gate a Budgets-disabled Pro org could still reach this endpoint.
# Fenced by F6 (with ``ai.budget`` pinned False) and its F6c control.
router = APIRouter(
    prefix="/api/v1/ai/budget",
    tags=["ai-budget"],
    dependencies=[Depends(require_product_area(Feature.BUDGETS))],
)


@router.post(
    "/rebalance",
    response_model=BudgetRebalanceResponse,
    dependencies=[Depends(require_feature("ai.budget"))],
)
async def rebalance(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(
        get_session_factory
    ),
) -> BudgetRebalanceResponse:
    """Ask the AI for budget-rebalance suggestions for the current period.

    Always returns 200 with a typed ``status``:
      - ``ok`` + non-empty suggestions: render the diff modal.
      - ``ok`` + empty suggestions: LLM declined to suggest changes.
      - ``empty_no_budgets``: org has no current-period budgets.
      - ``empty_no_history``: no settled expense history in last 3mo.
      - ``llm_unavailable``: routing missing, cap exceeded, dispatch
        failed, or structured-output retry budget exhausted.

    Audit-logged with the structural outcome + suggestion count only;
    no prompt / completion content, no category names.
    """
    routing = await ai_routing_service.get_routing_for_feature(
        db, org_id=current_user.org_id, feature_name=_ROUTING_KEY
    )
    if routing is None:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail={
                "code": "ai_provider_not_configured",
                "message": "Configure an AI provider to use this feature.",
            },
        )

    response = await budget_rebalance_service.suggest_rebalance(
        db,
        org_id=current_user.org_id,
        session_factory=session_factory,
    )

    # Audit outcome distinguishes system failures from user-state
    # preconditions. ``empty_no_budgets`` and ``empty_no_history`` are
    # clean preconditions (the user just hasn't set up budgets / has
    # no recent expenses) — they shouldn't show up as failures in the
    # ops dashboard. Only ``llm_unavailable`` is a real failure.
    audit_outcome = (
        "failure" if response.status == "llm_unavailable" else "success"
    )

    await audit_service.record_audit_event(
        session_factory,
        event_type="ai.budget.rebalance.requested",
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        target_org_id=current_user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        outcome=audit_outcome,
        detail={
            "status": response.status,
            "suggestion_count": len(response.suggestions),
        },
    )

    return response


@router.post(
    "/suggest",
    response_model=BudgetSuggestResponse,
    dependencies=[Depends(require_feature("ai.budget")), Depends(load_rate_limit_overrides)],
)
# Per user: an organization on its own provider key with no cap set has no
# other limit on spending.
@limiter.limit(dynamic_limit("ai_budget.suggest", "20/hour"), key_func=user_rate_limit_key)
async def suggest(
    request: Request,
    body: SuggestRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> BudgetSuggestResponse:
    """Suggest budgets for the open or next period. Saves nothing.

    The amounts are calculated; the AI may adjust them, following an optional
    instruction. Without AI the calculated amounts come back with a
    ``fallback_reason``. The audit row carries no instruction and no reasons.
    """
    out = await ai_suggest_service.suggest_budgets(
        db, current_user.org_id, period_start=body.period_start,
        instruction=body.instruction, session_factory=session_factory,
    )
    await audit_service.record_audit_event(
        session_factory,
        event_type="ai.budget.suggest.requested",
        actor_user_id=current_user.id,
        actor_email=current_user.email,
        target_org_id=current_user.org_id,
        target_org_name=None,
        request_id=logs.CONTEXT.get({}).get("request_id"),
        ip_address=get_client_ip(request),
        # Nothing to suggest is the user's data, not a failure.
        outcome="success" if out.fallback_reason in (None, "nothing_to_suggest") else "failure",
        detail={
            "source": out.source,
            "fallback_reason": out.fallback_reason,
            "suggestion_count": len(out.suggestions),
            "instruction_present": body.instruction is not None,
        },
    )
    return out
