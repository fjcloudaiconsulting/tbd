"""Preview-confirm engine for agent writes (TBD-577).

A write tool is never executed by the call that names it. ``propose`` runs the
tool's ``preview`` (built from service read paths, writes nothing), stores the
result as a pending action bound to the principal that asked, and hands the
diff back. ``confirm`` is the only path that executes: one conditional UPDATE
claims the row (so exactly one of any number of concurrent confirms proceeds),
the gates are re-run against the CURRENT world, the preview is recomputed from
the STORED args and must fingerprint identically (else the row goes ``stale``
and a fresh preview is returned), and only then does ``execute`` run. A row
that has left ``pending`` is never run again.

``agent:auto`` on a ``write`` tool over MCP stages and then calls the very same
``confirm`` in the same request. There is no second execute path.

A ``sensitive`` action (money, a create, a delete) is never confirmed over MCP
(TBD-664): the claim refuses it with ``requires_browser_confirmation`` and the
row stays pending. The in-app confirm finds the user's actions by org and user,
whatever channel staged them, so the person applies it from the app.

Every write bucket fails CLOSED: no store connection, or any store error, is
``limits_unavailable`` (503), never an unmetered write.

Known ceiling: services commit internally, so the re-preview and the execute
are two transactions (one for the multi-row tools, TBD-671). The window is
milliseconds and the REST routes these tools mirror are already
last-write-wins.
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import logging
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import rate_limit_db
from app._time import utcnow_naive
from app.agent import registry, statement_preview
from app.agent.browser_preview import browser_previews
from app.agent.registry import (
    AGENT_SCOPES, Preview, ToolContext, ToolError, ToolSpec,
)
from app.models.agent_pending_action import (
    ActionChannel, ActionMode, ActionRisk, ActionStatus, AgentPendingAction as Action,
)
from app.models.user import User
from app.rate_limit import limiter, user_rate_limit_key
from app.rate_limit_overrides import load_rate_limit_overrides
from app.services import audit_service

logger = logging.getLogger(__name__)

PENDING_TTL = timedelta(minutes=10)
MAX_ARGS_BYTES = 4 * 1024
MAX_PREVIEW_BYTES = 16 * 1024
MINUTE, HOUR, DAY = 60, 3600, 86_400

# Live (pending, unexpired) rows: per user, per org.
MAX_LIVE_USER, MAX_LIVE_ORG = 10, 50

# TBD-786: the bulk row classes a preview over MAX_PREVIEW_BYTES may show as a
# count, a sample and totals instead of every row: rows that move no money and
# carry no per-row decision. ``(entity, kind, field)``: kind ``update`` is a row
# changing only ``field``; ``delete`` and ``insert`` are whole rows. A deleted
# transaction is summarised only while pending (a settled one moves a balance).
# Everything else (balances, import counters and states, tags, budget deletes)
# is always listed in full. ``test_agent_honesty`` pins this set.
SUMMARY_CLASSES = frozenset({
    ("transactions", "update", "category_id"),
    ("recurring_transactions", "update", "category_id"),
    ("forecast_plan_items", "update", "category_id"),
    ("forecast_plan_items", "delete", None),
    ("category_rules", "update", "category_id"),
    ("category_rules", "delete", None),
    ("transactions", "update", "recurring_id"),
    ("transactions", "delete", None),
    ("categories", "insert", None),
    ("budgets", "insert", None),
    ("billing_periods", "insert", None),
    # TBD-667: a PENDING inserted transaction (generation's catch-up, a
    # transfer's legs) moves no balance; a settled one stays listed in full.
    ("transactions", "insert", None),
})
SUMMARY_SAMPLE = 5
TOTAL_FIELDS = ("amount", "planned_amount")


# ── helpers ───────────────────────────────────────────────────────────────

def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _principal(ctx: ToolContext, user_id: int) -> str:
    return f"tok:{ctx.api_token_id}" if ctx.channel == "mcp" else f"usr:{user_id}"


def _scope_gate(ctx: ToolContext, scope: str | None, *, decide: frozenset[str] = AGENT_SCOPES) -> None:
    """Confirm and cancel need a well-formed principal. Whether the token's
    scope still covers the STORED tool is gate 5, re-run after the claim."""
    if ctx.channel == "in_app":
        ok = scope is None
    elif ctx.channel == "mcp":
        ok = scope in decide and ctx.api_token_id is not None
    else:
        ok = False
    if not ok:
        raise ToolError("scope_denied", "not a valid agent principal")


async def _hit(key: str, limit: int, window: int, code: str) -> None:
    """Fixed-window counter in the limits DB (rate limits move to MySQL,
    INFRA-121). Fails closed."""
    try:
        n = await asyncio.to_thread(rate_limit_db.hit, key, window)
    except SQLAlchemyError:
        raise ToolError("limits_unavailable", "rate limiting is unavailable") from None
    if n > limit:
        raise ToolError(code, "limit reached, try again later")


# Gate 6 (TBD-561): every MCP tools/call, confirm and cancel draws one call
# from its TOKEN's bucket, after args validation and BEFORE the ``mcp.calls``
# admission, so a throttled harness never spends the org's plan meter.
CALLS_PER_MIN, CALLS_PER_DAY = 120, 2000


async def call_gate(channel: str, api_token_id: int | None, risk: str) -> None:
    """Gate 6. A no-op in-app (its bounds are the turn meter and the chat
    limits). Fails CLOSED for every risk when the limits DB is unavailable."""
    if channel != "mcp":
        return
    if api_token_id is None:
        raise ToolError("scope_denied", "agent token required")
    await _hit(f"agent:tok:{api_token_id}:calls:min", CALLS_PER_MIN, MINUTE, "token_rate_limited")
    await _hit(f"agent:tok:{api_token_id}:calls:day", CALLS_PER_DAY, DAY, "token_rate_limited")


def route_limits(endpoint: Any) -> list[Any]:
    """Every slowapi ``Limit`` on ``endpoint``: the static ones and the dynamic
    ones (iterating a group resolves its provider, overrides included)."""
    name = f"{endpoint.__module__}.{endpoint.__name__}"
    return [*limiter._route_limits.get(name, ()),
            *itertools.chain(*limiter._dynamic_route_limits.get(name, ()))]


async def route_gate(db: AsyncSession, user: User, spec: ToolSpec) -> None:
    """The mirrored route's own slowapi limit (``ToolSpec.route_limit``,
    TBD-669), which an in-process call never meets: drawn from the very bucket
    REST draws, so the agent is not a second allowance. As slowapi does it:
    the caller's overrides loaded now (``dynamic_limit`` then reads them), the
    route's key (per user) and its scope (the path, or a shared scope). Only
    the per-user limits: a per-address backstop has no address to key on here.
    Every channel. Fails CLOSED when the limits store is unavailable."""
    await load_rate_limit_overrides(user, async_sessionmaker(db.bind, expire_on_commit=False))
    for lim in route_limits(spec.route_limit):
        if lim.key_func is not user_rate_limit_key:
            continue
        args = [*filter(None, [limiter._key_prefix]), f"user:{user.id}", lim.scope or spec.mirrors_route[1]]
        try:
            ok = await asyncio.to_thread(limiter.limiter.hit, lim.limit, *args)
        except Exception:  # noqa: BLE001  (any storage failure: refuse, never skip)
            raise ToolError("limits_unavailable", "rate limiting is unavailable") from None
        if not ok:
            raise ToolError("route_rate_limited", f"limit reached ({lim.limit}), try again later")


def _preview_dict(pv: Preview) -> dict[str, Any]:
    # Round-trip through JSON so what is fingerprinted is what is stored.
    return json.loads(_canonical({
        "summary": pv.summary,
        "changes": [asdict(c) for c in pv.changes],
        "warnings": list(pv.warnings),
        "context": dict(pv.context),
    }))


def listed_in_full(pv: Preview, detail: str) -> Preview:
    """``pv``, or a refusal saying ``detail`` if it is over the cap: for a tool
    whose rows are each the person's to read, so never summarised."""
    if len(_canonical(_preview_dict(pv)).encode()) > MAX_PREVIEW_BYTES:
        raise ToolError("payload_too_large", detail)
    return pv


