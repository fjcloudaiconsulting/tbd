"""A pending card purchase counts as spent, on every surface (TBD-860).

Owner rules: a PENDING purchase on a credit card counts as spent, in the month
of its own date only. A pending row on any other account type does not, and
neither does a pending refund on a card.

Six surfaces answer "how much was spent on this category this period": the
budget, the spending donut, the forecast's executed half, the plan's actuals,
the rebalance's current actual and a spend goal's progress. They are read here
through their public entry points, because each resolves its own window.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Account, AccountType, Category, Organization
from app.models.base import Base
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import CategoryType
from app.models.forecast_plan import (
    ForecastItemType, ForecastPlan, ForecastPlanItem, ItemSource, PlanStatus,
)
from app.models.scenario import PlanGoal, Scenario, ScenarioStatus, ScenarioType
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Role, User
from app.services import (
    budget_rebalance_service, budget_service, forecast_plan_service, forecast_service,
    plan_lifecycle_service, spending_service, transaction_service,
)
from app.services.ai_dispatch import NoRoutingConfigured

TODAY = date(2026, 12, 26)
DEC, DEC_END = date(2026, 12, 1), date(2026, 12, 31)
JAN, JAN_END = date(2027, 1, 1), date(2027, 1, 31)
ZERO = Decimal("0")

PENDING, SETTLED = TransactionStatus.PENDING, TransactionStatus.SETTLED
INCOME, EXPENSE = TransactionType.INCOME, TransactionType.EXPENSE


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def _org(db: AsyncSession, name: str) -> tuple[Organization, dict[str, int]]:
    """An org with one account per type; ``custom`` is a user's own type (no slug)."""
    org = Organization(name=name, billing_cycle_day=1, primary_currency="EUR")
    db.add(org)
    await db.flush()
    accounts = {}
    for slug in ("credit_card", "checking", "savings", "cash", "loan", None):
        kind = AccountType(org_id=org.id, name=slug or "custom", slug=slug, is_system=slug is not None)
        db.add(kind)
        await db.flush()
        account = Account(org_id=org.id, account_type_id=kind.id, name=slug or "custom",
                          balance=ZERO, currency="EUR")
        db.add(account)
        await db.flush()
        accounts[slug or "custom"] = account.id
    return org, accounts


async def _world(db: AsyncSession, *, january: bool = True) -> dict:
    """December open, January after it (unless ``january`` is off, the roster
    tail). Both have a budget and a plan for the one category, which a started
    plan's spend goal points at too."""
    org, accounts = await _org(db, "acme")
    category = Category(org_id=org.id, name="Groceries", slug="groceries", type=CategoryType.BOTH)
    user = User(org_id=org.id, username="alice", email="alice@x.test", password_hash="x",
                role=Role.OWNER, is_active=True, email_verified=True)
    db.add_all([category, user])
    await db.flush()
    periods = [BillingPeriod(org_id=org.id, start_date=DEC, end_date=None)]
    if january:
        periods.append(BillingPeriod(org_id=org.id, start_date=JAN, end_date=JAN_END))
    db.add_all(periods)
    await db.flush()
    for period in periods:
        db.add(Budget(org_id=org.id, category_id=category.id, amount=Decimal("500"),
                      period_start=period.start_date, period_end=period.end_date))
        plan = ForecastPlan(org_id=org.id, billing_period_id=period.id, status=PlanStatus.DRAFT)
        db.add(plan)
        await db.flush()
        db.add_all([
            ForecastPlanItem(plan_id=plan.id, org_id=org.id, category_id=category.id, type=kind,
                             planned_amount=Decimal("500"), source=ItemSource.MANUAL)
            for kind in (ForecastItemType.EXPENSE, ForecastItemType.INCOME)
        ])
    scenario = Scenario(org_id=org.id, user_id=user.id, name="Plan", scenario_type=ScenarioType.CUSTOM,
                        params_json={}, status=ScenarioStatus.ACTIVE, started_at=datetime(2026, 12, 1))
    db.add(scenario)
    await db.flush()
    db.add(PlanGoal(org_id=org.id, scenario_id=scenario.id, name="Food", tier="want",
                    kind="monthly_spend", monthly_amount=Decimal("500"), category_id=category.id))
    await db.commit()
    return {"org": org.id, "category": category.id, "accounts": accounts, "scenario": scenario}


