import datetime
from typing import Literal, Optional

import logging
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from app.database import get_db
from app.deps import get_current_user, get_session_factory
from app.models.account import Account
from app.models.transaction import TransactionType
from app.models.user import User
from app.rate_limit import get_client_ip
from app.schemas.common import ListEnvelope
from app.schemas.import_batch import (
    BatchTransactionsRequest,
    BatchTransactionsResponse,
)
from app.schemas.transaction import (
    BulkDeleteRequest,
    BulkDeleteResponse,
    BulkUpdateNote,
    BulkUpdateRequest,
    BulkUpdateResponse,
    BulkUpdateSkip,
    ConvertToTransferRequest,
    DeleteTransactionResponse,
    PromoteToRecurringRequest,
    SpendingByCategoryResponse,
    TransactionCreate,
    TransactionPairRequest,
    TransactionResponse,
    TransactionUpdate,
    TransferCandidate,
    TransferCandidatesResponse,
    TransferCreate,
    UnpairTransactionRequest,
)
from app.schemas.transaction_suggestions import (
    DescriptionSuggestionsResponse,
)
from app.services import (
    audit_service,
    reconciliation_service,
    recurring_service,
    spending_service,
    transaction_batch_service,
    transaction_service as svc,
    transaction_suggestions_service as suggestions_svc,
)
from app.services.currency_service import normalise_currency
from app.services.exceptions import NotFoundError, ValidationError
from app import logs


def _request_id() -> Optional[str]:
    """Return the log-bound request_id, if any."""
    return logs.CONTEXT.get({}).get("request_id")


# Dedicated logger for the suggestions endpoint so its events are easy
# to filter in structured logs without colliding with general
# transactions handlers. Privacy rules in §5.4 of the L3.2 import
# contract: we log only org_id, type, query_length, result_count,
# never the raw ``q`` or returned descriptions.
suggestions_logger = logging.getLogger("app.routers.transactions.suggestions")
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/transactions", tags=["transactions"])


