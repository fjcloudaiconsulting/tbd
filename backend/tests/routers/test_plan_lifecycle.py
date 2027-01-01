"""Plans lifecycle (TBD-602): Draft -> Start -> Finish | Delete, edit after
start, budget rollover at period close, broken links.

- Every transition run twice leaves identical rows.
- Start creates the master category, one child per enabled goal, the tag (an
  existing one adopted), the funding series, the start balances, the current
  Budget and the frozen baseline; a refused Start writes nothing.
- Finish and Delete stop the series, keep the current Budget and all history,
  and drop the later Budgets.
- Progress is keyed on the goal's category and account, never on the series.
- Rollover: scheduler close, manual close and ``ensure_future_periods`` each
  give every healthy active plan the new period's Budget; a plan with a broken
  link needs attention and is skipped.

The concurrent-Start fence needs InnoDB row locks: ``test_plan_lifecycle_mysql.py``.
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
import pytest_asyncio
from dateutil.relativedelta import relativedelta
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import settings as app_settings
from app.models import Base
from app.models.account import Account, AccountType, PaymentStrategy
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.recurring import RecurringTransaction
from app.models.scenario import PlanGoal, Scenario, ScenarioStatus
from app.models.tag import Tag
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization, Role, User
from app.routers.recurring import router as recurring_router
from app.routers.transactions import router as transactions_router
from app.schemas.recurring import RecurringCreate
from app.services import billing_service, org_data_service, plan_lifecycle_service, recurring_service
from app.services.scheduler.jobs.billing_close import BillingCloseJob
from tests.routers.test_plan_drafts import _client

TODAY = datetime.date.today()
PERIOD_START = billing_service.current_cycle_window(1, TODAY)[0]


@pytest.fixture(autouse=True)
def _enable_plans(monkeypatch, plans_entitled):
    monkeypatch.setattr(app_settings, "feature_plans", True)


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def w(factory) -> dict:
    """alice (a member, the creator) and bob (another member) in acme, carol
    in another org; checking, savings, a card and a dollar account; the open
    period of the current cycle."""
    async with factory() as db:
        org = Organization(name="acme", billing_cycle_day=1, primary_currency="EUR")
        other = Organization(name="other", billing_cycle_day=1, primary_currency="EUR")
        db.add_all([org, other])
        await db.flush()
        for name, o, role in (("alice", org, Role.MEMBER), ("bob", org, Role.MEMBER),
                              ("carol", other, Role.OWNER)):
            db.add(User(org_id=o.id, username=name, email=f"{name}@x.test", password_hash="x",
                        role=role, is_active=True, email_verified=True))
        types = {slug: AccountType(org_id=org.id, name=slug, slug=slug, is_system=True)
                 for slug in ("checking", "savings", "credit_card")}
        db.add_all(types.values())
        await db.flush()

        def acc(name, slug, balance, currency="EUR"):
            return Account(org_id=org.id, account_type_id=types[slug].id, name=name,
                           balance=Decimal(balance), currency=currency, is_active=True)

        accounts = {"main": acc("Main", "checking", "1000"), "savings": acc("Savings", "savings", "200"),
                    "pot": acc("Pot", "savings", "0"), "card": acc("Card", "credit_card", "0"),
                    "usd": acc("Dollars", "checking", "10", "USD")}
        db.add_all(accounts.values())
        db.add(BillingPeriod(org_id=org.id, start_date=PERIOD_START))
        await db.flush()
        # Pending on the savings account: part of its start balance, never progress.
        other_cat = Category(org_id=org.id, name="Other", type=CategoryType.BOTH)
        db.add(other_cat)
        await db.flush()
        db.add(Transaction(org_id=org.id, account_id=accounts["savings"].id, category_id=other_cat.id,
                           description="Interest", amount=Decimal(30), type=TransactionType.INCOME,
                           status=TransactionStatus.PENDING, date=TODAY))
        await db.commit()
        return {"org": org.id, "other_cat": other_cat.id, **{k: a.id for k, a in accounts.items()}}


TARGET = TODAY + relativedelta(months=11)
FLIGHTS_PERIOD = billing_service.current_cycle_window(1, TODAY + datetime.timedelta(days=90))[0]


def _periods(n: int) -> list[datetime.date]:
    return [PERIOD_START + relativedelta(months=i) for i in range(n)]


async def _budget_amounts(factory, org_id: int) -> dict[datetime.date, Decimal]:
    async with factory() as db:
        return {b.period_start: b.amount for b in (await db.scalars(
            select(Budget).where(Budget.org_id == org_id))).all()}


def _goals(w: dict) -> list[dict]:
    return [
        {"name": "Flights", "tier": "essential", "kind": "lump", "target_amount": "600.00",
         "target_date": (TODAY + datetime.timedelta(days=90)).isoformat()},
        {"name": "Food", "tier": "want", "kind": "monthly_spend", "monthly_amount": "100.00"},
        {"name": "Fund", "tier": "dream", "kind": "savings_target", "target_amount": "1000.00",
         "target_date": TARGET.isoformat(), "monthly_amount": "50.00", "account_id": w["savings"]},
        {"name": "Later", "tier": "dream", "kind": "monthly_spend", "monthly_amount": "10.00",
         "enabled": False},
    ]


def _draft(c, w: dict, *, name="Lisbon trip!", goals=None, **fields) -> int:
    body = {"name": name, "scenario_type": "custom", "horizon_months": 24,
            "params": {"scenario_type": "custom", "label": "x", "events": []},
            "monthly_budget": "300.00", "funding_account_id": w["main"], **fields}
    res = c.post("/api/v1/scenarios", json=body)
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    for g in _goals(w) if goals is None else goals:
        assert c.post(f"/api/v1/scenarios/{pid}/goals", json=g).status_code == 201
    return pid


_SKIP = {"created_at", "updated_at", "started_at", "finished_at", "first_seen_at"}


async def _rows(factory, org_id: int) -> dict:
    """Every row a transition can touch, as plain values."""
    out = {}
    async with factory() as db:
        for model in (Scenario, PlanGoal, Category, Tag, Budget, RecurringTransaction, Transaction):
            rows = (await db.scalars(select(model).where(model.org_id == org_id).order_by(model.id))).all()
            out[model.__tablename__] = [
                {c.key: getattr(r, c.key) for c in model.__mapper__.column_attrs if c.key not in _SKIP}
                for r in rows]
    return out


async def _goal(factory, pid: int, name: str) -> PlanGoal:
    async with factory() as db:
        return (await db.scalars(select(PlanGoal).where(
            PlanGoal.scenario_id == pid, PlanGoal.name == name))).one()


def _rclient(factory, username: str):
    """``_client`` with the recurring router too: the Recurring page's PUT."""
    client = _client(factory, username)
    client.app.include_router(recurring_router)
    return client


def _tclient(factory, username: str):
    """``_client`` with the transactions router too: the Transactions page's PUT."""
    client = _client(factory, username)
    client.app.include_router(transactions_router)
    return client


async def test_start_creates_one_set_of_rows_and_a_second_start_changes_nothing(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert res.status_code == 200, res.text
        plan = res.json()
        assert plan["status"] == "active" and plan["started_at"]
        assert plan["baseline_projection_json"]["currency"] == "EUR"
        once = await _rows(factory, w["org"])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    assert await _rows(factory, w["org"]) == once

    async with factory() as db:
        row = await db.get(Scenario, pid)
        master = await db.get(Category, row.category_id)
        assert (master.name, master.parent_id, master.type) == ("Lisbon trip!", None, CategoryType.BOTH)
        tag = await db.get(Tag, row.tag_id)
        assert tag.name_normalized == "lisbon trip"
        budgets = (await db.scalars(select(Budget).where(Budget.org_id == w["org"]))).all()
        # TBD-802: the cap plus this period's Food payment; Flights falls in a later period.
        assert [(b.category_id, b.period_start, b.amount) for b in budgets] == [
            (master.id, PERIOD_START, Decimal("400.00"))]
        goals = {g.name: g for g in (await db.scalars(select(PlanGoal).where(PlanGoal.scenario_id == pid))).all()}
        series = {}
        for name in ("Flights", "Food", "Fund"):
            g = goals[name]
            child = await db.get(Category, g.category_id)
            assert (child.parent_id, child.name) == (master.id, name)
            series[name] = await db.get(RecurringTransaction, g.funding_recurring_id)
        # The disabled goal gets nothing.
        assert (goals["Later"].category_id, goals["Later"].funding_recurring_id) == (None, None)
        flights, food, fund = series["Flights"], series["Food"], series["Fund"]
        assert (flights.type, flights.amount, flights.account_id, flights.next_due_date,
                flights.occurrence_count) == ("expense", Decimal("600.00"), w["main"],
                                              TODAY + datetime.timedelta(days=90), 1)
        assert (food.type, food.amount, food.account_id, food.next_due_date, food.occurrence_count) == (
            "expense", Decimal("100.00"), w["main"], TODAY, None)
        # Today, then monthly through the target date: twelve contributions.
        assert (fund.type, fund.amount, fund.account_id, fund.to_account_id, fund.occurrence_count) == (
            "transfer", Decimal("50.00"), w["main"], w["savings"], 12)
        # Balance plus the pending delta.
        assert goals["Fund"].start_balance == Decimal("230.00")

    # Each later period: the cap and Food; the lump only in its own period.
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=4)
    assert await _budget_amounts(factory, w["org"]) == {
        d: Decimal("1000.00") if d == FLIGHTS_PERIOD else Decimal("400.00")
        for d in _periods(5)}


async def test_start_adopts_an_existing_tag_of_the_same_normalised_name(factory, w):
    async with factory() as db:
        db.add(Tag(org_id=w["org"], name="Lisbon  Trip", name_normalized="lisbon trip"))
        await db.commit()
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    async with factory() as db:
        tags = (await db.scalars(select(Tag).where(Tag.org_id == w["org"]))).all()
        assert len(tags) == 1 and (await db.get(Scenario, pid)).tag_id == tags[0].id


