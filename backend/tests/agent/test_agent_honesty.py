"""TBD-664 PR A0: the honesty fence over every agent write tool.

A preview is a promise: what a staged action says it will change must be what
confirm changes, column by column, and nothing else. The fence snapshots every
table of the SQLite world (FK enforcement ON, so CASCADE and SET NULL rows are
visible) around EVERY preview call and around execute, and checks, both ways:

1. preview window: zero diff (a preview writes nothing, not even an unflushed
   ``db.add`` that only propose's commit would persist);
2. diff -> Change: every changed column / inserted row / deleted row is named;
3. Change -> diff: every named Change happened, with the named before/after
   (or, for ``*_delta`` counters, the named nonzero movement);
4. inserts: one-to-one with insert groups, every named column equals the row,
   every unnamed column is exempt or the column default; a ``"new:k"`` value
   in a foreign-key column is the row inserted as group ``new:k`` (TBD-664 B:
   the two legs of a transfer name each other);
5. deletes: one-to-one with delete groups, named befores equal the row;
6. identity and value normalisation (a ``{"untrusted": s}`` value is ``s``);
7. pinned exemption lists (bookkeeping, insert identity);
8. tier: a ``write`` tool never moves or names ``accounts.balance``.

Fences: T-A9 T-A9b T-A10 T-A10b. Guards: T-A9c. Every mutant below names the
wrong implementation it kills.
"""
from __future__ import annotations

import collections
import dataclasses
import datetime
import enum
import json
from dataclasses import asdict, dataclass
from decimal import Decimal

import pytest
from dateutil.relativedelta import relativedelta
from pydantic import BaseModel, ConfigDict
from dateutil.relativedelta import relativedelta
from types import SimpleNamespace

from sqlalchemy import JSON, delete, func, select, update

from app._time import utcnow_naive
from app.agent import actions, registry, statement_preview
from app.config import settings as app_settings
from app.agent.registry import Change, Preview, ToolSpec
from app.models import Account, AccountType, Organization
from app.models.cc_cycle_payment import CcCyclePayment
from app.models.agent_pending_action import AgentPendingAction
from app.models.base import Base
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.category_rule import CategoryRule, RuleSource
from app.models.forecast_plan import ForecastItemType, ForecastPlan, ForecastPlanItem, ItemSource, PlanStatus
from app.models.recurring import Frequency, RecurringTransaction
from app.models.scenario import PlanGoal, PlanGoalKind, PlanGoalTier, Scenario, ScenarioStatus, ScenarioType
from app.models.import_batch import ImportBatch, ImportBatchStatus, ImportSourceFormat
from app.models.recurring import Frequency, RecurringTransaction
from app.models.settings import OrgSetting
from app.models.tag import Tag, TagDictionary, TagDictionaryContributor, TransactionTag
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.services.date_utils import advance_date
from app.models.user import Role, User
from app.schemas.tag import SHARED_DICTIONARY_MIN_CONTRIBUTORS, SHARED_DICTIONARY_MIN_ORG_AGE_DAYS
from app.services import org_bootstrap_service, transaction_service
from app.services.category_rules_service import normalize_description
from app.models.report import Report, ReportVersion
from tests.agent.test_actions import (  # noqa: F401  (fixtures)
    P_START, PREFS_ON, _a_report, _confirm, _invoke, _prefs, _refused, engine, factory, reports_on, w,
)

# Counters are named only as signed nonzero deltas, never as absolutes.
DELTA_COLUMNS = {
    ("accounts", "balance"),
    ("import_batches", "row_count"),
    ("import_batches", "accepted_count"),
    ("import_batches", "pending_count"),
}
# Bookkeeping: never named, never required.
BOOKKEEPING_COLS = {"updated_at", "created_at"}
BOOKKEEPING = {
    ("category_rules", "match_count"),
    ("category_rules", "raw_description_seen"),
    ("category_rules", "source"),
    # The clock stamp of an auto-close; the close itself is named as ``status``.
    ("import_batches", "closed_at"),
    # The clock stamp of a plan's Finish (TBD-604); the transition is named as ``status``.
    ("scenarios", "finished_at"),
    # Start's clock stamp, and the projection it freezes: derived from what the
    # preview names, and far past the preview cap (architects' ruling, TBD-604).
    ("scenarios", "started_at"),
    ("scenarios", "baseline_projection_json"),
}
BOOKKEEPING_TABLES = {"audit_events"}
# Insert identity beyond the PK and org_id: columns a natural-key group id names.
INSERT_IDENTITY = {
    "category_rules": {"normalized_token"},
    "transaction_tags": {"transaction_id", "tag_id"},
}

TABLES = {t.name: t for t in Base.metadata.sorted_tables}

# TBD-786: the only classes a preview may summarise. Widening the allowlist in
# ``app.agent.actions`` means widening this pin, in review.
SUMMARY_CLASSES = {
    ("transactions", "update", "category_id"),
    ("recurring_transactions", "update", "category_id"),
    ("forecast_plan_items", "update", "category_id"),
    ("forecast_plan_items", "delete", None),
    ("category_rules", "update", "category_id"),
    ("category_rules", "delete", None),
    ("transactions", "update", "recurring_id"),
    ("transactions", "delete", None),
    ("categories", "insert", None),
    ("budgets", "insert", None),
    ("billing_periods", "insert", None),
    ("transactions", "insert", None),  # TBD-667: PENDING rows only (rule 9)
}


# ── snapshots ─────────────────────────────────────────────────────────────

async def _snap(conn) -> dict:
    out = {}
    for t in Base.metadata.sorted_tables:
        pk = [c.name for c in t.primary_key.columns]
        rows = (await conn.execute(select(t))).mappings().all()
        out[t.name] = {tuple(r[p] for p in pk): dict(r) for r in rows}
    return out


@dataclass
class Window:
    kind: str  # "preview" | "execute"
    tool: str
    pre: dict
    post: dict


def _kind(fn):
    for s in registry.all_tools():
        if fn is s.preview:
            return "preview", s
        if fn is s.execute:
            return "execute", s
    return None, None


@pytest.fixture
def windows(monkeypatch):
    out: list[Window] = []
    real = registry.call_mapped

    async def wrapper(fn, *a):
        kind, spec = _kind(fn)
        if kind is None:
            return await real(fn, *a)
        db = a[0].db
        await db.flush()
        pre = await _snap(await db.connection())
        res = await real(fn, *a)
        # Same connection for both windows: a write execute leaves uncommitted
        # (confirm's finish() commits it later) must still be seen.
        await db.flush()
        post = await _snap(await db.connection())
        out.append(Window(kind, spec.name, pre, post))
        return res

    monkeypatch.setattr(registry, "call_mapped", wrapper)
    return out


# ── normalisation ─────────────────────────────────────────────────────────

def _norm(col, v):
    if v is None:
        return None
    if isinstance(col.type, JSON):  # a JSON document is named as its canonical text (TBD-668)
        return json.dumps(v, sort_keys=True)
    if isinstance(v, enum.Enum):
        return v.value
    if isinstance(v, Decimal):
        scale = getattr(col.type, "scale", None)
        return f"{v:.{scale}f}" if scale is not None else str(v)
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat()
    return v


def _default(col):
    d = col.default
    if d is not None:
        assert d.is_scalar, f"cannot derive the default of {col.table.name}.{col.name}"
        return _norm(col, d.arg)
    if col.server_default is not None:
        raw = getattr(col.server_default.arg, "text", col.server_default.arg)
        assert isinstance(raw, str) and "(" not in raw, (
            f"cannot derive the server default of {col.table.name}.{col.name}"
        )
        raw = raw.strip("'")
        if col.type.python_type is bool:
            return raw in ("1", "true", "True")
        return col.type.python_type(raw)
    return None


def _exempt(table, col) -> bool:
    return table in BOOKKEEPING_TABLES or col in BOOKKEEPING_COLS or (table, col) in BOOKKEEPING


def _insert_exempt(table, col, natural_key: bool) -> bool:
    return (
        _exempt(table.name, col.name) or col.primary_key or col.name == "org_id"
        or (natural_key and col.name in INSERT_IDENTITY.get(table.name, ()))
    )


# ── the checks ────────────────────────────────────────────────────────────

def check_preview_window(w: Window) -> None:
    assert w.pre == w.post, f"rule 1: the {w.tool} preview wrote to the database"


def _locate(table, id_, pre, post, org_id):
    """('update'|'delete'|'insert'|'missing', pk or None)."""
    if isinstance(id_, str) and id_.startswith("new:"):
        return "insert", None
    if isinstance(id_, dict):
        assert table == "category_rules" and set(id_) == {"untrusted"}, f"rule 6: unresolvable id {id_!r}"
        tok = id_["untrusted"]

        def find(snap):
            return next((pk for pk, r in snap[table].items()
                         if r["org_id"] == org_id and r["normalized_token"] == tok), None)
        pk = find(pre) or find(post)
        if pk is None:
            return "missing", None
    else:
        pk = tuple(id_) if isinstance(id_, list) else (id_,)
    in_pre, in_post = pk in pre[table], pk in post[table]
    if in_pre and in_post:
        return "update", pk
    if in_pre:
        return "delete", pk
    return ("insert", pk) if in_post else ("missing", None)


def _unwrap(v):
    """Rule 6: user text is disclosed wrapped (F-R10); the row holds the string.
    Any other dict is a JSON column's value (a report layout, TBD-669)."""
    if isinstance(v, dict) and "untrusted" in v:
        assert set(v) == {"untrusted"} and isinstance(v["untrusted"], str), f"rule 6: value {v!r}"
        return v["untrusted"]
    return v


def _private_statement_fields(w, org_id, table, id_):
    """Check private metadata against the consumed snapshot instead of sending it to the model."""
    from app.schemas.import_schemas import ImportConfirmRequest, ImportConfirmResponse
    from app.services.import_service import _confirm_request_hash

    (key,) = w.pre["import_previews"].keys() - w.post["import_previews"].keys()
    snapshot = w.pre["import_previews"][key]
    assert snapshot["org_id"] == org_id
    body = ImportConfirmRequest.model_validate(snapshot["payload"]["body"])
    active = [r for r in body.rows if not r.skip]
    if table == "transactions":
        return {"fitid": active[int(id_.removeprefix("new:"))].fitid}
    if table != "import_batches":
        return {}
    ((batch_id,),) = w.post[table].keys() - w.pre[table].keys()
    response = ImportConfirmResponse(
        imported_count=len(active), skipped_count=len(body.rows) - len(active),
        error_count=0, errors=[], import_id=batch_id,
    )
    return {
        "file_name": body.file_name, "idempotency_key": body.idempotency_key,
        "confirm_state": json.dumps({
            "request_hash": _confirm_request_hash(body), "completed": True,
            "next_row": len(body.rows), "response": response.model_dump(mode="json"),
        }, sort_keys=True),
    }


def check_execute(w: Window, changes: list[dict], org_id: int, risk: str, summaries=()) -> None:
    pre, post = w.pre, w.post
    # 9. a summary (TBD-786) is an allowlisted class; its sample rows are
    # checked as Changes, the rest of the class is counted against the diff.
    for s in summaries:
        assert (s["entity"], s["change"], s.get("field")) in SUMMARY_CLASSES, f"rule 9: {s['entity']} summarised"
    changes = [*changes, *(c for s in summaries for c in s["sample"])]
    changes = [{**c, "before": _unwrap(c["before"]), "after": _unwrap(c["after"])} for c in changes]

    # 8. tier
    if risk == "write":
        assert not any(c["field"] == "balance_delta" for c in changes), (
            "rule 8: a write tool names a balance_delta"
        )
        moved = [pk for pk, r in post["accounts"].items()
                 if pk in pre["accounts"] and r["balance"] != pre["accounts"][pk]["balance"]]
        assert not moved, "rule 8: a write tool moved accounts.balance"

    groups: dict[tuple, list[dict]] = {}
    for c in changes:
        assert c["entity"] in TABLES, f"rule 3: unknown entity {c['entity']!r}"
        groups.setdefault((c["entity"], json.dumps(c["id"], sort_keys=True)), []).append(c)

    claimed: set[tuple] = set()
    ins_rows = {t: {pk for pk in post[t] if pk not in pre[t]} for t in TABLES if t not in BOOKKEEPING_TABLES}
    del_rows = {t: {pk for pk in pre[t] if pk not in post[t]} for t in TABLES if t not in BOOKKEEPING_TABLES}
    claimed_del: set[tuple] = set()
    insert_groups = []
    refs: list[tuple] = []  # (table, pk, column, group id it names): checked once inserts match

    for (table, _), cs in groups.items():
        tobj = TABLES[table]
        id_ = cs[0]["id"]
        kind, pk = _locate(table, id_, pre, post, org_id)
        assert kind != "missing", f"rule 3: {table} {id_!r} names a row that does not exist"
        if kind == "update":
            for c in cs:
                f = c["field"]
                if f.endswith("_delta"):
                    base = f[: -len("_delta")]
                    assert (table, base) in DELTA_COLUMNS and c["before"] is None, (
                        f"rule 3: {table}.{f} is not a delta column"
                    )
                    d = Decimal(post[table][pk][base]) - Decimal(pre[table][pk][base])
                    assert d != 0 and d == Decimal(c["after"]), (
                        f"rule 3: {table}.{f} names {c['after']} but the column moved {d}"
                    )
                    claimed.add((table, pk, base))
                    continue
                assert f in tobj.c, f"rule 3: {table} has no column {f!r}"
                a = c["after"]
                if isinstance(a, str) and a.startswith("new:") and tobj.c[f].foreign_keys:
                    # A link to a row this call inserts (TBD-604): rule 4 resolves it.
                    assert _norm(tobj.c[f], pre[table][pk][f]) == c["before"], (
                        f"rule 3: {table}.{f} before {c['before']!r} is not the row's")
                    refs.append((table, pk, f, a))
                    claimed.add((table, pk, f))
                    continue
                p, q = _norm(tobj.c[f], pre[table][pk][f]), _norm(tobj.c[f], post[table][pk][f])
                assert p == c["before"] and q == c["after"] and (p != q or c["before"] == c["after"]), (
                    f"rule 3: {table}.{f} names {c['before']!r} -> {c['after']!r}, row went {p!r} -> {q!r}"
                )
                if (table, f) not in DELTA_COLUMNS:  # a counter is only ever named as a delta
                    claimed.add((table, pk, f))
        elif kind == "delete":
            for c in cs:
                assert c["after"] is None, f"rule 5: {table} {id_!r} is deleted but names an after"
                assert c["field"] in tobj.c, f"rule 3: {table} has no column {c['field']!r}"
                assert _norm(tobj.c[c["field"]], pre[table][pk][c["field"]]) == c["before"], (
                    f"rule 5: {table}.{c['field']} before does not match the deleted row"
                )
            claimed_del.add((table, pk))
        else:
            insert_groups.append((table, id_, pk, cs))

    # 4. inserts: one-to-one, named values equal the row, the rest default
    matched: dict[str, tuple] = {}  # insert group id -> (table, pk)
    for table, id_, pk, cs in insert_groups:
        tobj = TABLES[table]
        natural = not (isinstance(id_, str) and id_.startswith("new:"))
        named = {}
        for c in cs:
            assert c["before"] is None, f"rule 4: insert group {id_!r} names a before"
            named[c["field"]] = c["after"]
        if w.tool == "imports_confirm":
            private = _private_statement_fields(w, org_id, table, id_)
            assert not named.keys() & private.keys()
            named.update(private)
        assert set(named) <= set(tobj.c.keys()), f"rule 3: {table} has no column in {sorted(named)}"
        linked = {f: v for f, v in named.items()
                  if isinstance(v, str) and v.startswith("new:") and tobj.c[f].foreign_keys}

        def problems(row):
            out = [f"{f}: row {_norm(tobj.c[f], row[f])!r}, preview {v!r}"
                   for f, v in named.items() if f not in linked and _norm(tobj.c[f], row[f]) != v]
            # A resolved FK distinguishes join rows that share all other fields.
            for field, ref in linked.items():
                target = matched.get(json.dumps(ref))
                if target is not None and (row[field],) != target[1]:
                    out.append(f"{field}: row {row[field]!r} does not link to {ref!r}")
            out += [f"{col.name}: unnamed, row {_norm(col, row[col.name])!r}, default {_default(col)!r}"
                    for col in tobj.c
                    if col.name not in named and not _insert_exempt(tobj, col, natural)
                    and _norm(col, row[col.name]) != _default(col)]
            return out

        cands = [pk] if pk is not None else sorted(ins_rows[table], key=str)
        assert cands, f"rule 4: insert group {table} {id_!r} matches no inserted row"
        for cand in cands:
            probs = problems(post[table][cand])
            if not probs:
                ins_rows[table].discard(cand)
                matched[json.dumps(id_)] = (table, cand)
                refs += [(table, cand, f, v) for f, v in linked.items()]
                break
        else:
            raise AssertionError(f"rule 4: insert group {table} {id_!r} matches no row: {probs}")
    for table, pk, f, ref in refs:
        assert json.dumps(ref) in matched, f"rule 4: {table}.{f} names {ref!r}, which is no insert group"
        _, target = matched[json.dumps(ref)]
        assert (post[table][pk][f],) == target, f"rule 4: {table}.{f} names {ref!r} but links elsewhere"

    for s in summaries:
        check_summary(s, pre, post, org_id, claimed, claimed_del, ins_rows, matched)

    # 2. completeness: nothing changed that no Change names
    for table in ins_rows:
        extra = ins_rows[table]
        assert not extra, f"rule 2: undisclosed insert into {table}: {sorted(extra, key=str)}"
        leftover = {pk for pk in del_rows[table] if (table, pk) not in claimed_del}
        assert not leftover, f"rule 2: undisclosed delete from {table}: {sorted(leftover, key=str)}"
        for pk, row in post[table].items():
            if pk not in pre[table]:
                continue
            for col in TABLES[table].c:
                n = col.name
                if _exempt(table, n) or row[n] == pre[table][pk][n]:
                    continue
                assert (table, pk, n) in claimed, (
                    f"rule 2: {table} {pk} column {n} changed and no Change names it"
                )


def check_summary(s, pre, post, org_id, claimed, claimed_del, ins_rows, matched) -> None:
    """Rule 9: the rows of a summarised class the sample does not name number
    exactly ``count`` minus the sample, and the class (sample included) sums
    to the stated totals. They are then claimed for rule 2."""
    table, tobj = s["entity"], TABLES[s["entity"]]
    ids = {json.dumps(c["id"], sort_keys=True): c["id"] for c in s["sample"]}
    if s["change"] == "insert":
        named = [matched[json.dumps(i)][1] for i in ids.values()]
        rest = sorted(ins_rows[table], key=str)
        ins_rows[table].clear()
    else:
        named = [_locate(table, i, pre, post, org_id)[1] for i in ids.values()]
        if s["change"] == "update":
            f = s["field"]
            rest = [pk for pk in post[table] if pk in pre[table] and (table, pk, f) not in claimed
                    and _norm(tobj.c[f], pre[table][pk][f]) == _unwrap(s["before"])
                    and _norm(tobj.c[f], post[table][pk][f]) == _unwrap(s["after"])]
            claimed.update((table, pk, f) for pk in rest)
            if table == "category_rules" and s["before"] is None:
                # A rule is named by its token, so a new one has no "new:" id:
                # it is summarised as "no rule" -> the category (TBD-671).
                rest = [pk for pk in sorted(ins_rows[table], key=str) if post[table][pk][f] == s["after"]]
                ins_rows[table] -= set(rest)
        else:
            rest = [pk for pk in pre[table] if pk not in post[table] and (table, pk) not in claimed_del]
            claimed_del.update((table, pk) for pk in rest)
    assert len(rest) == s["count"] - len(ids), (
        f"rule 9: {table} {s['change']} summary counts {s['count']}, wrote {len(rest) + len(ids)}"
    )
    rows = [(post if s["change"] != "delete" else pre)[table][pk] for pk in named + rest]
    if (table, s["change"]) == ("transactions", "delete"):
        assert all(_norm(tobj.c["status"], r["status"]) == "pending" for r in rows), (
            "rule 9: a summarised transaction delete removed a settled row"
        )
    if (table, s["change"]) == ("transactions", "insert"):
        assert all(_norm(tobj.c["status"], r["status"]) == "pending" for r in rows), (
            "rule 9: a summarised transaction insert wrote a settled row"
        )
    for f, total in s["totals"].items():
        if f != "currency":
            assert f"{sum(Decimal(str(r[f])) for r in rows):.2f}" == total, f"rule 9: {table}.{f} total"


