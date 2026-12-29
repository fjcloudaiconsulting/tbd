"""Pure-math unit tests for cc_forecast_service (Credit Card Model V1, Slice 3).

DB-free. Proves the locked forecast invariants at the arithmetic level:
carried-balance-as-of-close B_k, the unified clamp+net resolver, S_prev
and consumed-credit threading, and every strategy's target.
"""
from datetime import date
from decimal import Decimal
from itertools import combinations

import pytest

from app.services import cc_forecast_service as svc


class _FakeAccount:
    """Stand-in exposing exactly the attributes the pure math reads."""

    def __init__(
        self,
        *,
        id=1,
        close_day=25,
        payment_day=1,
        payment_day_relative_month=1,
        payment_strategy="full_balance",
        fixed_payment_amount=None,
        currency="EUR",
    ):
        self.id = id
        self.close_day = close_day
        self.payment_day = payment_day
        self.payment_day_relative_month = payment_day_relative_month
        self.payment_strategy = payment_strategy
        self.fixed_payment_amount = fixed_payment_amount
        self.currency = currency


P_START = date(2026, 5, 1)
P_END = date(2026, 5, 31)


def test_due_cycles_in_horizon_grace_period_close_in_past():
    acct = _FakeAccount(close_day=25)
    cycles = svc.due_cycles_in_horizon(acct, p_start=P_START, p_end=P_END)
    assert len(cycles) == 1
    assert cycles[0].period_end_inclusive == date(2026, 4, 25)
    assert cycles[0].payment_date == date(2026, 5, 1)


def test_due_cycles_in_horizon_two_due_dates():
    acct = _FakeAccount(close_day=25)
    cycles = svc.due_cycles_in_horizon(
        acct, p_start=date(2026, 5, 1), p_end=date(2026, 6, 30)
    )
    assert [c.payment_date for c in cycles] == [date(2026, 5, 1), date(2026, 6, 1)]


def test_due_cycles_in_horizon_none_when_no_due_date():
    acct = _FakeAccount(close_day=25)
    cycles = svc.due_cycles_in_horizon(
        acct, p_start=date(2026, 5, 10), p_end=date(2026, 5, 15)
    )
    assert cycles == []


def test_balance_at_close_excludes_activity_after_close():
    ledger = [
        (date(2026, 4, 10), Decimal("-500.00")),   # before close -> counts
        (date(2026, 5, 3), Decimal("-700.00")),     # after close  -> excluded
    ]
    b_k = svc.balance_at_close(Decimal("0.00"), ledger, date(2026, 4, 25))
    assert b_k == Decimal("-500.00")
    assert svc.outstanding_at_close(b_k) == Decimal("500.00")


def test_outstanding_at_close_card_in_credit_is_zero():
    assert svc.outstanding_at_close(Decimal("120.00")) == Decimal("0")


def _cycle(acct):
    return svc.due_cycles_in_horizon(acct, p_start=P_START, p_end=P_END)[0]


def test_target_full_balance_is_outstanding():
    acct = _FakeAccount(payment_strategy="full_balance")
    assert svc.cc_target_payment(acct, _cycle(acct), Decimal("1200.00"), {}) == Decimal("1200.00")


def test_target_fixed_amount_is_literal():
    acct = _FakeAccount(payment_strategy="fixed_amount", fixed_payment_amount=Decimal("150.00"))
    assert svc.cc_target_payment(acct, _cycle(acct), Decimal("1200.00"), {}) == Decimal("150.00")


def test_target_override_wins_for_full_balance():
    acct = _FakeAccount(payment_strategy="full_balance")
    cyc = _cycle(acct)  # close Apr 25 -> anchor (id, 2026, 4)
    per_cycle = {(acct.id, 2026, 4): Decimal("75.00")}
    assert svc.cc_target_payment(acct, cyc, Decimal("1200.00"), per_cycle) == Decimal("75.00")


