"""TBD-668: the forecast plan and Plans (``scenarios``) tools.

The honesty fence (``test_agent_honesty``, T-A9) checks every row each change
tool writes against its preview. This file holds the reads, the refusals, the
proof that the two ``READ_POSTS`` tools write nothing, and the ``lean`` args of
the scenario create and update.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from dateutil.relativedelta import relativedelta
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select, update

from app.agent import registry
from app.agent.registry import ToolRegistrationError, ToolSpec
from app.config import settings as app_settings
from app.models.account import Account
from app.models.forecast_plan import ForecastPlan, ForecastPlanItem, PlanStatus
from app.models import Organization
from app.models.scenario import PlanGoal, PlanGoalKind, PlanGoalTier, Scenario, ScenarioStatus, ScenarioType
from app.models.user import User
from app.routers import scenarios as scenarios_router
from app.services import agent_chat, feature_service, plan_draft_service
from app.services.feature_gate import Feature
from app.services.feature_service import get_entitlements as real_get_entitlements
from app.models.user import Role

from tests.agent.test_actions import (  # noqa: F401  (fixtures)
    P_START, _confirm, _invoke, _refused, _rows, engine, factory, w,
)
from tests.agent.test_agent_honesty import (
    _TRIP, _bare_draft, _draft, _fplan, _ids, _own_plan, _resolve, _savings, _snap,
)


@pytest.fixture(autouse=True)
def _plans_on(monkeypatch, plans_entitled):
    monkeypatch.setattr(app_settings, "feature_plans", True)


async def _count(f, model, *where) -> int:
    async with f() as db:
        return await db.scalar(select(func.count()).select_from(model).where(*where))


async def test_the_plans_entitlement_gates_every_plans_tool(factory, w, monkeypatch):
    """FENCE F-E5 (TBD-564), the agent path. The switch is on and ``ai.agent``
    is granted, but the org isn't entitled to ``plans``: every Plans tool is
    refused at the gate, before its handler runs."""
    monkeypatch.setattr(feature_service, "get_entitlements", real_get_entitlements)
    specs = [s for s in registry._TOOLS.values() if Feature.PLANS in (s.product_area, *s.extra_areas)]
    assert specs
    async with factory() as db:
        user = await db.get(User, w["A"]["member"])
        for spec in specs:
            with pytest.raises(registry.ToolError) as err:
                await registry.check_gates(db, user, spec, "in_app", None)
            assert (err.value.code, err.value.detail) == ("feature_disabled", "plans"), spec.name


# ── reads ─────────────────────────────────────────────────────────────────

async def test_forecast_plan_get_reads_without_creating_a_plan(factory, w):
    a = w["A"]
    assert await _invoke(factory, a["member"], "forecast_plan_get", {}) is None
    assert await _count(factory, ForecastPlan) == 0
    await _fplan(factory, a)
    out = await _invoke(factory, a["member"], "forecast_plan_get", {"period_start": P_START.isoformat()})
    assert (out["id"], [i["id"] for i in out["items"]]) == (a["plan"], [a["item"]])


SCENARIO_TOOLS = (
    ("scenarios_get", {}), ("scenarios_simulate", {}), ("scenarios_update", {"name": "Mine"}),
    ("scenarios_delete", {}), ("plan_goal_create", {"name": "G", "tier": "want", "kind": "lump"}),
    ("plan_goal_update", {"goal_id": "@goal", "name": "G2"}), ("plan_goal_delete", {"goal_id": "@goal"}),
)


async def test_plans_follow_the_routes_scoping(factory, w):
    """FENCE (TBD-601 scoping, as the routes). A plan is seen by its org and
    changed by its creator or an org owner or admin; another member gets
    ``forbidden``; a legacy scenario stays its creator's; another org gets
    ``not_found``. Nothing about a plan the caller cannot see is disclosed."""
    a, b = w["A"], w["B"]
    await _own_plan(factory, a)  # the member's; made a plan below
    [legacy] = await _ids(factory, Scenario(org_id=a["org"], user_id=a["member"], name="Old",
                                            scenario_type=ScenarioType.TRIP, params_json={}, horizon_months=24))
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(currency="EUR"))
        await db.commit()

    def call(uid, tool, args, sid=None):
        return _invoke(factory, uid, tool, {"scenario_id": sid or a["scn"], **_resolve(a, args)})

    for tool, args in SCENARIO_TOOLS:  # another org
        err = await _refused(call(b["member"], tool, args))
        assert err.code == "not_found", tool
        assert "Trip" not in str(err.data) and "Fund" not in str(err.data)
    err = await _refused(_invoke(factory, b["member"], "scenarios_compare",
                                 {"scenario_ids": [a["scn"]], "horizon_months": 12}))
    assert err.code == "not_found"
    assert await _invoke(factory, b["member"], "scenarios_list", {}) == []
    # another member: sees the plan, not the legacy row; changes neither
    assert [s["id"] for s in await _invoke(factory, a["other"], "scenarios_list", {})] == [a["scn"]]
    assert (await call(a["other"], "scenarios_get", {}))["id"] == a["scn"]
    for tool, args in SCENARIO_TOOLS[2:]:
        assert (await _refused(call(a["other"], tool, args))).code == "forbidden", tool
    for tool, args in SCENARIO_TOOLS[:4]:
        assert (await _refused(call(a["other"], tool, args, legacy))).code == "not_found", tool
    # an org admin and the creator change the plan
    for uid in (a["admin"], a["member"]):
        for tool, args in SCENARIO_TOOLS[2:]:
            assert (await call(uid, tool, args))["requires_confirmation"] is True, (uid, tool)
    assert await _rows(factory)  # staged, never executed


@pytest.mark.parametrize("tool,args", [
    ("scenarios_simulate", {"horizon_months": 12, "smooth_with_regression": True}),
    ("scenarios_compare", {"horizon_months": 12}),
])
async def test_read_posts_write_nothing(factory, w, tool, args):
    """FENCE (READ_POSTS). Wrong implementation: the simulate tool caching
    its projection on the row as the REST route does, or any write at all."""
    a = w["A"]
    [a["scn"]] = await _ids(factory, Scenario(
        org_id=a["org"], user_id=a["member"], name="Trip", scenario_type=ScenarioType.TRIP,
        params_json=_resolve(a, _TRIP), horizon_months=24))
    args = {**args, **({"scenario_ids": [a["scn"]]} if tool == "scenarios_compare" else {"scenario_id": a["scn"]})}
    async with factory() as db:
        before = await _snap(await db.connection())
    out = await _invoke(factory, a["member"], tool, args)
    projection = out["projection"] if tool == "scenarios_simulate" else out["projections"][0]["projection"]
    assert projection["horizon_months"] == 12
    async with factory() as db:
        assert await _snap(await db.connection()) == before


async def test_simulate_offers_only_the_analytic_engine(factory, w):
    """``ai_enhanced`` calls an AI provider, which no agent tool reaches."""
    a = w["A"]
    await _own_plan(factory, a)
    err = await _refused(_invoke(factory, a["member"], "scenarios_simulate",
                                 {"scenario_id": a["scn"], "engine": "ai_enhanced"}))
    assert err.code == "invalid_arguments"


async def _projected_plans(f, a):
    """Two plans, one with a savings goal into its own account."""
    await _savings(f, a)
    a["p1"], a["p2"] = await _ids(f, _draft(a, "Fund", funding_account_id=a["acct"], birth_year=1990),
                                  _draft(a, "Empty"))
    [a["goal"]] = await _ids(f, PlanGoal(
        org_id=a["org"], scenario_id=a["p1"], tier=PlanGoalTier.WANT, name="Pot", kind=PlanGoalKind.SAVINGS_TARGET,
        monthly_amount=Decimal("20.00"), target_amount=Decimal("5000.00"), account_id=a["savings"],
        target_date=date.today() + relativedelta(months=30)))


def _month_ends(series):
    last = {day[:7]: day for day, _ in series}
    return [[day, balance] for day, balance in series if last[day[:7]] == day]


async def test_the_projection_tools_answer_with_the_routes_figures(factory, w):
    """FENCE (TBD-875). Wrong implementations: the old engine (blind to goals),
    a dropped toggle or assumption, a month's first balance for its last, the
    lifetime's arrays thinned out of step, and any write."""
    a = w["A"]
    await _projected_plans(factory, a)
    async with factory() as db:
        before = await _snap(await db.connection())

    async def route(fn, **kw):
        async with factory() as db:
            out = await fn.__wrapped__(request=None, current_user=await db.get(User, a["member"]), db=db, **kw)
            return jsonable_encoder(out)

    query = dict(off=[], on=[], lifetime=False, birth_year=None, return_pct=None, inflation_pct=None)
    seen = []
    for extra in ({}, {"off": [a["goal"]]}, {"lifetime": True, "birth_year": 1985, "return_pct": Decimal("4")}):
        want = await route(scenarios_router.project_plans, **{**query, "plan_id": [a["p1"], a["p2"]], **extra})
        got = await _invoke(factory, a["member"], "plans_project",
                            {"plan_id": [a["p1"], a["p2"]], **jsonable_encoder(extra)})
        for k in ("actual", "with_plans"):
            assert got[k] == _month_ends(want[k]), k
        assert got["goal_accounts"] == {k: _month_ends(v) for k, v in want["goal_accounts"].items()}
        for k in ("currency", "months", "over_funded"):
            assert got[k] == want[k], k
        assert set(want) - set(got) == {"overlays"}
        seen.append(got["with_plans"])
    assert seen[0] != seen[1]  # the toggle counts
    life, full = got["lifetime"], want["lifetime"]
    at = [full["months"].index(m) for m in life["months"]]
    assert at == [*range(0, len(full["months"]), 12)] + (
        [] if (len(full["months"]) - 1) % 12 == 0 else [len(full["months"]) - 1])
    for k in ("ages", "nominal", "real"):
        assert life[k] == [full[k][i] for i in at], k
    assert life["goal_accounts"] == {k: [v[i] for i in at] for k, v in full["goal_accounts"].items()}
    for k in ("depletion_month", "depletion_age", "required"):
        assert life[k] == full[k], k
    # whole in the chat: past the cap the longest list is cut
    assert len(json.dumps(got)) < agent_chat.MAX_TOOL_RESULT_CHARS < len(json.dumps(want))

    want = await route(scenarios_router.compare_plan_projections, plan_id=[a["p1"], a["p2"]])
    got = await _invoke(factory, a["member"], "plans_compare", {"plan_id": [a["p1"], a["p2"]]})
    assert [(c["plan_id"], c["projection"]["with_plans"]) for c in got] == [
        (c["plan_id"], _month_ends(c["projection"]["with_plans"])) for c in want]
    assert got[0]["projection"]["with_plans"] != got[1]["projection"]["with_plans"]
    async with factory() as db:
        assert await _snap(await db.connection()) == before


