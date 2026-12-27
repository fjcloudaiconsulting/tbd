import enum
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean, DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint, func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.session_state import ascii_id


# Single source of truth for the avatar_url length ceiling. The DB column,
# the ProfileUpdate schema, and the Google SSO guard all import this so a
# future bump only happens in one place (plus an Alembic ALTER migration).
AVATAR_URL_MAX_LENGTH = 2048


class Role(str, enum.Enum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Organization(Base):
    __tablename__ = "organizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    billing_cycle_day: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Track E: when True, org admins can call POST /accounts/{id}/adjust-balance
    # to set an account balance directly (every adjustment still generates a
    # real, audited transaction so the trail stays intact). OFF by default —
    # this is a deliberate escape hatch from the "balance is derived from
    # transactions" invariant.
    allow_manual_balance_adjustment: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="0", default=False
    )
    # TBD-325 PR 2: a CACHE of ``accounts.currency``, never a second source of
    # truth. Written in exactly ONE place --
    # ``currency_service.assert_org_currency_allows``, in the
    # ``existing is None`` branch, inside the gap lock it already holds.
    #
    # NULLABLE WITH NO server_default, deliberately. A default would
    # manufacture the "org says EUR, accounts say GBP" divergence for every
    # existing row on migration day. NULL means "unknown / not single-currency",
    # and the scoping predicate returns ``true()`` for it -- byte-identical to
    # pre-PR behaviour.
    primary_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    users: Mapped[list["User"]] = relationship(back_populates="organization")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("google_sub", name="uq_users_google_sub"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False
    )
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    first_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(
        String(AVATAR_URL_MAX_LENGTH), nullable=True
    )
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    # TBD-361. An UNPROVEN claim on an address: what the user typed into the
    # email field, held here until they click the link we mail to it. The
    # live, verified ``email`` above and the user's session are untouched
    # until then, which is what stops a typo destroying the account.
    #
    # ⚠ CLEARED FOR EXACTLY SIX REASONS, and nothing else. These are REASONS,
    # not functions: 4, 5 and 6 all route through
    # ``auth._abandon_pending_email``, and reason 2 now has two endpoints
    # behind it.
    #   1. promotion            (``auth.verify_email``, on the promoting branch)
    #   2. explicit cancel      (``DELETE /users/me/pending-email``, and since
    #                            TBD-362 also
    #                            ``DELETE /admin/users/{id}/pending-email``)
    #   3. overwrite            (a later ``PUT /users/me``, last write wins --
    #                            and since TBD-362 also a later
    #                            ``POST /admin/users/{id}/email-change``)
    #   4. promote-time conflict abort (another row took the address first)
    #   5. promote-time IntegrityError backstop (lost the race between the
    #                            uniqueness SELECT and the commit; MySQL only)
    #   6. promote-time PROVENANCE abort (TBD-362): an ADMIN-INITIATED token
    #                            met a row that has since become verified, so
    #                            the claim can never legitimately promote and
    #                            is dropped rather than left armed for the
    #                            rest of its 24h TTL
    #
    # NOT cleared by token expiry, by ``reset_password``, or by deactivation.
    # A stale claim is inert: every verification-token mint site reads
    # ``email``, so nothing can resurrect it, and the guard in
    # ``verify_email`` compares the token's claim against THIS column's
    # current value -- so a superseded claim's link is refused with no
    # revocation list.
    #
    # Deliberately NOT unique and not indexed; see 080_pending_email.
    pending_email: Mapped[str | None] = mapped_column(String(120), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[Role] = mapped_column(
        Enum(Role, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=Role.OWNER,
    )
    is_superadmin: Mapped[bool] = mapped_column(default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    # Founding-members program (2026-06-22). True for every user created
    # during the founder window; server_default "1" grandfathers all
    # existing rows (the pre-launch testers are the most-founding members).
    # Soft cap (1000 is a marketing number) — no gating at registration.
    is_founder: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="1", default=True
    )
    password_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # BE-03. When a password was last reset through the emailed link (naive
    # UTC). ``password_changed_at`` also moves on an in-app change, so it
    # cannot tell the two apart. For 72 hours after it the email-code MFA
    # fallback is refused, even when opted in: whoever reset the password
    # through the mailbox must not complete the sign-in through it too.
    password_reset_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    sessions_invalidated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # False for users created via Google SSO who have not yet set a real
    # password (the SSO flow stores a random `secrets.token_urlsafe(32)`
    # hash they cannot use). Once a user calls POST /me/password the flag
    # flips True permanently and the standard "current password required"
    # check kicks in. Default True so every existing row stays on the
    # normal change-password path.
    password_set: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    # Google's stable account id (OIDC ``sub``). Google sign-in matches on it;
    # NULL means "not linked yet", and the next sign-in with this row's email
    # links it (``auth._link_google_sub``).
    #
    # Cleared when a mailbox proof starts the credentials over: an email change,
    # a password reset by link, a reactivation through an invitation. Kept on
    # deactivation, so an admin's Reactivate does not open the row to a new link.
    google_sub: Mapped[str | None] = mapped_column(ascii_id(255), nullable=True)
    # Single-use, 5-minute step-up proof issued by the SSO step-up
    # callback (POST /api/v1/auth/sso-stepup/initiate → callback), stored
    # as `f"{action}:{sha256(token)}"` so it authorizes ONE action (TBD-390)
    # and the row never holds a presentable token (DB-06). Read
    # and written only through `app.auth.stepup`; consumed atomically on
    # first use; expiry is hard.
    stepup_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stepup_token_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    totp_secret: Mapped[str | None] = mapped_column(String(256), nullable=True)
    recovery_codes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # BE-03. Whether a code mailed to ``email`` may stand in for TOTP at
    # sign-in. Off until the user turns it on (with a second factor), so the
    # mailbox alone cannot defeat the authenticator; existing rows start off.
    mfa_email_fallback: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="0", default=False
    )
    # L3.3 first-run wizard: NULL means the user has not finished the
    # onboarding flow yet; a timestamp means "completed at <ts>". The
    # frontend redirects to ``/onboarding`` while this is NULL. The
    # ``POST /api/v1/users/me/onboarding/complete`` endpoint sets it.
    # Existing rows are backfilled with ``created_at`` by migration 041.
    onboarded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    # Founding-members program: last authenticated activity, stamped
    # (throttled) by get_current_user via an independent session. Tracked
    # now; the "lose founder status after 30 days idle" rule ships with
    # payments. NULL until first stamped.
    last_active_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    organization: Mapped["Organization"] = relationship(back_populates="users")
