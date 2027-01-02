"""The sensitive transaction tools, including transfer pair and unpair.

These tools require browser confirmation. ``actions.confirm`` refuses an MCP confirm with
``requires_browser_confirmation``; the person applies the change in the app.

Each is route-bound (``app.agent.route_tool``): execute runs the REST handler.
Each preview names every row the confirm changes (fenced by
``tests/agent/test_agent_honesty.py``): every balance it moves as an
``accounts.balance_delta``, a learned category rule, a cascaded transfer leg,
the rows a delete demotes or unlinks, and the import-batch counters.
"""
from __future__ import annotations

import datetime
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import func, select

from app.agent.registry import Change, Preview, ToolContext, ToolError, register
from app.agent.route_tool import CascadeDisclosure, route_tool
from app.models import Account, Category, Transaction
from app.models.category import CategoryType
from app.models.category_rule import CategoryRule
from app.models.import_batch import ImportBatch, ImportBatchStatus
from app.models.tag import TransactionTag
from app.models.transaction import TransactionStatus, TransactionType
from app.models.user import Role
from app.routers import transactions as transactions_router
from app.schemas.transaction import (
    ConvertToTransferRequest,
    PromoteToRecurringRequest,
    TransactionPairRequest,
    TransferCreate,
)
from app.services import recurring_service, transaction_service
from app.services.category_rules_service import normalize_description
from app.services.currency_service import normalise_currency
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app.services.recurring_service import _validate_skip_candidate
from app.services.reconciliation_service import PENDING_STATES
from app.services.transaction_filters import (
    REVERTED_RECONCILIATION_STATES,
    contributes_to_cached_balance,
    is_reciprocal_pair,
)

MONEY = "Moves money: the account balances listed here change."
CONFIRM = "Returns a preview; nothing changes until the user confirms it in the app."
SETTLED = TransactionStatus.SETTLED
ROUTER = transactions_router.router


def _signed(amount: Decimal, tx_type: TransactionType | str) -> Decimal:
    return amount if TransactionType(tx_type) == TransactionType.INCOME else -amount


def _iso(d: datetime.date | None) -> str | None:
    return d.isoformat() if d is not None else None


def _add(deltas: dict[int, Decimal], account_id: int, amount: Decimal) -> None:
    deltas[account_id] = deltas.get(account_id, Decimal("0")) + amount


def _add_edit(
    deltas: dict[int, Decimal], tx: Transaction, status: TransactionStatus,
    tx_type: TransactionType, amount: Decimal, account_id: int,
) -> None:
    """What editing the UNLINKED row ``tx`` to these values moves."""
    if not contributes_to_cached_balance(tx, None):
        return
    if tx.status == SETTLED:
        _add(deltas, tx.account_id, -_signed(tx.amount, tx.type))
    if status == SETTLED:
        _add(deltas, account_id, _signed(amount, tx_type))


async def _currencies(ctx: ToolContext, account_ids) -> dict[int, str]:
    rows = await ctx.db.execute(
        select(Account.id, Account.currency)
        .where(Account.id.in_(list(account_ids)), Account.org_id == ctx.org_id)
    )
    return dict(rows.all())


async def _balance_changes(ctx: ToolContext, deltas: dict[int, Decimal]) -> list[Change]:
    """One ``balance_delta`` per account that moves, in account id order."""
    cur = await _currencies(ctx, deltas)
    return [
        Change("accounts", aid, "balance_delta", None, f"{d:.2f}", cur.get(aid))
        for aid, d in sorted(deltas.items()) if d
    ]


def _priced(changes: list[Change], currency_of: dict) -> list[Change]:
    """Every ``amount`` change carries its row's currency (row id -> code)."""
    # Built directly, not by ``dataclasses.replace`` (fenced app-wide by
    # tests/test_complete_roster_single_construction_site.py).
    return [
        Change(c.entity, c.id, c.field, c.before, c.after, currency_of.get(c.id))
        if c.field == "amount" else c
        for c in changes
    ]


async def _rule_change(ctx: ToolContext, description: str, category_id: int) -> list[Change]:
    """The category rule ``create_transaction`` learns from a manual create:
    keyed by the normalized description, most recent pick wins."""
    token = normalize_description(description)
    if not token:
        return []
    current = await ctx.db.scalar(
        select(CategoryRule.category_id)
        .where(CategoryRule.org_id == ctx.org_id, CategoryRule.normalized_token == token)
        .execution_options(populate_existing=True)
    )
    return [Change("category_rules", {"untrusted": token}, "category_id", current, category_id)]


RULE = "Also updates the organization's categorization rule for this description."


# ── transactions_update_money ─────────────────────────────────────────────
#
# The four ``PUT /transactions/{id}`` fields ``transactions_update`` leaves
# out because they move ``accounts.balance``, and (TBD-791) a pending row's
# expected settlement date, which schedules when auto-settle moves it. Refused here, as the service
# would write beyond the row: a linked row (a transfer leg mirrors its amount
# to the partner; a matched import row's amount is outside the balance), and
# an account move inside a recurring series (it moves the template and every
# pending sibling).

