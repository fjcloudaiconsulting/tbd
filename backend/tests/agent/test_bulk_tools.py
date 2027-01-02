"""TBD-671: what the multi-row transaction tools refuse, and that a confirm is
all or nothing. That a preview tells the truth is ``test_agent_honesty``'s
(the ``batch-`` and ``bulk-`` scenarios).
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import event, func, select, update

from app.agent import bulk_tools
from app.agent.sensitive_tools import MONEY
from app.models import Account
from app.models.audit_event import AuditEvent
from app.models.category_rule import CategoryRule
from app.models.tag import Tag, TransactionTag
from app.models.transaction import Transaction, TransactionStatus
from app.services import tag_service, transaction_batch_service, transaction_service
from app.services.exceptions import ConflictError, ValidationError
from tests.agent.test_actions import (  # noqa: F401  (fixtures)
    MCP, P_START, _confirm, _invoke, _refused, _rows, engine, factory, w,
)
from tests.agent.test_agent_honesty import (  # noqa: F401  (fixtures)
    BEFORE, DAY, _add, _batch_rows, _bulk, _done_preview, _ids, _income_category, _mixed_rows, _savings, _seq,
    _series, _snap, _summary, _three_tagged_rows, _transfer_leg, _tx_row, honest_run, windows,
)

BATCH, BULK = "transactions_batch_create", "transactions_bulk_update"


async def _tables(f) -> dict:
    """Every row a tool could write: the action's own row, its audit and the
    call meter aside."""
    async with f() as db:
        snap = await _snap(await db.connection())
    return {t: rows for t, rows in snap.items()
            if t not in ("agent_pending_actions", "audit_events", "usage_counters")}


async def _set(f, model, id_, **values):
    async with f() as db:
        await db.execute(update(model).where(model.id == id_).values(**values))
        await db.commit()


# ── refusals: the whole call, naming the rows ─────────────────────────────

async def _import_match(f, a):
    """``tx`` points at another row that does not point back: a match."""
    [other] = await _ids(f, _tx_row(a))
    await _set(f, Transaction, a["tx"], linked_transaction_id=other)


async def _bound(f, a):
    await _set(f, Transaction, a["tx"], bind_prev_status=TransactionStatus.PENDING)


async def _adjustment(f, a):
    await _set(f, Transaction, a["tx"], is_manual_adjustment=True)


async def _five_tags(f, a):
    tags = await _ids(f, *(Tag(org_id=a["org"], name=f"t{k}", name_normalized=f"t{k}") for k in range(5)))
    await _add(f, *(TransactionTag(transaction_id=a["tx"], tag_id=t) for t in tags))


async def _nothing(f, a):
    return None


BULK_REFUSALS = {
    "transfer-leg": (_transfer_leg, "@tx", {"category_id": "@c2"}, bulk_tools.LINKED),
    "import-match": (_import_match, "@tx", {"tags": ["Food"]}, bulk_tools.LINKED),
    "adjustment": (_adjustment, "@tx", {"category_id": "@c2"}, "Manual balance adjustments cannot be edited"),
    "adjustment-tags": (_adjustment, "@tx", {"tags": ["Food"]}, "Manual balance adjustments cannot be edited"),
    "bound-to-a-bank-row": (_bound, "@tx", {"date": BEFORE}, "bound to a bank row"),
    "series-category": (_series, "@rec_next", {"category_id": "@c2"}, bulk_tools.SERIES),
    "series-account": (_seq(_series, _savings), "@rec_next", {"account_id": "@savings"}, bulk_tools.SERIES),
    "series-date": (_series, "@rec_next", {"date": BEFORE}, "date not applied to recurring occurrences"),
    "date-past-settlement": (_nothing, "@tx", {"date": (P_START + DAY).isoformat()}, "set the settlement date too"),
    "settled-before-its-date": (_nothing, "@tx", {"settled_date": BEFORE}, "settled_date must be on or after date"),
    "sixth-tag": (_five_tags, "@tx", {"tags": ["One More"]}, "at most 5 tags"),
}


@pytest.mark.parametrize("case", BULK_REFUSALS)
async def test_bulk_update_refuses_the_call_when_one_row_cannot_take_it(factory, w, case):  # noqa: F811
    """FENCE, one per refusal. Wrong implementations: staging a preview that
    leaves the row out silently, or one that only fails at confirm. Good rows
    sit on both sides of the bad one where it is not ``tx``, the oldest row
    (the tool goes in id order), so accepting one does not excuse the next."""
    a = w["A"]
    setup, bad, fields, reason = BULK_REFUSALS[case]
    # Takes every field of every case: pending, dated early, untagged, no series.
    good = {"date": P_START - 5 * DAY, "settled_date": None, "status": TransactionStatus.PENDING}
    [a["good"]] = await _ids(factory, _tx_row(a, **good))
    await setup(factory, a)
    [a["good2"]] = await _ids(factory, _tx_row(a, **good))
    assert bad == "@tx" or a["good"] < a[bad[1:]] < a["good2"]
    tool, args = _bulk("@good", bad, "@good2", **fields)(a)
    before = await _tables(factory)
    err = await _refused(_invoke(factory, a["member"], tool, args))
    assert err.code == "invalid_arguments"
    [refused] = err.data["refused"]
    assert reason in refused["reason"] and refused["ids"] == [a[bad[1:]]]
    assert str(a[bad[1:]]) in err.detail
    assert await _tables(factory) == before
    # The good rows alone are accepted, so the refusal above is about the bad one.
    assert (await _invoke(factory, a["member"], tool, {**args, "ids": [a["good"], a["good2"]]}))["changes"]


async def test_bulk_update_names_every_refused_row_by_reason(factory, w):  # noqa: F811
    a = w["A"]
    await _seq(_income_category, _transfer_leg)(factory, a)
    [income] = await _ids(factory, _tx_row(a, type="income", category_id=a["salary"]))
    async with factory() as db:
        legs = sorted((await db.scalars(select(Transaction.id).where(
            Transaction.org_id == a["org"], Transaction.linked_transaction_id.is_not(None)))).all())
    err = await _refused(_invoke(factory, a["member"], BULK, {"ids": [income, *legs], "category_id": a["c2"]}))
    assert {r["reason"]: r["ids"] for r in err.data["refused"]} == {
        bulk_tools.LINKED: legs, "Category type (expense) does not match transaction type (income)": [income],
    }


async def test_a_foreign_row_reads_as_a_missing_one(factory, w):  # noqa: F811
    """FENCE (org isolation). Wrong implementation: reading rows without the
    org, or telling a foreign id apart from one that does not exist."""
    a, b = w["A"], w["B"]
    before = await _tables(factory)
    for bad in (b["tx"], 999_999):
        err = await _refused(_invoke(factory, a["member"], BULK, {"ids": [a["tx"], bad], "category_id": a["c2"]}))
        assert (err.code, err.detail) == ("not_found", f"Transactions not found: {bad}")
    for fields in ({"account_id": b["acct"]}, {"category_id": b["c2"]}):
        err = await _refused(_invoke(factory, a["member"], BULK, {"ids": [a["tx"]], **fields}))
        assert err.code == "invalid_arguments"
    assert await _tables(factory) == before


async def test_batch_create_refuses_naming_every_bad_row(factory, w):  # noqa: F811
    """FENCE. Wrong implementation: REST's partial success, which would leave
    the bad rows out of a preview the person reads as the whole list."""
    a, b = w["A"], w["B"]
    await _seq(_savings, _income_category)(factory, a)
    tool, args = _batch_rows(a)
    rows = args["rows"]
    rows[1]["transaction"]["account_id"] = b["acct"]
    rows[3]["transaction"]["category_id"] = b["c1"]
    rows[4]["transaction"]["category_id"] = a["salary"]
    before = await _tables(factory)
    err = await _refused(_invoke(factory, a["member"], tool, args))
    assert err.code == "invalid_arguments"
    assert {r["reason"]: r["ids"] for r in err.data["refused"]} == {
        "Invalid account": [3], "Invalid category": [5],
        "Category type (income) does not match transaction type (expense)": [6],
    }
    assert await _tables(factory) == before


async def test_nothing_to_change_is_refused_and_an_unchanged_row_is_said(factory, w):  # noqa: F811
    a = w["A"]
    await _three_tagged_rows(factory, a)
    tool, args = _bulk("@food_tx", tags=["food"])(a)
    assert (await _refused(_invoke(factory, a["member"], tool, args))).code == "no_change"
    out = await _invoke(factory, a["member"], *_bulk("@food_tx", "@plain_tx", tags=["food"])(a))
    assert out["summary"] == "Change the tags of 1 transaction"
    assert "1 of the 2 transactions already have these values and stay as they are." in out["warnings"]
    done = await _confirm(factory, a["member"], out["action_id"])
    assert (done["result"]["requested_count"], done["result"]["updated_count"]) == (2, 1)


# ── what the person reads ─────────────────────────────────────────────────

async def test_bulk_preview_says_which_transaction_gets_a_new_tag(factory, w):  # noqa: F811
    """FENCE. Wrong implementations: a link to a new tag that names only the
    tag (the honesty fence exempts key columns of an insert), a tag inserted
    once per row, or a tag the row keeps shown as removed."""
    a = w["A"]
    await _three_tagged_rows(factory, a)
    out = await _invoke(factory, a["member"], *_bulk("@tx", "@food_tx", "@plain_tx", tags=["Food", "New Tag"])(a))
    created = [c["after"] for c in out["changes"] if (c["entity"], c["field"]) == ("tags", "name_normalized")]
    assert created == [{"untrusted": "new tag"}]
    links: dict = {}
    for c in out["changes"]:
        if c["entity"] == "transaction_tags":
            assert c["before"] is None
            links.setdefault(str(c["id"]), {})[c["field"]] = c["after"]
    to_new = [v["transaction_id"] for v in links.values() if v["tag_id"] == "new:1"]
    assert to_new == [a["tx"], a["food_tx"], a["plain_tx"]]
    assert len(links) == 5  # and Food onto the two rows without it
    assert out["context"]["description"] == {"untrusted": "SPOTIFY PREMIUM, LUNCH, RENT"}


async def test_bulk_preview_names_categories_and_caps_the_descriptions(factory, w):  # noqa: F811
    a = w["A"]
    # The oldest row already has the category: the names come from one that changes.
    ids = await _ids(factory, _tx_row(a, description="FIRST", category_id=a["c2"], status=TransactionStatus.PENDING),
                     *(_tx_row(a, description=f"SHOP {k}") for k in range(21)))
    out = await _invoke(factory, a["member"], BULK, {"ids": ids, "category_id": a["c2"], "status": "settled"})
    shown = ", ".join(f"SHOP {k}" for k in range(20))
    assert out["context"] == {
        "description": {"untrusted": f"{shown} and 2 more"},
        "account_names": {str(a["acct"]): {"untrusted": "Main A"}},
        "category_names": {str(a["c1"]): {"untrusted": "Food A"}, str(a["c2"]): {"untrusted": "Fun A"}},
        "from": {"category_name": {"untrusted": "Food A"}}, "to": {"category_name": {"untrusted": "Fun A"}},
    }
    # FIRST settles, so money moves, and the others teach rules.
    assert out["warnings"][:2] == [MONEY, bulk_tools.RULES]


async def test_a_large_recategorization_is_summarised_with_the_rules_it_teaches(
    factory, w, windows,  # noqa: F811
):
    """100 rows with 100 descriptions: past the preview cap both the rows and
    the rules they teach are counted, and the counts are what is written."""
    a = w["A"]
    ids = await _ids(factory, *(_tx_row(a, description=f"SHOP{chr(65 + k // 26)}{chr(65 + k % 26)}")
                                for k in range(100)))
    await honest_run(factory, windows, a["member"], BULK, {"ids": ids, "category_id": a["c2"]}, a["org"])
    pv = await _done_preview(factory)
    # The primary row stays listed in full.
    assert _summary(pv, "transactions", "update", "category_id")["count"] == 99
    assert _summary(pv, "category_rules", "update", "category_id")["count"] == 100


async def test_a_dozen_settled_rows_fit_one_batch(factory, w):  # noqa: F811
    """The tool's description promises about 12: longer descriptions than most
    banks write, each teaching its own rule."""
    a = w["A"]
    _, args = _batch_rows({**a, "savings": a["acct"], "salary": a["c1"]})
    row = args["rows"][0]["transaction"]
    rows = [{"row_number": k, "transaction": {**row, "description": f"{chr(65 + k)} supermarket purchase in town"}}
            for k in range(1, 13)]
    out = await _invoke(factory, a["member"], BATCH, {"rows": rows})
    assert "summaries" not in out and sum(c["field"] == "amount" for c in out["changes"]) == 12


@pytest.mark.parametrize("status", ["settled", "pending"])
async def test_a_batch_too_long_to_list_is_refused_not_summarised(factory, w, status):  # noqa: F811
    """FENCE. Wrong implementation: leaving the size to ``actions``, which
    counts new pending rows past the cap: the card then names 6 of the 20
    rows the confirm writes."""
    a = w["A"]
    _, args = _batch_rows({**a, "savings": a["acct"], "salary": a["c1"]})
    row = {**args["rows"][0]["transaction"], "status": status}
    rows = [{"row_number": k, "transaction": {**row, "description": f"Shop {k}"}} for k in range(1, 21)]
    before = await _tables(factory)
    err = await _refused(_invoke(factory, a["member"], BATCH, {"rows": rows}))
    assert (err.code, err.detail) == ("payload_too_large", bulk_tools.TOO_MANY)
    assert await _rows(factory) == []
    assert await _tables(factory) == before


# ── one transaction per confirm ───────────────────────────────────────────

@pytest.fixture
def savepoints(engine):  # noqa: F811
    @event.listens_for(engine.sync_engine, "savepoint")
    def _begin_first(conn, _name):
        # pysqlite opens no transaction before a SAVEPOINT, so its RELEASE
        # would commit, and these tests would be about the driver.
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")


def _fail_on(monkeypatch, module, name, nth, exc):
    """``module.name`` raises on its ``nth`` call, once the earlier rows ran."""
    real, calls = getattr(module, name), []

    async def flaky(*args, **kw):
        calls.append(1)
        if len(calls) == nth:
            raise exc
        return await real(*args, **kw)

    monkeypatch.setattr(module, name, flaky)
    return calls


@pytest.mark.parametrize("module,name,nth,exc,code", [
    (transaction_service, "_create_transaction_no_commit", 5, ValidationError("Invalid account"), "invalid_arguments"),
    (transaction_service, "_create_transaction_no_commit", 5, RuntimeError("boom"), "internal"),
    (transaction_batch_service, "learn_from_choice", 5, RuntimeError("deadlock"), "internal"),
], ids=["a-row-is-refused", "a-row-crashes", "a-rule-is-not-learned"])
async def test_a_batch_that_fails_on_its_last_row_writes_nothing(
    factory, w, savepoints, monkeypatch, module, name, nth, exc, code,  # noqa: F811
):
    """FENCE. Wrong implementation: ``create_batch`` as REST runs it, which
    reports the failure and keeps the other rows."""
    a = w["A"]
    await _seq(_savings, _income_category)(factory, a)
    staged = await _invoke(factory, a["member"], *_batch_rows(a))
    before = await _tables(factory)
    calls = _fail_on(monkeypatch, module, name, nth, exc)
    assert (await _refused(_confirm(factory, a["member"], staged["action_id"]))).code == code
    assert len(calls) == nth
    assert await _tables(factory) == before


@pytest.mark.parametrize("module,name,nth,exc,code", [
    (transaction_service, "update_transaction", 6, ConflictError("changed"), "conflict"),
    # Rules: tx, same_acct, on_savings, expected, bare; the rejected row teaches none.
    (transaction_service, "learn_from_choice", 5, RuntimeError("deadlock"), "internal"),
    (tag_service, "set_transaction_tags", 6, ConflictError("changed"), "conflict"),
], ids=["a-row-is-refused", "a-rule-is-not-learned", "a-tag-is-refused"])
async def test_a_bulk_update_that_fails_on_its_last_row_writes_nothing(
    factory, w, savepoints, monkeypatch, module, name, nth, exc, code,  # noqa: F811
):
    """FENCE. Wrong implementation: ``update_transaction`` committing row by
    row, or a swallowed rule failure."""
    a = w["A"]
    await _mixed_rows(factory, a)
    staged = await _invoke(factory, a["member"], *_bulk(
        "@tx", "@same_acct", "@on_savings", "@expected", "@bare", "@rejected",
        status="settled", account_id="@savings", category_id="@c2", tags=["New Tag"])(a))
    before = await _tables(factory)
    calls = _fail_on(monkeypatch, module, name, nth, exc)
    assert (await _refused(_confirm(factory, a["member"], staged["action_id"]))).code == code
    assert len(calls) == nth
    assert await _tables(factory) == before


async def test_a_change_between_preview_and_confirm_is_shown_again(factory, w):  # noqa: F811
    a = w["A"]
    await _three_tagged_rows(factory, a)
    staged = await _invoke(factory, a["member"], *_bulk("@tx", "@plain_tx", tags=["New Tag"])(a))
    await _add(factory, Tag(org_id=a["org"], name="New Tag", name_normalized="new tag"))
    err = await _refused(_confirm(factory, a["member"], staged["action_id"]))
    assert err.code == "preview_stale"
    assert not any(c["entity"] == "tags" for c in err.data["changes"])  # attached now, not created


# ── the rest of the contract ──────────────────────────────────────────────

@pytest.mark.parametrize("tool", [BATCH, BULK])
async def test_only_the_person_confirms_it(factory, w, tool):  # noqa: F811
    a = w["A"]
    await _seq(_savings, _income_category)(factory, a)
    _, args = _batch_rows(a) if tool == BATCH else _bulk("@tx", category_id="@c2")(a)
    out = await _invoke(factory, a["member"], tool, args, api_token_id=a["t1"], **MCP)
    assert out["requires_browser_confirmation"] is True
    before = await _tables(factory)
    err = await _refused(_confirm(factory, a["member"], out["action_id"], api_token_id=a["t1"], **MCP))
    assert err.code == "requires_browser_confirmation"
    assert await _tables(factory) == before
    assert (await _confirm(factory, a["member"], out["action_id"]))["status"] == "done"


async def test_a_confirmed_batch_reports_and_audits_like_rest(factory, w):  # noqa: F811
    a = w["A"]
    await _seq(_savings, _income_category)(factory, a)
    staged = await _invoke(factory, a["member"], *_batch_rows(a))
    done = await _confirm(factory, a["member"], staged["action_id"])
    result = done["result"]
    assert (result["imported_count"], result["error_count"], result["errors"]) == (5, 0, [])
    assert [r["row_number"] for r in result["results"]] == [7, 3, 4, 5, 6]
    async with factory() as db:
        [audit] = (await db.scalars(select(AuditEvent).where(
            AuditEvent.event_type == "transactions.batch_create"))).all()
        assert (audit.actor_user_id, audit.target_org_id, audit.ip_address) == (a["member"], a["org"], None)
        assert audit.detail == {"row_count": 5, "imported_count": 5, "error_count": 0}
        # 1000.00 - 4.50 - 10.00, and 50.00 + 100.00: the pending rows move nothing.
        assert (await db.get(Account, a["acct"])).balance == Decimal("985.50")
        assert (await db.get(Account, a["savings"])).balance == Decimal("150.00")
        taught = await db.scalar(select(CategoryRule.category_id).where(
            CategoryRule.org_id == a["org"], CategoryRule.normalized_token == "COFFEE BAR"))
        assert taught == a["c2"]  # the later row's pick


async def test_a_bulk_tag_keeps_the_tags_a_row_has(factory, w):  # noqa: F811
    a = w["A"]
    await _three_tagged_rows(factory, a)
    staged = await _invoke(factory, a["member"], *_bulk("@tx", "@plain_tx", tags=["New Tag"])(a))
    done = await _confirm(factory, a["member"], staged["action_id"])
    assert done["result"] == {"requested_count": 2, "updated_count": 2, "skipped": [], "notes": []}
    async with factory() as db:
        rows = (await db.execute(select(TransactionTag.transaction_id, Tag.name_normalized).join(Tag))).all()
        assert await db.scalar(select(func.count()).select_from(Tag).where(Tag.name_normalized == "new tag")) == 1
    assert sorted(rows) == sorted([
        (a["tx"], "travel"), (a["tx"], "new tag"), (a["plain_tx"], "new tag"), (a["food_tx"], "food"),
    ])
