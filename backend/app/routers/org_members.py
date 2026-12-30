"""Org membership router (L3.8) — invitations + member management.

Mounted at `/api/v1/orgs`. Admin-gating uses `require_org_admin` from
`app.auth.org_permissions`. Invitation accept/preview are public; the
JWT in the URL is the proof of intent.
"""

import logging
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.org_permissions import require_org_admin
from app.auth.pat import require_interactive_session
from app.config import settings as app_settings
from sqlalchemy import select

from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.user import Organization, Role, User
from app.rate_limit import get_client_ip, limiter
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides
from app.services import audit_service
from app.routers.auth import _clear_legacy_refresh_cookie, _issue_refresh_session
from app.schemas.auth import TokenResponse
from app.schemas.common import ListEnvelope
from app.schemas.invitation import (
    InvitationAcceptRequest,
    InvitationCreateRequest,
    InvitationPreviewRequest,
    InvitationPreviewResponse,
    InvitationResponse,
    MemberResponse,
)
from app.security import (
    create_access_token,
    create_invitation_token,
    get_org_session_ttl_seconds,
    wait_out_cutoff,
)
from app.services import invitation_service
from app.services.email_service import send_invitation_email, send_member_removed_email
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app import logs


router = APIRouter(prefix="/api/v1/orgs", tags=["org-members"])

logger = logging.getLogger(__name__)


def _request_id() -> str | None:
    """Pull the per-request id bound by RequestContextMiddleware (L4.9)."""
    return logs.CONTEXT.get({}).get("request_id")


def _serialize_invitation(inv) -> InvitationResponse:
    return InvitationResponse(
        id=inv.id,
        email=inv.email,
        role=inv.role.value,
        created_at=inv.created_at,
        expires_at=inv.expires_at,
        inviter_username=getattr(inv.inviter, "username", None) if inv.__dict__.get("inviter") else None,
        status="pending",
    )


def _serialize_member(u: User) -> MemberResponse:
    return MemberResponse(
        id=u.id, username=u.username, email=u.email,
        role=u.role.value, is_active=u.is_active,
    )


def _invitation_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={"code": "invitation_unavailable", "message": "This invitation is no longer available."},
    )


async def _deliver_invitation(
    to: str, *, inviter_name: str, org_name: str, accept_url: str
) -> None:
    """Background send. Failures are logged inside email_service and never
    surface: the row exists and the admin can revoke and re-invite."""
    try:
        await send_invitation_email(
            to, inviter_name=inviter_name, org_name=org_name, accept_url=accept_url,
        )
    except Exception:
        pass


async def _deliver_member_removed(to: str, *, org_name: str) -> None:
    """Background send, best-effort like ``_deliver_invitation``: the removal
    is committed and stands whether or not the member hears about it."""
    try:
        await send_member_removed_email(to, org_name=org_name)
    except Exception:
        pass


async def _stage_success_audit(
    db: AsyncSession, request: Request, actor: User, event_type: str, detail: dict
) -> str:
    """Stage the success row on the REQUEST session, so it commits if and only
    if the change it describes does. Returns the org's name."""
    org_name = (
        await db.execute(select(Organization.name).where(Organization.id == actor.org_id))
    ).scalar_one()
    audit_service.add_audit_event_to_session(
        db,
        event_type=event_type,
        actor_user_id=actor.id,
        actor_email=actor.email,
        target_org_id=actor.org_id,
        target_org_name=org_name,
        request_id=_request_id(),
        ip_address=get_client_ip(request),
        outcome="success",
        detail=detail,
    )
    return org_name