async def _money_after(ctx: ToolContext, tx: Transaction, args) -> tuple:
    """(status, type, amount, account_id, settled_date) once the update runs,
    resolved as ``update_transaction`` resolves them."""
    sent = args.model_fields_set
    status = TransactionStatus(args.status) if "status" in sent else tx.status
    tx_type = TransactionType(args.type) if "type" in sent else tx.type
    amount = args.amount if "amount" in sent else tx.amount
    account_id = args.account_id if "account_id" in sent else tx.account_id
    date = args.date if "date" in sent else tx.date
    if status == SETTLED:
        if args.settled_date is not None:
            settled = args.settled_date
        elif tx.status == SETTLED:
            settled = tx.settled_date
        else:
            settled = await transaction_service.default_settled_date(
                ctx.db,
                account_id=account_id,
                date=date,
                expected=None if "settled_date" in sent else tx.settled_date,
                linked=tx.linked_transaction_id is not None,
            )
    elif "settled_date" in sent:
        settled = args.settled_date
    else:
        settled = None if tx.status == SETTLED else tx.settled_date
    return status, tx_type, amount, account_id, settled


async def _money_check(ctx: ToolContext, tx: Transaction, args) -> None:
    if tx.is_manual_adjustment:
        raise ValidationError("Manual balance adjustments cannot be edited")
    if tx.linked_transaction_id is not None:
        raise ToolError(
            "unsupported_in_v1",
            "the amount, account, type, status or settlement date of a linked transaction cannot be "
            "changed here",
            data={"reason": "linked_transaction"},
        )
    status, tx_type, amount, account_id, settled = await _money_after(ctx, tx, args)
    if "settled_date" in args.model_fields_set and args.settled_date is None and status == SETTLED:
        raise ValidationError("A settled transaction keeps its settlement date")
    if account_id != tx.account_id:
        if tx.recurring_id is not None:
            raise ToolError(
                "unsupported_in_v1",
                "moving a transaction in a recurring series moves the series; edit the series instead",
                data={"reason": "recurring_series"},
            )
        await transaction_service.validate_account(ctx.db, account_id, ctx.org_id)
    if tx_type != tx.type:
        await transaction_service.validate_category_for_type(ctx.db, tx.category_id, ctx.org_id, tx_type)
    if settled is not None and settled < tx.date:
        raise ValidationError("settled_date must be on or after date")


async def _money_present(ctx: ToolContext, tx: Transaction, args, changes: list[Change]) -> Preview:
    status, tx_type, amount, account_id, settled = await _money_after(ctx, tx, args)
    cur = await _currencies(ctx, {tx.account_id, account_id})
    # The settlement date the service resolves, not the one sent (a
    # settled transition gets a default when none is sent).
    changes = _priced([c for c in changes if c.field != "settled_date"], {tx.id: cur.get(account_id)})
    sent_date = "settled_date" in args.model_fields_set and settled != tx.settled_date
    fields = [c.field for c in changes] + (["settled_date"] if sent_date else [])
    if settled != tx.settled_date:
        changes.append(Change("transactions", tx.id, "settled_date", _iso(tx.settled_date), _iso(settled)))
    deltas: dict[int, Decimal] = {}
    # Unlinked (checked above), so nothing moves only for a reverted import row,
    # whose amount is outside the balance before and after.
    _add_edit(deltas, tx, status, tx_type, amount, account_id)
    money = await _balance_changes(ctx, deltas)
    return Preview(
        summary=f"Change the {', '.join(fields)} of transaction {tx.id}",
        changes=changes + money,
        warnings=[MONEY] if money else [],
        context={"description": tx.description},
    )


register(route_tool(
    name="transactions_update_money", risk="sensitive",
    router=ROUTER, method="PUT", path="/api/v1/transactions/{transaction_id}",
    fields=("amount", "account_id", "type", "status", "settled_date"), nullable=("settled_date",),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Change the amount, account, type (income or expense), status (settled or pending) or "
        "settlement date of one transaction (for a pending one, the expected settlement date "
        "auto-settle uses; null clears it). This moves account balances or when they move. "
        f"Transactions linked to another one (a transfer leg, a matched import) are refused. {CONFIRM}"
    ),
    entity=Transaction, check=_money_check, present=_money_present,
    no_change="the transaction already has these values",
))


# ── transactions_create ───────────────────────────────────────────────────

async def _create_check(ctx: ToolContext, _row, args) -> None:
    await transaction_service.validate_account(ctx.db, args.account_id, ctx.org_id)
    await transaction_service.validate_category_for_type(
        ctx.db, args.category_id, ctx.org_id, TransactionType(args.type)
    )