TAKEN = "plan_account_taken"


def _refusals(w: dict) -> dict[str, tuple[dict, list[dict], str | None, str]]:
    """case -> (plan fields, goals, the 409's code (None: a 422), what it says).
    An account another claim holds is a conflict (409); a wrong kind of
    account, or a missing one, is invalid input (422)."""
    fund = {"name": "Fund", "tier": "want", "kind": "savings_target", "monthly_amount": "10.00"}
    return {
        "funding account is a liability": (
            {"funding_account_id": w["card"]}, [], None, "funded from a credit card or loan"),
        "funding account is its own goal account": (
            {}, [{**fund, "account_id": w["main"]}], TAKEN, f"account {w['main']} is the goal account"),
        "goal account is a liability": (
            {}, [{**fund, "account_id": w["card"]}], None, "save into a credit card or loan"),
        "two enabled goals on one account": (
            {}, [{**fund, "account_id": w["pot"]}, {**fund, "name": "Two", "account_id": w["pot"]}],
            TAKEN, f"account {w['pot']} already backs another enabled goal"),
        "a transfer goal without an account": ({}, [fund], None, "needs an account to save into"),
        "goal account is another active plan's funding account": (
            {"funding_account_id": w["pot"]}, [{**fund, "account_id": w["main"]}],
            TAKEN, f"account {w['main']} funds an active plan"),
        "funding account is another active plan's goal account": (
            {"funding_account_id": w["savings"]}, [], TAKEN, f"account {w['savings']} is the goal account"),
        "the tag is another active plan's": ({"name": "Lisbon trip"}, [], "plan_tag_taken", "would be shared"),
    }


def _refused(res, code: str | None, says: str) -> bool:
    """A coded 409 (``{"code", "message"}``) or a plain 422 that says ``says``."""
    if code is None:
        return res.status_code == 422 and says in res.json()["detail"]
    detail = res.json()["detail"]
    return res.status_code == 409 and detail["code"] == code and says in detail["message"]


@pytest.mark.parametrize("case", list(_refusals({k: 0 for k in ("main", "card", "pot", "savings")})))
async def test_start_refuses_and_writes_nothing(factory, w, case):
    fields, goals, code, says = _refusals(w)[case]
    with _client(factory, "alice") as alice:
        # The other active plan: funded from main, saving into savings.
        first = _draft(alice, w)
        assert alice.post(f"/api/v1/scenarios/{first}/start").status_code == 200
        pid = _draft(alice, w, **{"name": "Second", **fields}, goals=goals)
        before = await _rows(factory, w["org"])
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert _refused(res, code, says), (case, res.text)
    assert await _rows(factory, w["org"]) == before


async def test_start_refuses_a_funding_account_in_another_currency(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[])
        async with factory() as db:  # the link was valid when set; the account changed since
            (await db.get(Account, w["main"])).currency = "USD"
            await db.commit()
        before = await _rows(factory, w["org"])
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert res.status_code == 422 and "USD" in res.json()["detail"]
    assert await _rows(factory, w["org"]) == before


async def test_only_the_creator_or_an_admin_moves_the_lifecycle(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[])
    for who, code in (("bob", 403), ("carol", 404)):
        with _client(factory, who) as c:
            for path in ("start", "finish"):
                assert c.post(f"/api/v1/scenarios/{pid}/{path}").status_code == code
            assert c.delete(f"/api/v1/scenarios/{pid}").status_code == code
    async with factory() as db:
        assert (await db.get(Scenario, pid)).status == ScenarioStatus.DRAFT


async def test_finish_and_start_refuse_the_wrong_state(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[])
        assert alice.post(f"/api/v1/scenarios/{pid}/finish").status_code == 409
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        assert alice.post(f"/api/v1/scenarios/{pid}/finish").status_code == 200
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 409


async def _add_future_period_and_history(factory, w, pid: int) -> None:
    """A stub period after the current one (its Budget comes with it) and a
    settled purchase in a goal's category."""
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
    food = await _goal(factory, pid, "Food")
    async with factory() as db:
        db.add(Transaction(org_id=w["org"], account_id=w["main"], category_id=food.category_id,
                           description="Market", amount=Decimal(40), type=TransactionType.EXPENSE,
                           status=TransactionStatus.SETTLED, date=TODAY, settled_date=TODAY))
        await db.commit()


async def _budget_periods(factory, org_id: int) -> list[datetime.date]:
    async with factory() as db:
        return list((await db.scalars(select(Budget.period_start).where(Budget.org_id == org_id)
                                      .order_by(Budget.period_start))).all())


async def test_finish_stops_the_series_keeps_the_current_budget_and_history(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        alice.post(f"/api/v1/scenarios/{pid}/start")
        await _add_future_period_and_history(factory, w, pid)
        assert len(await _budget_periods(factory, w["org"])) == 2
        res = alice.post(f"/api/v1/scenarios/{pid}/finish")
        assert res.status_code == 200 and res.json()["status"] == "finished"
        once = await _rows(factory, w["org"])
        assert alice.post(f"/api/v1/scenarios/{pid}/finish").status_code == 200
    assert await _rows(factory, w["org"]) == once
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START]
    assert all(not r["is_active"] for r in once["recurring_transactions"])
    assert [t["description"] for t in once["transactions"]] == ["Interest", "Market"]
    # A finished plan is a read-only record.
    with _client(factory, "alice") as alice:
        res = alice.patch(f"/api/v1/scenarios/{pid}?confirm=true", json={"name": "x"})
        assert res.status_code == 409


async def test_delete_of_a_started_plan_keeps_its_rows_as_ordinary_rows(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        alice.post(f"/api/v1/scenarios/{pid}/start")
        await _add_future_period_and_history(factory, w, pid)
        before = await _rows(factory, w["org"])
        assert alice.delete(f"/api/v1/scenarios/{pid}").status_code == 204
    after = await _rows(factory, w["org"])
    assert after["scenarios"] == [] and after["plan_goals"] == []
    for table in ("categories", "tags", "transactions"):
        assert after[table] == before[table], table
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START]
    assert [r["id"] for r in after["recurring_transactions"]] == [
        r["id"] for r in before["recurring_transactions"]]
    assert all(not r["is_active"] for r in after["recurring_transactions"])
    async with factory() as db:
        assert (await db.get(Account, w["savings"])) is not None


async def test_delete_of_a_draft_deletes_only_the_plan_and_its_goals(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        before = await _rows(factory, w["org"])
        assert alice.delete(f"/api/v1/scenarios/{pid}").status_code == 204
    after = await _rows(factory, w["org"])
    assert after["scenarios"] == [] and after["plan_goals"] == []
    assert {k: v for k, v in after.items() if k not in ("scenarios", "plan_goals")} == {
        k: v for k, v in before.items() if k not in ("scenarios", "plan_goals")}


async def test_progress_is_keyed_on_category_and_account_and_survives_stopping_the_series(factory, w):
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        alice.post(f"/api/v1/scenarios/{pid}/start")
        fund, food = await _goal(factory, pid, "Fund"), await _goal(factory, pid, "Food")
        async with factory() as db:
            # The series' first contribution settled, and the pending interest landed.
            savings = await db.get(Account, w["savings"])
            savings.balance += Decimal(50) + Decimal(30)
            db.add(Transaction(org_id=w["org"], account_id=w["savings"], category_id=fund.category_id,
                               description="Fund", amount=Decimal(50), type=TransactionType.INCOME,
                               status=TransactionStatus.SETTLED, date=TODAY, settled_date=TODAY,
                               recurring_id=fund.funding_recurring_id))
            db.add(Transaction(org_id=w["org"], account_id=w["main"], category_id=food.category_id,
                               description="Market", amount=Decimal(40), type=TransactionType.EXPENSE,
                               status=TransactionStatus.SETTLED, date=TODAY, settled_date=TODAY,
                               recurring_id=food.funding_recurring_id))
            await db.commit()
        first = alice.get(f"/api/v1/scenarios/{pid}/progress").json()
        by_goal = {g["goal_id"]: g for g in first["goals"]}
        assert by_goal[fund.id]["saved"] == "50.00"
        assert by_goal[food.id]["spent"] == "40.00"
        async with factory() as db:  # the user stops both series themselves
            for g in (fund, food):
                await recurring_service.stop_recurring(db, w["org"], g.funding_recurring_id)
        again = alice.get(f"/api/v1/scenarios/{pid}/progress").json()
    assert again["goals"] == first["goals"]
    assert again["needs_attention"]  # a stopped series is a broken link


async def _start(factory, w) -> int:
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    return pid


def _silence(monkeypatch):
    from tests.services.test_scheduler_job_billing_close import _silence_side_effects
    _silence_side_effects(monkeypatch)


async def test_rollover_covers_scheduler_close_manual_close_and_ensure_future_periods(factory, w, monkeypatch):
    await _start(factory, w)
    nxt = PERIOD_START + relativedelta(months=1)
    async with factory() as db:  # scheduler
        _silence(monkeypatch)
        org = await db.get(Organization, w["org"])
        assert (await BillingCloseJob().run(db, org, nxt + datetime.timedelta(days=2))).outcome == "success"
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START, nxt]
    async with factory() as db:  # manual: the settings route's call, with a date
        await billing_service.close_period(db, w["org"], nxt + relativedelta(months=1) - datetime.timedelta(days=1),
                                           today=nxt + relativedelta(months=1))
    third = nxt + relativedelta(months=1)
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START, nxt, third]
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=2)
        await billing_service.ensure_future_periods(db, w["org"], count=2)
    assert await _budget_periods(factory, w["org"]) == [
        PERIOD_START, nxt, third, third + relativedelta(months=1), third + relativedelta(months=2)]