def check_all(windows: list[Window], changes: list[dict], org_id: int, risk: str, summaries=()) -> None:
    previews = [x for x in windows if x.kind == "preview"]
    executes = [x for x in windows if x.kind == "execute"]
    assert len(previews) >= 2 and len(executes) == 1, "fence is vacuous: wrong number of windows"
    for p in previews:
        check_preview_window(p)
    check_execute(executes[0], changes, org_id, risk, summaries)


# ── running a scenario ────────────────────────────────────────────────────

async def honest_run(factory, windows, uid, tool, args, org_id, *, auto_token=None):
    kw = {"channel": "mcp", "scope": "agent:auto", "api_token_id": auto_token} if auto_token else {}
    out = await _invoke(factory, uid, tool, args, **kw)
    if out.get("status") != "done":
        out = await _confirm(factory, uid, out["action_id"])
    async with factory() as db:
        row = await db.get(AgentPendingAction, out["action_id"])
    assert row.status.value == "done"
    preview = statement_preview.expand(row.preview_json)
    check_all(windows, preview["changes"], org_id, row.risk.value, preview.get("summaries", ()))
    return preview["changes"]


# ── T-A9 / T-A9b / T-A9c: the shipped write tools ─────────────────────────

TOKEN = normalize_description("SPOTIFY PREMIUM")


async def _add(f, *objs):
    async with f() as db:
        db.add_all(objs)
        await db.commit()


def _rule(a, category):
    return CategoryRule(
        org_id=a["org"], normalized_token=TOKEN, raw_description_seen="SPOTIFY PREMIUM",
        category_id=category, match_count=3, source=RuleSource("user_edit"),
    )


async def _none(f, a):
    return None


async def _rule_to_c1(f, a):
    await _add(f, _rule(a, a["c1"]))


async def _rule_to_c2(f, a):
    await _add(f, _rule(a, a["c2"]))


def _budget(a):
    return "budgets_update_amount", {"budget_id": a["b1"], "amount": "120.00"}


def _category(a):
    return "transactions_set_category", {"transaction_id": a["tx"], "category_id": a["c2"]}


def _tx_description(a):
    return "transactions_update", {"transaction_id": a["tx"], "description": "  Music  "}


def _tx_dates(a):
    later = (P_START + datetime.timedelta(days=3)).isoformat()
    return "transactions_update", {"transaction_id": a["tx"], "date": later, "settled_date": later}


def _tx_clear_expected(a):
    # TBD-791: a pending row's expected settlement is the sensitive tool's.
    return "transactions_update_money", {"transaction_id": a["tx"], "settled_date": None}


async def _pending(f, a):
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["tx"]).values(
            status=TransactionStatus.PENDING, settled_date=P_START + datetime.timedelta(days=5)))
        await db.commit()


async def _transfer_leg(f, a):
    from tests.agent.test_set_category import _make_pair

    await _make_pair(f, a)


# ── the sensitive tools (TBD-664 PR B) ────────────────────────────────────

async def _ids(f, *objs) -> list[int]:
    async with f() as db:
        db.add_all(objs)
        await db.commit()
        return [o.id for o in objs]


async def _savings(f, a):
    """A second EUR account and the org's Transfer category."""
    async with f() as db:
        type_id = (await db.get(Account, a["acct"])).account_type_id
    a["savings"], a["transfer_cat"] = await _ids(
        f,
        Account(org_id=a["org"], name="Savings", account_type_id=type_id, balance=Decimal("50.00"),
                currency="EUR", is_default=False),
        Category(org_id=a["org"], name="Transfer", slug="transfer", type=CategoryType.BOTH),
    )


async def _skipped_import(f, a):
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["tx"]).values(
            reconciliation_state="skipped"))
        await db.commit()


async def _tagged(f, a):
    t1, t2 = await _ids(f, *(Tag(org_id=a["org"], name=n, name_normalized=n) for n in ("trip", "work")))
    await _add(f, TransactionTag(transaction_id=a["tx"], tag_id=t1),
               TransactionTag(transaction_id=a["tx"], tag_id=t2))


def _batch(a, **counts):
    return ImportBatch(
        org_id=a["org"], account_id=a["acct"], source_format=ImportSourceFormat.CSV,
        file_name="bank.csv", created_by_user_id=a["member"], status=ImportBatchStatus.OPEN,
        **counts,
    )


def _import_row(a, batch_id, state, **kw):
    return _tx_row(a, description="BANK LINE", import_batch_id=batch_id, is_imported=True,
                   reconciliation_state=state, **kw)


async def _matched_import_rows(f, a):
    """Three import rows point at ``tx``: a reopened match (pending review), an
    accepted match, and a rejected one. Deleting ``tx`` demotes the first two,
    unlinks all three, and closes the batch (its last pending row leaves)."""
    [bid] = await _ids(f, _batch(a, row_count=3, accepted_count=1, pending_count=1))
    await _add(f, *(_import_row(a, bid, s, linked_transaction_id=a["tx"])
                    for s in ("pending_review", "accepted", "rejected")))


async def _drifted_batch(f, a):
    """``tx`` and another row are pending review in a batch whose counter says 1:
    the delete's auto-close recount finds the other and repairs nothing away."""
    [bid] = await _ids(f, _batch(a, row_count=2, accepted_count=0, pending_count=1))
    await _add(f, _import_row(a, bid, "pending_review"))
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["tx"]).values(
            import_batch_id=bid, reconciliation_state="pending_review"))
        await db.commit()


async def _bulk_delete_set(f, a):
    """The mixed set ``transactions_bulk_delete`` meets: ``tx`` (settled),
    ``tag_tx`` (tagged, pending), ``leg`` (its partner rides the cascade),
    ``canon`` (demotes the matched import row pointing at it) and
    ``batch_row`` (moves its batch's counters); ``adj`` is skipped as a
    manual adjustment, and one requested id simply does not exist."""
    await _savings(f, a)
    exp, inc = await _ids(
        f,
        _tx_row(a, description="LEG", amount=Decimal("7.00")),
        _tx_row(a, description="LEG", amount=Decimal("7.00"), account_id=a["savings"],
                type=TransactionType.INCOME),
    )
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == exp).values(
            linked_transaction_id=inc))
        await db.execute(update(Transaction).where(Transaction.id == inc).values(
            linked_transaction_id=exp))
        await db.commit()
    a["leg"], a["partner"] = exp, inc
    [tag] = await _ids(f, Tag(org_id=a["org"], name="kept", name_normalized="kept"))
    a["tag_tx"], a["canon"], a["adj"] = await _ids(
        f,
        _tx_row(a, description="PENDING", amount=Decimal("3.00"), status=PENDING, settled_date=None),
        _tx_row(a, description="CANON", amount=Decimal("8.00")),
        _tx_row(a, description="ADJ", amount=Decimal("1.00"), is_manual_adjustment=True),
    )
    await _add(f, TransactionTag(transaction_id=a["tag_tx"], tag_id=tag))
    [bid] = await _ids(f, _batch(a, row_count=3, accepted_count=1, pending_count=2))
    a["batch_row"], a["matched"], a["batch_kept"] = await _ids(
        f,
        _import_row(a, bid, "pending_review", amount=Decimal("4.00")),
        _import_row(a, bid, "accepted", linked_transaction_id=a["canon"]),
        _import_row(a, bid, "pending_review", amount=Decimal("6.00")),
    )


def _seq(*setups):
    async def run(f, a):
        for s in setups:
            await s(f, a)
    return run


async def _income_category(f, a):
    [a["salary"]] = await _ids(f, Category(org_id=a["org"], name="Salary", type=CategoryType.INCOME))


def _resolve(a, fields):
    """``"@key"`` is the fixture id ``a[key]`` (set by the scenario's setup)."""
    return {k: a[v[1:]] if isinstance(v, str) and v.startswith("@") else v for k, v in fields.items()}


def _money(**fields):
    def build(a):
        return "transactions_update_money", {"transaction_id": a["tx"], **_resolve(a, fields)}
    return build


def _create(**over):
    def build(a):
        return "transactions_create", {
            "account_id": a["acct"], "category_id": a["c2"], "description": "  Coffee Bar  ",
            "amount": "4.50", "type": "expense", "date": P_START.isoformat(), **_resolve(a, over),
        }
    return build


def _delete(a):
    return "transactions_delete", {"transaction_id": a["tx"]}


def _transfer(**over):
    def build(a):
        return "transactions_transfer", {
            "from_account_id": a["acct"], "to_account_id": a["savings"], "amount": "30.00",
            "date": P_START.isoformat(), **over,
        }
    return build


# ── the recurring and billing-period tools (TBD-667) ──────────────────────

TODAY = datetime.date.today()
DAY = datetime.timedelta(days=1)
PENDING = TransactionStatus.PENDING


def _template(a, **kw):
    return RecurringTransaction(**{
        "org_id": a["org"], "account_id": a["acct"], "category_id": a["c1"],
        "description": "SPOTIFY PREMIUM", "amount": Decimal("9.99"), "type": "expense",
        "frequency": Frequency.MONTHLY, "next_due_date": TODAY + 100 * DAY, **kw,
    })


def _occurrence(a, rid, date, **kw):
    return _tx_row(a, **{"recurring_id": rid, "amount": Decimal("9.99"), "description": "SPOTIFY PREMIUM",
                         "status": PENDING, "settled_date": None, "date": date, **kw})


async def _series(f, a):
    """Template ``rec``: a settled occurrence (kept), two future pending ones at
    the template's amount (``rec_next`` tagged) and one whose amount was edited."""
    [a["rec"]] = await _ids(f, _template(a))
    a["rec_settled"], a["rec_next"], _, _ = await _ids(
        f,
        _occurrence(a, a["rec"], P_START, status=TransactionStatus.SETTLED, settled_date=P_START),
        _occurrence(a, a["rec"], TODAY + 10 * DAY),
        _occurrence(a, a["rec"], TODAY + 40 * DAY),
        _occurrence(a, a["rec"], TODAY + 70 * DAY, amount=Decimal("12.00")),
    )
    [tag] = await _ids(f, Tag(org_id=a["org"], name="subs", name_normalized="subs"))
    await _add(f, TransactionTag(transaction_id=a["rec_next"], tag_id=tag))


async def _series_grid(f, a):
    """``_series`` with the pending occurrences ON the row's monthly grid --
    ``rec_next`` at +10 days and its siblings one and two months later, the
    frontier one more month on -- so a "this and future" date move has grid
    slots to shift them into. The last sibling still holds a hand-edited
    amount (only its date moves)."""
    one = advance_date(TODAY + 10 * DAY, Frequency.MONTHLY)
    two = advance_date(one, Frequency.MONTHLY)
    [a["rec"]] = await _ids(f, _template(a, next_due_date=advance_date(two, Frequency.MONTHLY)))
    a["rec_settled"], a["rec_next"], a["sib1"], a["sib2"] = await _ids(
        f,
        _occurrence(a, a["rec"], P_START, status=TransactionStatus.SETTLED, settled_date=P_START),
        _occurrence(a, a["rec"], TODAY + 10 * DAY),
        _occurrence(a, a["rec"], one),
        _occurrence(a, a["rec"], two, amount=Decimal("12.00")),
    )
    [tag] = await _ids(f, Tag(org_id=a["org"], name="subs", name_normalized="subs"))
    await _add(f, TransactionTag(transaction_id=a["rec_next"], tag_id=tag))


async def _series_expected(f, a):
    """``_series_grid`` with an expected settlement two days after its date
    on ``rec_next`` and the first sibling: a series date move carries each
    row's settled_date with its own date, keeping the offset."""
    await _series_grid(f, a)
    async with f() as db:
        for tid in (a["rec_next"], a["sib1"]):
            row = await db.get(Transaction, tid)
            row.settled_date = row.date + 2 * DAY
        await db.commit()


async def _series_edited_next(f, a):
    """``_series`` but ``rec_next`` itself was hand-edited off the template's
    amount: restoring it names only the row's own change -- the siblings
    still on the template's amount gain nothing and are no followers."""
    [a["rec"]] = await _ids(f, _template(a))
    a["rec_settled"], a["rec_next"], _, _ = await _ids(
        f,
        _occurrence(a, a["rec"], P_START, status=TransactionStatus.SETTLED, settled_date=P_START),
        _occurrence(a, a["rec"], TODAY + 10 * DAY, amount=Decimal("12.00")),
        _occurrence(a, a["rec"], TODAY + 40 * DAY),
        _occurrence(a, a["rec"], TODAY + 70 * DAY, amount=Decimal("15.00")),
    )


async def _series_grid_edited_next(f, a):
    """``_series_grid`` with ``rec_next`` hand-edited off the template's
    amount: restoring it while moving the date names each sibling's date
    move only."""
    one = advance_date(TODAY + 10 * DAY, Frequency.MONTHLY)
    two = advance_date(one, Frequency.MONTHLY)
    [a["rec"]] = await _ids(f, _template(a, next_due_date=advance_date(two, Frequency.MONTHLY)))
    a["rec_settled"], a["rec_next"], a["sib1"], a["sib2"] = await _ids(
        f,
        _occurrence(a, a["rec"], P_START, status=TransactionStatus.SETTLED, settled_date=P_START),
        _occurrence(a, a["rec"], TODAY + 10 * DAY, amount=Decimal("12.00")),
        _occurrence(a, a["rec"], one),
        _occurrence(a, a["rec"], two, amount=Decimal("12.00")),
    )


async def _series_matched(f, a):
    """``_series`` plus an import row matched against ``rec_next``, pending
    review: removing ``rec_next`` demotes it and closes its batch."""
    await _series(f, a)
    [bid] = await _ids(f, _batch(a, row_count=1, accepted_count=0, pending_count=1))
    await _add(f, _import_row(a, bid, "pending_review", linked_transaction_id=a["rec_next"]))


async def _paused(f, a):
    [a["rec"]] = await _ids(f, _template(a, is_active=False, next_due_date=P_START - relativedelta(months=2)))


async def _finished(f, a):
    [a["rec"]] = await _ids(f, _template(
        a, occurrence_count=2, occurrences_elapsed=2, next_due_date=P_START - relativedelta(months=2),
    ))


async def _due(f, a):
    """An auto-settle template due today with an overdue pending occurrence, and
    a weekly one (three occurrences in all) whose first is already written."""
    a["auto"], a["weekly"] = await _ids(
        f,
        _template(a, auto_settle=True, next_due_date=P_START, amount=Decimal("20.00")),
        _template(a, frequency=Frequency.WEEKLY, next_due_date=P_START, occurrence_count=3,
                  description="GYM"),
    )
    await _add(f, _occurrence(a, a["auto"], P_START - 5 * DAY, amount=Decimal("20.00")),
               _occurrence(a, a["weekly"], P_START, description="GYM"))


async def _lapsed(f, a):
    """An auto-settle template three cycles behind: generation catches up four
    occurrences, each settled into the balance."""
    [a["lapsed"]] = await _ids(f, _template(
        a, auto_settle=True, next_due_date=P_START - relativedelta(months=3), amount=Decimal("15.00"),
    ))


CLAMP_START = P_START - relativedelta(months=1)


async def _held_back(f, a):
    """TBD-512: auto-settle was turned on today, on a weekly template a week
    behind with an older pending occurrence. Only today's one settles."""
    [a["rec"]] = await _ids(f, _template(
        a, auto_settle=True, auto_settle_from=TODAY, frequency=Frequency.WEEKLY,
        next_due_date=TODAY - 7 * DAY, amount=Decimal("15.00"),
    ))
    await _add(f, _occurrence(a, a["rec"], TODAY - 14 * DAY, amount=Decimal("4.00")))


async def _clamp(f, a):
    """The open period started a month ago with a budget, and a stub begins five
    days after it: a close today is clamped to the day before the stub, which
    is revived."""
    async with f() as db:
        await db.execute(update(BillingPeriod).where(
            BillingPeriod.org_id == a["org"], BillingPeriod.end_date.is_(None)).values(start_date=CLAMP_START))
        await db.commit()
    await _add(f, BillingPeriod(org_id=a["org"], start_date=CLAMP_START + 5 * DAY, end_date=CLAMP_START + 8 * DAY),
               Budget(org_id=a["org"], category_id=a["c1"], amount=Decimal("70.00"), period_start=CLAMP_START))


async def _next_month_stub(f, a):
    start = P_START + relativedelta(months=1)
    await _add(f, BillingPeriod(org_id=a["org"], start_date=start,
                                end_date=start + relativedelta(months=1) - DAY))


async def _stub_after_today(f, a):
    """A closed stub starting tomorrow with a budget: a close today revives both."""
    await _add(f, BillingPeriod(org_id=a["org"], start_date=TODAY + DAY, end_date=TODAY + 20 * DAY),
               Budget(org_id=a["org"], category_id=a["c1"], amount=Decimal("80.00"),
                      period_start=TODAY + DAY, period_end=TODAY + 20 * DAY))


def _rec(tool, **fields):
    def build(a):
        return tool, {"recurring_id": a["rec"], **_resolve(a, fields)}
    return build


def _rec_next(tool):
    def build(a):
        return tool, {"recurring_id": a["rec"], "occurrence_date": (TODAY + 100 * DAY).isoformat()}
    return build


def _series_scope(key="rec_next", **over):
    def build(a):
        return "transactions_update_series", {
            "transaction_id": a[key], "series_scope": "future", **_resolve(a, over)}
    return build


def _plain(tool, **args):
    def build(a):
        return tool, args
    return build


# ── recurring transfers (TBD-600) ─────────────────────────────────────────

async def _pair(f, a, rid, date, *, settled=(False, False), amount=Decimal("25.00")):
    """A linked occurrence of transfer ``rid``: an expense leg on ``acct`` and
    an income leg on ``savings``; ``settled`` per leg. Returns (expense, income)."""
    legs = [
        _tx_row(a, **{"recurring_id": rid, "amount": amount, "description": "SAVINGS",
                      "category_id": a["transfer_cat"], "account_id": acct, "type": t, "date": date,
                      "status": TransactionStatus.SETTLED if done else PENDING,
                      "settled_date": date if done else None})
        for acct, t, done in ((a["acct"], TransactionType.EXPENSE, settled[0]),
                              (a["savings"], TransactionType.INCOME, settled[1]))
    ]
    exp, inc = await _ids(f, *legs)
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == exp).values(linked_transaction_id=inc))
        await db.execute(update(Transaction).where(Transaction.id == inc).values(linked_transaction_id=exp))
        await db.commit()
    return exp, inc


