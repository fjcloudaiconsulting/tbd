"""``audit_events.request_id`` is resolved in one place, the audit builder (TBD-350).

A caller that says nothing gets the id of the current request. A caller that
says ``None`` means "no request", and that stays NULL even when an id is bound:
every explicit-None fence below binds one first, or it could not tell the two
apart.
"""
from __future__ import annotations

import ast
import datetime
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app import logs
from app.models import Base
from app.models.audit_event import AuditEvent
from app.models.user import Organization, Role, User
from app.services import superadmin_recovery_service
from app.services.audit_service import add_audit_event_to_session, record_audit_event
from app.services.scheduler import audit as scheduler_audit
from app.services.scheduler.jobs import platform_ai_catalog

APP = Path(__file__).resolve().parents[2] / "app"
BOUND = "rid-bound"


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _only_request_id(factory) -> str | None:
    async with factory() as db:
        (row,) = (await db.execute(select(AuditEvent))).scalars().all()
    return row.request_id


# ── the two entry points ─────────────────────────────────────────────────


async def _record(factory, **kwargs) -> None:
    await record_audit_event(factory, **kwargs)


async def _add(factory, **kwargs) -> None:
    async with factory() as db:
        add_audit_event_to_session(db, **kwargs)
        await db.commit()


@pytest.mark.parametrize("write", [_record, _add])
@pytest.mark.parametrize(
    ("bound", "passed", "expected"),
    [
        pytest.param(BOUND, {}, BOUND, id="ambient"),
        pytest.param(None, {}, None, id="no-context"),
        pytest.param(BOUND, {"request_id": None}, None, id="explicit-none"),
        pytest.param(BOUND, {"request_id": "rid-given"}, "rid-given", id="explicit-value"),
    ],
)
async def test_request_id_resolution(factory, write, bound, passed, expected):
    if bound:
        logs.bind(request_id=bound)
    await write(
        factory,
        event_type="tag.created",
        actor_user_id=None,
        actor_email="a@example.test",
        target_org_id=None,
        target_org_name=None,
        ip_address=None,
        outcome="success",
        **passed,
    )
    assert await _only_request_id(factory) == expected


# ── the callers that mean "no request" ───────────────────────────────────


async def _org(factory) -> Organization:
    async with factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org)
        await db.commit()
        return org


async def _run(factory):
    await scheduler_audit.record_run(
        job_type="billing_close", outcome="success", org=await _org(factory), detail={}
    )


async def _reminder(factory):
    await scheduler_audit.record_reminder(
        org=await _org(factory), period_start=datetime.date(2026, 1, 1), detail={}
    )


async def _cc_alert(factory):
    await scheduler_audit.record_cc_alert(
        org=await _org(factory),
        account_id=1,
        close_date=datetime.date(2026, 1, 1),
        event_type=scheduler_audit.CC_CLOSED_EVENT_TYPE,
        detail={},
    )


async def _catalog(factory):
    await platform_ai_catalog._audit(factory, "platform_ai.catalog.synced", "success", {})


async def _promote(factory, *, mfa: bool):
    org = await _org(factory)
    async with factory() as db:
        user = User(
            org_id=org.id, username="target", email="target@example.test", password_hash="x",
            role=Role.OWNER, is_active=True, email_verified=True, mfa_enabled=mfa,
        )
        db.add(user)
        await db.commit()
    await superadmin_recovery_service.promote_superadmin(
        factory, user_id=user.id, operator="ops-oncall", reason="INC-1", additional=False
    )


async def _promotion_granted(factory):
    await _promote(factory, mfa=True)


async def _promotion_refused(factory):
    with pytest.raises(superadmin_recovery_service.PromotionRefused):
        await _promote(factory, mfa=False)


@pytest.mark.parametrize(
    "write", [_run, _reminder, _cc_alert, _catalog, _promotion_granted, _promotion_refused]
)
async def test_rows_without_a_request_stay_null(factory, monkeypatch, write):
    monkeypatch.setattr(scheduler_audit, "async_session", factory)
    logs.bind(request_id=BOUND)
    await write(factory)
    assert await _only_request_id(factory) is None


# ── no second resolution point ───────────────────────────────────────────

# Hands its own ``request_id`` parameter on to the builder.
FORWARDS_ITS_PARAMETER = {"services/transaction_service.py"}


def test_callers_leave_request_id_to_the_builder():
    """A caller either says nothing or says ``None``. Reading the id at the call
    site is the copy this ticket removed from 26 routers."""
    entry_points = {"record_audit_event", "add_audit_event_to_session"}
    calls = 0
    offenders = []
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            if ast.unparse(node.func).rsplit(".", 1)[-1] not in entry_points:
                continue
            calls += 1
            for kw in node.keywords:
                if kw.arg == "request_id" and ast.unparse(kw.value) != "None":
                    if rel not in FORWARDS_ITS_PARAMETER:
                        offenders.append(f"{rel}:{node.lineno}")
    assert calls > 100, "the scan no longer finds the audit call sites"
    assert offenders == []
