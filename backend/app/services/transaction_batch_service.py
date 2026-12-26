"""Manual batch transaction entry service (L3.2 Wave 2A).

Implements ``POST /api/v1/transactions/batch``. Rows are user-typed (not
imported from a bank file) and therefore land with ``is_imported=False``.
Each row runs inside its own ``db.begin_nested()`` savepoint so a single
failing row doesn't take down the rest of the batch — failures are
collected into a per-row error list and returned to the caller.

The endpoint sits outside the import router by design (see spec
§0.2 in ``2026-05-12-l3-2-import-contracts.md``): manual batch entry
doesn't go through file preview, transfer detection, or
duplicate-of-linked-leg checks. Per-row validation mirrors the
single-row ``create_transaction`` path (account + category org-scope,
category-type compatibility, amount/date bounds enforced by the
shared ``TransactionCreate`` schema).

Smart-rules learning runs best-effort AFTER each successful row's
savepoint commits — mirroring the single-row create path — so a
learn failure on row N never poisons rows N+1..M.
"""
from __future__ import annotations

import datetime
import hashlib
import logging
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app._time import utcnow_naive
from app.models.transaction_batch_key import TransactionBatchKey
from app.schemas.import_batch import (
    BatchRowError,
    BatchRowResult,
    BatchTransactionsRequest,
    BatchTransactionsResponse,
)
from app.services import transaction_service
from app.services.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.services.category_rules_service import learn_from_choice
from app import tracing

logger = logging.getLogger(__name__)


def _error_message(exc: Exception) -> str:
    """Render a service-layer exception as a flat human-readable string.

    The domain exceptions (``ValidationError``, ``NotFoundError``,
    ``ConflictError``) carry either a ``detail`` attribute or a plain
    ``args[0]`` message; normalize them so the response payload stays
    a flat ``{"row_number": int, "error": str}`` shape. Unexpected
    exceptions surface as a generic message so we never leak SQL
    state or stack frames to the client.
    """
    if isinstance(exc, (ValidationError, ConflictError)):
        detail = getattr(exc, "detail", None)
        if isinstance(detail, str):
            return detail
        if detail is not None:
            return str(detail)
        return str(exc) or exc.__class__.__name__
    if isinstance(exc, NotFoundError):
        return str(exc) or "not found"
    return "Internal error processing row"


async def create_batch(
    db: AsyncSession,
    org_id: int,
    body: BatchTransactionsRequest,
    *,
    all_or_nothing: bool = False,
) -> BatchTransactionsResponse:
    """Process a manual batch entry request.

    ``all_or_nothing`` (the agent's confirm, TBD-671): the first failing row,
    or a rule that cannot be learned, raises instead of being reported, and
    the caller rolls back. What follows is the default.

    Per-row contract:
      * Each row gets its own ``db.begin_nested()`` savepoint.
      * Validation errors / conflicts / not-found errors are caught,
        the savepoint rolls back, and a ``BatchRowError`` is appended.
      * Unexpected exceptions are logged and surface as a generic
        per-row error (never as a 500 — one bad row must not kill
        the batch).
      * Successful rows are flushed inside the savepoint, then the
        savepoint commits and the row's ID is appended to ``results``.

    Smart-rules learning runs OUTSIDE the per-row savepoint after each
    successful insert, best-effort, to match the single-row create
    semantics. A learn failure is logged but never bubbles up.

    The caller (the router) owns the outer transaction's final
    ``db.commit()``. Returning the response object signals success;
    the router commits once at the end so all surviving rows land
    atomically from the client's perspective.
    """
    results: list[BatchRowResult] = []
    errors: list[BatchRowError] = []

    for row in body.rows:
        try:
            async with db.begin_nested():
                tx = await transaction_service._create_transaction_no_commit(
                    db,
                    org_id,
                    row.transaction,
                    is_imported=False,
                )
            results.append(
                BatchRowResult(row_number=row.row_number, transaction_id=tx.id)
            )
        except (ValidationError, ConflictError, NotFoundError) as exc:
            if all_or_nothing:
                raise
            errors.append(
                BatchRowError(
                    row_number=row.row_number,
                    error=_error_message(exc),
                )
            )
        except Exception as exc:  # noqa: BLE001 — defensive: log + continue.
            if all_or_nothing:
                raise
            logger.error(
                "transactions.batch.row_unexpected_error",
                extra={
                    "org_id": org_id,
                    "row_number": row.row_number,
                    "error": tracing.error_summary(exc),
                    "error_type": type(exc).__name__,
                },
            )
            errors.append(
                BatchRowError(
                    row_number=row.row_number,
                    error=_error_message(exc),
                )
            )

    # Best-effort smart-rules learning per committed row. Each learn
    # runs in its OWN savepoint so a learn failure only rolls back its
    # own staged rule (not the row it would have learned from, and
    # never another row). This mirrors the single-row create path's
    # try/except-around-learn semantics while staying compatible with
    # the outer transaction the router will commit at the end.
    for result in results:
        try:
            async with db.begin_nested():
                tx = await transaction_service.get_transaction(
                    db, org_id, result.transaction_id
                )
                await learn_from_choice(
                    db,
                    org_id=org_id,
                    description=tx.description,
                    category_id=tx.category_id,
                    source="user_edit",
                )
        except Exception as exc:  # noqa: BLE001 — best effort.
            if all_or_nothing:
                raise
            logger.warning(
                "transactions.batch.learn_failed",
                extra={
                    "org_id": org_id,
                    "row_id": result.transaction_id,
                    "error": tracing.error_summary(exc),
                    "error_type": type(exc).__name__,
                },
            )

    return BatchTransactionsResponse(
        imported_count=len(results),
        error_count=len(errors),
        results=results,
        errors=errors,
    )