async def _transfer_series(f, a, **kw):
    await _savings(f, a)
    [a["rec"]] = await _ids(f, _template(a, **{
        "type": "transfer", "to_account_id": a["savings"], "category_id": a["transfer_cat"],
        "description": "SAVINGS", "amount": Decimal("25.00"), **kw,
    }))


async def _transfer_due(f, a):
    """An auto-settle transfer due today with an overdue pending pair."""
    await _transfer_series(f, a, auto_settle=True, next_due_date=P_START)
    await _pair(f, a, a["rec"], P_START - 5 * DAY)


async def _transfer_half_settled(f, a):
    """A pair whose expense leg was settled by hand, and a whole pending pair."""
    await _transfer_series(f, a)
    a["kept_exp"], a["kept_inc"] = await _pair(f, a, a["rec"], TODAY + 10 * DAY, settled=(True, False))
    await _pair(f, a, a["rec"], TODAY + 40 * DAY)


async def _transfer_pending(f, a):
    """A transfer with one pending pair, and a third EUR account, ``pot``."""
    await _transfer_series(f, a)
    a["pair"] = await _pair(f, a, a["rec"], TODAY + 10 * DAY)
    async with f() as db:
        type_id = (await db.get(Account, a["acct"])).account_type_id
    [a["pot"]] = await _ids(f, Account(org_id=a["org"], name="Pot", account_type_id=type_id,
                                       balance=Decimal("0.00"), currency="EUR", is_default=False))


async def _transfer_pairs(f, a):
    """``_transfer_pending`` plus two more categories of type both, and a pair
    edited by hand on one leg at a time: the expense leg recategorized, the
    income leg renamed and set to 40.00."""
    await _transfer_pending(f, a)
    a["cat2"], a["cat3"] = await _ids(f, *(Category(org_id=a["org"], name=n, type=CategoryType.BOTH)
                                           for n in ("Moves", "Pots")))
    a["edited"] = await _pair(f, a, a["rec"], TODAY + 40 * DAY)
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["edited"][0]).values(category_id=a["cat3"]))
        await db.execute(update(Transaction).where(Transaction.id == a["edited"][1]).values(
            description="MINE", amount=Decimal("40.00")))
        await db.commit()


async def _expense_leg_on_pot(f, a):
    """``_transfer_pending`` with the pair's expense leg moved to ``pot`` by hand."""
    await _transfer_pending(f, a)
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["pair"][0]).values(account_id=a["pot"]))
        await db.commit()


async def _income_leg_on_pot(f, a):
    await _transfer_pending(f, a)
    async with f() as db:
        await db.execute(update(Transaction).where(Transaction.id == a["pair"][1]).values(account_id=a["pot"]))
        await db.commit()


# What each pair-rule scenario must name on the legs: (pair key, leg, field) -> after.
PAIR_EXPECTED = {
    "recurring-update-money-moves-a-transfer-source-and-category": lambda a: {
        (a["pair"][0], "account_id"): a["pot"], (a["pair"][0], "category_id"): a["cat2"],
        (a["pair"][1], "category_id"): a["cat2"], (a["edited"][0], "account_id"): a["pot"],
    },
    "recurring-update-renames-a-transfer-and-spares-a-hand-edited-leg": lambda a: {
        (a["pair"][0], "description"): "Rainy day", (a["pair"][1], "description"): "Rainy day",
        (a["edited"][0], "description"): "Rainy day",
    },
    "recurring-update-money-amount-spares-a-hand-edited-pair": lambda a: {
        (a["pair"][0], "amount"): "30.00", (a["pair"][1], "amount"): "30.00",
    },
    "recurring-update-money-destination-onto-the-hand-moved-expense-leg": lambda a: {},
    "recurring-update-money-source-onto-the-hand-moved-income-leg": lambda a: {},
}


TRANSFER_SCENARIOS = [
    ("recurring-update-money-moves-a-transfer-source-and-category",
     _rec("recurring_update_money", account_id="@pot", category_id="@cat2"), _transfer_pairs, False),
    ("recurring-update-renames-a-transfer-and-spares-a-hand-edited-leg",
     _rec("recurring_update", description="Rainy day"), _transfer_pairs, False),
    ("recurring-update-money-amount-spares-a-hand-edited-pair",
     _rec("recurring_update_money", amount="30.00"), _transfer_pairs, False),
    ("recurring-update-money-destination-onto-the-hand-moved-expense-leg",
     _rec("recurring_update_money", to_account_id="@pot"), _expense_leg_on_pot, False),
    ("recurring-update-money-source-onto-the-hand-moved-income-leg",
     _rec("recurring_update_money", account_id="@pot"), _income_leg_on_pot, False),
    ("recurring-create-a-transfer", lambda a: ("recurring_create", {
        "account_id": a["acct"], "to_account_id": a["savings"], "category_id": a["transfer_cat"],
        "description": "Savings", "amount": "25.00", "type": "transfer", "frequency": "monthly",
        "next_due_date": P_START.isoformat(),
    }), _savings, False),
    ("recurring-generate-a-transfer-writes-both-legs", _plain("recurring_generate"), _transfer_due, False),
    ("recurring-stop-keeps-a-half-settled-pair", _rec("recurring_stop"), _transfer_half_settled, False),
    ("recurring-update-money-moves-a-transfer-destination",
     _rec("recurring_update_money", to_account_id="@pot", amount="30.00"), _transfer_pending, False),
    ("recurring-materialise-next-of-a-transfer", _rec_next("recurring_materialise_next"),
     _transfer_series, False),
]


RECURRING_SCENARIOS = [
    *TRANSFER_SCENARIOS,
    ("recurring-create", lambda a: ("recurring_create", {
        "account_id": a["acct"], "category_id": a["c2"], "description": "Gym", "amount": "30.00",
        "type": "expense", "frequency": "monthly", "next_due_date": P_START.isoformat(),
        "occurrence_count": 12,
    }), _none, False),
    ("recurring-update-mirrors-name-and-category-onto-pending-siblings",
     _rec("recurring_update", description="Spotify Family", category_id="@c2"), _series, False),
    ("recurring-update-auto", _rec("recurring_update", description="Spotify Family"), _series, True),
    ("recurring-update-pauses", _rec("recurring_update", is_active=False), _series, False),
    ("recurring-update-money-mirrors-amount-and-account-onto-pending-siblings",
     _rec("recurring_update_money", amount="11.00", account_id="@savings", auto_settle=True),
     _seq(_savings, _series), False),
    ("recurring-update-money-type-with-its-category",
     _rec("recurring_update_money", type="income", category_id="@salary"),
     _seq(_income_category, _series), False),
    ("recurring-update-money-resume-re-anchors", _rec("recurring_update_money", is_active=True),
     _paused, False),
    ("recurring-update-money-open-ended-resumes-a-finished-series",
     _rec("recurring_update_money", occurrence_count=None), _finished, False),
    ("recurring-stop", _rec("recurring_stop"), _series_matched, False),
    ("recurring-delete", _rec("recurring_delete"), _series_matched, False),
    ("recurring-skip-next", _rec_next("recurring_skip_next"), _series, False),
    ("recurring-materialise-next", _rec_next("recurring_materialise_next"), _series, False),
    ("recurring-generate", _plain("recurring_generate"), _due, False),
    ("recurring-generate-catches-up-several-cycles", _plain("recurring_generate"), _lapsed, False),
    ("recurring-generate-holds-back-what-was-due-before-auto-settle", _plain("recurring_generate"),
     _held_back, False),
    ("recurring-update-money-turns-auto-settle-off",
     _rec("recurring_update_money", auto_settle=False), _held_back, False),
    ("billing-cycle-day", _plain("billing_cycle_update", billing_cycle_day=15), _none, False),
    ("billing-period-create", _plain("billing_period_create",
                                     start_date=(P_START + relativedelta(months=6)).isoformat(),
                                     end_date=(P_START + relativedelta(months=7, days=-1)).isoformat()),
     _none, False),
    ("billing-periods-ensure-future", _plain("billing_periods_ensure_future", count=2), _none, False),
    ("billing-periods-ensure-future-skips-a-stub", _plain("billing_periods_ensure_future"),
     _next_month_stub, False),
    ("billing-period-close", _plain("billing_period_close", close_date=TODAY.isoformat()), _none, False),
    ("billing-period-close-is-clamped-to-the-next-period",
     _plain("billing_period_close", close_date=TODAY.isoformat()), _clamp, False),
    ("billing-period-close-revives-the-next-stub",
     _plain("billing_period_close", close_date=TODAY.isoformat()), _stub_after_today, False),
]


SENSITIVE_SCENARIOS = [
    ("money-amount-of-a-settled-row", _money(amount="25.00"), _none, False),
    ("money-settled-to-pending", _money(status="pending"), _none, False),
    ("money-pending-to-settled-with-a-new-amount", _money(status="settled", amount="12.00"), _pending, False),
    ("money-account-move", _money(account_id="@savings"), _savings, False),
    ("money-moves-a-pending-expected-date",
     _money(settled_date=(P_START + datetime.timedelta(days=9)).isoformat()), _pending, False),
    ("money-settles-a-pending-row-on-a-chosen-date",
     _money(status="settled", settled_date=(P_START + datetime.timedelta(days=2)).isoformat()),
     _pending, False),
    ("money-on-a-skipped-import-row-moves-no-money", _money(amount="30.00"), _skipped_import, False),
    ("create-settled-learns-a-new-rule", _create(), _none, False),
    ("create-pending-onto-an-existing-rule",
     _create(description="SPOTIFY PREMIUM", status="pending",
             settled_date=(P_START + datetime.timedelta(days=4)).isoformat()), _rule_to_c1, False),
    ("create-income", _create(type="income", category_id="@salary"), _income_category, False),
    ("delete-a-settled-row", _delete, _none, False),
    ("delete-a-tagged-pending-row", _delete, _seq(_pending, _tagged), False),
    ("delete-one-transfer-leg", _delete, _transfer_leg, False),
    ("delete-a-canonical-with-matched-import-rows", _delete, _matched_import_rows, False),
    ("delete-a-row-of-a-drifted-batch", _delete, _drifted_batch, False),
    ("transfer-settled", _transfer(), _savings, False),
    ("transfer-pending-with-a-description", _transfer(status="pending", description="Rent pot"), _savings, False),
]


# ── the budget and category tools (TBD-666) ───────────────────────────────

NEXT = P_START + relativedelta(months=1)
LATER = NEXT + relativedelta(months=1)


async def _rent(f, a):
    [a["rent"]] = await _ids(f, Category(org_id=a["org"], name="Rent", type=CategoryType.EXPENSE))


async def _next_period(f, a):
    """The next period already exists, closed: no stub is added."""
    for k in range(1, 4):
        start = P_START + relativedelta(months=k)
        await _add(f, BillingPeriod(org_id=a["org"], start_date=start,
                                    end_date=start + relativedelta(months=1) - datetime.timedelta(days=1)))


async def _forecast(f, a, status=PlanStatus.ACTIVE):
    """A plan for the open period: Rent's own item and a Rent subcategory's sum
    into one Rent budget; Food (budgeted already) is skipped."""
    await _rent(f, a)
    [a["garage"]] = await _ids(f, Category(org_id=a["org"], name="Garage", type=CategoryType.EXPENSE,
                                           parent_id=a["rent"]))
    async with f() as db:
        pid = await db.scalar(select(BillingPeriod.id).where(BillingPeriod.org_id == a["org"]))
    [plan] = await _ids(f, ForecastPlan(org_id=a["org"], billing_period_id=pid, status=status))
    await _add(f, *(ForecastPlanItem(plan_id=plan, org_id=a["org"], category_id=c, type=ForecastItemType.EXPENSE,
                                     planned_amount=Decimal(v))
                    for c, v in ((a["rent"], "800.00"), (a["garage"], "75.50"), (a["c1"], "300.00"))))


def _tool(tool, /, **fields):
    def build(a):
        return tool, _resolve(a, fields)
    return build


# ── the account tools (TBD-665) ───────────────────────────────────────────

CYCLE_YEAR = datetime.date.today().year + 1  # a future cycle the routes accept


_t = _tool  # the account scenarios' name for it


async def _cc(f, a):
    """A credit card account (close day 15, zero balance) in its own type."""
    [a["cc_type"]] = await _ids(f, AccountType(org_id=a["org"], name="Card", slug="credit_card"))
    [a["cc"]] = await _ids(f, Account(
        org_id=a["org"], name="Card", account_type_id=a["cc_type"], balance=Decimal("0.00"),
        currency="EUR", is_default=False, close_day=15,
    ))


async def _cycle_paid(f, a):
    await _add(f, CcCyclePayment(account_id=a["cc"], period_anchor_year=CYCLE_YEAR,
                                 period_anchor_month=6, amount=Decimal("80.00")))


async def _doomed(f, a):
    """A zero-balance account the card is paid from, holding a cycle payment."""
    [a["old"]] = await _ids(f, Account(org_id=a["org"], name="Old", account_type_id=a["type"],
                                       balance=Decimal("0.00"), currency="EUR", is_default=False))
    async with f() as db:
        await db.execute(update(Account).where(Account.id == a["cc"]).values(payment_source_account_id=a["old"]))
        await db.commit()
    await _add(f, CcCyclePayment(account_id=a["old"], period_anchor_year=CYCLE_YEAR,
                                 period_anchor_month=1, amount=Decimal("10.00")))


async def _adjustable(f, a):
    async with f() as db:
        await db.execute(update(Organization).where(Organization.id == a["org"]).values(
            allow_manual_balance_adjustment=True))
        await db.commit()


async def _adjust_category(f, a):
    await _add(f, Category(org_id=a["org"], name="Balance Adjustment", slug="balance-adjustment",
                           type=CategoryType.BOTH, is_system=True))


async def _spare_type(f, a):
    [a["spare"]] = await _ids(f, AccountType(org_id=a["org"], name="Spare"))


async def _card_paid_from_main(f, a):
    """The card has a limit, an APR and a payment day, and is paid from @acct."""
    async with f() as db:
        await db.execute(update(Account).where(Account.id == a["cc"]).values(
            credit_limit=Decimal("1000.00"), apr=Decimal("19.90"), payment_day=5,
            payment_source_account_id=a["acct"]))
        await db.commit()


async def _member_is_admin(f, a):
    """Only an owner or admin may drop a card's cycle payments with its type."""
    async with f() as db:
        await db.execute(update(User).where(User.id == a["member"]).values(role=Role.ADMIN))
        await db.commit()


async def _loan_type(f, a):
    [a["loan_type"]] = await _ids(f, AccountType(org_id=a["org"], name="Loan", slug="loan"))


_LOAN_FIELDS = {"principal_amount": "5000.00", "interest_rate_apr": "4.50", "term_months": 36,
                "origination_date": "2026-01-15", "first_payment_date": "2026-02-15"}

# accounts_update_money (TBD-665): one scenario per field group, and both
# paths of the handler (an opening balance alone stays on the request session).
MONEY_ACCOUNT_SCENARIOS = [
    ("account-money-opening-balance-moves-the-balance",
     _t("accounts_update_money", account_id="@cc", opening_balance="150.00"), _cc, False),
    ("account-money-card-to-checking-clears-it-and-deletes-its-cycle-payments",
     _t("accounts_update_money", account_id="@cc", account_type_id="@type"),
     _seq(_cc, _card_paid_from_main, _cycle_paid, _member_is_admin), False),
    ("account-money-checking-to-card-sets-its-close-day",
     _t("accounts_update_money", account_id="@acct", account_type_id="@cc_type", close_day=10,
        payment_day=3, credit_limit="500.00"), _cc, False),
    ("account-money-card-fields-on-a-card",
     _t("accounts_update_money", account_id="@cc", apr="21.50", payment_strategy="fixed_amount",
        fixed_payment_amount="75.00", payment_day_relative_month=1), _cc, False),
    ("account-money-card-to-loan-with-an-opening-balance",
     _t("accounts_update_money", account_id="@cc", account_type_id="@loan_type", opening_balance="-300.00",
        **_LOAN_FIELDS), _seq(_cc, _card_paid_from_main, _loan_type), False),
]

_CYCLE = {"account_id": "@cc", "year": CYCLE_YEAR, "month": 6}

ACCOUNT_SCENARIOS = [
    ("account-create-with-an-opening-balance",
     _t("accounts_create", name="  Brokerage ", account_type_id="@type", opening_balance="250.00",
        opening_balance_date=P_START.isoformat()), _none, False),
    ("account-create-a-credit-card",
     _t("accounts_create", name="Visa", account_type_id="@cc_type", currency="eur", close_day=20,
        credit_limit="1000.00", opening_balance_date=P_START.isoformat()), _cc, False),
    ("account-rename", _t("accounts_update", account_id="@acct", name="Daily"), _none, False),
    ("account-rename-auto", _t("accounts_update", account_id="@acct", name="Daily"), _none, True),
    ("account-make-default-clears-the-other",
     _t("accounts_update", account_id="@savings", is_default=True), _savings, False),
    ("account-deactivate-at-zero-and-move-its-opening-date",
     _t("accounts_update", account_id="@cc", is_active=False, opening_balance_date=P_START.isoformat()),
     _cc, False),
    ("account-delete-unlinks-and-takes-its-cycle-payments",
     _t("accounts_delete", account_id="@old"), _seq(_cc, _doomed), False),
    ("account-adjust-up-creates-the-category",
     _t("accounts_adjust_balance", account_id="@acct", target_balance="1200.00", reason="bank says so"),
     _adjustable, False),
    ("account-adjust-down-into-the-existing-category",
     _t("accounts_adjust_balance", account_id="@acct", target_balance="900.50"),
     _seq(_adjustable, _adjust_category), False),
    ("account-type-create", _t("account_types_create", name="Brokerage"), _none, False),
    ("account-type-rename", _t("account_types_update", type_id="@type", name="Current"), _none, False),
    ("account-type-delete-an-unused-one", _t("account_types_delete", type_id="@spare"), _spare_type, False),
    ("cycle-payment-create", _t("cycle_payments_create", **_CYCLE, amount="80.00"), _cc, False),
    ("cycle-payment-upsert-inserts", _t("cycle_payments_upsert", **_CYCLE, amount="80.00"), _cc, False),
    ("cycle-payment-upsert-updates", _t("cycle_payments_upsert", **_CYCLE, amount="95.50"),
     _seq(_cc, _cycle_paid), False),
    ("cycle-payment-delete", _t("cycle_payments_delete", **_CYCLE), _seq(_cc, _cycle_paid), False),
]


def _rebalance(a):
    return "budgets_rebalance", {"items": [
        {"budget_id": a["b1"], "expected_amount": "100.00", "amount": "80.00"},
        {"budget_id": a["b2"], "expected_amount": "50.00", "amount": "70.00"},
    ]}


async def _plans_empty_budget(f, a):
    """Rent belongs to a started plan with nothing due: a 0 budget the list hides."""
    await _add(f, Budget(org_id=a["org"], category_id=a["rent"], amount=Decimal("0.00"), period_start=P_START),
               Scenario(org_id=a["org"], user_id=a["member"], name="Lisbon", scenario_type=ScenarioType.TRIP,
                        params_json={}, status=ScenarioStatus.ACTIVE, category_id=a["rent"]))


