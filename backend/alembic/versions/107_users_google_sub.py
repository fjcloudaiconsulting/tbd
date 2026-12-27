"""Google's stable account id on the user row (TBD-778).

Revision ID: 107_users_google_sub
Revises: 106_scheduler_audit_error_scrub
Create Date: 2026-12-27

    users.google_sub  VARCHAR(255) ascii_bin NULL, UNIQUE

Google sign-in matches on this id. No backfill: the id is only known at a
sign-in, so a NULL row is linked on its next one. The id is ASCII and
case-sensitive, so MySQL compares it byte for byte.

Live-safe: the nullable column is ``ALGORITHM=INSTANT`` and the unique index is
built in place. A downgrade drops the ids; rows are linked again after the next
upgrade.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql


revision: str = "107_users_google_sub"
down_revision: Union[str, None] = "106_scheduler_audit_error_scrub"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_UQ = "uq_users_google_sub"


def upgrade() -> None:
    op.add_column("users", sa.Column(
        "google_sub",
        sa.String(255).with_variant(
            mysql.VARCHAR(255, charset="ascii", collation="ascii_bin"), "mysql"
        ),
        nullable=True,
    ))
    op.create_unique_constraint(_UQ, "users", ["google_sub"])


def downgrade() -> None:
    op.drop_constraint(_UQ, "users", type_="unique")
    op.drop_column("users", "google_sub")