async def test_rollover_writes_no_budget_while_the_org_is_not_entitled_to_plans(factory, w, monkeypatch):
    """TBD-802 (a): a downgraded org cannot reach its plan (every route is
    gated), so the rollover must not keep writing its Budgets. The next
    ``ensure_future_periods`` after the entitlement returns fills them in."""
    import dataclasses

    from app.services import feature_service

    await _start(factory, w)
    entitled = feature_service.get_entitlements

    async def downgraded(db, org_id, **kwargs):
        ent = await entitled(db, org_id, **kwargs)
        return dataclasses.replace(ent, features={**ent.features, "plans": False})

    monkeypatch.setattr(feature_service, "get_entitlements", downgraded)
    nxt = PERIOD_START + relativedelta(months=1)
    async with factory() as db:
        await billing_service.close_period(db, w["org"], nxt - datetime.timedelta(days=1), today=nxt)
        await billing_service.ensure_future_periods(db, w["org"], count=1)
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START]

    monkeypatch.setattr(feature_service, "get_entitlements", entitled)
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START, nxt, nxt + relativedelta(months=1)]


async def test_a_plan_without_a_cap_gets_a_budget_for_its_spend_goals_only(factory, w, monkeypatch):
    """TBD-802 (b), architects' ruling: no ``monthly_budget`` but a spend goal
    is still a Budget, 0 in a period with nothing due (a skipped row would
    leave the plan owed forever, so every Budgets visit would lock); no cap
    and no spend goal is none."""
    with _client(factory, "alice") as alice:
        lump = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        bare = _draft(alice, w, name="Bare", monthly_budget=None, goals=[])
        assert alice.post(f"/api/v1/scenarios/{lump}/start").status_code == 200
        assert alice.post(f"/api/v1/scenarios/{bare}/start").status_code == 200
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=4)
        master = (await db.get(Scenario, lump)).category_id
        assert {b.category_id for b in (await db.scalars(select(Budget))).all()} == {master}
    assert await _budget_amounts(factory, w["org"]) == {
        d: Decimal("600.00") if d == FLIGHTS_PERIOD else Decimal("0.00") for d in _periods(5)}
    calls = []
    real = plan_lifecycle_service.lock_plans

    async def spy(db, org_id, **k):
        calls.append(org_id)
        return await real(db, org_id, **k)

    monkeypatch.setattr(plan_lifecycle_service, "lock_plans", spy)
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=4)
    assert calls == []


async def test_a_lump_budgets_where_its_series_pays_after_the_date_moves(factory, w):
    """TBD-802 review: the Recurring page can move a lump's payment; the
    Budget follows the series, not the goal's ``target_date``."""
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    moved = FLIGHTS_PERIOD + relativedelta(months=1)
    async with factory() as db:
        (await db.get(RecurringTransaction, flights.funding_recurring_id)).next_due_date = moved
        await db.commit()
        await billing_service.ensure_future_periods(db, w["org"], count=5)
    amounts = await _budget_amounts(factory, w["org"])
    assert {d for d, a in amounts.items() if a} == {moved} and amounts[moved] == Decimal("600.00")


async def test_a_lump_moved_on_the_recurring_page_moves_its_budget(factory, w):
    """TBD-906: the same move made on the Recurring page (the template PUT)
    moves the plan's Budget with it — before this the old period kept the
    Budget and the new one got none."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=5)
    moved = FLIGHTS_PERIOD + relativedelta(months=1)
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{flights.funding_recurring_id}",
                        json={"next_due_date": moved.isoformat()})
        assert res.status_code == 200, res.text
    amounts = await _budget_amounts(factory, w["org"])
    assert amounts[FLIGHTS_PERIOD] == Decimal("0.00")
    assert amounts[moved] == Decimal("600.00")


async def test_a_moved_lump_keeps_a_budget_the_user_raised(factory, w):
    """TBD-906: the move adds its delta to whatever the period holds, so a
    Budget the user edited by hand survives as an offset."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=5)
    moved = FLIGHTS_PERIOD + relativedelta(months=1)
    async with factory() as db:
        b = await db.scalar(select(Budget).where(
            Budget.org_id == w["org"], Budget.period_start == moved))
        b.amount += Decimal("50.00")
        await db.commit()
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{flights.funding_recurring_id}",
                        json={"next_due_date": moved.isoformat()})
        assert res.status_code == 200, res.text
    amounts = await _budget_amounts(factory, w["org"])
    assert amounts[FLIGHTS_PERIOD] == Decimal("0.00")
    assert amounts[moved] == Decimal("650.00")


async def test_a_price_change_on_the_series_moves_no_budget(factory, w):
    """TBD-906: the Budget keeps the goal's own amount — a price edited on the
    Recurring page shows against the plan as over- or under-budget, not a
    re-budget."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=5)
    before = await _budget_amounts(factory, w["org"])
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{flights.funding_recurring_id}",
                        json={"amount": "750.00"})
        assert res.status_code == 200, res.text
    assert await _budget_amounts(factory, w["org"]) == before


async def test_a_moved_lump_writes_a_budget_into_a_stub_that_had_none(factory, w):
    """TBD-906: the stub the move lands in gets the period's Budget row."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    moved = PERIOD_START + relativedelta(months=6)
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=3)
        db.add(BillingPeriod(org_id=w["org"], start_date=moved,
                             end_date=moved + relativedelta(months=1) - datetime.timedelta(days=1)))
        await db.commit()
    assert moved not in await _budget_amounts(factory, w["org"])
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{flights.funding_recurring_id}",
                        json={"next_due_date": moved.isoformat()})
        assert res.status_code == 200, res.text
    amounts = await _budget_amounts(factory, w["org"])
    assert amounts[moved] == Decimal("600.00")
    assert amounts[FLIGHTS_PERIOD] == Decimal("0.00")


async def test_a_purchase_paid_by_card_is_not_a_broken_link(factory, w):
    """TBD-906: a spend goal's series moved to a credit card account still
    funds it — attention stays empty and the rollover keeps budgeting the
    plan."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{flights.funding_recurring_id}",
                        json={"account_id": w["card"]})
        assert res.status_code == 200, res.text
    async with factory() as db:
        assert await plan_lifecycle_service.attention(db, await db.get(Scenario, pid)) == []
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=3)
    # The rollover kept covering the plan: the open period and every stub
    # carry its Budget.
    assert len(await _budget_amounts(factory, w["org"])) == 4


async def test_a_savings_goal_whose_series_moves_accounts_is_flagged(factory, w):
    """TBD-906: a transfer goal keeps the full link check — its series on
    another account is still a broken link."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[2]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    fund = await _goal(factory, pid, "Fund")
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{fund.funding_recurring_id}",
                        json={"account_id": w["pot"]})
        assert res.status_code == 200, res.text
    async with factory() as db:
        out = await plan_lifecycle_service.attention(db, await db.get(Scenario, pid))
    assert any("moved" in s for s in out)


async def test_a_spend_goal_whose_series_pays_in_another_currency_is_flagged(factory, w):
    """TBD-906: a spend goal's Budget follows its series into any account, but
    a series paying in another currency no longer funds it — flagged."""
    with _rclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[_goals(w)[0]])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    with _rclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/recurring/{flights.funding_recurring_id}",
                        json={"account_id": w["usd"]})
        assert res.status_code == 200, res.text
    async with factory() as db:
        out = await plan_lifecycle_service.attention(db, await db.get(Scenario, pid))
    assert ('Goal "Flights": its funding series pays from an account in another '
            'currency') in out


async def test_a_lump_moved_on_the_transactions_page_moves_its_budget(factory, w):
    """TBD-906: the same move made on the Transactions page — a PENDING
    occurrence edited with ``series_scope="future"`` — moves the plan's
    Budget with it."""
    open_end = PERIOD_START + relativedelta(months=1) - datetime.timedelta(days=1)
    goal = {**_goals(w)[0], "target_date": open_end.isoformat()}
    with _tclient(factory, "alice") as alice:
        pid = _draft(alice, w, monthly_budget=None, goals=[goal])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
    flights = await _goal(factory, pid, "Flights")
    async with factory() as db:
        tx = await recurring_service.materialise_next(
            db, w["org"], flights.funding_recurring_id,
            occurrence_date=open_end, skipped=False)
        await billing_service.ensure_future_periods(db, w["org"], count=3)
    # Two days into the next period: under a month, so the "this and future"
    # move is allowed and crosses the Budget boundary.
    moved = open_end + datetime.timedelta(days=2)
    with _tclient(factory, "alice") as alice:
        res = alice.put(f"/api/v1/transactions/{tx.id}",
                        json={"date": moved.isoformat(), "series_scope": "future"})
        assert res.status_code == 200, res.text
    amounts = await _budget_amounts(factory, w["org"])
    assert amounts[PERIOD_START] == Decimal("0.00")
    assert amounts[PERIOD_START + relativedelta(months=1)] == Decimal("600.00")


