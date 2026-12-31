"""Recurring templates: the day auto-settle was turned on (TBD-512).

Revision ID: 108_recurring_auto_settle_from
Revises: 107_users_google_sub
Create Date: 2026-12-30

One change on ``recurring_transactions``:

    auto_settle_from  DATE NULL

``update_recurring`` writes it when auto-settle goes from off to on and clears
it when it goes off. Payments due before it are never settled automatically.

Live-safe: a nullable column is ``ALGORITHM=INSTANT`` on MySQL 8. No backfill:
nothing records when an existing series was switched on, and NULL means no
bound, which is how every series behaved before.

⚠ A downgrade forgets the days, so the next generation run settles the older
pending payments they were holding back.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "108_recurring_auto_settle_from"
down_revision: Union[str, None] = "107_users_google_sub"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "recurring_transactions",
        sa.Column("auto_settle_from", sa.Date(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("recurring_transactions", "auto_settle_from")
