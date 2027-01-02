"""The two multi-row transaction tools: batch create and bulk update (TBD-671).

Hand-written, because the route factory cannot build either: ``POST /batch``
takes a raw ``Request`` and ``POST /bulk-update`` commits row by row, creating
tags on the way. REST reports a row that fails and keeps the rest; an agent's
confirm applies exactly what its preview named or nothing, in one transaction:

* the preview refuses the whole call if any row would not take every field,
  naming each such row, so there is no partial outcome to describe;
* execute runs the same service functions with their commits and best-effort
  branches off, and commits once. Any failure raises, and ``actions.confirm``
  rolls back.

A linked row, and a series row whose category or account would change, are
refused: the service writes the partner, or the template and its pending
occurrences, as the single-row tools refuse them too.

Tags follow the shared-dictionary ruling (``tag_tools``): a new name that would
reach the cross-org dictionary is refused before any write.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from pydantic import Field
from sqlalchemy import select

from app.agent.actions import (
    MAX_PREVIEW_BYTES, _canonical, _preview_dict, _summarised, listed_in_full,
)
from app.agent.registry import Change, Preview, ToolContext, ToolError, ToolSpec, register
from app.agent.route_tool import _disclose, _session_factory, refusals, route_tool
from app.agent.sensitive_tools import (
    CONFIRM,
    MONEY,
    ROUTER,
    SETTLED,
    _add,
    _add_edit,
    _balance_changes,
    _currencies,
    _delete_plan_cascade,
    _lock_rows,
    _money_after,
    _priced,
    _rule_change,
    _signed,
)
from app.agent.tag_tools import _ensure_local, _tag_insert, _tags_by_name
from app.models import Account, Category, Transaction
from app.models.tag import Tag, TransactionTag
from app.models.transaction import TransactionType
from app.models.user import Role
from app.routers.transactions import record_batch_audit
from app.schemas.import_batch import BatchTransactionRow, BatchTransactionsRequest
from app.schemas.transaction import BulkUpdateRequest, BulkUpdateResponse, TransactionUpdate
from app.services import tag_service, transaction_batch_service, transaction_service
from app.services.category_rules_service import normalize_description
from app.services.exceptions import ConflictError, ValidationError
from app.services.transaction_filters import is_reportable_transaction

_COLUMNS = Transaction.__table__.c
SHOWN = 20  # descriptions the confirm card names the rows by
RULES = "Also updates the organization's categorization rules for these descriptions."


def _refuse(reasons: dict[str, list[int]], noun: str) -> None:
    """Refuse the call, naming every row that cannot take it, by reason."""
    if reasons:
        raise ToolError(
            "invalid_arguments",
            "; ".join(f"{why} ({noun} {', '.join(map(str, ids))})" for why, ids in reasons.items()),
            data={"refused": [{"reason": why, "ids": ids} for why, ids in reasons.items()]},
        )


async def _lock_accounts(ctx: ToolContext, ids: Iterable[int]) -> None:
    """In id order, before any row moves one: two confirms then never wait on
    each other's accounts in a circle."""
    await ctx.db.execute(
        select(Account.id).where(Account.id.in_(set(ids)), Account.org_id == ctx.org_id)
        .order_by(Account.id).with_for_update()
    )


async def _rule_changes(ctx: ToolContext, learned: Iterable[tuple[str, int]]) -> list[Change]:
    """One Change per rule: rows sharing a description teach one rule, and the
    last of them wins."""
    last = {normalize_description(description): (description, cid) for description, cid in learned}
    return [c for description, cid in last.values() for c in await _rule_change(ctx, description, cid)]


# ── transactions_batch_create ─────────────────────────────────────────────

# Without the request models' docstrings, which the chat would pay for in
# every round this domain is loaded.
class _BatchRow(BatchTransactionRow):
    pass


class BatchCreateArgs(BatchTransactionsRequest):
    rows: list[_BatchRow] = Field(min_length=1, max_length=500)


_CREATED = ("account_id", "category_id", "description", "amount", "type", "status", "date", "settled_date")
TOO_MANY = "Too many rows to list in one preview. Send fewer rows per call."