async def _create_present(ctx: ToolContext, _row, args, changes: list[Change]) -> Preview:
    named = {c.field: c.after for c in changes}
    cur = await _currencies(ctx, {args.account_id})
    changes = _priced(changes, {"new:1": cur.get(args.account_id)})
    if named["status"] == SETTLED.value and "settled_date" not in named:
        # The service stamps a settled row's settlement date with its date.
        changes.append(Change("transactions", "new:1", "settled_date", None, named["date"]))
    deltas: dict[int, Decimal] = {}
    if named["status"] == SETTLED.value:
        _add(deltas, args.account_id, _signed(args.amount, args.type))
    money = await _balance_changes(ctx, deltas)
    rule = await _rule_change(ctx, args.description, args.category_id)
    return Preview(
        summary=f"Create an {args.type} transaction",
        changes=changes + money + rule,
        warnings=([MONEY] if money else []) + ([RULE] if rule else []),
        context={"description": args.description},
    )


register(route_tool(
    name="transactions_create", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions",
    fields=("account_id", "category_id", "description", "amount", "type", "status", "date",
            "settled_date"),
    required=("account_id", "category_id", "description", "amount", "type", "date"),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Create one income or expense transaction. A settled one moves its account's balance; "
        "the category also teaches the categorization rule for its description. Use "
        f"transactions_transfer to move money between two accounts. {CONFIRM}"
    ),
    entity=Transaction, check=_create_check, present=_create_present,
))


# ── transactions_delete ───────────────────────────────────────────────────
#
# ``plan_transaction_delete`` (TBD-664 A2) is the decision ``delete_transaction``
# applies, so this disclosure is the delete itself, not a second copy of its
# rules. The foreign keys onto ``transactions``:
#
# * ``transactions.linked_transaction_id`` (SET NULL): every surviving row that
#   pointed at a deleted one loses its link, and a matched import row whose
#   amount is outside the balance is also demoted to REJECTED (TBD-294);
# * ``transaction_tags.transaction_id`` (CASCADE): the deleted rows' tags;
# * ``transactions.bound_bank_tx_id`` (SET NULL): never fires here, because
#   ``plan_transaction_delete`` refuses either half of a bind (TBD-755), so
#   there is nothing to disclose.

DESCRIBE = ("description", "amount", "type", "status", "date", "account_id")


def _deleted(row: Transaction) -> list[Change]:
    return [
        Change("transactions", row.id, c, v, None)
        for c, v in (
            ("description", {"untrusted": row.description}), ("amount", f"{row.amount:.2f}"),
            ("type", row.type.value), ("status", row.status.value), ("date", _iso(row.date)),
            ("account_id", row.account_id),
        )
    ]


async def _batch_changes(ctx: ToolContext, plan) -> list[Change]:
    """The counters ``apply_batch_settlement`` moves, and an auto-close, per batch,
    predicted the way ``close_batch_if_complete`` decides it."""
    s = plan.settlement
    out: list[Change] = []
    for bid in sorted(set(s.row_delta) | set(s.accepted_delta) | set(s.pending_delta)):
        batch = await ctx.db.scalar(
            select(ImportBatch).where(ImportBatch.id == bid, ImportBatch.org_id == ctx.org_id)
            .execution_options(populate_existing=True)
        )
        if batch is None:
            continue
        before = {"row_count": batch.row_count, "accepted_count": batch.accepted_count,
                  "pending_count": batch.pending_count}
        after = {
            "row_count": max(batch.row_count - s.row_delta.get(bid, 0), 0),
            "accepted_count": max(batch.accepted_count - s.accepted_delta.get(bid, 0), 0),
            "pending_count": max(batch.pending_count - s.pending_delta.get(bid, 0), 0),
        }
        status = batch.status
        if bid in s.pending_delta and status != ImportBatchStatus.CLOSED and after["pending_count"] == 0:
            gone = set(s.deleted_ids) | set(s.demoted_ids)
            recount = await ctx.db.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.import_batch_id == bid,
                    Transaction.reconciliation_state.in_(list(PENDING_STATES)),
                    Transaction.id.notin_(gone),
                )
            )
            if recount:
                after["pending_count"] = int(recount)  # its drift repair
            else:
                status = ImportBatchStatus.CLOSED
        out += [
            Change("import_batches", bid, f"{col}_delta", None, str(after[col] - before[col]))
            for col in ("row_count", "accepted_count", "pending_count") if after[col] != before[col]
        ]
        if status != batch.status:
            out.append(Change("import_batches", bid, "status", batch.status.value, status.value))
    return out


async def _delete_plan_cascade(ctx: ToolContext, plan, *, named: set[int]) -> list[Change]:
    """Every row a delete plan writes beyond the ``named`` ids: the rest of
    the delete set (a transfer's other leg), the deleted rows' tags, the
    demoted referrers and their unlinks, the balance reverts and the
    import-batch counters."""
    deleted = set(plan.deleted)
    out: list[Change] = []
    for rid in sorted(deleted - named):  # the other leg of a transfer
        out += _deleted(plan.deleted[rid])
    tags = (await ctx.db.execute(
        select(TransactionTag.transaction_id, TransactionTag.tag_id)
        .where(TransactionTag.transaction_id.in_(sorted(deleted)))
        .order_by(TransactionTag.transaction_id, TransactionTag.tag_id)
    )).all()
    out += [Change("transaction_tags", [t, g], "tag_id", g, None) for t, g in tags]
    prior = plan.settlement.prior_states
    for r in sorted(plan.rows.values(), key=lambda r: r.id):
        if r.id in deleted or r.linked_transaction_id not in deleted:
            continue
        if r.id in prior:
            out.append(Change("transactions", r.id, "reconciliation_state", prior[r.id], "rejected"))
        out.append(Change("transactions", r.id, "linked_transaction_id", r.linked_transaction_id, None))
    deltas: dict[int, Decimal] = {}
    for r in plan.reverts:
        _add(deltas, r.account_id, -_signed(r.amount, r.type))
    out += await _balance_changes(ctx, deltas)
    out += await _batch_changes(ctx, plan)
    return out


