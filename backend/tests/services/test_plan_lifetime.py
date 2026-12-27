"""Fences for the lifetime tier (TBD-563): age axis, compounding, ending flows,
depletion age and the required monthly contribution."""
import datetime
from decimal import Decimal

import pytest
from dateutil.relativedelta import relativedelta

from app.models import Account, AccountType, Organization, Transaction
from app.models.transaction import TransactionStatus, TransactionType
from app.services import plan_projection_service as pps
from app.services.loan_service import compute_pmt
from tests.services import test_plan_projection_service as base
from tests.services.test_plan_projection_service import (
    TODAY,
    _books,
    _goal,
    _plan,
    _series,
    _transfer,
)

db_session = base.db_session  # the same in-memory books fixture

D = Decimal
CENT = D("0.02")


async def _lifetime(db, books, goals=(), **kw):
    kw.setdefault("birth_year", None)
    return await pps.lifetime(db, books["org_id"], [_plan(books["org_id"])], list(goals),
                              today=TODAY, **kw)


def _flows(values, opening, r):
    """Monthly flows back out of a compounded series."""
    out, previous = [], opening
    for v in values:
        out.append(v - previous * (1 + r))
        previous = v
    return out


async def test_no_birth_year_renders_a_date_axis(db_session):
    books = await _books(db_session)
    result = await _lifetime(db_session, books)
    assert len(result.months) == 480
    assert set(result.ages) == {None}
    assert result.depletion_age is None


async def test_birth_year_sets_the_domain_and_labels_ages(db_session):
    books = await _books(db_session)
    result = await _lifetime(db_session, books, birth_year=1960)
    assert result.months[0] == datetime.date(2026, 5, 1)
    assert result.months[-1] == datetime.date(2060, 12, 1)
    assert result.ages[0] == 66 and result.ages[-1] == 100


async def test_compounding_has_no_kink_at_month_24(db_session):
    books = await _books(db_session)
    db_session.add(_series(books["org_id"], books["main"], books["food"], "50.00",
                           datetime.date(2026, 5, 20)))
    await db_session.commit()
    r = pps._monthly_rate(D("6"))
    result = await _lifetime(db_session, books, return_pct=D("6"))
    flows = _flows(result.nominal, D("1000.00"), r)
    for m in range(1, 40):
        assert abs(flows[m] + D("50.00")) <= CENT, m


async def test_a_liability_balance_never_compounds(db_session):
    books = await _books(db_session)
    card = await db_session.get(Account, books["card"])
    card.balance = D("-5000.00")
    await db_session.commit()
    r = pps._monthly_rate(D("12"))
    result = await _lifetime(db_session, books, return_pct=D("12"))
    # Main's 1000 (savings holds 0) grows; the card's owed balance is not in the pool.
    assert result.nominal[0] == (D("1000.00") * (1 + r)).quantize(D("0.01"))


async def test_a_loan_ending_at_month_30_stops_at_month_30(db_session):
    books = await _books(db_session)
    loan_t = AccountType(org_id=books["org_id"], name="Loan", slug="loan", is_system=True)
    db_session.add(loan_t)
    await db_session.flush()
    principal, first = D("3100.00"), datetime.date(2026, 5, 15)
    db_session.add(Account(
        org_id=books["org_id"], name="Loan", account_type_id=loan_t.id, balance=-principal,
        opening_balance=-principal, currency="EUR", is_default=False,
        payment_source_account_id=books["main"], principal_amount=principal,
        interest_rate_apr=D("0.00"), term_months=31,
        origination_date=first - relativedelta(months=1), first_payment_date=first,
    ))
    await db_session.commit()
    pmt = compute_pmt(principal, D("0.00"), 31)
    result = await _lifetime(db_session, books)
    flows = _flows(result.nominal, D("1000.00"), D("0"))
    assert all(flows[m] == -pmt for m in range(24, 30))
    assert D("0") > flows[30] >= -pmt
    assert all(f == 0 for f in flows[31:60])


async def test_depletion_age(db_session):
    books = await _books(db_session)
    db_session.add(_series(books["org_id"], books["main"], books["food"], "100.00",
                           datetime.date(2026, 5, 20)))
    await db_session.commit()
    result = await _lifetime(db_session, books, birth_year=1980)
    # 1000 less 100 a month from May: below zero in the 11th month, March 2027.
    assert result.depletion_month == datetime.date(2027, 3, 1)
    assert result.depletion_age == 47


