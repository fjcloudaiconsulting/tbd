"""In-app agent routes: decisions on staged actions (TBD-577) and the
assistant chat turn (TBD-560): ``POST /api/v1/agent/chat`` on ``chat_router``,
streamed as server-sent events (``app.services.agent_chat``).

``POST /api/v1/agent/actions/{id}/confirm``, ``/cancel`` and ``/revert``, and
``GET /api/v1/agent/actions`` (the review list). Interactive sessions only: a
PAT can never confirm, and there is no model-facing confirm tool. Confirm takes
NO request body: the action runs with the arguments stored at preview time.
Confirm and cancel find the caller's actions by org and user, whichever channel
staged them: a sensitive action a connected agent staged runs only from here.
"""
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent import registry
from app.agent.browser_preview import browser_previews
from app.agent.registry import ToolError, wrap_untrusted
from app.auth.feature_deps import require_feature, require_meter_open
from app.auth.pat import require_interactive_session
from app.database import get_db
from app.deps import get_session_factory
from app._time import utcnow_naive
from app.models.agent_pending_action import (
    ActionChannel, ActionMode, ActionStatus, AgentPendingAction as Action,
)
from app.models.api_token import ApiToken
from app.models.user import User
from app.services import agent_chat as chat
from app.rate_limit import limiter
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides

# No ``from __future__ import annotations``: slowapi's wrapper carries its own
# ``__globals__``, so FastAPI could not resolve a string body annotation and
# would read ``body`` as a query parameter.

router = APIRouter(
    prefix="/api/v1/agent/actions",
    tags=["agent"],
    dependencies=[Depends(require_feature(registry.AGENT_FEATURE_KEY))],
)

_STATUS: dict[str, int] = {
    "action_not_found": 404,
    "action_expired": 410, "tool_retired": 410,
    "action_already_decided": 409, "action_in_progress": 409, "preview_stale": 409,
    "not_revertible": 409, "revert_drift": 409,
    "feature_not_entitled": 403, "feature_disabled": 403, "insufficient_role": 403,
    "scope_denied": 403,
    "invalid_arguments": 422, "no_change": 422, "unsupported_in_v1": 422,
    "payload_too_large": 413,
    "not_found": 404,
    "preview_rate_limited": 429, "too_many_pending_actions": 429,
    "confirm_rate_limited": 429, "auto_budget_exhausted": 429,
    "limits_unavailable": 503,
}


def _http(exc: ToolError) -> HTTPException:
    """``{"detail": {"code", "message", ...data}}``; an unmapped code is a 500."""
    return HTTPException(
        status_code=_STATUS.get(exc.code, 500),
        detail={"code": exc.code, "message": exc.detail, **exc.data},
    )


async def _decide(fn, db: AsyncSession, user: User, action_id: str) -> dict[str, Any]:
    try:
        return (await fn(
            db, user, action_id, channel="in_app", scope=None, api_token_id=None
        ))["data"]
    except ToolError as exc:
        raise _http(exc) from None