async def test_three_plans_with_goals_reach_the_chat_whole(factory, w):
    """FENCE (TBD-875). Wrong implementation: a row per goal and month, or a
    series per savings account, which pushes the third plan past the cap."""
    a = w["A"]
    plans = await _ids(factory, *[_draft(a, f"Plan {i}", funding_account_id=a["acct"]) for i in range(3)])
    async with factory() as db:
        type_id = (await db.get(Account, a["acct"])).account_type_id
    pots = await _ids(factory, *[Account(
        org_id=a["org"], name=f"Pot {i}", account_type_id=type_id, balance=Decimal("50.00"), currency="EUR",
        is_default=False) for i in range(48)])
    goal = dict(org_id=a["org"], tier=PlanGoalTier.WANT)
    await _ids(factory, *[PlanGoal(
        **goal, scenario_id=p, name=f"Goal {i}", kind=PlanGoalKind.MONTHLY_SPEND, monthly_amount=Decimal("12.00"))
        for p in plans for i in range(3)], *[PlanGoal(
        **goal, scenario_id=plans[i % 3], name=f"Pot {i}", kind=PlanGoalKind.SAVINGS_TARGET, account_id=pot,
        monthly_amount=Decimal("20.00"), target_amount=Decimal("5000.00"),
        target_date=date.today() + relativedelta(months=30)) for i, pot in enumerate(pots)])
    got = await _invoke(factory, a["member"], "plans_compare", {"plan_id": plans})
    chat = json.loads(agent_chat._tool_message("c", got)["content"])
    assert [c["plan_id"] for c in chat] == plans
    for shown, whole in zip(chat, got, strict=True):
        assert shown == whole
        assert not {"overlays", "over_funded", "goal_accounts"} & set(shown["projection"])  # per goal or account
        assert Decimal(shown["projection"]["months"][1]["allocated"]) == 36 + 16 * 20
        one = await _invoke(factory, a["member"], "plans_project", {"plan_id": [shown["plan_id"]]})
        assert len(one["goal_accounts"]) == 16
        assert [(day, Decimal(total)) for day, total in shown["projection"]["goal_accounts_total"]] == [
            (points[0][0], sum(Decimal(b) for _, b in points)) for points in zip(*one["goal_accounts"].values())]


