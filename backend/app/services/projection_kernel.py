"""The one multi-month balance projection (TBD-599).

Shared by the dashboard's per-account month-end forecast
(``account_balance_forecast_service``) and, from later TBD-548 tickets, Plans.
Lifted verbatim from ``account_balance_forecast_service`` so the two surfaces
cannot disagree about what the books already say will happen:

  * pending rows, laid on their effective date;
  * un-materialised recurring occurrences (``occurrences_in_window``);
  * credit-card cycle and loan payment synthesis;
  * future-dated SETTLED rows, taken out of the day-0 seed and laid back on
    their own dates.

``baseline`` walks ``[walk_start .. horizon_end]`` one day at a time and emits
a point per day for months 0-23 (month 0 is ``walk_start``'s calendar month)
and through the first period however long it is, then a point per month-end.
The last point is always ``horizon_end``, so ``points[-1]`` IS the
projection's final running total.

Per account and per currency, never across currencies: every account has one
currency, and ``Baseline.currencies`` sums an account only into its own
currency's series.
"""

import datetime
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account, AccountType
from app.models.cc_cycle_payment import CcCyclePayment
from app.models.recurring import RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.services import cc_forecast_service, loan_forecast_service
from app.services.billing_service import (
    period_spend_window_end,
    resolve_period_for_read,
)
from app.services.cc_statement_service import load_cc_ledgers
from app.services.currency_service import normalise_currency
from app.services.date_utils import occurrences_in_window
from app.services.loan_service import compute_pmt
from app.services.recurring_filters import active_series_filter, remaining_occurrences
from app.services.transaction_filters import (
    balance_contribution_filter,
    effective_period_date_expr,
    non_reverted_transaction_filter,
    not_pending_of_series_filter,
)

# Months 0..DAILY_MONTHS-1 get one point per day; later months one point each.
DAILY_MONTHS = 24

Point = tuple[datetime.date, Decimal]

_CENTS = Decimal("0.01")


@dataclass
class AccountBaseline:
    account: Account
    type_slug: str | None
    balance: Decimal
    # Day 0's opening: ``balance`` less the future-dated settled rows laid back on their dates.
    seed: Decimal
    pending_delta: Decimal
    # (date, amount) lines behind the projection; amounts are signed for
    # recurring, and positive outflows for the CC and loan payments.
    cc_payments: list[Point]
    loan_payments: list[Point]
    # Interest the projection accrues on a loan (positive), on its due dates.
    loan_interest: list[Point]
    recurring_lines: list[Point]
    points: list[Point]
    # A card's due cycles as the payment synthesis billed them (TBD-793).
    cc_cycles: list[cc_forecast_service.CycleBill] = field(default_factory=list)
    # A validated schedule may start after the last daily point.
    deferred_loan_payment: Point | None = None
    # TBD-944: the two sides of ``pending_delta`` (pending_in - pending_out), both positive.
    pending_in: Decimal = Decimal("0")
    pending_out: Decimal = Decimal("0")
    # TBD-944: (date, outflow, paid account id) of the card and loan payments this
    # account funds. Already in its walk; listed so the row adds up on screen.
    payments_out: list[tuple[datetime.date, Decimal, int]] = field(default_factory=list)

    @property
    def end_balance(self) -> Decimal:
        return self.points[-1][1]


@dataclass
class Baseline:
    # The first period as resolved: rows are read from ``window_start``, and
    # future-dated settled rows are laid on their dates up to ``first_period_end``.
    window_start: datetime.date
    first_period_end: datetime.date
    walk_start: datetime.date
    horizon_end: datetime.date
    accounts: list[AccountBaseline]
    # currency -> points, summed over that currency's accounts only.
    currencies: dict[str, list[Point]]
    # recurring id -> dates of its un-materialised occurrences the walk booked (TBD-562).
    series_dates: dict[int, list[datetime.date]]


async def cc_payment_amounts(
    db: AsyncSession, cc_ids: list[int],
) -> dict[tuple[int, int, int], Decimal]:
    """Payment overrides for cards already scoped to the organization."""
    rows = (await db.execute(
        select(CcCyclePayment.account_id, CcCyclePayment.period_anchor_year,
               CcCyclePayment.period_anchor_month, CcCyclePayment.amount)
        .where(CcCyclePayment.account_id.in_(cc_ids))
    )).all()
    return {(aid, y, m): Decimal(str(amt)) for aid, y, m, amt in rows}