@router.post(
    "/invitations",
    response_model=InvitationResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_interactive_session), Depends(load_rate_limit_overrides)],
)
# BE-06. Per client IP like every limit here; the per-ORG bound is the pending
# and daily caps in invitation_service. No path parameter, so a plain `limit`.
@limiter.limit(dynamic_limit("org_members.invite", "20/hour"))
async def create_invitation(
    request: Request,
    body: InvitationCreateRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_org_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        inv = await invitation_service.create_invitation(
            db,
            org_id=current_user.org_id,
            created_by=current_user.id,
            email=body.email,
            role=Role(body.role),
        )
    except ConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except invitation_service.InvitationQuotaExceeded:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many invitations sent today. Try again tomorrow.",
        )
    # BE-06: an address registered to another org gets the same 201 and the
    # same pending row, but no email (accept would refuse it anyway).
    deliver = not await invitation_service.is_registered_elsewhere(
        db, org_id=current_user.org_id, email=inv.email,
    )

    # Capture serializable fields BEFORE commit — once the session
    # expires the instance, attribute access would trigger a lazy
    # reload and trip MissingGreenlet on the prod async engine.
    snapshot = InvitationResponse(
        id=inv.id,
        email=inv.email,
        role=inv.role.value,
        created_at=inv.created_at,
        expires_at=inv.expires_at,
        inviter_username=current_user.username,
        status="pending",
    )
    token = create_invitation_token(inv.id, inv.email)
    accept_url = f"{app_settings.app_url}/accept-invite?token={token}"
    inviter_name = (
        " ".join(filter(None, [current_user.first_name, current_user.last_name]))
        or current_user.username
    )
    org = (
        await db.execute(
            select(Organization).where(Organization.id == current_user.org_id)
        )
    ).scalar_one()
    org_id, org_name = org.id, org.name
    await db.commit()
    # Email send happens after commit so a Mailgun outage doesn't roll
    # back the invite (admin can revoke and re-invite). It runs after the
    # response, so response time does not reveal whether one was sent.
    if deliver:
        background_tasks.add_task(
            _deliver_invitation,
            body.email, inviter_name=inviter_name, org_name=org_name, accept_url=accept_url,
        )
    else:
        logger.info(
            "org.invitation.delivery_skipped",
            extra={"target_org_id": org_id, "invitation_id": snapshot.id},
        )
    return snapshot