def test_target_override_wins_for_none_strategy():
    acct = _FakeAccount(payment_strategy=None)
    cyc = _cycle(acct)
    per_cycle = {(acct.id, 2026, 4): Decimal("40.00")}
    assert svc.cc_target_payment(acct, cyc, Decimal("900.00"), per_cycle) == Decimal("40.00")


def test_target_override_wins_over_fixed_amount():
    acct = _FakeAccount(payment_strategy="fixed_amount", fixed_payment_amount=Decimal("150.00"))
    cyc = _cycle(acct)
    per_cycle = {(acct.id, 2026, 4): Decimal("60.00")}
    assert svc.cc_target_payment(acct, cyc, Decimal("1200.00"), per_cycle) == Decimal("60.00")


def test_target_none_strategy_defaults_full_balance():
    acct = _FakeAccount(payment_strategy=None)
    assert svc.cc_target_payment(acct, _cycle(acct), Decimal("900.00"), {}) == Decimal("900.00")


def test_synth_full_balance_pays_total_owed_at_close():
    acct = _FakeAccount(payment_strategy="full_balance")
    ledger = [(date(2026, 4, 10), Decimal("-500.00"))]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=P_START, p_end=P_END,
        opening_balance=Decimal("-400.00"), ledger=ledger, credits=[], per_cycle_amounts={},
    )
    assert pays == [(date(2026, 5, 1), Decimal("900.00"))]


def test_synth_card_in_credit_no_outflow():
    acct = _FakeAccount(payment_strategy="full_balance")
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=P_START, p_end=P_END,
        opening_balance=Decimal("50.00"), ledger=[], credits=[], per_cycle_amounts={},
    )
    assert pays == []


def test_synth_clamp_never_pays_into_credit():
    acct = _FakeAccount(payment_strategy="fixed_amount", fixed_payment_amount=Decimal("500.00"))
    ledger = [(date(2026, 4, 10), Decimal("-300.00"))]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=P_START, p_end=P_END,
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[], per_cycle_amounts={},
    )
    assert pays == [(date(2026, 5, 1), Decimal("300.00"))]


def test_synth_real_payment_nets_p_k():
    acct = _FakeAccount(payment_strategy="full_balance")
    ledger = [(date(2026, 4, 10), Decimal("-1000.00"))]
    credits = [(99, date(2026, 4, 28), Decimal("300.00"))]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=P_START, p_end=P_END,
        opening_balance=Decimal("0.00"), ledger=ledger, credits=credits, per_cycle_amounts={},
    )
    assert pays == [(date(2026, 5, 1), Decimal("700.00"))]


def test_synth_two_due_dates_s_prev_prevents_double_bill():
    acct = _FakeAccount(close_day=25, payment_strategy="full_balance")
    ledger = [(date(2026, 3, 10), Decimal("-1000.00"))]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=date(2026, 5, 1), p_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[], per_cycle_amounts={},
    )
    assert pays == [(date(2026, 5, 1), Decimal("1000.00"))]


def test_synth_two_due_dates_with_new_charges_bills_only_the_delta():
    """S_prev must NOT zero out a legitimate second payment when the second
    cycle accrues NEW charges. Cycle 1 owes 1000 (pays 1000, S_prev=1000);
    cycle 2's balance-at-close is 1400 (a 400 charge landed after cycle 1's
    close), so its outflow is 1400-1000 = 400, not 0 and not 1400."""
    acct = _FakeAccount(close_day=25, payment_strategy="full_balance")
    ledger = [
        (date(2026, 3, 10), Decimal("-1000.00")),  # owed at both closes
        (date(2026, 5, 10), Decimal("-400.00")),    # new charge after Apr-25 close
    ]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=date(2026, 5, 1), p_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[], per_cycle_amounts={},
    )
    assert pays == [(date(2026, 5, 1), Decimal("1000.00")), (date(2026, 6, 1), Decimal("400.00"))]