@pytest.mark.parametrize("tool", ["plans_project", "plans_compare"])
async def test_the_projection_tools_refuse_what_the_routes_refuse(factory, w, tool):
    a, b = w["A"], w["B"]
    await _projected_plans(factory, a)
    await _own_plan(factory, a)  # legacy: no currency
    err = await _refused(_invoke(factory, b["member"], tool, {"plan_id": [a["p1"]]}))
    assert err.code == "not_found" and "Fund" not in str(err.data)
    err = await _refused(_invoke(factory, a["member"], tool, {"plan_id": [a["p1"], a["scn"]]}))
    assert err.code == "invalid_arguments"


def test_read_posts_are_pinned_and_gate_registration():
    assert registry.READ_POSTS == {
        ("POST", "/api/v1/scenarios/compare"), ("POST", "/api/v1/scenarios/{scenario_id}/simulate"),
        ("POST", "/api/v1/reports/query"), ("POST", "/api/v1/reports/query/sankey"),
    }, "a new read POST needs proof it writes nothing (a test like test_read_posts_write_nothing)"
    spec = registry.get_tool("scenarios_compare")
    with pytest.raises(ToolRegistrationError, match="READ_POSTS"):
        registry.register(ToolSpec(**{
            **{f: getattr(spec, f) for f in ("risk", "args", "product_area", "min_role", "description", "run")},
            "name": "fixture_read_post", "mirrors_route": ("POST", "/api/v1/scenarios"),
        }))
    assert registry.get_tool("fixture_read_post") is None