def test_a_monthly_goal_counts_the_payments_its_series_makes_in_the_window():
    """TBD-802 (b), both architects: count the series' payments, not "target
    on or after the period start". Started Jan 20 with a Mar 10 target: Jan 20
    paid, Feb 20 due, then nothing; March has no payment."""
    from types import SimpleNamespace

    d = datetime.date
    series = SimpleNamespace(next_due_date=d(2027, 2, 20), occurrence_count=2, occurrences_elapsed=1,
                             last_spent_date=d(2027, 1, 20))
    payments = plan_lifecycle_service._payments
    assert [payments(series, d(2027, m, 1), d(2027, m + 1, 1) - datetime.timedelta(days=1))
            for m in (1, 2, 3)] == [1, 1, 0]
    open_ended = SimpleNamespace(next_due_date=d(2027, 2, 20), occurrence_count=None,
                                 occurrences_elapsed=1, last_spent_date=d(2027, 1, 20))
    assert payments(open_ended, d(2027, 5, 1), d(2027, 5, 31)) == 1
    # A lump is a one-payment series: counted where its series pays, before and after.
    lump = SimpleNamespace(next_due_date=d(2027, 3, 12), occurrence_count=1, occurrences_elapsed=0,
                           last_spent_date=None)
    paid = SimpleNamespace(next_due_date=d(2027, 4, 12), occurrence_count=1, occurrences_elapsed=1,
                           last_spent_date=d(2027, 3, 12))
    for s in (lump, paid):
        assert [payments(s, d(2027, m, 1), d(2027, m + 1, 1) - datetime.timedelta(days=1))
                for m in (2, 3, 4)] == [0, 1, 0]


def test_the_roster_tail_budget_ends_where_its_billing_cycle_does():
    """TBD-802 review: an open period with nothing after it is bounded by its
    cycle, not by a month from its start (cycle day 31 from Feb 28 runs to Mar
    30, so a payment on Mar 28 or 29 still counts), and never unbounded."""
    from types import SimpleNamespace

    d = datetime.date
    tail = [SimpleNamespace(start_date=d(2027, 2, 28), end_date=None)]
    assert plan_lifecycle_service._window_end(tail, 0, 31) == d(2027, 3, 30)
    roster = [SimpleNamespace(start_date=d(2027, 2, 28), end_date=None),
              SimpleNamespace(start_date=d(2027, 3, 31), end_date=d(2027, 4, 29))]
    assert [plan_lifecycle_service._window_end(roster, i, 31) for i in (0, 1)] == [
        d(2027, 3, 30), d(2027, 4, 29)]
    # Off the grid (a close on Jan 9 with cycle day 15 opens Jan 10): the next
    # stub starts Feb 15, so this window runs to Feb 14, not Jan 14.
    off = [SimpleNamespace(start_date=d(2027, 1, 10), end_date=None)]
    assert plan_lifecycle_service._window_end(off, 0, 15) == d(2027, 2, 14)


async def test_a_broken_link_needs_attention_and_rollover_skips_the_plan(factory, w):
    pid = await _start(factory, w)
    food = await _goal(factory, pid, "Food")
    async with factory() as db:
        other = Category(org_id=w["org"], name="Elsewhere", type=CategoryType.BOTH)
        db.add(other)
        await db.flush()
        (await db.get(Category, food.category_id)).parent_id = other.id  # re-parented
        await db.commit()
    with _client(factory, "alice") as alice:
        attention = alice.get(f"/api/v1/scenarios/{pid}/progress").json()["needs_attention"]
    assert attention == ['Goal "Food": its category is no longer under the plan\'s category']
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START]


async def test_a_deleted_tag_or_account_needs_attention(factory, w):
    pid = await _start(factory, w)
    async with factory() as db:
        row = await db.get(Scenario, pid)
        await db.delete(await db.get(Tag, row.tag_id))
        row.funding_account_id = None  # the account's FK is ON DELETE SET NULL
        await db.commit()
    async with factory() as db:
        reasons = await plan_lifecycle_service.attention(db, await db.get(Scenario, pid))
    assert reasons[:2] == ["The plan's tag is gone", "The plan's funding account is gone"]


async def test_a_reset_removes_a_started_plan(factory, w):
    """TBD-902. The reset left the plan Active with every link gone, on top of
    the demo data loaded next."""
    pid = await _start(factory, w)
    async with factory() as db:
        counts = await org_data_service.reset_org_data(db, org_id=w["org"])
    assert counts["scenarios"] == 1 and counts["plan_goals"] == len(_goals(w))
    with _client(factory, "alice") as alice:
        assert alice.get("/api/v1/scenarios").json() == []
        assert alice.get(f"/api/v1/scenarios/{pid}").status_code == 404


async def test_a_plan_an_earlier_reset_left_behind_can_be_deleted(factory, w):
    """Those plans are still there: Active, every link NULL, their rows gone."""
    pid = await _start(factory, w)
    async with factory() as db:
        await db.execute(update(PlanGoal).values(category_id=None, account_id=None, funding_recurring_id=None))
        await db.execute(update(Scenario).values(category_id=None, tag_id=None, funding_account_id=None))
        await db.execute(delete(RecurringTransaction))
        await db.execute(delete(Budget))
        await db.execute(delete(BillingPeriod))
        await db.commit()
    with _client(factory, "alice") as alice:
        reasons = alice.get(f"/api/v1/scenarios/{pid}/progress").json()["needs_attention"]
        assert 'Goal "Food": its category is gone' in reasons
        assert alice.delete(f"/api/v1/scenarios/{pid}").status_code == 204
        assert alice.get("/api/v1/scenarios").json() == []


async def test_edit_after_start_needs_confirmation_and_runs_starts_steps(factory, w):
    pid = await _start(factory, w)
    past = PERIOD_START - relativedelta(months=1)
    async with factory() as db:  # a later stub with its Budget, and a past period's Budget (history)
        await billing_service.ensure_future_periods(db, w["org"], count=1)
        db.add(BillingPeriod(org_id=w["org"], start_date=past, end_date=PERIOD_START - datetime.timedelta(days=1)))
        db.add(Budget(org_id=w["org"], category_id=(await db.get(Scenario, pid)).category_id,
                      amount=Decimal("1.00"), period_start=past, period_end=PERIOD_START - datetime.timedelta(days=1)))
        await db.commit()
    with _client(factory, "alice") as alice:
        res = alice.patch(f"/api/v1/scenarios/{pid}", json={"monthly_budget": "400.00"})
        assert res.status_code == 409 and "confirm" in res.json()["detail"]
        assert alice.patch(f"/api/v1/scenarios/{pid}?confirm=true",
                           json={"monthly_budget": "400.00"}).status_code == 200
        assert alice.patch(f"/api/v1/scenarios/{pid}?confirm=true",
                           json={"funding_account_id": w["pot"]}).status_code == 409
        # Hiding a running plan waits for Archive (TBD-606): the rollover keys on status.
        assert alice.patch(f"/api/v1/scenarios/{pid}?confirm=true",
                           json={"is_active": False}).status_code == 409
        before = await _rows(factory, w["org"])
        new = {"name": "Hotel", "tier": "want", "kind": "monthly_spend", "monthly_amount": "70.00"}
        assert alice.post(f"/api/v1/scenarios/{pid}/goals", json=new).status_code == 409
        res = alice.post(f"/api/v1/scenarios/{pid}/goals?confirm=true", json=new)
        assert res.status_code == 201, res.text
        hotel = res.json()
        later = await _goal(factory, pid, "Later")
        assert alice.patch(f"/api/v1/scenarios/{pid}/goals/{later.id}?confirm=true",
                           json={"monthly_amount": "1.00"}).status_code == 409
        assert alice.patch(f"/api/v1/scenarios/{pid}/goals/{later.id}?confirm=true",
                           json={"enabled": True}).status_code == 200
        assert alice.delete(f"/api/v1/scenarios/{pid}/goals/{later.id}").status_code == 409
    # TBD-802: the new cap, Food, and the two goals started here (Hotel 70, Later 10),
    # in the open period and the stub after it; the past Budget is history.
    assert await _budget_amounts(factory, w["org"]) == {
        past: Decimal("1.00"), PERIOD_START: Decimal("580.00"), _periods(2)[1]: Decimal("580.00")}
    after = await _rows(factory, w["org"])
    # Only the two goals' rows are new: a child category and a series each.
    assert len(after["categories"]) == len(before["categories"]) + 2
    assert len(after["recurring_transactions"]) == len(before["recurring_transactions"]) + 2
    for gid in (hotel["id"], later.id):
        g = next(x for x in after["plan_goals"] if x["id"] == gid)
        assert g["category_id"] and g["funding_recurring_id"]
    assert [r for r in after["recurring_transactions"] if r["id"] in {
        x["id"] for x in before["recurring_transactions"]}] == before["recurring_transactions"]


async def test_a_failing_rollover_never_fails_the_close(factory, w, monkeypatch):
    """GUARD. The rollover runs after the close has committed: an error in it
    is logged and rolled back, the close and the stubs stand, and the next
    ``ensure_future_periods`` fills the Budget in."""
    await _start(factory, w)
    real = plan_lifecycle_service.attention

    async def broken(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(plan_lifecycle_service, "attention", broken)
    nxt = PERIOD_START + relativedelta(months=1)
    async with factory() as db:
        opened = await billing_service.close_period(db, w["org"], nxt - datetime.timedelta(days=1), today=nxt)
        assert opened.start_date == nxt
        stubs = await billing_service.ensure_future_periods(db, w["org"], count=1)
        assert [s.start_date for s in stubs] == [nxt + relativedelta(months=1)]
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START]
    monkeypatch.setattr(plan_lifecycle_service, "attention", real)
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START, nxt, nxt + relativedelta(months=1)]


async def test_start_refuses_a_linked_category_that_already_has_budgets(factory, w):
    """FENCE (review of #1120, finding 2). Budgets key on (org, category,
    period), so a plan on a category the user already budgets would adopt
    those Budgets: overwrite them on a budget edit, delete the later ones on
    Finish. Start refuses it; the user's Budgets are untouched."""
    nxt = PERIOD_START + relativedelta(months=1)
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
        travel = Category(org_id=w["org"], name="Travel", type=CategoryType.BOTH)
        db.add(travel)
        await db.flush()
        for start in (PERIOD_START, nxt):
            db.add(Budget(org_id=w["org"], category_id=travel.id, amount=Decimal(900), period_start=start))
        await db.commit()
        travel_id = travel.id
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, category_id=travel_id, monthly_budget="50.00")
        before = await _rows(factory, w["org"])
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert _refused(res, "plan_category_taken", "link a fresh category"), res.text
    assert await _rows(factory, w["org"]) == before
    async with factory() as db:
        assert [(b.period_start, b.amount) for b in (await db.scalars(
            select(Budget).where(Budget.category_id == travel_id).order_by(Budget.period_start))).all()] == [
            (PERIOD_START, Decimal("900.00")), (nxt, Decimal("900.00"))]