async def _batch_preview(ctx: ToolContext, args: BatchCreateArgs) -> Preview:
    await _lock_accounts(ctx, (r.transaction.account_id for r in args.rows))
    reasons: dict[str, list[int]] = defaultdict(list)
    for row in args.rows:
        tx = row.transaction
        try:
            await transaction_service.validate_account(ctx.db, tx.account_id, ctx.org_id)
            await transaction_service.validate_category_for_type(
                ctx.db, tx.category_id, ctx.org_id, TransactionType(tx.type),
            )
        except ValidationError as exc:
            reasons[exc.detail].append(row.row_number)
    _refuse(reasons, "rows")

    currencies = await _currencies(ctx, {r.transaction.account_id for r in args.rows})
    changes: list[Change] = []
    deltas: dict[int, Decimal] = {}
    for k, row in enumerate(args.rows, 1):
        tx = row.transaction
        values = {f: _disclose(_COLUMNS[f], getattr(tx, f)) for f in _CREATED}
        if tx.status == SETTLED.value:
            values["settled_date"] = values["settled_date"] or values["date"]
            _add(deltas, tx.account_id, _signed(tx.amount, tx.type))
        changes += _priced(
            [Change("transactions", f"new:{k}", f, None, v) for f, v in values.items() if v is not None],
            {f"new:{k}": currencies.get(tx.account_id)},
        )
    money = await _balance_changes(ctx, deltas)
    rules = await _rule_changes(ctx, ((r.transaction.description, r.transaction.category_id) for r in args.rows))
    return listed_in_full(Preview(
        summary=f"Create {len(args.rows)} transactions",
        changes=changes + money + rules,
        warnings=([MONEY] if money else []) + ([RULES] if rules else []),
    ), TOO_MANY)


async def _batch_execute(ctx: ToolContext, args: BatchCreateArgs) -> dict:
    out = await transaction_batch_service.create_batch(ctx.db, ctx.org_id, args, all_or_nothing=True)
    await ctx.db.commit()
    await record_batch_audit(
        _session_factory(ctx), ctx.user, row_count=len(args.rows), response=out, ip_address=None,
    )
    return out.model_dump(mode="json")


register(ToolSpec(
    name="transactions_batch_create", risk="sensitive", args=BatchCreateArgs,
    product_area=None, min_role=Role.MEMBER,
    mirrors_route=("POST", "/api/v1/transactions/batch"),
    description=(
        "Create several income or expense transactions at once, all or none; row_number is yours, "
        "unique per row. Settled ones move their account's balance, and each category teaches the "
        "categorization rule for its description. Send at most about 12 rows per call: a longer list is "
        f"refused as too large to preview. {CONFIRM}"
    ),
    preview=_batch_preview, execute=_batch_execute,
))


# ── transactions_bulk_update ──────────────────────────────────────────────

LINKED = "linked to another transaction (a transfer or an import match); it cannot be changed in bulk"
SERIES = "in a recurring series, whose category or account would change with it; edit the series instead"
_FIELDS = {
    "category_id": "category", "status": "status", "account_id": "account", "date": "date",
    "settled_date": "settlement date", "tags": "tags",
}


@dataclass(frozen=True)
class _Row:
    tx: Transaction
    body: TransactionUpdate | None  # what ``update_transaction`` receives
    after: dict  # the values the row then holds, for the fields an update can change
    tags: list[str] | None  # the row's whole tag set after the merge, or None: untouched
    linked: set[str]  # the tag names it has now

    def changed(self) -> bool:
        """Read before the update runs: ``tx`` is the live row."""
        return any(getattr(self.tx, f) != v for f, v in self.after.items()) or (
            self.tags is not None and set(self.tags) != self.linked
        )


async def _linked_tags(ctx: ToolContext, ids: list[int]) -> dict[int, list[str]]:
    """Each row's tag names. A locking read: a plain one answers from the
    transaction's snapshot, and the merge would drop a tag added since."""
    out: dict[int, list[str]] = defaultdict(list)
    for tx_id, name in await ctx.db.execute(
        select(TransactionTag.transaction_id, Tag.name_normalized)
        .join(Tag, Tag.id == TransactionTag.tag_id)
        .where(TransactionTag.transaction_id.in_(ids), Tag.org_id == ctx.org_id)
        .order_by(TransactionTag.transaction_id, TransactionTag.tag_id)
        .with_for_update()
    ):
        out[tx_id].append(name)
    return out