async def test_a_lump_lands_in_its_month_past_the_walk(db_session):
    books = await _books(db_session)
    result = await _lifetime(db_session, books, goals=[_goal(
        books["org_id"], kind="lump", target_amount=D("400.00"),
        target_date=datetime.date(2030, 6, 15))])
    june = result.months.index(datetime.date(2030, 6, 1))
    assert result.nominal[june - 1] == D("1000.00")
    assert result.nominal[june] == D("600.00")


def _bisect(flows, opening, r, t, ok):
    """Least c (to the cent) for which compounding ``flows`` plus c in months < t passes ``ok``."""
    lo, hi = D("0"), D("100000")
    while hi - lo > D("0.001"):
        c = (lo + hi) / 2
        balances = pps._grow(opening, [f + (c if m <= t else 0) for m, f in enumerate(flows)], r)
        lo, hi = (lo, c) if ok(balances) else (c, hi)
    return hi


async def test_required_contribution_closed_form_matches_bisection(db_session):
    books = await _books(db_session)
    savings = await db_session.get(Account, books["savings"])
    savings.balance = D("20000.00")
    await db_session.commit()
    goals = [
        _goal(books["org_id"], gid=10, kind="savings_target", account_id=books["savings"],
              target_amount=D("60000.00"), target_date=datetime.date(2031, 12, 31)),
        _goal(books["org_id"], gid=11, kind="retirement", account_id=books["savings"],
              monthly=D("900.00"), target_date=datetime.date(2035, 1, 1)),
    ]
    r = pps._monthly_rate(D("5"))
    for goal in goals:
        result = await _lifetime(db_session, books, goals=[goal], birth_year=1975,
                                 return_pct=D("5"), inflation_pct=D("2"))
        (req,) = result.required
        trajectory = result.goal_accounts[books["savings"]]
        flows = _flows(trajectory, D("20000.00"), r)
        t = result.months.index(goal.target_date.replace(day=1))
        if goal.kind == "savings_target":
            def ok(b, t=t):
                return b[t] >= D("60000.00")
        else:
            def ok(b, t=t):
                return min(b[t:]) >= 0
        assert req.monthly > 0
        assert abs(req.monthly - _bisect(flows, D("20000.00"), r, t, ok)) <= D("0.05"), goal.kind


async def test_a_target_already_past_is_unreachable(db_session):
    books = await _books(db_session)
    result = await _lifetime(db_session, books, goals=[_goal(
        books["org_id"], kind="savings_target", account_id=books["savings"],
        target_amount=D("5000.00"), target_date=datetime.date(2026, 4, 30))])
    assert result.required == [pps.GoalRequirement(10, None)]


async def test_a_retirement_goal_without_an_account_draws_nothing_from_the_pool(db_session):
    books = await _books(db_session)
    result = await _lifetime(db_session, books, goals=[_goal(
        books["org_id"], kind="retirement", monthly=D("900.00"),
        target_date=datetime.date(2030, 1, 1))])
    assert set(result.nominal) == {D("1000.00")}
    assert result.required == []


async def test_retirement_draws_are_todays_money_inflated(db_session):
    books = await _books(db_session)
    savings = await db_session.get(Account, books["savings"])
    savings.balance = D("100000.00")
    await db_session.commit()
    result = await _lifetime(db_session, books, inflation_pct=D("12"), goals=[_goal(
        books["org_id"], kind="retirement", account_id=books["savings"], monthly=D("1000.00"),
        target_date=datetime.date(2030, 1, 1))])
    flows = _flows(result.goal_accounts[books["savings"]], D("100000.00"), D("0"))
    start = result.months.index(datetime.date(2030, 1, 1))
    i = pps._monthly_rate(D("12"))
    assert all(f == 0 for f in flows[:start])
    for m in (start, start + 30):
        assert abs(flows[m] + D("1000.00") * (1 + i) ** m) <= CENT


# ── review fences (TBD-563) ──────────────────────────────────────────────────

async def _savings(db, books, balance):
    savings = await db.get(Account, books["savings"])
    savings.balance = D(balance)
    await db.commit()


async def test_retirement_draws_run_inside_the_walk_too(db_session):
    """Already retired, and retiring at month 16: every month from the start draws."""
    books = await _books(db_session)
    await _savings(db_session, books, "100000.00")
    for start, first in ((datetime.date(2025, 1, 1), 0), (datetime.date(2027, 9, 1), 16)):
        result = await _lifetime(db_session, books, goals=[_goal(
            books["org_id"], kind="retirement", account_id=books["savings"],
            monthly=D("1000.00"), target_date=start)])
        flows = _flows(result.goal_accounts[books["savings"]], D("100000.00"), D("0"))
        assert all(f == 0 for f in flows[:first])
        assert all(f == D("-1000.00") for f in flows[first:60]), start


