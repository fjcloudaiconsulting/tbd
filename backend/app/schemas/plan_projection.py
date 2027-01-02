"""Responses of the plan projection routes (TBD-601) and the purchase schedule
(TBD-888), read from their services' results."""

from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict

# (date, balance) pairs, in order.
Series = list[tuple[date, Decimal]]


class _FromService(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class OverlayResponse(_FromService):
    plan_id: int
    goal_id: Optional[int]
    month: date
    on: date
    amount: Decimal
    goal_account_id: Optional[int]
    from_pool: bool


class OverFundingResponse(_FromService):
    plan_id: int
    goal_id: Optional[int]
    month: date
    excess: Decimal


class MonthReconciliationResponse(_FromService):
    month: date
    free_pool_net: Decimal
    surplus_ex_plans: Decimal
    allocated: Decimal
    under_over: Decimal
    annualised: Decimal


class GoalRequirementResponse(_FromService):
    goal_id: int
    monthly: Optional[Decimal]  # None: unreachable


class LifetimeResponse(_FromService):
    months: list[date]
    ages: list[Optional[int]]
    nominal: list[Decimal]
    real: list[Decimal]
    goal_accounts: dict[int, list[Decimal]]
    depletion_month: Optional[date]
    depletion_age: Optional[int]
    required: list[GoalRequirementResponse]


class PlanProjectionResponse(_FromService):
    currency: str
    actual: Series
    with_plans: Series
    goal_accounts: dict[int, Series]
    months: list[MonthReconciliationResponse]  # the reconciliation
    overlays: list[OverlayResponse]
    over_funded: list[OverFundingResponse]
    lifetime: Optional[LifetimeResponse] = None


class PlanComparisonResponse(BaseModel):
    plan_id: int
    projection: PlanProjectionResponse


Verdict = Literal["fits", "tight", "not_yet"]


class ReasonResponse(_FromService):
    code: Literal["missing", "late", "same_period", "small_margin", "after_outlook",
                  "no_price", "short_history", "below_buffer"]
    goal_id: Optional[int]
    amount: Optional[Decimal]
    on: Optional[date]


class EverydayMoneyResponse(_FromService):
    basis: Literal["average", "recent", "not_compared"]
    history_months: int
    average_spending: Decimal
    average_income: Decimal
    average_net: Decimal
    recent_net: Optional[Decimal]
    used_net: Decimal


class SchedulePeriodResponse(_FromService):
    start: date
    end: date
    cash: Decimal
    card_debt: Decimal
    commitments: Decimal
    everyday_spending: Decimal
    everyday_income: Decimal
    purchase_account_growth: Decimal
    position: Decimal
    without_plan: Decimal
    with_plan: Decimal
    available: Decimal
    leftover: Decimal
    held_back_by: Optional[date]


class ShareResponse(_FromService):
    period_start: date
    amount: Decimal


class SchedulePurchaseResponse(_FromService):
    goal_id: int
    name: str
    target_date: Optional[date]
    price: Decimal
    paid: Decimal
    saved: Decimal
    needed: Decimal
    status: Literal["paid", "fits", "tight", "not_yet"]
    ready_period_start: Optional[date]
    ready_by: Optional[date]
    missing: Decimal
    shares: list[ShareResponse]
    balance_after: Optional[Decimal]


class PastBalanceResponse(_FromService):
    on: date
    balance: Decimal


class RisingResponse(_FromService):
    category_id: int
    name: str
    usual: Decimal
    recent: Decimal


class YearAheadResponse(_FromService):
    monthly: Decimal
    total: Decimal
    short: list[date]


class PurchaseScheduleResponse(_FromService):
    plan_id: int
    currency: str
    buffer: Decimal
    buffer_is_default: bool
    answer: Optional[Verdict]  # None: nothing to pay for
    reasons: list[ReasonResponse]
    everyday: EverydayMoneyResponse
    periods: list[SchedulePeriodResponse]
    purchases: list[SchedulePurchaseResponse]
    unpriced_goal_ids: list[int]
    plan_monthly: Decimal
    extra_monthly: Decimal
    year_ahead: YearAheadResponse
    over_funded_goal_ids: list[int]
    history: list[PastBalanceResponse]
    rising: list[RisingResponse]
    checks: list[Literal["no_income", "income_not_seen"]]
