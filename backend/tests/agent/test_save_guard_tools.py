"""Bulk budget and forecast suggestions through MCP and browser confirmation."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select

from app.config import settings
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.forecast_plan import ForecastPlanItem
from app.models.scenario import ScenarioStatus
from app.models.tag import Tag

from tests.agent.test_actions import (  # noqa: F401  (fixtures)
    MCP, _confirm, _invoke, _refused, _row, _rows, engine, factory, w,
)
from tests.agent.test_agent_honesty import (
    NEXT, _draft, _fplan, _ids, _income_category, _rent, _seq,
)


async def _count(f, model, *where) -> int:
    async with f() as db:
        return await db.scalar(select(func.count()).select_from(model).where(*where))


# ── budgets_create_bulk ───────────────────────────────────────────────────


async def test_bulk_create_needs_the_person_and_writes_every_row(factory, w):
    a = w["A"]
    await _seq(_rent, _income_category)(factory, a)
    base = await _invoke(factory, a["member"], "budgets_suggestion_base", {}, api_token_id=a["t1"], **MCP)
    assert {r["budget_id"] for r in base["existing"]} == {a["b1"], a["b2"]}
    out = await _invoke(factory, a["member"], "budgets_create_bulk", {"items": [
        {"category_id": a["rent"], "amount": "900.00"},
        {"category_id": a["salary"], "amount": "3000.00"},
    ]}, api_token_id=a["t1"], **MCP)
    assert out["requires_browser_confirmation"] is True
    # every row to be written is in the preview, named and priced
    written = {(c["entity"], c["id"], c["field"], c["after"]) for c in out["changes"]}
    assert ("budgets", "new:1", "category_id", a["rent"]) in written
    assert ("budgets", "new:1", "amount", "900.00") in written
    assert ("budgets", "new:2", "category_id", a["salary"]) in written
    assert ("budgets", "new:2", "amount", "3000.00") in written
    # nothing is written before the confirm
    assert await _count(factory, Budget, Budget.org_id == a["org"]) == 2  # the seeded two

    done = await _confirm(factory, a["member"], out["action_id"])
    assert {r["category_id"] for r in done["result"]} == {a["rent"], a["salary"]}
    async with factory() as db:
        rows = (await db.scalars(select(Budget).where(
            Budget.org_id == a["org"], Budget.category_id.in_([a["rent"], a["salary"]])
        ))).all()
    assert {(r.category_id, r.amount) for r in rows} == {
        (a["rent"], Decimal("900.00")), (a["salary"], Decimal("3000.00"))}


async def test_mcp_bulk_budget_never_stages_a_sample(factory, w):
    a = w["A"]
    ids = await _ids(factory, *(Category(org_id=a["org"], name=f"Expense {i}", type=CategoryType.EXPENSE)
                                for i in range(60)))
    err = await _refused(_invoke(factory, a["member"], "budgets_create_bulk", {
        "items": [{"category_id": c, "amount": "10.00"} for c in ids],
    }, api_token_id=a["t1"], **MCP))
    assert err.code == "payload_too_large"
    assert await _rows(factory) == []


async def test_bulk_budget_refuses_unlisted_plan_rollover(factory, w, plans_entitled, monkeypatch):
    a = w["A"]
    monkeypatch.setattr(settings, "feature_plans", True)
    await _rent(factory, a)
    [tag] = await _ids(factory, Tag(org_id=a["org"], name="Trip", name_normalized="trip"))
    await _ids(factory, _draft(a, "Trip", status=ScenarioStatus.ACTIVE, tag_id=tag,
                               category_id=a["c1"], monthly_budget=Decimal("100.00")))
    err = await _refused(_invoke(factory, a["member"], "budgets_create_bulk", {
        "period_start": NEXT.isoformat(), "items": [{"category_id": a["rent"], "amount": "900.00"}],
    }, api_token_id=a["t1"], **MCP))
    assert err.code == "conflict"
    assert await _rows(factory) == []


async def test_bulk_create_refuses_at_preview_what_the_route_refuses(factory, w):
    a = w["A"]
    await _rent(factory, a)
    [sub] = await _ids(factory, Category(
        org_id=a["org"], name="Sub", type=CategoryType.EXPENSE, parent_id=a["c1"]))
    cases = [
        # one of the categories already has a budget in the open period
        ({"items": [{"category_id": a["rent"], "amount": "1.00"},
                    {"category_id": a["c1"], "amount": "1.00"}]}, "conflict"),
        # a subcategory
        ({"items": [{"category_id": sub, "amount": "1.00"}]}, "invalid_arguments"),
        # another org's category
        ({"items": [{"category_id": w["B"]["c1"], "amount": "1.00"}]}, "invalid_arguments"),
        # a category twice in the request
        ({"items": [{"category_id": a["rent"], "amount": "1.00"},
                    {"category_id": a["rent"], "amount": "2.00"}]}, "invalid_arguments"),
    ]
    for args, code in cases:
        err = await _refused(_invoke(factory, a["member"], "budgets_create_bulk", args, api_token_id=a["t1"], **MCP))
        assert err.code == code, args
    assert await _rows(factory) == []
    assert await _count(factory, Budget, Budget.org_id == a["org"]) == 2


# ── forecast_plan_items_bulk expected_amount ──────────────────────────────


async def test_bulk_items_pass_expected_amount_and_a_stale_one_refuses(factory, w):
    a = w["A"]
    await _fplan(factory, a)  # item on c2: 50.00
    items = [{"category_id": a["c2"], "type": "expense", "planned_amount": "60.00"}]
    # the suggestion's amount still matches: previews and writes
    out = await _invoke(factory, a["member"], "forecast_plan_items_bulk",
                        {"plan_id": a["plan"], "items": [
                            {**items[0], "expected_amount": "50.00"}]})
    assert out["requires_browser_confirmation"] is True
    done = await _confirm(factory, a["member"], out["action_id"])
    row = next(i for i in done["result"]["items"] if i["category_id"] == a["c2"])
    assert row["planned_amount"] == "60.00"

    # someone changed it in between: a stale expectation refuses at preview
    for expected in ("999.00", None):
        err = await _refused(_invoke(factory, a["member"], "forecast_plan_items_bulk",
                                     {"plan_id": a["plan"], "items": [
                                         {**items[0], "expected_amount": expected}]}))
        assert err.code == "conflict", expected
    async with factory() as db:
        assert (await db.get(ForecastPlanItem, a["item"])).planned_amount == Decimal("60.00")


async def test_mcp_forecast_previews_changes_and_inserts_before_browser_confirm(factory, w):
    a = w["A"]
    await _seq(_fplan, _rent)(factory, a)
    await _fplan(factory, w["B"])
    base = await _invoke(factory, a["member"], "forecast_plan_suggestion_base", {}, api_token_id=a["t1"], **MCP)
    [existing] = base["existing"]
    assert existing["item_id"] == a["item"]
    assert base["plan_id"] == a["plan"]
    items = [
        {"category_id": existing["category_id"], "type": existing["type"],
         "planned_amount": "60.00", "expected_amount": existing["planned_amount"]},
        {"category_id": a["rent"], "type": "expense", "planned_amount": "800.00", "expected_amount": None},
    ]
    foreign = await _refused(_invoke(factory, a["member"], "forecast_plan_items_bulk",
                                     {"plan_id": w["B"]["plan"], "items": items}, api_token_id=a["t1"], **MCP))
    assert foreign.code == "not_found"
    out = await _invoke(factory, a["member"], "forecast_plan_items_bulk",
                        {"plan_id": base["plan_id"], "items": items}, api_token_id=a["t1"], **MCP)
    assert out["requires_browser_confirmation"] is True
    assert (await _row(factory, out["action_id"])).args_json["items"] == items
    changes = {(c["id"], c["field"]): (c["before"], c["after"]) for c in out["changes"]}
    assert changes[a["item"], "planned_amount"] == ("50.00", "60.00")
    assert changes[a["item"], "source"] == ("history", "manual")
    assert changes["new:1", "category_id"] == (None, a["rent"])
    assert changes["new:1", "planned_amount"] == (None, "800.00")
    err = await _refused(_confirm(factory, a["member"], out["action_id"], api_token_id=a["t1"], **MCP))
    assert err.code == "requires_browser_confirmation"
    assert await _invoke(factory, a["member"], "forecast_plan_suggestion_base", {},
                         api_token_id=a["t1"], **MCP) == base

    done = await _confirm(factory, a["member"], out["action_id"])
    assert {i["category_id"]: i["planned_amount"] for i in done["result"]["items"]} == {
        a["c2"]: "60.00", a["rent"]: "800.00"}


async def test_mcp_forecast_refuses_change_after_preview(factory, w):
    a = w["A"]
    await _fplan(factory, a)
    out = await _invoke(factory, a["member"], "forecast_plan_items_bulk", {
        "plan_id": a["plan"], "items": [{"category_id": a["c2"], "type": "expense",
                                        "planned_amount": "60.00", "expected_amount": "50.00"}],
    }, api_token_id=a["t1"], **MCP)
    async with factory() as db:
        (await db.get(ForecastPlanItem, a["item"])).planned_amount = Decimal("55.00")
        await db.commit()
    assert (await _refused(_confirm(factory, a["member"], out["action_id"]))).code == "conflict"
    async with factory() as db:
        assert (await db.get(ForecastPlanItem, a["item"])).planned_amount == Decimal("55.00")
