"""TBD-670. Exercise both channels, refusal boundaries and stale confirmations."""
# ruff: noqa: F811  (imported pytest fixtures)
from decimal import Decimal

import pytest
from sqlalchemy import update

from app.agent import actions
from app.models import Transaction
from app.models.transaction import TransactionStatus
from tests.agent.test_actions import (  # noqa: F401
    AUTO,
    _confirm,
    _invoke,
    _refused,
    engine,
    factory,
    w,
)
from tests.agent.test_agent_honesty import (
    _bank_import,
    _bound_import,
    _reconcile,
    _series,
    _snap,
    honest_run,
    windows,  # noqa: F401
)


async def _proposal(factory, a, unbind):
    if unbind:
        await _bound_import(factory, a)
        return "transactions_unbind", {"transaction_id": a["bank"]}
    await _series(factory, a)
    await _bank_import(factory, a)
    return _reconcile(a)


@pytest.mark.parametrize("unbind", [False, True])
async def test_import_changes_require_the_users_browser(factory, w, unbind):
    a = w["A"]
    name, args = await _proposal(factory, a, unbind)
    err = await _refused(_invoke(factory, w["B"]["member"], name, args))
    assert err.code == "not_found"
    mcp = {**AUTO, "api_token_id": a["t1"]}
    proposed = await _invoke(factory, a["member"], name, args, **mcp)
    assert proposed["requires_browser_confirmation"]
    bind = next(c for c in proposed["changes"] if c["field"] == "bind_prev_amount")
    assert bind["currency"] == "EUR"
    assert bind["before" if unbind else "after"] == "9.99"
    action = proposed["action_id"]
    err = await _refused(_confirm(factory, a["member"], action, **mcp))
    assert err.code == "requires_browser_confirmation"
    assert (await _confirm(factory, a["member"], action))["status"] == "done"
    assert (await _refused(_confirm(factory, a["member"], action))).code == "action_already_decided"


async def test_match_settles_a_pending_hand_entry_without_a_bind(factory, w, windows):
    a = w["A"]
    await _bank_import(factory, a)
    async with factory() as db:
        entry = await db.get(Transaction, a["tx"])
        entry.status, entry.settled_date = TransactionStatus.PENDING, None
        await db.commit()
    args = {"import_id": a["batch"], "transitions": [
        {"transaction_id": a["bank"], "to_state": "matched", "match_with_transaction_id": a["tx"]},
    ]}
    changes = await honest_run(factory, windows, a["member"], "imports_reconcile", args, a["org"])
    assert {c["field"] for c in changes} == {
        "amount", "settled_date", "status", "linked_transaction_id", "reconciliation_state", "pending_count_delta",
    }
    err = await _refused(_invoke(factory, a["member"], "transactions_unbind", {"transaction_id": a["bank"]}))
    assert err.code == "invalid_arguments"


async def test_bad_last_transition_leaves_the_entire_batch_untouched(factory, w, monkeypatch):
    a = w["A"]
    await _series(factory, a)
    await _bank_import(factory, a)
    name, args = _reconcile(a)
    async with factory() as db:
        before = await _snap(await db.connection())
    for last, code in [
        ({"transaction_id": a["bank"], "to_state": "skipped"}, "conflict"),
        ({"transaction_id": w["B"]["tx"], "to_state": "accepted"}, "not_found"),
        ({"transaction_id": a["tx"], "to_state": "accepted"}, "invalid_arguments"),
    ]:
        invalid = dict(args, transitions=[*args["transitions"], last])
        assert (await _refused(_invoke(factory, a["member"], name, invalid))).code == code
    monkeypatch.setattr(actions, "MAX_PREVIEW_BYTES", 128)
    assert (await _refused(_invoke(factory, a["member"], name, args))).code == "payload_too_large"
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("unbind", [False, True])
async def test_changed_amount_invalidates_the_confirmation(factory, w, unbind):
    a = w["A"]
    name, args = await _proposal(factory, a, unbind)
    change = {"bind_prev_amount" if unbind else "amount": Decimal("12.34")}
    staged = await _invoke(factory, a["member"], name, args)
    if not unbind:
        desc = next(c for c in staged["changes"] if c["field"] == "description")
        assert desc["before"] == {"untrusted": "BANK LINE"}
        assert desc["after"] == {"untrusted": "Revised"}
    async with factory() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["bank"]).values(**change))
        await db.commit()
        before = await _snap(await db.connection())
    err = await _refused(_confirm(factory, a["member"], staged["action_id"]))
    assert err.code == "preview_stale"
    async with factory() as db:
        after = await _snap(await db.connection())
    for table in ("transactions", "accounts", "import_batches"):
        assert after[table] == before[table]


async def test_skipping_an_old_match_then_binding_its_target_is_atomic(factory, w, windows):
    a = w["A"]
    await _series(factory, a)
    await _bank_import(factory, a)
    async with factory() as db:
        (await db.get(Transaction, a["skip"])).linked_transaction_id = a["rec_next"]
        await db.commit()
    args = {"import_id": a["batch"], "transitions": [
        {"transaction_id": a["skip"], "to_state": "skipped"},
        {"transaction_id": a["bank"], "to_state": "matched", "match_with_transaction_id": a["rec_next"]},
    ]}
    changes = await honest_run(factory, windows, a["member"], "imports_reconcile", args, a["org"])
    assert any(c["field"] == "bound_bank_tx_id" and c["after"] == a["bank"] for c in changes)