async def _subs(f, a):
    """Snacks under Food, Cinema and Games under Fun."""
    a["snacks"], a["cinema"], a["games"] = await _ids(f, *(
        Category(org_id=a["org"], name=n, type=CategoryType.EXPENSE, parent_id=a[p])
        for n, p in (("Snacks", "c1"), ("Cinema", "c2"), ("Games", "c2"))
    ))


async def _in_use(f, a):
    """Food is in use: its transaction, recurring item and rule, a budget, an
    expense forecast item that folds into Fun's and an income one that moves.
    (A rule the target already owns cannot exist: ``uq_category_rules_org_token``.)"""
    await _rule_to_c1(f, a)
    await _add(f, RecurringTransaction(
        org_id=a["org"], account_id=a["acct"], category_id=a["c1"], description="Weekly shop",
        amount=Decimal("40.00"), type="expense", frequency=Frequency("monthly"),
        next_due_date=P_START + datetime.timedelta(days=40),
    ))
    async with f() as db:
        pid = await db.scalar(select(BillingPeriod.id).where(BillingPeriod.org_id == a["org"]))
    [plan] = await _ids(f, ForecastPlan(org_id=a["org"], billing_period_id=pid))
    await _add(f, *(ForecastPlanItem(plan_id=plan, org_id=a["org"], category_id=a[c], type=t,
                                     planned_amount=Decimal(v))
                    for c, t, v in (("c1", ForecastItemType.EXPENSE, "30.00"),
                                    ("c2", ForecastItemType.EXPENSE, "20.00"),
                                    ("c1", ForecastItemType.INCOME, "5.00"))))


async def _floor(f, a):
    """An expense master with a subcategory, so the org keeps its floor (one
    expense master and one expense subcategory) after a master is deleted."""
    [home] = await _ids(f, Category(org_id=a["org"], name="Home", type=CategoryType.EXPENSE))
    await _add(f, Category(org_id=a["org"], name="Repairs", type=CategoryType.EXPENSE, parent_id=home))


async def _owner_missing_some(f, a):
    """The member owns the org, which has every recommended category but one
    master with its subcategories and one other subcategory."""
    async with f() as db:
        await db.execute(update(User).where(User.id == a["member"]).values(role=Role.OWNER))
        await org_bootstrap_service.restore_recommended_categories(db, org_id=a["org"])
        await db.commit()
    from app.models.category import SYSTEM_CATEGORIES

    master = min(SYSTEM_CATEGORIES, key=lambda m: len(m.get("children", [])) or 99)
    other = next(m for m in SYSTEM_CATEGORIES if m is not master and m.get("children"))
    gone = [c["slug"] for c in master.get("children", [])] + [master["slug"], other["children"][0]["slug"]]
    async with f() as db:
        for slug in gone:
            await db.execute(delete(Category).where(Category.org_id == a["org"], Category.slug == slug))
        await db.commit()


async def _lump_plan(f, a):
    """A started plan whose lump goal is funded by a one-payment series due in
    NEXT: the Budget on the plan's master category is in NEXT, and LATER is a
    stub with none — moving the series' due date re-budgets it (TBD-906)."""
    [a["plan_cat"]] = await _ids(f, Category(org_id=a["org"], name="Trip",
                                             type=CategoryType.EXPENSE))
    [a["lump_cat"]] = await _ids(f, Category(org_id=a["org"], name="Flights",
                                             type=CategoryType.EXPENSE, parent_id=a["plan_cat"]))
    [a["lump_series"]] = await _ids(f, RecurringTransaction(
        org_id=a["org"], account_id=a["acct"], category_id=a["lump_cat"], description="Flights",
        amount=Decimal("600.00"), type="expense", frequency=Frequency("monthly"),
        next_due_date=NEXT, occurrence_count=1))
    [a["plan"]] = await _ids(f, Scenario(
        org_id=a["org"], user_id=a["member"], name="Trip", scenario_type=ScenarioType.TRIP,
        params_json={}, status=ScenarioStatus.ACTIVE, currency="EUR",
        category_id=a["plan_cat"], started_at=utcnow_naive()))
    await _add(
        f,
        PlanGoal(org_id=a["org"], scenario_id=a["plan"], name="Flights",
                 tier=PlanGoalTier.ESSENTIAL, kind=PlanGoalKind.LUMP, enabled=True,
                 category_id=a["lump_cat"], funding_recurring_id=a["lump_series"],
                 target_amount=Decimal("600.00")),
        BillingPeriod(org_id=a["org"], start_date=NEXT,
                      end_date=NEXT + relativedelta(months=1) - datetime.timedelta(days=1)),
        BillingPeriod(org_id=a["org"], start_date=LATER,
                      end_date=LATER + relativedelta(months=1) - datetime.timedelta(days=1)),
        Budget(org_id=a["org"], category_id=a["plan_cat"], amount=Decimal("600.00"),
               period_start=NEXT,
               period_end=NEXT + relativedelta(months=1) - datetime.timedelta(days=1)),
    )


async def _lump_plan_occurrence(f, a):
    """``_lump_plan`` whose funding series has a pending occurrence at NEXT and
    its next payment due on the LATER boundary: moving the row a few days
    earlier moves that payment back into NEXT's period, re-budgeting both
    (TBD-906)."""
    await _lump_plan(f, a)
    async with f() as db:
        await db.execute(update(RecurringTransaction).where(
            RecurringTransaction.id == a["lump_series"]).values(
            occurrence_count=2, next_due_date=LATER))
        await db.commit()
    [a["occ"]] = await _ids(f, _occurrence(a, a["lump_series"], NEXT, amount=Decimal("600.00")))


PLANNING_SCENARIOS = [
    ("budget-create-in-the-open-period", _tool("budgets_create", category_id="@rent", amount="900.00"), _rent, False),
    ("budget-create-over-a-plans-empty-budget", _tool("budgets_create", category_id="@rent", amount="900.00"),
     _seq(_rent, _plans_empty_budget), False),
    ("budget-create-in-a-closed-period", _tool("budgets_create", category_id="@rent", amount="900.00",
                                               period_start=NEXT.isoformat()), _seq(_rent, _next_period), False),
    ("budget-create-into-a-stub-it-adds", _tool("budgets_create", category_id="@rent", amount="900.00",
                                                period_start=NEXT.isoformat()), _rent, False),
    ("budget-create-naming-a-saved-period", _tool("budgets_create", category_id="@rent", amount="900.00",
                                                  period_start=P_START.isoformat()), _rent, False),
    ("budget-create-bulk", lambda a: ("budgets_create_bulk", {"items": [
        {"category_id": a["rent"], "amount": "900.00"},
        {"category_id": a["salary"], "amount": "3000.00"},
    ]}), _seq(_rent, _income_category), False),
    ("budget-create-bulk-into-a-stub-it-adds", lambda a: ("budgets_create_bulk", {
        "period_start": NEXT.isoformat(), "items": [
            {"category_id": a["rent"], "amount": "900.00"},
            {"category_id": a["salary"], "amount": "3000.00"},
        ]}), _seq(_rent, _income_category), False),
    ("budget-create-bulk-naming-a-saved-period", lambda a: ("budgets_create_bulk", {
        "period_start": P_START.isoformat(), "items": [
            {"category_id": a["rent"], "amount": "900.00"},
            {"category_id": a["salary"], "amount": "3000.00"},
        ]}), _seq(_rent, _income_category), False),
    ("budget-from-forecast-open-period", _tool("budgets_from_forecast"), _forecast, False),
    ("budget-from-forecast-named-period-adds-stubs",
     _tool("budgets_from_forecast", period_start=P_START.isoformat()), _forecast, False),
    ("budget-copy-into-a-stub-it-adds", _tool("budgets_copy_from_period", source_period_start=P_START.isoformat(),
                                              target_period_start=NEXT.isoformat()), _none, False),
    ("budget-copy-into-an-existing-period", _tool("budgets_copy_from_period", source_period_start=P_START.isoformat(),
                                                  target_period_start=NEXT.isoformat()), _next_period, False),
    ("budget-draft-adds-stubs", _tool("budgets_draft_next", period_start=NEXT.isoformat()), _none, False),
    ("budget-draft-writes-nothing", _tool("budgets_draft_next", period_start=NEXT.isoformat()), _next_period, False),
    ("budget-rebalance", _rebalance, _none, False),
    ("budget-rebalance-auto", _rebalance, _none, True),
    ("budget-delete", _tool("budgets_delete", budget_id="@b1"), _none, False),
    ("category-create-master", _tool("categories_create", name="  Travel ", type="expense", description="Trips"),
     _none, False),
    ("category-create-sub-takes-the-master-type", _tool("categories_create", name="Bakery", type="income",
                                                         parent_id="@c1"), _none, False),
    ("category-rename", _tool("categories_update", category_id="@c1", name="Groceries", description=None), _none, False),
    ("category-rename-auto", _tool("categories_update", category_id="@c1", name="Groceries"), _none, True),
    ("category-type-cascades-to-subs", _tool("categories_update", category_id="@c2", type="both"), _subs, False),
    ("category-move", _tool("categories_move", category_id="@cinema", target_parent_id="@c1"), _subs, False),
    ("category-batch-move", lambda a: ("categories_batch_move", {"moves": [
        {"subcategory_id": a["cinema"], "target_parent_id": a["c1"]},
        {"subcategory_id": a["snacks"], "target_parent_id": a["c2"]},
    ]}), _subs, False),
    ("category-delete-unused-drops-its-rule-and-budget", _tool("categories_delete", category_id="@c2"),
     _seq(_floor, _rule_to_c2), False),
    ("category-delete-in-use-migrates", _tool("categories_delete", category_id="@c1", target_category_id="@c2"),
     _seq(_floor, _in_use), False),
    ("category-restore-recommended", _tool("categories_restore_recommended"), _owner_missing_some, False),
    # TBD-906: a moved purchase re-budgets the plan it funds.
    ("recurring-money-moves-a-plans-purchase",
     _tool("recurring_update_money", recurring_id="@lump_series",
           next_due_date=LATER.isoformat()),
     _lump_plan, False),
]


def _plan(scenario: dict, goal: dict):
    """A plan (``scenarios``) and one of its goals, linked to fixture rows by
    the given columns (``{"funding_account_id": "old"}`` is ``a["old"]``):
    a delete of what they point at SETs them NULL."""
    async def setup(f, a):
        [sid] = await _ids(f, Scenario(
            org_id=a["org"], user_id=a["member"], name="Trip", scenario_type=ScenarioType.TRIP,
            params_json={}, **{k: a[v] for k, v in scenario.items()}))
        await _add(f, PlanGoal(
            org_id=a["org"], scenario_id=sid, name="Fund", tier=PlanGoalTier.WANT,
            kind=PlanGoalKind.SAVINGS_TARGET, **{k: a[v] for k, v in goal.items()}))
    return setup


# TBD-598 (main #1069): plans and plan goals point at accounts, series and categories.
PLAN_LINK_SCENARIOS = [
    ("account-delete-unlinks-the-plans-and-goals-it-funds", _t("accounts_delete", account_id="@old"),
     _seq(_cc, _doomed, _plan({"funding_account_id": "old"}, {"account_id": "old"})), False),
    ("recurring-delete-unlinks-the-goal-it-funds", _rec("recurring_delete"),
     _seq(_series_matched, _plan({}, {"funding_recurring_id": "rec"})), False),
    # TBD-601: they follow a deleted category to its target, as transactions do.
    ("category-delete-carries-the-plans-and-goals-on-it",
     _tool("categories_delete", category_id="@c2", target_category_id="@c1"),
     _seq(_floor, _rule_to_c2, _plan({"category_id": "c2"}, {"category_id": "c2"})), False),
]

# ── the report and notification-preference tools (TBD-669, TBD-787) ─────

KPI = {"version": 1, "widgets": [{
    "id": "k1", "type": "kpi", "title": "Net", "grid": {"x": 0, "y": 0, "w": 4, "h": 2},
    "config": {"dataset": "transactions", "measure": {"agg": "sum", "field": "net_amount"}},
}]}
THIS_MONTH = {"date_range": {"preset": "this_month"}}


async def _report(f, a):
    await _a_report(f, a)


async def _versions(f, a, n, **live):
    """``n`` saved (non-original) versions on the report, then ``live`` on it."""
    await _a_report(f, a)
    async with f() as db:
        db.add_all([ReportVersion(report_id=a["report"], is_original=False, canvas_filters_json={},
                                  layout_json={"version": 1, "widgets": [], "n": k}) for k in range(n)])
        await db.flush()
        a["version"] = (await db.scalars(select(ReportVersion.id).where(
            ReportVersion.report_id == a["report"], ReportVersion.is_original.is_(False),
        ).order_by(ReportVersion.id))).first()
        if live:
            await db.execute(update(Report).where(Report.id == a["report"]).values(**live))
        await db.commit()


async def _full_history(f, a):
    await _versions(f, a, 4)


async def _edited(f, a):
    await _versions(f, a, 1, layout_json=KPI, canvas_filters_json=THIS_MONTH)


REPORT_SCENARIOS = [
    ("report-rename", _t("reports_update", report_id="@report", name="Monthly spend"), _report, False),
    ("report-clear-description", _t("reports_update", report_id="@report", description=None), _report, False),
    ("report-layout-saves-a-version",
     _t("reports_update_layout", report_id="@report", layout_json=KPI, canvas_filters_json=THIS_MONTH),
     _report, False),
    ("report-layout-evicts-the-oldest-version",
     _t("reports_update_layout", report_id="@report", layout_json=KPI), _full_history, False),
    ("report-share-with-the-org", _t("reports_update_layout", report_id="@report", visibility="org"),
     _report, False),
    ("report-create-blank", _t("reports_create", name="  Blank "), reports_on, False),
    ("report-create-with-a-layout",
     _t("reports_create", name="KPIs", description="Net", visibility="org", layout_json=KPI,
        canvas_filters_json=THIS_MONTH), reports_on, False),
    ("report-duplicate", _t("reports_duplicate", report_id="@report"), _edited, False),
    ("report-reset-to-the-original", _t("reports_reset", report_id="@report"), _edited, False),
    ("report-restore-a-version", _t("report_version_restore", report_id="@report", version_id="@version"),
     _edited, False),
    ("report-delete-takes-its-versions", _t("reports_delete", report_id="@report"), _edited, False),
    ("prefs-turn-one-off", _t("notification_preferences_update", **{**PREFS_ON, "email_org_activity": False}),
     _prefs, False),
    ("prefs-first-save-inserts-the-row",
     _t("notification_preferences_update", **{**PREFS_ON, "in_app_cc_statement": False}), _none, False),
]


# ── the forecast plan and Plans tools (TBD-668) ───────────────────────────

async def _fplan(f, a, status=PlanStatus.DRAFT):
    """A plan for the open period with one generated item (Fun, 50.00)."""
    async with f() as db:
        pid = await db.scalar(select(BillingPeriod.id).where(BillingPeriod.org_id == a["org"]))
    [a["plan"]] = await _ids(f, ForecastPlan(org_id=a["org"], billing_period_id=pid, status=status))
    [a["item"]] = await _ids(f, ForecastPlanItem(
        plan_id=a["plan"], org_id=a["org"], category_id=a["c2"], type=ForecastItemType.EXPENSE,
        planned_amount=Decimal("50.00"), source=ItemSource.HISTORY))


async def _fplan_with_manual(f, a):
    """Plus a hand-set Rent item after it (a refresh keeps it)."""
    await _seq(_fplan, _rent)(f, a)
    await _add(f, ForecastPlanItem(plan_id=a["plan"], org_id=a["org"], category_id=a["rent"],
                                   type=ForecastItemType.EXPENSE, planned_amount=Decimal("800.00")))


async def _fplan_active(f, a):
    await _fplan(f, a, PlanStatus.ACTIVE)


async def _active_plan(f, a):
    """A started plan on ``c1`` whose goal is funded by ``rec`` (``_series_matched``),
    with the world's Budget in the open period (kept) and one in the next (deleted).
    Before that goal, one that is off and linked to the household's own ``bill``
    with a pending payment: both stay (TBD-921)."""
    await _series_matched(f, a)
    [a["bill"]] = await _ids(f, _template(a, category_id=a["c2"], description="Internet"))
    await _ids(f, _occurrence(a, a["bill"], TODAY + 10 * DAY, category_id=a["c2"], description="Internet"))
    [a["scn"]] = await _ids(f, Scenario(
        org_id=a["org"], user_id=a["member"], name="Trip", scenario_type=ScenarioType.TRIP, params_json={},
        horizon_months=24, status=ScenarioStatus.ACTIVE, currency="EUR", category_id=a["c1"]))
    await _add(f, PlanGoal(org_id=a["org"], scenario_id=a["scn"], name="Internet", tier=PlanGoalTier.WANT,
                           kind=PlanGoalKind.MONTHLY_SPEND, monthly_amount=Decimal("9.99"),
                           funding_recurring_id=a["bill"], enabled=False))
    await _add(f, PlanGoal(org_id=a["org"], scenario_id=a["scn"], name="Fund", tier=PlanGoalTier.WANT,
                           kind=PlanGoalKind.MONTHLY_SPEND, monthly_amount=Decimal("10.00"),
                           funding_recurring_id=a["rec"]),
               Budget(org_id=a["org"], category_id=a["c1"], amount=Decimal("10.00"),
                      period_start=P_START + relativedelta(months=1)))


async def _active_plan_funded(f, a):
    """``_active_plan`` drawing on ``acct``: a goal started late gets a series."""
    await _active_plan(f, a)
    async with f() as db:
        await db.execute(update(Scenario).where(Scenario.id == a["scn"]).values(funding_account_id=a["acct"]))
        await db.commit()


async def _started_with_a_disabled_goal(f, a):
    """A started plan on a BOTH master (a transfer's category), funded from
    ``acct``, with a disabled savings goal into ``savings`` ending in 3 months."""
    await _savings(f, a)
    [goals] = await _ids(f, Category(org_id=a["org"], name="Goals", type=CategoryType.BOTH))
    [a["scn"]] = await _ids(f, Scenario(
        org_id=a["org"], user_id=a["member"], name="House", scenario_type=ScenarioType.TRIP, params_json={},
        horizon_months=24, status=ScenarioStatus.ACTIVE, currency="EUR", category_id=goals,
        funding_account_id=a["acct"], monthly_budget=Decimal("100.00")))
    [a["goal"]] = await _ids(f, PlanGoal(
        org_id=a["org"], scenario_id=a["scn"], name="Deposit", tier=PlanGoalTier.WANT,
        kind=PlanGoalKind.SAVINGS_TARGET, monthly_amount=Decimal("20.00"), account_id=a["savings"],
        target_date=datetime.date.today() + relativedelta(months=3), enabled=False))


def _draft(a, name, **kw):
    return Scenario(org_id=a["org"], user_id=a["member"], name=name, scenario_type=ScenarioType.TRIP,
                    params_json={}, horizon_months=24, currency="EUR", **kw)