@router.get("", response_model=ListEnvelope[TransactionResponse])
async def list_transactions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    account_id: list[int] | None = Query(default=None),
    category_id: list[int] | None = Query(default=None),
    tx_type: Literal["income", "expense"] | None = Query(default=None, alias="type"),
    status: Literal["settled", "pending"] | None = Query(default=None),
    date_from: datetime.date | None = Query(default=None),
    date_to: datetime.date | None = Query(default=None),
    # BE-27: bounded like the agent's ``transactions_search`` mirror.
    search: str | None = Query(default=None, max_length=200),
    tags: str | None = Query(
        default=None,
        description=(
            "Comma-separated tag names. Default semantics: AND (all "
            "named tags must be attached). Set tag_match=any for OR."
        ),
    ),
    tags_exclude: str | None = Query(
        default=None,
        description=(
            "Comma-separated tag names. Transactions tagged with ANY "
            "of these are excluded."
        ),
    ),
    tag_match: Literal["all", "any"] = Query(
        default="all",
        description=(
            "Match mode for the ``tags`` filter. 'all' (default) "
            "requires every named tag; 'any' requires at least one. The "
            "transactions side panel sends 'any'; the API default stays 'all'."
        ),
    ),
    category_match: Literal["exact", "subtree"] = Query(
        default="subtree",
        description=(
            "Match mode for the ``category_id`` filter. 'subtree' (default) "
            "is master-includes-subs: picking a master returns its direct "
            "rows AND every row on one of its subcategories, because the "
            "filter dropdown lists masters and subs flat. 'exact' returns "
            "only rows whose OWN category_id is the given id -- the grouping "
            "the /api/v1/forecast per-category rollup uses, so a drilldown "
            "into a rollup slice returns that slice and not a superset of it."
        ),
    ),
    reportable: bool = Query(
        default=False,
        description=(
            "Restrict to rows that count toward income/expense aggregates: "
            "excludes transfer legs, manual balance adjustments and reverted "
            "(skipped/rejected) reconciliation rows -- the same clause every "
            "server aggregate applies. Default false: the unfiltered list is "
            "the ledger view, where an adjustment or a rejected row is still "
            "a row the user entered and must be able to find. Do NOT pair "
            "with collapse_transfers: this already excludes every non-null "
            "linked_transaction_id, a strict superset of it."
        ),
    ),
    spent: bool = Query(
        default=False,
        description=(
            "Restrict to rows that count as spent: settled rows, and pending "
            "expenses on a credit card account. It is about status only, so a "
            "drilldown into a spent figure also sends type=expense and "
            "reportable=true, and does not send status. Default false."
        ),
    ),
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    collapse_transfers: bool = Query(
        default=False,
        description=(
            "Collapse each MUTUALLY-linked transfer pair to a single row, so a "
            "page of `limit` rows renders `limit` transfers. The surviving leg is "
            "the lower-id one when both legs match the filters, otherwise whichever "
            "leg matches; the other side's account name is returned as "
            "`linked_account_name`. One-way reconciliation matches are NEVER "
            "collapsed. Under sort_by=account_name a pair sorts by the surviving "
            "leg's account. Default false: aggregate callers that sum per account "
            "need BOTH legs, since each sits on a different account."
        ),
    ),
):
    """List transactions.

    ``account_id`` and ``category_id`` repeat (``?account_id=1&account_id=2``)
    and OR within each key; different keys AND. ``search`` matches the
    description, the amount, or the row's own category name.

    Tags need no multi-value change: the side panel sends ``tag_match=any``
    (operator ruling, TBD-463) while the API default stays ``all``.
    """
    tag_list = (
        [t for t in (s.strip() for s in tags.split(",")) if t]
        if tags else None
    )
    excl_list = (
        [t for t in (s.strip() for s in tags_exclude.split(",")) if t]
        if tags_exclude else None
    )
    try:
        items, total = await svc.list_transactions(
            db, current_user.org_id,
            account_id=account_id,
            category_id=category_id,
            tx_type=tx_type,
            status=status,
            date_from=date_from,
            date_to=date_to,
            search=search,
            tags=tag_list,
            tags_exclude=excl_list,
            tag_match=tag_match,
            category_match=category_match,
            reportable=reportable,
            spent=spent,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
            collapse_transfers=collapse_transfers,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from exc
    return ListEnvelope[TransactionResponse](
        items=[svc.to_response(tx) for tx in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=TransactionResponse, status_code=201)
async def create_transaction(
    body: TransactionCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    tx = await svc.create_transaction(db, current_user.org_id, body)
    return svc.to_response(tx)


@router.post("/transfer", response_model=list[TransactionResponse], status_code=201)
async def create_transfer(
    body: TransferCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    tx1, tx2 = await svc.create_transfer(db, current_user.org_id, body)
    return [svc.to_response(tx1), svc.to_response(tx2)]


@router.post("/pair", response_model=list[TransactionResponse], status_code=201)
async def pair_transactions(
    body: TransactionPairRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    expense_tx, income_tx = await svc.pair_existing_transactions(
        db,
        current_user.org_id,
        expense_tx_id=body.expense_id,
        income_tx_id=body.income_id,
        recategorize=body.recategorize,
        transfer_category_id=body.transfer_category_id,
    )
    pair = sorted(
        [svc.to_response(expense_tx), svc.to_response(income_tx)],
        key=lambda r: r.id,
    )
    return pair


@router.post(
    "/{transaction_id}/convert-to-transfer",
    response_model=list[TransactionResponse],
    status_code=201,
)
async def convert_to_transfer(
    transaction_id: int,
    body: ConvertToTransferRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if body.pair_with_transaction_id is not None:
        # Validate the candidate's account matches destination_account_id.
        partner = await svc.get_transaction(
            db, current_user.org_id, body.pair_with_transaction_id
        )
        if partner.account_id != body.destination_account_id:
            raise ValidationError(
                "pair_with_transaction_id account does not match destination_account_id"
            )
        source = await svc.get_transaction(db, current_user.org_id, transaction_id)
        if source.type == TransactionType.EXPENSE:
            expense_id, income_id = source.id, partner.id
        else:
            expense_id, income_id = partner.id, source.id
        e, i = await svc.pair_existing_transactions(
            db,
            current_user.org_id,
            expense_tx_id=expense_id,
            income_tx_id=income_id,
            recategorize=body.recategorize,
            transfer_category_id=body.transfer_category_id,
        )
    else:
        e, i = await svc.convert_and_create_leg(
            db,
            current_user.org_id,
            transaction_id,
            destination_account_id=body.destination_account_id,
            recategorize=body.recategorize,
            transfer_category_id=body.transfer_category_id,
        )
        # convert_and_create_leg only refreshes partner.account, not category.
        # Re-fetch both legs with full eager loads so to_response can serialize.
        e = await svc.get_transaction(db, current_user.org_id, e.id)
        i = await svc.get_transaction(db, current_user.org_id, i.id)
    pair = sorted([svc.to_response(e), svc.to_response(i)], key=lambda r: r.id)
    return pair


@router.post(
    "/{transaction_id}/unpair",
    response_model=list[TransactionResponse],
    status_code=200,
)
async def unpair_transaction(
    transaction_id: int,
    body: UnpairTransactionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    e, i = await svc.unpair_transactions(
        db,
        current_user.org_id,
        transaction_id,
        expense_fallback_category_id=body.expense_fallback_category_id,
        income_fallback_category_id=body.income_fallback_category_id,
    )
    pair = sorted([svc.to_response(e), svc.to_response(i)], key=lambda r: r.id)
    return pair


@router.post(
    "/{transaction_id}/unbind",
    response_model=list[TransactionResponse],
    status_code=200,
)
async def unbind_transaction(
    transaction_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Undo a bank row's bind to the recurring occurrence it settles (TBD-755).
    Returns the bank row and the restored occurrence, sorted by id."""
    bank, occ = await reconciliation_service.unbind_occurrence(
        db, org_id=current_user.org_id, bank_tx_id=transaction_id,
    )
    rows = [await svc.get_transaction(db, current_user.org_id, t.id) for t in (bank, occ)]
    return sorted((svc.to_response(r) for r in rows), key=lambda r: r.id)


@router.get(
    "/{transaction_id}/transfer-candidates",
    response_model=TransferCandidatesResponse,
)
async def transfer_candidates(
    transaction_id: int,
    destination_account_id: int = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    source = await svc.get_transaction(db, current_user.org_id, transaction_id)
    dst_acct = await db.scalar(
        select(Account).where(
            Account.id == destination_account_id,
            Account.org_id == current_user.org_id,
        )
    )
    if dst_acct is None:
        raise NotFoundError("Account")
    if normalise_currency(source.account.currency) != normalise_currency(dst_acct.currency):
        raise ValidationError("Source and destination must have the same currency")
    candidates = await svc.find_match_candidates(
        db,
        current_user.org_id,
        source_type=source.type,
        amount=source.amount,
        account_id_excluded=source.account_id,
        date=source.date,
        currency=source.account.currency,
    )
    out = []
    for c in candidates:
        if c.account_id != destination_account_id:
            continue
        diff = abs((c.date - source.date).days)
        out.append(
            TransferCandidate(
                id=c.id,
                date=c.date,
                settled_date=c.settled_date,
                description=c.description,
                amount=c.amount,
                account_id=c.account_id,
                account_name=c.account.name,
                date_diff_days=diff,
                confidence="same_day" if diff == 0 else "near_date",
            )
        )
    return TransferCandidatesResponse(candidates=out)


# ── L3.2 Wave 1 contract stubs ───────────────────────────────────────────────
# Both routes MUST appear before ``/{transaction_id}`` so FastAPI's path
# matcher resolves the literal segments first. Returning 501 with the
# proper Pydantic response models keeps the OpenAPI schema honest for
# Wave 2 downstream teams.


@router.post(
    "/batch",
    response_model=BatchTransactionsResponse,
    status_code=200,
)
async def batch_create_transactions(
    body: BatchTransactionsRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(
        get_session_factory
    ),
    # TBD-784: optional so older clients keep working, without repeat detection.
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key",
        min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
    ),
):
    """Manual batch transaction entry (L3.2 Wave 2A).

    Accepts up to 500 rows, each wrapped in ``BatchTransactionRow`` with
    a stable ``row_number``. Each row is processed inside its own
    savepoint; failures roll back that one savepoint and surface as a
    ``BatchRowError`` while surviving rows commit on the outer
    transaction at the end of the request.

    Rows are user-typed, NOT imported — ``is_imported=False``. Per-row
    validation mirrors the single-row ``POST /api/v1/transactions``
    path (account + category org-scope, category-type compatibility,
    amount/date bounds enforced by the shared ``TransactionCreate``
    schema). Duplicate ``row_number`` values are rejected with 422 at
    schema validation time (validator on
    ``BatchTransactionsRequest``).

    One audit event is emitted per batch invocation summarizing
    imported / error counts. The audit row is written in its own
    transaction (``record_audit_event``) so it persists even if the
    outer commit fails midway — matching the audit semantics elsewhere
    in the codebase.

    Frozen contract: see spec at
    ``~/.claude/projects/-Users-fjorge-src-pfv/specs/2026-05-12-l3-2-import-contracts.md``
    §0.2 and ``app/schemas/import_batch.py``.

    TBD-784: with an ``Idempotency-Key`` header, a repeat of the same key by
    the same user within 24 hours returns the first response with
    ``replayed=true`` and writes nothing (no audit event either); the same key
    with a different body is a 409.
    """
    org_id = current_user.org_id
    if idempotency_key is None:
        response = await transaction_batch_service.create_batch(db, org_id, body)
    else:
        response = await transaction_batch_service.create_batch_with_key(
            db, org_id, current_user.id, body, idempotency_key
        )
    await db.commit()
    if response.replayed:
        logger.info("transactions.batch.replayed", extra={"org_id": org_id})
        return response

    # One audit event per batch invocation. Carries counters + the
    # length of the input list so a future regression in the request
    # parser (e.g. silent row truncation) is visible in the audit log.
    await record_batch_audit(
        session_factory, current_user, row_count=len(body.rows), response=response,
        ip_address=get_client_ip(request),
    )

    return response


async def record_batch_audit(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
    *,
    row_count: int,
    response: BatchTransactionsResponse,
    ip_address: str | None,
) -> None:
    """The audit row of a batch create, REST's and the agent's (TBD-671)."""
    await audit_service.record_audit_event(
        session_factory,
        event_type="transactions.batch_create",
        actor_user_id=user.id,
        actor_email=user.email,
        target_org_id=user.org_id,
        target_org_name=None,
        request_id=_request_id(),
        ip_address=ip_address,
        outcome="success" if response.error_count == 0 else "failure",
        detail={
            "row_count": row_count,
            "imported_count": response.imported_count,
            "error_count": response.error_count,
        },
    )


@router.get(
    "/suggestions/descriptions",
    response_model=DescriptionSuggestionsResponse,
)
async def suggest_descriptions(
    response: Response,
    type: Literal["income", "expense", "transfer"] = Query(...),
    q: str | None = Query(default=None, min_length=2, max_length=255),
    limit: int = Query(default=10, ge=1, le=25),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Description autocomplete for the manual-entry form (L3.2 Wave 2A).

    Returns the user's most-used descriptions for ``type``, ranked by
    prefix-match → frequency → recency. Org-scoped — never leaks
    across orgs. When ``q`` is omitted, returns the top-N most-used
    descriptions for ``type`` (useful for the "recent descriptions"
    hint on an empty input).

    Privacy (§5.4): the raw query string ``q`` and the returned
    descriptions MUST NOT appear in logs. We log only ``org_id``,
    ``type``, ``query_length``, ``result_count``.

    Cache: ``Cache-Control: private, max-age=60`` — per-user, no shared
    CDN cache (§5.4).

    Frozen contract: see spec at
    ``~/.claude/projects/-Users-fjorge-src-pfv/specs/2026-05-12-l3-2-import-contracts.md``
    §5 and ``app/schemas/transaction_suggestions.py``.
    """
    suggestions = await suggestions_svc.get_description_suggestions(
        db,
        org_id=current_user.org_id,
        type=type,
        q=q,
        limit=limit,
    )
    # No-PII log line (§5.4): never log raw descriptions or the raw
    # query string. ``query_length`` is the only signal we keep about
    # ``q``; ``result_count`` reflects what we're returning.
    suggestions_logger.info(
        "transactions.suggestions.descriptions",
        extra={
            "org_id": current_user.org_id,
            "type": type,
            "query_length": len(q) if q else 0,
            "result_count": len(suggestions),
        },
    )
    response.headers["Cache-Control"] = "private, max-age=60"
    return DescriptionSuggestionsResponse(suggestions=suggestions)


# ── Spending by category (TBD-221) ───────────────────────────────────────────
# Like the L3.2 routes above, this MUST stay declared before
# ``/{transaction_id}`` so FastAPI's path matcher resolves the literal segment
# first; below it, the id route claims the path and answers 422.


@router.get("/spending-by-category", response_model=SpendingByCategoryResponse)
async def spending_by_category(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    period_start: datetime.date | None = Query(default=None),
):
    """Per-category reportable expense for a billing period: settled rows, and
    pending card purchases by their own date (TBD-860).

    ⚠⚠ **DELIBERATELY UNGATED, and deliberately NOT on the forecast router.**

    Spending-by-Category is a HISTORICAL ACTUALS tile. TBD-197 lets an org
    switch the Forecast feature off, which 404s ``GET /api/v1/forecast`` — the
    route whose per-category rollup this used to be. Gating this one would put
    a dashboard tile showing what already happened behind a *projection*
    feature, and the failure is the one TBD-221 removes: the donut renders "No
    expense data yet" over a period holding real settled expense.

    The URL is on the TRANSACTIONS router for a reason that is not aesthetic.
    ``frontend/tests/components/dashboard/dashboard-forecast-fetch-skip.test.tsx``
    asserts a forecast-off org issues NO ``/api/v1/forecast*`` request except
    ``account-balances``. A ``/forecast/...`` shape here would redden that
    fence or force it into a two-exception rule, which is exactly what
    ``routers/forecast.py``'s module docstring exists to hold shut.
    ``account-balances`` is a ONE-exception rule; do not make it two.

    ``executed`` only. No ``pending``, no ``recurring``, no ``forecast`` —
    those are synthesized from templates that have not materialised, and
    re-exporting them here would re-gate this surface by the back door. The cut
    line is happened-vs-projected.

    ⚠ **``period_start`` is a HINT, not a filter.** A syntactically valid
    value matching no ``BillingPeriod`` row for the org is **silently
    substituted** with the org's current period by
    ``spending_service.resolve_spend_window`` — there is no 404 and no 422. So
    a caller **must read ``period_start`` back off the response** rather than
    trust the value it sent; a client that labels the donut with its own
    requested date can end up labelling it with a period it is not showing.
    An org with no open period gets its current cycle's window, and no period
    row is written.

    ⚠⚠ **Drilldown callers pass the ``category_match`` of the figure they
    were opened from.** This rollup groups by the row's **own**
    ``category_id`` and returns ``parent_id`` / ``parent_name`` alongside — the
    forecast and the agent tool read it that way. The dashboard donut
    (TBD-339) sums the rows under their master so it agrees with Budget
    Progress: Home 90.00 direct + Utilities 160.00 is ONE 250.00 slice. Its
    drilldown, and a budget bar's, therefore sends ``category_match=subtree``
    (master-includes-subs, the list endpoint's default). A forecast bar is
    still grouped by own category and sends ``category_match=exact``. Pairing
    a figure with the other mode opens a list that disagrees with the number
    the user clicked: 90.00 of rows under a 250.00 slice, or the reverse.
    It also sends ``spent=true``, not ``status=settled``, for the same reason.
    """
    return await spending_service.compute_spending_by_category(
        db, current_user.org_id, period_start=period_start
    )


@router.get("/{transaction_id}", response_model=TransactionResponse)
async def get_transaction(
    transaction_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    tx = await svc.get_transaction(db, current_user.org_id, transaction_id)
    return svc.to_response(tx)


@router.put("/{transaction_id}", response_model=TransactionResponse)
async def update_transaction(
    transaction_id: int,
    body: TransactionUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    tx = await svc.update_transaction(db, current_user.org_id, transaction_id, body)
    return svc.to_response(tx)


@router.post("/{transaction_id}/skip", response_model=TransactionResponse)
async def skip_transaction_occurrence(
    transaction_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Skip one already-generated recurring occurrence (TBD-272). Terminal."""
    tx = await recurring_service.skip_occurrence(db, current_user.org_id, transaction_id)
    return svc.to_response(tx)


@router.post(
    "/{transaction_id}/promote-to-recurring",
    response_model=TransactionResponse,
    status_code=201,
)
async def promote_transaction_to_recurring(
    transaction_id: int,
    body: PromoteToRecurringRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Promote an existing transaction into a recurring template.

    Creates a recurring template with the transaction's account, category,
    amount, type, and description, plus the supplied frequency and next due
    date. Sets the transaction's recurring_id to point at the new template.
    Atomic in a single DB transaction.

    Out of scope: transfer legs (returns 400) and re-promotion of an
    already-recurring transaction (returns 400).
    """
    tx = await svc.promote_to_recurring(
        db, current_user.org_id, transaction_id, body
    )
    return svc.to_response(tx)


@router.delete("/{transaction_id}", response_model=DeleteTransactionResponse)
async def delete_transaction(
    transaction_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete one transaction.

    TBD-294: returns a body (was 204) because the delete can have a
    user-visible side effect. Any row that pointed AT this one and was
    excluded from balances only by that link is marked REJECTED, so the FK's
    ``ON DELETE SET NULL`` cannot silently turn it back into an ordinary
    transaction. That demotion is irreversible through the API, so the
    response names the rows it happened to.
    """
    demoted_ids = await svc.delete_transaction(
        db, current_user.org_id, transaction_id
    )
    return DeleteTransactionResponse(deleted=True, demoted_ids=demoted_ids)


@router.post("/bulk-delete", response_model=BulkDeleteResponse)
async def bulk_delete_transactions(
    body: BulkDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete multiple transactions atomically.

    Cross-org IDs are silently skipped. Transfer-pair halves cascade.
    Cap: 500 IDs per request (enforced by Pydantic).
    """
    unique_ids = list(dict.fromkeys(body.ids))
    (
        deleted_count,
        skipped_ids,
        demoted_ids,
        skipped_adjustment_ids,
    ) = await svc.bulk_delete_transactions(db, current_user.org_id, unique_ids)
    return BulkDeleteResponse(
        requested_count=len(unique_ids),
        deleted_count=deleted_count,
        skipped_ids=skipped_ids,
        demoted_ids=demoted_ids,
        skipped_adjustment_ids=skipped_adjustment_ids,
    )


@router.post("/bulk-update", response_model=BulkUpdateResponse)
async def bulk_update_transactions(
    body: BulkUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply optional field updates (category/status/account/tags/date/
    settled_date) to many transactions. Partial success: ``updated_count``
    counts every row that applied at least one field; ``skipped[]`` lists only
    rows where NO field could be applied (not found, manual adjustment, a
    failed update, or a row that takes none of the requested fields), each with
    a reason. A row that applies some fields but not others (e.g. category
    applies but the tag merge fails, or the date is not applied to a recurring
    occurrence) still counts as updated, is NOT in skipped[], and is listed in
    ``notes[]`` with what it did not take. Transfers accept category only.

    Category, status, account, date and settled_date are applied to a row
    together: if that update fails (e.g. a settled_date before the row's date)
    none of them land and the row is skipped with the reason (TBD-763).
    ``date`` and ``settled_date`` set a date, they do not shift one; ``date``
    is not applied to recurring occurrences or transfer legs. ``settled_date``
    applies to rows that are, or are being, settled, and to rows that stay
    pending as their expected settlement (TBD-791; a transfer only while both
    legs are pending, and both move).
    """
    updated_count, skipped, notes = await svc.bulk_update_transactions(
        db,
        current_user.org_id,
        body.ids,
        category_id=body.category_id,
        status=body.status,
        account_id=body.account_id,
        tags=body.tags,
        date=body.date,
        settled_date=body.settled_date,
        actor_user_id=current_user.id,
    )
    return BulkUpdateResponse(
        requested_count=len(dict.fromkeys(body.ids)),
        updated_count=updated_count,
        skipped=[BulkUpdateSkip(id=i, reason=r) for i, r in skipped],
        notes=[BulkUpdateNote(id=i, note=n) for i, n in notes],
    )
