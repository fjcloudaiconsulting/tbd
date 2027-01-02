"""``purchase_schedule`` (TBD-888): the money a household can put aside per billing
period, and when a plan's purchases can be paid from it.

The books are real rows; Start is the real one, so "a draft and a started plan
come out the same" is checked against the series and categories Start writes.
"""
import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Account, AccountType, Category, Organization, Transaction
from app.models.base import Base
from app.models.billing import BillingPeriod
from app.models.category import CategoryType
from app.models.recurring import RecurringTransaction
from app.models.scenario import PlanGoal, Scenario
from app.models.transaction import TransactionStatus, TransactionType
from app.models.user import Role, User
from app.services import feature_service, plan_draft_service, plan_lifecycle_service
from app.services.plan_purchase_service import PERIODS, _copy, purchase_schedule

D = Decimal
DAY = datetime.date
TODAY = DAY(2026, 5, 10)
JAN, FEB, MAR, APR = (DAY(2026, m, 10) for m in (1, 2, 3, 4))


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def a_year_of_history(monkeypatch):
    async def entitlements(*_a, **_k):
        return SimpleNamespace(history_lookback_months=12)
    monkeypatch.setattr(feature_service, "get_entitlements", entitlements)


class Home:
    """One household: 1000 in checking, a card, and two empty savings accounts."""

    def __init__(self, db):
        self.db = db

    @classmethod
    async def make(cls, db, *, cycle_day=1, start=DAY(2026, 5, 1)):
        self = cls(db)
        org = Organization(name="Home", billing_cycle_day=cycle_day, primary_currency="EUR")
        db.add(org)
        await db.flush()
        self.org = org.id
        user = User(org_id=org.id, username=f"a{org.id}", email=f"a{org.id}@x.test", password_hash="x", role=Role.OWNER,
                    is_active=True, email_verified=True)
        types = {s: AccountType(org_id=org.id, name=s, slug=s, is_system=True)
                 for s in ("checking", "savings", "credit_card")}
        db.add_all([user, *types.values(), BillingPeriod(org_id=org.id, start_date=start)])
        await db.flush()
        self.user = user.id
        for name, slug, balance in (("main", "checking", "1000"), ("card", "credit_card", "0"),
                                    ("pot", "savings", "0"), ("nest", "savings", "0")):
            account = Account(org_id=org.id, name=name, account_type_id=types[slug].id, balance=D(balance),
                              currency="EUR", is_default=name == "main", is_active=True)
            db.add(account)
            await db.flush()
            setattr(self, name, account)
        self.food = await self.category("Food")
        self.pay = await self.category("Pay", CategoryType.INCOME)
        await db.commit()
        return self

    async def category(self, name, kind=CategoryType.EXPENSE, parent=None):
        cat = Category(org_id=self.org, name=name, slug=name.lower(), type=kind, parent_id=parent)
        self.db.add(cat)
        await self.db.flush()
        return cat.id

    async def row(self, day, amount, category=None, account=None, *, kind="expense", moves=False, **fields):
        """A settled row; ``moves``: the account's balance has it (its own period's rows)."""
        account = account or self.main
        self.db.add(Transaction(
            org_id=self.org, account_id=account.id, category_id=category or self.food, description="x",
            amount=D(amount), type=TransactionType(kind), date=day, settled_date=day,
            **{"status": TransactionStatus.SETTLED, **fields}))
        if moves:
            account.balance += D(amount) if kind == "income" else -D(amount)
        await self.db.commit()

    async def series(self, amount, due, *, kind="income", category=None, account=None, frequency="monthly", **fields):
        r = RecurringTransaction(
            org_id=self.org, account_id=(account or self.main).id, description="s", amount=D(amount), type=kind,
            category_id=category or (self.pay if kind == "income" else self.food), frequency=frequency,
            next_due_date=due, auto_settle=False, is_active=True, **fields)
        self.db.add(r)
        await self.db.commit()
        return r

    async def plan(self, *goals, name="Move", **fields):
        plan = Scenario(org_id=self.org, user_id=self.user, name=name, scenario_type="custom", params_json={},
                        currency="EUR", funding_account_id=self.main.id, **fields)
        self.db.add(plan)
        await self.db.flush()
        for i, goal in enumerate(goals):
            self.db.add(PlanGoal(**{"org_id": self.org, "scenario_id": plan.id, "name": f"g{i}", "tier": "want",
                                    "kind": "lump", "sort_order": i, **goal}))
        await self.db.commit()
        return plan

    async def schedule(self, plan, *others, today=TODAY, buffer=None, off=()):
        async def goals(p):
            return [_copy(g, enabled=g.enabled and g.name not in off)
                    for g in await plan_draft_service.list_goals(self.db, plan=p)]
        return await purchase_schedule(
            self.db, plan, await goals(plan), others, [g for p in others for g in await goals(p)],
            today=today, buffer=None if buffer is None else D(buffer))


def _buy(price, by=None, **fields):
    return {"target_amount": D(price), "target_date": by, **fields}


def _available(s, n=4):
    return [p.available for p in s.periods[:n]]


def _dates(s):
    """All that a household reads: it may not move with Start or with the day."""
    return (s.answer, s.buffer, [(p.name, p.needed, p.status, p.ready_by, p.missing, p.shares, p.balance_after)
                                 for p in s.purchases],
            [(p.start, p.end, p.position, p.available, p.leftover, p.held_back_by, p.without_plan, p.with_plan)
             for p in s.periods], s.reasons, s.plan_monthly, s.extra_monthly, s.year_ahead, s.history)


def _adds_up(s):
    for p in s.periods:
        assert p.position == (p.cash - p.card_debt - p.commitments - p.everyday_spending + p.everyday_income
                              + p.purchase_account_growth - s.buffer), p


async def _eats(home, *amounts, days=(FEB, MAR, APR)):
    for day, amount in zip(days, amounts, strict=True):
        await home.row(day, amount)


# ── new money, everyday spending, the yearly bill ────────────────────────────

async def test_everyday_spending_moves_the_dates_later(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("3500", DAY(2026, 12, 1)))
    before = await home.schedule(plan)
    assert _available(before) == [D("2000.00")] * 4
    assert before.purchases[0].ready_by == DAY(2026, 6, 30)

    await _eats(home, "500", "500", "500")
    after = await home.schedule(plan)
    assert _available(after) == [D("1500.00")] * 4
    assert after.purchases[0].ready_by == DAY(2026, 7, 31)
    assert (after.answer, after.reasons) == ("fits", [])
    assert [(s.period_start, s.amount) for s in after.purchases[0].shares] == [
        (DAY(2026, 5, 1), D("1500.00")), (DAY(2026, 6, 1), D("1500.00")), (DAY(2026, 7, 1), D("500.00"))]
    assert len(after.periods) == PERIODS
    _adds_up(after)


