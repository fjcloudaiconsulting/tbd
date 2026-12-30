"""Org-membership invitation lifecycle (L3.8).

Service-layer rules — keep these out of the router so they're testable in
isolation:

- Email is normalized to ``strip().lower()`` at every boundary.
- Lazy expiry cleanup: at create time, any pending row for the same
  ``(org_id, email)`` whose ``expires_at`` has passed gets ``open_email``
  nulled, freeing the unique slot. Saves a cron.
- Reactivation: if an existing soft-deleted user (``is_active=False``)
  exists in the same org, the invite is allowed and accept reactivates
  the user instead of creating a new one — preserves history.
- Member-removal guards: same-org only; cannot remove self; ADMIN cannot
  remove OWNER; cannot remove the last OWNER. Soft-delete +
  ``sessions_invalidated_at = now`` so old tokens die immediately.
- No cross-tenant oracle (BE-06): an address registered to ANOTHER org
  gets the same pending row and the same 201 as a new address; the router
  asks :func:`is_registered_elsewhere` and sends nothing, and accept
  refuses it. Per-org caps bound pending and newly created invitations.
- Lock order (TBD-727): the organizations row first, then invitation or user
  rows. Create, accept, revoke and member removal all call
  :func:`_lock_org` before they lock or write any of those, so two
  concurrent requests for one org never each hold the lock the other
  wants. Any new path here that locks both must keep this order. An audit
  row staged in the same transaction counts: its foreign keys lock the org
  row and the actor's user row (TBD-375).
- Last owner: member removal, the superadmin member edit and the user merge
  all go through :func:`lock_members`, which keeps that order and takes the
  user rows in id order (TBD-916).
"""

from __future__ import annotations

import datetime
from app._time import utcnow_naive

from sqlalchemy import and_, func, null, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import re

from app.models.invitation import Invitation
from app.models.user import Organization, Role, User
from app.schemas.auth import (
    USERNAME_MAX_LENGTH,
    USERNAME_MIN_LENGTH,
    USERNAME_PATTERN,
)
from app.security import decode_token, hash_password, session_cutoff, token_cutoff
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app.services.list_query import resolve_order_by
from app.security import run_bcrypt
from app.services.subscription_service import enforce_user_limit
from app.services.user_service import normalize_email as _normalize_email_shared


# Closed sort whitelists for the org Members + Pending-invitations tables
# (settings/organization). Keys are the public sort tokens the frontend
# sends; values are the columns to order by. Limited to UI-exposed columns.
_INVITATION_SORT_COLUMNS = {
    "email": Invitation.email,
    "role": Invitation.role,
    "created_at": Invitation.created_at,
    "expires_at": Invitation.expires_at,
}
_MEMBER_SORT_COLUMNS = {
    "username": User.username,
    "email": User.email,
    "role": User.role,
}


class InvitationUnavailable(Exception):
    """Raised when a preview/accept token is invalid, revoked, accepted,
    or expired. Routers translate this to 410 Gone with a single error
    code so the client can't distinguish between cases (no leaks)."""


INVITATION_TTL = datetime.timedelta(days=7)

# BE-06 per-org caps, on top of the per-IP ``org_members.invite`` limit.
# Revoked rows still count toward the daily cap, so revoke-and-re-invite of
# one address cannot churn without bound. Far above a household's needs.
MAX_PENDING_INVITATIONS = 20
MAX_INVITATIONS_PER_DAY = 50


class InvitationQuotaExceeded(Exception):
    """The org created ``MAX_INVITATIONS_PER_DAY`` invitations in the last
    24 hours. Routers translate this to 429."""


def _normalize_email(value: str) -> str:
    # Thin wrapper preserving the historical name used throughout this
    # module. The canonical implementation lives in user_service so
    # every user-creation site shares the same rule.
    return _normalize_email_shared(value)


async def _lock_org(db: AsyncSession, org_id: int, *, shared: bool = False) -> None:
    """Take the org row lock: step one of the module's lock order (TBD-727).

    Unconditional, unlike the seat check's own lock (live only with billing),
    so the order holds in every configuration. ``enforce_user_limit`` locks
    the same row again later in the transaction, which InnoDB grants at once.

    ``shared`` is the lock the audit row's foreign key takes anyway, taken
    early. An exclusive one would deadlock with a member's own insert, which
    locks the member first and the org second (TBD-375).
    """
    await db.execute(
        select(Organization.id)
        .where(Organization.id == org_id)
        .with_for_update(read=shared)
    )


