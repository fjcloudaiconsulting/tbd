"""When a plan's purchases can be paid, in the household's own order.

``purchase_schedule`` (TBD-888) works out the money a household can put aside
per BILLING period and shares it over the plan's priced purchases. READ-ONLY.

The position at the end of period k is::

    cash - card debt - commitments - everyday spending + everyday income
    + what the purchases' own accounts gain and do not need themselves - buffer

* **Cash and card debt** are the projection's books (``project``'s baseline and
  free pool) WITHOUT this plan's purchases. A card's debt counts with the cash,
  so a purchase counts on the day it is made and the card's payment moves nothing.
* **Commitments** are the monthly goals and budgets of this plan and of every
  other active plan, per billing period and only for what the books do not hold
  yet: a draft and a started plan come out the same. Not ``with_plans``: its
  overlays count calendar months from today, so the dates would move with the
  day it is read.
* **Everyday money** is ``compute_group_sources``' average, less what the period
  already has: the total is the same on every day of the period. The plans' own
  categories are left out (they are commitments).
* **A purchase's own account** pays that purchase first: what is there today is
  saved, what comes in later is its own from that period on. Only what is over
  goes to the others, so money settling moves nothing from one to another.
* **The buffer**, when none is given, is the household's position when the
  current period started: purchases are paid from new money only (TBD-873).
  Not today's balance, which moves within the period. Never below zero: a
  household in debt pays that off before new money is free.

A later shortfall lowers every earlier period, and so does a later day on which
the money would run out. What is left is shared by ``fund_in_order``.

For the Plans and Compare screens (TBD-907, TBD-932) it also says what the
household would have with and without the plan, what it had in past months, what
the year ahead leaves, how much a month is missing, which spending rose, and what
looks wrong with the income it counted.
"""

import datetime
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import accumulate

from dateutil.relativedelta import relativedelta
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category, CategoryType
from app.models.recurring import RecurringTransaction
from app.models.scenario import PlanGoal, PlanGoalKind, Scenario, ScenarioStatus
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization
from app.services import currency_service, plan_projection_service, projection_kernel
from app.services.billing_service import (
    _snap_to_cycle,
    current_cycle_window,
    planning_period_end,
    resolve_period_for_read,
)
from app.services.currency_service import normalise_currency
from app.services.forecast_plan_service import GroupSources, compute_group_sources
from app.services.transaction_filters import (
    balance_contribution_filter,
    effective_period_date_expr,
    non_reverted_transaction_filter,
    org_currency_filter,
    reportable_transaction_filter,
    signed_amount_expr,
)

PERIODS = 24
PAST_MONTHS = 12
# Recent months replace the average when they are worse by more than this share
# of everyday spending; the stress check moves everyday money by the same share.
MARGIN = Decimal("0.10")
RECENT_MONTHS = 3

_ZERO = Decimal("0")
_CENTS = Decimal("0.01")
_ONE_DAY = datetime.timedelta(days=1)
_MONTHLY_KINDS = {PlanGoalKind.SAVINGS_TARGET.value, PlanGoalKind.MONTHLY_SPEND.value,
                  PlanGoalKind.RETIREMENT.value}

Window = tuple[datetime.date, datetime.date]


@dataclass(frozen=True)
class ItemFunding:
    shares: list[Decimal]  # what the item gets in each period
    complete_in: int | None  # index of the period it is complete in; None: in none
    missing: Decimal  # still needed after the last period


@dataclass(frozen=True)
class Funding:
    items: list[ItemFunding]  # in the order given
    leftover: list[Decimal]  # what no item needed, per period


def fund_in_order(
    needed: Sequence[Decimal], available: Sequence[Decimal],
    own: Sequence[tuple[Sequence[int], Sequence[Decimal]]] = (), short: Sequence[Decimal] = (),
) -> Funding:
    """Share each period's ``available`` money over the items, first to last.

    ``needed`` is what each item still needs, in the household's order. An item
    takes all it can before the next one gets anything, and what it does not
    need goes to the next one in the same period. The leftover of a period is
    not carried into the next: ``available`` is what the caller says it is.

    ``own``: (items, money per period) that goes to those items first. What they
    do not need of it goes to the others, once it has made up that period's
    ``short``: how far below zero the money behind ``available`` is (it never
    grows from one period to the next).

    An item that needs nothing is complete in the first period. Negative
    amounts raise: what a shortfall means is the caller's to decide.
    """
    if any(amount < 0 for amount in (*needed, *available)):
        raise ValueError("fund_in_order takes no negative amounts")

    missing = list(needed)
    shares: list[list[Decimal]] = [[] for _ in missing]
    complete_in: list[int | None] = [None] * len(missing)
    leftover: list[Decimal] = []
    over = freed = _ZERO  # of ``own``, so far: not needed there, and passed on
    for period, left in enumerate(available):
        given = [_ZERO] * len(missing)
        for items, money in own:
            rest = money[period]
            for i in items:
                given[i] += (share := min(missing[i], rest))
                missing[i] -= share
                rest -= share
            over += rest
        free = max(_ZERO, over - (short[period] if short else _ZERO))
        left, freed = left + free - freed, free
        for i, want in enumerate(missing):
            share = min(want, left)
            left -= share
            missing[i] = want - share
            shares[i].append(given[i] + share)
            if complete_in[i] is None and missing[i] == 0:
                complete_in[i] = period
        leftover.append(left)
    return Funding(
        items=[ItemFunding(*item) for item in zip(shares, complete_in, missing)],
        leftover=leftover,
    )