# ── changes ───────────────────────────────────────────────────────────────

async def test_every_change_is_browser_confirmed(factory, w):
    a = w["A"]
    await _fplan(factory, a)
    out = await _invoke(factory, a["member"], "forecast_plan_item_update",
                        {"plan_id": a["plan"], "item_id": a["item"], "planned_amount": "75.00"})
    assert out["requires_browser_confirmation"] is True
    done = await _confirm(factory, a["member"], out["action_id"])
    assert [(i["planned_amount"], i["source"]) for i in done["result"]["items"]] == [("75.00", "manual")]


@pytest.mark.parametrize("tool,args,code", [
    ("forecast_plan_item_add", {"category_id": "@c1", "type": "expense", "planned_amount": "1.00"}, "invalid_arguments"),
    ("forecast_plan_item_update", {"item_id": "@item", "planned_amount": "1.00"}, "invalid_arguments"),
    ("forecast_plan_item_delete", {"item_id": "@item"}, "invalid_arguments"),
    ("forecast_plan_activate", {}, "invalid_arguments"),
    ("forecast_plan_discard", {}, "invalid_arguments"),
])
async def test_an_active_plan_refuses_changes_at_preview(factory, w, tool, args, code):
    a = w["A"]
    await _fplan(factory, a, PlanStatus.ACTIVE)
    err = await _refused(_invoke(factory, a["member"], tool, {"plan_id": a["plan"], **_resolve(a, args)}))
    assert (err.code, err.detail) == (code, "Cannot modify an active plan. Revert to draft first.")