def test_synth_consumed_credit_attributed_to_one_cycle():
    # relative_month=2: Apr-25 close -> due Jun 1 (window (Apr25, Jun1]);
    # May-25 close -> due Jul 1 (window (May25, Jul1]). The two windows OVERLAP
    # on (May25, Jun1]. A credit dated May 28 sits INSIDE that overlap, so it is
    # a candidate for BOTH cycles; the consumed-set must attribute it to the
    # earliest owning cycle only. Cycle 1: 1000 - 200 = 800. Cycle 2: 1500 at
    # its close, less 800 projected and the 200 already paid (TBD-797) = 500.
    # Without the guard cycle 2 would re-net the 200 and pay only 300.
    acct = _FakeAccount(close_day=25, payment_day=1, payment_day_relative_month=2,
                        payment_strategy="full_balance")
    credits = [(7, date(2026, 5, 28), Decimal("200.00"))]
    ledger = [(date(2026, 3, 10), Decimal("-1000.00")), (date(2026, 5, 20), Decimal("-500.00")),
              (date(2026, 5, 28), Decimal("200.00"))]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=date(2026, 6, 1), p_end=date(2026, 7, 31),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=credits, per_cycle_amounts={},
    )
    assert pays == [(date(2026, 6, 1), Decimal("800.00")), (date(2026, 7, 1), Decimal("500.00"))]


def test_synth_skips_degenerate_cycle_payment_on_or_before_close():
    """Belt-and-suspenders: a cycle whose payment_date <= close date has an
    empty credit-attribution window, so its p_k_owned is always 0 and any
    real payment-in leg would be ignored, overstating the projected
    outflow. The create/PUT validation guard now forbids this config
    (payment_day_relative_month=0 with payment_day <= close_day), but a
    clamp collision (e.g. Feb close_day=28 + payment_day=30 both clamp to
    Feb 28) can still produce payment_date == close_date. The synthesizer
    skips such cycles rather than emit an overstated payment.

    Here close_day=25 + payment_day=5 + same-month yields payment BEFORE
    close for every cycle, so nothing is synthesized despite carried debt.
    """
    acct = _FakeAccount(
        close_day=25, payment_day=5, payment_day_relative_month=0,
        payment_strategy="full_balance",
    )
    ledger = [(date(2026, 3, 10), Decimal("-1000.00"))]  # owed at every close
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=date(2026, 5, 1), p_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[], per_cycle_amounts={},
    )
    assert pays == []


def test_synth_two_month_grace_real_payment_after_next_close_not_paid_twice():
    """TBD-797. relative_month=2: Apr-25 close -> due Jun 1, May-25 close -> due
    Jul 1. A 300 Apr charge (Apr bill) and a 200 May charge (May bill); the
    owner pays the Apr bill for real on May 28, AFTER the May close, so the May
    balance-at-close (-500) does not see it yet.

    Apr cycle: owed 300, its own credit 300 -> outflow 0.
    May cycle: owed 500 at close, less the 300 already paid on May 28 -> 200.
    Total projected 200 = 500 charged - 300 paid. Before the fix the May cycle
    paid the full 500 (the Apr 300 twice)."""
    acct = _FakeAccount(close_day=25, payment_day=1, payment_day_relative_month=2,
                        payment_strategy="full_balance")
    pay_in = (7, date(2026, 5, 28), Decimal("300.00"))
    ledger = [
        (date(2026, 4, 10), Decimal("-300.00")),
        (date(2026, 5, 10), Decimal("-200.00")),
        (pay_in[1], pay_in[2]),  # the payment-in leg is a ledger row too
    ]
    bills = svc.synthesize_account_cc_cycles(
        acct, p_start=date(2026, 6, 1), p_end=date(2026, 7, 31),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[pay_in], per_cycle_amounts={},
    )
    assert [(b.payment_date, b.owed, b.credits, b.outflow) for b in bills] == [
        (date(2026, 6, 1), Decimal("300.00"), Decimal("300.00"), Decimal("0.00")),
        (date(2026, 7, 1), Decimal("200.00"), Decimal("0"), Decimal("200.00")),
    ]