async def _delete_cascade(ctx: ToolContext, tx: Transaction, args) -> list[Change]:
    plan = await transaction_service.plan_transaction_delete(ctx.db, ctx.org_id, tx.id)
    return await _delete_plan_cascade(ctx, plan, named={tx.id})


async def _delete_present(ctx: ToolContext, tx: Transaction, args, changes: list[Change]) -> Preview:
    gone = {c.id for c in changes if c.entity == "transactions" and c.field == "type"}
    accounts = {c.id: c.before for c in changes if c.entity == "transactions" and c.field == "account_id"}
    cur = await _currencies(ctx, set(accounts.values()))
    changes = _priced(changes, {rid: cur.get(aid) for rid, aid in accounts.items()})
    demoted = sum(1 for c in changes if c.field == "reconciliation_state")
    warnings = ["A delete cannot be undone."]
    if len(gone) > 1:
        warnings.append("This is one leg of a transfer: the other leg is deleted too.")
    if demoted:
        warnings.append(
            f"{demoted} matched import row(s) pointing at it will be marked rejected, "
            "which cannot be undone."
        )
    if any(c.field == "balance_delta" for c in changes):
        warnings.append(MONEY)
    deleted = [{"entity": "transactions", "id": rid} for rid in sorted(gone)] + [
        {"entity": "transaction_tags", "id": c.id} for c in changes if c.entity == "transaction_tags"
    ]
    return Preview(
        summary=f"Delete transaction {tx.id}" + (" and the other leg of its transfer" if len(gone) > 1 else ""),
        changes=changes, warnings=warnings,
        context={"description": tx.description, "deleted": deleted},
    )


register(route_tool(
    name="transactions_delete", risk="sensitive",
    router=ROUTER, method="DELETE", path="/api/v1/transactions/{transaction_id}",
    fields=(), product_area=None, min_role=Role.MEMBER,
    description=(
        "Delete one transaction. A settled one gives its amount back to its account; deleting "
        "one leg of a transfer deletes the other; matched import rows pointing at it are marked "
        "rejected and reported as demoted_ids. Cannot be undone. "
        f"{CONFIRM}"
    ),
    entity=Transaction, describe=DESCRIBE, present=_delete_present,
    cascade=CascadeDisclosure(
        covers=frozenset({
            "transactions.linked_transaction_id", "transaction_tags.transaction_id",
            "transactions.bound_bank_tx_id",
        }),
        disclose=_delete_cascade, locks=True,
    ),
))


# ── transactions_transfer ─────────────────────────────────────────────────
#
# Two rows, linked to each other, so a hand-written preview: the legs are
# ``new:1`` (expense, source account) and ``new:2`` (income, destination),
# and each names the other as its ``linked_transaction_id``.

async def _transfer_preview(ctx: ToolContext, args) -> Preview:
    body = TransferCreate.model_validate(
        {k: getattr(args, k) for k in TransferCreate.model_fields if k in args.model_fields_set}
    )
    if body.from_account_id == body.to_account_id:
        raise ValidationError("Source and destination accounts must be different")
    accounts = {
        r.id: r for r in (await ctx.db.execute(
            select(Account.id, Account.name, Account.currency).where(
                Account.id.in_([body.from_account_id, body.to_account_id]), Account.org_id == ctx.org_id,
            )
        )).all()
    }
    if len(accounts) != 2:
        raise ValidationError("Invalid account")
    src, dst = accounts[body.from_account_id], accounts[body.to_account_id]
    if normalise_currency(src.currency) != normalise_currency(dst.currency):
        raise ValidationError("Transfer legs must have the same currency")
    description = body.description.strip() or f"Transfer from {src.name} to {dst.name}"
    if body.category_id is not None:
        await transaction_service.validate_transfer_category(ctx.db, body.category_id, ctx.org_id)
        category_id = body.category_id
    else:
        category_id = await ctx.db.scalar(
            select(Category.id).where(Category.slug == "transfer", Category.org_id == ctx.org_id)
        )
        if category_id is None:
            # The service would create the category: name one instead.
            raise ToolError(
                "unsupported_in_v1", "the organization has no Transfer category; pass a category_id",
                data={"reason": "no_transfer_category"},
            )
    settled = body.date if body.status == SETTLED.value else None
    changes: list[Change] = []
    for leg, account, tx_type, other in (
        ("new:1", src, "expense", "new:2"), ("new:2", dst, "income", "new:1"),
    ):
        changes += [
            Change("transactions", leg, f, None, v, src.currency if f == "amount" else None)
            for f, v in (
                ("account_id", account.id), ("category_id", category_id),
                ("description", {"untrusted": description}), ("amount", f"{body.amount:.2f}"),
                ("type", tx_type), ("status", body.status), ("date", _iso(body.date)),
                ("settled_date", _iso(settled)), ("linked_transaction_id", other),
            )
            if v is not None
        ]
    deltas: dict[int, Decimal] = {}
    if settled is not None:
        _add(deltas, src.id, -body.amount)
        _add(deltas, dst.id, body.amount)
    money = await _balance_changes(ctx, deltas)
    return Preview(
        summary="Move money between two accounts",
        changes=changes + money,
        warnings=[MONEY] if money else [],
        context={
            "description": description,
            "from": {"account_name": src.name}, "to": {"account_name": dst.name},
        },
    )