async def test_a_yearly_bill_lowers_every_period_before_it(db):
    """1550, 1650, 550, 650 at the ends: what July's 1200 takes was never free in May."""
    home = await Home.make(db)
    home.main.balance = D("1450")
    await home.series("100", DAY(2026, 5, 15))
    await home.series("1200", DAY(2026, 7, 20), kind="expense", frequency="yearly")
    s = await home.schedule(await home.plan(_buy("600")), buffer="0")
    assert [p.position for p in s.periods[:4]] == [D(1550), D(1650), D(550), D(650)]
    assert _available(s)[1:3] == [D(0), D(0)]
    # The year after's 1200 is beyond the first year's savings too: 550 is the low of both.
    assert _available(s)[0] == min(p.position for p in s.periods)
    assert s.periods[0].held_back_by is not None
    _adds_up(s)


async def test_the_days_before_payday_hold_money_back(db):
    home = await Home.make(db)
    await _eats(home, "600", "600", "600")
    await home.series("600", DAY(2026, 5, 28))
    s = await home.schedule(await home.plan(_buy("900")), buffer="0")
    # Every period ends on 1000; on 27 June, 27/30 of June's 600 is gone and nothing came in.
    assert s.periods[0].position == D("1000.00")
    assert min(p.available for p in s.periods) >= 0
    assert s.periods[0].available < D("500.00")
    assert s.periods[0].held_back_by.day == 27
    # Asked to keep 1000, the ends rule and the days between need only stay above zero.
    kept = await home.schedule(await home.plan(_buy("900")), buffer="1000")
    assert sum(_available(kept, PERIODS)) == 0 and kept.answer == "not_yet"


async def test_everyday_income_counts_once_next_to_the_recurring_salary(db):
    """Side jobs paid by hand count. The old salary, before its recurring item
    was set up with a raise no template matches, is not a second one."""
    home = await Home.make(db)
    side = await home.category("Side", CategoryType.INCOME)
    for day in (FEB, MAR, APR):
        await home.row(day, "300", side, kind="income")
        await home.row(day, "1500", home.pay, kind="income")
    await home.series("2000", DAY(2026, 5, 15))
    s = await home.schedule(await home.plan(_buy("100")))
    assert s.everyday.average_income == D("300.00")
    assert _available(s) == [D("2300.00")] * 4
    _adds_up(s)


async def test_a_home_without_accounts_has_nothing_to_put_aside(db):
    home = await Home.make(db)
    plan = await home.plan(_buy("100"))
    plan.funding_account_id = None
    for account in (home.main, home.card, home.pot, home.nest):
        await db.delete(account)
    await db.commit()
    s = await home.schedule(plan)
    assert (s.answer, s.buffer, _available(s)) == ("not_yet", D(0), [D(0)] * 4)


# ── the same dates on every day, before and after Start ──────────────────────

async def _full_plan(home):
    return await home.plan(
        _buy("900", DAY(2026, 9, 1), name="Sofa", account_id=home.pot.id),
        {"name": "Nest", "kind": "retirement", "monthly_amount": D(120), "account_id": home.nest.id},
        {"name": "Fun", "kind": "monthly_spend", "monthly_amount": D(80)},
        _buy("2600", DAY(2027, 3, 1), name="Fridge"),
        monthly_budget=D(300))


@pytest.mark.parametrize("cycle_day,start", [(1, DAY(2026, 5, 1)), (25, DAY(2026, 4, 25))])
@pytest.mark.parametrize("today", [DAY(2026, 5, 2), DAY(2026, 5, 10), DAY(2026, 5, 24)])  # payday: the 23rd
@pytest.mark.parametrize("buffer", [None, "0"])  # 0: the days before payday decide
async def test_start_moves_no_date(db, cycle_day, start, today, buffer):
    home = await Home.make(db, cycle_day=cycle_day, start=start)
    await home.series("2000", DAY(2026, 5, 23))
    await _eats(home, "700", "600", "800")
    await home.row(JAN, "700")  # a period from 25 April has its last whole month in March
    plan = await _full_plan(home)
    draft = await home.schedule(plan, today=today, buffer=buffer)
    assert draft.answer == "fits", draft.reasons
    assert buffer is None or any(p.held_back_by for p in draft.periods)
    await plan_lifecycle_service.start(db, plan=plan, today=today)
    await db.commit()
    started = await home.schedule(plan, today=today, buffer=buffer)
    assert _dates(started) == _dates(draft)
    _adds_up(started)


@pytest.mark.parametrize("started", [False, True])
async def test_the_day_it_is_read_moves_no_date(db, started):
    """Within one period: the cycle starts on the 25th, so the calendar month turns in it."""
    home = await Home.make(db, cycle_day=25, start=DAY(2026, 4, 25))
    await home.series("2000", DAY(2026, 5, 23))
    await _eats(home, "700", "600", "800", days=(JAN, FEB, MAR))
    plan = await _full_plan(home)
    if started:
        await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 20))
        await db.commit()
    reads = [_dates(await home.schedule(plan, today=day))
             for day in (DAY(2026, 4, 25), DAY(2026, 4, 30), DAY(2026, 5, 1), DAY(2026, 5, 19))]
    for read in reads[1:]:
        assert read == reads[0]


async def test_groceries_bought_today_are_the_ones_expected(db):
    """120 of the usual 500 spent on day 10: in the books now, no longer to come."""
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", "500")
    plan = await home.plan(_buy("3500", DAY(2026, 12, 1)))
    before = await home.schedule(plan)
    await home.row(TODAY, "120", moves=True)
    after = await home.schedule(plan)
    assert _dates(after) == _dates(before)
    assert after.periods[0].everyday_spending == D("380.00")