async def test_card_instalments_end_in_the_pool(db_session):
    books = await _books(db_session)
    card = await db_session.get(Account, books["card"])
    card.close_day, card.payment_day, card.payment_day_relative_month = 25, 1, 1
    card.payment_source_account_id = books["main"]
    s = _series(books["org_id"], books["card"], books["food"], "100.00", datetime.date(2026, 5, 20))
    s.occurrence_count = 20
    db_session.add(s)
    await db_session.commit()
    result = await _lifetime(db_session, books)
    flows = _flows(result.nominal, D("1000.00"), D("0"))
    assert flows[5] == D("-100.00")
    assert all(f == 0 for f in flows[24:120])


async def _loan(db_session, books, first_month=0):
    loan_t = AccountType(org_id=books["org_id"], name="Loan", slug="loan", is_system=True)
    db_session.add(loan_t)
    await db_session.flush()
    first = datetime.date(2026, 5, 15) + relativedelta(months=first_month)
    loan = Account(
        org_id=books["org_id"], name="Loan", account_type_id=loan_t.id, balance=D("-4000.00"),
        opening_balance=D("-4000.00"), currency="EUR", is_default=False,
        payment_source_account_id=books["main"], principal_amount=D("4000.00"),
        interest_rate_apr=D("0.00"), term_months=40,
        origination_date=first - relativedelta(months=1), first_payment_date=first,
    )
    db_session.add(loan)
    await db_session.flush()
    return loan


@pytest.mark.parametrize("first_month", [24, 30])
async def test_loan_starting_after_the_walk_is_repaid_from_its_first_due_month(db_session, first_month):
    books = await _books(db_session)
    await _loan(db_session, books, first_month)
    await db_session.commit()
    flows = _flows((await _lifetime(db_session, books)).nominal, D("1000.00"), D("0"))
    assert flows == [D("-100") if first_month <= m < first_month + 40 else D("0") for m in range(480)]


@pytest.mark.parametrize("payout_month, first_month", [
    (0, 1), (2, 3), (14, 15), (23, 24), (29, 30), (30, 30),
])
async def test_loan_repaid_after_pending_payout(db_session, payout_month, first_month):
    books = await _books(db_session)
    loan = await _loan(db_session, books, first_month=first_month)
    loan.balance = loan.opening_balance = D("0")
    await _transfer_by_hand(db_session, {**books, "loan": loan.id}, "loan", "main", "4000.00",
                            on=TODAY + relativedelta(months=payout_month))
    flows = _flows((await _lifetime(db_session, books)).nominal, D("1000.00"), D("0"))
    expected = [D("0")] * 480
    expected[first_month:first_month + 40] = [D("-100")] * 40
    expected[payout_month] += D("4000")
    assert flows == expected


async def test_early_payment_reduces_a_deferred_loan_without_starting_its_schedule(db_session):
    books = await _books(db_session)
    loan = await _loan(db_session, books, first_month=30)
    await _transfer_by_hand(db_session, {**books, "loan": loan.id}, "main", "loan", "400.00",
                            on=TODAY + relativedelta(months=29))
    flows = _flows((await _lifetime(db_session, books)).nominal, D("1000.00"), D("0"))
    assert flows[24:29] == [D("0")] * 5
    assert flows[29:] == [D("-400")] + [D("-100")] * 36 + [D("0")] * 414


@pytest.mark.parametrize("entered_month", [None, 12, 15, 23])
async def test_a_loan_paid_by_a_transfer_stops_at_payoff(db_session, entered_month):
    books = await _books(db_session)
    loan = await _loan(db_session, books)
    series = await _transfer(db_session, books["org_id"], books["main"], loan.id, next_due=TODAY)
    if entered_month is not None:
        await _transfer_by_hand(db_session, {**books, "loan": loan.id}, "main", "loan", "100.00",
                                on=TODAY + relativedelta(months=entered_month), series=series)
    result = await _lifetime(db_session, books)
    flows = _flows(result.nominal, D("1000.00"), D("0"))
    assert flows == [D("-100")] * 40 + [D("0")] * 440


async def test_the_target_month_is_a_contribution_month(db_session):
    books = await _books(db_session)
    result = await _lifetime(db_session, books, goals=[_goal(
        books["org_id"], kind="savings_target", account_id=books["savings"],
        target_amount=D("1000.00"), target_date=datetime.date(2026, 6, 30))])
    assert result.required == [pps.GoalRequirement(10, D("500.00"))]