def test_synth_two_month_grace_fixed_amount_capped_by_real_payment():
    """TBD-797, fixed amount: same card and ledger as above, paying 400 a cycle.
    The May cycle may pay at most what is still owed (500 - 300 = 200), not 400."""
    acct = _FakeAccount(close_day=25, payment_day=1, payment_day_relative_month=2,
                        payment_strategy="fixed_amount", fixed_payment_amount=Decimal("400.00"))
    pay_in = (7, date(2026, 5, 28), Decimal("300.00"))
    ledger = [(date(2026, 4, 10), Decimal("-300.00")), (date(2026, 5, 10), Decimal("-200.00")),
              (pay_in[1], pay_in[2])]
    pays = svc.synthesize_account_cc_payments(
        acct, p_start=date(2026, 6, 1), p_end=date(2026, 7, 31),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[pay_in], per_cycle_amounts={},
    )
    assert pays == [(date(2026, 7, 1), Decimal("200.00"))]


def test_synth_one_month_grace_real_payment_output_unchanged():
    """TBD-797 fence: with one-month grace a payment owned by the earlier cycle
    is dated before the next close, so the next balance-at-close already holds
    it and nothing more comes off. Close 25, due the 1st of the next month.

    Apr cycle (due May 1): owed 1000, credit 300 (Apr 28) -> outflow 700.
    May cycle (due Jun 1): balance at May 25 = -1000 + 300 - 400 = -1100;
    owed 1100 - 700 paid = 400 -> outflow 400. Total 1100 = 1400 - 300."""
    acct = _FakeAccount(close_day=25, payment_strategy="full_balance")
    pay_in = (9, date(2026, 4, 28), Decimal("300.00"))
    ledger = [(date(2026, 3, 10), Decimal("-1000.00")), (pay_in[1], pay_in[2]),
              (date(2026, 5, 10), Decimal("-400.00"))]
    bills = svc.synthesize_account_cc_cycles(
        acct, p_start=date(2026, 5, 1), p_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[pay_in], per_cycle_amounts={},
    )
    assert [(b.payment_date, b.owed, b.credits, b.outflow) for b in bills] == [
        (date(2026, 5, 1), Decimal("1000.00"), Decimal("300.00"), Decimal("700.00")),
        (date(2026, 6, 1), Decimal("400.00"), Decimal("0"), Decimal("400.00")),
    ]


def test_synth_one_month_grace_payment_after_next_close_not_paid_twice():
    """TBD-797 with relative_month=1: close the 5th, due the 28th of the next
    month, so the windows overlap too (Apr-5 close -> due May 28, May-5 close ->
    due Jun 28). A 300 Apr 1 charge, a 200 May 1 charge, and the Apr bill paid
    for real on May 20, after the May close.

    Apr cycle: owed 300, its own credit 300 -> outflow 0.
    May cycle: owed 500 at close, less the 300 paid May 20 -> 200."""
    acct = _FakeAccount(close_day=5, payment_day=28, payment_day_relative_month=1,
                        payment_strategy="full_balance")
    pay_in = (11, date(2026, 5, 20), Decimal("300.00"))
    ledger = [(date(2026, 4, 1), Decimal("-300.00")), (date(2026, 5, 1), Decimal("-200.00")),
              (pay_in[1], pay_in[2])]
    bills = svc.synthesize_account_cc_cycles(
        acct, p_start=date(2026, 5, 28), p_end=date(2026, 6, 30),
        opening_balance=Decimal("0.00"), ledger=ledger, credits=[pay_in], per_cycle_amounts={},
    )
    assert [(b.payment_date, b.outflow) for b in bills] == [
        (date(2026, 5, 28), Decimal("0.00")),
        (date(2026, 6, 28), Decimal("200.00")),
    ]


# ── A statement already paid is not projected again (TBD-904) ────────────────
# Close the 25th, due the 1st of the next month. 150.00 is owed at the Nov-25
# close (due Dec 1) and 120.00 more is charged on Dec 12, billed by the Dec-25
# close (due Jan 1). The first period is December unless a test says otherwise.

D = Decimal
DEC_1, DEC_31, JAN_31 = date(2026, 12, 1), date(2026, 12, 31), date(2027, 1, 31)
OVERDUE = date(2026, 12, 29)  # "today", with the Dec 1 due date behind it
NOV_CHARGE = (date(2026, 11, 10), D("-150.00"))
DEC_CHARGE = (date(2026, 12, 12), D("-120.00"))


