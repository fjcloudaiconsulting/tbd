"""``GET /scenarios/{id}/purchase-schedule`` (TBD-888): who may read it, what it
refuses, that it writes nothing, and that the agent's tool gives the same answer.
The figures are in ``tests/services/test_plan_purchase_schedule.py``."""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.agent import registry
from app.models import Base
from app.models.scenario import Scenario, ScenarioType
from app.models.user import User
from tests.routers.test_plan_drafts import _client
from tests.routers.test_plan_lifecycle import (  # noqa: F401  (fixtures)
    TARGET, _draft, _enable_plans, _goals, _rows, factory, w,
)


def _url(pid: int, query: str = "") -> str:
    return f"/api/v1/scenarios/{pid}/purchase-schedule{query}"


async def _counts(factory) -> dict:  # noqa: F811
    async with factory() as db:
        return {t.name: await db.scalar(select(func.count()).select_from(t)) for t in Base.metadata.sorted_tables}


async def test_members_read_it_another_org_does_not_and_nothing_is_written(factory, w):  # noqa: F811
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        before = await _rows(factory, w["org"]), await _counts(factory)
        res = alice.get(_url(pid))
        assert res.status_code == 200, res.text
    with _client(factory, "bob") as bob:
        assert bob.get(_url(pid)).json() == res.json()
    with _client(factory, "carol") as carol:
        assert carol.get(_url(pid)).status_code == 404
    assert (await _rows(factory, w["org"]), await _counts(factory)) == before
    body = res.json()
    assert (body["plan_id"], body["currency"], len(body["periods"])) == (pid, "EUR", 24)
    assert [p["name"] for p in body["purchases"]] == ["Flights"]
    assert set(body["year_ahead"]) == {"monthly", "total", "short"} and body["over_funded_goal_ids"] == []
    # The dollars and the goal's own savings are not in it.
    assert (body["buffer"], body["buffer_is_default"]) == ("1000.00", True)


async def test_it_refuses_a_finished_plan_an_old_scenario_and_a_negative_buffer(factory, w):  # noqa: F811
    async with factory() as db:
        alice_id = await db.scalar(select(User.id).where(User.username == "alice"))
        old = Scenario(org_id=w["org"], user_id=alice_id, name="Old", scenario_type=ScenarioType.TRIP,
                       params_json={}, horizon_months=24)
        db.add(old)
        await db.commit()
        old_id = old.id
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        assert alice.get(_url(old_id)).status_code == 422
        for bad in ("-1", "x", "NaN", "Infinity", "1e30"):
            assert alice.get(_url(pid, f"?buffer={bad}")).status_code == 422, bad
        kept = alice.get(_url(pid, "?buffer=250.50")).json()
        assert (kept["buffer"], kept["buffer_is_default"]) == ("250.50", False)
        assert alice.post(f"/api/v1/scenarios/{pid}/start").status_code == 200
        assert alice.get(_url(pid)).status_code == 200
        assert alice.post(f"/api/v1/scenarios/{pid}/finish").status_code == 200
        assert alice.get(_url(pid)).status_code == 409


async def test_only_active_plans_hold_money_back(factory, w):  # noqa: F811
    sofa = {"name": "Sofa", "tier": "want", "kind": "lump", "target_amount": "100.00",
            "target_date": TARGET.isoformat()}
    with _client(factory, "alice") as alice:
        mine = _draft(alice, w, name="Mine", goals=[sofa], monthly_budget=None)
        alone = alice.get(_url(mine, "?buffer=0")).json()
        other = _draft(alice, w, name="Other", goals=[], monthly_budget="70.00")
        assert alice.get(_url(mine, "?buffer=0")).json() == alone  # a draft commits to nothing
        assert alice.post(f"/api/v1/scenarios/{other}/start").status_code == 200
        held = alice.get(_url(mine, "?buffer=0")).json()
    assert [p["commitments"] for p in held["periods"][:3]] == ["70.00", "140.00", "210.00"]


async def test_goals_and_drafts_can_be_tried_without_saving(factory, w):  # noqa: F811
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w, name="Mine")
        draft = _draft(alice, w, name="Other", goals=[], monthly_budget="70.00")
        goals = {g["name"]: g["id"] for g in alice.get(f"/api/v1/scenarios/{pid}/goals").json()}
        before = await _rows(factory, w["org"])

        def monthly(query):
            return alice.get(_url(pid, query)).json()["periods"][1]["commitments"]
        plain = float(monthly(""))
        assert float(monthly(f"?with_plan={draft}")) == plain + 140
        assert float(monthly(f"?on={goals['Later']}")) == plain + 20
        assert alice.get(_url(pid, f"?off={goals['Flights']}")).json()["purchases"] == []
        assert await _rows(factory, w["org"]) == before
        assert alice.post(f"/api/v1/scenarios/{draft}/start").status_code == 200
        assert alice.post(f"/api/v1/scenarios/{draft}/finish").status_code == 200
        assert alice.get(_url(pid, f"?with_plan={draft}")).status_code == 409
        assert alice.get(_url(pid, "?with_plan=999999")).status_code == 404


@pytest.mark.parametrize("buffer", [None, "300.00"])
async def test_the_agent_gives_the_route_s_answer(factory, w, buffer):  # noqa: F811
    with _client(factory, "alice") as alice:
        pid = _draft(alice, w)
        route = alice.get(_url(pid, f"?buffer={buffer}" if buffer else "")).json()
    spec = registry._TOOLS["plans_purchase_schedule"]
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "alice"))
        ctx = registry.ToolContext(db=db, user=user, org_id=user.org_id, channel="in_app", api_token_id=None)
        args = {"scenario_id": pid, **({"buffer": buffer} if buffer else {})}
        assert await spec.run(ctx, spec.args.model_validate(args)) == route

