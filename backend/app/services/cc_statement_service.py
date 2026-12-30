"""Org-batched CC ledger loader + statement-outstanding helper.

CC Statement Alerts V1, Task 3. DB-facing counterpart to the pure math in
``cc_forecast_service`` (kept DB-free per its own docstring): this module
owns the query, ``cc_forecast_service`` owns the arithmetic.

``statement_outstanding`` computes a card's owed-at-close amount using the
EXACT same ledger reconstruction the Slice 3 forecast synthesis uses
(``projection_kernel.baseline``'s
credit-card block), so the close-day alert (Task 9) and the forecast agree on
what the card owed at that close. What comes in after it (a payment, a refund)
lowers the forecast's payment only (TBD-904).
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import Transaction
from app.services import cc_forecast_service as ccf
from app.services.transaction_filters import (
    balance_contribution_filter,
    effective_period_date_expr,
    signed_amount_expr,
)


async def load_cc_ledgers(
    db: AsyncSession,
    org_id: int,
    account_ids: list[int],
    up_to: date | None = None,
    *,
    filters: Sequence[ColumnElement[bool]] = (),
) -> dict[int, list[tuple[date, Decimal]]]:
    """Signed cash-basis ledger per account, batched across ``account_ids``.

    Reproduces the ledger query used by the forecast's credit-card
    synthesis verbatim: a ``case``-signed amount (income +, expense -),
    ``effective_period_date_expr()`` for cash-basis bucketing,
    ``balance_contribution_filter()`` (the reciprocal-link discriminator
    that keeps real transfer legs but drops reconcile-matched reverted
    duplicates), filtered by ``Transaction.org_id == org_id`` -- and
    deliberately NO ``TransactionStatus`` clause, matching the forecast's
    "settled activity through today, pending activity too" reconstruction.

    ``up_to`` is an OPTIONAL upper bound on ``effective_date``. When
    ``None`` (the default), no upper-bound filter is applied at all -- an
    unbounded fetch, which is what the forecast site uses, since a due
    cycle's ``payment_date`` is not guaranteed to fall on or after its own
    ``close_date`` (a same-month payment_day earlier than close_day can
    yield ``payment_date < close_date``), so no single horizon-derived date
    is safe to bound the fetch by. When a caller DOES pass ``up_to``, it
    must be >= every ``close_date`` that caller will later pass to
    ``cc_forecast_service.balance_at_close`` against this data, since rows
    with ``effective_date`` in ``(up_to, close_date]`` would otherwise be
    dropped before ``balance_at_close`` ever sees them. ``statement_outstanding``
    satisfies this trivially: it passes its own ``close_date`` as ``up_to``.

    ``filters`` are extra clauses on the rows: the pending ones
    ``projection_kernel`` leaves out.

    Returns ``{}`` for an empty ``account_ids`` (no accounts to batch).
    """
    if not account_ids:
        return {}

    eff_date = effective_period_date_expr()
    signed = signed_amount_expr()
    conditions = [
        Transaction.org_id == org_id,
        Transaction.account_id.in_(account_ids),
        balance_contribution_filter(),
        *filters,
    ]
    if up_to is not None:
        conditions.append(eff_date <= up_to)
    rows = (
        await db.execute(
            select(Transaction.account_id, eff_date.label("eff"), signed.label("signed"))
            .where(*conditions)
        )
    ).all()

    ledgers: dict[int, list[tuple[date, Decimal]]] = {}
    for account_id, eff, s in rows:
        ledgers.setdefault(account_id, []).append((eff, Decimal(str(s))))
    return ledgers


async def statement_outstanding(
    db: AsyncSession,
    org_id: int,
    account: object,
    close_date: date,
) -> Decimal:
    """Positive amount owed on ``account`` as-of ``close_date``.

    Single-card convenience wrapper over ``load_cc_ledgers`` +
    ``cc_forecast_service.balance_at_close`` /
    ``cc_forecast_service.outstanding_at_close`` -- the same reconstruction
    the forecast starts from; what came in since the close lowers only the
    forecast's payment. 0 when the card is paid off or in credit.
    """
    ledgers = await load_cc_ledgers(db, org_id, [account.id], close_date)
    b_k = ccf.balance_at_close(
        Decimal(str(account.opening_balance)),
        ledgers.get(account.id, []),
        close_date,
    )
    return ccf.outstanding_at_close(b_k)