async def baseline(
    db: AsyncSession,
    org_id: int,
    *,
    today: datetime.date,
    horizon_end: datetime.date,
    exclude_recurring_ids: Iterable[int] = (),
    exclude_one_offs: bool = False,
    window_start: datetime.date | None = None,
    first_period_end: datetime.date | None = None,
) -> Baseline:
    """Project every active account of ``org_id`` up to ``horizon_end``.

    ``window_start`` and ``first_period_end`` bound the FIRST period. Omitted,
    they are the current billing period exactly as the dashboard resolves it
    (``current_window``), so overdue pending rows and un-materialised
    occurrences dated earlier in the period are kept and floored onto day 0
    (see ``_add_day_delta``) rather than dropped. ``first_period_end`` alone
    defaults to one month after ``window_start``. Later periods are
    consecutive whole months.

    ``exclude_recurring_ids`` drops those series entirely: their frontier
    (no projected occurrences) AND their already-generated PENDING rows,
    wherever those are read (pending deltas, CC ledgers and credits, the loan
    already-paid probe). Settled rows of the series are history and stay.
    ``exclude_one_offs`` drops the PENDING rows with no series in the same
    places (TBD-889).

    Future-dated SETTLED rows are laid on their own date only inside the
    first period; rows dated after it stay in the seed, the dashboard's
    long-standing convention. That is what makes the first period's month-end
    equal ``expected_month_end_balance`` whatever ``horizon_end`` is, and
    every later month-end reads the same as it would under that convention.
    """
    excluded = sorted(set(exclude_recurring_ids))
    left_in = ([not_pending_of_series_filter(excluded, or_of_none=exclude_one_offs)]
               if excluded or exclude_one_offs else [])
    if window_start is None:
        window_start, default_end = await current_window(db, org_id, today=today)
        first_period_end = first_period_end or default_end
    if first_period_end is None:
        first_period_end = (
            window_start + relativedelta(months=1) - datetime.timedelta(days=1)
        )

    # The series starts at the later of the window start and the clock: days
    # already behind us are current state, not a projection. The ``min`` is
    # NOT cosmetic: a past window has ``today > horizon_end``, and without the
    # clamp the walk is empty and ``points[-1]`` does not exist. Clamped, a
    # past window yields a one-point series whose single point IS the total.
    walk_start = min(max(window_start, today), horizon_end)

    accounts_result = await db.execute(
        select(Account, AccountType.slug)
        .join(AccountType, Account.account_type_id == AccountType.id)
        .where(
            Account.org_id == org_id,
            Account.is_active.is_(True),
        )
    )
    rows = accounts_result.all()

    # Aggregate pending transactions in the window by account. Sign by type:
    # income +, expense -. Include transfer legs (this is per-account balance
    # math, not reportable). Defensively exclude manual adjustments
    # (settled-only today).
    #
    # TBD-198: the aggregate groups by ``eff_date`` so the SAME rows can be
    # laid on the day they land. ``pending_by_account`` (the reported
    # ``pending_delta``) is the day map summed back up, never a second query.
    eff_date = effective_period_date_expr()
    pending_result = await db.execute(
        select(
            Transaction.account_id,
            Transaction.type,
            eff_date.label("eff"),
            func.coalesce(func.sum(Transaction.amount), Decimal("0")),
        )
        .where(
            Transaction.org_id == org_id,
            Transaction.status == TransactionStatus.PENDING,
            Transaction.is_manual_adjustment.is_(False),
            # TBD-272: a skipped (or rejected) PENDING row will never land.
            non_reverted_transaction_filter(),
            eff_date <= horizon_end,
            # TBD-858: a card's older pending purchases are still owed, and its
            # synthesized payment already bills them. Transfer legs stay out:
            # the other leg's account does not count its older row either.
            or_(
                eff_date >= window_start,
                and_(
                    Transaction.linked_transaction_id.is_(None),
                    Transaction.account_id.in_(
                        [a.id for a, slug in rows if slug == "credit_card"]
                    ),
                ),
            ),
            *left_in,
        )
        .group_by(Transaction.account_id, Transaction.type, "eff")
    )

    pending_by_account: dict[int, Decimal] = {}
    # TBD-944: the same aggregate kept as its two sides, each a positive
    # magnitude, so a card can print both instead of only the net.
    pending_in_by_account: dict[int, Decimal] = {}
    pending_out_by_account: dict[int, Decimal] = {}
    # Unfloored, for the loan's running balance across periods.
    pending_on: dict[int, list[Point]] = {}
    day_deltas: dict[int, dict[datetime.date, Decimal]] = {}
    for account_id, tx_type, eff, total in pending_result.all():
        delta = Decimal(str(total or 0))
        if tx_type == TransactionType.EXPENSE:
            delta = -delta
            pending_out_by_account[account_id] = (
                pending_out_by_account.get(account_id, Decimal("0")) - delta
            )
        else:
            pending_in_by_account[account_id] = (
                pending_in_by_account.get(account_id, Decimal("0")) + delta
            )
        pending_by_account[account_id] = (
            pending_by_account.get(account_id, Decimal("0")) + delta
        )
        pending_on.setdefault(account_id, []).append((_as_date(eff), delta))
        _add_day_delta(day_deltas, account_id, _as_date(eff), delta, walk_start)

    accounts_by_id = {acct.id: (acct, slug) for acct, slug in rows}

    # ── Upcoming recurring, keyed by ACCOUNT (TBD-198) ───────────────────────
    # All THREE guards are load-bearing and each removes a named, already-fixed
    # defect; dropping any one reintroduces it:
    #   * ``active_series_filter()``  — TBD-275: an exhausted instalment series
    #     keeps ``is_active = True`` (exhaustion is derived), so ``is_active``
    #     alone projects a finished 12-month plan forever.
    #   * ``budget=remaining_occurrences(r)`` — TBD-275: the fast-forward spends
    #     instalments just reaching the window, exactly as generation's
    #     unbounded catch-up loop does.
    #   * the ``materialised`` set — TBD-260: generation's own create-condition,
    #     negated. Without it every occurrence is counted twice the instant it
    #     is generated.
    #
    # There is deliberately NO clock predicate and NO ``next_due_date`` bound
    # beyond ``<= horizon_end``: ``next_due_date`` is a FRONTIER, not an
    # occurrence date. See ``forecast_service`` for the full argument.
    recurring_result = await db.execute(
        select(RecurringTransaction).where(
            RecurringTransaction.org_id == org_id,
            active_series_filter(),
            RecurringTransaction.next_due_date <= horizon_end,
            *([RecurringTransaction.id.not_in(excluded)] if excluded else []),
        )
    )
    recurring_items = list(recurring_result.scalars().all())

    materialised: set[tuple[int, datetime.date]] = set()
    if recurring_items:
        materialised_rows = await db.execute(
            select(Transaction.recurring_id, Transaction.date).where(
                Transaction.org_id == org_id,
                Transaction.recurring_id.in_([r.id for r in recurring_items]),
                Transaction.date >= window_start,
                Transaction.date <= horizon_end,
            )
        )
        materialised = {(rid, _as_date(d)) for rid, d in materialised_rows.all()}

    # The LINES are appended in the very same statement pair that books the day
    # delta, so the two cannot drift apart. A line carries the OCCURRENCE date
    # ``d``, not the day the delta is booked on (``_add_day_delta`` floors an
    # overdue occurrence onto ``walk_start``).
    #
    # TBD-600: a transfer series has TWO legs (``_recurring_legs``), booked
    # together per occurrence. The ``(recurring_id, date)`` materialised key
    # covers both generated legs, and ``exclude_recurring_ids`` drops both.
    # When one leg's account is inactive or unknown, only the other leg
    # projects: per-account truth, as for a single-leg series on an inactive
    # account, which projects nothing.
    #
    # TBD-789: a transfer's destination leg is ALSO kept apart, keyed like a
    # row id, so a card reads an un-generated leg exactly as it reads the
    # generated one: a credit toward its payment, from the first period on.
    recurring_lines_by_account: dict[int, list[Point]] = {}
    # The same lines split for the card synthesis: charges, and transfer-in
    # legs as ``(key, date, amount)`` credits.
    charges_by_account: dict[int, list[Point]] = {}
    transfer_in_by_account: dict[int, list[tuple]] = {}
    series_dates: dict[int, list[datetime.date]] = {}
    for r in recurring_items:
        legs = [(a, d) for a, d in _recurring_legs(r) if a in accounts_by_id]
        if not legs:
            continue  # template on an inactive/unknown account: no row to move
        for d in occurrences_in_window(
            r.next_due_date, r.frequency, window_start, horizon_end,
            budget=remaining_occurrences(r),
        ):
            if (r.id, d) in materialised:
                continue
            series_dates.setdefault(r.id, []).append(d)
            for account_id, delta in legs:
                _add_day_delta(day_deltas, account_id, d, delta, walk_start)
                recurring_lines_by_account.setdefault(account_id, []).append((d, delta))
                if r.type == "transfer" and account_id == r.to_account_id:
                    transfer_in_by_account.setdefault(account_id, []).append(
                        (("recurring", r.id, d), d, delta))
                else:
                    charges_by_account.setdefault(account_id, []).append((d, delta))

    # ── Credit-card projected-payment synthesis (Slice 3) ─────────────────────
    # Ephemeral in-memory deltas with provenance source="credit_card_payment":
    # on each resolved due date the source asset drops and the CC liability
    # moves toward zero. The synthesis is CONSERVING within a currency (the
    # source drops by exactly what the liability gains); cross-currency pairs
    # are skipped so the per-currency rollup never desyncs. One call threads
    # ``s_prev`` across every cycle of the horizon, so a multi-month window
    # needs nothing more than a later ``p_end``. A cycle due AFTER the first
    # period also bills the card's projected (not yet generated) recurring
    # charges, so a card subscription is paid off every month instead of
    # drifting; first-period cycles bill only real charges, as the dashboard
    # does, less the projected income on the card that is left after the
    # projected charges it offsets. A payment overdue today counts what came in
    # after its due date first (TBD-904).
    #
    # TBD-789: a recurring transfer INTO the card is a payment toward it, so
    # the synthesized payment of its cycle is lowered by it (never below
    # zero). A generated leg is a linked INCOME row, already in the ledger and
    # in ``credits``; an un-generated leg joins both the same way, in every
    # cycle, so the card is not paid twice before generation and the forecast
    # does not move when generation runs.
    cc_accounts = [
        acct for acct, slug in rows
        if slug == "credit_card"
        and acct.close_day is not None
        and acct.payment_source_account_id is not None
    ]
    cc_payments_by_account: dict[int, list[Point]] = {}
    cc_cycles_by_account: dict[int, list[cc_forecast_service.CycleBill]] = {}
    # TBD-944: the payments a source account FUNDS (card or loan), listed so
    # its row reconciles on screen: (due date, positive outflow, paid account).
    payments_out_by_account: dict[int, list[tuple[datetime.date, Decimal, int]]] = {}

    if cc_accounts:
        cc_ids = [a.id for a in cc_accounts]

        per_cycle_amounts = await cc_payment_amounts(db, cc_ids)

        # Single source of the CC ledger query (cc_statement_service):
        # UNBOUNDED (no up_to). A due cycle's payment_date is not
        # guaranteed to be >= its own close_date -- with payment_day <
        # close_day and payment_day_relative_month == 0 (same-month
        # payment), payment_date can fall BEFORE close_date. Bounding the
        # fetch at horizon_end would then drop ledger rows in
        # (horizon_end, close_date] that balance_at_close(close_date) needs,
        # silently under-counting outstanding.
        ledger_by_account = await load_cc_ledgers(
            db, org_id, cc_ids, filters=left_in,
        )

        credit_rows = (await db.execute(
            select(Transaction.id, Transaction.account_id, eff_date.label("eff"), Transaction.amount)
            .where(Transaction.org_id == org_id,
                   Transaction.account_id.in_(cc_ids),
                   Transaction.linked_transaction_id.is_not(None),
                   Transaction.type == TransactionType.INCOME,
                   balance_contribution_filter(),
                   *left_in)
        )).all()
        credits_by_account: dict[int, list[tuple]] = {}
        for cid, aid, eff, amt in credit_rows:
            credits_by_account.setdefault(aid, []).append((cid, eff, Decimal(str(amt))))

        for cc in cc_accounts:
            source_entry = accounts_by_id.get(cc.payment_source_account_id)
            if source_entry is None:
                continue  # source inactive/not loaded -> no-op (do not resurrect)
            source, _ = source_entry
            if normalise_currency(source.currency) != normalise_currency(cc.currency):
                continue  # no FX in V1 -> would desync per-currency totals
            transfer_in = transfer_in_by_account.get(cc.id, [])
            bills = cc_forecast_service.synthesize_account_cc_cycles(
                cc, p_start=window_start, p_end=horizon_end,
                opening_balance=Decimal(str(cc.opening_balance)),
                ledger=ledger_by_account.get(cc.id, []) + [(d, a) for _, d, a in transfer_in],
                credits=credits_by_account.get(cc.id, []) + transfer_in,
                per_cycle_amounts=per_cycle_amounts,
                projected=charges_by_account.get(cc.id, []),
                first_period_end=first_period_end,
                # Not ``walk_start``: a past window clamps that to its own end,
                # while ``account.balance`` already holds what was paid since.
                today=today,
            )
            cc_cycles_by_account[cc.id] = bills
            for pay_date, outflow in ((b.payment_date, b.outflow) for b in bills if b.outflow > 0):
                _add_day_delta(day_deltas, source.id, pay_date, -outflow, walk_start)
                _add_day_delta(day_deltas, cc.id, pay_date, outflow, walk_start)
                cc_payments_by_account.setdefault(cc.id, []).append((pay_date, outflow))
                payments_out_by_account.setdefault(source.id, []).append(
                    (pay_date, outflow, cc.id))

    # ── Loan projected-payment synthesis (Slice 2) ────────────────────────────
    # Same conserving shape as the CC synthesis above (source drops, loan moves
    # toward zero on the scheduled payment date), booked into the SAME
    # ``day_deltas`` map so a source that funds both a CC and a loan keeps both
    # deltas. Design A (period-skip): outstanding uses the CURRENT balance and
    # we SKIP a period when a loan payment-in leg is already accounted for.
    # See loan_forecast_service for the O2 rationale.
    loan_accounts = [
        acct for acct, slug in rows
        if slug == "loan"
        and acct.payment_source_account_id is not None
        and acct.principal_amount is not None
        and acct.interest_rate_apr is not None
        and acct.term_months is not None
        and acct.origination_date is not None
        and acct.first_payment_date is not None
    ]
    loan_payments_by_account: dict[int, list[Point]] = {}
    loan_interest_by_account: dict[int, list[Point]] = {}
    deferred_loan_payments: dict[int, Point] = {}

    if loan_accounts:
        loan_ids = [a.id for a in loan_accounts]
        periods = _loan_periods(window_start, first_period_end, horizon_end)

        # Already-paid signal: any linked INCOME (payment-in) leg on the loan
        # whose effective date falls in the period. Recurring transfer legs
        # (TBD-789: ``recurring_origin_id``, which survives a stop or delete,
        # else ``recurring_id`` for legs written before it existed) count
        # together: when the period's recurring legs, generated and projected,
        # sum to at least the PMT they ARE the scheduled payment and the excess
        # is extra principal; below it they are all extra principal on top of
        # the scheduled payment. balance_contribution_filter()
        # carries NO status filter, so this catches BOTH settled legs (already
        # in loan.balance) and pending legs (already in pending_delta) -- DO NOT
        # add a status filter here or a pending loan payment double-counts
        # against pending_delta (regression-tested). Disbursement legs are an
        # EXPENSE on the loan and never match; manual adjustments are unlinked.
        loan_paid_rows = (await db.execute(
            select(Transaction.account_id, eff_date.label("eff"),
                   func.coalesce(Transaction.recurring_origin_id, Transaction.recurring_id),
                   Transaction.amount)
            .where(Transaction.org_id == org_id,
                   Transaction.account_id.in_(loan_ids),
                   Transaction.linked_transaction_id.is_not(None),
                   Transaction.type == TransactionType.INCOME,
                   balance_contribution_filter(),
                   and_(eff_date >= window_start, eff_date <= horizon_end),
                   *left_in)
        )).all()
        loan_paid = [(aid, _as_date(eff), origin, Decimal(str(amt)))
                     for aid, eff, origin, amt in loan_paid_rows]

        for loan in loan_accounts:
            source_entry = accounts_by_id.get(loan.payment_source_account_id)
            if source_entry is None:
                continue  # source inactive/not loaded -> no-op (do not resurrect)
            source, _ = source_entry
            if normalise_currency(source.currency) != normalise_currency(loan.currency):
                continue  # no FX in V1 -> would desync per-currency totals
            pmt = compute_pmt(
                Decimal(str(loan.principal_amount)),
                Decimal(str(loan.interest_rate_apr)),
                int(loan.term_months),
            )
            if loan.first_payment_date > horizon_end:
                deferred_loan_payments[loan.id] = (loan.first_payment_date, pmt)
            rate = Decimal(str(loan.interest_rate_apr)) / Decimal("100") / Decimal("12")
            # Manual payment-in legs, each one the payment; recurring legs,
            # generated and projected, summed per period against the PMT.
            manual_on = [d for aid, d, origin, _ in loan_paid if aid == loan.id and origin is None]
            recurring_on = [(d, amt) for aid, d, origin, amt in loan_paid
                            if aid == loan.id and origin is not None]
            recurring_on += [(d, amt) for _, d, amt in transfer_in_by_account.get(loan.id, [])]

            def paid_in(start, end):
                return any(start <= d <= end for d in manual_on) or sum(
                    (amt for d, amt in recurring_on if start <= d <= end), Decimal("0")) >= pmt
            # Running owed balance (stored NEGATIVE). Period 0 is the
            # dashboard's: the CURRENT balance, interest-blind. Each later
            # period first takes in the loan legs dated in the period before
            # it, pending AND projected recurring ones (TBD-789: un-generated
            # extra principal lowers the interest basis exactly as its
            # generated leg does), so a booked payment is never paid twice,
            # and then accrues a month of interest on what is owed, booked on
            # the loan on its due date, so the payment amortises and the
            # schedule runs to term instead of ending early.
            legs_on = pending_on.get(loan.id, []) + recurring_lines_by_account.get(loan.id, [])

            def legs_in(start, end):
                return sum((d for eff, d in legs_on if start <= eff < end), Decimal("0"))

            balance = Decimal(str(loan.balance))
            for k, (seg_start, seg_end) in enumerate(periods):
                if k:
                    balance += legs_in(periods[k - 1][0], seg_start)
                    due = loan_forecast_service.due_loan_payment_dates(
                        loan.first_payment_date, int(loan.term_months),
                        seg_start, seg_end,
                    )
                    interest = (
                        (-balance * rate).quantize(_CENTS, rounding=ROUND_HALF_UP)
                        if due and balance < 0 else 0
                    )
                    if interest > 0:
                        balance -= interest
                        _add_day_delta(day_deltas, loan.id, due[0], -interest, walk_start)
                        loan_interest_by_account.setdefault(loan.id, []).append(
                            (due[0], interest))
                payments = loan_forecast_service.synthesize_account_loan_payment(
                    first_payment_date=loan.first_payment_date,
                    term_months=int(loan.term_months),
                    # Capped at what is owed after this period's own legs, so the
                    # scheduled payment never adds to an overpayment. The legs
                    # themselves are the user's transfers and are not capped.
                    balance=balance + legs_in(seg_start, seg_end + datetime.timedelta(days=1)),
                    pmt=pmt,
                    p_start=seg_start,
                    p_end=seg_end,
                    already_paid=paid_in(seg_start, seg_end),
                    account_id=loan.id,
                )
                for pay_date, applied in payments:
                    balance += applied
                    _add_day_delta(day_deltas, source.id, pay_date, -applied, walk_start)
                    _add_day_delta(day_deltas, loan.id, pay_date, applied, walk_start)
                    loan_payments_by_account.setdefault(loan.id, []).append(
                        (pay_date, applied))
                    payments_out_by_account.setdefault(source.id, []).append(
                        (pay_date, applied, loan.id))

    # ── Day-0 seed correction: future-dated SETTLED rows (TBD-198) ───────────
    # ⚠ ``accounts.balance`` is DATE-AGNOSTIC: a settled row dated the 25th is
    # ALREADY inside ``balance`` today. Seeding day 0 with ``balance`` verbatim
    # would pre-spend future outflows and pre-bank future income. Those rows
    # are subtracted from the seed and laid back on their own effective dates,
    # so the walk's FINAL value is unchanged.
    #
    # Bounded at the FIRST PERIOD's end on purpose: rows dated beyond it are
    # left in the seed (see the docstring). ``balance_contribution_filter()`` is the set that actually
    # makes up ``accounts.balance`` — manual adjustments included,
    # reconcile-matched duplicates excluded.
    future_settled_rows = (await db.execute(
        select(
            Transaction.account_id,
            Transaction.type,
            eff_date.label("eff"),
            func.coalesce(func.sum(Transaction.amount), Decimal("0")),
        )
        .where(
            Transaction.org_id == org_id,
            Transaction.status == TransactionStatus.SETTLED,
            balance_contribution_filter(),
            and_(eff_date > walk_start, eff_date <= min(first_period_end, horizon_end)),
        )
        .group_by(Transaction.account_id, Transaction.type, "eff")
    )).all()

    seed_adjustment: dict[int, Decimal] = {}
    for account_id, tx_type, eff, total in future_settled_rows:
        delta = Decimal(str(total or 0))
        if tx_type == TransactionType.EXPENSE:
            delta = -delta
        seed_adjustment[account_id] = (
            seed_adjustment.get(account_id, Decimal("0")) - delta
        )
        _add_day_delta(day_deltas, account_id, _as_date(eff), delta, walk_start)

    # Daily through month 23 AND through the first period, so an over-long
    # billing period never loses the in-month dips ``_risk_runs`` reads.
    daily_end = min(horizon_end, max(
        first_period_end,
        walk_start.replace(day=1) + relativedelta(months=DAILY_MONTHS)
        - datetime.timedelta(days=1),
    ))
    accounts: list[AccountBaseline] = []
    currencies: dict[str, list[Point]] = {}
    for account, type_slug in rows:
        balance = Decimal(str(account.balance))
        seed = balance + seed_adjustment.get(account.id, Decimal("0"))
        points = _walk(seed, day_deltas.get(account.id, {}), walk_start, daily_end, horizon_end)
        accounts.append(AccountBaseline(
            account=account,
            type_slug=type_slug,
            balance=balance,
            seed=seed,
            pending_delta=pending_by_account.get(account.id, Decimal("0")),
            cc_payments=cc_payments_by_account.get(account.id, []),
            cc_cycles=cc_cycles_by_account.get(account.id, []),
            loan_payments=loan_payments_by_account.get(account.id, []),
            loan_interest=loan_interest_by_account.get(account.id, []),
            deferred_loan_payment=deferred_loan_payments.get(account.id),
            recurring_lines=recurring_lines_by_account.get(account.id, []),
            points=points,
            pending_in=pending_in_by_account.get(account.id, Decimal("0")),
            pending_out=pending_out_by_account.get(account.id, Decimal("0")),
            payments_out=payments_out_by_account.get(account.id, []),
        ))
        # Every account walks the same dates, so a currency series is the
        # index-wise sum of ITS accounts' points and nothing else.
        # Keyed on the canonical code: a legacy 'eur' row is EUR (TBD-801).
        currency = normalise_currency(account.currency)
        total = currencies.get(currency)
        currencies[currency] = list(points) if total is None else [
            (d, b + p) for (d, b), (_, p) in zip(total, points)
        ]

    return Baseline(
        window_start=window_start,
        first_period_end=first_period_end,
        walk_start=walk_start,
        horizon_end=horizon_end,
        accounts=accounts,
        currencies=currencies,
        series_dates=series_dates,
    )