@router.get("/invitations", response_model=ListEnvelope[InvitationResponse])
async def list_invitations(
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(require_org_admin),
    db: AsyncSession = Depends(get_db),
):
    """Pending invitations for the caller's org as a ``ListEnvelope`` so
    the settings/organization invitations table can sort + page
    server-side. Org-scoped count + page share the same filters."""
    total = await invitation_service.count_pending_invitations(
        db, org_id=current_user.org_id
    )
    try:
        rows = await invitation_service.list_pending_invitations(
            db,
            org_id=current_user.org_id,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail
        ) from exc
    return {
        "items": [_serialize_invitation(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_invitation(
    invitation_id: int,
    request: Request,
    current_user: User = Depends(require_org_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        revoked = await invitation_service.revoke_invitation(
            db, org_id=current_user.org_id, invitation_id=invitation_id,
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")
    if revoked is not None:
        await _stage_success_audit(
            db, request, current_user, "org.invitation.revoked",
            {
                "invitation_id": revoked.id,
                "target_email": revoked.email,
                "target_role": revoked.role.value,
            },
        )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _preview(db: AsyncSession, token: str) -> dict:
    try:
        return await invitation_service.preview_invitation(db, token=token)
    except invitation_service.InvitationUnavailable:
        raise _invitation_unavailable()


# TBD-738: the token travels in the POST body so it never sits in a URL (edge
# access logs, browser history, Referer). The query-string GET it replaced was
# removed in TBD-751; the bucket keeps its ``shared_limit`` scope so existing
# counters carry over.
@router.post(
    "/invitations/preview",
    response_model=InvitationPreviewResponse,
)
@limiter.shared_limit("30/minute", scope="org_members.preview_invitation")
async def preview_invitation(
    request: Request,
    payload: InvitationPreviewRequest,
    db: AsyncSession = Depends(get_db),
):
    return await _preview(db, payload.token)


@router.post("/invitations/accept", response_model=TokenResponse)
@limiter.limit("10/minute")
async def accept_invitation(
    request: Request, payload: InvitationAcceptRequest, response: Response,
    db: AsyncSession = Depends(get_db),
):
    try:
        user = await invitation_service.accept_invitation(
            db, token=payload.token, username=payload.username, password=payload.password,
        )
    except invitation_service.InvitationUnavailable:
        raise _invitation_unavailable()
    except ConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    # A re-join in the second of a removal keeps that removal's cutoff (TBD-583).
    await wait_out_cutoff(user)
    access = create_access_token(user.id, user.org_id, user.role.value)
    # PR 2 (specs/2026-05-17-backend-session-model.md §5.4): write the
    # session family row BEFORE set_cookie. Fails
    # closed (503) on unreachable session store.
    #
    # Architect P1 finding on PR #306: the store write must also come
    # BEFORE ``db.commit()``. ``invitation_service.accept_invitation``
    # flushed (so ``user.id`` is set) but did NOT commit. If the session store is
    # down here, the 503 raises before commit, the open transaction
    # rolls back, and the invitation stays unconsumed — the user can
    # retry. Previous order (commit-then-store) consumed the invitation
    # on every store blip, permanently locking the invitee out.
    # 2026-05-18 session-stability refactor: invitation accept now
    # respects the inviter org's per-org session TTL setting on the
    # very first cookie issued — same source of truth as login,
    # /refresh, and the Google SSO callback.
    ttl_seconds = await get_org_session_ttl_seconds(db, user.org_id)
    refresh, _jti, _sid = await _issue_refresh_session(
        user.id, ttl_seconds=ttl_seconds
    )
    await db.commit()
    response.set_cookie(
        key="refresh_token",
        value=refresh,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite="lax",
        max_age=ttl_seconds,
        # Path=/ so the browser sends the cookie on regular page requests
        # (not just /api/v1/auth/refresh). Required for Next.js RSC to read
        # the cookie via /auth/verify. Mirrors the convention applied in
        # app/routers/auth.py (login, refresh rotation, logout, _issue_tokens,
        # google_callback).
        path="/",
    )
    # Active retirement of any pre-PR #211 ``refresh_token`` cookie at
    # the legacy ``Path=/api/v1/auth/refresh``. See
    # ``app/routers/auth.py:_clear_legacy_refresh_cookie`` for the full
    # rationale and the 2026-05-25 removal target.
    _clear_legacy_refresh_cookie(response)
    return TokenResponse(access_token=access)


@router.get("/members", response_model=ListEnvelope[MemberResponse])
async def list_members(
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Active members of the caller's org as a ``ListEnvelope`` so the
    settings/organization members table can sort + page server-side.
    Org-scoped count + page share the same filters."""
    total = await invitation_service.count_members(db, org_id=current_user.org_id)
    try:
        rows = await invitation_service.list_members(
            db,
            org_id=current_user.org_id,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail
        ) from exc
    return {
        "items": [_serialize_member(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.delete(
    "/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_interactive_session), Depends(load_rate_limit_overrides)],
)
# Bounds audit_events growth now that every refusal writes a row. The cheapest
# trigger needs no target row and no org state — an org admin looping
# DELETE /members/<own_id> hits the self-removal refusal every time — and there
# is no retention/purge job for audit_events. Deliberately generous: 30/minute
# is far beyond any real bulk removal through the UI, so it bounds a loop
# without constraining legitimate use. The audited org-admin sibling
# (orgs.py, org rename) carries 10/hour; removal is more routine, hence looser.
# TBD-441: `shared_limit`, not `limit`. The comment above states the bound's
# purpose is to cap `audit_events` growth and "bound a loop" -- both AGGREGATE
# properties -- while a plain `limit` bucketed per `{user_id}` and gave a loop
# over N members N private budgets. The stated intent and the actual behaviour
# disagreed; this makes the behaviour match the comment.
#
# NOTE the preview route above carries no path parameter either; it keeps
# `shared_limit` from when a deprecated GET shared its budget (TBD-738, TBD-751).
@limiter.shared_limit(dynamic_limit("org_members.remove_member", "30/minute"), scope="org_members.remove_member")
async def remove_member(
    user_id: int,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_org_admin),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    # Snapshot the actor's scalars BEFORE the try. The refusal path rolls
    # back, and Session.rollback() expires every loaded instance regardless of
    # expire_on_commit (database.py:89) — current_user is loaded on THIS
    # session (deps.py:52-55), so a later current_user.email read would
    # lazy-load and raise MissingGreenlet, turning the 409 into a 500 and
    # losing the audit row entirely. Pattern: admin_users.py:139-145.
    actor_id = current_user.id
    actor_email = current_user.email
    actor_org_id = current_user.org_id

    try:
        removed = await invitation_service.remove_member(
            db,
            org_id=actor_org_id,
            current_user=current_user,
            target_user_id=user_id,
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    except ConflictError as e:
        # EVERY refusal is audited, not just the superadmin one. Auditing a
        # single branch would make ABSENCE of a row uninterpretable: an
        # operator could not tell "nobody attempted a removal" from "someone
        # attempted one and hit a different guard".
        #
        # Columns, NOT the entity: a Row of plain scalars is a materialized
        # tuple with no identity-map entanglement, so it survives the rollback
        # below. select(User) followed by reading .role after the rollback is a
        # MissingGreenlet. Re-applies the org scope so a refusal audit can
        # never read a foreign-org row. Safe to query here because the
        # service raises before any mutation or flush.
        #
        # A locking read, like the service's own: a plain one answers from the
        # snapshot the request opened first, so a role changed while it waited
        # would be recorded next to a reason that contradicts it.
        row = (
            await db.execute(
                select(User.role, User.is_active, User.email, Organization.name)
                .join(Organization, Organization.id == User.org_id)
                .where(User.id == user_id, User.org_id == actor_org_id)
                .with_for_update(of=User)
            )
        ).first()
        # Label-addressed, not positional: reordering the columns above must
        # not silently re-map these. `row.role` is a Role enum even on a
        # columns-only SELECT — SQLAlchemy attaches the Enum result processor
        # to the column expression's type, so this behaves identically on
        # MySQL and SQLite. Same shape as the production path at
        # import_service.py:80-88.
        target_role = row.role.value if row else None
        target_is_active = row.is_active if row else None
        target_email = row.email if row else None
        target_org_name = row.name if row else None

        # ⚠ Rollback BEFORE the audit write, not after.
        #
        # Reversing the two makes this request block ITSELF: the service locked
        # the actor's row, and the audit row's foreign key on the actor needs
        # it from a second session. That insert waits until the lock wait times
        # out, record_audit_event SWALLOWS the error (audit_service.py), and
        # the audit row vanishes silently. It would also hold two pooled
        # connections per refusal.
        #
        # get_db only closes, never rolls back, so this must be explicit.
        # Fenced on MySQL (test_member_removal_mysql.py) and, for the SQLite
        # suite, by source order (test_user_removal_door_allowlist.py).
        await db.rollback()

        logger.warning(
            "org.member.remove.failed",
            extra={
                "actor_user_id": actor_id,
                "target_org_id": actor_org_id,
                "target_user_id": user_id,
                "reason": e.code,
            },
        )
        # Independent session: the business txn is abandoned, but an attempt
        # against a protected member must be durable regardless
        # (audit_service.py:130-133).
        await audit_service.record_audit_event(
            session_factory,
            event_type="org.member.remove.failed",
            actor_user_id=actor_id,
            actor_email=actor_email,
            target_org_id=actor_org_id,
            target_org_name=target_org_name,
            request_id=_request_id(),
            ip_address=get_client_ip(request),
            outcome="failure",
            detail={
                "target_user_id": user_id,
                "target_email": target_email,
                "target_role": target_role,
                # Distinguishes "tried to lock one out" from "tried to remove
                # an already-locked-out one" — legible only because the
                # superadmin guard sits before the is_active early-return.
                "target_is_active": target_is_active,
                "reason": e.code,
            },
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    if removed is None:
        await db.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    target_email = removed.email
    org_name = await _stage_success_audit(
        db, request, current_user, "org.member.removed",
        {
            "target_user_id": removed.id,
            "target_email": target_email,
            "target_role": removed.role.value,
        },
    )
    await db.commit()
    background_tasks.add_task(_deliver_member_removed, target_email, org_name=org_name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