def _bills(*, paid=(), rows=(NOV_CHARGE, DEC_CHARGE), today=OVERDUE, p_end=DEC_31,
           first_period_end=DEC_31, opening=D("0.00"), overrides=None, projected=(), **card):
    """The bills of one card. ``paid`` is (date, amount) payment-in legs: each
    is a credit and a ledger row, as in the books."""
    return svc.synthesize_account_cc_cycles(
        _FakeAccount(**card), p_start=DEC_1, p_end=p_end, opening_balance=opening,
        ledger=[*rows, *paid], credits=[(i, d, a) for i, (d, a) in enumerate(paid)],
        per_cycle_amounts=overrides or {}, projected=projected,
        first_period_end=first_period_end, today=today,
    )


def _pays(**kwargs):
    return [(b.payment_date, b.outflow) for b in _bills(**kwargs) if b.outflow]


def _fixed(amount):
    return {"payment_strategy": "fixed_amount", "fixed_payment_amount": D(amount)}


def test_a_statement_paid_late_is_not_projected_again():
    """FENCE. The statement is paid in full on Dec 3, two days late, and there
    are new charges after it. Wrong implementations: a window that ends at the
    payment date (pays 150 again), or capping the payment at today's debt (pays
    the 120 of new charges a month early)."""
    (bill,) = _bills(paid=[(date(2026, 12, 3), D("150.00"))])
    assert (bill.owed, bill.credits, bill.outflow) == (D("150.00"), D("150.00"), D("0.00"))


def test_a_statement_paid_on_time_reads_as_before():
    """GUARD. Paid on the due date: same bill as without a clock at all."""
    on_time = [(DEC_1, D("150.00"))]
    assert _bills(paid=on_time) == _bills(paid=on_time, today=None)
    assert _pays(paid=on_time) == []


def test_an_unpaid_overdue_statement_is_still_projected():
    """GUARD. Nothing came in, so the whole statement is still to be paid."""
    assert _pays() == [(DEC_1, D("150.00"))]


def test_a_partial_late_payment_leaves_the_remainder():
    """FENCE. 60 of the 150 came in late: 90 is left. Wrong implementations:
    any late payment settles the statement (0), or the cap at today's debt
    (min(150, 210) = 150)."""
    assert _pays(paid=[(date(2026, 12, 3), D("60.00"))]) == [(DEC_1, D("90.00"))]


def test_a_late_fixed_or_override_payment_is_made_once():
    """FENCE. 1000 owed, 100 due, 100 paid late: nothing more is due. Wrong
    implementation: only lowering what is owed, min(100, 1000 - 100) = 100."""
    rows = [(date(2026, 11, 10), D("-1000.00"))]
    late = [(date(2026, 12, 3), D("100.00"))]
    assert _pays(rows=rows, paid=late, **_fixed("100.00")) == []
    override = {(1, 2026, 11): D("75.00")}
    assert _pays(rows=rows, paid=late, overrides=override) == []
    # 40 of the 75 paid late: 35 is left.
    assert _pays(rows=rows, paid=[(date(2026, 12, 3), D("40.00"))], overrides=override) == [
        (DEC_1, D("35.00"))]


def test_a_refund_after_the_close_lowers_the_payment():
    """FENCE. 50 comes back on the card after the close, before the due date
    or after it: 100 is left to pay, and the bill reads as if the refund came
    before the close (a smaller ``owed``, no payment-in credit). Wrong
    implementations: refunds not read (150), or a refund offset by the 120 of
    new charges (150)."""
    for on, today in ((date(2026, 11, 28), date(2026, 11, 29)), (date(2026, 12, 20), OVERDUE)):
        (bill,) = _bills(rows=[NOV_CHARGE, DEC_CHARGE, (on, D("50.00"))], today=today)
        assert (bill.owed, bill.credits, bill.outflow) == (D("100.00"), D("0"), D("100.00"))


