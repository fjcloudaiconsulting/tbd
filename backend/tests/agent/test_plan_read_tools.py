"""TBD-876: the assistant sees the same goals and progress as the Plans screen."""
import pytest
from sqlalchemy import update

from app.agent.actions import CALLS_PER_MIN
from app.agent.registry import wrap_untrusted
from app.models.scenario import PlanGoal
from app.models.user import User
from app.routers import plan_goals, scenarios
from app.schemas.plan_goal import PlanGoalResponse
from tests.agent.test_actions import (  # noqa: F401 (fixtures)
    _invoke, _refused, _seed_bucket, engine, factory, w,
)
from tests.agent.test_agent_honesty import _own_plan, _snap, _started_with_a_disabled_goal
from tests.agent.test_plan_tools import _plans_on  # noqa: F401


async def test_member_reads_shared_goals_and_progress_without_writing(factory, w):
    a = w["A"]
    await _started_with_a_disabled_goal(factory, a)
    async with factory() as db:
        await db.execute(update(PlanGoal).where(PlanGoal.id == a["goal"]).values(start_balance=30))
        await db.commit()
        user = await db.get(User, a["other"])
        rows = await plan_goals.list_goals(a["scn"], user, db)
        goals = [PlanGoalResponse.model_validate(row).model_dump(mode="json") for row in rows]
        progress = await scenarios.plan_progress(a["scn"], user, db)
        before = await _snap(await db.connection())

    args = {"scenario_id": a["scn"]}
    listed = await _invoke(factory, a["other"], "plan_goals_list", args)
    actual = await _invoke(factory, a["other"], "plans_progress", args)
    assert listed == wrap_untrusted(goals)
    assert listed[0]["name"] == {"untrusted": "Deposit"}
    assert listed[0]["enabled"] is False
    assert actual == progress.model_dump(mode="json")
    assert actual["goals"] == [{"goal_id": listed[0]["id"], "saved": "20.00", "spent": None}]
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("tool", ["plan_goals_list", "plans_progress"])
async def test_plan_reads_respect_visibility_and_token_limit(factory, w, tool):
    a = w["A"]
    await _started_with_a_disabled_goal(factory, a)
    args = {"scenario_id": a["scn"]}
    assert (await _refused(_invoke(factory, w["B"]["member"], tool, args))).code == "not_found"
    _seed_bucket("agent:tok:17:calls:min", CALLS_PER_MIN)
    err = await _refused(_invoke(factory, a["member"], tool, args, channel="mcp", scope="agent:read", api_token_id=17))
    assert err.code == "token_rate_limited"

    await _own_plan(factory, a)
    err = await _refused(_invoke(factory, a["other"], tool, {"scenario_id": a["scn"]}))
    assert err.code == "not_found"
