import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.schemas.common import Money


class ForecastPlanItemCreate(BaseModel):
    """Public-write shape for a forecast plan item.

    ``source`` is intentionally NOT a field — the server pins every public
    write to ``ItemSource.MANUAL`` (PR #144 #2). Only internal pipelines
    (populate, refresh, copy) write RECURRING / HISTORY rows.
    """
    category_id: int
    type: Literal["income", "expense"]
    planned_amount: Money = Field(gt=0)


class ForecastPlanItemUpdate(BaseModel):
    planned_amount: Money = Field(gt=0)


class ForecastPlanItemResponse(BaseModel):
    id: int
    plan_id: int
    category_id: int
    category_name: str = ""
    parent_id: Optional[int] = None
    type: Literal["income", "expense"]
    planned_amount: Decimal
    source: Literal["manual", "recurring", "history"]
    actual_amount: Decimal = Decimal("0.00")
    variance: Decimal = Decimal("0.00")

    model_config = {"from_attributes": True}


class ForecastPlanResponse(BaseModel):
    id: int
    billing_period_id: int
    period_start: datetime.date
    period_end: Optional[datetime.date] = None
    status: Literal["draft", "active"]
    total_planned_income: Decimal = Decimal("0.00")
    total_planned_expense: Decimal = Decimal("0.00")
    total_actual_income: Decimal = Decimal("0.00")
    total_actual_expense: Decimal = Decimal("0.00")
    # Per-org build granularity (master|subcategory). Surfaced on every plan
    # read so the forecast page knows which mode to render the picker in,
    # without an extra admin-only GET /settings call (members can't read it).
    forecast_input_granularity: Literal["master", "subcategory"] = "master"
    items: list[ForecastPlanItemResponse] = []

    model_config = {"from_attributes": True}


class BulkUpsertItem(BaseModel):
    # ``source`` is server-controlled and pinned to MANUAL (PR #144 #2).
    # ``expected_amount`` is the stale-write guard (TBD-881). Key presence
    # is the signal (model_fields_set): absent = unconditional upsert as
    # before; null = the item must not exist yet; a value = it must
    # currently be exactly that amount. Any mismatch refuses the batch
    # with a 409 and nothing is written.
    category_id: int
    type: Literal["income", "expense"]
    planned_amount: Money = Field(gt=0)
    expected_amount: Optional[Money] = Field(
        default=None, ge=0,
        description="current amount; null = new item")


class BulkUpsertRequest(BaseModel):
    items: list[BulkUpsertItem]


class CopyPlanRequest(BaseModel):
    source_period_start: datetime.date
    target_period_start: Optional[datetime.date] = None
