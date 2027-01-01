import datetime
import re
import unicodedata
from decimal import Decimal

import logging
from dateutil.relativedelta import relativedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import and_, delete, func, or_, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.billing import BillingPeriod
from app.models.settings import OrgSetting
from app.models.transaction import Transaction, TransactionStatus
from app.models.user import Organization, Role, User
from app.rate_limit import get_client_ip
from app.schemas.billing_roster import (
    ReferencedPeriod,
    RosterPeriod,
    RosterResponse,
    RosterScope,
    WindowScope,
    anomaly_referenced_ids,
    to_wire_anomaly,
)
from app.schemas.settings import (
    BILLING_PERIOD_MAX_FUTURE_DAYS,
    BILLING_PERIOD_MAX_PAST_DAYS,
    BillingCycleUpdate,
    BillingPeriodCreate,
    ManualBalanceAdjustmentResponse,
    ManualBalanceAdjustmentToggle,
    OrgSettingResponse,
    OrgSettingUpdate,
    PlanningTool,
    PlanningToolResponse,
    PlanningToolToggle,
)
from app.services import (
    audit_service,
    billing_service,
    category_rules_service,
    currency_service,
    tag_service,
)
from app.services.exceptions import ConflictError, ValidationError
from app.services.feature_gate import (
    Feature,
    normalize_onoff,
    org_preference_key,
    resolve_feature,
    upsert_org_setting,
)
from app.services.settings_service import (
    FORECAST_GRANULARITY_VALUES,
    FORECAST_INPUT_GRANULARITY_KEY,
)
from app.services.transaction_filters import (
    card_account_filter,
    org_currency_filter,
    reportable_transaction_filter,
    settled_in_window_filter,
    signed_amount_expr,
)
from app import logs, tracing

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/settings", tags=["settings"])

# Two namespaces are off-limits to the generic org-settings writer, for
# opposite reasons.  ``str.startswith`` accepts a tuple, so both call sites
# below work unchanged.
#
#   "feature."  — exclusively managed by the superadmin endpoints in
#       admin_features.py, which layer per-org OrgSetting overrides at the
#       highest priority of the platform chain (per-org > SystemSetting global
#       > env-floor).  Allowing the generic PUT/DELETE here would let any
#       OWNER/ADMIN bypass a globally-disabled feature with no audit trail.
#
#   "orgpref." — the tenant opt-out mask read by feature_gate.resolve_feature.
#       It IS org-owned, but it has exactly one legitimate writer: the
#       PUT /settings/features/{feature} endpoint below, which audits the
#       change and can only ever write "off".  The generic writer accepts an
#       arbitrary value and writes no audit row, so leaving it open would make
#       the mask a second, silent, un-auditable control surface.
#
# TBD-322: compare CASEFOLDED.  `org_settings.key` is `String(100)` with no
# explicit collation and production MySQL runs `utf8mb4_0900_ai_ci`, so
# `WHERE key = 'Feature.reports'` matches the stored lowercase
# `feature.reports` row.  A case-sensitive `startswith` therefore let an
# ADMIN rewrite a superadmin-managed override through the generic writer.
# The constant stays lowercase; the INPUT is what gets folded.  This applies
# to BOTH entries above: "orgpref." inherits the same protection, and the
# ``list_settings`` filter below folds for the same reason.
RESERVED_SETTINGS_PREFIX = ("feature.", "orgpref.", "platform_ai.")
_RESERVED_NAMESPACE_DETAIL = (
    "The 'feature.', 'orgpref.' and 'platform_ai.' settings namespaces are "
    "managed by dedicated endpoints, not this one"
)

# BE-19: casefolding is not enough. ``utf8mb4_0900_ai_ci`` is also ACCENT- and
# width-insensitive and ignores control characters, so an accented
# (U+00E9) or full-width (U+FF46) spelling of ``feature.reports`` matches the
# stored ``feature.reports`` row too. Two layers:
#   * ``_is_reserved_key`` folds the way the collation compares (NFKD, drop
#     combining marks and control / format characters, casefold) before the
#     prefix test, and is applied to the stored key a lookup matched as well.
#   * New writes must be plain ASCII (``_WRITABLE_KEY``), where the collation
#     equals casefold, so no new look-alike row can be created and the per-key
#     validators below can compare casefolded keys exactly.
# Existing rows with other spellings stay listable and deletable.
_WRITABLE_KEY = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
_WRITABLE_KEY_DETAIL = (
    "Setting keys may contain only ASCII letters, digits, '_', '-' and '.' "
    "(not at the start or end, and not doubled)"
)


def _fold_settings_key(key: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", key)
        if not unicodedata.combining(c) and unicodedata.category(c) not in ("Cc", "Cf")
    ).casefold()


def _is_reserved_key(key: str) -> bool:
    return _fold_settings_key(key).startswith(RESERVED_SETTINGS_PREFIX)


# The allow-list behind PUT /settings/features/{feature}. Kept beside the
# reserved-prefix note on purpose: these two constants are the whole reason an
# org admin cannot reach the platform rollout flags.
#
# ⚠ Keep this map's keys and ``PlanningTool``'s members in lockstep. A slug the
# Literal accepts but this map lacks is a KeyError below — a 500, not the 422
# the Literal exists to produce — and F4's 422 loop cannot see that. F4c pins
# the ``forecast`` key from the other side.
#
# Budgets shipped alone in PR 1, which gated no Forecast route: an opt-out then
# would have hidden the nav entry while leaving every route open, with only the
# Budgets switch rendered and so no control left to undo it. PR 2 adds Forecast
# in the same commit as the Forecast route gates.
_PLANNING_TOOLS: dict[str, Feature] = {
    "forecast": Feature.FORECAST,
    "budgets": Feature.BUDGETS,
}