async def _bulk_rows(ctx: ToolContext, args: BulkUpdateRequest) -> list[_Row]:
    """Lock the rows and resolve what each becomes, or refuse the call. Run by
    the preview and again by execute, under the same locks."""
    names = tag_service.replacement_tag_names(args.tags or [])
    ids = sorted(set(args.ids))
    txs = await _lock_rows(ctx, set(ids))
    if missing := [i for i in ids if i not in txs]:
        raise ToolError(
            "not_found", f"Transactions not found: {', '.join(map(str, missing))}", data={"ids": missing},
        )
    await _lock_accounts(ctx, {t.account_id for t in txs.values()} | ({args.account_id} - {None}))
    if args.account_id is not None:
        await transaction_service.validate_account(ctx.db, args.account_id, ctx.org_id)
    linked = await _linked_tags(ctx, ids) if names else {}

    rows: list[_Row] = []
    reasons: dict[str, list[int]] = defaultdict(list)
    for i in ids:
        try:
            rows.append(await _bulk_row(ctx, txs[i], args, names, linked.get(i, [])))
        except (ValidationError, ConflictError) as exc:
            reasons[exc.detail].append(i)
    _refuse(reasons, "transactions")
    return rows


async def _bulk_row(
    ctx: ToolContext, tx: Transaction, args: BulkUpdateRequest, names: list[str], linked: list[str],
) -> _Row:
    if tx.is_manual_adjustment:
        raise ValidationError("Manual balance adjustments cannot be edited")
    if tx.linked_transaction_id is not None:
        raise ConflictError(LINKED)
    if tx.recurring_id is not None and (
        args.category_id not in (None, tx.category_id) or args.account_id not in (None, tx.account_id)
    ):
        raise ConflictError(SERIES)
    plan = transaction_service.plan_bulk_row(
        tx, None, category_id=args.category_id, status=args.status, account_id=args.account_id,
        date=args.date, settled_date=args.settled_date,
    )
    if plan.skip is not None or plan.notes:
        raise ConflictError("; ".join([*([plan.skip] if plan.skip else []), *plan.notes]))
    body = TransactionUpdate(**plan.update) if plan.update else None
    after: dict = {}
    if body is not None:
        transaction_service.refuse_bound_money_change(tx, body)
        if body.category_id is not None:
            await transaction_service.validate_category_for_type(ctx.db, body.category_id, ctx.org_id, tx.type)
        status, _, _, account_id, settled = await _money_after(ctx, tx, body)
        after = {
            "category_id": tx.category_id if body.category_id is None else body.category_id,
            "status": status, "account_id": account_id,
            "date": tx.date if body.date is None else body.date, "settled_date": settled,
        }
        if settled is not None and settled < after["date"]:
            raise ValidationError("settled_date must be on or after date")
    tags = tag_service.replacement_tag_names([*linked, *names]) if names else None
    return _Row(tx, body, after, tags, set(linked))


async def _tag_changes(ctx: ToolContext, args: BulkUpdateRequest, rows: list[_Row]) -> list[Change]:
    """The tags the call creates, once each, then the links it adds. A link to
    a new tag names its transaction too: neither has an id to show yet."""
    names = tag_service.replacement_tag_names(args.tags or [])
    if not names:
        return []
    existing = await _tags_by_name(ctx, names)
    # Tags and links share one numbering, so every reference is unique.
    new = {n: f"new:{k}" for k, n in enumerate((n for n in names if n not in existing), 1)}
    await _ensure_local(ctx, adding=set(new))
    changes = [c for name, ref in new.items() for c in _tag_insert(ctx, ref, name, name)]
    count = len(new)
    for row in rows:
        for name in names:
            if name in row.linked:
                continue
            if name in existing:
                tag_id = existing[name].id
                changes.append(Change("transaction_tags", [row.tx.id, tag_id], "tag_id", None, tag_id))
                continue
            count += 1
            changes += [Change("transaction_tags", f"new:{count}", "transaction_id", None, row.tx.id),
                        Change("transaction_tags", f"new:{count}", "tag_id", None, new[name])]
    return changes