async def _add(db: AsyncSession, w: dict, account: str | int, amount: str, day: date,
               *, status=PENDING, type_=EXPENSE, settled: date | None = None, **kw) -> None:
    db.add(Transaction(
        org_id=w["org"], account_id=w["accounts"][account] if isinstance(account, str) else account,
        category_id=w["category"], description="row", amount=Decimal(amount), type=type_,
        status=status, date=day, settled_date=settled or (day if status == SETTLED else None), **kw,
    ))
    await db.commit()


async def _forecast(db: AsyncSession, w: dict, start: date = DEC) -> dict:
    return await forecast_service.compute_forecast(db, w["org"], start, today=TODAY)


async def _facts(db: AsyncSession, w: dict):
    """The one category's fact, as ``suggest_rebalance`` gathers it."""
    seen: list = []
    gather = budget_rebalance_service._gather_facts

    async def spy(*args, **kwargs):
        seen.extend(await gather(*args, **kwargs))
        return list(seen)

    with (
        patch.object(budget_rebalance_service, "_gather_facts", spy),
        patch.object(budget_rebalance_service, "call_llm_structured", side_effect=NoRoutingConfigured()),
    ):
        await budget_rebalance_service.suggest_rebalance(db, org_id=w["org"], today=TODAY)
    [fact] = seen
    return fact


async def _spent(db: AsyncSession, w: dict, start: date = DEC) -> dict[str, Decimal]:
    """The category's spent amount on every surface that shows ``start``'s period."""
    [budget] = await budget_service.list_budgets(db, w["org"], start, today=TODAY)
    donut = await spending_service.compute_spending_by_category(db, w["org"], start, today=TODAY)
    forecast = await _forecast(db, w, start)
    plan = await forecast_plan_service.get_plan_for_period(db, w["org"], start, today=TODAY)
    out = {
        "budget": budget.spent,
        "donut": sum((Decimal(c["executed"]) for c in donut["categories"]), ZERO),
        "donut total": Decimal(donut["executed_expense"]),
        "forecast": Decimal(forecast["executed_expense"]),
        "forecast categories": sum((Decimal(c["executed"]) for c in forecast["categories"]), ZERO),
        "plan": plan.total_actual_expense,
    }
    if start == DEC:  # these two only ever answer for the current period
        out["rebalance"] = (await _facts(db, w)).current_mo_actual
        [goal] = await plan_lifecycle_service.progress(db, plan=w["scenario"], today=TODAY)
        out["goal"] = goal["spent"]
    return out


def _all(spent: dict[str, Decimal], amount: str) -> dict[str, Decimal]:
    return dict.fromkeys(spent, Decimal(amount))


async def test_every_surface_counts_a_pending_card_purchase_and_no_other_pending_row(db):
    """Kills: one surface left on settled-only, the account type test dropped or
    inverted (``!= checking``), the reportable filter lost on the pending rows."""
    w = await _world(db)
    await _add(db, w, "checking", "25", date(2026, 12, 3), status=SETTLED)
    await _add(db, w, "credit_card", "100", date(2026, 12, 10))
    for amount, account in (("1000", "checking"), ("2000", "savings"), ("4000", "cash"),
                            ("8000", "loan"), ("16000", "custom")):
        await _add(db, w, account, amount, date(2026, 12, 10))
    await _add(db, w, "credit_card", "32000", date(2026, 12, 10), reconciliation_state="skipped")

    spent = await _spent(db, w)
    assert spent == _all(spent, "125")
    forecast = await _forecast(db, w)
    assert Decimal(forecast["pending_expense"]) == Decimal("31000")
    assert [Decimal(c["pending"]) for c in forecast["categories"]] == [Decimal("31000")]


async def test_the_drilldown_lists_the_rows_behind_the_figure(db):
    """The dashboard opens a slice or a bar with this query, so its rows must
    add up to the number clicked. Kills ``spent`` ignored, or applied to the
    page and not to the count."""
    w = await _world(db)
    await _add(db, w, "checking", "25", date(2026, 12, 3), status=SETTLED)
    await _add(db, w, "credit_card", "100", date(2026, 12, 10))
    await _add(db, w, "checking", "1000", date(2026, 12, 10))
    await _add(db, w, "credit_card", "7", date(2026, 12, 11), type_=INCOME)

    query = dict(category_id=w["category"], reportable=True, date_from=DEC, date_to=DEC_END)
    rows, total = await transaction_service.list_transactions(
        db, w["org"], tx_type="expense", spent=True, **query)
    assert sum(r.amount for r in rows) == (await _spent(db, w))["donut"] == Decimal("125")
    assert total == 2
    # Alone it still leaves a pending refund out, and off is the whole list.
    assert (await transaction_service.list_transactions(db, w["org"], spent=True, **query))[1] == 2
    assert (await transaction_service.list_transactions(db, w["org"], **query))[1] == 4


