"""AI budget (TBD-882) and forecast plan (TBD-884) suggestions."""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.display_name import reject_control_characters
from app.schemas.forecast import CurrencyScope
from app.schemas.suggestion_base import (
    BudgetSuggestionRow,
    ExistingBudgetRow,
    ExistingForecastRow,
    ForecastSuggestionRow,
)

Source = Literal["ai", "calculated"]


class SuggestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_start: datetime.date
    instruction: Optional[str] = Field(default=None, max_length=300)

    @field_validator("instruction")
    @classmethod
    def _one_plain_line(cls, value: str | None) -> str | None:
        # Line breaks and tabs become spaces; any other control character is refused.
        return reject_control_characters(" ".join(value.split())) or None if value else None


class SuggestedBudgetRow(BudgetSuggestionRow):
    suggested_amount: Decimal
    # "calculated": the AI left this row alone, or its answer was refused.
    source: Source
    # The AI's own words when ``source`` is "ai": show it as plain text.
    reasoning: str


class BudgetSuggestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_start: datetime.date
    currency_scope: CurrencyScope
    source: Source
    # Why the AI changed nothing; None when it did.
    fallback_reason: Optional[str] = None
    total_calculated: Decimal
    total_suggested: Decimal
    suggestions: list[SuggestedBudgetRow]
    existing: list[ExistingBudgetRow]


class SuggestedForecastRow(ForecastSuggestionRow):
    # The automatic item already in the plan; None when accepting adds one.
    item_id: Optional[int] = None
    suggested_amount: Decimal
    # Who set ``suggested_amount``. ``source`` is where the calculated one comes from.
    suggested_by: Source
    # The AI's own words when ``suggested_by`` is "ai": show it as plain text.
    reasoning: str


class ForecastTotals(BaseModel):
    """Of the suggested rows only: the fixed items are not in it."""

    model_config = ConfigDict(extra="forbid")

    calculated: Decimal
    suggested: Decimal


class ForecastSuggestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_start: datetime.date
    currency_scope: CurrencyScope
    # None: the period has no plan yet, so accepting starts by creating one.
    plan_id: Optional[int] = None
    source: Source
    # Why the AI changed nothing; None when it did.
    fallback_reason: Optional[str] = None
    income: ForecastTotals
    expense: ForecastTotals
    suggestions: list[SuggestedForecastRow]
    # The items the user set by hand: never suggested.
    fixed: list[ExistingForecastRow]