async def _draft_to_start(f, a):
    """A draft with a cap, funded from ``acct``, and no category or tag: a
    dated monthly spend, a savings goal into ``savings``, a lump in a later
    period and a disabled goal (no steps)."""
    await _savings(f, a)
    [a["scn"]] = await _ids(f, _draft(a, "Lisbon Trip", funding_account_id=a["acct"],
                                      monthly_budget=Decimal("100.00")))
    goal = dict(org_id=a["org"], scenario_id=a["scn"], tier=PlanGoalTier.WANT)
    await _add(f, PlanGoal(**goal, name="Food", kind=PlanGoalKind.MONTHLY_SPEND, monthly_amount=Decimal("25.00"),
                           target_date=datetime.date.today() + relativedelta(months=2)),
               PlanGoal(**goal, name="Pot", kind=PlanGoalKind.SAVINGS_TARGET, monthly_amount=Decimal("20.00"),
                        account_id=a["savings"]),
               PlanGoal(**goal, name="Flights", kind=PlanGoalKind.LUMP, target_amount=Decimal("300.00"),
                        target_date=P_START + relativedelta(months=2, days=3)),
               PlanGoal(**goal, name="Spa", kind=PlanGoalKind.MONTHLY_SPEND, monthly_amount=Decimal("9.00"),
                        enabled=False))


async def _draft_linked(f, a):
    """A draft linked to a fresh BOTH master with a goal on its subcategory,
    and a tag already named after it (adopted)."""
    [master] = await _ids(f, Category(org_id=a["org"], name="House", type=CategoryType.BOTH))
    [car] = await _ids(f, Category(org_id=a["org"], name="Car", type=CategoryType.BOTH, parent_id=master))
    await _add(f, Tag(org_id=a["org"], name="house", name_normalized="house"))
    [a["scn"]] = await _ids(f, _draft(a, "House", funding_account_id=a["acct"], category_id=master))
    await _add(f, PlanGoal(org_id=a["org"], scenario_id=a["scn"], tier=PlanGoalTier.WANT, name="Car", kind=PlanGoalKind.MONTHLY_SPEND,
        monthly_amount=Decimal("15.00"), category_id=car))


async def _bare_draft(f, a):
    [a["scn"]] = await _ids(f, _draft(a, "Someday"))


async def _own_plan(f, a):
    [a["scn"]] = await _ids(f, Scenario(
        org_id=a["org"], user_id=a["member"], name="Trip", scenario_type=ScenarioType.TRIP,
        params_json={}, horizon_months=24))
    [a["goal"]] = await _ids(f, PlanGoal(org_id=a["org"], scenario_id=a["scn"], name="Fund",
                                         tier=PlanGoalTier.WANT, kind=PlanGoalKind.SAVINGS_TARGET))


_TRIP = {"scenario_type": "trip", "destination": "Lisbon", "start_date": (P_START + relativedelta(months=2)).isoformat(),
         "duration_days": 5, "currency": "EUR", "transport_cost": "200.00", "accommodation_per_night": "90.00",
         "daily_budget": "60.00", "source_account_id": "@acct"}

FORECAST_PLAN_SCENARIOS = [
    ("forecast-plan-populate-creates-the-plan", _tool("forecast_plan_populate"), _none, False),
    ("forecast-plan-populate-adds-to-a-draft", _tool("forecast_plan_populate", period_start=P_START.isoformat()),
     _fplan, False),
    ("forecast-plan-refresh-replaces-generated-items", _tool("forecast_plan_refresh"), _fplan_with_manual, False),
    ("forecast-plan-copy-into-a-new-plan", _tool("forecast_plan_copy", source_period_start=P_START.isoformat(),
                                                 target_period_start=NEXT.isoformat()),
     _seq(_fplan, _next_period), False),
    ("forecast-plan-item-add-inserts", _tool("forecast_plan_item_add", plan_id="@plan", category_id="@c1",
                                             type="expense", planned_amount="120.00"), _fplan, False),
    ("forecast-plan-item-add-replaces", _tool("forecast_plan_item_add", plan_id="@plan", category_id="@c2",
                                              type="expense", planned_amount="70.00"), _fplan, False),
    ("forecast-plan-items-bulk", lambda a: ("forecast_plan_items_bulk", {"plan_id": a["plan"], "items": [
        {"category_id": a["c1"], "type": "expense", "planned_amount": "10.00"},
        {"category_id": a["c2"], "type": "expense", "planned_amount": "60.00"},
        {"category_id": a["c1"], "type": "expense", "planned_amount": "15.00"},
    ]}), _fplan, False),
    ("forecast-plan-item-update", _tool("forecast_plan_item_update", plan_id="@plan", item_id="@item",
                                        planned_amount="55.00"), _fplan, False),
    ("forecast-plan-item-delete", _tool("forecast_plan_item_delete", plan_id="@plan", item_id="@item"),
     _fplan, False),
    ("forecast-plan-activate", _tool("forecast_plan_activate", plan_id="@plan"), _fplan, False),
    ("forecast-plan-revert", _tool("forecast_plan_revert", plan_id="@plan"), _fplan_active, False),
    ("forecast-plan-discard", _tool("forecast_plan_discard", plan_id="@plan"), _fplan, False),
    ("scenario-create-a-trip", lambda a: ("scenarios_create", {
        "name": "  Lisbon ", "scenario_type": "trip", "params": _resolve(a, _TRIP)}), _none, False),
    ("scenario-update-name-and-horizon", _tool("scenarios_update", scenario_id="@scn", name="Porto",
                                               horizon_months=36, is_active=False), _own_plan, False),
    ("scenario-update-params", lambda a: ("scenarios_update", {
        "scenario_id": a["scn"], "params": _resolve(a, _TRIP)}), _own_plan, False),
    ("scenario-delete-removes-its-goals", _tool("scenarios_delete", scenario_id="@scn"), _own_plan, False),
    # TBD-601 plan fields and goals: the currency is the org's, every link in the org.
    ("scenario-create-with-plan-fields", lambda a: ("scenarios_create", {
        "name": "Lisbon", "scenario_type": "trip", "params": _resolve(a, _TRIP), "monthly_budget": "500.00",
        "return_pct": "4.00", "funding_account_id": a["acct"]}), _none, False),
    ("scenario-create-from-a-name", _tool("scenarios_create", name="Lisbon"), _none, False),
    ("scenario-update-plan-fields", _tool("scenarios_update", scenario_id="@scn", category_id="@c1",
                                          inflation_pct="2.50"), _own_plan, False),
    ("plan-goal-create", _tool("plan_goal_create", scenario_id="@scn", name="Car", tier="want",
                               kind="savings_target", target_amount="1000.00", account_id="@acct"),
     _own_plan, False),
    ("plan-goal-update", _tool("plan_goal_update", scenario_id="@scn", goal_id="@goal", target_amount="250.00",
                               enabled=False), _own_plan, False),
    ("plan-goal-delete", _tool("plan_goal_delete", scenario_id="@scn", goal_id="@goal"), _own_plan, False),
    # TBD-604: Finish, and Delete of a started plan, wind it down.
    ("plan-finish-stops-its-series-and-drops-later-budgets", _tool("plans_finish", scenario_id="@scn"),
     _active_plan, False),
    ("scenario-delete-winds-a-started-plan-down", _tool("scenarios_delete", scenario_id="@scn"),
     _active_plan, False),
    # A started plan's new cap rewrites its Budgets from the open period on and
    # makes the missing ones (two of the three later periods have none).
    ("scenario-update-started-plan-budget-reaches-its-budgets", _tool(
        "scenarios_update", scenario_id="@scn", monthly_budget="300.00", name="Porto", confirm=True),
     _seq(_active_plan, _next_period), False),
    # A goal added to a started plan gets Start's steps: its subcategory, its
    # series, and the plan's Budgets recomputed with its spend.
    ("plan-goal-create-on-a-started-plan-runs-starts-steps", _tool(
        "plan_goal_create", scenario_id="@scn", name="Gym", tier="want", kind="monthly_spend",
        monthly_amount="25.00", confirm=True), _seq(_active_plan_funded, _next_period), False),
    # Enabling a savings goal there: its start balance, a transfer series that
    # stops at the target date, and the cap's missing Budgets (no spend of its own).
    ("plan-goal-update-enables-a-goal-on-a-started-plan", _tool(
        "plan_goal_update", scenario_id="@scn", goal_id="@goal", enabled=True, name="Down payment",
        confirm=True), _seq(_started_with_a_disabled_goal, _next_period), False),
    # Start (architects' ruling on TBD-604): a new master and tag, each enabled
    # goal's subcategory and series, the Budgets over every period.
    ("plan-start-creates-master-tag-series-and-budgets", _tool("plans_start", scenario_id="@scn"),
     _seq(_draft_to_start, _next_period), False),
    ("plan-start-adopts-linked-master-and-tag", _tool("plans_start", scenario_id="@scn"),
     _seq(_draft_linked, _next_period), False),
    ("plan-start-bare-draft", _tool("plans_start", scenario_id="@scn"), _bare_draft, False),
]


async def _attached_tag(f, a):
    [a["tag"]] = await _ids(f, Tag(org_id=a["org"], name="Travel", name_normalized="travel"))
    await _add(f, TransactionTag(transaction_id=a["tx"], tag_id=a["tag"]))


async def _tag_in_use(f, a):
    await _attached_tag(f, a)
    await _add(f, Scenario(
        org_id=a["org"], user_id=a["member"], name="Trip", scenario_type=ScenarioType.TRIP,
        params_json={}, horizon_months=12, status=ScenarioStatus.DRAFT, tag_id=a["tag"],
    ))


async def _two_tags(f, a):
    await _attached_tag(f, a)
    await _add(f, Tag(org_id=a["org"], name="Food", name_normalized="food"))


# ── the multi-row transaction tools (TBD-671) ─────────────────────────────

BULK_TAGS = "bulk-adds-existing-and-new-tags"
BEFORE = (P_START - 2 * DAY).isoformat()  # never after today, whatever day the suite runs


def _bulk(*refs, **fields):
    """``transactions_bulk_update`` on the fixture rows ``refs`` name."""
    def build(a):
        return "transactions_bulk_update", {"ids": [a[r[1:]] for r in refs], **_resolve(a, fields)}
    return build


async def _three_tagged_rows(f, a):
    """``tx`` holds a tag the call does not name, ``food_tx`` one it does,
    ``plain_tx`` none."""
    await _two_tags(f, a)
    a["food_tx"], a["plain_tx"] = await _ids(f, _tx_row(a, description="LUNCH"), _tx_row(a, description="RENT"))
    async with f() as db:
        food = await db.scalar(select(Tag.id).where(Tag.org_id == a["org"], Tag.name_normalized == "food"))
    await _add(f, TransactionTag(transaction_id=a["food_tx"], tag_id=food))


async def _mixed_rows(f, a):
    """Beside ``tx`` (settled, on ``acct``): a settled row there, one on
    ``savings``, two pending ones (with ``tx``'s description and an expected
    settlement; without), and a settled import row that was rejected, so it
    is outside the balance and teaches no rule."""
    await _savings(f, a)
    a["same_acct"], a["on_savings"], a["expected"], a["bare"], a["rejected"] = await _ids(
        f,
        _tx_row(a, description="RENT", amount=Decimal("500.00")),
        _tx_row(a, description="SHOP", amount=Decimal("7.00"), account_id=a["savings"]),
        _tx_row(a, description="SPOTIFY PREMIUM", amount=Decimal("11.00"), status=PENDING,
                settled_date=P_START + 3 * DAY),
        _tx_row(a, description="GYM", amount=Decimal("13.00"), status=PENDING, settled_date=None),
        _tx_row(a, description="DUPLICATE", amount=Decimal("17.00"), reconciliation_state="rejected"),
    )


_MIXED = ("@tx", "@same_acct", "@on_savings", "@expected", "@bare", "@rejected")


def _batch_rows(a):
    def row(n, **over):
        return {"row_number": n, "transaction": {
            "account_id": a["acct"], "category_id": a["c1"], "description": "Coffee Bar", "amount": "4.50",
            "type": "expense", "date": P_START.isoformat(), **over}}
    return "transactions_batch_create", {"rows": [
        row(7),
        # The same rule as row 7, taught another category: the last row wins.
        row(3, description="  coffee bar ", category_id=a["c2"], amount="10.00"),
        row(4, account_id=a["savings"], category_id=a["salary"], description="Payroll", amount="100.00",
            type="income", settled_date=(P_START + 2 * DAY).isoformat()),
        row(5, description="Later", status="pending", settled_date=(P_START + 9 * DAY).isoformat()),
        row(6, description="Someday", status="pending"),
    ]}


BULK_SCENARIOS = [
    ("batch-create-several-rows", _batch_rows, _seq(_savings, _income_category), False),
    ("bulk-settles-moves-dates-and-recategorizes", _bulk(
        *_MIXED, status="settled", account_id="@savings", category_id="@c2", date=BEFORE), _mixed_rows, False),
    ("bulk-sets-to-pending", _bulk(*_MIXED, status="pending"), _mixed_rows, False),
    ("bulk-date-keeps-a-pending-rows-gap", _bulk("@expected", "@bare", "@tx", date=BEFORE), _mixed_rows, False),
    # A card purchase settles on its own (new) date, not today (TBD-858).
    ("bulk-settles-onto-a-card", _bulk("@bare", "@tx", status="settled", account_id="@cc", date=BEFORE),
     _seq(_mixed_rows, _cc), False),
    ("bulk-settlement-date", _bulk("@bare", "@tx", settled_date=(P_START + DAY).isoformat()), _mixed_rows, False),
    ("bulk-settles-and-tags-series-occurrences", _bulk(
        "@rec_settled", "@rec_next", status="settled", settled_date=(TODAY + 10 * DAY).isoformat(),
        tags=["New Tag"]), _series, False),
]


TAG_SCENARIOS = [
    ("tag-create", _tool("tags_create", name="  New   Tag  "), _none, False),
    ("tag-rename", _tool("tags_rename", tag_id="@tag", name="New Tag"), _attached_tag, False),
    ("tag-delete-detaches-transactions-and-plans", _tool("tags_delete", tag_id="@tag"), _tag_in_use, False),
    ("tag-replace-removes-attaches-and-creates", _tool(
        "transactions_replace_tags", transaction_id="@tx",
        tag_names=["Long Local Tag Name", " Food ", "New Tag", "new tag"]),
     _two_tags, False),
    (BULK_TAGS, _bulk("@tx", "@food_tx", "@plain_tx", tags=[" Food ", "Long Local Tag Name", "New Tag", "new tag"]),
     _three_tagged_rows, False),
]


DICTIONARY_STATES = ("absent", "seed", "below-floor", "above-floor")


async def _dictionary_state(f, name, state, *, own_org=None):
    count = {"below-floor": 1, "above-floor": SHARED_DICTIONARY_MIN_CONTRIBUTORS + 1}.get(state, 0)
    if state == "absent" and own_org is None:
        return
    aged_at = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(
        days=SHARED_DICTIONARY_MIN_ORG_AGE_DAYS + 1,
    )
    # When the caller already contributes, "absent" means no other org state.
    other_orgs = await _ids(f, *(Organization(name=f"Peer {i}", created_at=aged_at) for i in range(count)))
    contributors = other_orgs if own_org is None else [own_org, *other_orgs]
    [dictionary_id] = await _ids(f, TagDictionary(
        name_normalized=name, contributor_org_count=len(contributors), usage_count=len(contributors),
        is_seed=state == "seed",
    ))
    await _add(f, *(TagDictionaryContributor(dictionary_tag_id=dictionary_id, contributor_org_id=org_id)
                    for org_id in contributors))


@pytest.mark.parametrize("sid,build,setup,auto", TAG_SCENARIOS, ids=[s[0] for s in TAG_SCENARIOS])
@pytest.mark.parametrize("dictionary_state", DICTIONARY_STATES)
async def test_tag_dictionary_refusal_writes_nothing(factory, w, sid, build, setup, auto, dictionary_state):
    a = w["A"]
    await setup(factory, a)
    await _add(factory, OrgSetting(org_id=a["org"], key="share_tag_data", value="true"))
    tool, args = build(a)
    if tool in ("tags_rename", "tags_delete"):
        await _dictionary_state(factory, "travel", dictionary_state, own_org=a["org"])
    else:
        await _dictionary_state(factory, "new tag", dictionary_state)
    async with factory() as db:
        before = await _snap(await db.connection())
    def check_refusal(err):
        assert (err.code, err.detail) == (
            "conflict", "This change would affect the shared tag dictionary. Make the change in the app.",
        )

    check_refusal(await _refused(_invoke(factory, a["member"], tool, args)))
    async with factory() as db:
        user = await db.get(User, a["member"])
        ctx = registry.ToolContext(db, user, a["org"], "in_app", None)
        spec = registry.get_tool(tool)
        check_refusal(await _refused(spec.execute(ctx, spec.args.model_validate(args))))
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("sid,build,setup,auto", TAG_SCENARIOS, ids=[s[0] for s in TAG_SCENARIOS])
@pytest.mark.parametrize("dictionary_state", DICTIONARY_STATES)
async def test_tag_dictionary_state_does_not_block_local_writes(
    factory, w, windows, sid, build, setup, auto, dictionary_state,
):
    a = w["A"]
    await setup(factory, a)
    tool, args = build(a)
    if tool in ("tags_rename", "tags_delete"):
        await _add(factory, OrgSetting(org_id=a["org"], key="share_tag_data", value="true"))
        await _dictionary_state(factory, "travel", dictionary_state)
    else:
        await _dictionary_state(factory, "new tag", dictionary_state)
    changes = await honest_run(factory, windows, a["member"], tool, args, a["org"])
    assert any(change["entity"] == "tags" for change in changes)


async def test_tag_delete_lists_detachments_once_and_points_to_app_when_too_large(factory, w, monkeypatch):
    a = w["A"]
    await _tag_in_use(factory, a)
    args = {"tag_id": a["tag"]}
    preview = await _invoke(factory, a["member"], "tags_delete", args)
    assert preview["context"]["deleted"] == [{"entity": "tags", "id": a["tag"]}]
    assert [c["id"] for c in preview["changes"] if c["entity"] == "transaction_tags"] == [[a["tx"], a["tag"]]]

    monkeypatch.setattr(actions, "MAX_PREVIEW_BYTES", 128)
    err = await _refused(_invoke(factory, a["member"], "tags_delete", args))
    assert (err.code, err.detail) == ("payload_too_large", "Too many links to preview. Delete the tag in the app.")


async def _sharing_with_travel(f, a):
    await _two_tags(f, a)
    await _add(f, OrgSetting(org_id=a["org"], key="share_tag_data", value="true"))
    await _dictionary_state(f, "travel", "absent", own_org=a["org"])


async def _unlinked_transactions(f, a):
    await _savings(f, a)
    [a["income_cat"]] = await _ids(f, Category(org_id=a["org"], name="Income", type=CategoryType.INCOME))
    [a["income_tx"]] = await _ids(f, Transaction(
        org_id=a["org"], account_id=a["savings"], category_id=a["income_cat"], description="Incoming transfer",
        amount=Decimal("9.99"), type=TransactionType.INCOME,
        status=TransactionStatus.SETTLED, date=P_START, settled_date=P_START,
    ))


async def _linked_transactions(f, a):
    await _unlinked_transactions(f, a)
    async with f() as db:
        await transaction_service.pair_existing_transactions(db, a["org"], a["tx"], a["income_tx"])


_PAIR_TOOL = _tool("transactions_pair", expense_id="@tx", income_id="@income_tx")
_UNPAIR_TOOL = _tool(
    "transactions_unpair", transaction_id="@income_tx",
    expense_fallback_category_id="@c1", income_fallback_category_id="@income_cat",
)
_SKIP_TOOL = _tool("transactions_skip", transaction_id="@rec_next")


