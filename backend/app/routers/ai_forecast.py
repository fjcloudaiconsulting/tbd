"""LAI.2 — AI-refined Smart Forecast endpoint.

Surface: ``POST /api/v1/ai/forecast/refine``. Opt-in refinement that
layers AI-detected seasonality + anomaly flags on top of the
deterministic forecast. Falls back to the baseline on any LLM failure
so the UI always renders something useful.

Gating:
- ``require_feature("ai.forecast")``, the same feature gate the AI
  tier catalog defines. Closed gate returns 403 ``feature_not_enabled``.
- No provider configured (no routing) is a precondition failure: the
  route returns 412 ``ai_provider_not_configured`` BEFORE running.
- Runtime AI failures (cap exceeded, structured-output exhausted,
  invalid schema) still surface as "fallback to baseline" with a typed
  reason in ``provenance.fallback_reason`` (HTTP 200), so the user still
  gets a usable forecast.

Audit: every call writes an ``ai.forecast.refine.invoked`` event with
the outcome (``success`` for AI-applied, ``failure`` for fallback) and
the provenance reason. We deliberately do not log the LLM's free-text
``summary`` because that could echo PII back through the audit log.
"""
from __future__ import annotations

import datetime
from typing import Optional

import logging
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.feature_deps import require_feature
from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.user import User
from app.rate_limit import get_client_ip, limiter, user_rate_limit_key
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides
from app.schemas.ai_forecast import (
    ForecastRefineEstimate,
    RefineForecastRequest,
    RefinedForecastResponse,
)
from app.schemas.ai_suggest import ForecastSuggestResponse, SuggestRequest
from app.services import ai_routing_service, ai_suggest_service, audit_service
from app.services.ai_forecast_refine_service import (
    ROUTING_KEY,
    estimate_refine,
    refine_forecast,
)
from app.services.ai_forecast_refine_token_estimate import Scope, _duration_band

# ⚠ ALIASED, not imported plain. ``app.auth.feature_deps.require_feature``
# (System 2 — AI entitlements, takes a ``str``, 403s) is already bound above at
# module scope; a bare ``from app.services.feature_gate import require_feature``
# would rebind that name and break the existing ``ai.forecast`` dep at import
# time, silently.
from app.services.feature_gate import Feature
from app.services.feature_gate import require_feature as require_product_area
from app import logs


logger = logging.getLogger(__name__)


# The Forecast product gate goes on the APIRouter CONSTRUCTOR. On this router
# the ``ai.forecast`` gate is a handler SIGNATURE parameter
# (``_gate: dict = Depends(require_feature("ai.forecast"))``), and FastAPI
# solves constructor dependencies before those — so an org that switched
# Forecast off gets a 404 rather than a 403 advertising an AI upsell for a
# product area it just turned off.
#
# It ALSO matters for a Pro org: ``ai.forecast`` is True there, so without the
# product gate a Forecast-disabled Pro org would still reach
# ``POST /api/v1/ai/forecast/refine`` (spec §11 records that deletion being
# proposed and rejected with evidence). Fenced by
# ``tests/routers/test_ai_forecast_product_gate.py`` — whose ORDERING row pins
# ``ai.forecast`` False, because with it True both dep placements answer 404
# and the ordering mutant survives.
router = APIRouter(
    prefix="/api/v1/ai/forecast",
    tags=["ai", "forecast"],
    dependencies=[Depends(require_product_area(Feature.FORECAST))],
)