@pytest.mark.parametrize("january", [True, False])
async def test_a_purchase_dated_next_month_is_not_spent_this_month(db, january):
    """The owner's rule. Without a January row nothing bounds December's budget,
    plan actuals and rebalance (TBD-240 leaves settled rows unbounded there), so
    the pending rows need their own end: the donut's and the forecast's."""
    w = await _world(db, january=january)
    await _add(db, w, "credit_card", "3", DEC_END)
    await _add(db, w, "credit_card", "70", JAN)
    await _add(db, w, "credit_card", "7", date(2027, 1, 10))
    # Expected settlement in January does not move December spending.
    await _add(db, w, "credit_card", "500", date(2026, 12, 20), settled=date(2027, 1, 5))

    spent = await _spent(db, w)
    assert spent == _all(spent, "503")
    if january:
        after = await _spent(db, w, JAN)
        assert after == _all(after, "77")
        assert Decimal((await _forecast(db, w, JAN))["forecast_expense"]) == Decimal("77")


async def test_a_settled_row_keeps_its_window_at_the_roster_tail(db):
    """Guard: only pending rows get the new end. A settled row dated after it
    still counts in the budget, the plan and the rebalance, as before."""
    w = await _world(db, january=False)
    await _add(db, w, "credit_card", "40", date(2027, 1, 10), status=SETTLED)
    spent = await _spent(db, w)
    assert {k: spent[k] for k in ("budget", "plan", "rebalance", "goal")} == dict.fromkeys(
        ("budget", "plan", "rebalance", "goal"), Decimal("40"))


async def test_the_forecast_moves_the_row_and_never_counts_it_twice(db):
    """The same purchase, pending on a checking account and then on a card: the
    split moves, the total does not. Kills either pending query (the total's or
    the category's) still counting the card row."""
    w = await _world(db)
    await _add(db, w, "checking", "25", date(2026, 12, 3), status=SETTLED)
    await _add(db, w, "credit_card", "9", date(2026, 12, 4), type_=INCOME)
    tx = Transaction(org_id=w["org"], account_id=w["accounts"]["checking"], category_id=w["category"],
                     description="row", amount=Decimal("100"), type=EXPENSE, status=PENDING,
                     date=date(2026, 12, 10))
    db.add(tx)
    await db.commit()

    def split(fc: dict) -> dict[str, Decimal]:
        [row] = fc["categories"]
        return {k: Decimal(v) for k, v in {
            "executed": fc["executed_expense"], "pending": fc["pending_expense"],
            "total": fc["forecast_expense"], "row executed": row["executed"],
            "row pending": row["pending"], "row total": row["forecast"],
            "pending income": fc["pending_income"], "executed income": fc["executed_income"],
        }.items()}

    on_checking = split(await _forecast(db, w))
    tx.account_id = w["accounts"]["credit_card"]
    await db.commit()
    on_card = split(await _forecast(db, w))

    same = {"total": Decimal("125"), "row total": Decimal("125"),
            "pending income": Decimal("9"), "executed income": ZERO}
    assert on_checking == {"executed": Decimal("25"), "pending": Decimal("100"),
                           "row executed": Decimal("25"), "row pending": Decimal("100"), **same}
    assert on_card == {"executed": Decimal("125"), "pending": ZERO,
                       "row executed": Decimal("125"), "row pending": ZERO, **same}


async def test_a_pending_refund_on_a_card_changes_nothing(db):
    """Kills the filter without its type: the plan has an income item for the
    category, and a goal's progress nets income off its spending."""
    w = await _world(db)
    await _add(db, w, "credit_card", "100", date(2026, 12, 10))
    await _add(db, w, "credit_card", "30", date(2026, 12, 11), type_=INCOME)
    spent = await _spent(db, w)
    assert spent == _all(spent, "100")
    plan = await forecast_plan_service.get_plan_for_period(db, w["org"], DEC, today=TODAY)
    assert plan.total_actual_income == ZERO