# ── one-off pending rows (TBD-889) ───────────────────────────────────────────

MONTH_15 = datetime.date(2027, 8, 12)


def _row(books, account, amount, *, kind=TransactionType.EXPENSE, on=MONTH_15, series=None):
    """A pending row; entered by hand unless it is a payment of ``series``."""
    return Transaction(
        org_id=books["org_id"], account_id=books[account], category_id=books["food"], description="x",
        amount=D(amount), type=kind, status=TransactionStatus.PENDING, date=on, recurring_id=series)


async def _transfer_by_hand(db, books, source, dest, amount, *, on=MONTH_15, series=None):
    legs = [_row(books, source, amount, on=on, series=series),
            _row(books, dest, amount, kind=TransactionType.INCOME, on=on, series=series)]
    db.add_all(legs)
    await db.flush()
    legs[0].linked_transaction_id, legs[1].linked_transaction_id = legs[1].id, legs[0].id
    await db.commit()


async def _main_pays_the_card(db, books):
    card = await db.get(Account, books["card"])
    card.close_day, card.payment_day, card.payment_day_relative_month = 25, 1, 1
    card.payment_source_account_id = books["main"]
    await db.commit()


def _at(values, *months):
    return [values[m] for m in months]


@pytest.mark.parametrize("kind, after", [(TransactionType.EXPENSE, 400), (TransactionType.INCOME, 1600)])
async def test_a_payment_entered_by_hand_counts_once(db_session, kind, after):
    """Wrong implementation: a twelfth of it repeats every month after the walk."""
    books = await _books(db_session)
    db_session.add(_row(books, "main", "600.00", kind=kind))
    await db_session.commit()
    result = await _lifetime(db_session, books)
    assert _at(result.nominal, 14, 15, 23, 24, 25, 60, -1) == [1000] + [after] * 6


async def test_both_halves_of_a_transfer_entered_by_hand_count_once(db_session):
    books = await _books(db_session)
    await _transfer_by_hand(db_session, books, "main", "savings", "600.00")
    goal = _goal(books["org_id"], account_id=books["savings"])
    result = await _lifetime(db_session, books, goals=[goal])
    assert _at(result.nominal, 14, 15, 23, 24, 25, -1) == [1000] + [400] * 5
    assert _at(result.goal_accounts[books["savings"]], 14, 15, 23, 24, 25, -1) == [0] + [600] * 5


@pytest.mark.parametrize("paid, on, ends", [
    (False, MONTH_15, [1000, 1000, 1000, 1000]),
    (True, MONTH_15, [400, 400, 400, 400]),
    # After the last close the walk pays: the payment falls in month 24.
    (True, datetime.date(2028, 4, 27), [1000, 400, 400, 400]),
])
async def test_a_card_charge_entered_by_hand_counts_once_when_the_card_is_paid(db_session, paid, on, ends):
    books = await _books(db_session)
    if paid:
        await _main_pays_the_card(db_session, books)
    # Without it the unpaid case would pass on a projection that never moves.
    db_session.add_all([_row(books, "card", "600.00", on=on), _row(books, "main", "120.00")])
    await db_session.commit()
    result = await _lifetime(db_session, books)
    assert _at(result.nominal, 23, 24, 25, -1) == [end - 120 for end in ends]


async def test_a_series_with_no_end_stays_in_the_average_next_to_a_payment_entered_by_hand(db_session):
    """Its entered payment is part of the habit. Wrong implementation: every
    pending row left out, series or not."""
    books = await _books(db_session)
    series = _series(books["org_id"], books["main"], books["food"], "10.00", datetime.date(2026, 5, 12))
    db_session.add(series)
    await db_session.flush()
    db_session.add_all([_row(books, "main", "10.00", series=series.id), _row(books, "main", "600.00")])
    await db_session.commit()
    flows = _flows((await _lifetime(db_session, books)).nominal, D("1000.00"), D("0"))
    assert flows == [D("-610") if m == 15 else D("-10") for m in range(480)]


async def test_a_card_payment_entered_by_hand_does_not_end_the_cards_monthly_payment(db_session):
    """It replaces the payment the walk makes for a subscription on the card."""
    books = await _books(db_session)
    await _main_pays_the_card(db_session, books)
    db_session.add(_series(books["org_id"], books["card"], books["food"], "50.00", datetime.date(2026, 5, 20)))
    await _transfer_by_hand(db_session, books, "main", "card", "50.00", on=datetime.date(2027, 8, 1))
    flows = _flows((await _lifetime(db_session, books)).nominal, D("1000.00"), D("0"))
    assert flows[2:] == [D("-50")] * 478