async def test_a_lapsed_open_period_does_not_stretch_the_first(db):
    """The open period ended weeks ago and nobody closed it: one month's money
    is set against the current cycle, not against several."""
    home = await Home.make(db, cycle_day=25, start=DAY(2026, 2, 25))
    s = await home.schedule(await home.plan(_buy("10")))
    assert [(p.start, p.end) for p in s.periods[:3]] == [
        (DAY(2026, 4, 25), DAY(2026, 5, 24)), (DAY(2026, 5, 25), DAY(2026, 6, 24)),
        (DAY(2026, 6, 25), DAY(2026, 7, 24))]
    assert all(b.start - a.end == datetime.timedelta(days=1) for a, b in zip(s.periods, s.periods[1:]))


# ── what is not free ─────────────────────────────────────────────────────────

async def test_a_card_purchase_counts_on_its_day(db):
    """The same 700 from checking or on the card: the card's debt counts with the cash."""
    async def figures(on_card):
        async with async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)() as own:
            home = await Home.make(own)
            if on_card:
                home.card.close_day, home.card.due_day = 20, 5
                home.card.payment_source_account_id = home.main.id
            await home.series("2000", DAY(2026, 5, 15))
            await home.row(TODAY, "700", await home.category("TV"), home.card if on_card else home.main, moves=True)
            return await home.schedule(await home.plan(_buy("3500", DAY(2026, 12, 1))))
    card, cash = await figures(True), await figures(False)
    assert [p.card_debt for p in card.periods[:1]] == [D("700.00")]
    assert _dates(card) == _dates(cash)
    assert card.periods[0].available == D("1300.00")


@pytest.mark.parametrize("started", [False, True])
async def test_another_active_plan_keeps_its_money(db, started):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("3500", DAY(2026, 12, 1)))
    other = await home.plan(
        {"name": "Nest", "kind": "savings_target", "monthly_amount": D(400), "account_id": home.nest.id},
        _buy("1000", DAY(2026, 7, 10), name="Trip"), name="Trip", monthly_budget=D(100))
    if started:
        await plan_lifecycle_service.start(db, plan=other, today=TODAY)
        await db.commit()
    s = await home.schedule(plan, other)
    # 400 and 100 a month, and July's trip.
    assert [p.position for p in s.periods[:4]] == [D(1500), D(3000), D(3500), D(5000)]
    _adds_up(s)


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("same_category", [False, True])
async def test_a_switched_off_goal_does_not_take_the_household_s_bill_along(db, started, same_category):
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    bill = await home.series("300", DAY(2026, 5, 20), kind="expense")
    plan = await home.plan(
        _buy("900", DAY(2026, 9, 1)),
        {"name": "Off", "kind": "monthly_spend", "monthly_amount": D(300), "enabled": False,
         "funding_recurring_id": bill.id, "category_id": home.food if same_category else None})
    if started:
        await plan_lifecycle_service.start(db, plan=plan, today=TODAY)
        await db.commit()
    s = await home.schedule(plan)
    assert _available(s) == [D("700.00")] * 4
    assert s.purchases[0].ready_by == DAY(2026, 6, 30)


async def test_the_series_start_made_goes_with_a_switched_off_goal(db):
    """Off for this answer: a started plan does not let a goal be switched off for good."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan({"name": "Fun", "kind": "monthly_spend", "monthly_amount": D(300)}, _buy("9"))
    await plan_lifecycle_service.start(db, plan=plan, today=TODAY)
    await db.commit()
    assert _available(await home.schedule(plan)) == [D("700.00")] * 4
    assert _available(await home.schedule(plan, off=["Fun"])) == [D("1000.00")] * 4


async def test_a_monthly_goal_ends_on_its_date(db):
    home = await Home.make(db)
    plan = await home.plan({"name": "Nest", "kind": "savings_target", "monthly_amount": D(50),
                            "target_date": DAY(2026, 6, 20), "account_id": home.nest.id})
    assert [p.commitments for p in (await home.schedule(plan)).periods[:3]] == [D(50), D(100), D(100)]


async def test_a_draft_s_linked_bill_stays_in_the_books(db):
    """Start would not adopt it, so the household still pays it."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    bill = await home.series("300", DAY(2026, 5, 20), kind="expense")
    s = await home.schedule(await home.plan(_buy("100", DAY(2026, 9, 1), funding_recurring_id=bill.id)))
    assert _available(s) == [D("700.00")] * 4


async def test_a_goal_switched_off_reserves_nothing(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15), account=home.nest)
    off = {"name": "Old", "kind": "savings_target", "monthly_amount": D(400), "account_id": home.nest.id,
           "enabled": False}
    assert _available(await home.schedule(await home.plan(_buy("9"), off))) == [D("2000.00")] * 4


async def test_a_purchase_already_made_is_not_a_habit(db):
    """Last months' spending in the plan's own category is the plan's, not everyday money."""
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    house = await home.category("House")
    for day in (FEB, MAR, APR):
        await home.row(day, "900", await home.category(f"Sofa{day}", parent=house))
    s = await home.schedule(await home.plan(_buy("1000"), category_id=house))
    assert s.everyday.average_spending == 0
    assert _available(s) == [D("2000.00")] * 4


# ── what the purchase still needs ────────────────────────────────────────────

async def test_money_saved_in_the_purchase_s_own_account_counts_once(db):
    home = await Home.make(db)
    home.pot.balance = D(250)
    await home.series("100", DAY(2026, 5, 15))
    s = await home.schedule(await home.plan(_buy("400", account_id=home.pot.id)))
    [sofa] = s.purchases
    assert (sofa.saved, sofa.needed, sofa.ready_by) == (D(250), D(150), DAY(2026, 6, 30))
    assert s.buffer == D(1000)  # checking alone


async def test_money_on_its_way_to_the_purchase_s_account_is_not_saved_yet(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await home.series("100", DAY(2026, 5, 25), account=home.pot, occurrence_count=1)
    await _eats(home, "500", "500", "500")
    plan = await home.plan(_buy("100", DAY(2026, 5, 12), account_id=home.pot.id))
    s = await home.schedule(plan)
    assert (s.answer, [r.code for r in s.reasons], s.purchases[0].saved) == ("tight", ["same_period"], D(0))
    assert _available(s) == [D("1600.00"), D("1500.00"), D("1500.00"), D("1500.00")]  # once, in May
    _adds_up(s)
    home.pot.balance = D(100)
    await db.commit()
    s = await home.schedule(plan)
    assert (s.answer, s.purchases[0].saved, _available(s)[0]) == ("fits", D(100), D("1600.00"))


async def test_a_payment_since_start_lowers_what_is_needed_and_a_paid_one_takes_nothing(db):
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"), _buy("500", DAY(2026, 10, 1), name="Lamp"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 2))
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    sofa, lamp = await plan_draft_service.list_goals(db, plan=plan)
    await home.row(TODAY, "300", sofa.category_id, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(300), D(600)), (D(0), D(500))]
    assert s.periods[0].available == D("700.00")

    await home.row(TODAY, "500", lamp.category_id, moves=True, recurring_id=lamp.funding_recurring_id)
    s = await home.schedule(plan)
    assert [(p.status, p.needed) for p in s.purchases] == [("fits", D(600)), ("paid", D(0))]