async def test_start_refuses_another_started_plans_category(factory, w):
    first = await _start(factory, w)
    async with factory() as db:
        taken = (await db.get(Scenario, first)).category_id
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, name="Second", category_id=taken, goals=[], monthly_budget=None)
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert _refused(res, "plan_category_taken", f"plan {first}"), res.text


async def test_a_database_error_in_the_rollover_leaves_the_close_standing(factory, w, monkeypatch, caplog):
    """FENCE (review of #1120, finding 3). A deadlock rolls the whole
    transaction back, savepoint and all; the rollover's commit failing must
    not fail a close that has committed, and the session stays usable."""
    from sqlalchemy.exc import OperationalError

    await _start(factory, w)
    real = plan_lifecycle_service._ensure_budgets

    async def then_fail_the_commit(db, *a, **k):
        await real(db, *a, **k)

        async def deadlock():
            del db.commit  # once
            raise OperationalError("COMMIT", {}, Exception("1213 Deadlock found"))
        db.commit = deadlock

    monkeypatch.setattr(plan_lifecycle_service, "_ensure_budgets", then_fail_the_commit)
    nxt = PERIOD_START + relativedelta(months=1)
    async with factory() as db:
        opened = await billing_service.close_period(db, w["org"], nxt - datetime.timedelta(days=1), today=nxt)
        assert opened.start_date == nxt
        assert (await billing_service.find_open_period(db, w["org"])).id == opened.id  # still usable
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START]
    failed = [r for r in caplog.records if r.getMessage() == "plans.rollover.failed"]
    assert [(r.levelname, bool(r.exc_info)) for r in failed] == [("ERROR", True)]


async def test_ensure_future_periods_commits_and_locks_only_when_something_changed(factory, w, monkeypatch):
    """GUARD (review of #1120, finding 4). A Budgets page visit that adds no
    stub and owes no plan Budget neither commits nor locks the plans."""
    await _start(factory, w)
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
    calls = []
    real_lock = plan_lifecycle_service.lock_plans

    async def spy_lock(db, org_id, **k):
        calls.append("lock")
        return await real_lock(db, org_id, **k)

    monkeypatch.setattr(plan_lifecycle_service, "lock_plans", spy_lock)
    async with factory() as db:
        real_commit = db.commit

        async def spy_commit():
            calls.append("commit")
            await real_commit()

        db.commit = spy_commit
        assert await billing_service.ensure_future_periods(db, w["org"], count=1) == []
    assert calls == []


async def test_a_goal_delete_locks_the_plan_first(factory, w, monkeypatch):
    """GUARD (review of #1120, finding 6): as POST and PATCH, so it cannot
    race a Start; the draft check runs on the locked row."""
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        later = await _goal(factory, pid, "Later")
        seen = []
        real = plan_lifecycle_service.lock

        async def spy(db, plan):
            row = await real(db, plan)
            seen.append(row.status)
            return row

        monkeypatch.setattr(plan_lifecycle_service, "lock", spy)
        assert alice.delete(f"/api/v1/scenarios/{pid}/goals/{later.id}").status_code == 204
    assert seen == [ScenarioStatus.DRAFT]


async def test_a_tag_insert_lost_to_a_concurrent_start_is_a_coded_409(factory, w, monkeypatch):
    """GUARD (review of #1120, finding 7). The plan locks serialise Starts, so
    the loser normally sees the winner's tag; should its insert still collide
    (the unique key on the normalised name), it is the taken-tag 409, not a 500."""
    from app.services import tag_service

    async with factory() as db:
        db.add(Tag(org_id=w["org"], name="lisbon trip", name_normalized="lisbon trip"))
        await db.commit()

    async def unseen(*a, **k):
        return None

    monkeypatch.setattr(plan_lifecycle_service, "_find_tag", unseen)
    monkeypatch.setattr(tag_service, "_get_tag_by_normalized", unseen)
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[])
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert _refused(res, "plan_tag_taken", "lisbon trip"), res.text


def test_the_instalment_count_steps_as_generation_does():
    """GUARD (review of #1120, finding 8). Generation steps a month-end series
    Jan 31 -> Feb 28 -> Mar 28, so a Mar 30 target gets three contributions;
    closed-form months from Jan 31 (Mar 31) would count two."""
    plan = Scenario(funding_account_id=1)
    goal = PlanGoal(kind="savings_target", monthly_amount=Decimal(10), account_id=2,
                    target_date=datetime.date(2027, 3, 30))
    spec = plan_lifecycle_service._series_spec(plan, goal, datetime.date(2027, 1, 31))
    assert spec["occurrence_count"] == 3


async def test_a_failed_rollover_does_not_break_the_scheduler_close(factory, w, monkeypatch):
    """FENCE (second review of #1120, finding B). The rollover's rollback
    used to expire every object of the session, so the job's next
    ``is_due(org)`` hit a lazy load (MissingGreenlet): the run raised, losing
    its audit row and notification, after one step of a catch-up. With the
    commit failing once, the job closes both periods, audits and notifies."""
    from sqlalchemy.exc import OperationalError

    from app.services.scheduler.jobs import billing_close

    await _start(factory, w)
    nxt = PERIOD_START + relativedelta(months=1)
    async with factory() as db:
        # A stub makes the job close one period per step; its Budget removed,
        # the first step's rollover owes one, and that is the commit that fails.
        await billing_service.ensure_future_periods(db, w["org"], count=1)
        await db.execute(delete(Budget).where(Budget.period_start == nxt))
        await db.commit()
    real = plan_lifecycle_service._ensure_budgets
    failed = []

    async def then_fail_the_commit(db, *a, **k):
        added = await real(db, *a, **k)
        if not failed:
            async def deadlock():
                del db.commit  # once
                failed.append(True)
                raise OperationalError("COMMIT", {}, Exception("1213 Deadlock found"))
            db.commit = deadlock
        return added

    monkeypatch.setattr(plan_lifecycle_service, "_ensure_budgets", then_fail_the_commit)
    sent = []

    async def audit(**k):
        sent.append("audit")
        return 1

    async def notify(*a, **k):
        sent.append("notify")
        return 1

    monkeypatch.setattr(billing_close, "record_run", audit)
    monkeypatch.setattr(billing_close, "dispatch_notification_to_org_members", notify)
    third = PERIOD_START + relativedelta(months=2)
    async with factory() as db:
        org = await db.get(Organization, w["org"])
        result = await BillingCloseJob().run(db, org, third + datetime.timedelta(days=2))
    assert (result.outcome, result.counts["steps"], failed, sent) == ("success", 2, [True], ["audit", "notify"])
    async with factory() as db:
        assert (await billing_service.find_open_period(db, w["org"])).start_date == third
    # The failed step's Budget is lost; the second close's rollover gave the next one.
    assert await _budget_periods(factory, w["org"]) == [PERIOD_START, third]


async def test_a_plan_that_needs_attention_is_not_owed_a_budget(factory, w, monkeypatch):
    """GUARD (second review of #1120, nit). The rollover skips such a plan, so
    it must not make a Budgets page visit take every plan lock for nothing."""
    pid = await _start(factory, w)
    food = await _goal(factory, pid, "Food")
    async with factory() as db:
        (await db.get(Category, food.category_id)).parent_id = w["other_cat"]
        await db.commit()
    calls = []
    real = plan_lifecycle_service.lock_plans

    async def spy(db, org_id, **k):
        calls.append(org_id)
        return await real(db, org_id, **k)

    monkeypatch.setattr(plan_lifecycle_service, "lock_plans", spy)
    async with factory() as db:
        assert len(await billing_service.ensure_future_periods(db, w["org"], count=1)) == 1
    assert calls == [] and await _budget_periods(factory, w["org"]) == [PERIOD_START]


async def test_start_refuses_a_series_the_user_linked_to_a_goal(factory, w):
    """Ruling on #1120: Start makes each goal its own series. Adopting the
    user's series would flag the plan at once (its category is not the goal's),
    and Finish or Delete would stop it."""
    async with factory() as db:
        mine = await recurring_service.create_recurring_no_commit(db, w["org"], RecurringCreate(
            type="transfer", account_id=w["main"], to_account_id=w["savings"], amount=Decimal("500.00"),
            category_id=w["other_cat"], frequency="monthly", next_due_date=TODAY,
            description="My savings"))
        await db.commit()
        sid = mine.id
    fund = {**_goals(w)[2], "funding_recurring_id": sid}
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[fund])
        before = await _rows(factory, w["org"])
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
        assert _refused(res, "plan_series_linked", "unlink"), res.text
    assert await _rows(factory, w["org"]) == before


async def test_delete_of_a_finished_plan_leaves_what_the_user_did_after_finish(factory, w):
    """Ruling on #1120: Finish already wound the plan down. A series the user
    resumed, and a Budget they set later, are theirs."""
    pid = await _start(factory, w)
    with _client(factory, "alice") as alice:
        assert alice.post(f"/api/v1/scenarios/{pid}/finish").status_code == 200
    food = await _goal(factory, pid, "Food")
    async with factory() as db:
        await billing_service.ensure_future_periods(db, w["org"], count=1)
        series = await db.get(RecurringTransaction, food.funding_recurring_id)
        series.is_active = True
        plan = await db.get(Scenario, pid)
        later = max(p.start_date for p in (await db.scalars(select(BillingPeriod))).all())
        db.add(Budget(org_id=w["org"], category_id=plan.category_id, amount=Decimal(250), period_start=later))
        await db.commit()
    with _client(factory, "alice") as alice:
        assert alice.delete(f"/api/v1/scenarios/{pid}").status_code == 204
    async with factory() as db:
        assert (await db.get(RecurringTransaction, food.funding_recurring_id)).is_active
    assert later in await _budget_periods(factory, w["org"])