async def lock_members(
    db: AsyncSession, org_id: int, *user_ids: int
) -> dict[int, User]:
    """Lock these members and the org's active owners, in the module's lock
    order, and return them by id as they are now. A missing id is not a member.

    For every change that can take an owner away: two of them then wait for each
    other, and the last-owner check must read these rows only
    (:func:`active_owner_count`). A plain read may answer from the snapshot the
    request opened before it waited.

    The first read only picks the ids. An owner it misses, promoted just now, can
    cause a refusal but never an org without an owner. The locking read goes by
    primary key, so it locks no range of the ``org_id`` index.
    """
    await _lock_org(db, org_id, shared=True)
    ids = (
        await db.scalars(
            select(User.id).where(
                User.org_id == org_id,
                or_(
                    User.id.in_(user_ids),
                    and_(User.role == Role.OWNER, User.is_active.is_(True)),
                ),
            )
        )
    ).all()
    locked = await db.scalars(
        select(User)
        .where(User.id.in_(ids))
        .order_by(User.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {user.id: user for user in locked}


def active_owner_count(members: dict[int, User]) -> int:
    """Active owners among the rows :func:`lock_members` returned."""
    return sum(user.role == Role.OWNER and user.is_active for user in members.values())


async def _clear_expired_open_invites(
    db: AsyncSession, *, org_id: int, email: str
) -> None:
    """Null `open_email` on expired pending rows for this (org, email)
    so the unique slot is free for a fresh invite."""
    now = utcnow_naive()
    await db.execute(
        update(Invitation)
        .where(
            Invitation.org_id == org_id,
            Invitation.email == email,
            Invitation.accepted_at.is_(None),
            Invitation.revoked_at.is_(None),
            Invitation.expires_at <= now,
            Invitation.open_email.isnot(None),
        )
        .values(open_email=None)
    )


async def create_invitation(
    db: AsyncSession,
    *,
    org_id: int,
    created_by: int,
    email: str,
    role: Role,
) -> Invitation:
    """Create a pending invitation. Caller must have already verified the
    requesting user has OWNER or ADMIN role."""
    norm = _normalize_email(email)
    # Lock order: org row before the invitation rows the lazy clear below
    # updates and the insert at the end writes (TBD-727).
    await _lock_org(db, org_id)

    # Reject if a user with that email exists ACTIVE in this org. Inactive
    # same-org user → reactivation, allowed. A user in ANOTHER org is not
    # revealed (BE-06): the row is created like any other, the router sends
    # nothing (``is_registered_elsewhere``), and accept refuses it
    # (multi-org out of scope).
    existing = (
        await db.execute(select(User).where(User.email == norm))
    ).scalar_one_or_none()
    if existing is not None:
        if existing.org_id == org_id and existing.is_active:
            raise ConflictError("This person is already a member of the org")
        # else: same-org soft-deleted → reactivation invite; other org →
        # undeliverable invite.

    # Lazy-clear expired pending rows so they don't block a fresh invite.
    await _clear_expired_open_invites(db, org_id=org_id, email=norm)

    # Active pending invite already in place?
    pending = (
        await db.execute(
            select(Invitation).where(
                Invitation.org_id == org_id,
                Invitation.open_email == norm,
            )
        )
    ).scalar_one_or_none()
    if pending is not None:
        raise ConflictError("This email is already invited")

    await _enforce_invitation_caps(db, org_id=org_id)
    # BE-23: no new invitation while the plan has no free seat.
    await enforce_user_limit(db, org_id)

    now = utcnow_naive()
    inv = Invitation(
        org_id=org_id,
        email=norm,
        open_email=norm,
        role=role,
        created_by=created_by,
        expires_at=now + INVITATION_TTL,
    )
    db.add(inv)
    try:
        await db.flush()
    except IntegrityError as e:
        # Lost the race — another request committed an invite for this
        # (org, email) between our pre-check and flush. The
        # `UNIQUE(org_id, open_email)` constraint is the source of
        # truth; surface as the same 409 the pre-check would have.
        await db.rollback()
        raise ConflictError("This email is already invited") from e
    # Hydrate server-default fields (created_at) so the caller can
    # serialize the row before commit without triggering a lazy load
    # under prod's async engine.
    await db.refresh(inv)
    return inv


async def _enforce_invitation_caps(db: AsyncSession, *, org_id: int) -> None:
    """Per-org pending and daily-creation caps (BE-06). ``db.scalar``, not
    ``db.execute``: the race test counts this function's ``execute`` calls."""
    pending = await count_pending_invitations(db, org_id=org_id)
    if pending >= MAX_PENDING_INVITATIONS:
        raise ConflictError(
            f"This organization already has {MAX_PENDING_INVITATIONS} pending "
            "invitations. Revoke some before sending more.",
            code="pending_invitation_cap",
        )
    # "Created in the last 24h" read off ``expires_at`` (app clock, set to
    # creation + INVITATION_TTL) rather than ``created_at`` (DB clock).
    created_after_expiry = utcnow_naive() + INVITATION_TTL - datetime.timedelta(days=1)
    created = await db.scalar(
        select(func.count())
        .select_from(Invitation)
        .where(Invitation.org_id == org_id, Invitation.expires_at > created_after_expiry)
    ) or 0
    if created >= MAX_INVITATIONS_PER_DAY:
        raise InvitationQuotaExceeded()


async def is_registered_elsewhere(db: AsyncSession, *, org_id: int, email: str) -> bool:
    """True iff ``email`` belongs to a user of ANOTHER org. Such an invitation
    is created (so the response cannot reveal it) but never delivered."""
    other = await db.scalar(
        select(User.id).where(User.email == _normalize_email(email), User.org_id != org_id)
    )
    return other is not None


def _pending_invitation_filters(org_id: int):
    """The pending-invitation WHERE clauses, shared by the page query and
    the COUNT so ``total`` can never drift from ``items`` (org-scoping
    contract in ``app.services.list_query``)."""
    now = utcnow_naive()
    return (
        Invitation.org_id == org_id,
        Invitation.accepted_at.is_(None),
        Invitation.revoked_at.is_(None),
        Invitation.expires_at > now,
    )


async def list_pending_invitations(
    db: AsyncSession,
    *,
    org_id: int,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[Invitation]:
    """Pending = not accepted, not revoked, not expired. Lazy expiry —
    rows past `expires_at` are filtered out here even if `open_email` is
    still set.

    ``sort_by`` is resolved against the closed ``_INVITATION_SORT_COLUMNS``
    whitelist (unknown key raises ``ValidationError`` → router 400);
    default is ``created_at`` desc with ``id`` desc as a stable
    tiebreaker. ``limit``/``offset`` page the result when supplied.
    """
    order_by = resolve_order_by(
        sort_by,
        sort_dir,
        allowed=_INVITATION_SORT_COLUMNS,
        default_key="created_at",
        default_dir="desc",
        tiebreaker=Invitation.id.desc(),
    )
    stmt = (
        select(Invitation)
        .where(*_pending_invitation_filters(org_id))
        .order_by(*order_by)
    )
    if limit is not None:
        stmt = stmt.limit(limit).offset(offset)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def count_pending_invitations(db: AsyncSession, *, org_id: int) -> int:
    """COUNT over the same filters as ``list_pending_invitations``."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(Invitation)
            .where(*_pending_invitation_filters(org_id))
        )
    ) or 0


async def revoke_invitation(
    db: AsyncSession, *, org_id: int, invitation_id: int
) -> Invitation | None:
    """Revoke a pending invitation. Caller must commit.

    Returns the row this call revoked, or ``None`` when it was already
    accepted or revoked, so the caller audits real changes only.
    """
    await _lock_org(db, org_id, shared=True)
    # A locking read: a plain one would answer from the snapshot the request
    # opened before it waited, and revoke an invitation accepted meanwhile.
    inv = (
        await db.execute(
            select(Invitation)
            .where(Invitation.id == invitation_id, Invitation.org_id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if inv is None:
        raise NotFoundError("Invitation")
    if inv.accepted_at is not None or inv.revoked_at is not None:
        return None
    inv.revoked_at = utcnow_naive()
    inv.open_email = None
    await db.flush()
    return inv


async def _resolve_pending(
    db: AsyncSession, *, token: str
) -> Invitation:
    """Decode the invitation token and load the live pending row, or
    raise :class:`InvitationUnavailable` (one error code, no info leak).
    """
    payload = decode_token(token)
    if payload is None or payload.get("type") != "invitation":
        raise InvitationUnavailable()
    try:
        invitation_id = int(payload["sub"])
        token_email = _normalize_email(str(payload["email"]))
    except (KeyError, ValueError, TypeError):
        raise InvitationUnavailable()

    inv = (
        await db.execute(select(Invitation).where(Invitation.id == invitation_id))
    ).scalar_one_or_none()
    if inv is None:
        raise InvitationUnavailable()
    if inv.email != token_email:
        # Token reused against a row whose email was changed — refuse.
        raise InvitationUnavailable()
    now = utcnow_naive()
    if inv.accepted_at is not None or inv.revoked_at is not None or inv.expires_at <= now:
        raise InvitationUnavailable()
    return inv


async def preview_invitation(db: AsyncSession, *, token: str) -> dict:
    """Return public-safe metadata for the accept-invite page. Raises
    :class:`InvitationUnavailable` for any non-pending state."""
    inv = await _resolve_pending(db, token=token)
    org = (
        await db.execute(
            select(Organization).where(Organization.id == inv.org_id)
        )
    ).scalar_one()
    existing = (
        await db.execute(select(User).where(User.email == inv.email))
    ).scalar_one_or_none()
    is_reactivation = (
        existing is not None
        and existing.org_id == inv.org_id
        and not existing.is_active
    )
    return {
        "org_name": org.name,
        "email": inv.email,
        "role": inv.role.value,
        "is_reactivation": is_reactivation,
        "existing_username": existing.username if is_reactivation else None,
    }


async def accept_invitation(
    db: AsyncSession,
    *,
    token: str,
    username: str,
    password: str,
) -> User:
    """Accept the invitation. Either creates a new user (and marks the
    invitation accepted) or reactivates an existing soft-deleted same-org
    user. Raises :class:`InvitationUnavailable` for any non-pending
    state, :class:`ConflictError` for username collisions on new users.
    Caller must commit the session.
    """
    invitation_id = _decode_id_or_raise(token)
    # Lock order: org row first, then the invitation row (TBD-727). A plain
    # read finds the org; the locked read below re-fetches the row, and its
    # ``org_id`` filter refuses a row that no longer matches the lock taken.
    org_id = await db.scalar(
        select(Invitation.org_id).where(Invitation.id == invitation_id)
    )
    if org_id is None:
        raise InvitationUnavailable()
    await _lock_org(db, org_id)
    inv = (
        await db.execute(
            select(Invitation)
            .where(Invitation.id == invitation_id, Invitation.org_id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if inv is None:
        raise InvitationUnavailable()
    # Re-run the full pending guard inside the lock — protects against a
    # racing accept that flipped the state between decode and lock.
    payload = decode_token(token)
    if (
        payload is None
        or payload.get("type") != "invitation"
        or _normalize_email(str(payload.get("email", ""))) != inv.email
    ):
        raise InvitationUnavailable()
    now = utcnow_naive()
    if inv.accepted_at is not None or inv.revoked_at is not None or inv.expires_at <= now:
        raise InvitationUnavailable()

    existing = (
        await db.execute(select(User).where(User.email == inv.email))
    ).scalar_one_or_none()

    # BE-23: reactivation and a new user both add an active member, so the
    # seat check runs here, under the org lock it takes, before either
    # writes. Every other case is refused below regardless.
    if existing is None or (existing.org_id == inv.org_id and not existing.is_active):
        await enforce_user_limit(db, inv.org_id)

    if existing is not None and existing.org_id == inv.org_id and not existing.is_active:
        # An invitation carries an ORG role and must never write the PLATFORM
        # flag — in either direction. REFUSE rather than clear: this endpoint is
        # unauthenticated (public route POST /api/v1/orgs/invitations/accept),
        # and clearing here would make it the only path in the codebase able to
        # drive count(is_superadmin) to 0.
        #
        # ⚠ TBD-365 CHANGED THE REASON, NOT THE RULING. Until TBD-365 the
        # bootstraps in auth.py::register and auth.py::google_callback counted
        # THIS FLAG, so reaching 0 re-armed them and minted a superadmin for
        # the next arbitrary signup. They now count ROWS (user_count == 0), so
        # reaching 0 arms nothing. The refusal stands on its own ground: an
        # invitation carries an ORG role, this endpoint is unauthenticated, and
        # a public route must never write a platform flag in either direction.
        # Do not delete this guard on the grounds that the bootstrap coupling
        # is gone. Matches admin_users_service.py and
        # admin_org_members_service.update_member, which both refuse rather than
        # mutate a superadmin. Recovery is out-of-band, as every superadmin grant
        # already is.
        #
        # Raised BEFORE any attribute assignment on ``existing`` so a refused
        # accept leaves the user row untouched and ``inv.accepted_at`` still
        # None: no autoflush can persist a partial reactivation, and the org
        # admin can still revoke the invitation.
        if existing.is_superadmin:
            raise ConflictError(
                "This account holds a platform role and cannot be reactivated "
                "through an organization invitation. Contact platform support."
            )
        # Reactivation: keep the row, refresh credentials, kill old
        # sessions atomically with marking the invite accepted.
        existing.is_active = True
        existing.role = inv.role
        existing.password_hash = await run_bcrypt(hash_password, password)
        # The invite proved the mailbox again and replaces the credentials, the
        # Google link included. ``null()`` as in ``auth.reset_password``.
        existing.google_sub = null()
        # Whole-second session cutoff. The router mints an access token and
        # a refresh session immediately after this returns, and both stamp
        # "iat": int(now.timestamp()) — floored to a whole second. Every
        # validator (deps.get_current_user, deps.get_current_user_optional,
        # auth./refresh) compares `token_issued_at < token_cutoff(user)`
        # with a strict `<`, and token_cutoff is max(password_changed_at,
        # sessions_invalidated_at). A microsecond-bearing cutoff therefore
        # rejects the very credentials this request just issued.
        #
        # BOTH columns must be floored: max() means flooring only one lets
        # the other supply the identical sub-second cutoff.
        #
        # Floored at the WRITE site, not inside token_cutoff: these are
        # fsp-0 MySQL DATETIME columns and MySQL 8.0's default sql_mode
        # ROUNDS fractional seconds on insert (measured on 8.0.46 — .5+
        # rounds up to the next second). Truncating on read cannot undo a
        # value that was already rounded UP past the token's iat.
        #
        # Never LOWER a cutoff already there: ``remove_member`` writes the
        # next whole second, and flooring a re-join in that same second back
        # down to it would revive a token from before the removal. The router
        # then waits such a cutoff out before minting (TBD-583).
        cutoff = max(now.replace(microsecond=0), token_cutoff(existing).replace(tzinfo=None))
        existing.password_changed_at = cutoff
        existing.sessions_invalidated_at = cutoff
        existing.email_verified = True
        inv.accepted_at = now
        inv.open_email = None
        await db.flush()
        return existing

    if existing is not None:
        # Email belongs to a foreign org or active same-org member.
        # Safety net — _create_invitation already guards this, but a
        # racing membership change could land here.
        raise InvitationUnavailable()

    # New user — enforce the strict username constraints from
    # RegisterRequest. Reactivation skips this check (existing legacy
    # usernames keep working; the user can't change it via this flow).
    if (
        len(username) < USERNAME_MIN_LENGTH
        or len(username) > USERNAME_MAX_LENGTH
        or not re.fullmatch(USERNAME_PATTERN, username)
    ):
        raise ValidationError(
            f"Username must be {USERNAME_MIN_LENGTH}-{USERNAME_MAX_LENGTH} chars "
            "and contain only letters, digits, dot, underscore, hyphen.",
        )

    # Username uniqueness is a DB constraint — let the flush raise
    # IntegrityError, then surface as ConflictError.
    user = User(
        org_id=inv.org_id,
        username=username,
        email=inv.email,
        password_hash=await run_bcrypt(hash_password, password),
        role=inv.role,
        is_superadmin=False,
        is_active=True,
        email_verified=True,
    )
    db.add(user)
    try:
        await db.flush()
    except Exception as e:  # SQLAlchemy IntegrityError or similar
        await db.rollback()
        raise ConflictError("That username is already taken") from e

    inv.accepted_at = now
    inv.open_email = None
    db.add(inv)
    await db.flush()
    return user


def _decode_id_or_raise(token: str) -> int:
    """Quick decode — full validation happens inside the lock."""
    payload = decode_token(token)
    if payload is None or payload.get("type") != "invitation":
        raise InvitationUnavailable()
    try:
        return int(payload["sub"])
    except (KeyError, ValueError, TypeError):
        raise InvitationUnavailable()


# ── members ────────────────────────────────────────────────────────────────


async def list_members(
    db: AsyncSession,
    *,
    org_id: int,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[User]:
    """Active users in this org, deterministic order for the UI.

    ``sort_by`` is resolved against the closed ``_MEMBER_SORT_COLUMNS``
    whitelist (unknown key raises ``ValidationError`` → router 400);
    default is ``username`` asc with ``id`` asc as a stable tiebreaker.
    ``limit``/``offset`` page the result when supplied.
    """
    order_by = resolve_order_by(
        sort_by,
        sort_dir,
        allowed=_MEMBER_SORT_COLUMNS,
        default_key="username",
        default_dir="asc",
        tiebreaker=User.id.asc(),
    )
    stmt = (
        select(User)
        .where(User.org_id == org_id, User.is_active.is_(True))
        .order_by(*order_by)
    )
    if limit is not None:
        stmt = stmt.limit(limit).offset(offset)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def count_members(db: AsyncSession, *, org_id: int) -> int:
    """COUNT over the same filters as ``list_members``."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(User)
            .where(User.org_id == org_id, User.is_active.is_(True))
        )
    ) or 0


# Machine-readable refusal codes. The router branches on ``e.code`` to write
# the ``org.member.remove.failed`` audit row and reuses the code verbatim as
# ``detail.reason``, so there is exactly one spelling of each fact. Mirrors
# admin_users_service.py:95-97.
#
# ⚠ EVERY ConflictError raised by ``remove_member`` carries one, deliberately.
# Auditing only a subset would make ABSENCE of a row uninterpretable — an
# operator could not distinguish "nobody attempted a removal" from "someone
# attempted one and hit a different guard".
CODE_TARGET_IS_SELF = "self_removal"
CODE_TARGET_IS_SUPERADMIN = "target_is_platform_superadmin"
CODE_OWNER_REMOVAL_REQUIRES_OWNER = "owner_removal_requires_owner"
CODE_LAST_ACTIVE_OWNER = "last_active_owner"


async def remove_member(
    db: AsyncSession,
    *,
    org_id: int,
    current_user: User,
    target_user_id: int,
) -> User | None:
    """Soft-delete + session invalidation. Caller must commit.

    Returns the member this call removed, or ``None`` when they were already
    inactive, so the caller audits and emails real removals only.

    Every ``ConflictError`` raised here carries a ``code`` from the ``CODE_*``
    constants above; the router audits all of them.
    """
    if target_user_id == current_user.id:
        raise ConflictError("You cannot remove yourself", code=CODE_TARGET_IS_SELF)

    # The actor's row is locked too: the caller's audit row locks it anyway
    # (foreign key), and two admins removing each other would otherwise
    # deadlock there.
    members = await lock_members(db, org_id, current_user.id, target_user_id)
    target = members.get(target_user_id)
    if target is None:
        raise NotFoundError("Member")

    # A platform superadmin is not an ordinary org member (TBD-364).
    #
    # Placed BEFORE the is_active early-return below on purpose:
    # (is_superadmin=True, is_active=False) is exactly the state the unguarded
    # path produced, and answering 204 there would silence the one signal that
    # reveals the lockout. Both siblings order it the same way —
    # admin_users_service.delete_user's guard precedes its is_active
    # precondition, and
    # admin_org_members_service.update_member's precedes its no-op computation.
    #
    # Also precedes the two OWNER guards below so the STRONGEST protection is
    # the one reported. Not hoisted above the self-check: a superadmin removing
    # themselves should still read "You cannot remove yourself".
    #
    # There is no in-app undo. accept_invitation refuses to reactivate a
    # superadmin (see its ConflictError) and there is no promotion endpoint —
    # is_superadmin is
    # only ever set at construction, in auth.py::register,
    # auth.py::google_callback and this module's accept_invitation. (Cited by
    # FUNCTION, not line: the previous line numbers here drifted by 500+ lines
    # and were silently wrong. The set is pinned by
    # tests/auth/test_superadmin_bootstrap_predicate.py.) A removal that
    # lands here is permanent and recoverable only by direct SQL (TBD-377).
    if target.is_superadmin:
        raise ConflictError(
            "This member holds a platform role and cannot be removed from the "
            "organization. Contact platform support.",
            code=CODE_TARGET_IS_SUPERADMIN,
        )

    if not target.is_active:
        # Already removed — keep idempotent.
        return None

    # ADMIN cannot remove OWNER. Only OWNER can remove OWNER.
    if target.role == Role.OWNER and current_user.role != Role.OWNER:
        raise ConflictError(
            "Only an owner can remove another owner",
            code=CODE_OWNER_REMOVAL_REQUIRES_OWNER,
        )

    # Cannot remove the last active OWNER, even if requester is OWNER.
    if target.role == Role.OWNER and active_owner_count(members) <= 1:
        raise ConflictError(
            "Cannot remove the last owner of the organization",
            code=CODE_LAST_ACTIVE_OWNER,
        )

    target.is_active = False
    # The next whole second, as in admin_org_members_service.update_member (TBD-583).
    target.sessions_invalidated_at = session_cutoff()
    await db.flush()
    return target