def _require_admin(user: User) -> None:
    if user.role not in (Role.OWNER, Role.ADMIN) and not user.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )


async def require_settings_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """FastAPI dependency form of :func:`_require_admin`.

    Runs during dependency resolution — i.e. BEFORE the endpoint's own path and
    body params are validated — so an under-privileged caller always gets 403,
    never a 422 that leaks the shape of the surface they cannot reach. Called
    inside the handler body instead, ``PUT /settings/features/reports`` answers
    a MEMBER with a 422 whose payload enumerates the planning-tool allow-list.
    Mirrors ``admin_features.require_superadmin``, which is a dependency for
    exactly this reason.
    """
    _require_admin(current_user)
    return current_user


@router.get("", response_model=list[OrgSettingResponse])
async def list_settings(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(current_user)
    result = await db.execute(
        select(OrgSetting)
        .where(OrgSetting.org_id == current_user.org_id)
        .order_by(OrgSetting.key)
    )
    # Reserved namespaces are FILTERED OUT, not merely read-only. Both the PUT
    # and the DELETE above answer 403 for these keys, so listing them hands the
    # Advanced Configuration table an Edit and a Delete button that can only
    # ever fail — two contradictory controls for one state on one page. After
    # switching Budgets off an admin would otherwise see a raw
    # ``orgpref.budgets = off`` row directly beneath the switch that wrote it.
    #
    # ``_is_reserved_key``: ``str.startswith`` is case-sensitive but the MySQL
    # column collation is not (nor accent- or width-sensitive, BE-19), so a
    # row stored as ``Orgpref.budgets`` is the same row to the database and
    # must not leak through this filter. Same fold as the guards in
    # ``upsert_setting`` and ``delete_setting``: every comparison against
    # this constant folds its input, and a new one must too.
    return [
        OrgSettingResponse(key=s.key, value=s.value)
        for s in result.scalars().all()
        if not _is_reserved_key(s.key)
    ]


@router.put("", response_model=OrgSettingResponse)
async def upsert_setting(
    body: OrgSettingUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(current_user)

    if _is_reserved_key(body.key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_RESERVED_NAMESPACE_DETAIL,
        )
    if len(body.key) > 100 or not _WRITABLE_KEY.fullmatch(body.key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_WRITABLE_KEY_DETAIL,
        )
    # Casefolded for the per-key checks: ``Session_Lifetime_Days`` reaches the
    # same row under the collation and must meet the same bounds.
    key_cf = body.key.casefold()

    # Per-key bounds validation. Other org settings have no bounds
    # contract today; only the session-lifetime key actually drives
    # the session TTL, so an out-of-bounds write here would log
    # users out instantly or hand them a year-long session.
    if key_cf == "session_lifetime_days":
        try:
            days = int(body.value)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="session_lifetime_days must be an integer (days)",
            )
        if not (1 <= days <= 365):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="session_lifetime_days must be between 1 and 365",
            )

    # Forecast build granularity is a closed enum (master|subcategory). The
    # service defends by falling back to master on garbage, but rejecting a
    # bad write here avoids a silently-ignored setting that confuses admins.
    if key_cf == FORECAST_INPUT_GRANULARITY_KEY:
        if body.value not in FORECAST_GRANULARITY_VALUES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "forecast_input_granularity must be one of: "
                    f"{', '.join(FORECAST_GRANULARITY_VALUES)}"
                ),
            )

    result = await db.execute(
        select(OrgSetting).where(
            OrgSetting.org_id == current_user.org_id,
            OrgSetting.key == body.key,
        )
    )
    setting = result.scalar_one_or_none()
    if setting is not None and _is_reserved_key(setting.key):
        # Defence in depth: the collation matched a reserved row.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_RESERVED_NAMESPACE_DETAIL,
        )

    if setting:
        setting.value = body.value
    else:
        setting = OrgSetting(
            org_id=current_user.org_id, key=body.key, value=body.value
        )
        db.add(setting)

    # BE-18: turning tag sharing off withdraws the org's contributions to the
    # shared tag dictionary, in the same commit as the setting. The write is
    # flushed first: its row lock is what a concurrent tag create waits on
    # (``tag_service._share_tag_data_still_enabled``).
    stops_tag_sharing = (
        key_cf == tag_service.SHARE_TAG_DATA_KEY
        and not tag_service.share_tag_data_value_enabled(body.value)
    )
    if stops_tag_sharing:
        await db.flush()
        await tag_service.withdraw_dictionary_contributions(db, org_id=current_user.org_id)
    # BE-28: the same for merchant sharing and the org's votes on the shared
    # merchant dictionary (``category_rules_service.share_merchant_data_still_enabled``).
    stops_merchant_sharing = (
        key_cf == category_rules_service.SHARE_MERCHANT_DATA_KEY
        and not category_rules_service.share_merchant_data_value_enabled(body.value)
    )
    if stops_merchant_sharing:
        await db.flush()
        await category_rules_service.withdraw_shared_votes(db, org_id=current_user.org_id)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        # Concurrent insert won the race — retry as update
        result = await db.execute(
            select(OrgSetting).where(
                OrgSetting.org_id == current_user.org_id,
                OrgSetting.key == body.key,
            )
        )
        setting = result.scalar_one()
        setting.value = body.value
        if stops_tag_sharing:
            await db.flush()
            await tag_service.withdraw_dictionary_contributions(
                db, org_id=current_user.org_id
            )
        if stops_merchant_sharing:
            await db.flush()
            await category_rules_service.withdraw_shared_votes(
                db, org_id=current_user.org_id
            )
        await db.commit()

    await db.refresh(setting)
    return OrgSettingResponse(key=setting.key, value=setting.value)