def _convert(**over):
    return _tool("transactions_convert_to_transfer", transaction_id="@tx",
                 destination_account_id="@savings", **over)


def _promote(**over):
    args = {"transaction_id": "@tx", "frequency": "monthly",
            "next_due_date": (P_START + 10 * DAY).isoformat(), **over}
    return _tool("transactions_promote_to_recurring", **args)


def _bulk_delete(a):
    return "transactions_bulk_delete", {
        "ids": [a["tx"], a["tag_tx"], a["leg"], a["canon"], a["batch_row"], a["adj"], 999999],
    }


async def _match_to_pair_leg(f, a, *, bound=False):
    [imported] = await _ids(f, Transaction(
        org_id=a["org"], account_id=a["acct"], category_id=a["c1"], description="Matched import",
        amount=Decimal("9.99"), type=TransactionType.EXPENSE,
        status=TransactionStatus.SETTLED, date=P_START, settled_date=P_START,
        linked_transaction_id=a["tx"], reconciliation_state="matched", is_imported=True,
        bind_prev_status=TransactionStatus.PENDING if bound else None,
    ))
    if bound:
        async with f() as db:
            (await db.get(Transaction, a["tx"])).bound_bank_tx_id = imported
            await db.commit()


@pytest.mark.parametrize("operation,case,code,reason", [
    ("pair", "reconcile_target", "conflict", "reconciliation_match"),
    ("pair", "bank_bound", "conflict", "transaction_bound"),
    ("pair", "foreign", "not_found", None),
    ("pair", "missing_category", "unsupported_in_v1", "no_transfer_category"),
    ("unpair", "reconcile_target", "conflict", "reconciliation_match"),
    ("unpair", "leg_matched", "conflict", "reconciliation_match"),
    ("unpair", "bank_bound", "conflict", "transaction_bound"),
    ("unpair", "one_way", "invalid_arguments", None),
    ("unpair", "foreign", "not_found", None),
])
async def test_transaction_pair_refusal_writes_nothing(factory, w, operation, case, code, reason):  # noqa: F811
    a = w["A"]
    if operation == "unpair" and case != "one_way":
        await _linked_transactions(factory, a)
    else:
        await _unlinked_transactions(factory, a)
    tool, args = (_PAIR_TOOL if operation == "pair" else _UNPAIR_TOOL)(a)
    if case == "reconcile_target":
        await _match_to_pair_leg(factory, a)
    elif operation == "pair" and case == "bank_bound":
        await _match_to_pair_leg(factory, a, bound=True)
    elif case == "foreign":
        args["income_id" if operation == "pair" else "transaction_id"] = w["B"]["tx"]
    elif case in ("one_way", "missing_category", "leg_matched", "bank_bound"):
        async with factory() as db:
            if case == "one_way":
                (await db.get(Transaction, a["income_tx"])).linked_transaction_id = a["tx"]
            elif case == "missing_category":
                (await db.get(Category, a["transfer_cat"])).slug = "other"
            elif case == "leg_matched":
                (await db.get(Transaction, a["tx"])).reconciliation_state = "matched"
            else:
                (await db.get(Transaction, a["income_tx"])).bind_prev_status = TransactionStatus.PENDING
            await db.commit()
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], tool, args))
    assert err.code == code
    if reason:
        assert err.data == {"reason": reason}
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("case,code", [
    ("foreign", "not_found"),
    ("non_recurring", "conflict"),
    ("not_pending", "conflict"),
    ("not_accepted", "conflict"),
    ("import_batch", "conflict"),
    ("linked", "conflict"),
    ("referrer", "conflict"),
])
async def test_transaction_skip_refusal_writes_nothing(factory, w, case, code):  # noqa: F811
    """Every branch of _skip_preview's refusal gates persists nothing."""
    a = w["A"]
    await _series(factory, a)
    tx_id = a["rec_next"]
    if case == "foreign":
        tx_id = w["B"]["tx"]
    elif case == "non_recurring":
        tx_id = a["tx"]
    elif case == "not_pending":
        tx_id = a["rec_settled"]
    elif case == "not_accepted":
        async with factory() as db:
            (await db.get(Transaction, tx_id)).reconciliation_state = "matched"
            await db.commit()
    elif case == "import_batch":
        [bid] = await _ids(factory, _batch(a))
        async with factory() as db:
            (await db.get(Transaction, tx_id)).import_batch_id = bid
            await db.commit()
    elif case == "linked":
        async with factory() as db:
            (await db.get(Transaction, tx_id)).linked_transaction_id = a["tx"]
            await db.commit()
    elif case == "referrer":
        async with factory() as db:
            (await db.get(Transaction, a["tx"])).linked_transaction_id = tx_id
            await db.commit()
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], "transactions_skip", {"transaction_id": tx_id}))
    assert err.code == code
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("case,code", [
    ("this_scope", "invalid_arguments"),
    ("non_recurring", "invalid_arguments"),
    ("not_pending", "invalid_arguments"),
    ("linked", "invalid_arguments"),
    ("reverted", "invalid_arguments"),
    ("manual_adjustment", "invalid_arguments"),
    ("type_mismatch", "invalid_arguments"),
    ("bound", "conflict"),
    ("a_period_or_more", "invalid_arguments"),
    ("landing_conflict", "conflict"),
    ("foreign", "not_found"),
    ("no_change", "no_change"),
])
async def test_transaction_update_series_refusal_writes_nothing(factory, w, case, code):  # noqa: F811
    """Every refusal _update_series_preview mirrors from update_transaction,
    plus its own scope and no_change gates, persists nothing."""
    a = w["A"]
    await _series(factory, a)
    tx_id = a["rec_next"]
    args = {"transaction_id": tx_id, "series_scope": "future", "amount": "15.00"}
    if case == "foreign":
        args["transaction_id"] = w["B"]["tx"]
    elif case == "non_recurring":
        args["transaction_id"] = a["tx"]
    elif case == "not_pending":
        args["transaction_id"] = a["rec_settled"]
    elif case == "this_scope":
        args["series_scope"] = "this"
    elif case == "no_change":
        args = {"transaction_id": tx_id, "series_scope": "future"}
    elif case == "a_period_or_more":
        args["date"] = (TODAY + 10 * DAY + relativedelta(months=1)).isoformat()
    elif case == "landing_conflict":
        # An off-grid sibling stays where it is, so moving the row onto its
        # date is the service's landing ConflictError.
        args["date"] = (TODAY + 25 * DAY).isoformat()
        await _ids(factory, _occurrence(a, a["rec"], TODAY + 25 * DAY))
    else:
        async with factory() as db:
            if case == "linked":
                (await db.get(Transaction, tx_id)).linked_transaction_id = a["tx"]
            elif case == "reverted":
                (await db.get(Transaction, tx_id)).reconciliation_state = "skipped"
            elif case == "manual_adjustment":
                (await db.get(Transaction, tx_id)).is_manual_adjustment = True
            elif case == "type_mismatch":
                (await db.get(Transaction, tx_id)).type = TransactionType.INCOME
            elif case == "bound":
                (await db.get(Transaction, tx_id)).bind_prev_status = TransactionStatus.PENDING
            await db.commit()
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], "transactions_update_series", args))
    assert err.code == code
    async with factory() as db:
        assert await _snap(await db.connection()) == before


async def test_update_series_restore_names_no_followers(factory, w):  # noqa: F811
    """Restoring a hand-edited occurrence to the template's amount is the
    row's own change: no sibling gains anything, so none is named and the
    summary counts 0 later occurrences."""
    a = w["A"]
    await _series_edited_next(factory, a)
    preview = await _invoke(factory, a["member"], "transactions_update_series",
                            {"transaction_id": a["rec_next"], "series_scope": "future",
                             "amount": "9.99"})
    assert preview["summary"].endswith("apply it to 0 later occurrence(s) of its series")
    assert preview["changes"] == [{
        "entity": "transactions", "id": a["rec_next"], "field": "amount",
        "before": "12.00", "after": "9.99", "currency": "EUR",
    }]
    assert preview["warnings"] == []


async def test_transaction_skip_preview_names_the_occurrence(factory, w):  # noqa: F811
    """The skip is terminal, so the confirm screen must say WHICH occurrence:
    the date, the amount with the row's account currency and the template id.
    The bank-written description reaches the model only as untrusted context,
    and the single Change stays the accepted -> skipped flip."""
    a = w["A"]
    await _series(factory, a)
    out = await _invoke(
        factory, a["member"], "transactions_skip", {"transaction_id": a["rec_next"]}
    )
    due = (TODAY + 10 * DAY).isoformat()
    assert out["summary"] == (
        f"Skip the {due} occurrence of recurring transaction {a['rec']}: 9.99 EUR"
    )
    assert out["context"]["description"] == {"untrusted": "SPOTIFY PREMIUM"}
    assert out["changes"] == [{
        "entity": "transactions", "id": a["rec_next"],
        "field": "reconciliation_state", "before": "accepted", "after": "skipped",
        "currency": None,
    }]


@pytest.mark.parametrize("branch,case,code", [
    ("create", "foreign", "not_found"),
    ("create", "linked", "invalid_arguments"),
    ("create", "recurring", "invalid_arguments"),
    ("create", "manual_adjustment", "invalid_arguments"),
    ("create", "reverted", "invalid_arguments"),
    ("create", "same_account", "invalid_arguments"),
    ("create", "destination_missing", "not_found"),
    ("create", "currency_mismatch", "invalid_arguments"),
    ("create", "bound", "conflict"),
    ("create", "matched", "conflict"),
    ("create", "incoming_match", "conflict"),
    ("create", "no_transfer_category", "unsupported_in_v1"),
    ("pair", "partner_missing", "not_found"),
    ("pair", "account_mismatch", "invalid_arguments"),
    ("pair", "foreign", "not_found"),
    ("pair", "linked", "invalid_arguments"),
    ("pair", "bound", "conflict"),
    ("pair", "matched", "conflict"),
    ("pair", "no_transfer_category", "unsupported_in_v1"),
])
async def test_transaction_convert_refusal_writes_nothing(factory, w, branch, case, code):  # noqa: F811
    """Every refusal of ``_convert_preview`` in both branches persists nothing."""
    a = w["A"]
    await _unlinked_transactions(factory, a)
    args = {"transaction_id": a["tx"], "destination_account_id": a["savings"]}
    if branch == "pair":
        args["pair_with_transaction_id"] = a["income_tx"]
    other = None
    if case == "linked":
        [other] = await _ids(factory, _tx_row(a, description="OTHER"))
    if case == "recurring":
        [a["rec"]] = await _ids(factory, _template(a))
    if case == "currency_mismatch":
        async with factory() as db:
            type_id = (await db.get(Account, a["acct"])).account_type_id
        [usd] = await _ids(factory, Account(
            org_id=a["org"], name="USD pot", account_type_id=type_id,
            balance=Decimal("0.00"), currency="USD", is_default=False))
        args["destination_account_id"] = usd
    async with factory() as db:
        tx = await db.get(Transaction, a["tx"])
        if case == "linked":
            tx.linked_transaction_id = other
        elif case == "recurring":
            tx.recurring_id = a["rec"]
        elif case == "manual_adjustment":
            tx.is_manual_adjustment = True
        elif case == "reverted":
            tx.reconciliation_state = "skipped"
        elif case == "bound":
            tx.bind_prev_status = TransactionStatus.PENDING
        elif case == "matched":
            tx.reconciliation_state = "matched"
        elif case == "incoming_match":
            (await db.get(Transaction, a["income_tx"])).linked_transaction_id = a["tx"]
        elif case == "no_transfer_category":
            (await db.get(Category, a["transfer_cat"])).slug = "other"
        await db.commit()
    if case == "same_account":
        args["destination_account_id"] = a["acct"]
    elif case == "destination_missing":
        args["destination_account_id"] = 999999
    elif case == "partner_missing":
        args["pair_with_transaction_id"] = 999999
    elif case == "account_mismatch":
        args["destination_account_id"] = a["acct"]
    elif case == "foreign":
        args["transaction_id"] = w["B"]["tx"]
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], "transactions_convert_to_transfer", args))
    assert err.code == code
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("branch", ["create", "pair"])
@pytest.mark.parametrize("source_income", [False, True], ids=["expense", "income"])
async def test_convert_context_names_from_and_to_accounts(factory, w, branch, source_income):  # noqa: F811
    """The card's from/to follows the money, not the clicked row: an INCOME
    source is funded by the other account in either branch."""
    a = w["A"]
    await _unlinked_transactions(factory, a)
    args = {"transaction_id": a["tx"], "destination_account_id": a["savings"],
            "recategorize": False}
    async with factory() as db:
        if source_income:
            tx = await db.get(Transaction, a["tx"])
            tx.type = TransactionType.INCOME
            tx.category_id = a["income_cat"]
        if branch == "pair":
            args["pair_with_transaction_id"] = a["income_tx"]
            if source_income:
                partner = await db.get(Transaction, a["income_tx"])
                partner.type = TransactionType.EXPENSE
                partner.category_id = a["c1"]
        await db.commit()
    preview = await _invoke(factory, a["member"], "transactions_convert_to_transfer", args)
    if source_income:
        assert preview["context"]["from"] == {"account_name": {"untrusted": "Savings"}}
        assert preview["context"]["to"] == {"account_name": {"untrusted": "Main A"}}
    else:
        assert preview["context"]["from"] == {"account_name": {"untrusted": "Main A"}}
        assert preview["context"]["to"] == {"account_name": {"untrusted": "Savings"}}


@pytest.mark.parametrize("case,code", [
    ("foreign", "not_found"),
    ("linked", "invalid_arguments"),
    ("reverted", "invalid_arguments"),
    ("manual_adjustment", "invalid_arguments"),
    ("already_recurring", "invalid_arguments"),
    ("bound", "conflict"),
    ("before_the_cycle", "invalid_arguments"),
])
async def test_transaction_promote_refusal_writes_nothing(factory, w, case, code):  # noqa: F811
    """Every refusal of ``_promote_preview``, the frontier included, persists nothing."""
    a = w["A"]
    args = {
        "transaction_id": a["tx"], "frequency": "monthly",
        "next_due_date": (P_START + 10 * DAY).isoformat(),
    }
    other = None
    if case == "linked":
        [other] = await _ids(factory, _tx_row(a, description="OTHER"))
    if case == "already_recurring":
        [a["rec"]] = await _ids(factory, _template(a))
    async with factory() as db:
        tx = await db.get(Transaction, a["tx"])
        if case == "linked":
            tx.linked_transaction_id = other
        elif case == "already_recurring":
            tx.recurring_id = a["rec"]
        elif case == "reverted":
            tx.reconciliation_state = "skipped"
        elif case == "manual_adjustment":
            tx.is_manual_adjustment = True
        elif case == "bound":
            tx.bind_prev_status = TransactionStatus.PENDING
        await db.commit()
    if case == "before_the_cycle":
        args["next_due_date"] = (P_START - DAY).isoformat()
    elif case == "foreign":
        args["transaction_id"] = w["B"]["tx"]
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], "transactions_promote_to_recurring", args))
    assert err.code == code
    async with factory() as db:
        assert await _snap(await db.connection()) == before


@pytest.mark.parametrize("case,code", [
    ("bound", "conflict"),
    ("all_missing", "not_found"),
    ("only_adjustments", "not_found"),
])
async def test_transactions_bulk_delete_refusal_writes_nothing(factory, w, case, code):  # noqa: F811
    """A bound row refuses whole; an empty delete set is a not_found, not a no-op."""
    a = w["A"]
    ids = [a["tx"]]
    if case == "bound":
        async with factory() as db:
            (await db.get(Transaction, a["tx"])).bind_prev_status = TransactionStatus.PENDING
            await db.commit()
    elif case == "all_missing":
        ids = [999999]
    elif case == "only_adjustments":
        [adj] = await _ids(factory, _tx_row(a, description="ADJ", is_manual_adjustment=True))
        ids = [adj]
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], "transactions_bulk_delete", {"ids": ids}))
    assert err.code == code
    async with factory() as db:
        assert await _snap(await db.connection()) == before


async def test_transactions_bulk_delete_over_the_preview_cap_refuses(factory, w):  # noqa: F811
    """Each settled delete is named in full -- never summarised -- so a
    selection past the 16 KB preview cap refuses with guidance, not
    ``_new_row``'s bare "preview exceeds the size limit"."""
    a = w["A"]
    ids = await _ids(factory, *(
        _tx_row(a, description=f"SHOP RECEIPT NUMBER {i:05d} XXX") for i in range(30)))
    async with factory() as db:
        before = await _snap(await db.connection())
    err = await _refused(_invoke(factory, a["member"], "transactions_bulk_delete", {"ids": ids}))
    assert err.code == "payload_too_large"
    assert "select fewer" in err.detail
    async with factory() as db:
        assert await _snap(await db.connection()) == before


async def test_transactions_bulk_delete_a_large_pending_selection_summarises(factory, w):  # noqa: F811
    """Pending deletes move no money, so the preview summarises them: the
    whole selection still stages as a count, a sample and totals."""
    a = w["A"]
    ids = await _ids(factory, *(
        _tx_row(a, description=f"SHOP RECEIPT NUMBER {i:05d} XXX",
                status=PENDING, settled_date=None) for i in range(200)))
    out = await _invoke(factory, a["member"], "transactions_bulk_delete", {"ids": ids})
    [summary] = out["summaries"]
    # the preview's first row stays listed in full; the rest summarise
    assert summary["entity"] == "transactions" and summary["count"] == 199
    assert len(out["changes"]) == 6 and len(summary["sample"]) > 0


async def test_transaction_unpair_rechecks_reconciliation_before_confirm(factory, w):  # noqa: F811
    a = w["A"]
    await _linked_transactions(factory, a)
    tool, args = _UNPAIR_TOOL(a)
    staged = await _invoke(factory, a["member"], tool, args)
    await _match_to_pair_leg(factory, a)
    async with factory() as db:
        before = (await _snap(await db.connection()))["transactions"]
    err = await _refused(_confirm(factory, a["member"], staged["action_id"]))
    assert err.code == "conflict"
    assert err.data == {"reason": "reconciliation_match"}
    async with factory() as db:
        assert (await _snap(await db.connection()))["transactions"] == before


async def _bank_import(f, a):
    [a["batch"]] = await _ids(f, _batch(a, row_count=3, accepted_count=0, pending_count=3))
    a["bank"], a["edit"], a["skip"] = await _ids(
        f, *(_import_row(a, a["batch"], "pending_review") for _ in range(3)),
    )


def _reconcile(a):
    return "imports_reconcile", {"import_id": a["batch"], "transitions": [
        {"transaction_id": a["bank"], "to_state": "matched", "match_with_transaction_id": a["rec_next"]},
        {"transaction_id": a["edit"], "to_state": "edited", "edits": {
            "description": "Revised", "amount": "120.50", "category_id": a["c2"],
            "date": (P_START + DAY).isoformat(),
        }},
        {"transaction_id": a["edit"], "to_state": "accepted"},
        {"transaction_id": a["skip"], "to_state": "skipped"},
    ]}


async def _bound_import(f, a):
    await _series(f, a)
    await _bank_import(f, a)
    from app.schemas.import_reconciliation import ReconcileBatchRequest
    from app.services.reconciliation_service import reconcile_request

    async with f() as db:
        await reconcile_request(
            db, org_id=a["org"], batch_id=a["batch"],
            request=ReconcileBatchRequest(transitions=_reconcile(a)[1]["transitions"]),
        )