def _described(rows: list[Transaction]) -> str:
    """The rows' descriptions, as the card's subject line (user text: it goes
    in the context, wrapped)."""
    more = len(rows) - SHOWN
    return ", ".join(tx.description for tx in rows[:SHOWN]) + (f" and {more} more" if more > 0 else "")


async def _bulk_preview(ctx: ToolContext, args: BulkUpdateRequest) -> Preview:
    asked = await _bulk_rows(ctx, args)
    rows = [r for r in asked if r.changed()]
    if not rows:
        raise ToolError("no_change", "the transactions already have these values")
    # A row whose category changes leads: the card names the categories of the
    # first change only.
    rows.sort(key=lambda r: r.after.get("category_id", r.tx.category_id) == r.tx.category_id)
    fields: list[Change] = []
    deltas: dict[int, Decimal] = {}
    learned: list[tuple[str, int]] = []
    for row in rows:
        tx = row.tx
        for f, value in row.after.items():
            before, after = _disclose(_COLUMNS[f], getattr(tx, f)), _disclose(_COLUMNS[f], value)
            if before != after:
                fields.append(Change("transactions", tx.id, f, before, after))
        if row.body is None:
            continue
        _add_edit(deltas, tx, row.after["status"], tx.type, tx.amount, row.after["account_id"])
        if row.after["category_id"] != tx.category_id and is_reportable_transaction(tx):
            learned.append((tx.description, row.after["category_id"]))
    tags = await _tag_changes(ctx, args, rows)
    money = await _balance_changes(ctx, deltas)
    rules = await _rule_changes(ctx, learned)
    warnings = ([MONEY] if money else []) + ([RULES] if rules else [])
    if same := len(asked) - len(rows):
        warnings.append(f"{same} of the {len(asked)} transactions already have these values and stay as they are.")
    context: dict = {"description": _described([r.tx for r in rows])}
    if fields and fields[0].field == "category_id":
        names = dict((await ctx.db.execute(select(Category.id, Category.name).where(
            Category.org_id == ctx.org_id, Category.id.in_([fields[0].before, fields[0].after]),
        ))).all())
        context["from"] = {"category_name": names.get(fields[0].before)}
        context["to"] = {"category_name": names.get(fields[0].after)}
    labels = ", ".join(label for f, label in _FIELDS.items() if getattr(args, f))
    return Preview(
        summary=f"Change the {labels} of {len(rows)} transaction{'s' if len(rows) > 1 else ''}",
        changes=fields + tags + money + rules, warnings=warnings, context=context,
    )


async def _bulk_execute(ctx: ToolContext, args: BulkUpdateRequest) -> dict:
    asked = await _bulk_rows(ctx, args)
    rows = [r for r in asked if r.changed()]  # decided before the first write
    with refusals():
        for row in rows:
            if row.body is not None:
                await transaction_service.update_transaction(ctx.db, ctx.org_id, row.tx.id, row.body, commit=False)
            if row.tags is not None:
                await tag_service.set_transaction_tags(
                    ctx.db, org_id=ctx.org_id, transaction_id=row.tx.id, tag_names=row.tags,
                    created_by_user_id=ctx.user.id, allow_dictionary_changes=False,
                )
    await ctx.db.commit()
    return BulkUpdateResponse(
        requested_count=len(asked), updated_count=len(rows), skipped=[],
    ).model_dump(mode="json")


register(ToolSpec(
    name="transactions_bulk_update", risk="sensitive", args=BulkUpdateRequest,
    product_area=None, min_role=Role.MEMBER,
    mirrors_route=("POST", "/api/v1/transactions/bulk-update"),
    description=(
        "Set the same category, status, account, date or settlement date on several transactions, or add "
        "tags to them (missing tags are created), all or none. Refused, naming the rows, if any of them "
        "cannot take every field: linked transactions, manual balance adjustments, and occurrences of a "
        "recurring series for a new category, account or date. If the preview is too large, send fewer. "
        f"{CONFIRM}"
    ),
    preview=_bulk_preview, execute=_bulk_execute,
))