async def _settle_later(home, date_field, settled_field, amount, category, account, **kw):
    """A settled row whose two dates differ; ``home.row`` stamps both."""
    await home.row(settled_field, amount, category, account, **kw)
    row = (await home.db.scalars(select(Transaction).where(
        Transaction.account_id == account.id).order_by(Transaction.id.desc()))).first()
    row.date, row.settled_date = date_field, settled_field
    await home.db.commit()


async def _spent(home, plan):
    [p] = [g["spent"] for g in await plan_lifecycle_service.progress(home.db, plan=plan)]
    return p


async def test_a_card_purchase_settled_after_start_is_paid(db):
    """Progress and the schedule bucket a card row the same way: dated before
    Start but settled after it, the €300 is spent AND paid."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 2))
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    [sofa] = await plan_draft_service.list_goals(db, plan=plan)
    await _settle_later(home, DAY(2026, 5, 1), DAY(2026, 5, 3), "300", sofa.category_id,
                        home.card, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(300), D(600))]
    assert await _spent(home, plan) == D("300.00")


async def test_a_card_purchase_settled_before_start_is_not_paid(db):
    """The same row fully before Start: nothing spent, nothing paid."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 4))
    plan.started_at = datetime.datetime(2026, 5, 4)
    await db.commit()
    [sofa] = await plan_draft_service.list_goals(db, plan=plan)
    await _settle_later(home, DAY(2026, 5, 2), DAY(2026, 5, 3), "300", sofa.category_id,
                        home.card, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(0), D(900))]
    assert await _spent(home, plan) == D("0.00")


async def test_a_card_purchase_dated_after_start_is_paid(db):
    """Dated and settled after Start on the card: spent and paid."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 2))
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    [sofa] = await plan_draft_service.list_goals(db, plan=plan)
    await _settle_later(home, DAY(2026, 5, 3), DAY(2026, 5, 5), "300", sofa.category_id,
                        home.card, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(300), D(600))]
    assert await _spent(home, plan) == D("300.00")


async def test_a_card_row_settled_before_its_date_and_start_is_not_paid(db):
    """The reverse straddle, dated after Start but settled before it. The
    product refuses settled_date < date, so it is built on the row; both views
    still follow the settlement date."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 2))
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    [sofa] = await plan_draft_service.list_goals(db, plan=plan)
    await _settle_later(home, DAY(2026, 5, 3), DAY(2026, 5, 1), "300", sofa.category_id,
                        home.card, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(0), D(900))]
    assert await _spent(home, plan) == D("0.00")


async def test_a_checking_purchase_dated_before_start_is_not_paid(db):
    """A settled checking row is effective on its transaction date: dated
    before Start it counts on neither view, even settled after it."""
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 2))
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    [sofa] = await plan_draft_service.list_goals(db, plan=plan)
    await _settle_later(home, DAY(2026, 5, 1), DAY(2026, 5, 3), "300", sofa.category_id,
                        home.main, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(0), D(900))]
    assert await _spent(home, plan) == D("0.00")


