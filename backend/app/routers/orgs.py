"""Tenant org-management router (Track D).

Mounted at ``/api/v1/orgs``. Houses owner-scoped operations on the
caller's own organization: rename today, more later (transfer
ownership, etc.). Strictly distinct from:

- ``/api/v1/admin/orgs`` (``admin_orgs.py``) — platform-superadmin
  cross-tenant management.
- ``/api/v1/orgs/data`` (``org_data.py``) — owner-only destructive
  data reset on the caller's own org.
- ``/api/v1/orgs/members`` (``org_members.py``) — member roster.

The audit pattern follows the architect's PR-C decisions for
org-delete: stage the success row in the request-scoped session so
it commits atomically with the business write; record failure rows
on an independent session so a rolled-back business txn still leaves
a forensic trail.
"""

import logging
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.org_permissions import require_org_owner
from app.auth.pat import require_interactive_session
from app.database import get_db
from app.deps import get_session_factory
from app.models.notification import NotificationCategory
from app.models.user import Organization, User
from app.rate_limit import get_client_ip, limiter
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides
from app.schemas.orgs import OrgRenameRequest, OrgResponse
from app.services import audit_service, notification_service, org_service
from app.services.notification_templates import org_renamed as _tpl_org_renamed
from app import logs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/orgs", tags=["orgs"])


def _request_id() -> str | None:
    """Pull the per-request id bound by RequestContextMiddleware (L4.9)."""
    return logs.CONTEXT.get({}).get("request_id")


@router.patch(
    "/{org_id}/rename",
    response_model=OrgResponse,
    dependencies=[Depends(require_interactive_session), Depends(load_rate_limit_overrides)],
)
# TBD-441: `shared_limit`, not `limit`.
#
# ⚠ An earlier revision of this comment gave a reason that is FACTUALLY WRONG
# and it is corrected here rather than deleted, because comments in this file
# are load-bearing. It claimed "a caller with rights over several orgs got
# 10/hour EACH". No caller has rights over several orgs: the handler's first
# statement is `if org_id != current_user.org_id: 403`, and `current_user
# .org_id` is a single value. It also claimed the bound caps audit-row growth,
# but that 403 returns BEFORE any audit row or DB write, so it does not
# describe the path an attacker actually walks.
#
# The real reason to pin: an attacker varying `{org_id}` got a FRESH 10/hour
# bucket per value under a plain `limit`, and each attempt still resolves
# `get_current_user`, `require_interactive_session` and `require_org_owner`
# before reaching that 403. That is unbounded enumeration and an unbounded
# CPU sink on the auth stack, bounded by nothing. One shared bucket bounds it.
@limiter.shared_limit(dynamic_limit("orgs.rename", "10/hour"), scope="orgs.rename")
async def rename_org_endpoint(
    org_id: int,
    body: OrgRenameRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_org_owner),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Rename the caller's own organization.

    OWNER-only. Path ``org_id`` MUST match ``current_user.org_id`` —
    cross-tenant attempts are 403 even for the owner of some other
    org. Same-name submissions short-circuit to a no-op (200, no
    audit row, no DB write). Duplicate names (case-insensitive)
    return 409 with a generic message that does not reveal the
    conflicting org's identity.
    """
    if org_id != current_user.org_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot rename other organizations",
        )

    # Snapshot identity-shaping fields BEFORE any await on db that
    # could rollback or swap the session. Lazy-loading current_user
    # attributes after a rollback can trip MissingGreenlet on the
    # async engine, same gotcha that bit the org-delete failure-path
    # audit before PR #152.
    actor_user_id = current_user.id
    actor_email = current_user.email
    target_org_id = org_id
    attempted_name = body.name

    try:
        old_name, new_name = await org_service.rename_org(
            db, org_id=target_org_id, new_name=attempted_name,
        )

        if old_name == new_name:
            # No-op: same canonical name. No audit row, no DB write.
            # Release the FOR UPDATE lock cleanly via rollback before
            # re-fetching the row in the autocommit path below. The
            # final SELECT returns the unchanged row.
            await db.rollback()
            org = (
                await db.execute(
                    select(Organization).where(Organization.id == target_org_id)
                )
            ).scalar_one()
            return OrgResponse.model_validate(org)

        # Stage the audit row in the request-scoped session so it
        # commits in the same txn as the rename. The Organization
        # row is NOT deleted here, so the FK on ``audit_events
        # .target_org_id`` is satisfied at INSERT time and stays
        # satisfied forever (unlike the org-delete path, which
        # needed the audit row to survive a cascade-NULL).
        audit_row = audit_service.add_audit_event_to_session(
            db,
            event_type="org.rename",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=target_org_id,
            target_org_name=new_name,
            request_id=_request_id(),
            ip_address=get_client_ip(request),
            outcome="success",
            detail={"old_name": old_name, "new_name": new_name},
        )
        # Populate the audit row's PK before commit so we can carry it
        # into the notification rows for forensic correlation (G5)
        # without a post-commit lazy refresh (MissingGreenlet hazard).
        await db.flush()
        audit_event_id = audit_row.id

        try:
            await db.commit()
        except IntegrityError:
            # Race: another rename slipped between our preflight and
            # commit and won the UNIQUE constraint. Translate to a
            # generic 409 (no cross-tenant name disclosure) and let
            # the failure-path audit fire below.
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An organization with that name already exists",
            )
    except HTTPException:
        # Best-effort rollback. If the failure originated in the
        # service preflight (404/409), the session is already
        # otherwise clean; if it was the IntegrityError translation
        # above, the rollback already happened. Either way, calling
        # rollback() again is a no-op on a clean session.
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 — defensive, never bubble.
            pass
        # Failure-path audit on an INDEPENDENT session so the row
        # survives the business rollback. Mirrors the org-delete
        # failure pattern. Captures the attempted name in both
        # ``target_org_name`` and ``detail.attempted_name`` for
        # forensic value when the rename was rejected.
        await audit_service.record_audit_event(
            session_factory,
            event_type="org.rename",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=target_org_id,
            target_org_name=attempted_name,
            request_id=_request_id(),
            ip_address=get_client_ip(request),
            outcome="failure",
            detail={"attempted_name": attempted_name},
        )
        raise

    logger.info(
        "org.rename",
        extra={
            "actor_user_id": actor_user_id,
            "target_org_id": target_org_id,
            "old_name": old_name,
            "new_name": new_name,
        },
    )

    # Fan out an in-app ``org_admin`` notification to every active
    # admin of the renamed org. Fires
    # after the rename + audit row committed (the audit row's id is
    # carried for forensic correlation). The fanout writes notification
    # rows into the request session, so it needs its own commit. The
    # emails go out after the response.
    title, body, link_url = _tpl_org_renamed(old_name=old_name, new_name=new_name)
    emails: list[notification_service.DeferredEmail] = []
    await notification_service.dispatch_notification_to_org_admins(
        db,
        org_id=target_org_id,
        category=NotificationCategory.ORG_ADMIN,
        event_type="org.renamed",
        title=title,
        body=body,
        link_url=link_url,
        audit_event_id=audit_event_id,
        defer_email_to=emails,
    )
    await db.commit()
    background_tasks.add_task(notification_service.send_deferred_emails, emails)

    org = (
        await db.execute(
            select(Organization).where(Organization.id == target_org_id)
        )
    ).scalar_one()
    return OrgResponse.model_validate(org)
