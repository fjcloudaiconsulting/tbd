"""TBD-881: ``budgets_create_bulk`` and the ``forecast_plan_items_bulk``
stale guard. One confirmation creates several budgets, all or nothing; a
plan item changed since the suggestion was shown refuses at preview.
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.forecast_plan import ForecastPlanItem

from tests.agent.test_actions import (  # noqa: F401  (fixtures)
    P_START, _confirm, _invoke, _refused, _rows, engine, factory, w,
)
from tests.agent.test_agent_honesty import _fplan, _ids, _income_category, _rent, _seq  # noqa: F401


async def _apply(f, a, tool, args):
    out = await _invoke(f, a["member"], tool, args)
    return out, await _confirm(f, a["member"], out["action_id"])


async def _count(f, model, *where) -> int:
    async with f() as db:
        return await db.scalar(select(func.count()).select_from(model).where(*where))


# ── budgets_create_bulk ───────────────────────────────────────────────────


async def test_bulk_create_needs_the_person_and_writes_every_row(factory, w):
    a = w["A"]
    await _seq(_rent, _income_category)(factory, a)
    out = await _invoke(factory, a["member"], "budgets_create_bulk", {"items": [
        {"category_id": a["rent"], "amount": "900.00"},
        {"category_id": a["salary"], "amount": "3000.00"},
    ]})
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
        assert (await _refused(_invoke(factory, a["member"], "budgets_create_bulk", args))).code == code, args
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


async def test_bulk_items_null_expected_on_a_new_category_creates(factory, w):
    a = w["A"]
    await _seq(_fplan, _rent)(factory, a)
    out, done = await _apply(factory, a, "forecast_plan_items_bulk",
                             {"plan_id": a["plan"], "items": [
                                 {"category_id": a["rent"], "type": "expense",
                                  "planned_amount": "800.00", "expected_amount": None}]})
    row = next(i for i in done["result"]["items"] if i["category_id"] == a["rent"])
    assert row["planned_amount"] == "800.00"