@router.delete("/{key}", status_code=204)
async def delete_setting(
    key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(current_user)

    if _is_reserved_key(key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_RESERVED_NAMESPACE_DETAIL,
        )

    result = await db.execute(
        select(OrgSetting).where(
            OrgSetting.org_id == current_user.org_id,
            OrgSetting.key == key,
        )
    )
    setting = result.scalar_one_or_none()
    if setting is None:
        raise HTTPException(status_code=404, detail="Setting not found")
    if _is_reserved_key(setting.key):
        # The collation matched a reserved row the input did not spell.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_RESERVED_NAMESPACE_DETAIL,
        )

    await db.delete(setting)
    # BE-18: no ``share_tag_data`` row means sharing is off. The DELETE is
    # flushed before the withdrawal reads, so the row lock is held throughout.
    if setting.key.casefold() == tag_service.SHARE_TAG_DATA_KEY:
        await db.flush()
        await tag_service.withdraw_dictionary_contributions(db, org_id=current_user.org_id)
    # BE-28: likewise, no ``share_merchant_data`` row means merchant sharing is off.
    if setting.key.casefold() == category_rules_service.SHARE_MERCHANT_DATA_KEY:
        await db.flush()
        await category_rules_service.withdraw_shared_votes(db, org_id=current_user.org_id)
    await db.commit()


@router.put("/features/{feature}", response_model=PlanningToolResponse)
async def set_planning_tool(
    feature: PlanningTool,
    body: PlanningToolToggle,
    request: Request,
    current_user: User = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """TBD-197 — let an org admin switch a planning tool off for their org.

    ``feature`` is a ``Literal`` allow-list, not a ``str``: an org admin must
    never be able to reach ``reports`` / ``plans`` / ``custom_dashboard``,
    which are platform rollout flags rather than tenant preferences. A typed
    ``str`` here would hand them all five. The list is ``forecast`` and
    ``budgets`` — see the note on ``_PLANNING_TOOLS``.

    Escalation is impossible **by construction** rather than by check: this
    endpoint writes into ``orgpref.<name>``, a namespace whose only meaningful
    value is ``"off"``. ``enabled=true`` DELETES the row; it never writes
    ``"on"`` anywhere, and in particular never touches ``feature.<name>`` —
    so an org "enable" cannot destroy a superadmin's per-org grant (which is
    exactly how an earlier design silently flipped an org True → False,
    unrecoverably).

    ``require_settings_admin``, not ``require_org_owner``: ``org_permissions``
    reserves OWNER for tenant-scoped *destructive* operations, and nothing is
    deleted here — the neighbouring manual-balance toggle, which rewrites
    account balances, is admin-gated too. It is a DEPENDENCY rather than a body
    call so an under-privileged caller gets 403 before param validation can
    answer 422.

    The response carries the RE-RESOLVED effective value, which can disagree
    with the request: a global ``SystemSetting("feature.<name>", "off")`` still
    wins over an org enable. The UI reads that disagreement to show its
    "set by your administrator" state.
    """
    feat = _PLANNING_TOOLS[feature]
    key = org_preference_key(feat)

    # Snapshot actor identity before any await on db so a rollback path can't
    # expire `current_user` and break the audit row.
    actor_user_id = current_user.id
    actor_email = current_user.email
    actor_org_id = current_user.org_id
    ip = get_client_ip(request)

    org = await db.scalar(
        select(Organization).where(Organization.id == actor_org_id)
    )
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    org_name = org.name

    old_raw = await db.scalar(
        select(OrgSetting.value).where(
            OrgSetting.org_id == actor_org_id, OrgSetting.key == key
        )
    )
    # ``normalize_onoff``, not ``!= "off"``: the resolver parses this column
    # with ``.strip().lower()``, so ``"OFF"`` and ``" off "`` are real opt-outs
    # to the gate. Compared raw they would resolve as opted-out yet audit as
    # ``old: True`` — the audit trail contradicting the behaviour it records.
    # One normalizer, shared with the gate.
    old_value = normalize_onoff(old_raw) != "off"

    if body.enabled:
        await db.execute(
            delete(OrgSetting).where(
                OrgSetting.org_id == actor_org_id, OrgSetting.key == key
            )
        )
        await db.commit()
    else:
        # Commits internally, with the uq_org_settings_org_key retry.
        await upsert_org_setting(db, actor_org_id, key, "off")

    effective = await resolve_feature(feat, actor_org_id, db)

    logger.info(
        "org.config.feature.set",
        extra={
            "actor_user_id": actor_user_id,
            "target_org_id": actor_org_id,
            "feature": feature,
            "old": old_value,
            "new": body.enabled,
            "effective": effective,
        },
    )
    await audit_service.record_audit_event(
        session_factory,
        event_type="org.config.feature.set",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=actor_org_id,
        target_org_name=org_name,
        ip_address=ip,
        outcome="success",
        detail={
            "feature": feature,
            "old": old_value,
            "new": body.enabled,
            "effective": effective,
        },
    )

    return PlanningToolResponse(feature=feature, enabled=effective)


@router.get("/billing-cycle")
async def get_billing_cycle(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Organization).where(Organization.id == current_user.org_id)
    )
    org = result.scalar_one()
    return {"billing_cycle_day": org.billing_cycle_day}


