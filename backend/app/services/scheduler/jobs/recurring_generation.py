from __future__ import annotations

import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.recurring import RecurringTransaction
from app.models.user import Organization
from app.services.billing_service import current_cycle_window
from app.services.notification_service import DeferredEmail, dispatch_notification_to_org_members
from app.services.notification_templates import scheduler_recurring_generated
from app.services.recurring_filters import active_series_filter
from app.services.recurring_service import due_auto_settle_units, generate_due_transactions
from app.services.scheduler import org_settings
from app.services.scheduler.audit import record_run
from app.services.scheduler.base import JobResult
from app.models.notification import NotificationCategory


class RecurringGenerationJob:
    job_type = "recurring_generation"
    setting_key = org_settings.AUTOMATE_RECURRING_KEY

    async def is_due(self, db: AsyncSession, org: Organization, today: datetime.date) -> bool:
        # This predicate MUST match ``generate_due_transactions``' own row
        # selection. It has no walk of its own, but it decides whether the tick
        # wakes at all, so a looser predicate here means the job reports work
        # forever: an exhausted instalment series keeps ``is_active = True`` and
        # keeps a ``next_due_date <= period_end``, so a bare ``is_active`` test
        # would return True on every tick for the life of the org while
        # generation creates nothing (TBD-275).
        _, period_end = current_cycle_window(org.billing_cycle_day, today)
        found = (
            await db.execute(
                select(RecurringTransaction.id).where(
                    RecurringTransaction.org_id == org.id,
                    active_series_filter(),
                    RecurringTransaction.next_due_date <= period_end,
                ).limit(1)
            )
        ).first()
        if found is not None:
            return True
        # The run also settles the pending auto-settle rows that have come due.
        # Usually the cycle's first run has written every row by then, so this
        # is the only thing that wakes the job on the due date (TBD-927). Asks
        # the sweep's own selection, for the reason above. Do not keep the rows:
        # ``run`` shares this session and must settle them as they are by then.
        return bool(await due_auto_settle_units(db, org.id, today, lock=False))

    async def run(self, db: AsyncSession, org: Organization, today: datetime.date) -> JobResult:
        # ONE TICK, ONE CLOCK (TBD-284). ``today`` is resolved once per tick by
        # the runner and handed to both ``is_due`` and ``run``; it MUST be
        # threaded through here. Omitting it lets the service re-read the wall
        # clock, so a tick spanning midnight can decide "there is work" for one
        # day and materialise the rows against the next -- a money row in the
        # wrong billing period. Same defect class as TBD-240 D6 and TBD-243.
        result = await generate_due_transactions(db, org.id, today)
        await db.commit()
        generated = int(result.get("generated", 0))
        settled = int(result.get("settled", 0))
        backfilled = int(result.get("backfilled", 0))
        counts = {
            "generated": generated, "settled": settled,
            "pending": int(result.get("pending", 0)), "backfilled": backfilled,
        }
        if generated == 0 and settled == 0:
            return JobResult.noop()
        audit_id = await record_run(job_type=self.job_type, outcome="success", org=org, detail=counts)
        title, body, link = scheduler_recurring_generated(
            generated=generated, settled=settled, backfilled=backfilled,
        )
        emails: list[DeferredEmail] = []
        await dispatch_notification_to_org_members(
            db, org_id=org.id, category=NotificationCategory.ORG_ACTIVITY,
            event_type=f"scheduler.{self.job_type}.success",
            title=title, body=body, link_url=link, audit_event_id=audit_id,
            defer_email_to=emails,
        )
        await db.commit()
        return JobResult.ok(counts, emails=emails)
