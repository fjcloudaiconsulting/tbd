"""Pure credit-card projected-payment math (Credit Card Model V1, Slice 3).

DB-free. All arithmetic for the forecast synthesis lives here so it is
unit-testable without a database; ``projection_kernel``
supplies the batch-fetched inputs and applies the resulting deltas.

Locked contract (``specs/2026-07-22-cc-model-v1-design.md`` § "Forecast
integration", § "Amount resolution", § "Edge cases", § "Resolved by
architect review"):

  outstanding_at_close = max(0, -B_k)          # owed stored NEGATIVE
  B_k = opening_balance + Σ signed(eff_date <= close_date)   # cash-basis, as-of-CLOSE
  owed    = max(0, outstanding_at_close - S_prev - refunds - earlier-owned credits)
  target  = per-strategy target payment
  due     = min(target, owed)                  # never pay a card into credit
  outflow = max(0, due - P_k_owned)

``S_prev`` threads earlier synthesized outflows this horizon (stops a
two-due-date horizon double-billing carried debt); ``P_k_owned``
attributes each real payment-in credit to exactly ONE owning cycle (the
earliest window), so overlapping windows (a payment date after the next close)
don't double-net. A credit an earlier cycle owns but dated after a later
cycle's close also comes off that later cycle, like ``S_prev`` (TBD-797).

A cycle's window (TBD-904) opens after its close and ends at its payment date.
An OVERDUE cycle's runs on to today, where its payment is booked, and to the
end of the first period: a statement paid late, or whose payment is on the
books for later this period, is not paid again. A credit after the payment
date is owned only up to what the cycle still leaves unpaid; the rest belongs
to the next statement. Charges after the close never count: they are the next
statement's.

``refunds`` are the other rows that put money on the card in the window, less
those that only undo a charge made after the close (``_refunded``). They
lower what is owed and are no payment: a refund does not stand in for a fixed
instalment.

Recurring rows not generated yet: in the first period their charges wait for
the next cycle, and their income counts only past the charges it offsets
(``projected`` in :func:`synthesize_account_cc_cycles`).
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Hashable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import logging
from dateutil.relativedelta import relativedelta

from app.services.cc_cycle_service import CreditCardCycle, resolve_cycle_for_account

logger = logging.getLogger(__name__)

# Safety margin on the enumeration walk, on top of two steps per month of the
# horizon (a duplicate close costs a step). It only guards against a
# pathological resolver loop; a horizon of any length is walked in full.
_WALK_MARGIN = 12


def due_cycles_in_horizon(
    account: object, *, p_start: date, p_end: date
) -> list[CreditCardCycle]:
    """Every cycle whose ``payment_date`` falls in ``[p_start, p_end]``.

    Walks close dates forward from a lookback point far enough before the
    horizon to catch grace-period cycles (a cycle that closed before the
    horizon but is due inside it). ``payment_date`` is monotonic in the
    close date, so once it exceeds ``p_end`` the walk is done.
    """
    lookback_months = (getattr(account, "payment_day_relative_month", None) or 1) + 1
    cursor = p_start - relativedelta(months=lookback_months)
    seen: set[date] = set()
    cycles: list[CreditCardCycle] = []
    months = (p_end.year - cursor.year) * 12 + (p_end.month - cursor.month) + 1
    for _ in range(2 * months + _WALK_MARGIN):
        cycle = resolve_cycle_for_account(account, cursor)
        close = cycle.period_end_inclusive
        if close in seen:
            cursor = close + timedelta(days=1)
            continue
        seen.add(close)
        if cycle.payment_date > p_end:
            break
        if cycle.payment_date >= p_start:
            cycles.append(cycle)
        cursor = close + timedelta(days=1)
    else:
        # Never silent: a truncated walk would drop every later payment.
        logger.error(
            "cc_forecast.cycle_walk_cap_hit",
            extra={
                "account_id": getattr(account, "id", None),
                "p_start": p_start.isoformat(),
                "p_end": p_end.isoformat(),
            },
        )
    cycles.sort(key=lambda c: c.payment_date)
    return cycles


def balance_at_close(
    opening_balance: Decimal,
    ledger: list[tuple[date, Decimal]],
    close_date: date,
) -> Decimal:
    """B_k = opening_balance + Σ signed(eff_date <= close_date).

    ``ledger`` is (eff_date, signed_amount) pairs (income +, expense -,
    transfer legs included) for this CC only; the caller filters to
    ``balance_contribution_filter()`` (transaction_filters.py) so the
    reconstruction matches the stored balance -- including dropping
    reconcile-matched imported duplicates whose contribution was reverted
    at match time.
    """
    total = Decimal(str(opening_balance))
    for eff, signed in ledger:
        if eff <= close_date:
            total += signed
    return total


def outstanding_at_close(b_k: Decimal) -> Decimal:
    """Positive magnitude of owed debt at close (owed is stored negative)."""
    return max(Decimal("0"), -b_k)


def _strategy_value(account: object) -> str:
    s = getattr(account, "payment_strategy", None)
    if s is None:
        return "full_balance"          # NULL-at-rest -> resolver default
    return s.value if hasattr(s, "value") else str(s)


def cc_target_payment(
    account: object,
    cycle: CreditCardCycle,
    outstanding: Decimal,
    per_cycle_amounts: dict[tuple[int, int, int], Decimal],
) -> Decimal:
    """Per-cycle target BEFORE the uniform clamp + net.

    Override-first (F2): a stored per-cycle amount, anchored on the cycle's
    CLOSE month, wins for ANY strategy — a single-cycle "pay X this cycle"
    decision that never auto-carries. With no override, fixed_amount pays its
    literal and full_balance / NULL pays the whole outstanding balance.
    """
    anchor = (
        account.id,
        cycle.period_end_inclusive.year,
        cycle.period_end_inclusive.month,
    )
    if anchor in per_cycle_amounts:
        return per_cycle_amounts[anchor]
    if _strategy_value(account) == "fixed_amount":
        amt = getattr(account, "fixed_payment_amount", None)
        return Decimal(str(amt)) if amt is not None else Decimal("0")
    return outstanding


@dataclass(frozen=True)
class CycleBill:
    """One due cycle as the synthesis billed it (TBD-793): what the card still
    owed at close after the horizon's earlier payments and the refunds since,
    the payment-in credits netted against it, and the projected payment
    (``outflow``, may be 0)."""

    period_start: date
    close: date
    payment_date: date
    owed: Decimal
    credits: Decimal
    outflow: Decimal


def synthesize_account_cc_payments(account: object, **kwargs) -> list[tuple[date, Decimal]]:
    """Chronological (payment_date, outflow) pairs for one CC (outflow > 0);
    see :func:`synthesize_account_cc_cycles` for the arguments."""
    return [(b.payment_date, b.outflow)
            for b in synthesize_account_cc_cycles(account, **kwargs) if b.outflow > 0]


def _refunded(rows: list[tuple[date, Decimal]], after: date, upto: date) -> Decimal:
    """Money back on the card in ``(after, upto]``: a refund, an unlinked income
    row, a balance correction. ``rows`` are in date order, charges first.

    One that equals an earlier charge of the window only undoes that charge (a
    purchase returned in full), so it pays nothing off the statement."""
    charged: Counter[Decimal] = Counter()
    total = Decimal("0")
    for eff, amt in rows:
        if not after < eff <= upto:
            continue
        if amt < 0:
            charged[-amt] += 1
        elif charged[amt]:
            charged[amt] -= 1
        else:
            total += amt
    return total


def synthesize_account_cc_cycles(
    account: object,
    *,
    p_start: date,
    p_end: date,
    opening_balance: Decimal,
    ledger: list[tuple[date, Decimal]],
    credits: list[tuple[Hashable, date, Decimal]],
    per_cycle_amounts: dict[tuple[int, int, int], Decimal],
    projected: list[tuple[date, Decimal]] = (),
    first_period_end: date | None = None,
    today: date | None = None,
) -> list[CycleBill]:
    """Every billed (non-degenerate) cycle of one CC due in the horizon, in order.

    ``credits`` is (id, eff_date, amount) for CC payment-in legs (transfer
    income legs, real rows and projected recurring ones; any unique id). Each
    is a ``ledger`` row too. Threads ``S_prev`` and what is left of each credit
    across the horizon's cycles.

    ``projected`` is (date, signed) rows that do not exist yet (un-generated
    recurring occurrences). A cycle due after ``first_period_end`` bills them
    like real rows. In an earlier one the charges wait for the next cycle, so
    income lowers the payment only by what it leaves after the charges it
    offsets: the cycle bills the lower of the two readings, with the charges
    waiting and with every row generated.

    ``today`` tells which cycles are overdue (due before it); without it none
    is, and every window ends at its payment date.
    """
    paid_in = Counter((eff, amt) for _, eff, amt in credits)

    def other_rows(rows):
        """Every row that is not a payment-in, by date and charges first."""
        return sorted((Counter(rows) - paid_in).elements())

    # Each reading: the rows of the balance at close, and those of the refunds
    # (where a waiting charge still counts: its refund only undoes it).
    generated = [*ledger, *projected]
    as_generated = (generated, other_rows(generated))
    charges_wait = (ledger, other_rows([*ledger, *(row for row in projected if row[1] < 0)]))
    cycles = due_cycles_in_horizon(account, p_start=p_start, p_end=p_end)
    # An overdue payment is booked today, so what came in up to today already
    # paid it, and a payment-in on the books for later in the first period is
    # taken as that payment rather than added to it. Not one past the horizon:
    # the projection would not show the credit it counted on.
    overdue_end = max(today, min(first_period_end or today, p_end)) if today else None
    refunds_until = p_start
    s_prev = Decimal("0")
    # What is left of each credit, oldest first.
    unclaimed = sorted([eff, amt] for _, eff, amt in credits)
    owned_earlier: list[tuple[date, Decimal]] = []
    bills: list[CycleBill] = []
    for cycle in cycles:
        close, due_on = cycle.period_end_inclusive, cycle.payment_date
        # Belt-and-suspenders: a payment date on or before the close date
        # is degenerate. For payment < close the projection is temporally
        # nonsensical (a payment dated before the charges it pays), and for
        # payment == close the on-time window (close < eff <= payment) is
        # empty. Either way the cycle cannot be projected meaningfully. The
        # create/PUT validation guard forbids the config that produces
        # payment <= close (same-month payment_day <= close_day), but a
        # same-month day-of-month clamp collision (e.g. Feb close 28 +
        # payment 30, both clamp to Feb 28) can still land here. Skip the
        # cycle rather than emit a bogus payment, and log it so the collision
        # is observable, not silent.
        if due_on <= close:
            logger.warning(
                "cc_forecast.degenerate_cycle_skipped",
                extra={
                    "account_id": getattr(account, "id", None),
                    "close_date": close.isoformat(),
                    "payment_date": due_on.isoformat(),
                },
            )
            continue
        window_end = overdue_end if today and due_on < today else due_on
        # Never earlier than for the cycle before: a refund that lowered its
        # payment must come off this one's debt too, or it is billed back.
        refunds_until = max(refunds_until, window_end)
        first_period = first_period_end is None or due_on <= first_period_end
        # The balance at close is blind to what paid it since, so that comes
        # off first and the target is capped at what is still owed: the refunds
        # since the close, the payments projected for earlier cycles
        # (subtracting them from the TARGET instead let a fixed-amount card pay
        # once per horizon), and the credits earlier cycles own that are dated
        # after THIS close (TBD-797).
        owed = max(Decimal("0"), min(
            outstanding_at_close(balance_at_close(opening_balance, rows, close))
            - _refunded(others, close, refunds_until)
            for rows, others in ((as_generated, charges_wait) if first_period else (as_generated,))
        ) - s_prev - sum((amt for eff, amt in owned_earlier if eff > close), Decimal("0")))
        due = min(cc_target_payment(account, cycle, owed, per_cycle_amounts), owed)
        p_k_owned = Decimal("0")
        for credit in unclaimed:
            eff, left = credit
            if not close < eff <= window_end:
                continue
            # On time: this cycle's payment, whole. Late: only what the cycle
            # still leaves unpaid; the rest is the next statement's payment.
            taken = left if eff <= due_on else min(left, max(Decimal("0"), due - p_k_owned))
            credit[1] -= taken
            p_k_owned += taken
            owned_earlier.append((eff, taken))
        outflow = max(Decimal("0"), due - p_k_owned)
        bills.append(CycleBill(cycle.period_start, close, due_on, owed, p_k_owned, outflow))
        s_prev += outflow
    return bills