@router.put("/billing-cycle")
async def update_billing_cycle(
    body: BillingCycleUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    ip: str | None = Depends(get_client_ip),
):
    """Set the org's billing cycle day. Applies from the NEXT period.

    For an org that already has an open period this writes one column and
    modifies no period row and no budget. A cycle-day change is a
    scheduling hint (``billing_service`` module docstring); the org
    migrates onto the new grid at its next close, which ``BillingCloseJob``
    performs automatically when ``automate_billing_close`` is on.

    For an org with NO open period the ``get_current_period`` call below
    inserts one and commits, so "zero rows written" is not true for that
    shape. See the note on that call further down.

    TBD-239 deleted the re-anchor that used to move the open period's
    ``start_date`` in place. It checked only exact ``start_date`` equality,
    never the predecessor's ``end_date``, so a forward move opened a gap
    (days belonging to no period: invisible to ``budget_service.list_budgets``
    and the forecast, yet still counted in the account balance) and a
    backward move silently pulled already-closed, already-reported settled
    spend out of a closed period. A forward re-anchor is exactly expressible
    as a close; a backward one is not expressible as anything honest.
    Re-anchoring returns in TBD-235 as an explicit, confirmed action.

    ``billing_service.get_current_period`` is still called: the audit payload
    names the period this change will NOT touch. Stated honestly, that call
    auto-creates and **commits** when the org has no open row (the
    ``if period is None`` branch of ``billing_service.get_current_period``),
    committing the pending ``billing_cycle_day`` with it. Benign — the new
    row lands on the new grid — and pre-existing.

    Pre-existing and NOT fixed here: if that auto-create loses an insert
    race, its ``IntegrityError`` branch calls ``db.rollback()``, which also
    discards the pending ``org.billing_cycle_day`` assignment above. The
    ``db.commit()`` below then writes nothing and this endpoint still
    returns 200 with a ``success`` audit row for a save that did not land.
    Narrow (needs two concurrent first-ever period creations for the same
    org) and out of scope for TBD-239.
    """
    _require_admin(current_user)

    # Snapshot actor identity before any await on db. No handler path rolls
    # back today, but `record_audit_event` opens its own session after the
    # request session has committed, and an expired `current_user` there
    # would break the audit row.
    actor_user_id = current_user.id
    actor_email = current_user.email
    actor_org_id = current_user.org_id

    result = await db.execute(
        select(Organization).where(Organization.id == actor_org_id)
    )
    org = result.scalar_one()
    org_name = org.name
    old_day = org.billing_cycle_day
    new_day = body.billing_cycle_day
    org.billing_cycle_day = new_day

    # The open period is NOT modified. It is read so the audit row can name
    # the period the new cycle day does not apply to.
    current_period = await billing_service.get_current_period(db, actor_org_id)
    period_id = current_period.id
    open_period_start = current_period.start_date

    async def _audit(outcome: str, **extra) -> None:
        """Log breadcrumb + audit row for this endpoint.

        ``record_audit_event`` swallows every exception by design
        (audit_service.py) and names "the log event the caller already
        emitted" as its fallback record, so the log line has to be emitted
        first — otherwise a transient audit-session failure leaves no trace
        at all that an org's billing cycle day changed.

        Written as a closure, and kept as one after TBD-239 removed the
        ``outcome="failure"`` call sites: the payload keys stay in one place
        for the failure branch TBD-235 will add back when re-anchoring
        returns as an explicit action.
        """
        payload = {
            "old_day": old_day,
            "new_day": new_day,
            "period_id": period_id,
            "open_period_start": open_period_start.isoformat(),
            "applies_from": "next_period",
            **extra,
        }
        logger.info(
            "org.billing_cycle_day.updated",
            extra={
                "actor_user_id": actor_user_id,
                "target_org_id": actor_org_id,
                "outcome": outcome,
                **logs.safe_extra(payload),
            },
        )
        await audit_service.record_audit_event(
            session_factory,
            event_type="org.billing_cycle_day.updated",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=actor_org_id,
            target_org_name=org_name,
            ip_address=ip,
            outcome=outcome,
            detail=payload,
        )

    await db.commit()

    await _audit("success")

    return {"billing_cycle_day": new_day}


