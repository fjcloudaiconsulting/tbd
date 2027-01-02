"""Sensitive tools for bank rows already imported through the app."""
from app.agent.actions import listed_in_full
from app.agent.registry import (
    Change,
    Preview,
    ToolContext,
    ToolError,
    ToolSpec,
    register,
)
from app.agent.route_tool import _disclose, route_tool
from app.agent.sensitive_tools import CONFIRM, MONEY, _currencies
from app.models import Account, Transaction
from app.models.import_batch import ImportBatch
from app.models.user import Role
from app.routers import transactions
from app.schemas.import_reconciliation import ReconcileBatchRequest
from app.services import reconciliation_service as reconciliation


async def _preview(ctx: ToolContext, summary: str, projection: reconciliation.ReconciliationPreview) -> Preview:
    currencies = await _currencies(ctx, {t.account_id for t in projection.rows if isinstance(t, Transaction)})
    changes = []
    effects = []
    for row, projected in projection.rows.items():
        table = row.__table__
        if isinstance(row, Account):
            delta = projected.balance - row.balance
            if delta:
                effects.append(Change(table.name, row.id, "balance_delta", None, f"{delta:.2f}", row.currency))
        elif isinstance(row, ImportBatch):
            for field in ("pending_count", "accepted_count"):
                delta = getattr(projected, field) - getattr(row, field)
                if delta:
                    effects.append(Change(table.name, row.id, f"{field}_delta", None, str(delta)))
            if row.status != projected.status:
                effects.append(Change(table.name, row.id, "status", row.status.value, projected.status.value))
        else:
            for column in table.columns:
                key = column.key
                before, after = getattr(row, key), getattr(projected, key)
                if before != after:
                    currency = currencies[row.account_id] if key in ("amount", "bind_prev_amount") else None
                    changes.append(Change(
                        table.name, row.id, key, _disclose(column, before), _disclose(column, after), currency,
                    ))
    if not changes and not effects:
        raise ToolError("no_change", "Nothing would change.")
    warnings = [MONEY] if any(c.field == "balance_delta" for c in effects) else []
    return listed_in_full(
        Preview(summary, changes + effects, warnings),
        "Too many changes to show. Reconcile fewer rows at a time.",
    )


# The upload router requires multipart parsing, which the MCP image excludes.
class ReconcileArgs(ReconcileBatchRequest):
    import_id: int


async def _reconcile_execute(ctx: ToolContext, args: ReconcileArgs) -> dict:
    response = await reconciliation.reconcile_request(
        ctx.db, org_id=ctx.org_id, batch_id=args.import_id, request=args,
    )
    return response.model_dump(mode="json")


async def _reconcile_preview(ctx: ToolContext, args: ReconcileArgs) -> Preview:
    projection = await reconciliation.preview_reconciliation(
        ctx.db, org_id=ctx.org_id, batch_id=args.import_id, transitions=args.transitions,
    )
    return await _preview(ctx, "Reconcile imported transactions", projection)


async def _unbind_preview(ctx: ToolContext, args) -> Preview:
    projection = reconciliation.ReconciliationPreview()
    await reconciliation.unbind_occurrence(
        ctx.db, org_id=ctx.org_id, bank_tx_id=args.transaction_id, projection=projection,
    )
    return await _preview(ctx, "Unbind a bank transaction from a recurring payment", projection)


register(ToolSpec(
    name="imports_reconcile", risk="sensitive", args=ReconcileArgs,
    mirrors_route=("POST", "/api/v1/import/{import_id}/reconcile"),
    product_area=None, min_role=Role.MEMBER,
    description=(
        "Reconcile rows of a statement already imported in the app. Supply ordered transitions. "
        "Only edited takes edits and only matched takes match_with_transaction_id. "
        f"Matching can settle a pending transaction or recurring payment. {CONFIRM}"
    ),
    preview=_reconcile_preview, execute=_reconcile_execute,
))

register(route_tool(
    name="transactions_unbind", risk="sensitive", router=transactions.router,
    method="POST", path="/api/v1/transactions/{transaction_id}/unbind",
    fields=(), product_area=None, min_role=Role.MEMBER,
    description=(
        "Undo a bank transaction's settlement of a recurring payment. Pass the bank transaction ID. "
        f"The payment returns to its previous state and the bank transaction counts separately. {CONFIRM}"
    ),
    preview=_unbind_preview,
))