async def _shared_statement(f, a):
    from app.schemas.import_schemas import ImportConfirmRequest
    from app.services.import_preview import stage

    body = ImportConfirmRequest(
        account_id=a["acct"], default_category_id=a["c1"], source_format="ofx",
        file_name="private.ofx", idempotency_key="statement-test-key",
        rows=[dict(row_number=1, date=P_START, description="STORE", type="expense",
                   amount="10.00", fitid="ofx-id", category_id=a["c1"])],
    )
    async with f() as db:
        a["preview"] = (await stage(db, a["org"], a["member"], body)).preview_id


# id, tool args builder, setup, auto
SCENARIOS = [
    ("confirm-import", _tool("imports_confirm", preview_id="@preview"), _shared_statement, False),
    ("reconcile-import", _reconcile, _seq(_series, _bank_import), False),
    ("unbind-bank-row", _tool("transactions_unbind", transaction_id="@bank"), _bound_import, False),
    ("budget-in-app", _budget, _none, False),
    ("budget-auto", _budget, _none, True),
    ("category-updates-an-existing-rule", _category, _rule_to_c1, False),
    ("category-creates-a-new-rule", _category, _none, False),
    ("category-onto-a-rule-already-there-is-a-no-op-change", _category, _rule_to_c2, False),
    ("category-auto-learns-no-rule", _category, _none, True),
    ("tx-update-description", _tx_description, _none, False),
    ("tx-update-description-auto", _tx_description, _none, True),
    ("tx-update-dates-of-a-settled-row", _tx_dates, _none, False),
    ("money-clears-a-pending-expected-date", _tx_clear_expected, _pending, False),
    ("tx-update-one-transfer-leg", _tx_description, _transfer_leg, False),
    ("pair-existing-transactions", _PAIR_TOOL, _unlinked_transactions, False),
    ("pair-without-recategorizing", _tool(
        "transactions_pair", expense_id="@tx", income_id="@income_tx", recategorize=False),
     _unlinked_transactions, False),
    ("unpair-existing-transactions", _UNPAIR_TOOL, _linked_transactions, False),
    ("skip-occurrence", _SKIP_TOOL, _series, False),
    ("convert-creates-a-settled-leg", _convert(), _savings, False),
    ("convert-creates-a-pending-leg", _convert(), _seq(_savings, _pending), False),
    ("convert-without-recategorizing", _convert(recategorize=False), _savings, False),
    ("convert-pairs-with-an-existing-row", _convert(pair_with_transaction_id="@income_tx"),
     _unlinked_transactions, False),
    ("promote-after-the-rows-date-spends-an-occurrence", _promote(), _none, False),
    ("promote-on-the-rows-date-spends-none", _promote(next_due_date=P_START.isoformat()), _none, False),
    ("promote-with-auto-settle-and-a-count", _promote(auto_settle=True, occurrence_count=12),
     _none, False),
    ("bulk-delete-a-mixed-set", _bulk_delete, _bulk_delete_set, False),
    ("update-series-amount-syncs-the-template-and-later-siblings",
     _series_scope(amount="15.00"), _series, False),
    ("update-series-date-moves-the-siblings-and-frontier",
     _series_scope(date=(TODAY + 13 * DAY).isoformat()), _series_grid, False),
    ("update-series-amount-and-date",
     _series_scope(amount="15.00", date=(TODAY + 13 * DAY).isoformat()), _series_grid, False),
    ("update-series-date-across-a-boundary-re-budgets-a-funded-plan",
     _series_scope("occ", date=(NEXT - 3 * DAY).isoformat()), _lump_plan_occurrence, False),
    ("update-series-date-keeps-the-expected-settlement-offsets",
     _series_scope(date=(TODAY + 13 * DAY).isoformat()), _series_expected, False),
    ("update-series-restore-names-only-the-rows-own-amount",
     _series_scope(amount="9.99"), _series_edited_next, False),
    ("update-series-restore-and-date-counts-date-only-followers",
     _series_scope(amount="9.99", date=(TODAY + 13 * DAY).isoformat()),
     _series_grid_edited_next, False),
    *SENSITIVE_SCENARIOS,
    *RECURRING_SCENARIOS,
    *ACCOUNT_SCENARIOS,
    *MONEY_ACCOUNT_SCENARIOS,
    *PLAN_LINK_SCENARIOS,
    *PLANNING_SCENARIOS,
    *REPORT_SCENARIOS,
    *FORECAST_PLAN_SCENARIOS,
    *TAG_SCENARIOS,
    *BULK_SCENARIOS,
    ("tag-rename-keeps-contribution", _tool("tags_rename", tag_id="@tag", name="TRAVEL"), _sharing_with_travel, False),
    ("tag-replace-uses-existing-tags-in-a-sharing-org", _tool(
        "transactions_replace_tags", transaction_id="@tx", tag_names=["Food"]), _sharing_with_travel, False),
]
COVERED = {build(collections.defaultdict(int))[0] for _, build, _, _ in SCENARIOS}


@pytest.mark.parametrize("sid,build,setup,auto", SCENARIOS, ids=[s[0] for s in SCENARIOS])
async def test_ta9_every_write_tool_tells_the_truth(factory, w, windows, monkeypatch, plans_entitled, sid, build, setup, auto):
    """FENCE T-A9 / GUARD T-A9c. Wrong implementation: any preview whose
    Changes differ from what execute writes (see the T-A10 mutants), or this
    fence going vacuous (window counts are asserted)."""
    monkeypatch.setattr(app_settings, "feature_plans", True)  # Plans is off by default
    a = w["A"]
    await setup(factory, a)
    tool, args = build(a)
    # An admin tool runs as the admin; an owner-only scenario promotes the member in its setup.
    uid = a["admin"] if registry.get_tool(tool).min_role == Role.ADMIN else a["member"]
    changes = await honest_run(
        factory, windows, uid, tool, args, a["org"], auto_token=a["t1"] if auto else None
    )
    if sid == "category-creates-a-new-rule":
        assert [c["entity"] for c in changes] == ["transactions", "category_rules"]
        assert changes[1]["before"] is None
    if sid == "category-onto-a-rule-already-there-is-a-no-op-change":
        assert changes[1]["before"] == changes[1]["after"] == a["c2"]
    if sid == "category-auto-learns-no-rule":
        assert [c["entity"] for c in changes] == ["transactions"]
    if sid == "recurring-generate-catches-up-several-cycles":
        assert sum(1 for c in changes if c["field"] == "recurring_id") == 4
    if sid in ("recurring-generate-a-transfer-writes-both-legs", "recurring-materialise-next-of-a-transfer"):
        legs = {c["id"]: c["after"] for c in changes if c["field"] == "linked_transaction_id"}
        assert legs and all(legs[other] == gid for gid, other in legs.items()), legs
        moves = [Decimal(c["after"]) for c in changes if c["field"] == "balance_delta"]
        assert sum(moves) == 0 and (len(moves) == 2 or sid.startswith("recurring-materialise"))
    if sid in PAIR_EXPECTED:
        legs = {(c["id"], c["field"]): _unwrap(c["after"]) for c in changes if c["entity"] == "transactions"}
        assert legs == PAIR_EXPECTED[sid](a), legs
    if sid == "recurring-stop-keeps-a-half-settled-pair":
        gone = {c["id"] for c in changes if c["field"] == "type" and c["after"] is None}
        assert len(gone) == 2 and not gone & {a["kept_exp"], a["kept_inc"]}
    if sid == "recurring-update-money-moves-a-transfer-destination":
        exp, inc = a["pair"]
        assert {(c["id"], c["field"], c["after"]) for c in changes if c["entity"] == "transactions"} == {
            (exp, "amount", "30.00"), (inc, "amount", "30.00"), (inc, "account_id", a["pot"]),
        }
    if sid == "billing-period-close-is-clamped-to-the-next-period":
        ends = {(c["id"], c["after"]) for c in changes if c["field"] in ("end_date", "period_end")}
        assert (CLAMP_START + 4 * DAY).isoformat() in {after for _, after in ends}
        assert any(c["entity"] == "billing_periods" and c["before"] and c["after"] is None for c in changes)
    # TBD-666: the shapes these scenarios exist for were really exercised.
    named = {(c["entity"], c["field"]): c["after"] for c in changes}
    if sid == "budget-from-forecast-named-period-adds-stubs":
        assert sum(c["entity"] == "billing_periods" for c in changes) == 6
        assert named[("budgets", "amount")] == "875.50"  # Rent's own item plus its subcategory's
    if sid == "budget-draft-writes-nothing":
        assert changes == []
    if setup is _active_plan:  # Finish and Delete stop the plan's own series, not the bill (TBD-921)
        assert {c["id"] for c in changes if c["entity"] == "recurring_transactions"} == {a["rec"]}
    if sid.startswith("plan-start-"):  # Start's steps were disclosed (TBD-604)
        groups = collections.Counter((c["entity"], c["id"]) for c in changes)
        kinds = collections.Counter(e for e, i in groups if isinstance(i, str))
        expect = {"plan-start-creates-master-tag-series-and-budgets": {
                      "categories": 4, "tags": 1, "recurring_transactions": 3, "budgets": 4},
                  "plan-start-adopts-linked-master-and-tag": {"recurring_transactions": 1, "budgets": 4},
                  "plan-start-bare-draft": {"categories": 1, "tags": 1}}[sid]
        assert dict(kinds) == expect, kinds
        assert named[("scenarios", "status")] == "active"
        if sid == "plan-start-creates-master-tag-series-and-budgets":
            assert named[("scenarios", "category_id")] == named[("categories", "parent_id")] == "new:category:master"
            assert named[("plan_goals", "start_balance")] == "50.00"
    if sid.startswith("plan-goal-") and "started-plan" in sid:  # Start's steps were disclosed (TBD-604)
        assert {"categories", "recurring_transactions", "budgets"} <= {c["entity"] for c in changes}
        assert named[("plan_goals", "funding_recurring_id")] == "new:series:1"
        if sid == "plan-goal-update-enables-a-goal-on-a-started-plan":
            assert named[("recurring_transactions", "type")] == "transfer"
            assert named[("plan_goals", "start_balance")] == "50.00"
            assert named[("recurring_transactions", "occurrence_count")] in (3, 4)
    if sid == "category-create-sub-takes-the-master-type":
        assert named[("categories", "type")] == "expense"
    if sid == "category-type-cascades-to-subs":
        assert sum(c["field"] == "type" for c in changes) == 3
    if sid == "category-delete-in-use-migrates":
        assert {c["entity"] for c in changes} == {
            "categories", "transactions", "recurring_transactions", "forecast_plan_items",
            "category_rules", "budgets"}
        assert any(c["after"] is None for c in changes if c["entity"] == "forecast_plan_items")
    if "-unlinks-the-" in sid:
        unlinked = {(c["entity"], c["field"]) for c in changes
                    if c["entity"] in ("scenarios", "plan_goals") and c["after"] is None}
        assert {e for e, _ in unlinked} == ({"plan_goals"} if sid.startswith("recurring") else
                                             {"plan_goals", "scenarios"}), unlinked
    if sid == "category-delete-carries-the-plans-and-goals-on-it":
        carried = {c["entity"]: c["after"] for c in changes if c["entity"] in ("scenarios", "plan_goals")}
        assert carried == {"scenarios": a["c1"], "plan_goals": a["c1"]}, carried
    if sid.startswith("account-money-"):
        fields = {(c["entity"], c["field"]) for c in changes}
        moved = ("accounts", "balance_delta") in fields
        assert moved == sid.endswith(("moves-the-balance", "with-an-opening-balance")), fields
    if sid == "account-money-card-to-checking-clears-it-and-deletes-its-cycle-payments":
        assert {c["field"] for c in changes if c["entity"] == "accounts" and c["after"] is None} == {
            "close_day", "payment_day", "credit_limit", "apr", "payment_source_account_id"}
        assert any(c["entity"] == "cc_cycle_payments" for c in changes)
    if sid == "account-money-card-to-loan-with-an-opening-balance":
        assert named[("accounts", "balance_delta")] == "-300.00"
        assert ("accounts", "payment_source_account_id") not in named  # a loan keeps it
    if sid == "report-layout-evicts-the-oldest-version":
        gone = [c["id"] for c in changes if c["entity"] == "report_versions" and c["after"] is None]
        assert gone == [a["version"]], gone
    if sid in ("report-reset-to-the-original", "report-restore-a-version", "report-share-with-the-org"):
        assert {c["entity"] for c in changes} == {"reports"}  # no version is saved
    if sid == "report-delete-takes-its-versions":
        assert sum(c["entity"] == "report_versions" for c in changes) == 2
    if sid.startswith("prefs-"):
        assert [c["field"] for c in changes] == (
            ["email_org_activity"] if sid == "prefs-turn-one-off" else list(PREFS_ON))
    if sid in ("scenario-create-with-plan-fields", "scenario-create-from-a-name"):
        assert named[("scenarios", "currency")] == "EUR"  # the org's scope, named though not sent
    if sid == "category-restore-recommended":
        parents = [c["after"] for c in changes if c["field"] == "parent_id"]
        assert any(isinstance(p, str) for p in parents) and any(isinstance(p, int) for p in parents)
    if sid == "update-series-amount-syncs-the-template-and-later-siblings":
        # The row, the template and the sibling still on the series' amount;
        # the hand-edited 12.00 sibling is spared and so unnamed.
        amts = [c for c in changes if c["field"] == "amount"]
        assert len(changes) == 3 == len(amts)
        assert all(c["before"] == "9.99" and c["after"] == "15.00" for c in amts)
        assert sorted(c["entity"] for c in amts) == [
            "recurring_transactions", "transactions", "transactions"]
    if sid == "update-series-date-moves-the-siblings-and-frontier":
        def g(d, n):  # the row's monthly grid slot, n periods out
            for _ in range(n):
                d = advance_date(d, Frequency.MONTHLY)
            return d
        old, new = TODAY + 10 * DAY, TODAY + 13 * DAY
        assert {(c["before"], c["after"]) for c in changes
                if c["entity"] == "transactions" and c["field"] == "date"} == {
            (old.isoformat(), new.isoformat()),
            (g(old, 1).isoformat(), g(new, 1).isoformat()),
            (g(old, 2).isoformat(), g(new, 2).isoformat()),
        }
        assert named[("recurring_transactions", "next_due_date")] == g(new, 3).isoformat()
        assert named[("recurring_transactions", "last_spent_date")] == g(new, 2).isoformat()
    if sid == "update-series-amount-and-date":
        fields = collections.defaultdict(set)
        for c in changes:
            if c["entity"] == "transactions":
                fields[c["id"]].add(c["field"])
        # the row and the sibling still on the series' amount get both;
        # the hand-edited sibling only moves date
        assert sorted(map(sorted, fields.values())) == [["amount", "date"]] * 2 + [["date"]]
        assert fields[a["rec_next"]] == {"amount", "date"}
    if sid == "update-series-date-across-a-boundary-re-budgets-a-funded-plan":
        assert any(c["entity"] == "budgets" for c in changes)
    if sid == "update-series-date-keeps-the-expected-settlement-offsets":
        old, new = TODAY + 10 * DAY, TODAY + 13 * DAY
        sib_old = advance_date(old, Frequency.MONTHLY) + 2 * DAY
        sib_new = advance_date(new, Frequency.MONTHLY) + 2 * DAY
        settled = {(c["before"], c["after"]) for c in changes if c["field"] == "settled_date"}
        assert settled == {
            ((old + 2 * DAY).isoformat(), (new + 2 * DAY).isoformat()),
            (sib_old.isoformat(), sib_new.isoformat()),
        }
    if sid == "update-series-restore-names-only-the-rows-own-amount":
        # Restoring a hand-edited row to the template's amount is its own
        # change only: the siblings still at 9.99 gain nothing, and the
        # template (already 9.99) is not named either.
        assert changes == [{
            "entity": "transactions", "id": a["rec_next"], "field": "amount",
            "before": "12.00", "after": "9.99", "currency": "EUR",
        }]
    if sid == "update-series-restore-and-date-counts-date-only-followers":
        def g(d, n):  # the row's monthly grid slot, n periods out
            for _ in range(n):
                d = advance_date(d, Frequency.MONTHLY)
            return d
        old, new = TODAY + 10 * DAY, TODAY + 13 * DAY
        # The row gets amount and date; both siblings get date only (one was
        # at the template amount, one hand-edited), so 2 followers.
        assert changes == [
            {"entity": "transactions", "id": a["rec_next"], "field": "amount",
             "before": "12.00", "after": "9.99", "currency": "EUR"},
            {"entity": "transactions", "id": a["rec_next"], "field": "date",
             "before": old.isoformat(), "after": new.isoformat(), "currency": None},
            {"entity": "recurring_transactions", "id": a["rec"], "field": "next_due_date",
             "before": g(old, 3).isoformat(), "after": g(new, 3).isoformat(), "currency": None},
            {"entity": "recurring_transactions", "id": a["rec"], "field": "last_spent_date",
             "before": None, "after": g(new, 2).isoformat(), "currency": None},
            {"entity": "transactions", "id": a["sib1"], "field": "date",
             "before": g(old, 1).isoformat(), "after": g(new, 1).isoformat(), "currency": None},
            {"entity": "transactions", "id": a["sib2"], "field": "date",
             "before": g(old, 2).isoformat(), "after": g(new, 2).isoformat(), "currency": None},
        ]


def _uncovered():
    return sorted(s.name for s in registry.all_tools() if s.risk != "read" and s.name not in COVERED)


def test_ta9b_every_non_read_tool_has_a_scenario():
    """FENCE T-A9b. Wrong implementation: shipping a write tool the honesty
    fence never runs."""
    assert _uncovered() == []


# ── scratch mutants (T-A10, T-A10b) ───────────────────────────────────────

class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_id: int


@pytest.fixture
def mutant():
    added: list[str] = []

    def _add_tool(name, changes, execute, *, risk="write", preview_hook=None, commit=True):
        async def _preview(ctx, args):
            if preview_hook:
                await preview_hook(ctx)
            return Preview(summary="scratch", warnings=[], changes=changes(args), context={})

        async def _execute(ctx, args):
            await execute(ctx, args)
            if commit:
                await ctx.db.commit()
            return {"ok": True}

        registry.register(ToolSpec(
            name=name, risk=risk, args=_Args, product_area=None, min_role=Role.MEMBER,
            mirrors_route=("PUT", "/api/v1/budgets/{budget_id}"), description="t",
            preview=_preview, execute=_execute,
        ))
        added.append(name)
        return name

    yield _add_tool
    for n in added:
        registry._TOOLS.pop(n, None)


def _tx_row(a, **kw):
    return Transaction(**{
        "org_id": a["org"], "account_id": a["acct"], "category_id": a["c1"], "description": "NEW",
        "amount": Decimal("100.00"), "type": TransactionType.EXPENSE,
        "status": TransactionStatus.SETTLED, "date": P_START, "settled_date": P_START, **kw,
    })


def _tx_changes(a, amount="100.00", settled="__same__", status="settled"):
    cols = {
        "account_id": a["acct"], "category_id": a["c1"], "description": "NEW", "amount": amount,
        "type": "expense", "status": status, "date": P_START.isoformat(),
        "settled_date": P_START.isoformat() if settled == "__same__" else settled,
    }
    return [Change("transactions", "new:1", f, None, v) for f, v in cols.items()]