async def test_a_checking_purchase_dated_after_start_is_paid(db):
    home = await Home.make(db)
    await home.series("1000", DAY(2026, 5, 15))
    plan = await home.plan(_buy("900", DAY(2026, 9, 1), name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=DAY(2026, 5, 2))
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    [sofa] = await plan_draft_service.list_goals(db, plan=plan)
    await _settle_later(home, DAY(2026, 5, 3), DAY(2026, 5, 5), "300", sofa.category_id,
                        home.main, moves=True)
    s = await home.schedule(plan)
    assert [(p.paid, p.needed) for p in s.purchases] == [(D(300), D(600))]
    assert await _spent(home, plan) == D("300.00")


# ── fits, tight, not yet ─────────────────────────────────────────────────────

@pytest.mark.parametrize("price,by,answer,code", [
    ("2900", DAY(2026, 12, 1), "fits", None),
    ("2900", DAY(2026, 6, 20), "tight", "same_period"),  # the money is there by the 30th
    ("2990", DAY(2026, 7, 5), "tight", "small_margin"),  # 10% more on food, and it is July
    ("9000", DAY(2026, 7, 5), "not_yet", "late"),
    ("90000", None, "not_yet", "missing"),
    ("90000", DAY(2030, 1, 1), "tight", "after_outlook"),
    ("100", DAY(2030, 1, 1), "tight", "after_outlook"),  # there long before, but 2030 cannot be seen
])
async def test_the_verdict_and_its_reason(db, price, by, answer, code):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", "500")
    s = await home.schedule(await home.plan(_buy(price, by)))
    assert (s.answer, [r.code for r in s.reasons]) == (answer, [code] if code else [])


async def test_the_plan_takes_its_worst_purchase_and_says_what_has_no_price(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", "500")
    s = await home.schedule(await home.plan(
        _buy("100", DAY(2026, 12, 1)), {"name": "Rug"}, _buy("9000", DAY(2026, 6, 1))))
    assert [p.status for p in s.purchases] == ["fits", "not_yet"] and s.answer == "not_yet"
    assert [r.code for r in s.reasons] == ["late", "no_price"] and len(s.unpriced_goal_ids) == 1
    none = await home.schedule(await home.plan({"name": "Rug"}))
    assert (none.answer, none.purchases, none.reasons) == (None, [], [])


async def test_a_short_history_never_fits(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", days=(MAR, APR))
    s = await home.schedule(await home.plan(_buy("100", DAY(2026, 12, 1))))
    assert (s.answer, [r.code for r in s.reasons]) == ("tight", ["short_history"])


async def test_a_buffer_the_money_does_not_reach_is_said(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", "500")
    s = await home.schedule(await home.plan(_buy("100", DAY(2027, 12, 1))), buffer="4500")
    assert s.answer == "tight" and not s.buffer_is_default
    [reason] = s.reasons
    assert (reason.code, reason.amount, reason.on) == ("below_buffer", D("2000.00"), DAY(2026, 5, 31))


# ── recent months ────────────────────────────────────────────────────────────

async def _months(home, *amounts):
    """Food per month, the last one April."""
    for i, amount in enumerate(reversed(amounts)):
        m = 4 - i
        await home.row(DAY(2026 + (m - 1) // 12, (m - 1) % 12 + 1, 10), amount)


@pytest.mark.parametrize("recent,basis", [
    (("500", "500", "1400"), "average"),  # one odd month: the mean is worse, the median is not
    (("500", "900", "900"), "recent"),
    (("100", "100", "100"), "average"),  # better months promise nothing
])
async def test_only_a_worse_run_of_months_replaces_the_average(db, a_year_of_history, recent, basis):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _months(home, *["500"] * 6, *recent)
    s = await home.schedule(await home.plan(_buy("100")))
    e = s.everyday
    assert (e.basis, e.history_months) == (basis, 9)
    assert e.used_net == (e.recent_net if basis == "recent" else e.average_net)
    # The recurring salary is in the books: everyday money is the food.
    assert abs(_available(s)[1] - (2000 + e.used_net)) <= D("0.01")


async def test_what_is_already_overspent_is_not_expected_again(db, a_year_of_history):
    """Used: 766.67 a month, not the 588.89 average. 700 of food so far is in the books."""
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _months(home, *["500"] * 6, "500", "900", "900")
    await home.row(TODAY, "700", moves=True)
    first = (await home.schedule(await home.plan(_buy("100")))).periods[0]
    assert abs(first.position - (2000 - D("766.67"))) <= D("0.01")


NEW_YEAR_S_EVE = DAY(2026, 12, 30)
DEC, NEW_YEAR = DAY(2026, 12, 1), DAY(2027, 1, 1)


async def _salary_stopped(db, *, bills="9000", paid_until=8):
    """Bills from May to November, a salary of 8000 from May to August only."""
    home = await Home.make(db, start=DEC)
    for month in range(5, 12):
        await home.row(DAY(2026, month, 10), bills)
        if month <= paid_until:
            await home.row(DAY(2026, month, 1), "8000", home.pay, kind="income")
    return home


def _each_month(s):
    """What every period after the current one adds."""
    return {b.without_plan - a.without_plan for a, b in zip(s.periods, s.periods[1:])}


@pytest.mark.parametrize("bills_recur", [False, True])
@pytest.mark.parametrize("december,paid_until,salary,this_month", [
    (None, 8, "8000", -9000),
    ("by hand", 8, "8000", -1000),
    ("linked", 8, "8000", -1000),
    (None, 11, "8000", -1000),
    (None, 8, "9000", -9000),  # a raise: the old rows match no template
])
async def test_a_salary_that_just_became_recurring_is_not_taken_off_again(
    db, a_year_of_history, bills_recur, december, paid_until, salary, this_month,
):
    """TBD-931: the old rows are everyday income until the recurring salary
    starts. From then on they are not, and three months without them is no loss."""
    home = await _salary_stopped(db, paid_until=paid_until)
    series = await home.series(salary, NEW_YEAR)
    if bills_recur:
        await home.series("9000", DAY(2027, 1, 10), kind="expense")
    if december:
        await home.row(DEC, "8000", home.pay, kind="income", moves=True,
                       recurring_id=series.id if december == "linked" else None)
    s = await home.schedule(await home.plan(_buy("100")), today=NEW_YEAR_S_EVE)
    assert _each_month(s) == {D(salary) - 9000}
    assert s.periods[0].without_plan == 1000 + this_month
    # What the screen says next to that figure is about the same months.
    assert (s.everyday.basis, s.everyday.average_income) == ("average", D(0))
    assert "short_history" not in [r.code for r in s.reasons]
    _adds_up(s)


@pytest.mark.parametrize("due", [NEW_YEAR, DAY(2027, 3, 1)])
async def test_a_bill_that_just_became_recurring_is_not_added_again(db, a_year_of_history, due):
    """700 in June and in the last three months: a third of it above its average,
    until the recurring item takes over. By hand or not, it is 700 a month."""
    home = await _salary_stopped(db, bills="1000", paid_until=0)
    rent = await home.category("Rent")
    for month in (6, 9, 10, 11):
        await home.row(DAY(2026, month, 1), "700", rent)
    await home.series("3000", NEW_YEAR)
    await home.series("700", due, kind="expense", category=rent)
    s = await home.schedule(await home.plan(_buy("100")), today=NEW_YEAR_S_EVE)
    assert s.periods[0].without_plan == 1000 - 1700
    assert _each_month(s) == {D(3000) - 1700}


@pytest.mark.parametrize("december", ["0", "2000", "8000"])
async def test_a_salary_that_really_stopped_is_not_expected_again(db, a_year_of_history, december):
    """No recurring one: only what did come in this month counts, in full."""
    home = await _salary_stopped(db)
    if december != "0":
        await home.row(DEC, december, home.pay, kind="income", moves=True)
    s = await home.schedule(await home.plan(_buy("100")), today=NEW_YEAR_S_EVE)
    assert (s.everyday.basis, s.everyday.used_net) == ("recent", D(-9000))
    assert _each_month(s) == {D(-9000)}
    assert s.periods[0].without_plan == 1000 + D(december) - 9000


@pytest.mark.parametrize("recurs,december,ready", [
    (True, 8000, DAY(2027, 3, 31)), (False, 8000, None), (True, 0, DAY(2027, 7, 31)), (False, 0, None)])
async def test_each_income_is_judged_on_its_own(db, a_year_of_history, recurs, december, ready):
    """3000 on every 25th, as always: expected in full until it is in. That
    neither hides a salary that came by hand nor brings back one that did not."""
    home = await _salary_stopped(db)
    side = await home.category("Side", CategoryType.INCOME)
    for month in range(5, 12):
        await home.row(DAY(2026, month, 25), "3000", side, kind="income")
    if recurs:
        await home.series("8000", NEW_YEAR)
    if december:
        await home.row(DEC, "8000", home.pay, kind="income", moves=True)
    plan = await home.plan(_buy("9000"))
    before = await home.schedule(plan, today=DAY(2026, 12, 10), buffer="0")
    await home.row(DAY(2026, 12, 25), "3000", side, kind="income", moves=True)
    after = await home.schedule(plan, today=DAY(2026, 12, 26), buffer="0")
    for s in (before, after):
        assert s.periods[0].without_plan == 1000 + december + 3000 - 9000
        assert s.purchases[0].ready_by == ready
    assert _dates(before) == _dates(after)


async def test_the_margin_leaves_out_a_salary_that_became_recurring(db, a_year_of_history):
    """10% of 5000 a month from January on, not of the old salary too: 3000 a
    month pays 6000 before March either way."""
    home = await _salary_stopped(db, bills="5000")
    await home.series("8000", NEW_YEAR)
    await home.row(DEC, "8000", home.pay, kind="income", moves=True)
    s = await home.schedule(await home.plan(_buy("6000", DAY(2027, 3, 5))), today=NEW_YEAR_S_EVE)
    assert (s.answer, s.reasons) == ("fits", [])


async def test_three_months_are_not_compared(db):
    home = await Home.make(db)
    await _eats(home, "100", "500", "900")
    assert (await home.schedule(await home.plan(_buy("1")))).everyday.basis == "not_compared"


async def _settles(home, series, day):
    """What the generator does when a payment of the series happens."""
    row = Transaction(
        org_id=home.org, account_id=series.account_id, category_id=series.category_id, description="s",
        amount=series.amount, type=TransactionType(series.type), date=day, settled_date=day,
        status=TransactionStatus.SETTLED, recurring_id=series.id)
    account = await home.db.get(Account, series.account_id)
    account.balance += series.amount if series.type == "income" else -series.amount
    series.next_due_date, series.occurrences_elapsed = day.replace(month=day.month + 1), 1
    home.db.add(row)
    await home.db.commit()


def _ready(s):
    return [(p.ready_by, p.missing) for p in s.purchases]


@pytest.mark.parametrize("amount, salary, ready", [
    ("100", None, [None, DAY(2026, 5, 31)]),  # it is all the second one's
    ("150", None, [None, DAY(2026, 5, 31)]),  # 50 over
    ("200", None, [DAY(2026, 5, 31)] * 2),
    ("100", "60", [DAY(2026, 6, 30), DAY(2026, 5, 31)]),
])
async def test_money_for_a_purchase_s_own_account_stays_with_it_once_it_is_there(db, amount, salary, ready):
    home = await Home.make(db)
    income = await home.series(amount, DAY(2026, 5, 25), account=home.pot, occurrence_count=1)
    pay = await home.series(salary, DAY(2026, 5, 15)) if salary else None
    plan = await home.plan(_buy("100", DAY(2026, 9, 1)), _buy("100", DAY(2026, 10, 1), account_id=home.pot.id))
    before = await home.schedule(plan)
    await _settles(home, income, DAY(2026, 5, 25))
    if pay:
        await _settles(home, pay, DAY(2026, 5, 15))
    after = await home.schedule(plan, today=DAY(2026, 5, 26))
    assert [r for r, _ in _ready(before)] == ready
    assert before.purchases[1].saved == 0 and after.purchases[1].saved == 100  # there only once it is
    assert _ready(after) == _ready(before)
    assert [p.position for p in after.periods] == [p.position for p in before.periods]
    _adds_up(before)
    _adds_up(after)


async def test_money_for_a_purchase_s_own_account_is_not_in_the_chart_nor_in_the_advice(db):
    home = await Home.make(db)
    await home.series("100", DAY(2026, 5, 25), account=home.pot, occurrence_count=1)
    plan = await home.plan(_buy("240", DAY(2026, 7, 1)), _buy("100", DAY(2026, 7, 1), account_id=home.pot.id))
    s = await home.schedule(plan)
    assert [p.without_plan for p in s.periods[:3]] == [D(1000)] * 3
    assert [p.with_plan for p in s.periods[:3]] == [D(1000), D(1000), D(760)]
    assert s.extra_monthly == D(120)  # 240 by the end of June, none of it from the pot


async def test_a_purchase_uses_its_own_account_s_money_first_whatever_comes_in_first(db):
    home = await Home.make(db)
    pay = await home.series("200", DAY(2026, 5, 12), occurrence_count=1)
    await home.series("150", DAY(2026, 5, 26), account=home.pot)
    plan = await home.plan(_buy("250", account_id=home.pot.id), _buy("60"), _buy("100", account_id=home.pot.id))
    before = await home.schedule(plan)
    await _settles(home, pay, DAY(2026, 5, 12))
    after = await home.schedule(plan, today=DAY(2026, 5, 18))
    assert _ready(before) == _ready(after)
    assert [r for r, _ in _ready(after)] == [DAY(2026, 5, 31), DAY(2026, 5, 31), DAY(2026, 6, 30)]


async def test_a_short_household_leaves_a_purchase_the_money_in_its_own_account(db):
    """The rent takes 80 more than comes in: the pot's 100 is the pot's purchase's
    all the same, and of the 100 over the others get what the 80 leave."""
    home = await Home.make(db)
    await home.series("80", DAY(2026, 5, 28), kind="expense", occurrence_count=1)
    income = await home.series("200", DAY(2026, 5, 25), account=home.pot, occurrence_count=1)
    plan = await home.plan(_buy("100"), _buy("100", account_id=home.pot.id))
    before = await home.schedule(plan)
    await _settles(home, income, DAY(2026, 5, 25))
    after = await home.schedule(plan, today=DAY(2026, 5, 26))
    assert _ready(before) == _ready(after) == [(None, D(80)), (DAY(2026, 5, 31), D(0))]


async def test_what_the_purchase_s_account_had_over_is_not_new_money(db):
    home = await Home.make(db)
    home.pot.balance = D(500)
    plan = await home.plan(_buy("100"), _buy("200", account_id=home.pot.id))
    s = await home.schedule(plan)
    assert (_ready(s), s.purchases[1].saved) == ([(None, D(100)), (DAY(2026, 5, 31), D(0))], D(200))


@pytest.mark.parametrize("payer", ["pot", "main"])
async def test_paying_the_purchase_moves_no_other(db, payer):
    home = await Home.make(db)
    home.pot.balance = D(500)
    await home.series("100", DAY(2026, 5, 15))
    plan = await home.plan(_buy("150"), _buy("300", DAY(2026, 7, 1), account_id=home.pot.id, name="Sofa"))
    await plan_lifecycle_service.start(db, plan=plan, today=TODAY)
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    before = await home.schedule(plan)
    sofa = (await plan_draft_service.list_goals(db, plan=plan))[1]
    await home.row(TODAY, "300", sofa.category_id, getattr(home, payer), moves=True)
    after = await home.schedule(plan)
    assert after.purchases[1].status == "paid"
    assert _ready(before)[0] == _ready(after)[0] == (DAY(2026, 6, 30), D(0))


async def test_money_leaving_the_purchase_s_account_this_period_is_not_saved(db):
    home = await Home.make(db)
    home.pot.balance = D(100)
    await home.series("100", DAY(2026, 5, 20), kind="expense", account=home.pot, occurrence_count=1)
    [sofa] = (await home.schedule(await home.plan(_buy("100", account_id=home.pot.id)))).purchases
    assert (sofa.saved, sofa.ready_by, sofa.missing) == (D(0), None, D(100))


# ── the default buffer ───────────────────────────────────────────────────────

async def test_the_default_buffer_is_the_balance_the_period_started_with(db):
    home = await Home.make(db)
    plan = await home.plan(_buy("100"))
    assert (await home.schedule(plan)).buffer == D("1000.00")
    await home.row(DAY(2026, 5, 3), "2000", home.pay, kind="income", moves=True)
    await home.row(DAY(2026, 5, 4), "300", await home.category("TV"), home.card, moves=True)
    s = await home.schedule(plan)
    assert (s.buffer, s.buffer_is_default) == (D("1000.00"), True)
    assert s.periods[0].available == D("1700.00")


async def test_a_household_in_debt_pays_it_off_first(db):
    """1000 in cash and 5000 on the card: 99 a month never gets it above zero."""
    home = await Home.make(db)
    home.card.balance = D(-5000)
    await home.series("100", DAY(2026, 5, 15))
    await _eats(home, "1", "1", "1")
    s = await home.schedule(await home.plan(_buy("1200")))
    assert (s.buffer, s.buffer_is_default) == (D(0), True)
    assert sum(_available(s, PERIODS)) == 0
    assert s.answer == "not_yet" and s.purchases[0].missing == D(1200)


async def test_correcting_a_balance_is_not_new_money(db):
    home = await Home.make(db)
    plan = await home.plan(_buy("100"))
    await home.row(DAY(2026, 5, 3), "4000", home.pay, kind="income", moves=True, is_manual_adjustment=True)
    s = await home.schedule(plan)
    assert s.buffer == D("5000.00") and s.periods[0].available == 0


# ── what the screen shows (TBD-907) ──────────────────────────────────────────

async def test_with_and_without_the_plan(db):
    """1500 a month is left; the plan takes 200 of it and 2000 in July."""
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", "500")
    s = await home.schedule(await home.plan(
        _buy("2000", DAY(2026, 7, 10)), _buy("100"), monthly_budget=D(200)))
    assert [p.without_plan for p in s.periods[:4]] == [D(2500), D(4000), D(5500), D(7000)]
    # The undated 100 leaves in June: May's 1300 and June's money pay the 2000 first.
    assert [p.with_plan for p in s.periods[:4]] == [D(2300), D(3500), D(2800), D(4100)]
    assert [(p.ready_by, p.balance_after) for p in s.purchases] == [
        (DAY(2026, 6, 30), D(2800)), (DAY(2026, 6, 30), D(3500))]
    assert s.plan_monthly == D(200) and s.extra_monthly == 0


async def test_what_is_missing_a_month_makes_the_plan_fit(db):
    """Put the missing amount in as income and the same plan is no longer "not yet"."""
    home = await Home.make(db)
    await home.series("700", DAY(2026, 5, 1))
    await _eats(home, "500", "500", "500")
    plan = await home.plan(_buy("300", DAY(2026, 8, 1)), _buy("2000", DAY(2026, 11, 10)))
    s = await home.schedule(plan)
    # 2300 before November starts, in six months of 200.
    assert s.answer == "not_yet" and s.extra_monthly == D("183.33")
    await home.series("184", DAY(2026, 5, 1))
    assert {p.status for p in (await home.schedule(plan)).purchases} <= {"fits", "tight"}


async def test_a_household_that_spends_more_than_it_earns_is_told_the_whole_gap(db):
    home = await Home.make(db)
    await home.series("400", DAY(2026, 5, 1))
    await _eats(home, "500", "500", "500")
    s = await home.schedule(await home.plan(_buy("120")))
    assert s.answer == "not_yet"
    assert s.periods[12].without_plan - s.periods[0].without_plan == D(-1200)
    assert s.extra_monthly == D("105.00")  # the 100 a month, and 120 over 24 months


async def test_the_year_ahead_counts_everyday_money(db):
    """TBD-932: 8000 comes in, 5000 of bills and 4000 of everyday spending go
    out. Before everyday spending the year looked 3000 a month better."""
    home = await Home.make(db)
    home.main.balance = D("35278")
    await home.series("8000", DAY(2026, 5, 15))
    await home.series("5000", DAY(2026, 5, 20), kind="expense")
    await _eats(home, "4000", "4000", "4000")
    s = await home.schedule(await home.plan(_buy("4900", DAY(2026, 8, 10))))
    last = s.periods[-1]
    assert (last.with_plan, last.without_plan) == (D(6378), D(11278))
    assert (s.year_ahead.monthly, s.year_ahead.total) == (D(-1000), D(-12000))
    assert s.year_ahead.short == [p.start for p in s.periods[1:13]]


async def test_the_year_ahead_is_what_is_left_after_the_plan_s_monthly_amounts(db):
    """1300 a month, and a yearly bill of 3000 in September. The 2000 bought in
    July is in the balances. The year starts after this month, which 700 spent
    today makes unlike the others."""
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await home.series("3000", DAY(2026, 9, 20), kind="expense", frequency="yearly")
    await _eats(home, "500", "500", "500")
    await home.row(TODAY, "700", moves=True)
    s = await home.schedule(await home.plan(_buy("2000", DAY(2026, 7, 10)), monthly_budget=D(200)))
    assert (s.year_ahead.monthly, s.year_ahead.total) == (D(1050), D(12600))
    assert s.year_ahead.short == [DAY(2026, 9, 1)]
    # The Plans screen's two figures say the same.
    left = s.periods[12].without_plan - s.periods[0].without_plan
    assert left - 12 * s.plan_monthly == s.year_ahead.total


async def test_a_goal_its_own_series_pays_too_much_for_is_named(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    gym, trip = await home.category("Gym"), await home.category("Trip")
    big = await home.series("150", DAY(2026, 5, 20), kind="expense", category=gym)
    small = await home.series("50", DAY(2026, 5, 20), kind="expense", category=gym)
    await home.series("90", DAY(2026, 5, 20), kind="expense", category=trip)

    def goal(name, series):
        return {"name": name, "kind": "monthly_spend", "monthly_amount": D(100), "funding_recurring_id": series.id}
    # The plan's own budget is over too, and is no goal.
    plan = await home.plan(goal("Over", big), goal("Under", small), category_id=trip, monthly_budget=D(10))
    [over, _] = await plan_draft_service.list_goals(db, plan=plan)
    assert (await home.schedule(plan)).over_funded_goal_ids == [over.id]
    # Another plan's goals are not this one's.
    other = await home.plan(name="Other", status="active")
    assert (await home.schedule(other, plan)).over_funded_goal_ids == []


@pytest.mark.parametrize("budget,answer", [(1000, "fits"), (1400, "tight"), (1600, "not_yet")])
async def test_a_plan_with_only_monthly_amounts_has_an_answer(db, budget, answer):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "1500", "1500", "1500")
    await home.series("1000", DAY(2026, 5, 1))
    s = await home.schedule(await home.plan(monthly_budget=D(budget)))
    assert s.answer == answer, s.reasons
    assert s.extra_monthly == (100 if answer == "not_yet" else 0)


@pytest.mark.parametrize("budget,answer", [(1000, "fits"), (1400, "tight"), (1600, "not_yet")])
async def test_a_purchase_that_is_covered_does_not_hide_monthly_amounts_that_do_not_fit(db, budget, answer):
    """Saved in full in its own account, and then paid."""
    home = await Home.make(db)
    home.pot.balance = D(100)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "1500", "1500", "1500")
    await home.series("1000", DAY(2026, 5, 1))
    plan = await home.plan(_buy("100", account_id=home.pot.id), monthly_budget=D(budget))
    extra = 100 if answer == "not_yet" else 0
    saved = await home.schedule(plan)
    assert (saved.answer, saved.extra_monthly) == (answer, extra), saved.reasons

    await plan_lifecycle_service.start(db, plan=plan, today=TODAY)
    plan.started_at = datetime.datetime(2026, 5, 2)
    await db.commit()
    [lamp] = await plan_draft_service.list_goals(db, plan=plan)
    await home.row(TODAY, "100", lamp.category_id, home.pot, moves=True)
    paid = await home.schedule(plan)
    assert [p.status for p in paid.purchases] == ["paid"]
    assert (paid.answer, paid.extra_monthly) == (answer, extra), paid.reasons


async def test_a_balance_moves_when_a_card_purchase_settles_not_when_it_was_made(db):
    home = await Home.make(db)
    await home.row(DAY(2026, 3, 1), "1")
    plan = await home.plan(_buy("1"))
    before = await home.schedule(plan)
    await home.row(DAY(2026, 5, 3), "40", account=home.card, moves=True)
    row = (await db.scalars(select(Transaction).where(Transaction.account_id == home.card.id))).one()
    row.date = DAY(2026, 4, 28)
    await db.commit()
    after = await home.schedule(plan)
    assert (after.buffer, after.history) == (before.buffer, before.history)


async def test_past_balances_run_up_to_this_period(db, a_year_of_history):
    home = await Home.make(db)
    await home.row(DAY(2026, 2, 3), "50")
    await home.row(DAY(2026, 3, 10), "200", home.pay, kind="income")
    await home.row(DAY(2026, 4, 10), "30", account=home.card)
    await home.row(DAY(2026, 4, 11), "999", kind="income", category=home.pay, is_manual_adjustment=True)
    await home.row(DAY(2026, 5, 3), "100", moves=True)
    s = await home.schedule(await home.plan(_buy("1")))
    assert [(h.on, h.balance) for h in s.history] == [
        (DAY(2026, 2, 28), D(830)), (DAY(2026, 3, 31), D(1030)), (DAY(2026, 4, 30), D(1000))]
    assert s.buffer == D(1000)


async def test_the_spending_that_rose_is_named(db, a_year_of_history):
    home = await Home.make(db)
    fun, rent = await home.category("Fun"), await home.category("Rent")
    pizza = await home.category("Pizza", parent=home.food)
    for m in range(1, 10):
        day = DAY(2025, 7 + m, 10) if m <= 5 else DAY(2026, m - 5, 10)  # August to April
        late = day >= FEB
        await home.row(day, "600" if late else "300", pizza)
        await home.row(day, "50" if late else "100", fun)
        await home.row(day, "700", rent)
    s = await home.schedule(await home.plan(_buy("1")))
    assert [(r.name, r.usual, r.recent) for r in s.rising] == [("Food", D("400.00"), D("600.00"))]


async def test_income_that_cannot_be_right_is_pointed_out(db):
    home = await Home.make(db)
    plan = await home.plan(_buy("1"))
    assert (await home.schedule(plan)).checks == ["no_income"]
    await _eats(home, "500", "500", "500")
    await home.series("2000", DAY(2026, 5, 15))
    assert (await home.schedule(plan)).checks == ["income_not_seen"]  # three months without a salary
    for day in (FEB, MAR, APR):
        await home.row(day, "1900", home.pay, kind="income")
    assert (await home.schedule(plan)).checks == []


# ── cost ─────────────────────────────────────────────────────────────────────

async def test_it_writes_nothing_and_its_queries_do_not_grow_with_the_books(db):
    home = await Home.make(db)
    await home.series("2000", DAY(2026, 5, 15))
    await _eats(home, "500", "500", "500")
    await home.series("5", DAY(2026, 6, 1), kind="expense")
    plan = await _full_plan(home)
    statements = []

    @event.listens_for(db.bind.sync_engine, "before_cursor_execute")
    def _seen(_c, _cur, sql, *_a):
        statements.append(sql)

    await home.schedule(plan)
    first = len(statements)
    assert not [q for q in statements if not q.lstrip().upper().startswith(("SELECT", "WITH"))]
    for i in range(10):
        await home.row(APR, "5", await home.category(f"c{i}"))
        await home.series("5", DAY(2026, 6, 1 + i), kind="expense")
    statements.clear()
    await home.schedule(plan)
    assert not [q for q in statements if not q.lstrip().upper().startswith(("SELECT", "WITH"))]
    assert len(statements) <= first + 5
    assert await db.scalar(select(func.count()).select_from(BillingPeriod)) == 1