async def _bill(factory, w) -> int:
    """A monthly bill the household had before any plan."""
    async with factory() as db:
        row = await recurring_service.create_recurring_no_commit(db, w["org"], RecurringCreate(
            type="expense", account_id=w["main"], amount=Decimal("25.00"), category_id=w["other_cat"],
            frequency="monthly", next_due_date=TODAY, description="Internet"))
        await db.commit()
        return row.id


def _linked(bill: int, **fields) -> dict:
    return {"name": "Linked", "tier": "want", "kind": "monthly_spend", "monthly_amount": "25.00",
            "funding_recurring_id": bill, **fields}


@pytest.mark.parametrize("ends", ["finish", "delete"])
async def test_the_end_of_a_plan_keeps_the_bill_a_switched_off_goal_is_linked_to(factory, w, ends):
    """TBD-921. Start refuses such a link on a goal that is on and skips one
    that is off, so the bill was never the plan's to stop."""
    bill = await _bill(factory, w)
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[_linked(bill, enabled=False), FLIGHTS])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        own = (await _goal(factory, pid, "Flights")).funding_recurring_id
        async with factory() as db:
            await recurring_service.generate_due_transactions(db, w["org"], today=TODAY)
        before = await _rows(factory, w["org"])
        assert bill in [t["recurring_id"] for t in before["transactions"]]
        if ends == "finish":
            assert alice.post(f"/api/v1/scenarios/{pid}/finish").status_code == 200
        else:
            assert alice.delete(f"/api/v1/scenarios/{pid}").status_code == 204
    after = await _rows(factory, w["org"])
    assert {r["id"]: r["is_active"] for r in after["recurring_transactions"]} == {bill: True, own: False}
    # Its pending payment stays too, still in the series.
    assert after["transactions"] == before["transactions"]


# ── TBD-803 item 1: lock() refuses a write already sent in this transaction ──


async def _a_plan(factory) -> int:
    async with factory() as db:
        org = Organization(name="locks", billing_cycle_day=1, primary_currency="EUR")
        db.add(org)
        await db.flush()
        user = User(org_id=org.id, username="lk", email="lk@x.test", password_hash="x",
                    role=Role.MEMBER, is_active=True, email_verified=True)
        db.add(user)
        await db.flush()
        plan = Scenario(org_id=org.id, user_id=user.id, name="P", scenario_type="custom",
                        params_json={"scenario_type": "custom", "label": "x", "events": []}, currency="EUR")
        db.add(plan)
        await db.commit()
        return plan.id


async def test_lock_refuses_a_flushed_orm_write(factory):
    """F1a. Wrong implementation: a guard on new/dirty/deleted only (a flush empties them)."""
    pid = await _a_plan(factory)
    async with factory() as db:
        plan = await db.get(Scenario, pid)
        plan.name = "changed"
        await db.flush()
        with pytest.raises(RuntimeError):
            await plan_lifecycle_service.lock(db, plan)
        assert (await db.get(Scenario, pid)).name == "changed"  # still in the transaction


async def test_lock_refuses_an_orm_update_statement(factory):
    """F1b. Wrong implementation: only an after_flush listener (Core-style ORM DML never flushes)."""
    pid = await _a_plan(factory)
    async with factory() as db:
        plan = await db.get(Scenario, pid)
        await db.execute(update(Scenario).where(Scenario.id == pid).values(name="changed"))
        with pytest.raises(RuntimeError):
            await plan_lifecycle_service.lock(db, plan)


async def test_lock_refuses_an_orm_update_that_opened_the_transaction(factory):
    """F1b'. Wrong implementation: tagging before the statement runs (it
    fires before autobegin, so the tag is None and misses the transaction)."""
    pid = await _a_plan(factory)
    async with factory() as db:
        plan = await db.get(Scenario, pid)
        await db.commit()
        await db.execute(update(Scenario).where(Scenario.id == pid).values(name="changed"))
        with pytest.raises(RuntimeError):
            await plan_lifecycle_service.lock(db, plan)


async def test_lock_is_fine_after_the_write_committed(factory):
    """F1c. Wrong implementation: an unkeyed or sticky flag."""
    pid = await _a_plan(factory)
    async with factory() as db:
        plan = await db.get(Scenario, pid)
        plan.name = "changed"
        await db.flush()
        await db.commit()
        await plan_lifecycle_service.lock(db, plan)  # no read after the commit
    async with factory() as db:
        plan = await db.get(Scenario, pid)
        plan.name = "again"
        await db.flush()
        await db.commit()
        await db.scalar(select(Scenario.id))  # a new transaction, read only
        await plan_lifecycle_service.lock(db, plan)


async def test_a_second_lock_keeps_its_locks_over_a_write_after_the_first(factory):
    """F1d. Wrong implementation: the check outside lock()'s first-call branch."""
    pid = await _a_plan(factory)
    async with factory() as db:
        plan = await plan_lifecycle_service.lock(db, await db.get(Scenario, pid))
        plan.name = "changed"
        await db.flush()
        await plan_lifecycle_service.lock(db, plan)


async def test_lock_on_a_fresh_session_is_fine(factory):
    """F1e. Wrong implementation: a guard without ``held_in is not None`` (None is None)."""
    pid = await _a_plan(factory)
    async with factory() as other:
        org_id = await other.scalar(select(Scenario.org_id).where(Scenario.id == pid))
    async with factory() as db:  # no transaction begun yet
        await plan_lifecycle_service.lock(db, SimpleNamespace(org_id=org_id, id=pid))


# ── TBD-803 item 4: a past-dated lump is refused in plan words ──

PAST = PERIOD_START - datetime.timedelta(days=1)


def _lump(target: datetime.date, **extra) -> dict:
    return {"name": "Flights", "tier": "essential", "kind": "lump", "target_amount": "600.00",
            "target_date": target.isoformat(), **extra}


async def _counts(factory, org_id: int) -> list[int]:
    async with factory() as db:
        return [await db.scalar(select(func.count()).select_from(m).where(m.org_id == org_id))
                for m in (Category, RecurringTransaction, Budget)]


async def test_start_refuses_a_lump_dated_before_the_cycle_started(factory, w):
    """F4a."""
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[_lump(PAST)])
        before = await _counts(factory, w["org"])
        res = alice.post(f"/api/v1/scenarios/{pid}/start")
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    assert "Flights" in detail and PERIOD_START.isoformat() in detail and "next_due_date" not in detail
    async with factory() as db:
        assert (await db.get(Scenario, pid)).status == ScenarioStatus.DRAFT
    assert await _counts(factory, w["org"]) == before


async def test_start_accepts_a_lump_dated_on_the_cycle_start(factory, w):
    """F4b. Wrong implementation: ``<=``, or a check against today."""
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[_lump(PERIOD_START)])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200


async def test_enabling_a_past_dated_lump_on_an_active_plan_is_refused(factory, w):
    """F4c. Wrong implementation: the check in start() only."""
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, goals=[_lump(PAST, enabled=False)])
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        gid = (await _goal(factory, pid, "Flights")).id
        res = alice.patch(f"/api/v1/scenarios/{pid}/goals/{gid}?confirm=true", json={"enabled": True})
    assert res.status_code == 422, res.text
    assert "Flights" in res.json()["detail"] and "next_due_date" not in res.json()["detail"]


# ── the projection of a started plan (TBD-886) ───────────────────────────

FLIGHTS = {"name": "Flights", "tier": "essential", "kind": "lump", "target_amount": "600.00",
           "target_date": (TODAY + datetime.timedelta(days=90)).isoformat()}


def _curves(c, pid: int, **params) -> dict:
    """The last point of each curve, and month 0."""
    res = c.get("/api/v1/scenarios/projection", params={"plan_id": pid, **params})
    assert res.status_code == 200, res.text
    out = res.json()
    return {"pool": Decimal(out["with_plans"][-1][1]), "months": out["months"],
            "goals": {k: Decimal(v[-1][1]) for k, v in out["goal_accounts"].items()}}


async def _settle(factory, w: dict, amount, *, account="main", on=TODAY, series=None, **fields) -> None:
    """A payment that has happened: the row and the balance it moved. With
    ``series``, that series' next occurrence, whose frontier moves on."""
    async with factory() as db:
        if series is not None:
            row = await db.get(RecurringTransaction, series)
            fields = {"category_id": row.category_id, "recurring_id": row.id}
            row.next_due_date += relativedelta(months=1)
            if row.occurrence_count is not None:
                row.occurrences_elapsed += 1
        db.add(Transaction(
            org_id=w["org"], account_id=w[account], description="paid", amount=Decimal(amount),
            type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED, date=on, settled_date=on, **fields))
        (await db.get(Account, w[account])).balance -= Decimal(amount)
        await db.commit()


@pytest.mark.parametrize("saved_in", [None, "savings"])
async def test_starting_a_plan_does_not_move_its_projection(factory, w, saved_in):
    """Wrong implementation: the purchase as an overlay on top of the expense
    series Start booked for it, so its price leaves twice."""
    goal = {**FLIGHTS, "account_id": saved_in and w[saved_in]}
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[goal], monthly_budget=None)
        draft = _curves(c, pid)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        started = _curves(c, pid)
        assert (started["pool"], started["goals"]) == (draft["pool"], draft["goals"])
        # 1000 plus 30 pending interest and the 200 of savings, less the 600 once.
        assert started["pool"] + sum(started["goals"].values()) == Decimal("630")