@router.get("/billing-period")
async def get_current_period(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    period = await billing_service.get_current_period(db, current_user.org_id)
    return {
        "id": period.id,
        "start_date": period.start_date.isoformat(),
        "end_date": period.end_date.isoformat() if period.end_date else None,
    }


@router.get("/billing-periods")
async def list_periods(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    periods = await billing_service.list_periods(db, current_user.org_id)
    return [
        {
            "id": p.id,
            "start_date": p.start_date.isoformat(),
            "end_date": p.end_date.isoformat() if p.end_date else None,
        }
        for p in periods
    ]


# ═══════════════════════════════════════════════════════════════════════════
# TBD-234b — the read-only billing period roster.
#
# Spec: `specs/2026-07-29-billing-period-roster-design.md` §2.5, D1/D6-D10.
# The kernel it consumes (TBD-234a, `15faa922`) is FROZEN: this route fetches
# the roster, aggregates the money, windows the DISPLAY and renders §2.5's
# body. It changes nothing on the kernel side and writes nothing anywhere.
# ═══════════════════════════════════════════════════════════════════════════

#: D6. The display slice keeps the NEWEST rows past this count. The naive
#: alternative — the FIRST 200 — keeps the oldest rows and discards the open
#: row, every stub and every recent boundary.
ROSTER_DISPLAY_CAP = 200

#: D6/D8. `months` is clamped rather than rejected: out-of-range INTEGERS are
#: clamped, a non-integer still 422s in FastAPI's coercion layer before any
#: handler code runs, and this spec does not fight that.
ROSTER_MIN_MONTHS = 1
ROSTER_MAX_MONTHS = 60


def _roster_length_days(
    row: billing_service.RosterRow,
    effective_end: datetime.date | None,
    status: str,
) -> int | None:
    """Inclusive span, `null` where it would be meaningless.

    `null` when `effective_end` is null (the roster tail is genuinely
    unbounded) OR when the row is `invalid`, where
    `effective_end - start_date + 1` is negative and the status already
    carries the signal.
    """
    if effective_end is None or status == "invalid":
        return None
    return (effective_end - row.start_date).days + 1


async def _roster_transaction_count(
    db: AsyncSession,
    org_id: int,
    start: datetime.date,
    counting_through: datetime.date | None,
) -> int:
    """Match the unfiltered transaction list while keeping both date ranges indexable.

    The list buckets on the effective date: ``settled_date`` for card rows and
    pending rows that have one, ``date`` for everything else (a settled row on
    a non-card account included). ``use_settled`` mirrors that expression with
    one range per indexed column.
    """
    use_settled = and_(
        Transaction.settled_date.is_not(None),
        or_(
            card_account_filter(org_id),
            Transaction.status != TransactionStatus.SETTLED,
        ),
    )
    settled_branch = select(Transaction.id).where(
        Transaction.org_id == org_id,
        use_settled,
        Transaction.settled_date >= start,
    )
    purchase_branch = select(Transaction.id).where(
        Transaction.org_id == org_id,
        ~use_settled,
        Transaction.date >= start,
    )
    if counting_through is not None:
        settled_branch = settled_branch.where(Transaction.settled_date <= counting_through)
        purchase_branch = purchase_branch.where(Transaction.date <= counting_through)

    combined = union_all(settled_branch, purchase_branch).subquery()
    return (
        await db.execute(select(func.count()).select_from(combined))
    ).scalar_one()


async def _roster_settled_net(
    db: AsyncSession,
    org_id: int,
    start: datetime.date,
    counting_through: datetime.date | None,
    currency_scope: dict | None = None,
) -> Decimal:
    """D7's reportable settled net: income minus expense.

    ⚠ **In CURRENCY UNITS, not cents.** The column is a `DECIMAL` in major
    units, the result is quantized to `Decimal("0.01")` and it reaches the
    wire as `"-55.00"` per `RosterPeriod.settled_net`'s Decimal-string
    convention. Nothing anywhere in this path scales by 100.

    Use the same two date ranges as the count, restricted to settled rows.
    """
    signed = signed_amount_expr()
    stmt = select(func.coalesce(func.sum(signed), 0)).where(
        Transaction.org_id == org_id,
        reportable_transaction_filter(),
        settled_in_window_filter(org_id, start, counting_through),
        # TBD-325 PR 2. ⚠ This lives in a ROUTER, which is why the original
        # sweep -- scoped to ``app/services/`` -- did not see it. It is the
        # only org-wide ``Transaction.amount`` aggregate in ``app/`` that is
        # neither per-account nor already currency-partitioned.
        #
        # Unscoped it renders "Net +1,234.00" per period on
        # ``/settings/organization``, summing EUR and USD, labelled with the
        # org currency, beside a dashboard that IS scoped. That is precisely
        # the "two surfaces a user can compare must not disagree" rule the
        # rest of this PR is built on.
        #
        # ``currency_scope`` is a parameter because this helper runs once per
        # roster ROW; resolving inside would be one extra query per period.
        org_currency_filter(org_id, currency_scope),
    )
    return Decimal(str((await db.execute(stmt)).scalar_one()))


@router.get("/billing-periods/roster", response_model=RosterResponse)
async def get_billing_period_roster(
    # ⚠ Documented bounds, NOT enforced bounds. D6/D8 clamp out-of-range
    # integers rather than rejecting them, so `ge`/`le` here would turn the
    # ruling inside out and 422 a `months=600` the spec says to serve as 60.
    # The description exists because a bare `int = 12` advertises no bounds at
    # all, leaving a client unable to know that 600 silently becomes 60.
    months: int = Query(
        default=12,
        description=(
            "Calendar lookback in months. Out-of-range integers are CLAMPED "
            "to 1..60, never rejected; a non-integer still 422s in coercion."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Everything wrong with this org's billing period roster, plus the money.

    **Read-only, and that is load-bearing.** Five shipped tickets deferred
    residual corruption to a detector that did not exist, and today the
    fleet's roster health is observable only by grepping the logs.

    Three rules this handler exists to obey:

    * **D10 — never call ``get_current_period``.** It auto-creates *and
      commits* a `BillingPeriod` when none is open, and "no open row" is one
      of the anomalies this page exists to *report*. A read-only diagnostic
      that manufactures the row it reports on is disqualifying.
    * **D6 — ONE fetch of ``billing_periods``.** The display window is a
      Python slice over :func:`load_complete_roster`'s result, never a second
      ``SELECT``. A second windowed query buys nothing and costs correctness:
      an insert landing between the two makes `roster.period_count` and
      `periods` describe different rosters, which is the scope confusion
      §2.5's two-scope contract exists to prevent, reintroduced at the query
      layer. Fenced by test 32's statement counter.
    * **D8a — resolve the clock ONCE.** ``today`` goes to `period_status`, to
      `find_period_anomalies` and to `period_spend_window_end`. Without it a
      request straddling UTC midnight can classify a row `past` against day
      D while computing its window against day D+1, producing a
      self-contradictory row on the page whose entire job is catching
      self-contradictory rows.

    **Two scopes, never conflated.** `roster` is org-wide and is the anomaly
    domain; `window` is display only. Analysis quantifies over the COMPLETE
    roster, so a truncated page still reports every marker, with the
    off-window ones resolvable through `referenced_periods`. That is what
    lets the page make the strong claim — *absence of markers means the
    roster is healthy* — rather than the weak one a windowed design could
    only make.

    Query budget, accepted rather than hidden: 1 roster fetch + 2 aggregates
    per displayed row + ~1 per displayed OPEN row for `counting_through`
    (`period_effective_end` costs ZERO queries on a closed row), so ~402 at
    the 200-row cap. DO App Platform's request timeout binds before the cap
    does; the fix is the recorded single-JOIN alternative (spec D6), not a
    raised cap.
    """
    _require_admin(current_user)
    org_id = current_user.org_id

    # D8a — once, here, and passed to every callee.
    today = datetime.date.today()

    roster = await billing_service.load_complete_roster(db, org_id)
    anomalies = billing_service.find_period_anomalies(roster, today=today)

    # Derived ends for EVERY row, not only the displayed ones:
    # `referenced_periods` must carry `effective_end` for off-window ids too.
    effective_ends = [
        billing_service.kernel_derived_end(roster, i) for i in range(len(roster.rows))
    ]
    statuses = [billing_service.period_status(row, today=today) for row in roster.rows]

    # ── the display window: a Python slice, never a second SELECT ────────
    months = min(max(months, ROSTER_MIN_MONTHS), ROSTER_MAX_MONTHS)
    cutoff = today - relativedelta(months=months)
    in_window = [
        i for i, row in enumerate(roster.rows) if row.start_date >= cutoff
    ]
    truncated = len(in_window) > ROSTER_DISPLAY_CAP
    # `roster.rows` is already `start_date` ASC, so the newest rows are the
    # LAST ones and the slice needs no re-sorting at all.
    displayed = in_window[-ROSTER_DISPLAY_CAP:] if truncated else in_window

    # TBD-325 PR 2: hoisted ABOVE the loop. ``_roster_settled_net`` runs once
    # per displayed period, so resolving inside it would be one extra query per
    # row for a value that is a property of the ORG.
    currency_scope = await currency_service.resolve_currency_scope(db, org_id=org_id)

    periods: list[RosterPeriod] = []
    for i in displayed:
        row = roster.rows[i]
        # B4: the roster row is passed straight through. Re-materialising an
        # ORM entity here would trip D6's single-fetch rule.
        counting_through = await billing_service.period_spend_window_end(
            db, org_id, row, today=today
        )
        periods.append(
            RosterPeriod(
                id=row.id,
                start_date=row.start_date,
                end_date=row.end_date,
                effective_end=effective_ends[i],
                counting_through=counting_through,
                status=statuses[i],
                length_days=_roster_length_days(row, effective_ends[i], statuses[i]),
                transaction_count=await _roster_transaction_count(
                    db, org_id, row.start_date, counting_through
                ),
                settled_net=str(
                    (
                        await _roster_settled_net(
                            db,
                            org_id,
                            row.start_date,
                            counting_through,
                            currency_scope,
                        )
                    ).quantize(Decimal("0.01"))
                ),
            )
        )

    displayed_ids = {roster.rows[i].id for i in displayed}
    by_id = {row.id: i for i, row in enumerate(roster.rows)}

    wire_anomalies = []
    referenced: dict[str, ReferencedPeriod] = {}
    for anomaly in anomalies:
        ids = anomaly_referenced_ids(anomaly)
        wire_anomalies.append(
            to_wire_anomaly(
                anomaly,
                off_window=any(pid not in displayed_ids for pid in ids),
            )
        )
        for pid in ids:
            if str(pid) in referenced:
                continue
            # Direct indexing, never `.get`: every id a marker names came out
            # of the same `CompleteRoster`, so a miss is a kernel bug and
            # must surface rather than silently drop the entry the page needs
            # to render an off-window marker.
            i = by_id[pid]
            row = roster.rows[i]
            referenced[str(pid)] = ReferencedPeriod(
                id=row.id,
                start_date=row.start_date,
                end_date=row.end_date,
                effective_end=effective_ends[i],
                status=statuses[i],
            )

    return RosterResponse(
        roster=RosterScope(
            # ⚠ Served from the `CompleteRoster` the kernel received, never
            # from an independent `SELECT COUNT(*)`: without that identity,
            # test 22 goes green on exactly the wiring it exists to forbid.
            period_count=len(roster.rows),
            first_start=roster.rows[0].start_date if roster.rows else None,
            last_start=roster.rows[-1].start_date if roster.rows else None,
            # A scope-level restatement of a marker the kernel already emits,
            # not a second source of truth. ⚠ It names an OVERLAP-only
            # refusal: the other eight rules always ran.
            analyzed=not any(
                a.kind == "overlap_analysis_skipped" for a in anomalies
            ),
        ),
        window=WindowScope(
            from_=periods[0].start_date if periods else None,
            to=None,
            displayed_count=len(periods),
            truncated=truncated,
        ),
        periods=periods,
        anomalies=wire_anomalies,
        referenced_periods=referenced,
    )


@router.post("/billing-period", status_code=200)
async def create_period(
    body: BillingPeriodCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a billing period with explicit dates (for seeding/migration).

    ``status_code`` stays 200 — the pre-existing contract of an endpoint whose
    only callers live in ``seed.py``; there is nothing to gain by churning it
    to 201. ``seed.py`` no longer branches on the status code itself: it hands
    the response to ``seed.billing_period_outcome``, which absorbs the 409
    below (the seed dataset is re-runnable and its start dates are
    deterministic) and raises on everything else.

    Refusals, in order: a start that already exists (409), a start too far
    from today (400), an overlap with an existing period (409), and an open
    period while another is open or a later one has already started (409). The
    span limit is the schema's (422). Stored rows outside these limits are
    left as they are (TBD-335).
    """
    _require_admin(current_user)

    existing = await db.scalar(
        select(BillingPeriod.id).where(
            BillingPeriod.org_id == current_user.org_id,
            BillingPeriod.start_date == body.start_date,
        )
    )
    if existing is not None:
        raise ConflictError(
            f"A billing period already starts on {body.start_date.isoformat()}",
            code="billing_period_exists",
        )

    # The exact-start check above is deliberately first: `./tbd seed` re-runs
    # post start dates that already exist and `seed.billing_period_outcome`
    # reads the code, so those rows must keep answering
    # `billing_period_exists`.
    today = datetime.date.today()
    earliest = today - datetime.timedelta(days=BILLING_PERIOD_MAX_PAST_DAYS)
    latest = today + datetime.timedelta(days=BILLING_PERIOD_MAX_FUTURE_DAYS)
    if not earliest <= body.start_date <= latest:
        raise ValidationError(
            f"A billing period must start between {earliest.isoformat()} "
            f"and {latest.isoformat()}",
            code="billing_period_out_of_range",
        )

    # Containment (TBD-239 §3).
    #
    # NULL semantics, pinned in both directions:
    #
    # * A CLOSED existing row (arm 1) is compared on its RAW `end_date`,
    #   window against window.
    # * An OPEN existing row (arm 2) has an unknowable end, so it cannot be
    #   intersected as a window. Its `start_date` is perfectly knowable
    #   though, and the candidate's window is fully known, so an open row
    #   whose start falls inside [candidate.start, candidate_end] is a
    #   PROVABLE overlap and is rejected. Only the unprovable part (whether
    #   the open row extends past the candidate) is waved through. An
    #   earlier revision skipped open rows entirely and let that provable
    #   case land: repeated `./tbd seed` runs produced closed rows that
    #   swallowed an open row's start.
    # * The CANDIDATE is checked on its `start_date` alone when it carries no
    #   `end_date` (`BillingPeriodCreate.end_date` is optional and
    #   `seed.py`'s current-open-period POST posts exactly that shape).
    #   Treating an open candidate as unbounded would make it conflict with
    #   every period created ahead. The rows that do rule out an open
    #   candidate are checked separately below.
    candidate_end = body.end_date or body.start_date
    overlap = (
        await db.execute(
            select(BillingPeriod)
            .where(
                BillingPeriod.org_id == current_user.org_id,
                BillingPeriod.start_date <= candidate_end,
                or_(
                    and_(
                        BillingPeriod.end_date.is_not(None),
                        BillingPeriod.end_date >= body.start_date,
                    ),
                    and_(
                        BillingPeriod.end_date.is_(None),
                        BillingPeriod.start_date >= body.start_date,
                    ),
                ),
            )
            .order_by(BillingPeriod.start_date)
            .limit(1)
        )
    ).scalars().first()
    if overlap is not None:
        # SELECT-then-INSERT, therefore TOCTOU under real MySQL, and unlike
        # the exact-start case no unique constraint backstops an intersecting
        # row. Best-effort by design; detection of what slips through is
        # TBD-234's anomaly kernel.
        covers = (
            f"starts on {overlap.start_date.isoformat()} and is still open"
            if overlap.end_date is None
            else (
                f"covers {overlap.start_date.isoformat()} to "
                f"{overlap.end_date.isoformat()}"
            )
        )
        raise ConflictError(
            f"A billing period already {covers}. "
            "Choose dates outside that range.",
            code="billing_period_overlap",
        )

    if body.end_date is None:
        # TBD-335: the open period is the one the org is in now, so there is
        # one, and nothing that already started comes after it. Periods
        # created ahead (`ensure_future_periods`) start after today and do
        # not block it. Best-effort like the check above.
        blocker = (
            await db.execute(
                select(BillingPeriod)
                .where(
                    BillingPeriod.org_id == current_user.org_id,
                    or_(
                        BillingPeriod.end_date.is_(None),
                        and_(
                            BillingPeriod.start_date > body.start_date,
                            BillingPeriod.start_date <= today,
                        ),
                    ),
                )
                .order_by(BillingPeriod.start_date)
                .limit(1)
            )
        ).scalars().first()
        if blocker is not None:
            blocker_start = blocker.start_date.isoformat()
            raise ConflictError(
                f"The billing period starting on {blocker_start} is still open, "
                "and only one can be open. Closing it opens the next one."
                if blocker.end_date is None
                else f"A later billing period already started on {blocker_start}. "
                "Give this one an end date before that.",
                code="billing_period_overlap",
            )

    period = BillingPeriod(
        org_id=current_user.org_id,
        start_date=body.start_date,
        end_date=body.end_date,
    )
    db.add(period)
    try:
        await db.commit()
    except IntegrityError:
        # TOCTOU backstop for uq_billing_period_org_start.
        await db.rollback()
        raise ConflictError(
            f"A billing period already starts on {body.start_date.isoformat()}",
            code="billing_period_exists",
        )
    await db.refresh(period)
    return {
        "id": period.id,
        "start_date": period.start_date.isoformat(),
        "end_date": period.end_date.isoformat() if period.end_date else None,
    }


@router.post("/billing-periods/ensure-future")
async def ensure_future_periods(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    count: int = billing_service.FUTURE_PERIODS_DEFAULT,
):
    """Create stub periods for upcoming months so the user can plan ahead."""
    _require_admin(current_user)
    count = billing_service.clamp_future_count(count)
    created = await billing_service.ensure_future_periods(db, current_user.org_id, count=count)
    return [
        {
            "id": p.id,
            "start_date": p.start_date.isoformat(),
            "end_date": p.end_date.isoformat() if p.end_date else None,
        }
        for p in created
    ]


@router.post("/billing-period/close")
async def close_period(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    ip: str | None = Depends(get_client_ip),
    close_date: datetime.date | None = None,
):
    """Close the open period and open the next one.

    ``close_period`` commits internally and returns only the NEW period, so
    the audit detail is assembled around it: the closing period is snapshotted
    via ``get_current_period`` BEFORE the call, and the resolved close date is
    derived as ``new_period.start_date - 1 day``. Re-implementing the service's
    "yesterday" default here would drift from it.

    Since TBD-241 the service also CLAMPS the close to the first intervening
    period boundary, so the resolved date is not always the requested one. The
    derivation above needs no change for that — it reads the row the service
    actually opened — which is why the audit key ``close_date`` reports the
    clamped date for free. One click closes one period; convergence for a
    lapsed org is ``BillingCloseJob``'s job, not this route's.
    """
    _require_admin(current_user)

    # Snapshot actor identity before any await on db so a rollback path
    # can't expire `current_user` and break the audit row.
    actor_user_id = current_user.id
    actor_email = current_user.email
    actor_org_id = current_user.org_id

    org_name = await db.scalar(
        select(Organization.name).where(Organization.id == actor_org_id)
    )

    # Read the clock once: with no open period, the anchor created here and the
    # close below must use the same date.
    today = datetime.date.today()
    closing = await billing_service.get_current_period(db, actor_org_id, today=today)
    closed_period_id = closing.id
    closed_period_start = closing.start_date

    async def _audit(outcome: str, **extra) -> None:
        """Log breadcrumb + audit row for this endpoint.

        ``record_audit_event`` swallows every exception by design
        (audit_service.py) and names "the log event the caller already
        emitted" as its fallback record, so the log line goes first.
        """
        payload = {
            "closed_period_id": closed_period_id,
            "closed_period_start": closed_period_start.isoformat(),
            **extra,
        }
        logger.info(
            "org.billing_period.closed",
            extra={
                "actor_user_id": actor_user_id,
                "target_org_id": actor_org_id,
                "outcome": outcome,
                # Drops `message`: reserved by LogRecord, it belongs in the audit detail.
                **logs.safe_extra(payload),
            },
        )
        await audit_service.record_audit_event(
            session_factory,
            event_type="org.billing_period.closed",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=actor_org_id,
            target_org_name=org_name,
            ip_address=ip,
            outcome=outcome,
            detail=payload,
        )

    try:
        new_period = await billing_service.close_period(
            db, actor_org_id, close_date, today=today
        )
    except Exception as exc:  # noqa: BLE001 — nothing may close unaudited.
        # ValidationError (close date before the period start) is not the only
        # way out of `close_period`: it also raises RuntimeError when the row
        # vanishes after its own IntegrityError retry, and IntegrityError can
        # escape its second commit. Catching only ValidationError left both as
        # unaudited 500s. `org_data.py`'s reset path is the house reference:
        # catch broadly, audit, re-raise untouched.
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 — best effort; the audit matters more
            pass
        await _audit(
            "failure",
            close_date=close_date.isoformat() if close_date else None,
            reason="validation" if isinstance(exc, ValidationError) else "error",
            message=exc.detail if isinstance(exc, ValidationError) else tracing.error_summary(exc),
            error_type=type(exc).__name__,
        )
        raise

    resolved_close_date = new_period.start_date - datetime.timedelta(days=1)

    await _audit(
        "success",
        close_date=resolved_close_date.isoformat(),
        # TBD-241 D10: a VERBATIM echo of the raw parameter, null when absent.
        # Never re-derive the service's "yesterday" default to fill it: that is
        # what the docstring above forbids.
        # Honest limitation: the UI sends no `close_date`, so this key is null
        # for every human close and the audit row alone cannot distinguish
        # "asked for 07-27, clamped to 05-24" from "asked for 05-24". The clamp
        # signal is the service's `billing.close.clamped` event; this key earns
        # its place for API and PAT callers.
        requested_close_date=close_date.isoformat() if close_date else None,
        new_period_id=new_period.id,
        new_period_start=new_period.start_date.isoformat(),
    )

    return {
        "id": new_period.id,
        "start_date": new_period.start_date.isoformat(),
        "end_date": None,
    }


# ── Track E: manual balance adjustment toggle ─────────────────────────────


@router.get(
    "/manual-balance-adjustment",
    response_model=ManualBalanceAdjustmentResponse,
)
async def get_manual_balance_adjustment(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the current org's manual-balance-adjustment toggle.
    Available to any org member (the frontend uses it to render or hide
    the "Adjust balance" button on each account card).
    """
    org = await db.scalar(
        select(Organization).where(Organization.id == current_user.org_id)
    )
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return ManualBalanceAdjustmentResponse(
        enabled=org.allow_manual_balance_adjustment
    )


@router.put(
    "/manual-balance-adjustment",
    response_model=ManualBalanceAdjustmentResponse,
)
async def update_manual_balance_adjustment(
    body: ManualBalanceAdjustmentToggle,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Track E: admin-only toggle for manual balance adjustment.

    Writes an audit row even on no-op (old == new) so a paranoid admin
    can confirm "yes, I checked the toggle and it's still off". The
    audit row commits in an independent session via ``record_audit_event``
    AFTER the business commit so the admin's UI doesn't hang on audit
    DB hiccups, and an audit failure can never roll back a successful
    toggle write.
    """
    _require_admin(current_user)

    # Snapshot actor identity before any await on db so a rollback path
    # can't expire `current_user` and break the audit row.
    actor_user_id = current_user.id
    actor_email = current_user.email
    actor_org_id = current_user.org_id
    ip = get_client_ip(request)

    org = await db.scalar(
        select(Organization).where(Organization.id == actor_org_id)
    )
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")

    old_value = bool(org.allow_manual_balance_adjustment)
    new_value = bool(body.enabled)
    org.allow_manual_balance_adjustment = new_value
    org_name = org.name
    await db.commit()

    logger.info(
        "org.config.allow_manual_balance_adjustment.set",
        extra={
            "actor_user_id": actor_user_id,
            "target_org_id": actor_org_id,
            "old": old_value,
            "new": new_value,
        },
    )
    await audit_service.record_audit_event(
        session_factory,
        event_type="org.config.allow_manual_balance_adjustment.set",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=actor_org_id,
        target_org_name=org_name,
        ip_address=ip,
        outcome="success",
        detail={"old": old_value, "new": new_value},
    )

    return ManualBalanceAdjustmentResponse(enabled=new_value)