@dataclass(frozen=True)
class Reason:
    code: str
    goal_id: int | None = None
    amount: Decimal | None = None
    on: datetime.date | None = None


@dataclass(frozen=True)
class EverydayMoney:
    """The household's everyday money in an average month from the next period on,
    and what was used."""
    basis: str  # "average", "recent", or "not_compared": under 4 months of history
    history_months: int
    average_spending: Decimal
    average_income: Decimal
    average_net: Decimal
    recent_net: Decimal | None  # the last 3 months' average, when there is something to compare
    used_net: Decimal


@dataclass(frozen=True)
class SchedulePeriod:
    start: datetime.date
    end: datetime.date
    # Each at the period's end, everything up to it counted.
    cash: Decimal
    card_debt: Decimal
    commitments: Decimal
    everyday_spending: Decimal
    everyday_income: Decimal
    purchase_account_growth: Decimal
    position: Decimal  # of the above, less the buffer
    # What the household has (cash less card debt) without this plan, and with
    # it: its monthly amounts, and each purchase on its date (on the day the
    # money is there, when it has none).
    without_plan: Decimal
    with_plan: Decimal
    # What this period adds for the purchases, and what they did not need of it.
    available: Decimal
    leftover: Decimal
    # The later day that holds ``available`` back, if one does.
    held_back_by: datetime.date | None


@dataclass(frozen=True)
class Share:
    period_start: datetime.date
    amount: Decimal


@dataclass(frozen=True)
class SchedulePurchase:
    goal_id: int
    name: str
    target_date: datetime.date | None
    price: Decimal
    paid: Decimal
    saved: Decimal
    needed: Decimal
    status: str  # "paid", "fits", "tight", "not_yet"
    ready_period_start: datetime.date | None
    ready_by: datetime.date | None  # that period's end: the money is there by then
    missing: Decimal
    shares: list[Share]
    balance_after: Decimal | None  # ``with_plan`` of the period it is paid in; None: in none, or already paid


@dataclass(frozen=True)
class PastBalance:
    on: datetime.date
    balance: Decimal


@dataclass(frozen=True)
class Rising:
    """Everyday spending above its own average in the last 3 months, a month."""
    category_id: int
    name: str
    usual: Decimal
    recent: Decimal


@dataclass(frozen=True)
class YearAhead:
    """What the 12 periods after the current one leave, with this plan's monthly
    amounts taken off: how far ``position`` moves. Its purchases are not in it."""
    monthly: Decimal
    total: Decimal
    short: list[datetime.date]  # the starts of the periods that end with less


@dataclass(frozen=True)
class PurchaseSchedule:
    plan_id: int
    currency: str
    buffer: Decimal
    buffer_is_default: bool
    answer: str | None  # "fits", "tight", "not_yet"; None: nothing to pay for
    reasons: list[Reason]
    everyday: EverydayMoney
    periods: list[SchedulePeriod]
    purchases: list[SchedulePurchase]
    unpriced_goal_ids: list[int]
    plan_monthly: Decimal  # this plan's monthly amounts, in the first whole period
    extra_monthly: Decimal  # about what is missing a month for the plan to fit; 0 when it does
    year_ahead: YearAhead
    over_funded_goal_ids: list[int]  # their own series pay more than their monthly amount
    history: list[PastBalance]  # the ends of past periods, oldest first
    rising: list[Rising]  # the largest rise first
    checks: list[str]  # "no_income", "income_not_seen"


def _q(value: Decimal) -> Decimal:
    return value.quantize(_CENTS)


def _copy(goal: PlanGoal, **changes) -> PlanGoal:
    return PlanGoal(**{c.key: getattr(goal, c.key) for c in PlanGoal.__mapper__.column_attrs} | changes)


async def _period_grid(db: AsyncSession, org_id: int, today: datetime.date) -> list[Window]:
    """The current billing period and the ones after it, back to back.

    Not ``plan_future_periods``: it leaves out the periods that already have a
    row. An open period that has run over its cycle is not stretched to today,
    or one month's everyday money would be set against several.
    """
    cycle_day = await db.scalar(
        select(Organization.billing_cycle_day).where(Organization.id == org_id)) or 1
    period = await resolve_period_for_read(db, org_id, None, today=today)
    start, end = period.start_date, await planning_period_end(db, org_id, period)
    if end < today:
        start, end = current_cycle_window(cycle_day, today)
    second = end + _ONE_DAY
    starts = [second] + [_snap_to_cycle(second + relativedelta(months=i), cycle_day) for i in range(1, PERIODS)]
    return [(start, end)] + [(a, b - _ONE_DAY) for a, b in zip(starts, starts[1:])]