def _row_key(c: dict[str, Any]) -> tuple[str, str]:
    return c["entity"], _canonical(c["id"])


def _summary_class(rows: dict, key: tuple[str, str], deleted: set) -> tuple | None:
    """The allowlisted group a row's changes fall in, or None."""
    cs = rows[key]
    entity, id_ = cs[0]["entity"], cs[0]["id"]
    if isinstance(id_, str) and id_.startswith("new:"):
        cls = (entity, "insert", None)
        if entity == "transactions" and not any(
            c["field"] == "status" and c["after"] == "pending" for c in cs
        ):
            return None
    elif key in deleted:
        cls = (entity, "delete", None)
        if entity == "transactions" and not any(
            c["field"] == "status" and c["before"] == "pending" for c in cs
        ):
            return None
    elif len(cs) == 1:
        cls = (entity, "update", cs[0]["field"])
    else:
        return None
    if cls not in SUMMARY_CLASSES:
        return None
    return cls if cls[1] != "update" else (*cls, _canonical(cs[0]["before"]), _canonical(cs[0]["after"]))


def _totals(rows: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """Each money field's sum, with its currency. A field whose rows mix
    currencies or state none has no total: that sum means nothing."""
    out: dict[str, Any] = {}
    for f in TOTAL_FIELDS:
        vals = [c for cs in rows for c in cs if c["field"] == f]
        currencies = {c.get("currency") for c in vals}
        (cur,) = currencies if len(currencies) == 1 else (None,)
        if cur is None or out.get("currency", cur) != cur:  # one currency for the summary
            continue
        total = sum(Decimal(str(c["after"] if c["after"] is not None else c["before"])) for c in vals)
        out[f], out["currency"] = f"{total:.2f}", cur
    return out


def _summarised(preview: dict[str, Any], risk: str) -> dict[str, Any]:
    """``preview`` with each allowlisted group of more than SUMMARY_SAMPLE rows
    replaced by ``{entity, change, [field, before, after], count, sample,
    totals}``. The primary row stays in full and, for a revertible ``write``,
    so does every row of its table (a revert compares them)."""
    rows: dict[tuple, list] = {}
    for c in preview["changes"]:
        rows.setdefault(_row_key(c), []).append(c)
    stated = (preview["context"] or {}).get("deleted") or []
    deleted = {(d["entity"], _canonical(d["id"])) for d in stated if isinstance(d, dict)}
    primary = _row_key(preview["changes"][0]) if preview["changes"] else None
    groups: dict[tuple, list] = {}
    for key in rows:
        if key == primary or (risk == "write" and key[0] == primary[0]):
            continue
        cls = _summary_class(rows, key, deleted)
        if cls is not None:
            groups.setdefault(cls, []).append(key)
    summaries, hidden = [], set()
    for cls, keys in groups.items():
        if len(keys) <= SUMMARY_SAMPLE:
            continue
        sample = keys[:SUMMARY_SAMPLE]
        # A sampled row naming another new row of its class (a transfer leg's
        # partner) brings it along, so a sampled link never dangles.
        named = {("transactions", _canonical(c["after"])) for k in sample for c in rows[k]
                 if isinstance(c["after"], str) and c["after"].startswith("new:")}
        sample += [k for k in keys if k in named and k not in sample]
        hidden |= set(keys)
        summaries.append({
            "entity": cls[0], "change": cls[1],
            **({"field": cls[2], "before": rows[keys[0]][0]["before"], "after": rows[keys[0]][0]["after"]}
               if cls[1] == "update" else {}),
            "count": len(keys),
            "sample": [c for k in sample for c in rows[k]],
            "totals": _totals([rows[k] for k in keys]),
        })
    if not summaries:
        return preview
    context = dict(preview["context"])
    if stated:
        context["deleted"] = [d for d in stated if (d["entity"], _canonical(d["id"])) not in hidden]
    return {
        **preview, "context": context, "summaries": summaries,
        "changes": [c for c in preview["changes"] if _row_key(c) not in hidden],
    }


def _fingerprint(tool: str, args_json: dict[str, Any], preview: dict[str, Any]) -> str:
    changes = sorted(preview["changes"], key=_canonical)
    return _sha256(_canonical({"tool": tool, "args": args_json, "changes": changes}))


def statement_storage(preview: dict) -> dict:
    stored = statement_preview.pack(preview)
    if len(_canonical(stored).encode()) > MAX_PREVIEW_BYTES:
        raise ToolError("payload_too_large", "Too many rows to show in full. Finish importing in the app.")
    return stored


def _new_row(
    ctx: ToolContext, user_id: int, spec: ToolSpec, args_json: dict[str, Any],
    preview: dict[str, Any], mode: ActionMode, *, expires_at: datetime | None = None,
) -> Action:
    if len(_canonical(args_json).encode()) > MAX_ARGS_BYTES:
        raise ToolError("payload_too_large", "arguments exceed the size limit")
    # Statements are lossless. Other bulk tools can summarise eligible rows.
    # In both cases the fingerprint covers the complete original diff.
    stored = preview
    if spec.name == "imports_confirm":
        stored = statement_storage(preview)
    elif len(_canonical(preview).encode()) > MAX_PREVIEW_BYTES:
        stored = _summarised(preview, spec.risk)
    if len(_canonical(stored).encode()) > MAX_PREVIEW_BYTES:
        raise ToolError("payload_too_large", "preview exceeds the size limit")
    now = utcnow_naive()
    deadline = now + PENDING_TTL
    if expires_at is not None:
        deadline = min(deadline, expires_at)
        if deadline <= now:
            raise ToolError("action_expired")
    return Action(
        id=secrets.token_hex(16), org_id=ctx.org_id, user_id=user_id,
        channel=ActionChannel(ctx.channel), api_token_id=ctx.api_token_id, tool=spec.name,
        risk=ActionRisk(spec.risk), mode=mode, args_json=args_json,
        args_sha256=_sha256(_canonical(args_json)),
        fingerprint=_fingerprint(spec.name, args_json, preview), preview_json=stored,
        status=ActionStatus.PENDING, created_at=now, expires_at=deadline,
    )


async def _staged(db: AsyncSession, row: Action, channel: str) -> dict[str, Any]:
    p = row.preview_json
    # The browser reviews the full diff. MCP already pages through imports_preview.
    if channel == "mcp" and row.tool == "imports_confirm":
        p = {
            "summary": p["summary"], "warnings": p["warnings"],
            "row_count": p["context"]["row_count"], "skipped_count": p["context"]["skipped_count"],
        }
    elif channel == "in_app":
        [p] = await browser_previews(db, row.org_id, [p])
    return {
        **p, "action_id": row.id,
        "expires_at": row.expires_at.isoformat(), "requires_confirmation": True,
        # TBD-664: only the person, in the app, confirms a sensitive action.
        **({"requires_browser_confirmation": True} if row.risk == ActionRisk.SENSITIVE else {}),
    }


def _mine(ctx: ToolContext, user_id: int, action_id: str) -> list[Any]:
    """The row's owner. Over MCP: the staging token, NULL-safe (in-app rows
    carry none), so one token never decides another's action. In-app: the org
    and the user only (TBD-664), so the person can decide in the browser what
    their connected agents staged, which is the only way a sensitive one runs."""
    owner = [Action.id == action_id, Action.org_id == ctx.org_id, Action.user_id == user_id]
    if ctx.channel == "in_app":
        return owner
    return [
        *owner, Action.channel == ActionChannel(ctx.channel),
        Action.api_token_id.is_not_distinct_from(ctx.api_token_id),
    ]


def _browser_only(action_id: str) -> ToolError:
    return ToolError(
        "requires_browser_confirmation",
        "a sensitive action is confirmed by the person in the app, never by an agent",
        data={"action_id": action_id},
    )


async def _check_ceiling(ctx: ToolContext, user_id: int) -> None:
    now = utcnow_naive()
    live = select(func.count()).select_from(Action).where(
        Action.org_id == ctx.org_id, Action.status == ActionStatus.PENDING,
        Action.expires_at > now,
    )
    db = ctx.db
    # No separate per-principal ceiling: a principal's rows are a subset of its
    # user's and both limits are 10, so it could never fire first.
    if await db.scalar(live) >= MAX_LIVE_ORG:
        raise ToolError("too_many_pending_actions", "cancel or confirm pending actions first")
    if await db.scalar(live.where(Action.user_id == user_id)) >= MAX_LIVE_USER:
        raise ToolError("too_many_pending_actions", "cancel or confirm pending actions first")


def inverse_args(spec: ToolSpec, args_json: dict[str, Any], preview_json: dict[str, Any]) -> dict:
    """The args that restore a done write: the stored args with every field of
    the PRIMARY entity (``changes[0]``) put back to its ``before``. Derived
    changes (a learned rule) are not inverted; the revert's own preview
    re-discloses them. A preview whose ``context["not_revertible"]`` says why
    it cannot be inverted is refused with that reason."""
    # A tool whose preview says its inverse would not restore the derived rows
    # (TBD-665: a default-account switch clears another account's default).
    one_way = (preview_json.get("context") or {}).get("not_revertible")
    if one_way:
        raise ToolError("not_revertible", one_way, data={"reason": "one_way"})
    if spec.inverse is not None:
        return spec.inverse(args_json, preview_json)
    changes = preview_json["changes"]
    p = changes[0]
    restore = {
        c["field"]: registry.unwrap_untrusted(c["before"]) for c in changes
        if (c["entity"], c["id"]) == (p["entity"], p["id"])
    }
    if not restore.keys() <= spec.args.model_fields.keys():
        raise ToolError(
            "not_revertible", "this action cannot be inverted", data={"reason": "no_inverse"}
        )
    return {**args_json, **restore}


# ── propose ───────────────────────────────────────────────────────────────

async def propose(
    ctx: ToolContext, spec: ToolSpec, args: Any, *, scope: str | None, reverts: str | None = None,
) -> dict:
    """Stage ``spec`` with ``args``; for ``agent:auto`` on a ``write`` tool,
    then confirm it in this request. ``reverts`` (TBD-589) records the action
    this one undoes, in the preview's context."""
    db = ctx.db
    user_id, org_id = ctx.user.id, ctx.org_id
    if ctx.channel == "mcp" and ctx.api_token_id is None:
        raise ToolError("scope_denied", "agent token required")
    # Auto is keyed on channel AND scope AND risk: no JWT principal reaches it
    # and a sensitive tool never does.
    auto = ctx.auto and spec.risk == "write"
    p = _principal(ctx, user_id)

    if auto:  # BEFORE staging: an exhausted budget never degrades to a preview
        await _hit(f"agent:{p}:auto:day", 100, DAY, "auto_budget_exhausted")
        await _hit(f"agent:usr:{user_id}:auto:day", 200, DAY, "auto_budget_exhausted")
    await _hit(f"agent:{p}:preview:min", 20, MINUTE, "preview_rate_limited")
    await _hit(f"agent:{p}:preview:day", 200, DAY, "preview_rate_limited")
    if ctx.channel == "mcp":  # in-app, the principal bucket IS the per-user one
        await _hit(f"agent:usr:{user_id}:preview:day", 200, DAY, "preview_rate_limited")
    await _hit(f"agent:org:{org_id}:preview:day", 1000, DAY, "preview_rate_limited")
    await _check_ceiling(ctx, user_id)

    preview = await registry.call_mapped(spec.preview, ctx, args)
    pv = _preview_dict(preview)
    if reverts is not None:
        pv["context"]["reverts"] = reverts
    # keep only the fields the caller set, so a confirm never writes an omitted field as null
    row = _new_row(
        ctx, user_id, spec, args.model_dump(mode="json", exclude_unset=True), pv,
        ActionMode.AUTO if auto else ActionMode.CONFIRM, expires_at=preview.expires_at,
    )
    action_id = row.id
    staged = await _staged(db, row, ctx.channel)
    db.add(row)
    await db.commit()
    if not auto:
        return staged

    try:
        return await confirm(ctx, action_id, scope=scope)
    except ToolError:
        # Refused before the claim (a limit): never leave an auto row pending.
        # A claimed row is already failed/stale and this is a no-op for it.
        await db.rollback()
        await db.execute(
            update(Action).where(Action.id == action_id, Action.status == ActionStatus.PENDING)
            .values(status=ActionStatus.CANCELLED, decided_at=utcnow_naive())
        )
        await db.commit()
        raise


# ── confirm / cancel ──────────────────────────────────────────────────────

async def _explain_miss(ctx: ToolContext, user_id: int, action_id: str, *, confirming: bool = False) -> dict:
    """The conditional UPDATE matched nothing: say why. Ownership is part of the
    lookup, so an id that is not yours is indistinguishable from one that does
    not exist."""
    row = (await ctx.db.execute(
        select(Action).where(*_mine(ctx, user_id, action_id))
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None:
        raise ToolError("action_not_found")
    if row.status == ActionStatus.PENDING and row.expires_at <= utcnow_naive():
        raise ToolError("action_expired")
    if row.status == ActionStatus.PENDING and ctx.channel == "mcp" and row.risk == ActionRisk.SENSITIVE:
        raise _browser_only(row.id)  # left pending: the person can still confirm it in the app
    # A browser retry after a lost response must not reopen a consumed statement.
    if (confirming and ctx.channel == "in_app" and row.tool == "imports_confirm"
            and row.status == ActionStatus.DONE):
        return _done(action_id, row.preview_json, row.result_json)
    data = {"status": row.status.value, "result": row.result_json, "error_code": row.error_code}
    if row.status == ActionStatus.EXECUTING:
        raise ToolError("action_in_progress", data=data)
    raise ToolError("action_already_decided", data=data)


async def cancel(ctx: ToolContext, action_id: str, *, scope: str | None) -> dict:
    _scope_gate(ctx, scope, decide=frozenset({"agent:write", "agent:auto"}))
    user_id = ctx.user.id
    now = utcnow_naive()
    res = await ctx.db.execute(
        update(Action).where(
            *_mine(ctx, user_id, action_id), Action.status == ActionStatus.PENDING,
            Action.expires_at > now,
        ).values(status=ActionStatus.CANCELLED, decided_at=now)
    )
    await ctx.db.commit()
    if res.rowcount == 0:
        await _explain_miss(ctx, user_id, action_id)
    return {"action_id": action_id, "status": "cancelled"}


async def confirm(ctx: ToolContext, action_id: str, *, scope: str | None) -> dict:
    db = ctx.db
    # Read now: a rollback expires the ORM user and a lazy load would raise.
    user, user_id, email, org_id = ctx.user, ctx.user.id, ctx.user.email, ctx.org_id
    _scope_gate(ctx, scope)
    p = _principal(ctx, user_id)
    await _hit(f"agent:{p}:confirm", 30, HOUR, "confirm_rate_limited")

    # 1. Claim. ONE conditional UPDATE, committed: the WHERE is the lock.
    # TBD-664: an agent never claims a sensitive action. A model injected
    # through user text (a memo, a payee) could otherwise stage AND confirm a
    # money write over MCP; only the person's browser confirms it.
    now = utcnow_naive()
    browser_only = (Action.risk != ActionRisk.SENSITIVE,) if ctx.channel == "mcp" else ()
    res = await db.execute(
        update(Action).where(
            *_mine(ctx, user_id, action_id), Action.status == ActionStatus.PENDING,
            Action.expires_at > now, *browser_only,
        ).values(status=ActionStatus.EXECUTING, decided_at=now)
    )
    await db.commit()
    if res.rowcount == 0:
        return await _explain_miss(ctx, user_id, action_id, confirming=True)
    row = (await db.execute(
        select(Action).where(Action.id == action_id).execution_options(populate_existing=True)
    )).scalar_one()
    tool, args_json, preview_json = row.tool, row.args_json, row.preview_json
    fingerprint, args_sha, risk, mode = row.fingerprint, row.args_sha256, row.risk.value, row.mode
    token_id = row.api_token_id
    reverts = (preview_json.get("context") or {}).get("reverts")  # TBD-589: the action this undoes

    spec_now = registry.get_tool(tool)
    if ctx.channel == "mcp" and spec_now is not None and spec_now.risk == "sensitive":
        # The tool became sensitive after this row was staged as a write: the
        # claim is released, so the row is pending again for the person to
        # confirm in the app, exactly as the refusal says.
        await db.execute(
            update(Action).where(Action.id == action_id, Action.status == ActionStatus.EXECUTING)
            .values(status=ActionStatus.PENDING, decided_at=None)
        )
        await db.commit()
        raise _browser_only(action_id)

    status: ActionStatus = ActionStatus.FAILED
    error_code: str | None = "internal"
    result: dict | None = None
    raised: ToolError | None = None
    fresh: Action | None = None
    finished = False

    async def finish() -> None:
        # Known ceiling: if execute committed and THIS commit then fails, the row
        # reads failed/internal although the domain write happened (the audit row
        # and result are lost; the REST route it mirrors is last-write-wins).
        # Status, the one audit row and any fresh preview commit together.
        await db.execute(
            update(Action).where(Action.id == action_id, Action.status == ActionStatus.EXECUTING)
            .values(status=status, result_json=result, error_code=error_code)
        )
        audit = audit_service.add_audit_event_to_session(
            db, event_type="agent.action.executed", actor_user_id=user_id, actor_email=email,
            target_org_id=org_id, target_org_name=None,
            ip_address=None,
            outcome="success" if status == ActionStatus.DONE else "failure",
            detail={
                "action_id": action_id, "tool": tool, "channel": ctx.channel, "risk": risk,
                "mode": mode.value, "args_sha256": args_sha, "status": status.value,
                "error_code": error_code,
                **({"reverts": reverts} if reverts is not None else {}),
            },
        )
        audit.api_token_id = token_id
        if fresh is not None:
            db.add(fresh)
        await db.commit()

    try:
        try:
            spec = registry.get_tool(tool)
            if spec is None:
                raise ToolError("tool_retired", tool)
            await registry.check_gates(db, user, spec, ctx.channel, scope)
            try:
                args = spec.args.model_validate(args_json)
            except Exception:
                raise ToolError("invalid_arguments", "stored arguments no longer validate") from None
            preview = await registry.call_mapped(spec.preview, ctx, args)
            new_preview = _preview_dict(preview)
            if reverts is not None:
                new_preview["context"]["reverts"] = reverts
            if _fingerprint(tool, args_json, new_preview) != fingerprint:
                # The world moved since the preview: nothing runs. A fresh
                # preview replaces this row (exempt from the live ceiling: this
                # row has left pending, so the count does not grow).
                fresh = _new_row(
                    ctx, user_id, spec, args_json, new_preview, ActionMode.CONFIRM, expires_at=preview.expires_at,
                )
                status, error_code = ActionStatus.STALE, "preview_stale"
                raised = ToolError(
                    "preview_stale", "the data changed since the preview",
                    data=await _staged(db, fresh, ctx.channel),
                )
            else:
                out = await registry.call_mapped(spec.execute, ctx, args)
                result = json.loads(_canonical(out))
                status, error_code = ActionStatus.DONE, None
        except ToolError as exc:
            status, error_code, raised = ActionStatus.FAILED, exc.code, exc
            await db.rollback()
        except Exception:
            logger.exception("agent.action.failed", extra={"tool": tool, "org_id": org_id})
            await db.rollback()
            status, error_code = ActionStatus.FAILED, "internal"
            raised = ToolError("internal", "the action failed")
        await finish()
        finished = True
    finally:
        if not finished:  # an escape (cancellation, a failed commit): never leave it executing
            await db.rollback()
            status, error_code, result, fresh = ActionStatus.FAILED, "internal", None, None
            await finish()
    if raised is not None:
        raise raised
    return _done(action_id, preview_json, result)


def _done(action_id: str, preview_json: dict, result: dict | None) -> dict:
    preview_json = statement_preview.expand(preview_json)
    return {
        "action_id": action_id, "status": "done", "summary": preview_json["summary"],
        "changes": preview_json["changes"], "warnings": preview_json["warnings"],
        **({"summaries": preview_json["summaries"]} if "summaries" in preview_json else {}),
        "result": result,
    }