async def period_window_end(
    db: AsyncSession, org_id: int, period, *, today: datetime.date,
) -> datetime.date:
    """A billing period's ONE window end (TBD-243): a closed row verbatim,
    else the derived spend window, else the calendar month from its start."""
    if period.end_date is not None:
        return period.end_date
    derived = await period_spend_window_end(db, org_id, period, today=today)
    return derived if derived is not None else (
        period.start_date + relativedelta(months=1) - datetime.timedelta(days=1)
    )


async def current_window(
    db: AsyncSession, org_id: int, *, today: datetime.date,
) -> tuple[datetime.date, datetime.date]:
    """The current billing period's window, as the dashboard resolves it, but
    READ-ONLY."""
    # Read-only: a projection needs the window, never a saved period.
    period = await resolve_period_for_read(db, org_id, None, today=today)
    return period.start_date, await period_window_end(db, org_id, period, today=today)


def _loan_periods(
    window_start: datetime.date,
    first_end: datetime.date,
    horizon_end: datetime.date,
) -> list[tuple[datetime.date, datetime.date]]:
    """``[window_start, first_end]``, then whole months after it, clipped at
    ``horizon_end``. Each END is ``first_end + k months`` from the one anchor
    and each start is the day after the previous end, so a 29th-31st anchor
    clamps through February exactly as a loan's due dates do and no period
    ever holds two due dates or none."""
    periods = [(window_start, min(first_end, horizon_end))]
    k = 1
    while periods[-1][1] < horizon_end:
        start = periods[-1][1] + datetime.timedelta(days=1)
        periods.append((start, min(first_end + relativedelta(months=k), horizon_end)))
        k += 1
    return periods