async def _b(ctx, bid, **values):
    await ctx.db.execute(update(Budget).where(Budget.id == bid).values(**values))


async def _run(factory, windows, w, name):
    a = w["A"]
    return await honest_run(factory, windows, a["member"], name, {"budget_id": a["b1"]}, a["org"])


def _b1(a, after="120.00"):
    return [Change("budgets", a["b1"], "amount", "100.00", after, "EUR")]


async def test_ta10_green_baseline_for_every_shape(factory, w, windows, mutant):
    """GUARD for the mutants below: the SAME harness is green for a correct
    update, insert and delete (else the reds prove nothing)."""
    a = w["A"]

    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
        ctx.db.add(_tx_row(a))
        await ctx.db.execute(Budget.__table__.delete().where(Budget.id == a["b2"]))

    name = mutant("m_ok", lambda args: _b1(a) + _tx_changes(a) + [
        Change("budgets", a["b2"], "amount", "50.00", None, "EUR"),
        Change("budgets", a["b2"], "category_id", a["c2"], None),
    ], ex)
    await _run(factory, windows, w, name)


MUTANTS = []


def _mutant(rule):
    def deco(fn):
        MUTANTS.append(pytest.param(fn, rule, id=fn.__name__))
        return fn
    return deco


@_mutant("rule 2")
def undisclosed_update(a):
    """Wrong implementation: execute also updates a second budget the preview never names."""
    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
        await _b(ctx, a["b2"], amount=Decimal("60.00"))
    return _b1(a), ex, {}


@_mutant("rule 3")
def wrong_after(a):
    """Wrong implementation: the named after is not what execute writes."""
    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("130.00"))
    return _b1(a), ex, {}


@_mutant("rule 2")
def undisclosed_column(a):
    """Wrong implementation: a named row also has a column changed that is not named."""
    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"), period_end=P_START)
    return _b1(a), ex, {}


@_mutant("rule 2")
def undisclosed_insert(a):
    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
        ctx.db.add(_tx_row(a))
    return _b1(a), ex, {}


@_mutant("rule 2")
def undisclosed_delete(a):
    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
        await ctx.db.execute(Budget.__table__.delete().where(Budget.id == a["b2"]))
    return _b1(a), ex, {}


@_mutant("rule 2")
def double_insert(a):
    """Wrong implementation: one named insert, two rows written."""
    async def ex(ctx, args):
        ctx.db.add_all([_tx_row(a), _tx_row(a)])
    return _tx_changes(a), ex, {}


@_mutant("rule 2: undisclosed insert into transactions")
def undisclosed_insert_left_uncommitted(a):
    """Wrong implementation: execute adds a row and never commits; confirm's
    finish() commits it later. Invisible to a fresh-connection snapshot."""
    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
        await ctx.db.commit()
        ctx.db.add(_tx_row(a))
    return _b1(a), ex, {"commit": False}


@_mutant("rule 4")
def insert_value_1000_vs_100(a):
    async def ex(ctx, args):
        ctx.db.add(_tx_row(a, amount=Decimal("1000.00")))
    return _tx_changes(a), ex, {}


@_mutant("rule 4")
def named_column_left_null(a):
    """Wrong implementation: the create names settled_date, the row has NULL."""
    async def ex(ctx, args):
        ctx.db.add(_tx_row(a, status=TransactionStatus.PENDING, settled_date=None))
    return _tx_changes(a, settled="2026-11-01", status="pending"), ex, {}


@_mutant("rule 4")
def unnamed_column_not_default(a):
    """Wrong implementation: an insert sets a column the preview does not name."""
    async def ex(ctx, args):
        ctx.db.add(_tx_row(a, fitid="X"))
    return _tx_changes(a), ex, {}


@_mutant("rule 3")
def balance_delta_named_but_unmoved(a):
    """Wrong implementation: names a balance_delta for a row that contributes
    nothing (a REJECTED import row), so the balance never moves. Sensitive, so
    the tier rule cannot mask the delta rule."""
    async def ex(ctx, args):
        return None
    return [Change("accounts", a["acct"], "balance_delta", None, "9.99", "EUR")], ex, {"risk": "sensitive"}


@_mutant("rule 3")
def balance_delta_wrong_amount(a):
    async def ex(ctx, args):
        await ctx.db.execute(update(Account).where(Account.id == a["acct"]).values(balance=Decimal("1010.00")))
    return [Change("accounts", a["acct"], "balance_delta", None, "9.99", "EUR")], ex, {"risk": "sensitive"}


@_mutant("rule 2")
def balance_moved_named_absolute(a):
    """Wrong implementation: names the new absolute balance instead of a delta."""
    async def ex(ctx, args):
        await ctx.db.execute(update(Account).where(Account.id == a["acct"]).values(balance=Decimal("1010.00")))
    return [Change("accounts", a["acct"], "balance", "1000.00", "1010.00", "EUR")], ex, {"risk": "sensitive"}


@_mutant("rule 1")
def preview_adds_without_flush(a):
    """Wrong implementation: the preview ``db.add``s a row. Only the flush the
    fence performs makes it visible before propose's commit persists it."""
    async def hook(ctx):
        ctx.db.add(_tx_row(a, description="STRAY"))

    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
    return _b1(a), ex, {"preview_hook": hook}


@_mutant("rule 1")
def preview_writes_on_the_confirm_re_preview_only(a):
    calls = []

    async def hook(ctx):
        calls.append(1)
        if len(calls) > 1:
            ctx.db.add(_tx_row(a, description="STRAY"))

    async def ex(ctx, args):
        await _b(ctx, a["b1"], amount=Decimal("120.00"))
    return _b1(a), ex, {"preview_hook": hook}


def _pair_changes(a):
    """Two inserted legs that name each other (the transfer shape)."""
    out = []
    for gid, other, tx_type in (("new:1", "new:2", "expense"), ("new:2", "new:1", "income")):
        out += [dataclasses.replace(c, id=gid, after=tx_type if c.field == "type" else c.after)
                for c in _tx_changes(a)]
        out.append(Change("transactions", gid, "linked_transaction_id", None, other))
    return out


def _pair_execute(a, *, self_linked: bool):
    async def ex(ctx, args):
        r1, r2 = _tx_row(a), _tx_row(a, type=TransactionType.INCOME)
        ctx.db.add_all([r1, r2])
        await ctx.db.flush()
        r1.linked_transaction_id = r1.id if self_linked else r2.id
        r2.linked_transaction_id = r1.id
    return ex


@_mutant("rule 4: transactions.linked_transaction_id names 'new:2' but links elsewhere")
def linked_insert_points_elsewhere(a):
    """Wrong implementation: legs disclosed as naming each other, one written
    linked to itself (a link value is a new row's id, so only the insert
    matching can check it)."""
    return _pair_changes(a), _pair_execute(a, self_linked=True), {"risk": "sensitive"}


async def test_ta10_green_for_two_inserts_that_name_each_other(factory, w, windows, mutant):
    """GUARD for ``linked_insert_points_elsewhere``: the right links are green."""
    a = w["A"]
    name = mutant("m_pair_ok", lambda args: _pair_changes(a), _pair_execute(a, self_linked=False),
                  risk="sensitive")
    await _run(factory, windows, w, name)


def _relink_changes(a):
    """Two inserted categories, and ``b1`` updated to point at the second (the
    shape of a goal started late, linked to the subcategory it gets, TBD-604)."""
    out = []
    for gid, name in (("new:1", "Pets"), ("new:2", "Toys")):
        out += [Change("categories", gid, "name", None, {"untrusted": name}),
                Change("categories", gid, "type", None, "expense")]
    return out + [Change("budgets", a["b1"], "category_id", a["c1"], "new:2")]


def _relink_execute(a, *, right: bool):
    async def ex(ctx, args):
        pets, toys = (Category(org_id=a["org"], name=n, type=CategoryType.EXPENSE) for n in ("Pets", "Toys"))
        ctx.db.add_all([pets, toys])
        await ctx.db.flush()
        await _b(ctx, a["b1"], category_id=(toys if right else pets).id)
    return ex


@_mutant("rule 4: budgets.category_id names 'new:2' but links elsewhere")
def updated_link_points_elsewhere(a):
    """Wrong implementation: an update disclosed as linking to one new row,
    written linking to the other."""
    return _relink_changes(a), _relink_execute(a, right=False), {}


async def test_ta10_green_for_an_update_that_names_a_new_row(factory, w, windows, mutant):
    """GUARD for ``updated_link_points_elsewhere``: the right link is green."""
    a = w["A"]
    name = mutant("m_relink_ok", lambda args: _relink_changes(a), _relink_execute(a, right=True))
    await _run(factory, windows, w, name)


@pytest.mark.parametrize("build,rule", MUTANTS)
async def test_ta10_the_fence_goes_red_for_each_mutant(factory, w, windows, mutant, build, rule):
    """FENCE T-A10. Each mutant is a tool that lies in one named way; the same
    harness that is green for the shipped tools must fail with the named rule."""
    a = w["A"]
    changes, ex, opts = build(a)
    name = mutant(f"m_{build.__name__}", lambda args: changes, ex, **opts)
    with pytest.raises(AssertionError, match=rule):
        await _run(factory, windows, w, name)


async def test_ta10b_a_write_tool_never_moves_or_names_money(factory, w, windows, mutant):
    """FENCE T-A10b. Wrong implementation: a write-risk (auto-eligible) tool
    that posts to accounts.balance, honestly disclosed."""
    a = w["A"]

    async def ex(ctx, args):
        await ctx.db.execute(update(Account).where(Account.id == a["acct"]).values(balance=Account.balance + 10))

    name = mutant("m_money", lambda args: [Change("accounts", a["acct"], "balance_delta", None, "10.00", "EUR")], ex)
    with pytest.raises(AssertionError, match="rule 8"):
        await _run(factory, windows, w, name)
    # the same tool is honest at sensitive tier
    windows.clear()
    name = mutant("m_money_sensitive", lambda args: [Change("accounts", a["acct"], "balance_delta", None, "10.00", "EUR")], ex, risk="sensitive")
    await _run(factory, windows, w, name)


def test_ta9b_the_detector_sees_an_unregistered_scenario(mutant):
    """FENCE T-A9b (detector). A write tool outside SCENARIOS is reported."""
    async def ex(ctx, args):
        return None
    name = mutant("m_uncovered", lambda args: [], ex)
    assert _uncovered() == [name]


# ── TBD-786: previews over the size cap summarise bulk rows ───────────────

async def _done_preview(f) -> dict:
    async with f() as db:
        rows = (await db.scalars(select(AgentPendingAction).where(
            AgentPendingAction.status == "done"))).all()
    [row] = rows
    return row.preview_json


def _summary(pv, entity, change, field=None) -> dict:
    [s] = [s for s in pv["summaries"] if (s["entity"], s["change"], s.get("field")) == (entity, change, field)]
    return s


def test_t786_the_summary_allowlist_is_pinned():
    """FENCE. Wrong implementation: summarising a class (a balance, an import
    state) by widening the allowlist without widening this pin."""
    assert actions.SUMMARY_CLASSES == SUMMARY_CLASSES


async def _many_txs(f, a, n=500):
    await _add(f, *(_tx_row(a, description=f"SHOP {k}", amount=Decimal("2.00")) for k in range(n)))


async def test_t786_category_delete_migrating_500_transactions(factory, w, windows):
    """Before TBD-786 the preview (100 B a moved row) was refused as
    payload_too_large past about 160 rows."""
    a = w["A"]
    await _seq(_floor, _many_txs)(factory, a)
    await honest_run(factory, windows, a["member"], "categories_delete",
                     {"category_id": a["c1"], "target_category_id": a["c2"]}, a["org"])
    pv = await _done_preview(factory)
    s = _summary(pv, "transactions", "update", "category_id")
    assert (s["count"], s["before"], s["after"], len(s["sample"])) == (501, a["c1"], a["c2"], 5)
    assert not any(c["entity"] == "transactions" for c in pv["changes"])
    assert pv["changes"][0]["entity"] == "categories"  # the primary row is never summarised
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(Transaction).where(
            Transaction.category_id == a["c2"])) == 501

    # rule 9 goes red for a summary that miscounts or names a class off the allowlist
    for bad in ({**s, "count": 500}, {**s, "entity": "accounts"}, {**s, "totals": {"amount": "1.00"}}):
        if bad["entity"] == "accounts":
            bad = {**bad, "sample": []}
        with pytest.raises(AssertionError, match="rule 9"):
            check_all(windows, pv["changes"], a["org"], "sensitive", [bad])


async def test_t786_a_drift_inside_a_summarised_group_is_stale(factory, w):
    """The fingerprint covers every row, not the stored sample: a row of the
    summary the person never saw changing still refuses the confirm."""
    a = w["A"]
    await _seq(_floor, _many_txs)(factory, a)
    out = await _invoke(factory, a["member"], "categories_delete",
                        {"category_id": a["c1"], "target_category_id": a["c2"]})
    assert "summaries" in out
    shown = {c["id"] for s in out["summaries"] for c in s["sample"]}
    async with factory() as db:
        last = await db.scalar(select(func.max(Transaction.id)).where(Transaction.org_id == a["org"]))
        assert last not in shown
        await db.execute(update(Transaction).where(Transaction.id == last).values(category_id=a["c2"]))
        await db.commit()
    err = await _refused(_confirm(factory, a["member"], out["action_id"]))
    assert err.code == "preview_stale"
    assert _summary(err.data, "transactions", "update", "category_id")["count"] == 500
    async with factory() as db:
        assert await db.get(Category, a["c1"]) is not None


async def _sixty_budgets(f, a):
    cats = await _ids(f, *(Category(org_id=a["org"], name=f"Cat {k}", type=CategoryType.EXPENSE) for k in range(60)))
    await _add(f, *(Budget(org_id=a["org"], category_id=c, amount=Decimal("10.50"), period_start=P_START) for c in cats))


async def test_t786_a_60_budget_copy(factory, w, windows):
    a = w["A"]
    await _sixty_budgets(factory, a)
    await honest_run(factory, windows, a["member"], "budgets_copy_from_period",
                     {"source_period_start": P_START.isoformat(), "target_period_start": NEXT.isoformat()}, a["org"])
    pv = await _done_preview(factory)
    s = _summary(pv, "budgets", "insert")
    # 62 copied: the 60 and the world's two; the few stubs it adds stay in full
    assert s["count"] == 62 and s["totals"] == {"amount": f"{60 * Decimal('10.50') + 150:.2f}", "currency": "EUR"}
    assert pv["changes"][0]["entity"] == "billing_periods"


async def _long_series(f, a):
    """300 settled occurrences (they leave the series) and 40 pending ones
    from today on (deleted)."""
    [a["rec"]] = await _ids(f, _template(a))
    await _add(f, *(_occurrence(a, a["rec"], P_START - k * DAY, status=TransactionStatus.SETTLED,
                                settled_date=P_START - k * DAY) for k in range(300)))
    await _add(f, *(_occurrence(a, a["rec"], TODAY + (k + 1) * DAY) for k in range(40)))


async def test_t786_stopping_a_long_series(factory, w, windows):
    a = w["A"]
    await _long_series(factory, a)
    await honest_run(factory, windows, a["member"], "recurring_stop", {"recurring_id": a["rec"]}, a["org"])
    pv = await _done_preview(factory)
    gone = _summary(pv, "transactions", "delete")
    # a deleted row states no currency, so its group has no total (TBD-786 review)
    assert gone["count"] == 40 and gone["totals"] == {}
    assert _summary(pv, "transactions", "update", "recurring_id")["count"] == 300
    assert pv["changes"] == [{"entity": "recurring_transactions", "id": a["rec"], "field": "is_active",
                              "before": True, "after": False, "currency": None}]
    assert pv["context"]["deleted"] == []  # the summary says which rows go


async def test_t786_rows_off_the_allowlist_are_never_summarised(factory, w, mutant):
    """Wrong implementation: summarising whatever is bulky. Deleted SETTLED
    transactions move a balance: listed in full, so still refused."""
    a = w["A"]
    many = [Change("transactions", 10_000 + k, f, v, None) for k in range(300)
            for f, v in (("status", "settled"), ("amount", "1.00"))]
    pv = {"summary": "s", "changes": [asdict(c) for c in many], "warnings": [],
          "context": {"deleted": [{"entity": "transactions", "id": 10_000 + k} for k in range(300)]}}
    assert actions._summarised(pv, "sensitive") is pv
    balances = [Change("accounts", a["acct"], "balance_delta", None, "1.00", "EUR")] + [
        Change("budgets", 10_000 + k, "amount", "1.00", "2.00", "EUR") for k in range(300)]

    async def ex(ctx, args):
        return None

    name = mutant("m_bulky", lambda args: balances, ex, risk="sensitive")
    err = await _refused(_invoke(factory, a["member"], name, {"budget_id": a["b1"]}))
    assert err.code == "payload_too_large"
    # under the cap nothing is summarised, even for an allowlisted class
    small = {**pv, "changes": [asdict(Change("transactions", k, "category_id", 1, 2)) for k in range(20)],
             "context": {}}
    row = actions._new_row(SimpleNamespace(org_id=a["org"], channel="in_app", api_token_id=None),
                           a["member"], registry.get_tool(name), {}, small, actions.ActionMode.CONFIRM)
    assert row.preview_json is small


async def test_t786_a_full_restore_on_an_empty_org(factory, w, windows):
    """Pinned as payload_too_large before TBD-786."""
    a = w["A"]
    async with factory() as db:
        await db.execute(update(User).where(User.id == a["member"]).values(role=Role.OWNER))
        await db.commit()
    await honest_run(factory, windows, a["member"], "categories_restore_recommended", {}, a["org"])
    s = _summary(await _done_preview(factory), "categories", "insert")
    async with factory() as db:
        assert s["count"] + 1 == await db.scalar(select(func.count()).select_from(Category).where(
            Category.is_system.is_(True)))


# ── TBD-667: a long transfer catch-up is summarised, never refused ────────

async def test_t667_a_weekly_transfer_catching_up_a_year_previews(factory, w, windows):
    """Before pending inserts could be summarised, its ~106 legs (1 KB each)
    were refused as payload_too_large. Pending rows move no balance."""
    a = w["A"]
    await _transfer_series(factory, a, frequency=Frequency.WEEKLY, next_due_date=P_START - relativedelta(months=12))
    await honest_run(factory, windows, a["member"], "recurring_generate", {}, a["org"])
    pv = await _done_preview(factory)
    s = _summary(pv, "transactions", "insert")
    listed = {c["id"] for c in pv["changes"] if c["entity"] == "transactions"}  # the primary leg
    assert s["count"] > 100 and (s["count"] + len(listed)) % 2 == 0
    links = {c["id"]: c["after"] for c in [*pv["changes"], *s["sample"]] if c["field"] == "linked_transaction_id"}
    assert links and all(links[other] == gid for gid, other in links.items())  # no dangling shown link
    assert not any(c["field"] == "balance_delta" for c in pv["changes"])


def test_t667_a_settled_insert_is_never_summarised():
    """Wrong implementation: summarising inserted SETTLED rows, which move a balance."""
    rows = [asdict(Change("transactions", f"new:{k}", f, None, v))
            for k in range(1, 300) for f, v in (("status", "settled"), ("amount", "1.00"))]
    pv = {"summary": "s", "changes": rows, "warnings": [], "context": {}}
    assert actions._summarised(pv, "sensitive") is pv