async def test_item_refusals(factory, w):
    a = w["A"]
    await _fplan(factory, a)
    b = w["B"]
    cases = [
        ({"plan_id": a["plan"], "category_id": b["c1"], "type": "expense", "planned_amount": "1.00"}, "invalid_arguments"),
        ({"plan_id": a["plan"], "category_id": a["c1"], "type": "income", "planned_amount": "1.00"}, "invalid_arguments"),
        ({"plan_id": a["plan"], "category_id": a["c1"], "type": "expense", "planned_amount": "0"}, "invalid_arguments"),
        ({"plan_id": a["plan"] + 99, "category_id": a["c1"], "type": "expense", "planned_amount": "1.00"}, "not_found"),
    ]
    for args, code in cases:
        assert (await _refused(_invoke(factory, a["member"], "forecast_plan_item_add", args))).code == code, args
    err = await _refused(_invoke(factory, b["member"], "forecast_plan_discard", {"plan_id": a["plan"]}))
    assert err.code == "not_found"
    # The same amount still pins a generated item as the user's (a refresh keeps it).
    out = await _invoke(factory, a["member"], "forecast_plan_item_update",
                        {"plan_id": a["plan"], "item_id": a["item"], "planned_amount": "50.00"})
    assert [(c["field"], c["before"], c["after"]) for c in out["changes"]] == [("source", "history", "manual")]
    assert await _count(factory, ForecastPlanItem) == 1


async def test_revert_refuses_a_draft_and_copy_an_empty_source(factory, w):
    a = w["A"]
    await _fplan(factory, a)
    err = await _refused(_invoke(factory, a["member"], "forecast_plan_revert", {"plan_id": a["plan"]}))
    assert err.detail == "Plan is already a draft"
    err = await _refused(_invoke(factory, a["member"], "forecast_plan_copy",
                                 {"source_period_start": "2000-01-01"}))
    assert err.detail == "Billing period not found"


async def test_scenario_params_are_a_plain_object_validated_by_the_route(factory, w):
    """``lean``: the schema is a plain object (the full union would not fit
    the turn budget), and the route's model still refuses a bad one."""
    spec = registry.get_tool("scenarios_create")
    schema = spec.args.model_json_schema()["properties"]["params"]
    assert schema["type"] == "object" and "$ref" not in str(schema)
    a = w["A"]
    bad = {**_resolve(a, _TRIP), "duration_days": 0}
    err = await _refused(_invoke(factory, a["member"], "scenarios_create",
                                 {"name": "x", "scenario_type": "trip", "params": bad}))
    assert err.code == "invalid_arguments" and "duration_days" in err.detail
    err = await _refused(_invoke(factory, a["member"], "scenarios_create",
                                 {"name": "x", "scenario_type": "purchase", "params": _resolve(a, _TRIP)}))
    assert err.code == "invalid_arguments"
    await _own_plan(factory, a)
    err = await _refused(_invoke(factory, a["member"], "scenarios_update", {
        "scenario_id": a["scn"], "params": {"scenario_type": "custom", "label": "x"}}))
    assert err.detail == "params scenario_type must match the existing scenario_type on the row"


async def test_a_created_plan_belongs_to_the_caller(factory, w):
    a = w["A"]
    out = await _invoke(factory, a["member"], "scenarios_create",
                        {"name": "Lisbon", "scenario_type": "trip", "params": _resolve(a, _TRIP)})
    done = await _confirm(factory, a["member"], out["action_id"])
    assert (done["result"]["user_id"], done["result"]["horizon_months"]) == (a["member"], 24)
    assert registry.get_tool("scenarios_create").min_role == Role.MEMBER


