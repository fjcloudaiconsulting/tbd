"""Parts of the migrated MySQL schema that other tests would not notice changing: types, defaults, enum values and indexes.

Skipped unless ``PFV_RUN_MYSQL_TESTS=1`` (needs a MySQL at ``alembic upgrade head``). CI's migrations job sets it.
"""
import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings

pytestmark = pytest.mark.skipif(
    os.environ.get("PFV_RUN_MYSQL_TESTS") != "1",
    reason="MySQL-only migration test; set PFV_RUN_MYSQL_TESTS=1 to run.",
)


@pytest_asyncio.fixture
async def conn():
    # Its own engine: the app's pool would carry a connection into the next test's event loop.
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as c:
        yield c
    await engine.dispose()


@pytest.mark.parametrize("table, column, column_type, nullable, default", [
    ("accounts", "opening_balance", "decimal(12,2)", "NO", ...),
    ("accounts", "opening_balance_date", "date", "NO", ...),
    ("transactions", "import_batch_id", "int", "YES", None),
    ("transactions", "reconciliation_state", ..., "NO", "accepted"),
    ("transactions", "fitid", "varchar(255)", "YES", None),
    # Both alerts are opt-out.
    ("user_notification_preferences", "email_cc_statement", "tinyint(1)", "NO", "1"),
    ("user_notification_preferences", "in_app_cc_statement", "tinyint(1)", "NO", "1"),
])
async def test_column_shape(conn, table, column, column_type, nullable, default):
    """``...`` in the table above means not checked."""
    row = (await conn.execute(text(
        "SELECT COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
    ), {"t": table, "c": column})).one()
    assert column_type in (..., row.COLUMN_TYPE)
    assert row.IS_NULLABLE == nullable
    assert default in (..., row.COLUMN_DEFAULT)


async def test_notification_categories_were_widened_not_replaced(conn):
    column_type = (await conn.execute(text(
        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'notifications' AND COLUMN_NAME = 'category'"
    ))).scalar_one()
    for value in ("security", "account", "org_admin", "org_activity", "cc_statement"):
        assert f"'{value}'" in column_type


async def test_import_review_indexes_exist(conn):
    names = set((await conn.execute(text(
        "SELECT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'transactions'"
    ))).scalars())
    assert {"idx_transactions_import_batch_state", "idx_transactions_org_fitid"} <= names


async def test_seeded_plan_features_are_json_objects(conn):
    """A backfill that ran json.dumps first would store a JSON string, which reads back as text."""
    rows = (await conn.execute(text(
        "SELECT slug, JSON_TYPE(features) AS kind, JSON_KEYS(features) AS names, "
        "JSON_EXTRACT(features, '$.\"ai.autocategorize\"') AS autocategorize FROM plans"
    ))).all()
    assert len(rows) >= 2, "expected the Free and Pro seed plans"
    for row in rows:
        assert row.kind == "OBJECT", row.slug
        for key in ("ai.budget", "ai.forecast", "ai.smart_plan", "ai.autocategorize"):
            assert f'"{key}"' in row.names, row.slug
        assert row.autocategorize == "false", row.slug