@pytest.mark.parametrize("price", ["600.00", "550.00"])
@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_purchase_already_paid_is_not_charged_again(factory, w, price, by_hand):
    """Paid through its series, at any price, or by hand with the series
    removed: then only what is missing from the target is still to pay."""
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[FLIGHTS], monthly_budget=None)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        goal = await _goal(factory, pid, "Flights")
        if by_hand:
            async with factory() as db:
                (await db.get(PlanGoal, goal.id)).funding_recurring_id = None
                await db.flush()
                await db.delete(await db.get(RecurringTransaction, goal.funding_recurring_id))
                await db.commit()
            await _settle(factory, w, price, category_id=goal.category_id)
        else:
            await _settle(factory, w, price, series=goal.funding_recurring_id)
        assert _curves(c, pid)["pool"] == Decimal("1230") - (Decimal(600) if by_hand else Decimal(price))


async def test_a_purchase_whose_series_was_stopped_still_counts(factory, w):
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[FLIGHTS], monthly_budget=None)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            await db.execute(update(RecurringTransaction).values(is_active=False))
            await db.commit()
        assert _curves(c, pid)["pool"] == Decimal("630")


async def test_paying_this_months_goal_does_not_charge_the_month_again(factory, w):
    with _client(factory, "alice") as c:
        pid = _draft(c, w, monthly_budget=None, goals=[
            {"name": "Food", "tier": "want", "kind": "monthly_spend", "monthly_amount": "100.00"}])
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        before = _curves(c, pid)
        await _settle(factory, w, "100.00", series=(await _goal(factory, pid, "Food")).funding_recurring_id)
        after = _curves(c, pid)
        assert after["pool"] == before["pool"]
        # Nothing is left to set aside this month; the next ones are as before.
        assert [Decimal(x["months"][0]["allocated"]) for x in (before, after)] == [100, 0]
        assert after["months"][1:] == before["months"][1:]


async def test_spending_this_months_budget_does_not_charge_the_month_again(factory, w):
    """By hand, on the plan's category or a subcategory of the user's. A goal's
    own spending is not the budget's, and more than the budget is not income."""
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[FLIGHTS])
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            master = (await db.get(Scenario, pid)).category_id
            sub = Category(org_id=w["org"], name="Taxi", parent_id=master, type=CategoryType.EXPENSE)
            db.add(sub)
            await db.commit()
        before = _curves(c, pid)["pool"]
        await _settle(factory, w, "50.00", category_id=master)
        await _settle(factory, w, "70.00", category_id=sub.id)
        after = _curves(c, pid)
        assert after["pool"] == before
        assert Decimal(after["months"][0]["allocated"]) == 180
        await _settle(factory, w, "200.00", category_id=master)
        assert _curves(c, pid)["pool"] == before - 20
        await _settle(factory, w, "40.00", category_id=(await _goal(factory, pid, "Flights")).category_id)
        assert Decimal(_curves(c, pid)["months"][0]["allocated"]) == 0
        assert _curves(c, pid)["pool"] == before - 60


async def test_a_saving_made_this_month_is_not_made_again(factory, w):
    """Through the goal's transfer series: only the source leg counts, once."""
    with _client(factory, "alice") as c:
        pid = _draft(c, w, monthly_budget=None, goals=[_goals(w)[2]])
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        before = _curves(c, pid)
        async with factory() as db:
            await recurring_service.generate_due_transactions(db, w["org"], today=TODAY)
            for row in (await db.scalars(select(Transaction).where(Transaction.recurring_id.is_not(None)))).all():
                row.status, row.settled_date = TransactionStatus.SETTLED, TODAY
                (await db.get(Account, row.account_id)).balance += (
                    row.amount if row.type == TransactionType.INCOME else -row.amount)
            await db.commit()
        after = _curves(c, pid)
        assert (after["pool"], after["goals"]) == (before["pool"], before["goals"])


@pytest.mark.parametrize("case", ["stored_off_draft", "stored_off_started", "toggled_off_draft"])
async def test_the_projection_keeps_the_bill_a_switched_off_goal_is_linked_to(factory, w, case):
    """TBD-921. The link changes nothing while its goal is off: the bill still
    leaves the pool, in the lifetime view too, and what was paid of it this
    month still counts for the goal that plans its category."""
    bill = await _bill(factory, w)
    stored_on = case == "toggled_off_draft"
    with _client(factory, "alice") as c:
        pid = _draft(c, w, monthly_budget=None, goals=[
            {"name": "Food", "tier": "want", "kind": "monthly_spend", "monthly_amount": "100.00"},
            _linked(bill, enabled=stored_on)])
        if case == "stored_off_started":
            assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        linked = await _goal(factory, pid, "Linked")
        async with factory() as db:
            food = await db.get(PlanGoal, (await _goal(factory, pid, "Food")).id)
            food.category_id = food.category_id or w["other_cat"]
            (await db.get(RecurringTransaction, bill)).category_id = food.category_id
            await db.commit()
        await _settle(factory, w, "25.00", series=bill)

        def view() -> dict:
            res = c.get("/api/v1/scenarios/projection", params={
                "plan_id": pid, "lifetime": True, **({"off": linked.id} if stored_on else {})})
            assert res.status_code == 200, res.text
            return res.json()

        with_link = view()
        async with factory() as db:
            (await db.get(PlanGoal, linked.id)).funding_recurring_id = None
            await db.commit()
        without_link = view()
    assert Decimal(with_link["months"][0]["allocated"]) == 75
    assert with_link["with_plans"] == without_link["with_plans"]
    assert with_link["months"] == without_link["months"]
    assert with_link["lifetime"] == without_link["lifetime"]


@pytest.mark.parametrize("months", [23, 24, 30])
@pytest.mark.parametrize("saved_in", [None, "savings"])
@pytest.mark.parametrize("stopped", [False, True])
async def test_the_lifetime_view_charges_a_purchase_once(factory, w, months, saved_in, stopped):
    """Also past the 24 months walked day by day, where the series is not laid yet."""
    goal = {**FLIGHTS, "account_id": saved_in and w[saved_in],
            "target_date": (TODAY.replace(day=1) + relativedelta(months=months)).isoformat()}

    def ends(c):
        out = c.get("/api/v1/scenarios/projection", params={"plan_id": pid, "lifetime": True}).json()["lifetime"]
        return Decimal(out["nominal"][-1]), {k: Decimal(v[-1]) for k, v in out["goal_accounts"].items()}

    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[goal], monthly_budget=None)
        draft = ends(c)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        if stopped:
            async with factory() as db:
                await db.execute(update(RecurringTransaction).values(is_active=False))
                await db.commit()
        assert ends(c) == draft
        assert draft[0] + sum(draft[1].values()) == Decimal("630")


async def test_a_purchase_entered_early_is_not_a_monthly_habit_in_the_lifetime_view(factory, w):
    """Its pending row sits in the months the lifetime view averages."""
    goal = {**FLIGHTS, "target_date": (TODAY.replace(day=1) + relativedelta(months=15)).isoformat()}
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[goal], monthly_budget=None)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            await recurring_service.materialise_next(
                db, w["org"], (await _goal(factory, pid, "Flights")).funding_recurring_id,
                occurrence_date=datetime.date.fromisoformat(goal["target_date"]), skipped=False)
        nominal = c.get("/api/v1/scenarios/projection", params={"plan_id": pid, "lifetime": True}).json()[
            "lifetime"]["nominal"]
        assert [Decimal(nominal[m]) for m in (14, 15, 23, 24, 25, -1)] == [1230, 630, 630, 630, 630, 630]


async def test_a_category_two_drafts_share_counts_for_the_first_plan(factory, w):
    """Whatever order the plans are asked in."""
    async with factory() as db:
        trip = Category(org_id=w["org"], name="Trip", type=CategoryType.BOTH)
        db.add(trip)
        await db.commit()
    await _settle(factory, w, "100.00", category_id=trip.id)
    with _client(factory, "alice") as c:
        a, b = [_draft(c, w, name=n, goals=[], monthly_budget=m, category_id=trip.id)
                for n, m in (("a", "50.00"), ("b", "300.00"))]
        one, two = _curves(c, [a, b]), _curves(c, [b, a])
    assert one == two
    assert Decimal(one["months"][0]["allocated"]) == 300


async def test_spending_in_a_savings_goals_category_is_not_saving(factory, w):
    with _client(factory, "alice") as c:
        pid = _draft(c, w, monthly_budget=None, goals=[_goals(w)[2]])
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            await db.execute(update(RecurringTransaction).values(is_active=False))
            await db.commit()
        before = _curves(c, pid)
        await _settle(factory, w, "50.00", category_id=(await _goal(factory, pid, "Fund")).category_id)
        after = _curves(c, pid)
        assert after["goals"] == before["goals"]
        assert after["months"][0]["allocated"] == before["months"][0]["allocated"]


async def _bookings(factory, w: dict) -> tuple[int, int]:
    """A plan's category, and the subcategory two of its goals share."""
    async with factory() as db:
        trip = Category(org_id=w["org"], name="Trip", type=CategoryType.BOTH)
        db.add(trip)
        await db.flush()
        bookings = Category(org_id=w["org"], name="Bookings", type=CategoryType.BOTH, parent_id=trip.id)
        db.add(bookings)
        await db.commit()
        return trip.id, bookings.id