def _as_date(value) -> datetime.date:
    """Coerce a DB-returned effective date to ``datetime.date``.

    Normalize text dates so a single day always has one dictionary key.
    """
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value)[:10])


def _recurring_legs(r: RecurringTransaction) -> list[tuple[int, Decimal]]:
    """``(account_id, signed delta)`` per account one occurrence of ``r`` moves.

    A transfer (TBD-600) moves two accounts, out of ``account_id`` and into
    ``to_account_id``, as the pair generation writes; income and expense move
    ``account_id`` alone.
    """
    amount = Decimal(str(r.amount))
    if r.type == "transfer":
        return [(r.account_id, -amount), (r.to_account_id, amount)]
    return [(r.account_id, amount if r.type == "income" else -amount)]


def _add_day_delta(
    day_deltas: dict[int, dict[datetime.date, Decimal]],
    account_id: int,
    on: datetime.date,
    delta: Decimal,
    walk_start: datetime.date,
) -> None:
    """Book ``delta`` against ``account_id`` on ``on``, floored at ``walk_start``.

    The floor is what makes the walk conserve. Every delta source here is
    already bounded above by ``horizon_end``, but several can be dated BEFORE
    the clock and still be genuinely outstanding: a pending row whose estimated
    settle date has slipped, an un-materialised recurring occurrence whose
    frontier lags, a projected CC/loan payment whose due date has passed
    unpaid. Dropping those would make the series' final value disagree with
    the total; booking them on day 0 keeps the total exact and is honest about
    what day 0 means (end of today, obligations included).

    ⚠ The floor CAN change whether a LATER day dips below zero: a slipped
    1,200 outflow dated yesterday lowers every day from day 0 onward. The
    obligation is real and outstanding, so the floored answer is the correct
    one. ``series_start`` on the dashboard response is what lets a client see
    that day 0 carries re-booked overdue deltas rather than one day's activity.
    """
    if on < walk_start:
        on = walk_start
    per_day = day_deltas.setdefault(account_id, {})
    per_day[on] = per_day.get(on, Decimal("0")) + delta


def _walk(
    seed: Decimal,
    per_day: dict[datetime.date, Decimal],
    walk_start: datetime.date,
    daily_end: datetime.date,
    horizon_end: datetime.date,
) -> list[Point]:
    """End-of-day balances: every day to ``daily_end``, then month-ends, then
    ``horizon_end``.

    ⚠ **End of day, not per event (R1).** A point is emitted only after EVERY
    delta dated that day has been applied. Rent on the 1st and salary on the
    1st net out to a day that never dipped; an event-ordered walk would report
    an intraday trough that no bank statement will ever show.
    """
    series: list[Point] = []
    running = seed
    day = walk_start
    while day <= horizon_end:
        running += per_day.get(day, Decimal("0"))
        nxt = day + datetime.timedelta(days=1)
        if day <= daily_end or nxt.day == 1 or day == horizon_end:
            series.append((day, running))
        day = nxt
    return series
