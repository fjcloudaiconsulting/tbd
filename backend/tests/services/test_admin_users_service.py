"""Service-layer coverage for ``admin_users_service.delete_user``.

Pinned behaviors:

- Happy path: deactivated user with attributable FK rows is deleted;
  invitations and import_batches keyed to them are removed; SET NULL
  FKs (audit_events.actor_user_id, tags.created_by_user_id, etc.)
  null out via the cascade.
- Preconditions: self-target, superadmin target, still-active target
  all raise ``ConflictError`` with the stable ``code`` so the router
  can return a structured payload.
- Not-found: deleting a non-existent user raises ``NotFoundError``.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.account import Account, AccountType
from app.models.audit_event import AuditEvent, AuditOutcome
from app.models.category import Category, CategoryType
from app.models.import_batch import ImportBatch, ImportBatchStatus, ImportSourceFormat
from app.models.invitation import Invitation
from app.models.report import Report, ReportVersion, ReportVisibility
from app.models.scenario import Scenario, ScenarioType
from app.models.tag import Tag
from app.models.transaction import Transaction, TransactionType
from app.models.user import Organization, Role, User
from app.security import hash_password
from app.services import admin_users_service
from app.services.admin_users_service import (
    CODE_USER_IS_SELF,
    CODE_USER_IS_SUPERADMIN,
    CODE_USER_STILL_ACTIVE,
)
from app.services.exceptions import ConflictError, NotFoundError


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(Engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed(factory) -> dict:
    """One org. An active superadmin actor, an inactive deletable user,
    an active user, and a superadmin user living in the same org.
    """
    async with factory() as db:
        org = Organization(name="Acme", billing_cycle_day=1)
        db.add(org)
        await db.commit()

        actor = User(
            org_id=org.id, username="root", email="root@platform.io",
            password_hash=hash_password("pw"),
            role=Role.OWNER, is_superadmin=True, is_active=True,
            email_verified=True,
        )
        inactive = User(
            org_id=org.id, username="ghost", email="ghost@acme.io",
            password_hash=hash_password("pw"),
            role=Role.MEMBER, is_active=False, email_verified=True,
        )
        active = User(
            org_id=org.id, username="alice", email="alice@acme.io",
            password_hash=hash_password("pw"),
            role=Role.ADMIN, is_active=True, email_verified=True,
        )
        embedded_sa = User(
            org_id=org.id, username="sa2", email="sa2@acme.io",
            password_hash=hash_password("pw"),
            role=Role.ADMIN, is_superadmin=True, is_active=False,
            email_verified=True,
        )
        db.add_all([actor, inactive, active, embedded_sa])
        await db.commit()

        return {
            "org_id": org.id,
            "actor_id": actor.id,
            "inactive_id": inactive.id,
            "active_id": active.id,
            "embedded_sa_id": embedded_sa.id,
        }


@pytest.mark.asyncio
async def test_delete_user_happy_path(session_factory, log_lines):
    seed = await _seed(session_factory)

    # Plant FK references that should be cleaned up vs left alone.
    # ImportBatch is exercised by
    # ``test_delete_user_cleans_import_batches_and_nulls_transactions``
    # below, which plants the Account/Category scaffolding it needs.
    # Here we stick to FKs that don't require that scaffolding so the
    # happy-path fixture stays lean.
    async with session_factory() as db:
        import datetime as _dt

        # invitations.created_by — must be deleted before the user.
        inv = Invitation(
            org_id=seed["org_id"],
            email="invitee@acme.io",
            role=Role.MEMBER,
            created_by=seed["inactive_id"],
            expires_at=_dt.datetime(2030, 1, 1),
        )
        # audit_events.actor_user_id — SET NULL on delete (cascade).
        ev = AuditEvent(
            event_type="anything",
            actor_user_id=seed["inactive_id"],
            actor_email="ghost@acme.io",
            target_org_id=seed["org_id"],
            target_org_name="Acme",
            outcome=AuditOutcome.SUCCESS,
        )
        # tags.created_by_user_id — SET NULL on delete (cascade).
        tag = Tag(
            org_id=seed["org_id"],
            name="x",
            name_normalized="x",
            created_by_user_id=seed["inactive_id"],
        )
        db.add_all([inv, ev, tag])
        await db.commit()
        tag_id = tag.id
        ev_id = ev.id

    async with session_factory() as db:
        result = await admin_users_service.delete_user(
            db,
            target_user_id=seed["inactive_id"],
            actor_user_id=seed["actor_id"],
        )
        await db.commit()

    assert result["snapshot"]["id"] == seed["inactive_id"]
    assert result["snapshot"]["email"] == "ghost@acme.io"
    assert result["fk_cleanup_counts"]["invitations"] == 1
    # No ImportBatch planted in this case; count must be zero.
    assert result["fk_cleanup_counts"]["import_batches"] == 0

    lines = log_lines()
    deleted, = (line for line in lines if line["msg"] == "admin.user.delete")
    assert deleted["target_user_id"] == seed["inactive_id"]
    assert deleted["target_org_id"] == seed["org_id"]
    assert deleted["actor_user_id"] == seed["actor_id"]
    assert deleted["fk_cleanup_counts"] == result["fk_cleanup_counts"]
    assert "ghost@acme.io" not in json.dumps(lines)

    async with session_factory() as db:
        gone = await db.get(User, seed["inactive_id"])
        assert gone is None
        # Invitations keyed to the user are deleted.
        invs = (await db.execute(select(Invitation))).scalars().all()
        assert invs == []
        # SET NULL FKs: audit_event row survives, actor_user_id is None.
        ev_after = await db.get(AuditEvent, ev_id)
        assert ev_after is not None
        assert ev_after.actor_user_id is None
        assert ev_after.actor_email == "ghost@acme.io"
        # tags.created_by_user_id nulls out.
        tag_after = await db.get(Tag, tag_id)
        assert tag_after is not None
        assert tag_after.created_by_user_id is None


@pytest.mark.asyncio
async def test_delete_user_cleans_import_batches_and_nulls_transactions(
    session_factory,
):
    """Architect feedback on PR #303: ImportBatch was the second of the
    two FKs that ``delete_user`` cleans up by hand, but the original
    happy-path test left a comment claiming it was "covered elsewhere"
    when in fact it was not pinned by any test. Plant an ImportBatch
    authored by the target user + a Transaction linked to that batch
    via ``import_batch_id``, then assert:

      1. ``fk_cleanup_counts["import_batches"] == 1`` is reported.
      2. The ImportBatch row is gone after the delete.
      3. The linked Transaction survives with ``import_batch_id = None``
         (the FK is ``ON DELETE SET NULL``).
    """
    import datetime as _dt
    from decimal import Decimal

    seed = await _seed(session_factory)

    async with session_factory() as db:
        # Minimal Account/AccountType/Category scaffolding for the
        # Transaction. The seed helper keeps these out of the
        # service-test base fixture so SQLite-in-memory stays lean,
        # so we plant them here just for this case.
        atype = AccountType(
            org_id=seed["org_id"], name="Checking", slug="checking", is_system=True
        )
        db.add(atype)
        await db.flush()
        account = Account(
            org_id=seed["org_id"],
            account_type_id=atype.id,
            name="Test Account",
        )
        category = Category(
            org_id=seed["org_id"],
            name="Test Cat",
            slug="test-cat",
            type=CategoryType.EXPENSE,
        )
        db.add_all([account, category])
        await db.flush()
        batch = ImportBatch(
            org_id=seed["org_id"],
            account_id=account.id,
            source_format=ImportSourceFormat.CSV,
            file_name="test.csv",
            created_by_user_id=seed["inactive_id"],
            status=ImportBatchStatus.OPEN,
            row_count=1,
            accepted_count=1,
            pending_count=0,
        )
        db.add(batch)
        await db.flush()
        txn = Transaction(
            org_id=seed["org_id"],
            account_id=account.id,
            category_id=category.id,
            description="Imported row",
            amount=Decimal("12.34"),
            type=TransactionType.EXPENSE,
            date=_dt.date(2026, 5, 1),
            is_imported=True,
            import_batch_id=batch.id,
        )
        db.add(txn)
        await db.commit()
        batch_id = batch.id
        txn_id = txn.id

    async with session_factory() as db:
        result = await admin_users_service.delete_user(
            db,
            target_user_id=seed["inactive_id"],
            actor_user_id=seed["actor_id"],
        )
        await db.commit()

    assert result["fk_cleanup_counts"]["import_batches"] == 1
    assert result["fk_cleanup_counts"]["invitations"] == 0

    async with session_factory() as db:
        # Batch is gone.
        assert await db.get(ImportBatch, batch_id) is None
        # Transaction survives; the FK was nulled by ON DELETE SET NULL.
        txn_after = await db.get(Transaction, txn_id)
        assert txn_after is not None
        assert txn_after.import_batch_id is None
        # The other transaction columns are untouched.
        assert txn_after.amount == Decimal("12.34")
        assert txn_after.description == "Imported row"


@pytest.mark.asyncio
async def test_delete_user_handles_owned_reports(session_factory):
    """Deleting a user who owns reports must not trip the
    ``reports.owner_user_id`` ON DELETE RESTRICT FK.

    - A PRIVATE report authored by the deleted user (with its
      ``report_versions``) is hard-deleted (the version rows cascade).
    - An ORG-shared report authored by the deleted user is transferred
      to the org's active OWNER (the actor here).
    """
    seed = await _seed(session_factory)

    _LAYOUT = {"version": 1, "widgets": [{"id": "w1"}]}
    _FILTERS = {"date_range": {"kind": "relative", "preset": "last_30_days"}}

    async with session_factory() as db:
        private = Report(
            owner_user_id=seed["inactive_id"],
            org_id=seed["org_id"],
            visibility=ReportVisibility.PRIVATE,
            name="my private",
            layout_json=_LAYOUT,
            canvas_filters_json=_FILTERS,
        )
        shared = Report(
            owner_user_id=seed["inactive_id"],
            org_id=seed["org_id"],
            visibility=ReportVisibility.ORG,
            name="team shared",
            layout_json=_LAYOUT,
            canvas_filters_json=_FILTERS,
        )
        db.add_all([private, shared])
        await db.flush()
        # Each gets an is_original version + a non-original to prove the
        # cascade reaches the version rows for the deleted private report.
        db.add_all([
            ReportVersion(
                report_id=private.id, is_original=True,
                layout_json=_LAYOUT, canvas_filters_json=_FILTERS,
            ),
            ReportVersion(
                report_id=private.id, is_original=False,
                layout_json=_LAYOUT, canvas_filters_json=_FILTERS,
            ),
            ReportVersion(
                report_id=shared.id, is_original=True,
                layout_json=_LAYOUT, canvas_filters_json=_FILTERS,
            ),
        ])
        await db.commit()
        private_id = private.id
        shared_id = shared.id

    async with session_factory() as db:
        await admin_users_service.delete_user(
            db,
            target_user_id=seed["inactive_id"],
            actor_user_id=seed["actor_id"],
        )
        await db.commit()

    async with session_factory() as db:
        # The user delete succeeded — no RESTRICT FK error.
        assert await db.get(User, seed["inactive_id"]) is None

        # Private report and ALL its versions are gone.
        assert await db.get(Report, private_id) is None
        private_versions = (
            await db.execute(
                select(ReportVersion).where(
                    ReportVersion.report_id == private_id
                )
            )
        ).scalars().all()
        assert private_versions == []

        # Org-shared report survives, reassigned to the org's active owner.
        shared_after = await db.get(Report, shared_id)
        assert shared_after is not None
        assert shared_after.owner_user_id == seed["actor_id"]


@pytest.mark.asyncio
async def test_delete_user_transfers_their_plans_to_the_org_owner(session_factory):
    """TBD-601: a plan is org-shared, so it moves to the org's active OWNER
    instead of going down the ``scenarios.user_id`` CASCADE. A legacy
    scenario (no currency) is private to the deleted user and goes with them."""
    seed = await _seed(session_factory)
    async with session_factory() as db:
        plan, legacy = (
            Scenario(org_id=seed["org_id"], user_id=seed["inactive_id"], name=n,
                     scenario_type=ScenarioType.CUSTOM, params_json={}, currency=c)
            for n, c in (("Plan", "EUR"), ("Legacy", None))
        )
        db.add_all([plan, legacy])
        await db.commit()
        plan_id, legacy_id = plan.id, legacy.id

    async with session_factory() as db:
        result = await admin_users_service.delete_user(
            db, target_user_id=seed["inactive_id"], actor_user_id=seed["actor_id"],
        )
        await db.commit()

    assert result["fk_cleanup_counts"]["plans_transferred"] == 1
    async with session_factory() as db:
        assert (await db.get(Scenario, plan_id)).user_id == seed["actor_id"]
        assert await db.get(Scenario, legacy_id) is None


@pytest.mark.asyncio
async def test_delete_user_refuses_self_target(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ConflictError) as excinfo:
            await admin_users_service.delete_user(
                db,
                target_user_id=seed["actor_id"],
                actor_user_id=seed["actor_id"],
            )
    assert excinfo.value.code == CODE_USER_IS_SELF


@pytest.mark.asyncio
async def test_delete_user_refuses_active_target(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(ConflictError) as excinfo:
            await admin_users_service.delete_user(
                db,
                target_user_id=seed["active_id"],
                actor_user_id=seed["actor_id"],
            )
    assert excinfo.value.code == CODE_USER_STILL_ACTIVE


@pytest.mark.asyncio
async def test_delete_user_refuses_superadmin_target(session_factory):
    seed = await _seed(session_factory)
    # embedded_sa is inactive but a superadmin — the superadmin guard
    # must trip before the active guard, otherwise an inactive
    # superadmin would be deletable.
    async with session_factory() as db:
        with pytest.raises(ConflictError) as excinfo:
            await admin_users_service.delete_user(
                db,
                target_user_id=seed["embedded_sa_id"],
                actor_user_id=seed["actor_id"],
            )
    assert excinfo.value.code == CODE_USER_IS_SUPERADMIN


@pytest.mark.asyncio
async def test_delete_user_not_found(session_factory):
    seed = await _seed(session_factory)
    async with session_factory() as db:
        with pytest.raises(NotFoundError):
            await admin_users_service.delete_user(
                db,
                target_user_id=99999,
                actor_user_id=seed["actor_id"],
            )
