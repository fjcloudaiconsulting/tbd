"""TBD-490: tags are not writable on a manual balance adjustment, tags included.

The single REST PUT and the agent's ``transactions_replace_tags`` both refuse it;
a bulk update carrying tags refuses it too (``test_bulk_tools.py``).
"""
from __future__ import annotations

from sqlalchemy import func, select, update

from app.models.tag import Tag, TransactionTag
from app.models.transaction import Transaction
from tests.agent.test_actions import _invoke, _refused, engine, factory, w  # noqa: F401


async def test_replace_tags_refuses_a_manual_adjustment(factory, w):  # noqa: F811
    """FENCE. Wrong implementation: a preview that offers a tag replace the
    route refuses at confirm, or that creates a missing tag row while staging.
    The refusal is the shared message, the 400 becomes ``invalid_arguments``,
    and no tag or link row is written."""
    a = w["A"]
    async with factory() as db:
        await db.execute(
            update(Transaction)
            .where(Transaction.id == a["tx"])
            .values(is_manual_adjustment=True)
        )
        await db.commit()

    err = await _refused(_invoke(
        factory, a["member"], "transactions_replace_tags",
        {"transaction_id": a["tx"], "tag_names": ["New Tag"]},
    ))
    assert err.code == "invalid_arguments"
    assert "Manual balance adjustments cannot be edited" in err.detail

    async with factory() as db:
        assert await db.scalar(
            select(func.count()).select_from(Tag).where(Tag.org_id == a["org"])
        ) == 0
        assert await db.scalar(select(func.count()).select_from(TransactionTag)) == 0


async def test_replace_tags_still_works_on_an_ordinary_row(factory, w):  # noqa: F811
    """Guard: the adjustment check does not refuse ordinary transactions."""
    a = w["A"]
    out = await _invoke(
        factory, a["member"], "transactions_replace_tags",
        {"transaction_id": a["tx"], "tag_names": ["Food"]},
    )
    assert [c["field"] for c in out["changes"]] == [
        "name", "name_normalized", "created_by_user_id", "transaction_id", "tag_id",
    ]
