"""Calculated figures a budget or forecast suggestion starts from (TBD-880)."""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict

from app.schemas.forecast import CurrencyScope


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: int
    category_name: str


class BudgetFigures(_Row):
    # The trailing monthly average, and how many months it covers.
    average_amount: Decimal
    months_averaged: int
    # Recurring and already-entered spending due in the period, plus history.
    planned_amount: Decimal
    # A recurring bill is part of the planned amount.
    includes_recurring: bool
    # Already settled or entered as pending in the period.
    committed_amount: Decimal


class BudgetSuggestionRow(BudgetFigures):
    # The highest of the average, the planned and the committed amount.
    calculated_amount: Decimal


class ExistingBudgetRow(BudgetFigures):
    budget_id: int
    amount: Decimal


class BudgetSuggestionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_start: datetime.date
    currency_scope: CurrencyScope
    suggestions: list[BudgetSuggestionRow]
    existing: list[ExistingBudgetRow]


class _ForecastRow(_Row):
    parent_id: Optional[int] = None
    type: Literal["income", "expense"]
    # Already settled or entered as pending in the period.
    committed_amount: Decimal


class ForecastSuggestionRow(_ForecastRow):
    calculated_amount: Decimal
    source: Literal["recurring", "history"]


class ExistingForecastRow(_ForecastRow):
    item_id: int
    planned_amount: Decimal
    source: Literal["manual", "recurring", "history"]
    # What Refresh would plan here now if a recurring bill or income falls in
    # the period, else zero. ``planned_amount`` and ``source`` can be older.
    recurring_minimum: Decimal


class ForecastSuggestionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_start: datetime.date
    currency_scope: CurrencyScope
    plan_id: Optional[int] = None
    # None: the period has no plan yet. An active plan gets no suggestions.
    plan_status: Optional[Literal["draft", "active"]] = None
    suggestions: list[ForecastSuggestionRow]
    existing: list[ExistingForecastRow]