async def test_a_plan_is_created_from_a_name_alone(factory, w):
    """TBD-869, the agent path: the route's shape, its preview naming the
    currency and the legacy placeholder the row gets."""
    a = w["A"]
    out = await _invoke(factory, a["member"], "scenarios_create", {"name": "Sabbatical"})
    assert "Create a plan over 24 months" in out["summary"]
    named = {c["field"]: c["after"] for c in out["changes"]}
    assert (named["currency"], named["scenario_type"], named["horizon_months"]) == ("EUR", "custom", 24)
    result = (await _confirm(factory, a["member"], out["action_id"]))["result"]
    assert (result["status"], result["currency"], result["scenario_type"]) == ("draft", "EUR", "custom")
    assert json.loads(named["params_json"]["untrusted"]) == {"scenario_type": "custom", "label": "Plan", "events": []}
    for half in ({"scenario_type": "custom"}, {"params": {"scenario_type": "custom", "label": "x"}}):
        err = await _refused(_invoke(factory, a["member"], "scenarios_create", {"name": "x", **half}))
        assert err.code == "invalid_arguments" and "must be sent together" in err.detail
    for null in ({"scenario_type": None}, {"params": None}, {"scenario_type": None, "params": None}):
        err = await _refused(_invoke(factory, a["member"], "scenarios_create", {"name": "x", **null}))
        assert err.code == "invalid_arguments", null


async def test_plan_fields_and_goals_refuse_at_preview_as_the_route_does(factory, w):
    """FENCE (TBD-601 checks). Wrong implementation: a preview promising a
    plan the route refuses: another currency, a link in another org, no
    currency scope, or a change to a plan that is not a draft."""
    a, b = w["A"], w["B"]
    await _own_plan(factory, a)
    create = {"name": "P", "scenario_type": "trip", "params": _resolve(a, _TRIP)}
    cases = [
        ("scenarios_create", {**create, "currency": "USD"}, "organization's currency"),
        ("scenarios_create", {**create, "funding_account_id": b["acct"]}, "not found in this organization"),
        ("scenarios_update", {"scenario_id": a["scn"], "category_id": b["c1"]}, "not found in this organization"),
        ("plan_goal_create", {"scenario_id": a["scn"], "name": "G", "tier": "want", "kind": "lump",
                              "account_id": b["acct"]}, "not found in this organization"),
    ]
    for tool, args, detail in cases:
        err = await _refused(_invoke(factory, a["member"], tool, args))
        assert (err.code, detail in err.detail) == ("invalid_arguments", True), (tool, err.detail)
    out = await _invoke(factory, a["member"], "scenarios_create", {**create, "monthly_budget": "10.00"})
    assert out["context"]["currency"] == "EUR"
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=ScenarioStatus.ACTIVE))
        await db.execute(update(Organization).where(Organization.id == a["org"]).values(primary_currency=None))
        await db.commit()
    # A started plan's edit needs confirm=true (the next test); a goal delete is
    # refused; its Delete stages, winding it down (honesty fence).
    for tool, args in (("scenarios_update", {"scenario_id": a["scn"], "return_pct": "3.00"}),
                       ("plan_goal_delete", {"scenario_id": a["scn"], "goal_id": a["goal"]})):
        assert (await _refused(_invoke(factory, a["member"], tool, args))).code == "conflict", tool
    err = await _refused(_invoke(factory, a["member"], "scenarios_create", {**create, "monthly_budget": "10.00"}))
    assert err.detail == plan_draft_service.NO_CURRENCY_SCOPE
    err = await _refused(_invoke(factory, a["member"], "scenarios_create", {"name": "P"}))
    assert err.detail == plan_draft_service.NO_CURRENCY_SCOPE
    # no plan fields: a legacy scenario, no currency resolved (as the route)
    out = await _invoke(factory, a["member"], "scenarios_create", create)
    assert "currency" not in {c["field"] for c in out["changes"]} and "currency" not in out["context"]