@dataclass(frozen=True)
class _Commitment:
    monthly: Decimal
    until: datetime.date | None
    category: int | None  # its rows and series, for spending
    series: int | None  # its transfers, for saving
    plan_id: int

    def runs(self, window: Window) -> bool:
        return self.until is None or window[0] <= self.until


def _commitments(plans: Sequence[Scenario], goals: Sequence[PlanGoal]) -> list[_Commitment]:
    out = [_Commitment(p.monthly_budget, None, p.category_id, None, p.id)
           for p in plans if p.monthly_budget is not None]
    for g in goals:
        if g.enabled and g.monthly_amount and g.kind in _MONTHLY_KINDS:
            spends = g.kind == PlanGoalKind.MONTHLY_SPEND.value and g.category_id is not None
            out.append(_Commitment(g.monthly_amount, g.target_date, g.category_id if spends else None,
                                   None if spends else g.funding_recurring_id, g.scenario_id))
    return out


async def _past_balances(
    db: AsyncSession, org_id: int, first: datetime.date, account_ids: set[int], balance: Decimal,
) -> list[PastBalance]:
    """What the accounts held at the end of each of the last ``PAST_MONTHS``
    periods, from today's ``balance`` back, no further than their rows go. The
    last one, the day before ``first``, is always there. A correction of the
    balance is left out: it is not money that came in on its day."""
    ends = [first - relativedelta(months=i) - _ONE_DAY for i in range(PAST_MONTHS)]
    on = Transaction.settled_date  # a balance moves the day its row settles, a card purchase's too
    rows = [(projection_kernel._as_date(day), Decimal(str(amount))) for day, amount in (await db.execute(
        select(on, func.sum(signed_amount_expr())).where(
            Transaction.org_id == org_id, Transaction.account_id.in_(account_ids),
            Transaction.status == TransactionStatus.SETTLED, on > ends[-1],
            Transaction.is_manual_adjustment.is_(False), balance_contribution_filter(),
        ).group_by(on))).all()]
    oldest = min((day for day, _ in rows), default=first)
    return [PastBalance(end, _q(balance - sum((a for day, a in rows if day > end), _ZERO)))
            for i, end in reversed(list(enumerate(ends))) if i == 0 or end >= oldest]


async def _income_checks(
    db: AsyncSession, org_id: int, sources: Sequence[dict[tuple[int, str], GroupSources]],
    everyday: EverydayMoney, short: bool, scope: dict | None, first_month: datetime.date,
) -> list[str]:
    """What looks wrong with the income the figures count on."""
    def recurring(year: Sequence[dict[tuple[int, str], GroupSources]]) -> Decimal:
        return sum((s.recurring for source in year for (_, kind), s in source.items() if kind == "income"), _ZERO)

    expected = recurring(sources[1:13]) / 12
    if expected == 0 and everyday.average_income == 0:
        return ["no_income"]
    if short or expected == 0:
        return []
    eff = effective_period_date_expr()
    seen = await db.scalar(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.org_id == org_id, Transaction.type == TransactionType.INCOME,
        Transaction.status == TransactionStatus.SETTLED, reportable_transaction_filter(),
        eff >= first_month - relativedelta(months=RECENT_MONTHS), eff < first_month,
        org_currency_filter(org_id, scope)))
    # Under half of it, so a month paid late or a small raise says nothing.
    return ["income_not_seen"] if Decimal(str(seen)) / RECENT_MONTHS < expected / 2 else []


def _rising(sources: dict[tuple[int, str], GroupSources], planned: set[int], everyday: EverydayMoney,
            first_month: datetime.date, names: dict[int, str]) -> list[Rising]:
    if everyday.recent_net is None:  # no longer history to compare with
        return []
    recent = _recent_months(first_month)
    out = []
    for (category, kind), s in sources.items():
        if kind == "expense" and category not in planned and s.history > 0:
            now = sum((s.months.get(m, _ZERO) for m in recent), _ZERO) / RECENT_MONTHS
            if now > s.history * (1 + MARGIN):
                out.append(Rising(category, names[category], _q(s.history), _q(now)))
    return sorted(out, key=lambda r: (r.usual - r.recent, r.category_id))[:3]


async def _series_payments(
    db: AsyncSession, org_id: int, series_ids: set[int], base: projection_kernel.Baseline,
    start: datetime.date, end: datetime.date,
) -> dict[int, list[tuple[datetime.date, Decimal]]]:
    """series id -> what leaves its account and when: its rows from ``start``
    on and the occurrences the walk laid (an overdue one on ``start``)."""
    if not series_ids:
        return {}
    series = (await db.scalars(select(RecurringTransaction).where(
        RecurringTransaction.org_id == org_id, RecurringTransaction.id.in_(series_ids)))).all()
    source = {r.id: r.account_id for r in series}
    out = {r.id: [(max(day, start), Decimal(str(r.amount))) for day in base.series_dates.get(r.id, [])]
           for r in series}
    eff = effective_period_date_expr()
    rows = await db.execute(select(
        Transaction.recurring_id, Transaction.account_id, eff, Transaction.amount,
    ).where(
        Transaction.org_id == org_id, Transaction.recurring_id.in_(series_ids),
        Transaction.status.in_([TransactionStatus.SETTLED, TransactionStatus.PENDING]),
        non_reverted_transaction_filter(), eff.between(start, end),
    ))
    for rid, account_id, day, amount in rows.all():
        if account_id == source.get(rid):  # the other leg of a transfer is not a second payment
            out[rid].append((projection_kernel._as_date(day), Decimal(str(amount))))
    return out