def test_a_refund_is_not_a_fixed_instalment():
    """FENCE. 1000 owed, 100 fixed, 50 refunded: the card still pays its 100.
    Wrong implementation: the refund counted as a payment-in (pays 50)."""
    rows = [(date(2026, 11, 10), D("-1000.00")), (date(2026, 11, 28), D("50.00"))]
    assert _pays(rows=rows, **_fixed("100.00")) == [(DEC_1, D("100.00"))]


def test_a_refund_that_undoes_a_new_charge_pays_nothing_off():
    """FENCE. A purchase after the close returned in full, or a balance
    correction reversed the same day, leaves the statement alone, whatever the
    horizon and across a later close. Wrong implementation: every money-back
    row lowers the statement (pays 0)."""
    returned = [NOV_CHARGE, (date(2026, 11, 26), D("-200.00")), (date(2026, 11, 28), D("200.00"))]
    corrected = [NOV_CHARGE, (date(2026, 11, 26), D("500.00")), (date(2026, 11, 26), D("-500.00"))]
    later = [NOV_CHARGE, (date(2026, 12, 20), D("-200.00")), (date(2026, 12, 27), D("200.00"))]
    for rows in (returned, corrected, later):
        for today in (DEC_1, OVERDUE):
            for p_end in (DEC_31, JAN_31):
                assert _pays(rows=rows, today=today, p_end=p_end) == [(DEC_1, D("150.00"))]
    # The same before the rows are generated.
    assert _pays(rows=[NOV_CHARGE], projected=returned[1:]) == [(DEC_1, D("150.00"))]


def test_a_charge_after_a_refund_of_the_same_amount_does_not_take_it_back():
    """FENCE. The November charge of a 15.99 subscription is refunded on Nov
    28 and the next one is charged on Dec 12: nothing is left to pay on Dec 1.
    Likewise 150 that came in unlinked on Dec 3, before a new charge of 150.
    Wrong implementation: any equal charge cancels the refund (the statement is
    paid again and the card is in credit until the new charge)."""
    sub = D("15.99")
    rows = [(date(2026, 11, 12), -sub), (date(2026, 11, 28), sub)]
    assert _pays(rows=[*rows, (date(2026, 12, 12), -sub)]) == []
    assert _pays(rows=rows, projected=[(date(2026, 12, 12), -sub)], today=DEC_1) == []
    assert _pays(rows=[NOV_CHARGE, (date(2026, 12, 3), D("150.00")), (DEC_CHARGE[0], D("-150.00"))]) == []


def test_a_refund_with_the_date_and_amount_of_a_payment_counts_too():
    """FENCE. 50 paid and 50 refunded on the same day: 50 of the 150 is left.
    Wrong implementation: telling the two apart with a set (pays 100)."""
    same_day = date(2026, 12, 3)
    assert _pays(rows=[NOV_CHARGE, (same_day, D("50.00"))], paid=[(same_day, D("50.00"))]) == [
        (DEC_1, D("50.00"))]


def test_a_late_payment_is_split_between_two_statements_once():
    """FENCE. 200 arrives on Dec 27, after both closes: 150 settles the overdue
    statement and the other 50 is a payment-in of the next one, which owes 120
    and pays 70. Wrong implementations: the first statement keeps all 200 (the
    next bill reads no credit), or the 50 is lost or netted twice."""
    bills = _bills(paid=[(date(2026, 12, 27), D("200.00"))], p_end=JAN_31)
    assert [(b.owed, b.credits, b.outflow) for b in bills] == [
        (D("150.00"), D("150.00"), D("0.00")), (D("120.00"), D("50.00"), D("70.00"))]


def test_late_payments_settle_in_date_order():
    """FENCE. A fixed 100 a month, two payments of 100 listed newest first (the
    query has no order). The Dec 3 one is the overdue instalment, so the Dec 28
    one is January's. Wrong implementation: taking them as listed, which gives
    December the Dec 28 one and bills January again."""
    paid = [(date(2026, 12, 28), D("100.00")), (date(2026, 12, 3), D("100.00"))]
    assert _pays(rows=[(date(2026, 11, 10), D("-1000.00"))], paid=paid, p_end=JAN_31,
                 **_fixed("100.00")) == []