async def test_plans_start_refuses_at_preview_what_start_would_not_take(factory, w):
    """GUARD (architects' ruling on TBD-604). Wrong implementation: a Start
    preview staging what ``start()`` refuses, or what it cannot disclose (a
    period the route would commit, a tag-dictionary write), or a
    ``plan_goal_*`` preview staging a series the write refuses."""
    from app.models.billing import BillingPeriod
    from app.models.category import Category, CategoryType
    from app.models.settings import OrgSetting
    from app.models.scenario import PlanGoal, PlanGoalKind, PlanGoalTier

    a = w["A"]
    start = {"scenario_id": None}

    async def refused(code, words):
        err = await _refused(_invoke(factory, a["member"], "plans_start", start))
        assert (err.code, words in err.detail) == (code, True), err.detail

    async def goal(**kw):
        await _ids(factory, PlanGoal(org_id=a["org"], scenario_id=start["scenario_id"], name="G",
                                     tier=PlanGoalTier.WANT, **kw))

    await _own_plan(factory, a)  # no plan fields: not a plan
    start["scenario_id"] = a["scn"]
    await refused("invalid_arguments", "not a plan")
    await _bare_draft(factory, a)
    start["scenario_id"] = a["scn"]
    async with factory() as db:  # sharing tag data: the new tag would reach the dictionary
        db.add(OrgSetting(org_id=a["org"], key="share_tag_data", value="true"))
        await db.commit()
    await refused("conflict", "Link a tag first (scenarios_update tag_id)")
    async with factory() as db:
        await db.execute(OrgSetting.__table__.delete().where(OrgSetting.org_id == a["org"]))
        await db.commit()
    await goal(kind=PlanGoalKind.MONTHLY_SPEND, monthly_amount=5, category_id=a["c1"])
    await refused("invalid_arguments", "subcategory")  # a master not made yet has none

    # An EXPENSE master cannot carry a savings goal's transfer series.
    await _savings(factory, a)
    [cat] = await _ids(factory, Category(org_id=a["org"], name="Spend", type=CategoryType.EXPENSE))
    [a["scn"]] = await _ids(factory, _draft(a, "Spend", category_id=cat, funding_account_id=a["acct"]))
    start["scenario_id"] = a["scn"]
    await goal(kind=PlanGoalKind.SAVINGS_TARGET, monthly_amount=5, account_id=a["savings"])
    await refused("invalid_arguments", "both types")

    [a["scn"]] = await _ids(factory, _draft(a, "Later"))
    start["scenario_id"] = a["scn"]
    async with factory() as db:
        await db.execute(update(BillingPeriod).where(BillingPeriod.org_id == a["org"]).values(end_date=P_START))
        await db.commit()
    await refused("no_open_period", "open one first")
    for status, code in ((ScenarioStatus.ACTIVE, "no_change"), (ScenarioStatus.FINISHED, "conflict")):
        async with factory() as db:
            await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=status))
            await db.commit()
        await refused(code, "started" if code == "no_change" else "cannot be started")


async def test_scenarios_update_on_a_started_plan_follows_assert_editable(factory, w):
    """GUARD (TBD-604), as the PATCH route: a started plan takes the
    ``STARTED_PLAN_FIELDS`` with ``confirm=true`` only, never a cleared cap; a
    finished plan takes nothing. Wrong implementation: a preview staging an
    edit the route refuses, or refusing one it takes."""
    a = w["A"]
    await _own_plan(factory, a)
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=ScenarioStatus.ACTIVE))
        await db.commit()
    scn = {"scenario_id": a["scn"]}
    for args, detail in (
        ({"name": "Porto"}, plan_draft_service.CONFIRM_TO_EDIT),
        ({"is_active": False, "confirm": True}, "cannot change is_active"),
        ({"monthly_budget": None, "confirm": True}, "cannot change monthly_budget"),
    ):
        err = await _refused(_invoke(factory, a["member"], "scenarios_update", {**scn, **args}))
        assert (err.code, detail in err.detail) == ("conflict", True), (args, err.detail)
    out = await _invoke(factory, a["member"], "scenarios_update", {**scn, "name": "Porto", "confirm": True})
    assert [c["field"] for c in out["changes"]] == ["name"]
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=ScenarioStatus.FINISHED))
        await db.commit()
    err = await _refused(_invoke(factory, a["member"], "scenarios_update", {**scn, "name": "X", "confirm": True}))
    assert (err.code, "read-only" in err.detail) == ("conflict", True)


