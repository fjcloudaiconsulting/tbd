"""Superadmin-only CRUD for operator-authored announcements.

Mounted at ``/api/v1/admin/announcements``. Every endpoint requires
``is_superadmin=True`` per the architect's 2026-05-21 resolution.
Announcements are global content (not org-scoped), so the right
ceiling matches the existing superadmin gate rather than the
role-based ``orgs.manage`` style.

Every mutating endpoint writes an ``audit_events`` row via
``record_audit_event`` on an independent session — the audit trail
must survive a business-layer rollback (mirrors the
``feedback_service.submit_feedback`` pattern).

Every mutating endpoint is also ``require_interactive_session`` (BE-20):
a banner reaches every user, so a leaked write PAT must not post one.
"""
from __future__ import annotations

from typing import Optional

import logging
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.pat import require_interactive_session
from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.announcement import Announcement, AnnouncementSeverity
from app.models.user import User
from app.rate_limit import get_client_ip
from app.schemas.announcement import (
    AnnouncementAdminResponse,
    AnnouncementCreate,
    AnnouncementUpdate,
)
from app.schemas.common import ListEnvelope
from app.services import audit_service
from app.services.exceptions import ValidationError
from app.services.list_query import resolve_order_by
from app import logs


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/announcements", tags=["admin-announcements"])


def _request_id() -> Optional[str]:
    return logs.CONTEXT.get({}).get("request_id")


async def require_superadmin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Dependency gate — 403 if the caller isn't a superadmin.

    Announcements are global content, gated above the role system,
    so we don't reach into ``require_permission`` here (no permission
    key exists for "any superadmin write"). Locking on ``is_superadmin``
    directly keeps the surface obvious and matches the spec.
    """
    if not current_user.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden",
        )
    return current_user


def _audit_detail(row: Announcement) -> dict:
    return {
        "announcement_id": row.id,
        "severity": row.severity.value if hasattr(row.severity, "value") else str(row.severity),
        "is_active": row.is_active,
        "title_length": len(row.title or ""),
    }


# Closed sort whitelist for the system/announcements admin table. Keys
# are the public sort tokens the frontend sends. The UI exposes Title,
# Severity, Status (derived from is_active + window), and Created columns;
# is_active is the closest sortable proxy for the derived status badge.
_ANNOUNCEMENT_SORT_COLUMNS = {
    "title": Announcement.title,
    "severity": Announcement.severity,
    "is_active": Announcement.is_active,
    "created_at": Announcement.created_at,
}


@router.get("", response_model=ListEnvelope[AnnouncementAdminResponse])
async def list_announcements(
    sort_by: Optional[str] = Query(default=None),
    sort_dir: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _current_user: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    """List every announcement regardless of active state or window.

    Returns the standard ``ListEnvelope`` so the system/announcements
    table can sort and page server-side. Default order is newest first
    (``created_at`` desc) with ``id`` desc as a stable tiebreaker; an
    explicit ``sort_by`` overrides it against the closed whitelist.
    """
    total = (await db.scalar(select(func.count()).select_from(Announcement))) or 0

    try:
        order_by = resolve_order_by(
            sort_by,
            sort_dir,
            allowed=_ANNOUNCEMENT_SORT_COLUMNS,
            default_key="created_at",
            default_dir="desc",
            tiebreaker=Announcement.id.desc(),
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail
        ) from exc

    result = await db.execute(
        select(Announcement).order_by(*order_by).limit(limit).offset(offset)
    )
    items = list(result.scalars().all())
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post(
    "",
    response_model=AnnouncementAdminResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_interactive_session)],
)
async def create_announcement(
    body: AnnouncementCreate,
    request: Request,
    current_user: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Create an announcement. Writes a ``system.announcement.created``
    audit event on commit.
    """
    actor_user_id = current_user.id
    actor_email = current_user.email

    row = Announcement(
        title=body.title,
        body=body.body,
        severity=body.severity,
        is_active=body.is_active,
        start_at=body.start_at,
        end_at=body.end_at,
        created_by_user_id=actor_user_id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    await audit_service.record_audit_event(
        session_factory,
        event_type="system.announcement.created",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=None,
        target_org_name=None,
        request_id=_request_id(),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=_audit_detail(row),
    )

    logger.info(
        "system.announcement.created",
        extra={
            "announcement_id": row.id,
            "severity": row.severity.value,
            "is_active": row.is_active,
        },
    )
    return row


@router.patch(
    "/{announcement_id}",
    response_model=AnnouncementAdminResponse,
    dependencies=[Depends(require_interactive_session)],
)
async def update_announcement(
    announcement_id: int,
    body: AnnouncementUpdate,
    request: Request,
    current_user: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Partial update. Re-checks the ``end_at > start_at`` invariant
    against the merged (existing + patch) state — the per-payload
    Pydantic validator only sees what the request carries.

    Null-rejection on non-nullable columns (``title``, ``body``,
    ``severity``, ``is_active``) is enforced by the schema's
    ``mode="before"`` validator — by the time we get here, those
    values can never be ``None`` AND in the payload at the same
    time. ``start_at`` and ``end_at`` are both nullable on the row;
    sending either as ``null`` clears that side of the window. We
    only ever ``setattr`` keys the caller actually sent
    (``exclude_unset=True``), so a missing key is a no-op and a bool
    field set to ``False`` still applies.
    """
    actor_user_id = current_user.id
    actor_email = current_user.email

    row = await db.get(Announcement, announcement_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Announcement not found",
        )

    # exclude_unset=True is load-bearing: it keeps the "key missing"
    # vs "key present with a value" distinction. PATCH semantics on
    # this router are partial — fields the client didn't send are
    # left untouched. Combined with the schema's null-rejection
    # validator, the only way a key lands in ``patch`` is with a
    # value that's already been validated for type + bounds.
    patch = body.model_dump(exclude_unset=True)
    merged_start = patch.get("start_at", row.start_at)
    merged_end = patch.get("end_at", row.end_at)
    if merged_start is not None and merged_end is not None and merged_end <= merged_start:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="end_at must be strictly after start_at",
        )

    for field, value in patch.items():
        setattr(row, field, value)

    await db.commit()
    await db.refresh(row)

    await audit_service.record_audit_event(
        session_factory,
        event_type="system.announcement.updated",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=None,
        target_org_name=None,
        request_id=_request_id(),
        ip_address=get_client_ip(request),
        outcome="success",
        detail={**_audit_detail(row), "patched_fields": sorted(patch.keys())},
    )

    logger.info(
        "system.announcement.updated",
        extra={
            "announcement_id": row.id,
            "patched_fields": sorted(patch.keys()),
        },
    )
    return row


@router.delete(
    "/{announcement_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    dependencies=[Depends(require_interactive_session)],
)
async def delete_announcement(
    announcement_id: int,
    request: Request,
    current_user: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """Hard delete. Cascades to ``user_dismissed_announcements`` via FK."""
    actor_user_id = current_user.id
    actor_email = current_user.email

    row = await db.get(Announcement, announcement_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Announcement not found",
        )

    # Snapshot for the audit detail before the row is gone.
    audit_blob = _audit_detail(row)

    await db.delete(row)
    await db.commit()

    await audit_service.record_audit_event(
        session_factory,
        event_type="system.announcement.deleted",
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        target_org_id=None,
        target_org_name=None,
        request_id=_request_id(),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=audit_blob,
    )

    logger.info(
        "system.announcement.deleted",
        extra={
            "announcement_id": announcement_id,
        },
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
