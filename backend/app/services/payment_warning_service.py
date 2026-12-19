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
from app.services.account_balance_forecast_service import LIABILITY_SLUGS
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
    pay_cat_slugs = {
        c.id: c.slug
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

    # Active accounts by currency, once: a payment-category warning only
    # makes sense when the booking it hints at is even possible — a
    # credit_card_payment row with no card in its currency, or a transfer
    # row with no second account to transfer to, is just a category, not a
    # misbooked payment.
    active_accounts = (
        await db.execute(
            select(Account.id, Account.currency, AccountType.slug)
            .join(AccountType, Account.account_type_id == AccountType.id)
            .where(
                Account.org_id == org_id,
                Account.is_active.is_(True),
            )
        )
    ).all()
    active_ids = {a_id for a_id, _ccy, _slug in active_accounts}
    accounts_in_ccy: dict[str, int] = {}
    card_ccys: set[str] = set()
    for _id, ccy, type_slug in active_accounts:
        c = normalise_currency(ccy)
        accounts_in_ccy[c] = accounts_in_ccy.get(c, 0) + 1
        if type_slug == "credit_card":
            card_ccys.add(c)

    def _other_accounts_in_ccy(ccy: str, own_account_id: int) -> int:
        return accounts_in_ccy.get(ccy, 0) - (1 if own_account_id in active_ids else 0)

    def _category_warning_allowed(cat_id, account_id: int, ccy: str) -> bool:
        slug = pay_cat_slugs.get(cat_id)
        if slug == "credit_card_payment":
            return ccy in card_ccys
        if slug == "transfer":
            return _other_accounts_in_ccy(ccy, account_id) >= 1
        return False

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
    # The expense side is a NON-liability account only (an expense on one
    # card matching income on another card is a card-to-card move, not the
    # paid-from-your-bank shape this warning exists for), and bank-bound
    # rows are out on both sides: _link_pair raises transaction_bound for
    # them, so pairing them could never succeed.
    expenses = [
        r for r in rows
        if r[0].type == TransactionType.EXPENSE
        and r[3] not in LIABILITY_SLUGS
        and r[0].bound_bank_tx_id is None
        and r[0].bind_prev_status is None
    ]
    card_incomes = [
        r for r in rows
        if r[0].type == TransactionType.INCOME
        and r[3] == "credit_card"
        and r[0].bound_bank_tx_id is None
        and r[0].bind_prev_status is None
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
                currency=normalise_currency(x[1]),
                date=tx.date,
                description=tx.description,
                account_name=y[2],
                expense_account_name=x[2],
                income_account_name=y[2],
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
    for tx, ccy, account_name, _slug in leftovers:
        if _category_warning_allowed(
            tx.category_id, tx.account_id, normalise_currency(ccy)
        ):
            warnings.append(
                PaymentWarning(
                    kind="transfer_category_counted",
                    amount=Decimal(str(tx.amount)),
                    currency=normalise_currency(ccy),
                    date=tx.date,
                    description=tx.description,
                    account_name=account_name,
                    transaction_id=tx.id,
                )
            )

    # ── 3. recurring_not_transfer ──
    if pay_cat_slugs:
        recs = (
            await db.execute(
                select(RecurringTransaction, Account.name, Account.currency)
                .join(Account, RecurringTransaction.account_id == Account.id)
                .where(
                    RecurringTransaction.org_id == org_id,
                    active_series_filter(),
                    RecurringTransaction.type != "transfer",
                    RecurringTransaction.category_id.in_(pay_cat_slugs),
                )
                .order_by(RecurringTransaction.id)
            )
        ).all()
        for r, account_name, r_ccy in recs:
            c = normalise_currency(r_ccy)
            if not _category_warning_allowed(r.category_id, r.account_id, c):
                continue
            warnings.append(
                PaymentWarning(
                    kind="recurring_not_transfer",
                    amount=Decimal(str(r.amount)),
                    currency=c,
                    description=r.description,
                    account_name=account_name,
                    recurring_id=r.id,
                )
            )

    return warnings
