"""Tenant org-data router (L3.1) — destructive owner-only operations
on the org's own data."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
import logging

from app.auth.org_permissions import require_org_owner
from app.auth.pat import require_interactive_session
from app.database import get_db
from app.deps import get_session_factory
from app.models.notification import NotificationCategory
from app.models.user import Organization, User
from app.rate_limit import get_client_ip
from app.schemas.org_data import OrgDataResetRequest, OrgDataResetResponse
from app.services import (
    audit_service,
    notification_service,
    org_data_service,
    org_reset_lock_service,
)
from app.services.notification_templates import org_data_reset as _tpl_org_data_reset
from app import logs
from app import tracing

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/orgs/data", tags=["org-data"])


def _request_id() -> str | None:
    """Pull the per-request id bound by RequestContextMiddleware (L4.9)."""
    return logs.CONTEXT.get({}).get("request_id")


@router.post(
    "/reset",
    response_model=OrgDataResetResponse,
    dependencies=[Depends(require_interactive_session)],
)
async def reset_org_data(
    body: OrgDataResetRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_org_owner),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    org = (await db.execute(
        select(Organization).where(Organization.id == current_user.org_id)
    )).scalar_one()

    # Snapshot ORM-bound fields BEFORE the cascade. If the wipe raises
    # and we rollback, accessing org.id / org.name / current_user.email
    # afterward could trigger a lazy reload on the async engine and trip
    # MissingGreenlet — same gotcha as org_members.create_invitation's
    # pre-commit snapshot pattern.
    org_id = org.id
    org_name = org.name
    actor_user_id = current_user.id
    actor_email = current_user.email
    actor_role = current_user.role.value

    expected = f"RESET {org_name}"
    if body.confirm_phrase.strip() != expected:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="confirm_phrase does not match required value",
        )

    # Server-side concurrency guard: take the per-org reset lock
    # before doing anything destructive. Two simultaneous reset POSTs
    # could otherwise interleave through the per-batch commits and
    # the app-level idempotent seed; the seed has no DB-level UNIQUE
    # on (org_id, slug, is_system) so the interleave window can
    # duplicate defaults. Released in `finally` so a 500 still frees
    # the lock; stale locks self-recover after LOCK_TTL_MINUTES in
    # case a worker crashed mid-reset.
    lease_token = await org_reset_lock_service.acquire_reset_lock(
        db, org_id=org_id, user_id=actor_user_id,
    )
    if lease_token is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "reset_already_running",
                "message": (
                    "Another reset is already running for this organization. "
                    "Please wait a moment and try again."
                ),
            },
        )

    # ``reset_org_data`` commits per batch internally so locks release
    # between chunks. We do NOT issue an outer commit here — there's
    # nothing pending. On exception, rollback whatever was uncommitted
    # at the moment of failure; previously-committed batches persist
    # and the user can re-run the reset (idempotent on both the wipe
    # and the seed) to finish.
    try:
        counts = await org_data_service.reset_org_data(db, org_id=org_id)
    except Exception as e:  # noqa: BLE001 — translate to generic 500 + log.
        await db.rollback()
        logger.error(
            "org.data.reset.failed",
            extra={
                "actor_user_id": actor_user_id,
                "actor_role": actor_role,
                "org_id": org_id,
                "org_name": org_name,
                "error": tracing.error_summary(e),
                "error_type": type(e).__name__,
            },
        )
        # Release the lock before raising so a retry isn't blocked.
        await org_reset_lock_service.release_reset_lock(db, org_id=org_id, token=lease_token)
        # Independent-session audit write — survives the business
        # rollback and a possible follow-on org wipe (target_org_id
        # uses ON DELETE SET NULL).
        await audit_service.record_audit_event(
            session_factory,
            event_type="org.data.reset.failed",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=org_id,
            target_org_name=org_name,
            request_id=_request_id(),
            ip_address=get_client_ip(request),
            outcome="failure",
            detail={
                "actor_role": actor_role,
                "error": tracing.error_summary(e),
                "error_type": type(e).__name__,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reset organization data",
        )

    # Success path: release the lock so subsequent resets can run.
    await org_reset_lock_service.release_reset_lock(db, org_id=org_id, token=lease_token)

    logger.info(
        "org.data.reset",
        extra={
            "actor_user_id": actor_user_id,
            "actor_role": actor_role,
            "org_id": org_id,
            "org_name": org_name,
            "deleted_rows_by_table": counts,
        },
    )
    audit_event_id = await audit_service.record_audit_event(
        session_factory,
        event_type="org.data.reset",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=org_id,
        target_org_name=org_name,
        request_id=_request_id(),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={
            "actor_role": actor_role,
            "deleted_rows_by_table": counts,
        },
    )

    # Fan out an in-app ``org_admin`` notification to every active
    # admin of the org whose data was reset. Fires only after the
    # audit row is durably persisted (dispatch-after-audit idiom). The reset commits
    # per batch internally, so the notification rows need their own
    # commit here. The emails go out after the response.
    if audit_event_id is not None:
        title, body, link_url = _tpl_org_data_reset(actor_email=actor_email)
        emails: list[notification_service.DeferredEmail] = []
        await notification_service.dispatch_notification_to_org_admins(
            db,
            org_id=org_id,
            category=NotificationCategory.ORG_ADMIN,
            event_type="org.data_reset",
            title=title,
            body=body,
            link_url=link_url,
            audit_event_id=audit_event_id,
            defer_email_to=emails,
        )
        await db.commit()
        background_tasks.add_task(notification_service.send_deferred_emails, emails)
    return {"deleted_rows_by_table": counts}