def test_a_payment_scheduled_this_period_settles_an_overdue_statement():
    """FENCE. Overdue and unpaid on Dec 29, with a transfer into the card on
    the books for Dec 30: that is the payment. One dated after the first period
    is not waited for. Wrong implementations: a window that ends today (pays
    150 on top), or at the horizon (never pays the overdue statement)."""
    assert _pays(paid=[(date(2026, 12, 30), D("150.00"))]) == []
    assert _pays(paid=[(date(2027, 1, 10), D("150.00"))], p_end=JAN_31)[0] == (DEC_1, D("150.00"))
    # A horizon that stops before the scheduled payment never shows it.
    assert _pays(paid=[(DEC_31, D("150.00"))], p_end=date(2026, 12, 30)) == [(DEC_1, D("150.00"))]


def test_a_statement_not_yet_overdue_does_not_wait_for_a_later_payment():
    """FENCE. Up to and on the due date the card is still paid that day, whatever
    comes in later. Wrong implementations: widening the window of every cycle,
    or reading "due today" as overdue (both pay 0)."""
    later = [(date(2026, 12, 3), D("150.00"))]
    for today in (date(2026, 11, 28), DEC_1):
        assert _pays(paid=later, today=today) == [(DEC_1, D("150.00"))]


def test_a_refund_one_statement_took_is_not_billed_by_the_next():
    """FENCE. A first period of Dec 1 to Jan 10 holds two due dates. The
    overdue statement takes the refund booked for Jan 5; the next one, due Jan
    1, already owes that much less. 100 + 120 = 270 charged - 50. Wrong
    implementation: the next statement looks only up to its own due date and
    bills the 50 again (170)."""
    jan_10 = date(2027, 1, 10)
    assert _pays(rows=[NOV_CHARGE, DEC_CHARGE, (date(2027, 1, 5), D("50.00"))],
                 p_end=jan_10, first_period_end=jan_10) == [
        (DEC_1, D("100.00")), (date(2027, 1, 1), D("120.00"))]


@pytest.mark.parametrize("recurring, pays, once_generated", [
    # Income, and income with the charges it offsets: the same before and after.
    ([(8, "40.00")], "60.00", "60.00"),
    ([(8, "50.00"), (9, "-50.00")], "100.00", "100.00"),
    ([(8, "200.00"), (9, "-200.00")], "100.00", "100.00"),
    ([(8, "40.00"), (9, "-30.00")], "90.00", "90.00"),
    # The same with the income after the close, where it reads as a refund.
    ([(9, "-30.00"), (20, "40.00")], "90.00", "90.00"),
    ([(9, "-30.00"), (20, "30.00")], "100.00", "100.00"),
    # What the income does not cover waits for the next cycle.
    ([(9, "-30.00")], "100.00", "130.00"),
    ([(8, "40.00"), (9, "-50.00")], "100.00", "110.00"),
])
def test_projected_income_lowers_a_first_period_payment_only_past_its_charges(recurring, pays, once_generated):
    """FENCE. Close the 10th, due the 28th, 100 owed on Dec 3; the recurring
    rows are not generated yet. Over two cycles the card pays the same either
    way. Wrong implementations: income held back like charges (100 for income
    alone, and the card in credit), income counted without the charges it
    offsets (60 where 90 is due), or those netted only up to the close (60 with
    the income on Dec 20)."""
    card = dict(close_day=10, payment_day=28, payment_day_relative_month=0, today=date(2026, 12, 3))
    owed, due = (date(2026, 12, 2), D("-100.00")), date(2026, 12, 28)
    recurring = [(date(2026, 12, day), D(amount)) for day, amount in recurring]
    assert _pays(rows=[owed], projected=recurring, **card) == [(due, D(pays))]
    assert _pays(rows=[owed, *recurring], **card) == [(due, D(once_generated))]
    before = _pays(rows=[owed], projected=recurring, p_end=JAN_31, **card)
    after = _pays(rows=[owed, *recurring], p_end=JAN_31, **card)
    assert sum(a for _, a in before) == sum(a for _, a in after) == -sum(a for _, a in [owed, *recurring])