async def test_goal_tools_on_a_started_plan_follow_assert_editable(factory, w):
    """GUARD (TBD-604), as the goal routes: on a started plan a create or an
    update needs ``confirm=true``, an update takes the ``STARTED_GOAL_FIELDS``
    only and never disables; a finished plan takes nothing. Wrong
    implementation: a preview staging an edit the route refuses."""
    a = w["A"]
    await _own_plan(factory, a)
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=ScenarioStatus.ACTIVE))
        await db.commit()
    new = {"scenario_id": a["scn"], "name": "Car", "tier": "want", "kind": "savings_target"}
    edit = {"scenario_id": a["scn"], "goal_id": a["goal"]}
    for tool, args, detail in (
        ("plan_goal_create", new, plan_draft_service.CONFIRM_TO_EDIT),
        ("plan_goal_update", {**edit, "name": "Van"}, plan_draft_service.CONFIRM_TO_EDIT),
        ("plan_goal_update", {**edit, "target_amount": "9.00", "confirm": True}, "cannot change target_amount"),
        ("plan_goal_update", {**edit, "enabled": False, "confirm": True}, "cannot change enabled"),
    ):
        err = await _refused(_invoke(factory, a["member"], tool, args))
        assert (err.code, detail in err.detail) == ("conflict", True), (args, err.detail)
    out = await _invoke(factory, a["member"], "plan_goal_update", {**edit, "name": "Van", "confirm": True})
    assert [c["field"] for c in out["changes"]] == ["name"]
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=ScenarioStatus.FINISHED))
        await db.commit()
    err = await _refused(_invoke(factory, a["member"], "plan_goal_create", {**new, "confirm": True}))
    assert (err.code, "read-only" in err.detail) == ("conflict", True)


async def test_a_goal_delete_checks_only_the_draft_as_the_route_does(factory, w):
    """GUARD (review L3). ``delete_goal`` checks the draft only: with no
    currency scope a delete still stages, while a create is refused."""
    a = w["A"]
    await _own_plan(factory, a)
    async with factory() as db:
        await db.execute(update(Organization).where(Organization.id == a["org"]).values(primary_currency=None))
        await db.commit()
    out = await _invoke(factory, a["member"], "plan_goal_delete", {"scenario_id": a["scn"], "goal_id": a["goal"]})
    assert out["requires_confirmation"] is True
    err = await _refused(_invoke(factory, a["member"], "plan_goal_create",
                                 {"scenario_id": a["scn"], "name": "G", "tier": "want", "kind": "lump"}))
    assert err.detail == plan_draft_service.NO_CURRENCY_SCOPE


async def test_plans_finish_refuses_a_draft_and_is_a_no_change_on_a_finished_plan(factory, w):
    """GUARD (TBD-604), as ``plan_lifecycle_service.finish``: only an active
    plan finishes; a finished one is ``no_change``, not a second wind-down.
    Wrong implementation: a preview staging a Finish the service refuses."""
    a = w["A"]
    await _own_plan(factory, a)
    args = {"scenario_id": a["scn"]}
    assert (await _refused(_invoke(factory, a["member"], "plans_finish", args))).code == "conflict"
    async with factory() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(status=ScenarioStatus.FINISHED))
        await db.commit()
    assert (await _refused(_invoke(factory, a["member"], "plans_finish", args))).code == "no_change"
    # Another org's plan is not found, whatever its state.
    err = await _refused(_invoke(factory, w["B"]["member"], "plans_finish", args))
    assert err.code == "not_found"