@pytest.mark.parametrize("paid_first", [True, False])
@pytest.mark.parametrize("by_hand", ["0", "125.00", "700.00"])
async def test_two_purchases_in_one_category_do_not_pay_for_each_other(factory, w, paid_first, by_hand):
    """Flights was paid by its own series, Hotel's was stopped: only spending
    that is no series' payment counts for Hotel."""
    trip, bookings = await _bookings(factory, w)
    flights = {**FLIGHTS, "target_date": TODAY.isoformat(), "category_id": bookings}
    hotel = {**FLIGHTS, "name": "Hotel", "category_id": bookings}
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[flights, hotel] if paid_first else [hotel, flights], monthly_budget=None, category_id=trip)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        paid, stopped = [(await _goal(factory, pid, n)).funding_recurring_id for n in ("Flights", "Hotel")]
        async with factory() as db:
            (await db.get(RecurringTransaction, stopped)).is_active = False
            await db.commit()
        await _settle(factory, w, "600.00", series=paid)
        if by_hand != "0":
            await _settle(factory, w, by_hand, category_id=bookings)
        # 1230 less both prices, or less what was really spent when that is more.
        assert _curves(c, pid)["pool"] == 630 - max(Decimal("600"), Decimal(by_hand))


async def test_two_stopped_purchases_in_one_category_share_what_was_spent(factory, w):
    trip, bookings = await _bookings(factory, w)
    goals = [{**FLIGHTS, "name": n, "category_id": bookings} for n in ("Flights", "Hotel")]
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=goals, monthly_budget=None, category_id=trip)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            await db.execute(update(RecurringTransaction).values(is_active=False))
            await db.commit()
        await _settle(factory, w, "700.00", category_id=bookings)
        assert _curves(c, pid)["pool"] == 30


@pytest.mark.parametrize("lump_first", [True, False])
@pytest.mark.parametrize("stop", [True, False])
@pytest.mark.parametrize("spent, allocated", [("75.00", 25), ("130.00", 0), ("700.00", 0)])
async def test_spending_two_kinds_of_goal_share_counts_for_one_of_them(
        factory, w, lump_first, stop, spent, allocated):
    """The month's spending goal takes it up to its amount, and the purchase
    gets the rest: a payment inside both does not move where the plan ends."""
    trip, bookings = await _bookings(factory, w)
    goals = [{**FLIGHTS, "category_id": bookings},
             {"name": "Food", "tier": "want", "kind": "monthly_spend", "monthly_amount": "100.00",
              "category_id": bookings}]
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=goals if lump_first else goals[::-1], monthly_budget=None, category_id=trip)
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            for name in ("Flights", "Food"):
                row = await db.get(RecurringTransaction, (await _goal(factory, pid, name)).funding_recurring_id)
                if stop:
                    row.is_active = False
                else:
                    await recurring_service.materialise_next(
                        db, w["org"], row.id, occurrence_date=row.next_due_date, skipped=True)
            await db.commit()
        before = _curves(c, pid)
        await _settle(factory, w, spent, category_id=bookings)
        after = _curves(c, pid)
    assert Decimal(before["months"][0]["allocated"]) == 100
    assert Decimal(after["months"][0]["allocated"]) == allocated
    assert after["pool"] == before["pool"]


async def test_a_past_months_spending_goal_does_not_pay_for_the_purchase(factory, w):
    """Two months of 130 each: 100 a month was the spending goal's, 60 the purchase's."""
    trip, bookings = await _bookings(factory, w)
    with _client(factory, "alice") as c:
        pid = _draft(c, w, monthly_budget=None, category_id=trip, goals=[
            {**FLIGHTS, "category_id": bookings},
            {"name": "Food", "tier": "want", "kind": "monthly_spend", "monthly_amount": "100.00",
             "category_id": bookings}])
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            await db.execute(update(RecurringTransaction).values(is_active=False))
            (await db.get(Scenario, pid)).started_at = datetime.datetime.combine(
                TODAY - relativedelta(months=3), datetime.time())
            await db.commit()
        before = _curves(c, pid)["pool"]
        for back in (1, 2):
            await _settle(factory, w, "130.00", category_id=bookings, on=TODAY - relativedelta(months=back))
        assert _curves(c, pid)["pool"] == before - 200


async def test_a_refund_does_not_raise_this_months_target(factory, w):
    with _client(factory, "alice") as c:
        pid = _draft(c, w, monthly_budget="300.00", goals=[])
        assert c.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        async with factory() as db:
            category_id = (await db.get(Scenario, pid)).category_id
        before = _curves(c, pid)
        async with factory() as db:
            db.add(Transaction(org_id=w["org"], account_id=w["main"], category_id=category_id, description="back",
                               amount=Decimal(40), type=TransactionType.INCOME, status=TransactionStatus.SETTLED,
                               date=TODAY, settled_date=TODAY))
            (await db.get(Account, w["main"])).balance += 40
            await db.commit()
        after = _curves(c, pid)
    assert after["months"][0]["allocated"] == before["months"][0]["allocated"]
    assert after["pool"] == before["pool"] + 40


@pytest.mark.parametrize("card, ends", [
    ({}, 1230),  # no payment source: nothing leaves the pool
    ({"payment_source_account_id": "main"}, 1230),  # no close day: no payment either
    ({"payment_source_account_id": "main", "close_day": 25, "payment_day": 1,
      "payment_day_relative_month": 1}, 630),
])
@pytest.mark.parametrize("entered", [True, False])
async def test_a_card_purchase_leaves_the_lifetime_pool_only_when_the_pool_pays_the_card(
        factory, w, card, ends, entered):
    due = TODAY.replace(day=1) + relativedelta(months=15)
    async with factory() as db:
        account = await db.get(Account, w["card"])
        for field, value in card.items():
            setattr(account, field, w[value] if value == "main" else value)
        row = RecurringTransaction(
            org_id=w["org"], account_id=w["card"], category_id=w["other_cat"], description="Sofa",
            amount=Decimal(600), type="expense", frequency="monthly", next_due_date=due,
            occurrence_count=1, is_active=True)
        db.add(row)
        await db.commit()
        if entered:
            await recurring_service.materialise_next(db, w["org"], row.id, occurrence_date=due, skipped=False)
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[], monthly_budget=None)
        nominal = c.get("/api/v1/scenarios/projection", params={"plan_id": pid, "lifetime": True}).json()[
            "lifetime"]["nominal"]
    assert [Decimal(nominal[m]) for m in (23, 24, 25, -1)] == [ends] * 4


@pytest.mark.parametrize("entered", [True, False])
@pytest.mark.parametrize("day, fixed, ends", [
    (1, None, [630, 630, 630]),
    (15, None, [1230, 630, 630]),  # after the close: paid on the first month past the walk
    (1, "100.00", [1130, 630, 630]),  # 100 of it paid inside the walk
])
async def test_a_late_card_purchase_is_paid_once_in_the_lifetime_view(factory, w, day, fixed, ends, entered):
    due = TODAY.replace(day=1) + relativedelta(months=22, day=day)
    async with factory() as db:
        card = await db.get(Account, w["card"])
        card.payment_source_account_id = w["main"]
        card.close_day, card.payment_day, card.payment_day_relative_month = 10, 5, 1
        if fixed:
            card.payment_strategy, card.fixed_payment_amount = PaymentStrategy.FIXED_AMOUNT, Decimal(fixed)
        row = RecurringTransaction(
            org_id=w["org"], account_id=w["card"], category_id=w["other_cat"], description="Sofa",
            amount=Decimal(600), type="expense", frequency="monthly", next_due_date=due,
            occurrence_count=1, is_active=True)
        db.add(row)
        await db.commit()
        if entered:
            await recurring_service.materialise_next(db, w["org"], row.id, occurrence_date=due, skipped=False)
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[], monthly_budget=None)
        nominal = c.get("/api/v1/scenarios/projection", params={"plan_id": pid, "lifetime": True}).json()[
            "lifetime"]["nominal"]
    assert [Decimal(nominal[m]) for m in (23, 24, -1)] == ends


@pytest.mark.parametrize("entered", [True, False])
@pytest.mark.parametrize("kind, other, ends", [
    ("income", None, [1230, 1230, 1230]),  # a refund on the card
    ("transfer", None, [630, 630, 630]),  # money moved onto an empty card
    ("expense", ("INCOME", 600), [1230, 1230, 1230]),  # a purchase the card's credit covers
    ("expense", ("INCOME", 250), [1230, 880, 880]),  # or covers in part
    ("income", ("EXPENSE", 600), [1230, 1230, 1230]),  # a refund of another purchase
    ("transfer", ("EXPENSE", 600), [630, 630, 630]),  # another purchase paid off by hand
])
async def test_a_card_pays_nothing_back_in_the_lifetime_view(
        factory, w, kind, other, ends, entered):
    due = TODAY.replace(day=1) + relativedelta(months=22, day=15)
    async with factory() as db:
        card = await db.get(Account, w["card"])
        card.payment_source_account_id = w["main"]
        card.close_day, card.payment_day, card.payment_day_relative_month = 10, 5, 1
        if other:
            db.add(Transaction(org_id=w["org"], account_id=w["card"], category_id=w["other_cat"],
                               description="Other", amount=Decimal(other[1]), type=TransactionType[other[0]],
                               status=TransactionStatus.PENDING, date=due - datetime.timedelta(days=3)))
        row = RecurringTransaction(
            org_id=w["org"], account_id=w["main" if kind == "transfer" else "card"],
            to_account_id=w["card"] if kind == "transfer" else None, category_id=w["other_cat"],
            description="Once", amount=Decimal(600), type=kind, frequency="monthly", next_due_date=due,
            occurrence_count=1, is_active=True)
        db.add(row)
        await db.commit()
        if entered:
            await recurring_service.materialise_next(db, w["org"], row.id, occurrence_date=due, skipped=False)
    with _client(factory, "alice") as c:
        pid = _draft(c, w, goals=[], monthly_budget=None)
        nominal = c.get("/api/v1/scenarios/projection", params={"plan_id": pid, "lifetime": True}).json()[
            "lifetime"]["nominal"]
    assert [Decimal(nominal[m]) for m in (23, 24, -1)] == ends