def test_a_payment_due_on_the_last_day_of_the_first_period_does_not_bill_waiting_charges():
    """FENCE. The first period ends on the due date, Dec 28: still a
    first-period payment, so the 30 not generated yet waits for January. Wrong
    implementation: reading the last day as the next period (pays 130)."""
    assert _pays(rows=[(date(2026, 12, 2), D("-100.00"))], projected=[(date(2026, 12, 9), D("-30.00"))],
                 today=date(2026, 12, 3), first_period_end=date(2026, 12, 28), p_end=JAN_31,
                 close_day=10, payment_day=28, payment_day_relative_month=0) == [
        (date(2026, 12, 28), D("100.00")), (date(2027, 1, 28), D("30.00"))]


def test_a_refund_of_a_charge_not_generated_yet_pays_nothing_off():
    """FENCE. The refund of a Dec 15 recurring charge is on the books before
    the charge is: it still only undoes that charge. Wrong implementation:
    leaving the waiting charge out of the refunds too (pays 50)."""
    card = dict(close_day=10, payment_day=28, payment_day_relative_month=0, today=date(2026, 12, 21))
    rows = [(date(2026, 12, 2), D("-100.00")), (date(2026, 12, 20), D("50.00"))]
    assert _pays(rows=rows, projected=[(date(2026, 12, 15), D("-50.00"))], **card) == [
        (date(2026, 12, 28), D("100.00"))]


@pytest.mark.parametrize("close_day, payment_day, relative", [(25, 1, 1), (25, 1, 2), (5, 28, 1)])
def test_no_payment_takes_the_card_into_credit_or_nets_a_credit_twice(close_day, payment_day, relative):
    """FENCE, over every pair of credits on a grid of dates, amounts and kinds
    (payment-in or refund), with overlapping windows. A full-balance card pays,
    at each due date, the debt at the close less everything that came in since:
    counted here from the ledger alone, with no attribution (120 is left out of
    that count: a refund of it can undo the 120 charge). For every strategy,
    a payment never leaves the card in credit. Wrong implementations: a credit
    netted by two statements, by none, or a payment above what is left."""
    charges = [(date(2026, 9, 20), D("-90.00")), (date(2026, 10, 20), D("-150.00")),
               (date(2026, 11, 20), D("-120.00")), (date(2026, 12, 20), D("-70.00"))]
    days = [date(2026, 11, 3), date(2026, 11, 27), date(2026, 12, 3), date(2026, 12, 27),
            date(2026, 12, 30), date(2027, 1, 8)]
    kinds = [(d, D(a), is_payment) for d in days for a in ("37.00", "120.00", "161.00") for is_payment in (True, False)]
    checked = 0
    for pair in combinations(kinds, 2):
        paid = [(d, a) for d, a, is_payment in pair if is_payment]
        rows = charges + [(d, a) for d, a, is_payment in pair if not is_payment]
        ledger = rows + paid
        for card in ({}, _fixed("100.00")):
            before = D("0")
            end = DEC_1
            for bill in _bills(rows=rows, paid=paid, p_end=JAN_31, close_day=close_day,
                               payment_day=payment_day, payment_day_relative_month=relative, **card):
                end = max(end, DEC_31 if bill.payment_date < OVERDUE else bill.payment_date)
                if not card and D("120.00") not in (pair[0][1], pair[1][1]):
                    debt = -sum(a for d, a in ledger if d <= bill.close)
                    came_in = sum(a for d, a in ledger if a > 0 and bill.close < d <= end)
                    assert bill.outflow == max(D("0"), max(D("0"), debt) - before - came_in), (pair, bill)
                before += bill.outflow
                if bill.outflow:
                    checked += 1
                    assert sum(a for d, a in ledger if d <= end) + before <= 0, (pair, card, bill)
    assert checked > 100  # anti-vacuity