def _in(window: Window, day: datetime.date) -> bool:
    return window[0] <= day <= window[1]


@dataclass(frozen=True)
class _Habits:
    """One period's everyday money that is still to come."""
    spending: Decimal
    income: Decimal


def _recent_months(first_month: datetime.date) -> list[tuple[int, int]]:
    return [((d := first_month - relativedelta(months=i)).year, d.month) for i in range(1, RECENT_MONTHS + 1)]


def _income_history(s: GroupSources) -> Decimal:
    """Everyday income of an average month. Less recurring income too: an old
    salary next to the recurring new one matches no template (10% tolerance),
    and the household would earn both."""
    return max(_ZERO, s.history - s.recurring)


def _everyday(
    sources: dict[tuple[int, str], GroupSources], planned: set[int], first_month: datetime.date,
) -> tuple[EverydayMoney, bool, Decimal, dict[int, Decimal]]:
    """(the household's everyday money, is the history too short to be sure,
    how much worse than the average a month is taken to be, how much less
    each income category then brings). ``first_month`` is the 1st of the
    current period's month: the history ends before it."""
    spending = [s for (c, t), s in sources.items() if t == "expense" and c not in planned]
    income = {c: s for (c, t), s in sources.items() if t == "income" and c not in planned}
    # The 2-month gate leaves a lone month out of the average: leave it out here too.
    habits, earned = [s for s in spending if s.history > 0], {c: s for c, s in income.items() if _income_history(s) > 0}
    average_spending = sum((s.history for s in habits), _ZERO)
    average_income = sum((_income_history(s) for s in earned.values()), _ZERO)
    average = average_income - average_spending

    months = [m for s in (*spending, *income.values()) for m in s.months]
    count = 0
    if months:
        year, month = min(months)
        count = (first_month.year - year) * 12 + first_month.month - month
    recent = _recent_months(first_month)
    short = count < RECENT_MONTHS or any(
        sum((s.months.get(m, _ZERO) for s in spending), _ZERO) <= 0 for m in recent)

    basis, recent_net, worse, lost = "not_compared", None, _ZERO, {}
    if count > RECENT_MONTHS:
        came = {c: [max(_ZERO, s.months.get(m, _ZERO) - s.recurring) for m in recent] for c, s in earned.items()}
        nets = [sum((got[i] for got in came.values()), _ZERO) - sum((s.months.get(m, _ZERO) for s in habits), _ZERO)
                for i, m in enumerate(recent)]
        recent_net = sum(nets, _ZERO) / len(nets)
        limit = average - MARGIN * average_spending
        # Both: the mean alone falls for one odd month.
        if recent_net < limit and statistics.median(nets) < limit:
            basis, worse = "recent", average - recent_net
            lost = {c: max(_ZERO, _income_history(earned[c]) - sum(got, _ZERO) / len(got)) for c, got in came.items()}
        else:
            basis = "average"
    return EverydayMoney(
        basis=basis, history_months=count, average_spending=_q(average_spending),
        average_income=_q(average_income), average_net=_q(average),
        recent_net=None if recent_net is None else _q(recent_net), used_net=_q(average - worse),
    ), short, worse, lost


def _habits(
    sources: dict[tuple[int, str], GroupSources], planned: set[int], worse: Decimal, lost: dict[int, Decimal],
) -> _Habits:
    spending = income = over = _ZERO
    for (category, kind), s in sources.items():
        if category in planned:
            continue
        if kind == "expense":
            spending += max(_ZERO, s.history - s.own_rows)
            if s.history > 0:
                over += max(_ZERO, s.own_rows - s.history)
        elif kind == "income":
            due = max(_ZERO, _income_history(s) - s.own_rows)
            income += due
            # Income that came in after all is not lost: only what its own
            # category still expects can be.
            over += max(_ZERO, lost.get(category, _ZERO) - due)
    # What the period has already overspent is in the books: not a second time.
    return _Habits(spending + max(_ZERO, worse - over), income)


@dataclass(frozen=True)
class _Caps:
    now: Decimal  # there today, for the purchases
    ends: list[Decimal]  # there at each period's end, counting it once
    held_by: list[datetime.date]

    @property
    def available(self) -> list[Decimal]:
        """What each period adds."""
        levels = [_ZERO, *(max(_ZERO, c) for c in self.ends)]
        return [_q(b - a) for a, b in zip(levels, levels[1:])]

    @property
    def short(self) -> list[Decimal]:
        return [_q(max(_ZERO, -c)) for c in self.ends]