# ── TBD-784: Idempotency-Key ────────────────────────────────────────────────
#
# A keyed batch inserts its ``transaction_batch_keys`` row BEFORE the rows and
# the router commits both together. A second request with the same key blocks
# on the unique index until the first commits, then hits the duplicate, rolls
# back (it has written nothing yet) and returns the stored response. If the
# first request rolls back instead, the second one's insert goes through and
# it writes the rows itself. So a committed key always carries its response.

KEY_TTL_HOURS = 24


def _request_hash(body: BatchTransactionsRequest) -> str:
    return hashlib.sha256(body.model_dump_json().encode()).hexdigest()


async def _find_key(
    db: AsyncSession, org_id: int, user_id: int, key: str
) -> TransactionBatchKey | None:
    return await db.scalar(
        select(TransactionBatchKey)
        .where(
            TransactionBatchKey.idempotency_key == key,
            TransactionBatchKey.org_id == org_id,
            TransactionBatchKey.user_id == user_id,
        )
        .execution_options(populate_existing=True)
    )


def _replay(
    row: TransactionBatchKey, request_hash: str
) -> BatchTransactionsResponse:
    if row.request_hash != request_hash:
        raise ConflictError(
            "This Idempotency-Key was already used for a different batch; "
            "send a new key for new rows"
        )
    return BatchTransactionsResponse.model_validate(row.response).model_copy(
        update={"replayed": True}
    )


async def create_batch_with_key(
    db: AsyncSession,
    org_id: int,
    user_id: int,
    body: BatchTransactionsRequest,
    key: str,
) -> BatchTransactionsResponse:
    """``create_batch`` once per (org, user, key) within ``KEY_TTL_HOURS``.

    A repeat with the same body returns the first response with
    ``replayed=True`` and writes nothing; with another body it is a 409. The
    caller commits, as for ``create_batch``.
    """
    request_hash = _request_hash(body)
    now = utcnow_naive()
    existing = await _find_key(db, org_id, user_id, key)
    if existing is not None:
        if existing.created_at > now - datetime.timedelta(hours=KEY_TTL_HOURS):
            return _replay(existing, request_hash)
        # Expired: the key is free again. A Core delete, because a concurrent
        # request may already have removed it (0 rows is fine here).
        await db.execute(
            delete(TransactionBatchKey).where(TransactionBatchKey.id == existing.id)
        )

    claim = TransactionBatchKey(
        org_id=org_id, user_id=user_id, idempotency_key=key,
        request_hash=request_hash, created_at=now,
    )
    db.add(claim)
    try:
        await db.flush()
    except IntegrityError:
        # A concurrent request with this key committed first. A fresh
        # transaction sees its row.
        await db.rollback()
        existing = await _find_key(db, org_id, user_id, key)
        if existing is None:
            raise
        return _replay(existing, request_hash)

    response = await create_batch(db, org_id, body)
    claim.response = response.model_dump(mode="json")
    return response
