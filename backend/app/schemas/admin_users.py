"""Schemas for the admin user-management endpoints."""
from __future__ import annotations

from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    field_validator,
)

from app.schemas.email_address import reject_non_ascii_email


class UserMergeRequest(BaseModel):
    """Body for ``POST /api/v1/admin/users/merge``."""

    source_user_id: int = Field(gt=0, description="row to delete after merge")
    target_user_id: int = Field(gt=0, description="row that survives")


class UserMergeResponse(BaseModel):
    """Per-table count of rows reassigned during the merge."""

    source_user_id: int
    target_user_id: int
    counts: dict[str, int]


class AdminEmailChangeRequest(BaseModel):
    """Body for ``POST /api/v1/admin/users/{user_id}/email-change`` (TBD-362).

    ``new_email_confirm`` is a typed double entry because the operator is
    fixing a typo and a typo in the fix is the obvious failure mode. It is
    compared against ``new_email`` AFTER normalisation, not byte-for-byte: a
    byte comparison rejects a legitimate case difference and trains operators
    to paste both fields, which defeats the confirmation entirely.

    ``reason`` is REQUIRED because there is no user consent anywhere in this
    request, so the forensic note is the only contemporaneous account of why
    it happened.

    ⚠ ``EmailStr`` means a malformed address is a FastAPI **422** raised
    BEFORE the handler runs. There is therefore no handler-side
    ``400 invalid_email``, no audit row for one, and no such code on the
    wire — 422 is unaudited BY CONSTRUCTION, not by omission.
    ``normalize_email`` is ``value.strip().lower()`` and cannot reject
    anything. (``specs/2026-05-22-l4-4-admin-slices.md`` published an
    ``invalid_email`` row; it was wrong there too.)
    """

    # ⚠ max_length MUST match ``users.pending_email``'s String(120).
    # ``EmailStr`` alone accepts up to 254 characters, so a syntactically
    # VALID address longer than the column produced an unhandled 500 at
    # ``db.commit()`` -- DataError 1406. ⚠ The harm is the 500 itself, not a
    # missing audit row: this bound converts it into a 422, which is
    # unaudited BY CONSTRUCTION exactly like every other 422 here, because it
    # never reaches the handler.
    # ⚠⚠ The SQLite shards CANNOT see this: SQLite does not enforce
    # VARCHAR(n), so the whole suite stayed green against a 141-char address.
    # Same blindness class as the collation traps documented in this module.
    new_email: EmailStr = Field(max_length=120)
    new_email_confirm: EmailStr = Field(max_length=120)
    reason: str = Field(min_length=4, max_length=200)

    # DB-01: new addresses are ASCII only (see schemas/email_address.py).
    _check_email = field_validator("new_email", "new_email_confirm")(reject_non_ascii_email)


class AdminEmailChangeResponse(BaseModel):
    """Result of a successful admin-triggered email change.

    ``email_verified`` and ``email`` are echoed back deliberately: they are
    the two columns an operator is most likely to assume this endpoint moved,
    and it moves NEITHER. The response says so in the data rather than only
    in the docs.
    """

    user_id: int
    email: str
    email_verified: bool
    pending_email: str
    previous_pending_email: str | None


class AdminPendingEmailCancelResponse(BaseModel):
    """Result of ``DELETE /api/v1/admin/users/{user_id}/pending-email``.

    ⚠ Carries a body, and the route returns **200**, where the user-side
    sibling (``DELETE /users/me/pending-email``) returns **204**. The
    divergence is deliberate and must not be "harmonised": the operator needs
    to know whether anything was actually cleared, because the state they are
    recovering from is one they cannot otherwise observe.
    """

    cleared: bool


class AdminPasswordResetRequest(BaseModel):
    """Body for ``POST /api/v1/admin/users/{user_id}/password-reset`` (TBD-191).

    ``reason`` is REQUIRED because there is no user consent anywhere in this
    request, so the forensic note is the only contemporaneous account of why
    it happened.
    """

    # An unknown wire key is an operator typo, not data to drop silently:
    # refuse it rather than let a misspelled ``reason`` sail through.
    model_config = ConfigDict(extra="forbid")

    # strip_whitespace BEFORE the length check: "    " or "  ab  " must not
    # satisfy min_length and land a blank reason in the audit trail.
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=4, max_length=200)
    ]


class AdminPasswordResetResponse(BaseModel):
    """Result of ``POST /api/v1/admin/users/{user_id}/password-reset``.

    Carries the destination address only -- NEVER a token or a link. The
    link is a credential and reaches only the mailbox itself.
    """

    user_id: int
    email: str
