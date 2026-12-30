"""TBD-919: a budget suggestion can offer a period with no row yet.

``resolve_suggestion_period`` (the read side behind
``GET /api/v1/budgets/suggestion-base``) returns UNSAVED BillingPeriods in two
cases — the next period when no stub follows the open one, and the current
cycle when no period is open at all. The create side resolved an explicit
``period_start`` through ``resolve_period``'s strict lookup, so saving the
suggestion's own period 400ed with "Billing period not found".

``create_budget`` and ``create_budgets_bulk`` now run
``ensure_future_periods`` before ``resolve_period`` only when the named
period is one the stubs would add — the same materialisation
``create_budgets_from_forecast`` and ``copy_budgets_from_period`` already
did. Naming a saved period adds nothing else, naming a date that is no
period writes nothing before the refusal, and the no-period path still
creates nothing.
"""
from __future__ import annotations

import datetime

import pytest
from dateutil.relativedelta import relativedelta
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.main import conflict_handler, not_found_handler, validation_handler
from app.models.billing import BillingPeriod
from app.models.category import Category, CategoryType
from app.models.user import Organization, Role, User
from app.routers.budgets import router as budgets_router
from app.security import hash_password
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from tests.services.test_budget_draft import session_factory  # noqa: F401  (fixture)
from tests.test_planning_tool_toggles import _make_app

TODAY = datetime.date.today()
CUR = TODAY.replace(day=1)                      # first of this month (cycle_day = 1)
LAST = CUR - relativedelta(months=1)            # first of last month
STALE = CUR - relativedelta(months=2)           # first of the month before that
NEXT = CUR + relativedelta(months=1)            # first of next month
LAST_END = CUR - datetime.timedelta(days=1)


async def _seed_org(factory, periods: list[BillingPeriod]) -> dict:
    """One org (billing_cycle_day=1), one admin user, two master expense cats."""
    async with factory() as db:
        org = Organization(name="repro", billing_cycle_day=1)
        db.add(org)
        await db.flush()
        admin = User(
            org_id=org.id, username="repro-admin", email="a@example.com",
            password_hash=hash_password("pw-1234567"), role=Role.ADMIN,
            is_superadmin=False, is_active=True, email_verified=True,
        )
        groceries = Category(org_id=org.id, name="Groceries", slug="g", type=CategoryType.EXPENSE)
        rent = Category(org_id=org.id, name="Rent", slug="r", type=CategoryType.EXPENSE)
        db.add_all([admin, groceries, rent, *periods])
        await db.commit()
        return {
            "org_id": org.id, "admin_id": admin.id,
            "groceries": groceries.id, "rent": rent.id,
        }


def _client(factory, ids) -> TestClient:
    app = _make_app(factory, [budgets_router], ids["admin_id"])
    app.add_exception_handler(ValidationError, validation_handler)
    app.add_exception_handler(ConflictError, conflict_handler)
    app.add_exception_handler(NotFoundError, not_found_handler)
    return TestClient(app)


async def test_a_the_unsaved_next_period_a_suggestion_offers_is_saveable(session_factory):
    """Open period's cycle ended (stale open row, scheduler has not closed it)
    and no stub follows it: suggestion-base returns the planned, unsaved next
    period; the single and bulk creates save to it."""
    ids = await _seed_org(session_factory, [BillingPeriod(org_id=1, start_date=STALE)])
    planned_next = STALE + relativedelta(months=1)  # == LAST

    with _client(session_factory, ids) as client:
        res = client.get(f"/api/v1/budgets/suggestion-base?period_start={planned_next}")
        assert res.status_code == 200
        assert res.json()["period_start"] == planned_next.isoformat()

        res = client.post(
            "/api/v1/budgets", params={"period_start": str(planned_next)},
            json={"category_id": ids["groceries"], "amount": "100.00"},
        )
        assert res.status_code == 201, res.text
        assert res.json()["period_start"] == planned_next.isoformat()

        res = client.post("/api/v1/budgets/bulk", json={
            "period_start": str(planned_next),
            "items": [{"category_id": ids["rent"], "amount": "900.00"}],
        })
        assert res.status_code == 201, res.text
        assert [r["period_start"] for r in res.json()] == [planned_next.isoformat()]