@router.post("/refine", response_model=RefinedForecastResponse)
async def refine_forecast_endpoint(
    request: Request,
    body: RefineForecastRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(
        get_session_factory
    ),
    _gate: dict = Depends(require_feature("ai.forecast")),
):
    period_start_date: Optional[datetime.date] = None
    if body.period_start:
        try:
            period_start_date = datetime.date.fromisoformat(body.period_start)
        except ValueError:
            # Pydantic keeps period_start as a string for shape stability;
            # surface bad input as a 400 rather than letting the service
            # blow up on a malformed ISO date.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "invalid_period_start",
                    "message": "period_start must be ISO date YYYY-MM-DD",
                },
            )

    routing = await ai_routing_service.get_routing_for_feature(
        db, org_id=current_user.org_id, feature_name=ROUTING_KEY
    )
    if routing is None:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail={
                "code": "ai_provider_not_configured",
                "message": "Configure an AI provider to use this feature.",
            },
        )

    scope = Scope(body.scope)
    refined = await refine_forecast(
        db,
        org_id=current_user.org_id,
        session_factory=session_factory,
        period_start=period_start_date,
        timeframe_months=body.timeframe_months,
        scope=scope,
    )
    logger.info(
        "ai.forecast.refine.confirmed_params",
        extra={
            "org_id": current_user.org_id,
            "timeframe_months": body.timeframe_months,
            "scope": body.scope,
        },
    )

    # Audit AFTER the business operation. The audit row carries the
    # outcome (was AI applied? was it a fallback?) but never carries
    # the LLM's summary text, because that could echo user-typed
    # category names back through audit storage.
    #
    # Audit-outcome semantics: only real system failures map to
    # "failure". User-state preconditions (no routing configured, cap
    # exceeded, insufficient history, provider lacks structured
    # output) are clean "success" outcomes — the user got a usable
    # baseline back. The full fallback_reason is in `detail` for
    # forensic filtering. Same shape we landed on #370.
    fallback_reason = refined.provenance.fallback_reason or ""
    SYSTEM_FAILURE_REASONS = {
        "history_build_failed",
        "ai_structured_output_failed",
        "ai_response_invalid_schema",
    }
    if refined.provenance.ai_applied:
        outcome = "success"
    elif (
        fallback_reason in SYSTEM_FAILURE_REASONS
        or fallback_reason.startswith("ai_dispatch_failed")
    ):
        outcome = "failure"
    else:
        outcome = "success"

    detail = {
        "ai_applied": refined.provenance.ai_applied,
        "fallback_reason": refined.provenance.fallback_reason,
        "model": refined.provenance.model,
        "categories_adjusted": sum(
            1 for c in refined.categories if c.multiplier != 1.0
        ),
        "anomalies_flagged": len(refined.anomalies),
        "period_start": refined.period_start,
        "timeframe_months": body.timeframe_months,
        "scope": body.scope,
    }
    try:
        await audit_service.record_audit_event(
            session_factory,
            event_type="ai.forecast.refine.invoked",
            actor_user_id=current_user.id,
            actor_email=current_user.email,
            target_org_id=current_user.org_id,
            target_org_name=None,
            # Read the request_id from the log context so the
            # audit row correlates with the access log for this HTTP
            # call. Generating a fresh UUID here would orphan the row.
            request_id=logs.CONTEXT.get({}).get("request_id"),
            ip_address=get_client_ip(request),
            outcome=outcome,
            detail=detail,
        )
    except Exception as exc:  # pragma: no cover - audit failure must not break user flow
        logger.warning(
            "ai.forecast.refine.audit_failed",
            extra={
                "org_id": current_user.org_id,
                "error_class": type(exc).__name__,
            },
        )

    return refined


@router.post("/refine/estimate", response_model=ForecastRefineEstimate)
async def estimate_refine_endpoint(
    body: RefineForecastRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _gate: dict = Depends(require_feature("ai.forecast")),
):
    """No-LLM preflight estimate for the refine endpoint.

    Always returns 200. On any unexpected error returns a
    ``can_proceed=False`` estimate rather than surfacing a 5xx, so the
    UI always gets something to show. The 400 for a malformed
    ``period_start`` is raised before the estimate call and still
    propagates as a 400.
    """
    period_start_date: Optional[datetime.date] = None
    if body.period_start:
        try:
            period_start_date = datetime.date.fromisoformat(body.period_start)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "invalid_period_start",
                    "message": "period_start must be ISO date YYYY-MM-DD",
                },
            )

    try:
        return await estimate_refine(
            db,
            org_id=current_user.org_id,
            period_start=period_start_date,
            timeframe_months=body.timeframe_months,
            scope=Scope(body.scope),
        )
    except Exception as exc:
        logger.warning(
            "ai.forecast.refine.estimate_failed",
            extra={
                "org_id": current_user.org_id,
                "error_class": type(exc).__name__,
            },
        )
        return ForecastRefineEstimate(
            est_prompt_tokens=0,
            est_output_tokens=0,
            est_cost_cents=0,
            duration_band=_duration_band(Scope(body.scope)),
            can_proceed=False,
            reason="estimate_failed",
        )


@router.post(
    "/suggest",
    response_model=ForecastSuggestResponse,
    dependencies=[Depends(require_feature("ai.forecast")), Depends(load_rate_limit_overrides)],
)
# Per user: an organization on its own provider key with no cap set has no
# other limit on spending.
@limiter.limit(dynamic_limit("ai_forecast.suggest", "20/hour"), key_func=user_rate_limit_key)
async def suggest(
    request: Request,
    body: SuggestRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> ForecastSuggestResponse:
    """Suggest forecast plan items for the open or next period (TBD-884). Saves nothing.

    The amounts are calculated; the AI may adjust them, following an optional
    instruction. Without AI the calculated amounts come back with a
    ``fallback_reason``. The audit row carries no instruction and no reasons.
    """
    out = await ai_suggest_service.suggest_forecast(
        db, current_user.org_id, period_start=body.period_start,
        instruction=body.instruction, session_factory=session_factory,
    )
    await audit_service.record_audit_event(
        session_factory,
        event_type="ai.forecast.suggest.requested",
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
