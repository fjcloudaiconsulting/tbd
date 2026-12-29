"""TBD-884: AI forecast plan suggestions, through the real dispatcher and a fake
provider. The shared checks on an answer and every way AI can be missing are in
``test_ai_suggest``; this file holds what differs for a plan."""
from __future__ import annotations

import json
import logging
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded
from sqlalchemy import delete, func, select

from app.main import app
from app.models.account import Account
from app.models.ai_usage_ledger import AIUsageLedger
from app.models.audit_event import AuditEvent
from app.models.billing import BillingPeriod
from app.models.category import Category, CategoryType
from app.models.feature_override import OrgFeatureOverride
from app.models.forecast_plan import ForecastItemType, ForecastPlan, ForecastPlanItem, ItemSource, PlanStatus
from app.models.org_ai_routing import OrgAIDefaultRouting
from app.models.recurring import Frequency, RecurringTransaction
from app.models.settings import OrgSetting
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.rate_limit import limiter
from app.routers.ai_forecast import router
from app.services import ai_suggest_service as svc
from app.services import forecast_plan_service
from app.services.billing_service import ensure_future_periods
from app.services.exceptions import ValidationError
from app.services.settings_service import FORECAST_INPUT_GRANULARITY_KEY
from tests.services.test_ai_dispatch_platform import Fake, _env, db, fake, sf  # noqa: F401  (fixtures)
from tests.services.test_ai_suggest import WISH, w  # noqa: F401  (fixture)
from tests.services.test_budget_draft import NEXT_PERIOD_START
from tests.test_planning_tool_toggles import _make_app

D = Decimal
URL = "/api/v1/ai/forecast/suggest"