async def test_b_naming_a_saved_period_adds_no_other_rows(session_factory):
    """An explicit period_start that already has a row — the open period, or
    an existing stub — must not run the stub machinery: both create paths add
    the budget and nothing else."""
    ids = await _seed_org(session_factory, [
        BillingPeriod(org_id=1, start_date=CUR),
        BillingPeriod(org_id=1, start_date=NEXT,
                      end_date=NEXT + relativedelta(months=1) - datetime.timedelta(days=1)),
    ])
    with _client(session_factory, ids) as client:
        res = client.post(
            "/api/v1/budgets", params={"period_start": str(CUR)},
            json={"category_id": ids["groceries"], "amount": "100.00"},
        )
        assert res.status_code == 201, res.text

        res = client.post("/api/v1/budgets/bulk", json={
            "period_start": str(NEXT),
            "items": [{"category_id": ids["rent"], "amount": "900.00"}],
        })
        assert res.status_code == 201, res.text

        async with session_factory() as db:
            count = await db.scalar(select(func.count()).select_from(BillingPeriod))
        assert count == 2  # the two seeded rows alone; no stubs were written


async def test_c_no_open_row_saves_to_the_current_cycle_the_suggestion_names(session_factory):
    """Every period is closed: suggestion-base returns the current-cycle start
    as an unsaved period; both create paths save to it."""
    ids = await _seed_org(session_factory, [
        BillingPeriod(org_id=1, start_date=LAST, end_date=LAST_END),
    ])
    with _client(session_factory, ids) as client:
        res = client.get("/api/v1/budgets/suggestion-base")
        assert res.status_code == 200
        assert res.json()["period_start"] == CUR.isoformat()  # unsaved row

        res = client.post(
            "/api/v1/budgets", params={"period_start": str(CUR)},
            json={"category_id": ids["groceries"], "amount": "100.00"},
        )
        assert res.status_code == 201, res.text
        assert res.json()["period_start"] == CUR.isoformat()

        res = client.post("/api/v1/budgets/bulk", json={
            "period_start": str(CUR),
            "items": [{"category_id": ids["rent"], "amount": "900.00"}],
        })
        assert res.status_code == 201, res.text
        assert [r["period_start"] for r in res.json()] == [CUR.isoformat()]


async def test_d_a_start_that_is_no_period_is_still_refused(session_factory):
    """Materialising stubs must not widen the accepted set: a period_start
    that is neither a saved row nor a planned stub is still a 400 — and a
    refused create writes no period rows."""
    ids = await _seed_org(session_factory, [BillingPeriod(org_id=1, start_date=STALE)])
    not_a_period = CUR + relativedelta(years=5)
    with _client(session_factory, ids) as client:
        res = client.post(
            "/api/v1/budgets", params={"period_start": str(not_a_period)},
            json={"category_id": ids["groceries"], "amount": "100.00"},
        )
        assert res.status_code == 400
        assert res.json()["detail"] == "Billing period not found"

        res = client.post("/api/v1/budgets/bulk", json={
            "period_start": str(not_a_period),
            "items": [{"category_id": ids["rent"], "amount": "900.00"}],
        })
        assert res.status_code == 400
        assert res.json()["detail"] == "Billing period not found"

        async with session_factory() as db:
            count = await db.scalar(select(func.count()).select_from(BillingPeriod))
        assert count == 1  # the seeded row alone; the refused creates wrote nothing


async def test_e_no_period_start_stays_side_effect_free(session_factory):
    """Omitting period_start still lands on the open period and creates no
    stub rows — the current-period path does not run ensure_future_periods."""
    ids = await _seed_org(session_factory, [BillingPeriod(org_id=1, start_date=CUR)])
    with _client(session_factory, ids) as client:
        for endpoint, json in (
            ("/api/v1/budgets", {"category_id": ids["groceries"], "amount": "100.00"}),
            ("/api/v1/budgets/bulk", {"items": [{"category_id": ids["rent"], "amount": "900.00"}]}),
        ):
            res = client.post(endpoint, json=json)
            assert res.status_code == 201, res.text
        async with session_factory() as db:
            count = await db.scalar(select(func.count()).select_from(BillingPeriod))
        assert count == 1  # the open row alone; no stubs were written