@router.post("/{action_id}/confirm", dependencies=[Depends(load_rate_limit_overrides)])
@limiter.shared_limit(dynamic_limit("agent.confirm", "30/minute"), scope="agent.confirm")
async def confirm(
    request: Request,
    action_id: str,
    user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    return await _decide(registry.confirm_action, db, user, action_id)


@router.post("/{action_id}/cancel", dependencies=[Depends(load_rate_limit_overrides)])
@limiter.shared_limit(dynamic_limit("agent.cancel", "30/minute"), scope="agent.cancel")
async def cancel(
    request: Request,
    action_id: str,
    user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    return await _decide(registry.cancel_action, db, user, action_id)


@router.post("/{action_id}/revert", dependencies=[Depends(load_rate_limit_overrides)])
@limiter.shared_limit(dynamic_limit("agent.revert", "10/minute"), scope="agent.revert")
async def revert(
    request: Request,
    action_id: str,
    user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """Stage the inverse of an executed write as a NEW pending action (TBD-589)."""
    try:
        return (await registry.revert_action(db, user, action_id))["data"]
    except ToolError as exc:
        raise _http(exc) from None


@router.get("")
async def list_actions(
    user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
    mode: Literal["confirm", "auto"] | None = None,
    status: Literal["pending", "executing", "done", "failed", "stale", "cancelled"] | None = None,
    channel: Literal["in_app", "mcp"] | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=10_000),
):
    """The caller's own actions (org and user), newest first. ``pending`` means
    live (same predicate as cancel and confirm); ``live`` says so per row."""
    now = utcnow_naive()
    stmt = select(Action).where(Action.org_id == user.org_id, Action.user_id == user.id)
    if mode is not None:
        stmt = stmt.where(Action.mode == ActionMode(mode))
    if status is not None:
        stmt = stmt.where(Action.status == ActionStatus(status))
        if status == "pending":
            stmt = stmt.where(Action.expires_at > now)
    if channel is not None:
        stmt = stmt.where(Action.channel == ActionChannel(channel))
    rows = (await db.scalars(
        stmt.order_by(Action.created_at.desc(), Action.id.desc()).limit(limit).offset(offset)
    )).all()
    # TBD-664: which of the user's own tokens staged an MCP row, by name.
    staged_by = {r.api_token_id for r in rows if r.api_token_id is not None}
    token_names = dict((await db.execute(
        select(ApiToken.id, ApiToken.name).where(
            ApiToken.id.in_(staged_by), ApiToken.created_by_user_id == user.id,
        )
    )).all()) if staged_by else {}
    previews = await browser_previews(db, user.org_id, [r.preview_json for r in rows])
    return {
        "items": [
            wrap_untrusted({
                "action_id": r.id, "tool": r.tool, "channel": r.channel.value,
                "risk": r.risk.value, "mode": r.mode.value, "status": r.status.value,
                "token_name": token_names.get(r.api_token_id),
                "preview": preview, "result": r.result_json, "error_code": r.error_code,
                "created_at": r.created_at.isoformat(), "expires_at": r.expires_at.isoformat(),
                "decided_at": r.decided_at.isoformat() if r.decided_at else None,
                "live": r.status == ActionStatus.PENDING and r.expires_at > now,
            })
            for r, preview in zip(rows, previews, strict=True)
        ],
        "limit": limit, "offset": offset,
    }


# ── assistant chat (TBD-560) ──────────────────────────────────────────────

chat_router = APIRouter(
    prefix="/api/v1/agent",
    tags=["agent"],
    dependencies=[
        Depends(require_feature(registry.AGENT_FEATURE_KEY)),
        Depends(require_meter_open(registry.AGENT_FEATURE_KEY, "assistant.turns")),
    ],
)

MAX_CHAT_MESSAGES = 40
MAX_CHAT_BYTES = 64 * 1024


class ChatMessage(BaseModel):
    """A prior turn. Text only: tool turns live inside one server-side turn
    (the stream never hands the browser call ids or full results), and the
    system prompt is server-side, so ``system`` and ``tool`` are 422."""

    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[ChatMessage] = Field(min_length=1, max_length=MAX_CHAT_MESSAGES)

    @model_validator(mode="after")
    def _shape(self) -> "ChatRequest":
        if sum(len(m.content.encode()) for m in self.messages) > MAX_CHAT_BYTES:
            raise ValueError(f"messages exceed {MAX_CHAT_BYTES} bytes")
        if any(not m.content.strip() for m in self.messages):
            raise ValueError("a message is blank")  # providers reject blank text
        if self.messages[-1].role != "user":
            raise ValueError("the last message must be a user message")
        return self


@chat_router.post("/chat", dependencies=[Depends(load_rate_limit_overrides)])
@limiter.limit(dynamic_limit("agent.chat", "20/minute"))
async def chat_turn(
    request: Request,
    body: ChatRequest,
    user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """One assistant turn, streamed as server-sent events. Refusals (busy,
    no provider, cap, plan limit, 413 ``message_too_long`` over 7,000 chars,
    413 ``input_budget_exceeded`` when the kept history plus the message cannot
    fit the plan's turn budget) are HTTP errors before the stream opens."""
    messages = [m.model_dump() for m in body.messages]
    # Before anything is taken or counted: no lock, no routing, no meter.
    if len(messages[-1]["content"]) > chat.MAX_MESSAGE_CHARS:
        raise HTTPException(413, detail={
            "code": "message_too_long", "limit_chars": chat.MAX_MESSAGE_CHARS,
        })
    tools = await chat.tool_schemas(db, user)
    nonce, trimmed, budget = await chat.preflight(db, user, messages, tools)
    return chat.TurnResponse(
        chat.stream_turn(
            session_factory, user.id, user.org_id, nonce, trimmed, tools,
            budget, len(trimmed) != len(messages),
        ),
        org_id=user.org_id, nonce=nonce,
    )