async def purchase_schedule(
    db: AsyncSession,
    plan: Scenario,
    goals: Sequence[PlanGoal],
    others: Sequence[Scenario],
    other_goals: Sequence[PlanGoal],
    *,
    today: datetime.date,
    buffer: Decimal | None = None,
) -> PurchaseSchedule:
    """When ``plan``'s purchases can be paid. ``goals`` are in the household's
    order. ``others`` are the org's other active plans, in the same currency."""
    org_id, currency = plan.org_id, normalise_currency(plan.currency)
    periods = await _period_grid(db, org_id, today)
    ends = [end for _, end in periods]
    first, horizon = periods[0][0], ends[-1]

    lumps = [g for g in goals if g.enabled and g.kind == PlanGoalKind.LUMP.value]
    purchases = [g for g in lumps if g.target_amount]
    started = plan.status == ScenarioStatus.ACTIVE
    # Off: ``project`` leaves out their series, rows and overlays. A draft's
    # link is the household's own money, which Start would not adopt.
    off = {g.id for g in lumps}
    plans = [plan, *others]
    committed = [_copy(g, enabled=False, **({} if started else {"funding_recurring_id": None}))
                 if g.id in off else g for g in goals] + list(other_goals)
    # A goal that is off reserves nothing: its account is cash, and a bill it is
    # linked to is still paid. Only a series Start made goes with it. Start
    # makes none for a goal that is off, and a started plan cannot switch one
    # off: a goal stored as on is off for this answer only.
    linked = [g.id for g in committed if not g.enabled and g.id not in off and g.funding_recurring_id]
    running = {p.id for p in plans if p.status == ScenarioStatus.ACTIVE}
    made = set((await db.scalars(select(PlanGoal.id).where(
        PlanGoal.id.in_(linked), PlanGoal.scenario_id.in_(running), PlanGoal.enabled.is_(True)))).all()
    ) if linked else set()
    committed = [g if g.enabled or g.id in off else _copy(
        g, account_id=None, funding_recurring_id=g.funding_recurring_id if g.id in made else None)
        for g in committed]
    projection = await plan_projection_service.project(
        db, org_id, plans, committed, today=today, horizon_end=horizon)
    base = projection.baseline
    scope = await currency_service.resolve_currency_scope(db, org_id=org_id)

    # ── Categories: the plans' own on their own keys, everything else everyday ──
    named = (await db.execute(select(Category.id, Category.parent_id, Category.type, Category.name)
                              .where(Category.org_id == org_id))).all()
    categories = [row[:3] for row in named]
    enabled = [g for g in (*goals, *other_goals) if g.enabled]
    goal_categories = {g.category_id for g in enabled if g.category_id is not None}
    # Another plan covers its category's spending only if it plans any there.
    masters = {p.category_id for p in plans if p.category_id is not None and (
        p.id == plan.id or p.monthly_budget is not None
        or any(g.scenario_id == p.id and g.category_id is not None for g in enabled))}
    planned = masters | goal_categories
    key_of = {}
    for cid, parent_id, kind in categories:
        if cid in goal_categories:
            key_of[cid] = cid
        elif cid in masters or parent_id in masters:
            key_of[cid] = cid if cid in masters else parent_id
        else:
            # Income by its own category: one salary must not hide the others.
            key_of[cid] = cid if kind == CategoryType.INCOME else parent_id or cid

    # shortcut: one pass per period (about 9 queries each, however many rows),
    # because a series that starts later changes the history of the periods
    # before it. Read the rows once and split them if the route turns out slow.
    sources = [await compute_group_sources(
        # ``today`` only ends the history: the period's start, so it holds still all period.
        db, org_id, start, end, group_key=key_of.__getitem__, currency_scope=scope, today=first,
    ) for start, end in periods]
    first_month = first.replace(day=1)
    # Each period by its own sources: once a new recurring item starts, its old
    # rows leave the average, and months without them are no longer worse.
    usual = [_everyday(s, planned, first_month) for s in sources]
    habits = [_habits(s, planned, worse, lost) for s, (_, _, worse, lost) in zip(sources, usual)]
    # Shown next to what the coming months leave, so the next period's.
    everyday, short = usual[1][0], usual[0][1]
    stress = [e.average_spending + worse + e.average_income for e, _, worse, _ in usual]

    # ── Commitments: per period, what the books do not hold yet ──
    commitments = _commitments(plans, [*goals, *other_goals])
    series_ids = {g.funding_recurring_id for g in enabled
                  if g.funding_recurring_id is not None and g.kind in _MONTHLY_KINDS}
    payments = await _series_payments(db, org_id, series_ids, base, first, horizon)
    committed_in = []
    for window, source in zip(periods, sources):
        booked = {c: s.recurring + s.own_rows for (c, kind), s in source.items() if kind == "expense"}
        total = _ZERO
        for c in commitments:
            if not c.runs(window):
                continue
            if c.category is not None:
                has = min(c.monthly, booked.get(c.category, _ZERO))
                booked[c.category] = booked.get(c.category, _ZERO) - has
            else:
                has = sum((a for day, a in payments.get(c.series, []) if _in(window, day)), _ZERO)
            total += max(_ZERO, c.monthly - has)
        committed_in.append(total)

    # ── The books, day by day ──
    in_currency = {a.account.id: a for a in base.accounts if normalise_currency(a.account.currency) == currency}
    pool = [a for aid, a in in_currency.items() if aid in projection.pool]
    cards = [a for a in in_currency.values() if a.type_slug == "credit_card"]
    shared = [g.account_id for g in enabled if g.id not in off]
    own = {g.account_id: in_currency[g.account_id] for g in purchases
           if g.account_id in in_currency and g.account_id not in shared}
    days = [day for day, _ in base.accounts[0].points] if base.accounts else [base.walk_start]

    def total(accounts) -> list[Decimal]:
        return [sum((a.points[i][1] for a in accounts), _ZERO) for i in range(len(days))]

    cash, debt = total(pool), [-v for v in total(cards)]
    # Another plan's purchase that the books do not have.
    other_ids = {p.id for p in others}
    bought_elsewhere = [(o.on, o.amount) for o in projection.overlays
                        if o.plan_id in other_ids and o.from_pool and o.goal_id is not None
                        and any(g.id == o.goal_id and g.kind == PlanGoalKind.LUMP.value for g in other_goals)]
    cash = [v - sum((a for on, a in bought_elsewhere if on <= day), _ZERO) for day, v in zip(days, cash)]

    def at(day: datetime.date) -> int:
        """The last point on or before ``day`` (the walk goes monthly after 24 months)."""
        return max((i for i, d in enumerate(days) if d <= day), default=0)

    end_at = [at(end) for end in ends]

    # What each account started the period with.
    settled = [Transaction.org_id == org_id, Transaction.status == TransactionStatus.SETTLED,
               Transaction.settled_date >= first]
    since = dict((await db.execute(select(Transaction.account_id, func.sum(signed_amount_expr())).where(
        *settled, Transaction.account_id.in_(in_currency),
        # A correction of the balance is not new money.
        Transaction.is_manual_adjustment.is_(False), balance_contribution_filter(),
    ).group_by(Transaction.account_id))).all())
    started_with = {aid: a.balance - Decimal(str(since.get(aid, 0))) for aid, a in in_currency.items()}

    # ── What each purchase still needs ──
    done = await plan_projection_service._paid_series(
        db, org_id, [g.funding_recurring_id for g in purchases if g.funding_recurring_id]) if started else set()
    bought = {g.id for g in purchases if g.funding_recurring_id in done}
    cats_of = {p.category_id: {c for c, parent, _ in categories if p.category_id in (c, parent)}
               for p in plans if p.category_id is not None}
    paid = await plan_projection_service._already_paid(
        db, org_id, [plan], goals,
        [_copy(g, target_date=g.target_date or datetime.date.max) for g in purchases if g.id not in bought],
        base.walk_start, set(in_currency), {}, cats_of)
    has_paid = {g.id: g.target_amount if g.id in bought else paid.get((plan.id, g.id), _ZERO) for g in purchases}

    # ── The purchases' own accounts: what they hold for their purchases, and the rest ──
    bought_for = {g.category_id for g in purchases if started and g.category_id is not None}
    spent_on = dict((await db.execute(select(Transaction.category_id, -func.sum(signed_amount_expr())).where(
        *settled, Transaction.account_id.in_(in_currency), Transaction.category_id.in_(bought_for),
        reportable_transaction_filter()).group_by(Transaction.category_id))).all()) if bought_for else {}
    period_of = [next((k for k, end in enumerate(ends) if day <= end), PERIODS - 1) for day in days]
    held: dict[int, list[Decimal]] = {}  # account -> for its purchases: today, then at each period's end
    growth = [_ZERO] * len(days)
    for aid, a in own.items():
        mine = [g for g in purchases if g.account_id == aid]
        cap = sum((g.target_amount - has_paid[g.id] for g in mine), _ZERO)
        level = [max(_ZERO, v) for _, v in a.points]
        # Today's money that leaves again within the period is not saved.
        holds = [min(cap, max(_ZERO, a.seed), *(v for v, k in zip(level, period_of) if k == 0))]
        for i in end_at:
            holds.append(max(holds[-1], min(cap, level[i])))
        held[aid] = holds
        # What was over when the period started is not new money, as in the buffer.
        paid_now = sum((Decimal(str(spent_on.get(c, 0))) for c in {g.category_id for g in mine}), _ZERO)
        over = max(_ZERO, started_with[aid] - cap - max(_ZERO, paid_now))
        for i, (v, k) in enumerate(zip(level, period_of)):
            growth[i] += v - min(max(min(cap, v), holds[k]), holds[k + 1]) - over
    books = [c - d + g for c, d, g in zip(cash, debt, growth)]

    # The committed series' payments of a period, as if all left on its first
    # day: where a draft's commitments are. Else Start would move the low days.
    paying = {a.account.id for a in (*pool, *cards)}
    source_of = dict((await db.execute(select(RecurringTransaction.id, RecurringTransaction.account_id)
                                       .where(RecurringTransaction.id.in_(series_ids)))).all()) if series_ids else {}
    leaving = [p for rid, ps in payments.items() if source_of.get(rid) in paying for p in ps]

    history = await _past_balances(db, org_id, first, paying, sum((a.balance for a in (*pool, *cards)), _ZERO))
    if default := buffer is None:
        buffer = max(_ZERO, history[-1].balance)

    def caps(share: Decimal) -> tuple[_Caps, list[Decimal]]:
        """What the purchases can count on, with everyday money worse by ``share``."""
        nets = [h.spending - h.income + share * money for h, money in zip(habits, stress)]
        spent, used = [], _ZERO
        for c, n in zip(committed_in, nets):
            used += c + n
            spent.append(used)
        positions = [books[i] - s - buffer for i, s in zip(end_at, spent)]

        def low(k: int, before: Decimal, spread: Decimal) -> tuple[Decimal, datetime.date] | None:
            """Period k's lowest day: its commitments gone on the first, its
            everyday money spread over its days."""
            start, end = periods[k]
            length = (end - start).days + 1
            inside = [
                (books[i] - before - committed_in[k]
                 - spread * ((day - start).days + 1) / length
                 - sum((a for on, a in leaving if day < on <= end), _ZERO), day)
                for i, day in enumerate(days) if start <= day <= end]
            return min(inside) if inside else None

        level, held = positions[-1], ends[-1]
        out, by = [level], [held]
        for k in range(len(periods) - 2, -1, -1):
            # The buffer guards the period ends, zero every day. A tie is the period's own.
            options = [(positions[k], ends[k]), (level, held)]
            # Not the last period's: the walk may be monthly by then, from a day
            # that moves with the day it is read.
            if k + 2 < len(periods) and (dip := low(k + 1, spent[k], nets[k + 1])) is not None:
                options.append(dip)
            level, held = min(options, key=lambda o: o[0])
            out.append(level)
            by.append(held)
        out.reverse()
        by.reverse()
        # Today: after what this period still owes, with none of its income to come.
        start, end = periods[0]
        left = max(_ZERO, nets[0]) + committed_in[0] + buffer
        today_low = min((books[i] - left - sum((a for on, a in leaving if day < on <= end), _ZERO)
                         for i, day in enumerate(days) if day <= end), default=positions[0])
        return _Caps(min(today_low, out[0]), out, by), positions

    normal, positions = caps(_ZERO)
    strained, strained_positions = caps(MARGIN)

    # ── The purchases, in order ──
    left_in = {aid: holds[0] for aid, holds in held.items()}
    figures = []
    for g in purchases:
        left_to_pay = g.target_amount - has_paid[g.id]
        saved = min(left_to_pay, left_in.get(g.account_id, _ZERO))
        if g.account_id in left_in:
            left_in[g.account_id] -= saved
        figures.append((g, has_paid[g.id], saved, left_to_pay - saved))

    needed = [_q(n) for *_, n in figures]
    arrivals = [([i for i, g in enumerate(purchases) if g.account_id == aid],
                 [_q(b - a) for a, b in zip(holds, holds[1:])]) for aid, holds in held.items()]

    def share_out(c: _Caps) -> tuple[Funding, list[bool]]:
        """By period, so the day it is read changes nothing, and which purchases
        the money that is there today already pays."""
        today_s = fund_in_order(needed, [_q(max(_ZERO, c.now))]).items
        return fund_in_order(needed, c.available, arrivals, c.short), [i.complete_in == 0 for i in today_s]

    funding, there = share_out(normal)
    strain_test, strain_there = share_out(strained)

    def deadline(g: PlanGoal) -> int | None:
        """Its period's index; ``PERIODS``: after the outlook. A date gone by is now."""
        if g.target_date is None:
            return None
        return next((k for k, end in enumerate(ends) if g.target_date <= end), PERIODS)

    def in_time(ready: int | None, today_pays: bool, due: int | None) -> bool:
        """Within the due date's own period the money may come after it."""
        return ready is not None and (today_pays or due is None or ready < due)

    mine = [c for c in commitments if c.plan_id == plan.id]
    own_in = [sum((c.monthly for c in mine if c.runs(window)), _ZERO) for window in periods]
    # What comes into a purchase's own account, so far, is in no position.
    own_money = [list(accumulate(item.shares))
                 for item in fund_in_order(needed, [_ZERO] * PERIODS, arrivals).items]
    # When each leaves the accounts: on its date, or without one when the money is there.
    paid_in = [None if paid_for >= g.target_amount else due if (due := deadline(g)) is not None
               else item.complete_in if need else 0
               for (g, paid_for, *_), need, item in zip(figures, needed, funding.items)]

    # What the household has at each period's end. The plan's money may be in
    # the books already (Start's series): add all of it back, then take it off.
    # What is kept in a purchase's own account is in neither, there or on its way.
    without, with_plan = [], []
    own_so_far = _ZERO
    for k, position in enumerate(positions):
        own_so_far += own_in[k]
        without.append(_q(position + buffer + own_so_far))
        gone = sum((need - own[k] for need, own, at_k in zip(needed, own_money, paid_in)
                    if at_k is not None and at_k <= k), _ZERO)
        with_plan.append(_q(position + buffer - gone))

    reasons: list[Reason] = []
    shown: list[SchedulePurchase] = []
    for n, (g, paid_for, saved, _) in enumerate(figures):
        need, item = needed[n], funding.items[n]
        due, ready = deadline(g), item.complete_in
        if need == 0:
            status = "paid" if paid_for >= g.target_amount else "fits"
            ready = None if status == "paid" else 0
        elif due == PERIODS:  # beyond what can be seen, even when the money is there before
            status = "tight"
            reasons.append(Reason("after_outlook", g.id, item.missing, g.target_date))
        elif ready is None:
            status = "not_yet"
            reasons.append(Reason("missing", g.id, item.missing, g.target_date))
        elif due is not None and ready > due:
            status = "not_yet"
            reasons.append(Reason("late", g.id, None, ends[ready]))
        elif not in_time(ready, there[n], due):
            status = "tight"
            reasons.append(Reason("same_period", g.id, None, ends[ready]))
        elif not in_time(strain_test.items[n].complete_in, strain_there[n], due):
            status = "tight"
            reasons.append(Reason("small_margin", g.id))
        else:
            status = "fits"
        shown.append(SchedulePurchase(
            goal_id=g.id, name=g.name, target_date=g.target_date, price=g.target_amount, paid=_q(paid_for),
            saved=_q(saved), needed=need, status=status,
            ready_period_start=None if ready is None else periods[ready][0],
            ready_by=None if ready is None else ends[ready], missing=item.missing,
            shares=[Share(start, a) for (start, _), a in zip(periods, item.shares) if a > 0],
            balance_after=None if paid_in[n] in (None, PERIODS) else with_plan[paid_in[n]]))

    unpriced = [g.id for g in lumps if not g.target_amount]
    answer = None
    if shown or any(own_in):
        statuses = {p.status for p in shown}
        answer = next((s for s in ("not_yet", "tight") if s in statuses), "fits")
        # The monthly amounts have to fit too, whatever the purchases say.
        if any(own_in) and min(positions) < 0:
            answer = "not_yet"
        elif any(own_in) and answer == "fits" and min(strained_positions) < 0:
            answer = "tight"
            reasons.append(Reason("small_margin"))
        doubts = [Reason("no_price", gid) for gid in unpriced]
        if statuses != {"paid"} or any(own_in):
            if short:
                doubts.append(Reason("short_history"))
            if (low := _q(min(positions))) < 0:
                doubts.append(Reason("below_buffer", None, _q(-low), ends[positions.index(min(positions))]))
        reasons += doubts
        if doubts and answer == "fits":
            answer = "tight"

    # About what is missing a month: enough to have each purchase's money, and
    # that of the ones before it, when its period starts, and to stay there.
    extra = _ZERO
    if answer == "not_yet":
        targets = [(0, 0)]
        for n, (g, need) in enumerate(zip(purchases, needed), 1):
            due = deadline(g)
            if need and due != PERIODS:
                targets.append((PERIODS - 1 if due is None else max(due - 1, 0), n))
        extra = max(_ZERO, *(
            (sum((need - own[m] for need, own in zip(needed[:n], own_money)), _ZERO) - positions[m]) / (m + 1)
            for since, n in targets for m in range(since, PERIODS)))

    spending = income = commits = _ZERO
    rows = []
    for k, (start, end) in enumerate(periods):
        i = end_at[k]
        left = funding.leftover[k]
        spending, income, commits = (
            spending + habits[k].spending, income + habits[k].income, commits + committed_in[k])
        rows.append(SchedulePeriod(
            start=start, end=end, cash=_q(cash[i]), card_debt=_q(debt[i]), commitments=_q(commits),
            everyday_spending=_q(spending), everyday_income=_q(income), purchase_account_growth=_q(growth[i]),
            position=_q(positions[k]), without_plan=without[k], with_plan=with_plan[k],
            available=left + sum((item.shares[k] for item in funding.items), _ZERO), leftover=left,
            held_back_by=None if normal.held_by[k] == end else normal.held_by[k]))
    # Not the current period: only what is left of it is still to come.
    ahead = positions[12] - positions[0]
    return PurchaseSchedule(
        plan_id=plan.id, currency=projection.currency, buffer=buffer, buffer_is_default=default, answer=answer,
        reasons=reasons, everyday=everyday, periods=rows, purchases=shown, unpriced_goal_ids=unpriced,
        plan_monthly=_q(own_in[1]), extra_monthly=_q(extra), year_ahead=YearAhead(
            _q(ahead / 12), _q(ahead),
            [periods[k][0] for k in range(1, 13) if _q(positions[k] - positions[k - 1]) < 0]),
        over_funded_goal_ids=sorted({
            o.goal_id for o in projection.over_funded if o.plan_id == plan.id and o.goal_id is not None}),
        history=history,
        rising=_rising(sources[0], planned, everyday, first_month, {cid: name for cid, _, _, name in named}),
        checks=await _income_checks(db, org_id, sources, everyday, short, scope, first_month))