# ── transactions_bulk_delete ───────────────────────────────────────────────
#
# Route-bound like the single delete's sibling tools: ``plan_bulk_delete``
# decides on the same ascending lock set ``bulk_delete_transactions`` takes,
# and ``_delete_plan_cascade`` renders it the way ``transactions_delete``
# renders its plan — every deleted row named (the single delete names its own
# through ``describe``), plus tags, demotions, unlinks, reverts and counters.


async def _bulk_delete_preview(ctx: ToolContext, args) -> Preview:
    ids = list(dict.fromkeys(args.ids))
    plan = await transaction_service.plan_bulk_delete(ctx.db, ctx.org_id, ids)
    if plan is None or not plan.deleted:
        raise ToolError(
            "not_found",
            f"No deletable transactions in: {', '.join(map(str, ids))}",
            data={"ids": ids},
        )
    changes = await _delete_plan_cascade(ctx, plan, named=set())
    accounts = {c.id: c.before for c in changes if c.entity == "transactions" and c.field == "account_id"}
    cur = await _currencies(ctx, set(accounts.values()))
    changes = _priced(changes, {rid: cur.get(aid) for rid, aid in accounts.items()})
    gone = sorted(plan.deleted)
    cascaded = sorted(set(gone) - set(ids))
    warnings = ["A delete cannot be undone."]
    if missing := [i for i in plan.skipped_ids if i not in plan.skipped_adjustment_ids]:
        warnings.append(
            f"{len(missing)} transaction id(s) not found and skipped: {', '.join(map(str, missing))}"
        )
    if plan.skipped_adjustment_ids:
        warnings.append(
            f"{len(plan.skipped_adjustment_ids)} manual balance adjustment(s) cannot be deleted "
            f"and are skipped: {', '.join(map(str, plan.skipped_adjustment_ids))}"
        )
    if cascaded:
        warnings.append(
            f"{len(cascaded)} transfer leg(s) are deleted too: {', '.join(map(str, cascaded))}"
        )
    if demoted := len(plan.settlement.demoted):
        warnings.append(
            f"{demoted} matched import row(s) pointing at them will be marked rejected, "
            "which cannot be undone."
        )
    if any(c.field == "balance_delta" for c in changes):
        warnings.append(MONEY)
    deleted_ctx = [{"entity": "transactions", "id": rid} for rid in gone] + [
        {"entity": "transaction_tags", "id": c.id} for c in changes if c.entity == "transaction_tags"
    ]
    n = len(set(gone) & set(ids))
    pv = Preview(
        summary=(
            f"Delete {n} transaction{'s' if n != 1 else ''}"
            + (f" and {len(cascaded)} transfer leg{'s' if len(cascaded) != 1 else ''}" if cascaded else "")
        ),
        changes=changes,
        warnings=warnings,
        context={
            "deleted": deleted_ctx,
            "description": _described([plan.deleted[i] for i in gone]),
        },
    )
    # ``_new_row``'s check, run early so the refusal says what to do: pending
    # deletes summarise to a sample and totals (they fit the 16 KB cap at any
    # count the route's own 500-id limit allows), settled ones do not -- about
    # 23 named settled deletes reach it.
    preview_dict = _preview_dict(pv)
    if len(_canonical(preview_dict).encode()) > MAX_PREVIEW_BYTES and len(
            _canonical(_summarised(preview_dict, "sensitive")).encode()) > MAX_PREVIEW_BYTES:
        raise ToolError(
            "payload_too_large",
            "Too many transactions to show in one confirmation: select fewer "
            "(about 23 settled transactions fit in one)",
        )
    return pv


register(route_tool(
    name="transactions_bulk_delete", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/bulk-delete",
    fields=("ids",), required=("ids",),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Delete several transactions at once, all or none. A settled one gives its amount back to "
        "its account; one leg of a transfer deletes the other; matched import rows pointing at a "
        "deleted row are marked rejected. Missing ids and manual balance adjustments are skipped "
        f"and named. Cannot be undone. {CONFIRM}"
    ),
    preview=_bulk_delete_preview,
))
