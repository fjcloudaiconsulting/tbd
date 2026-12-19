"""Read-only warnings for card payments (and other transfers) counted as
income/expense (TBD-851). A card payment is money moving between two of the
org's own accounts; when it is booked as an expense plus a matching card
income instead of a linked transfer, the card's spend is counted twice in
forecasts and budgets.

Detection only — this module never auto-links rows and never converts a
category. Three kinds, in precedence order (a row appears in at most one
warning):

1. ``unpaired_card_payment`` — an EXPENSE on one account and an INCOME on a
   credit-card account with the same amount, the same normalised currency,
   and dates within 5 days of each other: the textbook way to book "I paid
   the card" without linking it as a transfer.
2. ``transfer_category_counted`` — a transaction categorized Credit Card
   Payment or Transfer (the seeded standalone system categories) that still
   passes ``reportable_transaction_filter``, i.e. still counts in totals.
3. ``recurring_not_transfer`` — an ACTIVE template typed income or expense
   under one of those categories: every occurrence it generates lands as
   income/expense until the template is retyped.
"""

import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account, AccountType
from app.models.category import Category
from app.models.recurring import RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.schemas.forecast import PaymentWarning
from app.services.currency_service import normalise_currency
from app.services.recurring_filters import active_series_filter
from app.services.transaction_filters import (
    effective_period_date_expr,
    reportable_transaction_filter,
)

_PAYMENT_CATEGORY_SLUGS = ("credit_card_payment", "transfer")
_WINDOW_DAYS = 92
_MAX_PAIR_GAP_DAYS = 5


async def find_payment_warnings(
    db: AsyncSession, org_id: int, *, today: datetime.date
) -> list[PaymentWarning]:
    """Every place a payment/transfer is currently counted as income or
    expense, for the dashboard banner. Newest-first within each kind."""
    pay_cat_ids = {
        c.id
        for c in (
            await db.execute(
                select(Category).where(
                    Category.org_id == org_id,
                    Category.is_system.is_(True),
                    Category.slug.in_(_PAYMENT_CATEGORY_SLUGS),
                )
            )
        ).scalars().all()
    }

    eff = effective_period_date_expr()
    rows = (
        await db.execute(
            select(Transaction, Account.currency, Account.name, AccountType.slug)
            .join(Account, Transaction.account_id == Account.id)
            .join(AccountType, Account.account_type_id == AccountType.id)
            .where(
                Transaction.org_id == org_id,
                Transaction.status.in_(
                    [TransactionStatus.SETTLED, TransactionStatus.PENDING]
                ),
                reportable_transaction_filter(),
                eff >= today - datetime.timedelta(days=_WINDOW_DAYS),
                eff <= today,
            )
        )
    ).all()

    # ── 1. unpaired_card_payment ──
    expenses = [r for r in rows if r[0].type == TransactionType.EXPENSE]
    card_incomes = [
        r for r in rows
        if r[0].type == TransactionType.INCOME and r[3] == "credit_card"
    ]
    candidates = []
    for x in expenses:
        tx = x[0]
        for y in card_incomes:
            ty = y[0]
            if (
                tx.account_id != ty.account_id
                and tx.amount == ty.amount
                and normalise_currency(x[1]) == normalise_currency(y[1])
            ):
                gap = abs((tx.date - ty.date).days)
                if gap <= _MAX_PAIR_GAP_DAYS:
                    candidates.append((gap, tx.id, ty.id, x, y))
    # Greedy, smallest date gap first; each row pairs at most once.
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))
    used: set[int] = set()
    warnings: list[PaymentWarning] = []
    for _gap, xid, yid, x, y in candidates:
        if xid in used or yid in used:
            continue
        used.update((xid, yid))
        tx = x[0]
        warnings.append(
            PaymentWarning(
                kind="unpaired_card_payment",
                amount=Decimal(str(tx.amount)),
                date=tx.date,
                description=tx.description,
                account_name=y[2],
                expense_id=tx.id,
                income_id=y[0].id,
            )
        )

    # ── 2. transfer_category_counted ──
    leftovers = sorted(
        (r for r in rows if r[0].id not in used),
        key=lambda r: (r[0].date, r[0].id),
        reverse=True,
    )
    for tx, _ccy, account_name, _slug in leftovers:
        if tx.category_id in pay_cat_ids:
            warnings.append(
                PaymentWarning(
                    kind="transfer_category_counted",
                    amount=Decimal(str(tx.amount)),
                    date=tx.date,
                    description=tx.description,
                    account_name=account_name,
                    transaction_id=tx.id,
                )
            )

    # ── 3. recurring_not_transfer ──
    if pay_cat_ids:
        recs = (
            await db.execute(
                select(RecurringTransaction, Account.name)
                .join(Account, RecurringTransaction.account_id == Account.id)
                .where(
                    RecurringTransaction.org_id == org_id,
                    active_series_filter(),
                    RecurringTransaction.type != "transfer",
                    RecurringTransaction.category_id.in_(pay_cat_ids),
                )
                .order_by(RecurringTransaction.id)
            )
        ).all()
        for r, account_name in recs:
            warnings.append(
                PaymentWarning(
                    kind="recurring_not_transfer",
                    amount=Decimal(str(r.amount)),
                    description=r.description,
                    account_name=account_name,
                    recurring_id=r.id,
                )
            )

    return warnings