async def test_history_averages_stay_settled_only(db):
    """Guard: last month's card purchase that never settled is not history."""
    w = await _world(db)
    await _add(db, w, "checking", "60", date(2026, 11, 5), status=SETTLED)
    await _add(db, w, "credit_card", "900", date(2026, 11, 6))
    fact = await _facts(db, w)
    assert (fact.last_3mo_total, fact.current_mo_actual) == (Decimal("60"), ZERO)


async def test_another_orgs_card_is_not_a_card_here(db):
    """The type lookup is org-scoped. Only corrupt data puts a row on another
    org's account, and it must not start to count because that one is a card."""
    w = await _world(db)
    _other, theirs = await _org(db, "other")
    await _add(db, w, theirs["credit_card"], "100", date(2026, 12, 10))
    spent = await _spent(db, w)
    assert spent == _all(spent, "0")


@pytest.mark.parametrize("status", [PENDING, SETTLED])
async def test_card_purchase_period_and_statement_use_different_dates(db, status):
    from app.routers.settings import _roster_settled_net, _roster_transaction_count
    from app.services.cc_statement_service import load_cc_ledgers
    from app.services.projection_kernel import baseline

    w = await _world(db)
    card = w["accounts"]["credit_card"]
    await _add(db, w, card, "100", DEC_END, status=status, settled=JAN)
    await _add(db, w, "checking", "7", DEC_END, status=SETTLED, settled=JAN)
    cc = await db.get(Account, card)
    cc.close_day, cc.payment_day, cc.payment_day_relative_month = 31, 5, 1
    cc.payment_source_account_id = w["accounts"]["checking"]
    if status == SETTLED:
        cc.balance = Decimal("-100")
    await db.commit()
    dec, jan = await _spent(db, w), await _spent(db, w, JAN)
    # Goal progress also includes the settled checking expense since Start.
    assert dec.pop("goal") == Decimal("107")
    assert dec == _all(dec, "100")
    assert jan == _all(jan, "7")
    rows, count = await transaction_service.list_transactions(
        db, w["org"], spent=True, date_from=DEC, date_to=DEC_END)
    assert count == await _roster_transaction_count(db, w["org"], DEC, DEC_END) == 1
    assert rows[0].account_id == card
    assert await _roster_settled_net(db, w["org"], DEC, DEC_END) == (-100 if status == SETTLED else 0)
    assert await _roster_settled_net(db, w["org"], JAN, JAN_END) == -7
    projection = await baseline(db, w["org"], today=TODAY, horizon_end=date(2027, 2, 5))
    account = next(a for a in projection.accounts if a.account.id == card)
    assert dict(account.points)[DEC_END] == -100
    # Posting after the December close puts the payment in February.
    assert account.cc_payments == [(date(2027, 2, 5), 100)]
    assert not (await load_cc_ledgers(db, w["org"], [card], up_to=DEC_END)).get(card)
    assert (await load_cc_ledgers(db, w["org"], [card], up_to=JAN))[card] == [(JAN, -100)]


async def test_report_filters_and_groups_card_purchases_by_purchase_date(db):
    from app.reports.sources.networth import NetWorthSource
    from app.schemas.reports_query import (
        Aggregation, Dataset, Dimension, Filter, FilterField, FilterOp, Measure, MeasureField, ReportsQuery,
    )
    from app.services.reports_query_service import execute_query

    w = await _world(db)
    await _add(db, w, "credit_card", "100", DEC_END, status=SETTLED, settled=JAN)
    await _add(db, w, "credit_card", "5", DEC_END, status=SETTLED, type_=INCOME, settled=JAN)
    await _add(db, w, "checking", "7", DEC_END, status=SETTLED, settled=JAN)
    query = ReportsQuery(
        dataset=Dataset.TRANSACTIONS,
        measure=Measure(agg=Aggregation.SUM, field=MeasureField.AMOUNT),
        dimensions=[Dimension.ACCOUNT_TYPE, Dimension.MONTH],
        filters=[Filter(field=FilterField.DATE, op=FilterOp.BETWEEN, value=[DEC, DEC_END])],
        limit=10,
    )
    rows, _ = await execute_query(db, query, org_id=w["org"])
    assert [(r["month"], r["value"]) for r in rows] == [("2026-12", 100)]
    net = query.model_copy(update={"dataset": Dataset.NETWORTH, "dimensions": [Dimension.MONTH]})
    rows, _ = await NetWorthSource().build_rows(db, w["org"], net)
    assert rows == [{"month": "2026-12", "value": -100}]