@pytest_asyncio.fixture
async def f(sf, w):  # noqa: F811
    """``w`` plus a recurring salary of 3000 and the forecast entitlement."""
    async with sf() as s:
        salary = Category(org_id=w["org"], name="Salary", slug="salary", type=CategoryType.INCOME)
        s.add_all([salary, OrgFeatureOverride(org_id=w["org"], feature_key="ai.forecast", value=True)])
        await s.flush()
        s.add(RecurringTransaction(
            org_id=w["org"], account_id=await s.scalar(select(Account.id)), category_id=salary.id,
            description="SecretEmployer", amount=D("3000"), type="income", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
        return {**w, "salary": salary.id}


async def _plan(sf, f, status=PlanStatus.DRAFT) -> dict:
    """Groceries is an automatic item at 310, Gym a hand-set one at 45."""
    async with sf() as s:
        await ensure_future_periods(s, f["org"])
        plan = ForecastPlan(org_id=f["org"], status=status, billing_period_id=await s.scalar(
            select(BillingPeriod.id).where(BillingPeriod.start_date == NEXT_PERIOD_START)))
        s.add(plan)
        await s.flush()
        auto, manual = (
            ForecastPlanItem(plan_id=plan.id, org_id=f["org"], category_id=f[c], type=ForecastItemType.EXPENSE,
                             planned_amount=D(a), source=src)
            for c, a, src in (("groceries", "310", ItemSource.HISTORY), ("gym", "45", ItemSource.MANUAL)))
        s.add_all([auto, manual])
        await s.commit()
        return {"plan": plan.id, "auto": auto.id, "manual": manual.id}


async def _suggest(sf, f, instruction=None):
    async with sf() as s:
        return await svc.suggest_forecast(
            s, f["org"], period_start=NEXT_PERIOD_START, instruction=instruction, session_factory=sf)


def _by_name(out) -> dict:
    return {r.category_name: r for r in out.suggestions}


@pytest.fixture
def answer(fake, monkeypatch):  # noqa: F811
    """Answer by category name: the row numbers are read from the prompt."""
    real = Fake.__call__

    def use(**wanted):
        async def reply(self, request):
            rows = json.loads(json.loads(request.content)["messages"][-1]["content"])["rows"]
            self.content = json.dumps({"suggestions": [
                {"row": r["row"], "amount": wanted[r["category_name"]], "reason": "because"}
                for r in rows if r["category_name"] in wanted]})
            return await real(self, request)

        monkeypatch.setattr(Fake, "__call__", reply)
    return use


async def _items(sf) -> list:
    async with sf() as s:
        return [(i.id, i.planned_amount, i.source.value) for i in (await s.scalars(select(ForecastPlanItem))).all()]


async def test_without_a_plan_income_and_expense_are_suggested_and_none_is_created(sf, f, fake):
    fake.content = json.dumps({"suggestions": []})
    out = await _suggest(sf, f)
    assert (out.plan_id, out.fixed) == (None, [])
    assert {n: (r.type, r.item_id, r.suggested_amount, r.suggested_by) for n, r in _by_name(out).items()} == {
        "Groceries": ("expense", None, D("300.00"), "calculated"),
        "Rent": ("expense", None, D("1000.00"), "calculated"),
        "Salary": ("income", None, D("3000.00"), "calculated")}
    assert (out.income.suggested, out.expense.suggested) == (D("3000.00"), D("1300.00"))
    async with sf() as s:
        assert await s.scalar(select(func.count()).select_from(ForecastPlan)) == 0


async def test_an_automatic_item_can_move_and_a_hand_set_one_is_fixed(sf, f, fake, answer):
    ids = await _plan(sf, f)
    before = await _items(sf)
    answer(Groceries=250, Gym=1)
    out = await _suggest(sf, f, WISH)
    assert (out.plan_id, out.source, out.fallback_reason) == (ids["plan"], "ai", None)
    groceries = _by_name(out)["Groceries"]
    assert (groceries.item_id, groceries.calculated_amount, groceries.suggested_amount) == (
        ids["auto"], D("310.00"), D("250.00"))
    assert (groceries.suggested_by, groceries.source, groceries.reasoning) == ("ai", "history", "because")
    assert "Gym" not in _by_name(out)
    assert [(i.item_id, i.planned_amount) for i in out.fixed] == [(ids["manual"], D("45.00"))]
    assert (out.expense.calculated, out.expense.suggested) == (D("1310.00"), D("1250.00"))
    assert await _items(sf) == before
    async with sf() as s:  # the key picks the provider and the cap
        assert (await s.scalars(select(AIUsageLedger.feature_key))).all() == ["smart_forecast"]
    sent = json.loads(fake.bodies[0]["messages"][-1]["content"])
    assert sent["fixed"] == [{"category_name": "Gym", "type": "expense", "amount": 45.0}]
    assert {(r["category_name"], r["type"]) for r in sent["rows"]} == {
        ("Groceries", "expense"), ("Rent", "expense"), ("Salary", "income")}
    assert sent["instruction"] == WISH
    for secret in ("SecretEmployer", "SecretBank", "SecretShop", "SecretLandlord"):
        assert secret not in json.dumps(fake.bodies), secret


async def test_a_recurring_item_never_goes_below_its_calculated_amount(sf, f, answer):
    answer(Rent=999.99, Salary=2999.99, Groceries=100)
    rows = _by_name(await _suggest(sf, f))
    assert {n: r.suggested_amount for n, r in rows.items()} == {
        "Rent": D("1000.00"), "Salary": D("3000.00"), "Groceries": D("100.00")}


@pytest.mark.parametrize("on_sub", [False, True])
@pytest.mark.parametrize("amount, by", [(1, "calculated"), (449.99, "calculated"), (450, "ai"), (None, "calculated")])
async def test_a_bill_added_after_populate_raises_the_least_amount(sf, f, answer, amount, by, on_sub):
    """Populate planned 300 from history, then a bill of 150 was added. Wrong
    implementation: trusts the saved item's source, which still says history."""
    async with sf() as s:
        await ensure_future_periods(s, f["org"])
        await forecast_plan_service.populate_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
    async with sf() as s:
        category = f["groceries"]
        if on_sub:
            box = Category(org_id=f["org"], name="Box", slug="box", type=CategoryType.EXPENSE, parent_id=category)
            s.add(box)
            await s.flush()
            category = box.id
        s.add(RecurringTransaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=category,
            description="x", amount=D("150"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
    before = await _items(sf)
    answer(**({} if amount is None else {"Groceries": amount}))
    row = _by_name(await _suggest(sf, f))["Groceries"]
    assert (row.calculated_amount, row.suggested_amount, row.suggested_by, row.source) == (
        D("300.00"), D("450.00"), by, "recurring")
    assert row.reasoning == ("because" if by == "ai" else "Based on your recurring items and recent history.")
    assert await _items(sf) == before
    async with sf() as s:  # the same figure Refresh gives
        plan = await forecast_plan_service.refresh_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
    assert next(i.planned_amount for i in plan.items if i.category_id == f["groceries"]) == D("450.00")


@pytest.mark.parametrize("amount, by", [(250, "ai"), (350, "ai"), (None, "calculated")])
async def test_a_bill_on_another_sub_suggests_its_own_row(sf, f, answer, amount, by):
    """Subcategory mode: Groceries holds a history item, Box a recurring one.
    A new bill on Cup proposes a Cup row; it must not raise Groceries too."""
    async with sf() as s:
        await ensure_future_periods(s, f["org"])
        s.add(OrgSetting(org_id=f["org"], key=FORECAST_INPUT_GRANULARITY_KEY, value="subcategory"))
        box = Category(org_id=f["org"], name="Box", slug="box", type=CategoryType.EXPENSE,
                       parent_id=f["groceries"])
        s.add(box)
        await s.flush()
        s.add(RecurringTransaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=box.id,
            description="x", amount=D("30"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
        await forecast_plan_service.populate_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
        box_id = box.id
    async with sf() as s:
        cup = Category(org_id=f["org"], name="Cup", slug="cup", type=CategoryType.EXPENSE,
                       parent_id=f["groceries"])
        s.add(cup)
        await s.flush()
        cup_id = cup.id
        s.add(RecurringTransaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=cup.id,
            description="x", amount=D("150"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
    before = await _items(sf)
    answer(**({} if amount is None else {"Groceries": amount}))
    out = await _suggest(sf, f)
    rows = _by_name(out)
    groceries = rows["Groceries"]
    assert (groceries.calculated_amount, groceries.suggested_amount, groceries.suggested_by) == (
        D("300.00"), D("300.00") if by == "calculated" else D(f"{amount}.00"), by)
    assert (rows["Box"].suggested_amount, rows["Cup"].suggested_amount) == (D("30.00"), D("150.00"))
    assert rows["Cup"].source == "recurring"
    assert out.expense.suggested == (
        D("1480.00") if by == "calculated" else D("1180.00") + D(str(amount)))
    assert await _items(sf) == before
    async with sf() as s:  # the same figures Refresh gives
        plan = await forecast_plan_service.refresh_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
    amounts = {i.category_id: i.planned_amount for i in plan.items}
    assert (amounts[f["groceries"]], amounts[box_id], amounts[cup_id]) == (
        D("300.00"), D("30.00"), D("150.00"))


@pytest.mark.parametrize("amount, by", [(1, "calculated"), (500, "ai"), (None, "calculated")])
async def test_a_sub_item_of_the_other_type_keeps_its_obligations(sf, f, answer, amount, by):
    """A saved Box INCOME item must not pull Box's EXPENSE bill out of the
    Groceries group: its floor is 300 history + 150 recurring = 450."""
    async with sf() as s:
        await ensure_future_periods(s, f["org"])
        setting = OrgSetting(org_id=f["org"], key=FORECAST_INPUT_GRANULARITY_KEY, value="subcategory")
        box = Category(org_id=f["org"], name="Box", slug="box", type=CategoryType.INCOME,
                       parent_id=f["groceries"])
        s.add_all([setting, box])
        await s.flush()
        s.add(RecurringTransaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=box.id,
            description="x", amount=D("30"), type="income", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
        await forecast_plan_service.populate_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
    async with sf() as s:  # master mode now; a hand-set item is fixed
        (await s.scalar(select(OrgSetting).where(
            OrgSetting.key == FORECAST_INPUT_GRANULARITY_KEY))).value = "master"
        plan_id = await s.scalar(select(ForecastPlan.id))
        s.add(ForecastPlanItem(plan_id=plan_id, org_id=f["org"], category_id=f["gym"],
                               type=ForecastItemType.EXPENSE, planned_amount=D("45"),
                               source=ItemSource.MANUAL))
        s.add(RecurringTransaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=box.id,
            description="y", amount=D("150"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
    before = await _items(sf)
    answer(**({} if amount is None else {"Groceries": amount}))
    out = await _suggest(sf, f)
    rows = _by_name(out)
    groceries = rows["Groceries"]
    assert (groceries.calculated_amount, groceries.suggested_amount, groceries.suggested_by) == (
        D("300.00"), D("450.00") if by == "calculated" else D("500.00"), by)
    box_row = next(r for r in out.suggestions if r.category_name == "Box")
    assert (box_row.type, box_row.suggested_amount) == ("income", D("30.00"))
    assert len(out.fixed) == 1
    assert await _items(sf) == before
    async with sf() as s:  # the same figure Refresh gives
        plan = await forecast_plan_service.refresh_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
    assert next(i.planned_amount for i in plan.items
                if i.category_id == f["groceries"] and i.type == ForecastItemType.EXPENSE) == D("450.00")


async def test_a_bill_that_ended_no_longer_holds_the_amount_up(sf, f, answer):
    async with sf() as s:
        await ensure_future_periods(s, f["org"])
        await forecast_plan_service.populate_from_sources(s, f["org"], period_start=NEXT_PERIOD_START)
    async with sf() as s:
        for bill in (await s.scalars(select(RecurringTransaction))).all():
            bill.is_active = False
        await s.commit()
    answer(Rent=1)
    row = _by_name(await _suggest(sf, f))["Rent"]
    assert (row.suggested_amount, row.suggested_by) == (D("1.00"), "ai")


@pytest.mark.parametrize("on_sub", [False, True])
@pytest.mark.parametrize("amount, by", [(949, "calculated"), (950, "ai"), (951, "calculated"), (None, "calculated")])
async def test_never_below_what_the_period_already_has(sf, f, answer, amount, by, on_sub):
    """950 is spent against an automatic item of 310. That is above its usual
    limit of 930, so 950 is the only amount left, answered well, badly or not
    at all. ``on_sub``: spent on a subcategory that has no item of its own."""
    await _plan(sf, f)
    async with sf() as s:
        category = f["groceries"]
        if on_sub:
            box = Category(org_id=f["org"], name="Box", slug="box", type=CategoryType.EXPENSE, parent_id=category)
            s.add(box)
            await s.flush()
            category = box.id
            s.add(OrgSetting(org_id=f["org"], key=FORECAST_INPUT_GRANULARITY_KEY, value="subcategory"))
        s.add(Transaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=category,
            description="x", amount=D("950"), type=TransactionType.EXPENSE, status=TransactionStatus.SETTLED,
            settled_date=NEXT_PERIOD_START, date=NEXT_PERIOD_START))
        await s.commit()
    answer(**({} if amount is None else {"Groceries": amount}))
    row = _by_name(await _suggest(sf, f))["Groceries"]
    assert (row.calculated_amount, row.suggested_amount, row.suggested_by) == (D("310.00"), D("950.00"), by)
    assert row.reasoning == ("because" if by == "ai" else "This period already has this much.")


async def test_the_same_category_can_hold_income_and_expense(sf, f, fake):
    """Wrong implementation: answers keyed by category, so one row's amount
    lands on both."""
    async with sf() as s:
        s.add(RecurringTransaction(
            org_id=f["org"], account_id=await s.scalar(select(Account.id)), category_id=f["groceries"],
            description="x", amount=D("20"), type="income", frequency=Frequency.MONTHLY,
            next_due_date=NEXT_PERIOD_START, is_active=True))
        await s.commit()
    fake.content = json.dumps({"suggestions": []})
    rows = (await _suggest(sf, f)).suggestions
    n = next(i for i, r in enumerate(rows) if (r.category_name, r.type) == ("Groceries", "income"))
    fake.content = json.dumps({"suggestions": [{"row": n, "amount": 30, "reason": "more"}]})
    out = {(r.category_name, r.type): r.suggested_amount for r in (await _suggest(sf, f)).suggestions}
    assert (out["Groceries", "income"], out["Groceries", "expense"]) == (D("30.00"), D("300.00"))


async def test_an_active_plan_is_refused_before_any_call(sf, f, fake):
    await _plan(sf, f, PlanStatus.ACTIVE)
    with pytest.raises(ValidationError, match="active plan"):
        await _suggest(sf, f, WISH)
    assert fake.reqs == []


async def test_without_ai_the_calculated_items_come_back_with_the_reason(sf, f, fake):
    async with sf() as s:
        await s.execute(delete(OrgAIDefaultRouting))
        await s.commit()
    out = await _suggest(sf, f, WISH)
    assert (out.source, out.fallback_reason) == ("calculated", "ai_routing_not_configured")
    assert (out.expense.suggested, len(out.suggestions), fake.reqs) == (D("1300.00"), 3, [])


async def test_the_route_answers_audits_no_free_text_and_is_gated_and_limited(sf, f, fake, caplog):
    api = _make_app(sf, (router,), f["user"])
    api.state.limiter = limiter
    for exc in (ValidationError, RateLimitExceeded):
        api.add_exception_handler(exc, app.exception_handlers[exc])
    fake.content = json.dumps({"suggestions": []})
    body = {"period_start": NEXT_PERIOD_START.isoformat(), "instruction": WISH}
    limiter.reset()
    with TestClient(api) as client, caplog.at_level(logging.DEBUG):
        res = client.post(URL, json=body)
        assert res.status_code == 200, res.text
        assert res.json()["income"] == {"calculated": "3000.00", "suggested": "3000.00"}
        async with sf() as s:
            [audit] = (await s.scalars(select(AuditEvent))).all()
        assert (audit.event_type, audit.detail) == ("ai.forecast.suggest.requested", {
            "source": "calculated", "fallback_reason": "ai_no_usable_suggestion", "suggestion_count": 3,
            "instruction_present": True})
        assert all(WISH not in str(r.__dict__) for r in caplog.records)
        assert client.post(URL, json={**body, "period_start": "2001-01-01"}).status_code == 400
        for _ in range(18):
            client.post(URL, json=body)
        calls = len(fake.reqs)
        assert client.post(URL, json=body).status_code == 429  # the 21st
        assert len(fake.reqs) == calls
        limiter.reset()
        async with sf() as s:
            await s.execute(delete(OrgFeatureOverride).where(OrgFeatureOverride.feature_key == "ai.forecast"))
            await s.commit()
        assert client.post(URL, json=body).status_code == 403
        assert len(fake.reqs) == calls
    limiter.reset()
