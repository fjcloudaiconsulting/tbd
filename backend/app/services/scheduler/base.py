from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import Organization
from app.services.notification_service import DeferredEmail

OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
OUTCOME_NOOP = "noop"


@dataclass
class JobResult:
    outcome: str
    counts: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    # Sent by the runner after the job's session has closed (TBD-454). Only put
    # emails here whose in-app rows are committed. Out of the repr: addresses.
    emails: list[DeferredEmail] = field(default_factory=list, repr=False)

    @classmethod
    def noop(cls) -> "JobResult":
        return cls(outcome=OUTCOME_NOOP)

    @classmethod
    def ok(
        cls, counts: dict[str, Any] | None = None, *, emails: list[DeferredEmail] | None = None
    ) -> "JobResult":
        return cls(outcome=OUTCOME_SUCCESS, counts=counts or {}, emails=emails or [])

    @classmethod
    def failed(cls, error: str) -> "JobResult":
        return cls(outcome=OUTCOME_FAILURE, error=error)


@runtime_checkable
class ScheduledJob(Protocol):
    job_type: str
    setting_key: str

    async def is_due(self, db: AsyncSession, org: Organization, today: datetime.date) -> bool: ...
    async def run(self, db: AsyncSession, org: Organization, today: datetime.date) -> JobResult: ...
