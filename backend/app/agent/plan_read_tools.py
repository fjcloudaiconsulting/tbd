"""Read goals and actual progress using the same handlers as the Plans screen."""
from app.agent.registry import register
from app.agent.route_tool import route_tool
from app.models.user import Role
from app.routers import plan_goals, scenarios
from app.services.feature_gate import Feature

register(route_tool(
    name="plan_goals_list", risk="read", router=plan_goals.router,
    method="GET", path="/api/v1/scenarios/{scenario_id}/goals",
    fields=(), product_area=Feature.PLANS, min_role=Role.MEMBER,
    description="List a plan's goals, including disabled goals, with IDs, amounts and target dates.",
))
register(route_tool(
    name="plans_progress", risk="read", router=scenarios.router,
    method="GET", path="/api/v1/scenarios/{scenario_id}/progress",
    fields=(), product_area=Feature.PLANS, min_role=Role.MEMBER,
    description="Read plan status, issues needing attention and actual saved or spent amounts by goal ID. "
                "Match IDs with plan_goals_list. A null amount is unavailable, not zero.",
))