register(route_tool(
    name="transactions_transfer", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/transfer",
    fields=("from_account_id", "to_account_id", "category_id", "description", "amount", "status",
            "date"),
    required=("from_account_id", "to_account_id", "amount", "date"),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Move money between two of the organization's accounts in the same currency: an expense "
        "on the source and an income on the destination, linked as one transfer. Without a "
        f"category_id it uses the Transfer category. {CONFIRM}"
    ),
    preview=_transfer_preview,
))


async def _lock_rows(ctx: ToolContext, ids: set[int]) -> dict[int, Transaction]:
    rows = await ctx.db.scalars(
        select(Transaction)
        .where(Transaction.org_id == ctx.org_id, Transaction.id.in_(ids))
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {row.id: row for row in rows}


async def _check_pair_reconciliation(
    ctx: ToolContext, legs: Sequence[Transaction],
) -> None:
    if any(leg.bound_bank_tx_id is not None or leg.bind_prev_status is not None for leg in legs):
        raise ToolError(
            "conflict", "A transaction is bound to a recurring payment. Unbind it in the app first.",
            data={"reason": "transaction_bound"},
        )
    ids = [leg.id for leg in legs]
    # A match can point to a leg without a link back. Match writers lock the
    # target, so the same locks protect this check through browser confirm.
    incoming = await ctx.db.scalar(
        select(Transaction.id)
        .where(Transaction.org_id == ctx.org_id, Transaction.linked_transaction_id.in_(ids),
               Transaction.id.not_in(ids))
        .limit(1)
        .with_for_update()
    )
    if incoming is not None or any(leg.reconciliation_state == "matched" for leg in legs):
        raise ToolError(
            "conflict", "A transaction has a reconciliation match. Make the change in the app.",
            data={"reason": "reconciliation_match"},
        )


async def _lock_pair_categories(ctx: ToolContext, ids: set[int]) -> dict[int, Category]:
    rows = await ctx.db.scalars(
        select(Category)
        .where(Category.org_id == ctx.org_id, Category.id.in_(ids))
        .order_by(Category.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    categories = {row.id: row for row in rows}
    if categories.keys() != ids:
        raise ValidationError("Invalid category")
    return categories


async def _transfer_category(
    ctx: ToolContext, recategorize: bool, transfer_category_id: int | None,
) -> int | None:
    """The recategorized Transfer category of ``transactions_pair`` and the
    convert tools: the argument when given, else the org's slug="transfer" row.
    None when not recategorizing."""
    if not recategorize:
        return None
    category_id = transfer_category_id
    if category_id is None:
        category_id = await ctx.db.scalar(select(Category.id).where(
            Category.slug == "transfer", Category.org_id == ctx.org_id,
        ))
        if category_id is None:
            # As with transfer creation, refuse the service's implicit category insert.
            raise ToolError(
                "unsupported_in_v1",
                "The organization has no Transfer category. Pass an existing transfer_category_id.",
                data={"reason": "no_transfer_category"},
            )
    category = (await _lock_pair_categories(ctx, {category_id}))[category_id]
    if transfer_category_id is not None:
        await transaction_service.validate_transfer_category(ctx.db, category_id, ctx.org_id)
    elif category.slug != "transfer":
        raise ValidationError("The Transfer category has changed")
    return category_id


def _pair_changes(leg: Transaction, link: int | None, category_id: int | None) -> list[Change]:
    changes = [Change("transactions", leg.id, "linked_transaction_id", leg.linked_transaction_id, link)]
    if category_id is not None and leg.category_id != category_id:
        changes.append(Change("transactions", leg.id, "category_id", leg.category_id, category_id))
    return changes


async def _pair_plan(
    ctx: ToolContext, expense_id: int, income_id: int, recategorize: bool,
    transfer_category_id: int | None,
) -> list[Change]:
    """The locks, refusals and category of ``transactions_pair``, shared with
    the convert-to-transfer pair branch so the two cannot drift."""
    if expense_id == income_id:
        raise ValidationError("Expense and income IDs must differ")
    legs = await _lock_rows(ctx, {expense_id, income_id})
    if len(legs) != 2:
        raise NotFoundError("Transaction")
    expense, income = legs[expense_id], legs[income_id]
    await _check_pair_reconciliation(ctx, (expense, income))
    if expense.linked_transaction_id is not None or income.linked_transaction_id is not None:
        raise ValidationError("Both transactions must be unlinked before pairing")
    if expense.is_manual_adjustment or income.is_manual_adjustment:
        raise ValidationError("Manual balance adjustments cannot be paired as transfer legs")
    if (expense.type, income.type) != (TransactionType.EXPENSE, TransactionType.INCOME):
        raise ValidationError("Pair one expense with one income")
    if expense.account_id == income.account_id or abs(expense.amount) != abs(income.amount):
        raise ValidationError("Transfer legs must have equal absolute amounts and different accounts")
    currencies = await _currencies(ctx, [expense.account_id, income.account_id])
    if len(currencies) != 2 or len({normalise_currency(v) for v in currencies.values()}) != 1:
        raise ValidationError("Transfer legs must have the same currency")

    category_id = await _transfer_category(ctx, recategorize, transfer_category_id)
    return _pair_changes(expense, income.id, category_id) + _pair_changes(income, expense.id, category_id)


async def _pair_preview(ctx: ToolContext, args) -> Preview:
    body = TransactionPairRequest.model_validate(args.model_dump(exclude_unset=True))
    return Preview(
        "Pair two transactions as a transfer",
        await _pair_plan(
            ctx, body.expense_id, body.income_id, body.recategorize, body.transfer_category_id,
        ),
    )


async def _unpair_preview(ctx: ToolContext, args) -> Preview:
    subject = (await ctx.db.execute(
        select(Transaction.linked_transaction_id).where(
            Transaction.org_id == ctx.org_id, Transaction.id == args.transaction_id,
        )
    )).one_or_none()
    if subject is None:
        raise NotFoundError("Transaction")
    partner_id = subject.linked_transaction_id
    if partner_id is None:
        raise ValidationError("Transaction is not part of a transfer pair")
    legs = await _lock_rows(ctx, {args.transaction_id, partner_id})
    transaction, partner = legs.get(args.transaction_id), legs.get(partner_id)
    if transaction is None:
        raise NotFoundError("Transaction")
    if partner is None or not is_reciprocal_pair(transaction, partner):
        raise ValidationError("Transaction is not part of a transfer pair")
    by_type = {leg.type: leg for leg in legs.values()}
    expense, income = by_type.get(TransactionType.EXPENSE), by_type.get(TransactionType.INCOME)
    if expense is None or income is None:
        raise ValidationError("Pair has invalid type composition")
    await _check_pair_reconciliation(ctx, (expense, income))

    expense_id, income_id = args.expense_fallback_category_id, args.income_fallback_category_id
    categories = await _lock_pair_categories(ctx, {expense_id, income_id})
    if categories[expense_id].type not in (CategoryType.EXPENSE, CategoryType.BOTH):
        raise ValidationError("expense_fallback_category_id must be EXPENSE or BOTH")
    if categories[income_id].type not in (CategoryType.INCOME, CategoryType.BOTH):
        raise ValidationError("income_fallback_category_id must be INCOME or BOTH")
    return Preview(
        "Unpair two transfer transactions",
        _pair_changes(expense, None, expense_id) + _pair_changes(income, None, income_id),
    )


register(route_tool(
    name="transactions_pair", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/pair",
    fields=("expense_id", "income_id", "transfer_category_id", "recategorize"),
    required=("expense_id", "income_id"), nullable=("transfer_category_id",),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Link an existing expense and income as a transfer. Optionally recategorize both. "
        f"Account balances stay the same. {CONFIRM}"
    ),
    preview=_pair_preview,
))

register(route_tool(
    name="transactions_unpair", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/{transaction_id}/unpair",
    fields=("expense_fallback_category_id", "income_fallback_category_id"),
    required=("expense_fallback_category_id", "income_fallback_category_id"),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Unlink both legs of a transfer and give each its fallback category. "
        f"Account balances stay the same. {CONFIRM}"
    ),
    preview=_unpair_preview,
))


# ── transactions_skip ──────────────────────────────────────────────────────


async def _skip_preview(ctx: ToolContext, args) -> Preview:
    """Preview for skipping an already-generated recurring occurrence.

    Validates with the shared ``_validate_skip_candidate`` so the two cannot drift
    from ``skip_occurrence``.
    """
    tx = await ctx.db.scalar(
        select(Transaction)
        .where(Transaction.id == args.transaction_id, Transaction.org_id == ctx.org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    _validate_skip_candidate(tx)
    referrer = await ctx.db.scalar(
        select(Transaction.id)
        .where(Transaction.org_id == ctx.org_id, Transaction.linked_transaction_id == tx.id)
        .limit(1)
        .with_for_update()
    )
    if referrer is not None:
        raise ConflictError(
            f"Transaction {referrer} is linked to this one; unlink it before skipping."
        )
    # The skip is terminal, so the confirm screen must name WHICH occurrence:
    # the date, the amount in the row's account currency, and the template id
    # (matches the sibling recurring_skip_next preview, ``_next_preview``).
    cur = await _currencies(ctx, {tx.account_id})
    return Preview(
        summary=(
            f"Skip the {tx.date.isoformat()} occurrence of recurring "
            f"transaction {tx.recurring_id}: {tx.amount:.2f} "
            f"{normalise_currency(cur.get(tx.account_id) or '')}"
        ),
        changes=[
            Change("transactions", tx.id, "reconciliation_state", "accepted", "skipped")
        ],
        context={"description": tx.description},
    )


register(route_tool(
    name="transactions_skip", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/{transaction_id}/skip",
    fields=(),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Skip one already-generated recurring occurrence. Terminal: there is no "
        f"restore. The occurrence stays in the account history but is excluded from "
        f"balances and future counts. {CONFIRM}"
    ),
    preview=_skip_preview,
))


# ── transactions_convert_to_transfer ───────────────────────────────────────
#
# Two shapes, one tool: pair the row with an existing one on another account
# (``pair_with_transaction_id``), or create the matching leg on
# ``destination_account_id``. The pair branch is ``_pair_plan`` itself, so its
# refusals are the pair tool's. The create branch mirrors
# ``convert_and_create_leg``: the source is locked FOR UPDATE (rows before
# accounts, the service's order), refused on the service's own checks in its
# own order, and the new leg is the ``new:1`` insert group naming every
# non-default column — its ``linked_transaction_id`` names the source, and
# the source's names ``new:1`` back.


async def _convert_create_plan(
    ctx: ToolContext, transaction_id: int, body: ConvertToTransferRequest,
) -> tuple[Transaction, list[Change]]:
    """The create-a-leg branch: the locked source, the service's refusals in
    its order, and the rows its write produces."""
    source = await ctx.db.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id, Transaction.org_id == ctx.org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if source is None:
        raise NotFoundError("Transaction")
    if source.linked_transaction_id is not None:
        raise ValidationError("Source row is already a transfer leg")
    if source.recurring_id is not None:
        raise ValidationError("Recurring rows cannot be converted to transfer legs")
    if source.is_manual_adjustment:
        raise ValidationError("Cannot convert a manual balance adjustment to a transfer leg")
    if source.reconciliation_state in REVERTED_RECONCILIATION_STATES:
        raise ValidationError(
            "This row was skipped or rejected in import review, so it is not "
            "part of the account balance. Pair it with the matching existing "
            "transaction on the other account instead of creating a new one."
        )
    if source.account_id == body.destination_account_id:
        raise ValidationError("Source and destination accounts must differ")
    currencies = await _currencies(ctx, {source.account_id, body.destination_account_id})
    if body.destination_account_id not in currencies:
        raise NotFoundError("Account")
    if normalise_currency(currencies[source.account_id]) != normalise_currency(
        currencies[body.destination_account_id]
    ):
        raise ValidationError("Source and destination accounts must have the same currency")
    await _check_pair_reconciliation(ctx, (source,))

    partner_type = (
        TransactionType.INCOME if source.type == TransactionType.EXPENSE else TransactionType.EXPENSE
    )
    resolved = await _transfer_category(ctx, body.recategorize, body.transfer_category_id)
    category_id = resolved if resolved is not None else source.category_id
    source_category = (
        resolved if resolved is not None and resolved != source.category_id else None
    )

    changes = [
        Change("transactions", "new:1", f, None, v,
               currencies[body.destination_account_id] if f == "amount" else None)
        for f, v in (
            ("account_id", body.destination_account_id),
            ("category_id", category_id),
            ("description", {"untrusted": source.description}),
            ("amount", f"{source.amount:.2f}"),
            ("type", partner_type.value),
            ("status", source.status.value),
            ("date", _iso(source.date)),
            ("settled_date", _iso(source.settled_date)),
            ("linked_transaction_id", source.id),
        )
        if v is not None
    ]
    changes.append(Change("transactions", source.id, "linked_transaction_id", None, "new:1"))
    if source_category is not None:
        changes.append(
            Change("transactions", source.id, "category_id", source.category_id, source_category)
        )
    deltas: dict[int, Decimal] = {}
    if source.status == SETTLED:
        _add(deltas, body.destination_account_id, _signed(source.amount, partner_type))
    changes += await _balance_changes(ctx, deltas)
    return source, changes


async def _convert_preview(ctx: ToolContext, args) -> Preview:
    body = ConvertToTransferRequest.model_validate(
        {k: getattr(args, k) for k in ConvertToTransferRequest.model_fields if k in args.model_fields_set}
    )
    if body.pair_with_transaction_id is not None:
        # The route's own order: the candidate, its account, then the source.
        partner = await ctx.db.scalar(
            select(Transaction).where(
                Transaction.id == body.pair_with_transaction_id,
                Transaction.org_id == ctx.org_id,
            )
        )
        if partner is None:
            raise NotFoundError("Transaction")
        if partner.account_id != body.destination_account_id:
            raise ValidationError(
                "pair_with_transaction_id account does not match destination_account_id"
            )
        source = await ctx.db.scalar(
            select(Transaction).where(
                Transaction.id == args.transaction_id, Transaction.org_id == ctx.org_id,
            )
        )
        if source is None:
            raise NotFoundError("Transaction")
        if source.type == TransactionType.EXPENSE:
            expense_id, income_id = source.id, partner.id
        else:
            expense_id, income_id = partner.id, source.id
        changes = await _pair_plan(
            ctx, expense_id, income_id, body.recategorize, body.transfer_category_id,
        )
        from_id, to_id = source.account_id, partner.account_id
    else:
        source, changes = await _convert_create_plan(ctx, args.transaction_id, body)
        from_id, to_id = source.account_id, body.destination_account_id
    if source.type == TransactionType.INCOME:
        # An income source receives the money: the other account funds it.
        from_id, to_id = to_id, from_id
    names = dict((await ctx.db.execute(
        select(Account.id, Account.name).where(
            Account.org_id == ctx.org_id, Account.id.in_({from_id, to_id}),
        )
    )).all())
    return Preview(
        summary=f"Turn transaction {args.transaction_id} into a transfer",
        changes=changes,
        warnings=[MONEY] if any(c.field == "balance_delta" for c in changes) else [],
        context={
            "description": source.description,
            "from": {"account_name": names.get(from_id)},
            "to": {"account_name": names.get(to_id)},
        },
    )


register(route_tool(
    name="transactions_convert_to_transfer", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/{transaction_id}/convert-to-transfer",
    fields=("destination_account_id", "pair_with_transaction_id", "transfer_category_id", "recategorize"),
    required=("destination_account_id",),
    nullable=("pair_with_transaction_id", "transfer_category_id"),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Turn a transaction into a transfer: pair it with an existing row on another account "
        "(pair_with_transaction_id), or create the matching leg on destination_account_id. A "
        f"settled source moves the destination account's balance. {CONFIRM}"
    ),
    preview=_convert_preview,
))


# ── transactions_promote_to_recurring ──────────────────────────────────────
#
# The template is the ``new:1`` insert group naming every non-default
# column; the source row's ``recurring_id`` names ``new:1`` back. The
# refusals are the service's own ``_validate_promote_candidate`` on the
# locked row, so preview and execute cannot drift, and ``promotion_seed``
# gives the elapsed/last-spent pair the insert must name.


async def _promote_preview(ctx: ToolContext, args) -> Preview:
    body = PromoteToRecurringRequest.model_validate(
        {k: getattr(args, k) for k in PromoteToRecurringRequest.model_fields if k in args.model_fields_set}
    )
    # The service's first refusal, before the row lock: the org's own cycle start.
    await recurring_service.validate_frontier(ctx.db, ctx.org_id, body.next_due_date)
    source = transaction_service._validate_promote_candidate(await ctx.db.scalar(
        select(Transaction)
        .where(Transaction.id == args.transaction_id, Transaction.org_id == ctx.org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ))
    elapsed, last_spent = transaction_service.promotion_seed(source, body.next_due_date)
    currencies = await _currencies(ctx, {source.account_id})
    changes = [
        Change("recurring_transactions", "new:1", f, None, v,
               currencies.get(source.account_id) if f == "amount" else None)
        for f, v in (
            ("account_id", source.account_id),
            ("category_id", source.category_id),
            ("description", {"untrusted": source.description}),
            ("amount", f"{source.amount:.2f}"),
            ("type", source.type.value),
            ("frequency", body.frequency),
            ("next_due_date", _iso(body.next_due_date)),
            ("auto_settle", body.auto_settle),
            ("occurrence_count", body.occurrence_count),
            ("occurrences_elapsed", elapsed or None),
            ("last_spent_date", _iso(last_spent)),
        )
        if v is not None
    ]
    changes.append(Change("transactions", source.id, "recurring_id", None, "new:1"))
    return Preview(
        summary=(
            f"Make transaction {source.id} recurring: {body.frequency}, "
            f"next due {_iso(body.next_due_date)}"
        ),
        changes=changes,
        warnings=(
            ["Auto-settle is on: generation marks each due occurrence settled and moves the balance."]
            if body.auto_settle else []
        ),
        context={"description": source.description},
    )


register(route_tool(
    name="transactions_promote_to_recurring", risk="sensitive",
    router=ROUTER, method="POST", path="/api/v1/transactions/{transaction_id}/promote-to-recurring",
    fields=("frequency", "next_due_date", "auto_settle", "occurrence_count"),
    required=("frequency", "next_due_date"), nullable=("occurrence_count",),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Make a transaction recurring: create a recurring template with its account, category, "
        "amount, type and description, on the given frequency and next due date, and link the "
        f"row to it. {CONFIRM}"
    ),
    preview=_promote_preview,
))