@pytest.mark.parametrize("by_hand, amount, ends", [
    ([30], "400.00", 37),  # beyond the walk, replaces one scheduled payment
    ([15], "400.00", 37),  # 100 of schedule and 300 extra
    (range(24), "100.00", 40),  # the walk schedules none; the loan still goes on after it
])
async def test_a_loan_payment_entered_by_hand_ends_with_the_loan(db_session, by_hand, amount, ends):
    """It stands in for that month's scheduled payment, which comes back when
    the row is left out. Wrong implementation: that payment kept as a habit."""
    books = await _books(db_session)
    loan = await _loan(db_session, books)
    for m in by_hand:
        await _transfer_by_hand(db_session, {**books, "loan": loan.id}, "main", "loan", amount,
                                on=MONTH_15 + relativedelta(months=m - 15))
    flows = _flows((await _lifetime(db_session, books)).nominal, D("1000.00"), D("0"))
    # 4,000 in all, 100 in every month not paid by hand.
    assert flows == [-D(amount) if m in by_hand else D("-100") if m < ends else D("0") for m in range(480)]


@pytest.mark.parametrize("kind, after", [(TransactionType.EXPENSE, 400), (TransactionType.INCOME, 1600)])
async def test_late_payment_counts_once_in_its_month(db_session, kind, after):
    books = await _books(db_session)
    on = TODAY + relativedelta(months=30)
    db_session.add(_row(books, "main", "600", kind=kind, on=on))
    await db_session.commit()
    result = await _lifetime(db_session, books)
    assert _at(result.nominal, 23, 24, 29, 30, 31, -1) == [1000] * 3 + [after] * 3


async def test_late_transfer_moves_both_buckets_once(db_session):
    books = await _books(db_session)
    await _transfer_by_hand(db_session, books, "main", "savings", "600",
                            on=TODAY.replace(day=1) + relativedelta(months=24))
    goal = _goal(books["org_id"], account_id=books["savings"])
    result = await _lifetime(db_session, books, goals=[goal])
    assert _at(result.nominal, 23, 24, 25, -1) == [1000, 400, 400, 400]
    assert _at(result.goal_accounts[books["savings"]], 23, 24, 25, -1) == [0, 600, 600, 600]


@pytest.mark.parametrize("paid, day, due", [(True, 12, 31), (True, 27, 32), (False, 12, None)])
async def test_late_card_purchase_only_moves_the_payer_when_due(db_session, paid, day, due):
    books = await _books(db_session)
    if paid:
        await _main_pays_the_card(db_session, books)
    db_session.add(_row(books, "card", "600", on=TODAY.replace(day=day) + relativedelta(months=30)))
    await db_session.commit()
    result = await _lifetime(db_session, books)
    assert result.nominal == [400 if due and m >= due else 1000 for m in range(len(result.months))]


async def test_late_card_payment_reduces_the_amount_due(db_session):
    books = await _books(db_session)
    await _main_pays_the_card(db_session, books)
    on = TODAY + relativedelta(months=30)
    db_session.add(_row(books, "card", "600", on=on))
    await _transfer_by_hand(db_session, books, "main", "card", "200", on=on.replace(day=27))
    result = await _lifetime(db_session, books)
    assert _at(result.nominal, 29, 30, 31, -1) == [1000, 800, 400, 400]


async def test_late_payment_uses_the_estimated_date_and_skips_reverted_rows(db_session):
    books = await _books(db_session)
    on = TODAY + relativedelta(months=30)
    due = _row(books, "main", "100", on=on)
    due.settled_date = on + relativedelta(months=1)
    skipped = _row(books, "main", "200", on=on)
    skipped.reconciliation_state = "skipped"
    db_session.add_all([due, skipped])
    await db_session.commit()
    result = await _lifetime(db_session, books)
    assert _at(result.nominal, 30, 31, -1) == [1000, 900, 900]


async def test_an_org_without_accounts_projects_flat(db_session):
    org = Organization(name="Empty", billing_cycle_day=1)
    db_session.add(org)
    await db_session.commit()
    result = await pps.lifetime(db_session, org.id, [_plan(org.id)], [], today=TODAY,
                                birth_year=None)
    assert set(result.nominal) == {D("0")}
