"""Reconciliation service (L3.2 Wave 2B).

Owns the state-machine for post-import reconciliation. The wire shapes
come from ``app.schemas.import_reconciliation`` (frozen in Wave 1, see
``specs/2026-05-12-l3-2-import-contracts.md`` §3). This module is the
authoritative place that:

* creates an ``ImportBatch`` header when CSV / OFX confirm commits a
  batch of transactions,
* validates state-machine transitions and applies them atomically,
* keeps the denormalized ``row_count`` / ``accepted_count`` /
  ``pending_count`` columns in sync as rows transition,
* auto-closes the batch when ``pending_count`` drops to zero.

Public entry points:

* ``create_import_batch(db, org_id, user_id, account_id, source_format,
  file_name, transaction_ids) -> ImportBatch``
* ``reconcile_request(db, org_id, batch_id, request) ->
  ReconcileBatchResponse`` -- top-level handler called from the router.
* ``close_batch_if_complete(db, batch) -> bool`` -- auto-close helper.

The transition table (§3.3 / §3.4) is encoded as ``ALLOWED_TRANSITIONS``
below. Disallowed transitions raise ``ConflictError`` so FastAPI's global
handler maps them to HTTP 409 with the source + target state in the
detail message.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

import logging
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.import_batch import (
    ImportBatch,
    ImportBatchStatus,
    ImportSourceFormat,
)
from app.models.recurring import RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus
from app.schemas.import_reconciliation import (
    BoundOccurrence,
    ImportBatchDetail,
    ImportBatchHeader,
    ReconcileBatchRequest,
    ReconcileBatchResponse,
    ReconciliationError,
    ReconciliationRow,
    ReconciliationState,
    ReconciliationTransition,
)
from app.services.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationError,
)
# transaction_filters lives in its own module precisely so it can be imported
# at module scope from anywhere: it depends on models only, never on services.
from app.services.transaction_filters import (
    REVERTED_RECONCILIATION_STATES,
    is_reciprocal_pair,
)

logger = logging.getLogger(__name__)


# Allowed state transitions (server-authoritative; spec §3.4 / §0.3).
# The keys are SOURCE states; the values list the ALLOWED targets.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    ReconciliationState.PENDING_REVIEW.value: frozenset(
        {
            ReconciliationState.MATCHED.value,
            ReconciliationState.EDITED.value,
            ReconciliationState.SKIPPED.value,
            ReconciliationState.ACCEPTED.value,
            ReconciliationState.REJECTED.value,
        }
    ),
    ReconciliationState.UNMATCHED.value: frozenset(
        {
            ReconciliationState.MATCHED.value,
            ReconciliationState.EDITED.value,
            ReconciliationState.SKIPPED.value,
            ReconciliationState.ACCEPTED.value,
            ReconciliationState.REJECTED.value,
        }
    ),
    ReconciliationState.MATCHED.value: frozenset(
        {ReconciliationState.ACCEPTED.value}
    ),
    ReconciliationState.EDITED.value: frozenset(
        {ReconciliationState.ACCEPTED.value}
    ),
    # ACCEPTED is normally terminal but supports an explicit "reopen"
    # path back to PENDING_REVIEW (spec §0.3, "rare; supports 'wait, I
    # made a mistake'").
    ReconciliationState.ACCEPTED.value: frozenset(
        {ReconciliationState.PENDING_REVIEW.value}
    ),
    # SKIPPED and REJECTED are terminal (§3.4 invariant 2).
    ReconciliationState.SKIPPED.value: frozenset(),
    ReconciliationState.REJECTED.value: frozenset(),
}

# States that count toward the batch's ``pending_count``. The batch is
# auto-closed once no row is in any of these.
PENDING_STATES: frozenset[str] = frozenset(
    {
        ReconciliationState.PENDING_REVIEW.value,
        ReconciliationState.UNMATCHED.value,
    }
)

# L3.2 Wave 2B (PR #247 round 4 P1) -- ledger-correct balance bookkeeping.
#
# Imported SETTLED rows applied ``accounts.balance`` at confirm time
# (via ``transaction_service.apply_balance``). The cached balance must
# stay in sync with the **reportable set** of transactions, not with
# the reconciliation state in isolation -- otherwise transitions that
# flip reportability through OTHER paths (e.g. MATCHED setting
# ``linked_transaction_id``) silently desync the cached balance from
# the aggregates the user sees in dashboards / budgets.
#
# ⚠ TBD-308: this block used to name ``is_reportable_transaction`` as the
# "source of truth for does this row contribute to the cached balance". That
# sentence was FALSE and it caused a live balance-invariant break. That
# predicate ANDs ``linked_transaction_id is None``, so it answers False for
# EVERY linked row -- it cannot distinguish "this row's amount is inside
# accounts.balance" from "this row is a transfer leg". Skipping a reciprocal
# transfer leg therefore diffed False -> False and reverted nothing, while
# ``balance_contribution_filter`` dropped the row from the reconstruction on
# its state clause. "Counts as income/expense" is a REPORTS question;
# "is inside accounts.balance" is a BALANCE question.
#
# Source of truth is ``transaction_filters.contributes_to_cached_balance``,
# the predicate written for exactly that question. The bookkeeping rule stays
# a simple before/after diff:
#
#   source_in_cached_balance  target_in_cached_balance  action
#   ------------------------  ------------------------  -------
#            True                      True             no-op
#            False                     False            no-op
#            True                      False            revert_balance
#            False                     True             apply_balance
#
# For ``is_manual_adjustment = False`` the two predicates differ IF AND ONLY
# IF the row is reciprocal: unlinked rows and one-way (reconcile-match) rows
# get identical answers from both. Within that scope the correction changes
# exactly the reciprocal-leg cells and nothing else.
#
# That scope qualifier is load-bearing, not throat-clearing: the predicates
# ALSO differ on ``is_manual_adjustment`` (``is_reportable_transaction`` ANDs
# ``not is_manual_adjustment``; ``contributes_to_cached_balance`` has no such
# term). That cell is unreachable HERE -- ``_reconcile_one`` requires
# ``import_batch_id == batch.id``, and ``adjust_account_balance`` creates its
# rows with ``is_imported=False`` and never enrols them in a batch -- and if it
# ever became reachable, the NEW answer is the correct one: a manual
# adjustment's amount IS inside ``accounts.balance`` (see
# ``reconcile_account``). So this is a latent improvement, not a latent bug.
# Do not "restore symmetry" by adding an ``is_manual_adjustment`` term.
#
# ⚠ ``contributes_to_cached_balance`` needs the PARTNER and fails OPEN when it
# cannot be resolved, so the partner is resolved once in ``_reconcile_one``
# and threaded through. See the warning on ``_apply_balance_for_transition``.
#
# Round 3's ``_BALANCE_KEPT_STATES`` matrix got MATCHED -> ACCEPTED
# wrong: the link was already set on entering MATCHED, so the matrix
# re-applied based on state alone. A before/after diff on the membership
# predicate is correct by construction across every transition.


# ── Batch creation (called from CSV / OFX confirm) ──────────────────────────


async def create_import_batch(
    db: AsyncSession,
    *,
    org_id: int,
    user_id: int,
    account_id: int,
    source_format: ImportSourceFormat | str,
    file_name: str,
    transaction_ids: Iterable[int],
) -> ImportBatch:
    """Persist a new ``import_batches`` row and link the imported
    transactions to it.

    The import confirm no longer calls this: since TBD-737 it creates its
    header up front and links each committed chunk to it (see
    ``import_service._claim_confirm``). This remains the one-shot form for
    callers that already hold every transaction ID: the caller passes the IDs
    of every transaction it just committed (plain creates + import-source
    paired legs). NULL
    ``import_batch_id`` rows -- like the synthetic partner leg of a
    create_transfer_pair -- stay NULL because they didn't come from the
    bank file.

    The function:

    1. Coerces ``source_format`` to the model enum.
    2. Inserts the ``ImportBatch`` header.
    3. Backfills ``transactions.import_batch_id`` for the provided IDs.
    4. Sets denormalized counters: ``row_count``, ``accepted_count``,
       ``pending_count``. CSV / OFX confirm rows land as ACCEPTED per
       spec §3.2.1, so ``accepted_count == row_count`` and
       ``pending_count == 0`` at creation time.

    Caller owns the outer transaction; this function flushes but does
    not commit.
    """
    ids = [tid for tid in transaction_ids if tid is not None]
    if not ids:
        # No bank-sourced rows to attach -- e.g., an OFX upload where
        # every row was dropped as duplicate. Don't create an empty
        # batch; that would clutter the inbox with a "0 rows" entry.
        raise ValidationError(
            "create_import_batch called with empty transaction_ids"
        )

    if isinstance(source_format, str):
        try:
            source_format_enum = ImportSourceFormat(source_format)
        except ValueError as exc:
            allowed = ", ".join(repr(e.value) for e in ImportSourceFormat)
            raise ValidationError(
                f"unknown source_format {source_format!r}; "
                f"expected one of {allowed}"
            ) from exc
    else:
        source_format_enum = source_format

    batch = ImportBatch(
        org_id=org_id,
        account_id=account_id,
        source_format=source_format_enum,
        file_name=file_name,
        created_by_user_id=user_id,
        status=ImportBatchStatus.OPEN,
        row_count=len(ids),
        # Decision 3 (§3.2.1): committed rows land ACCEPTED, so the
        # batch opens fully accepted with zero pending. The inbox shows
        # it as "closed" immediately because the auto-close helper runs
        # at the end of each ``reconcile_request`` -- but the
        # create-side keeps the batch ``OPEN`` so a future per-format
        # opt-in (e.g. flipping OFX-confirm to land ``PENDING_REVIEW``)
        # works without a schema change.
        accepted_count=len(ids),
        pending_count=0,
    )
    db.add(batch)
    await db.flush()  # populate batch.id

    # Backfill the FK on the imported transactions. Single UPDATE keeps
    # the row count off the per-row hot path and avoids loading the
    # transaction objects again.
    await db.execute(
        update(Transaction)
        .where(
            Transaction.id.in_(ids),
            Transaction.org_id == org_id,
        )
        .values(import_batch_id=batch.id)
    )

    logger.info(
        "import.batch_created",
        extra={
            "org_id": org_id,
            "batch_id": batch.id,
            "source_format": source_format_enum.value,
            "row_count": len(ids),
        },
    )

    return batch


# ── Batch fetch helpers ──────────────────────────────────────────────────────


async def get_batch_for_update(
    db: AsyncSession, *, org_id: int, batch_id: int
) -> ImportBatch:
    """Lock an ``import_batches`` row for the duration of a reconcile
    request. Raises ``NotFoundError`` when the batch is missing or
    belongs to another org (org-scoped 404 hides existence)."""
    result = await db.execute(
        select(ImportBatch)
        .where(
            ImportBatch.id == batch_id,
            ImportBatch.org_id == org_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    batch = result.scalar_one_or_none()
    if batch is None:
        raise NotFoundError("ImportBatch")
    return batch


# ── Batch detail fetch (for GET inbox endpoint) ─────────────────────────────


async def get_batch_detail(
    db: AsyncSession, *, org_id: int, batch_id: int
) -> ImportBatchDetail:
    """Return the batch header + per-row reconciliation snapshot.

    Computes ``duplicate_warning`` per row by looking up cross-batch
    FITID matches: any transaction in the same org with the same
    ``fitid`` but a different ID lights the warning. This is the
    "Possible duplicate of <descr> on <date>" callout in the recon UI.
    The warning is informational; the user can override with "Mark as
    different" by accepting the row anyway.
    """
    batch = await db.scalar(
        select(ImportBatch).where(
            ImportBatch.id == batch_id,
            ImportBatch.org_id == org_id,
        )
    )
    if batch is None:
        raise NotFoundError("ImportBatch")

    tx_result = await db.execute(
        select(Transaction)
        .where(
            Transaction.import_batch_id == batch_id,
            Transaction.org_id == org_id,
        )
        .order_by(Transaction.id)
    )
    transactions = list(tx_result.scalars().all())

    # Cross-batch FITID warnings: find every transaction in the org
    # whose ``fitid`` matches a non-NULL fitid on a row in this batch
    # AND is NOT in this batch. Single query keeps the per-row check
    # off the hot path.
    fitids_in_batch = [t.fitid for t in transactions if t.fitid]
    dup_warning_map: dict[str, int] = {}
    if fitids_in_batch:
        # PR #247 P2 fix: SQL three-valued logic excludes NULL rows from
        # ``import_batch_id != batch_id``. Legacy transactions (pre-
        # batches feature, ``import_batch_id IS NULL``) and any future
        # row whose FK was cleared by ``ON DELETE SET NULL`` must still
        # surface as duplicate candidates. ``or_(... , is_(None))``
        # widens the predicate to catch them.
        #
        # Account scope: bank FITIDs are unique within an account, so
        # we restrict the dup lookup to the same account as the batch
        # to avoid flagging legitimately-distinct rows on other
        # accounts that happen to share a FITID string.
        dup_result = await db.execute(
            select(Transaction.id, Transaction.fitid).where(
                Transaction.org_id == org_id,
                Transaction.account_id == batch.account_id,
                Transaction.fitid.in_(fitids_in_batch),
                or_(
                    Transaction.import_batch_id != batch_id,
                    Transaction.import_batch_id.is_(None),
                ),
            )
        )
        for row in dup_result.all():
            if row.fitid and row.fitid not in dup_warning_map:
                dup_warning_map[row.fitid] = row.id

    # TBD-385: which rows are one leg of a REAL transfer.
    #
    # ⚠ The partner is USUALLY outside this batch, so it is fetched rather than
    # looked up among ``transactions``.
    #
    # ⚠⚠ It is NOT always outside. An earlier version of this comment argued
    # "``_link_pair`` requires two different accounts and an ``ImportBatch`` has
    # a single ``account_id``, so two rows of one batch can never be a
    # reciprocal pair". That is FALSE and is recorded here so it is not
    # re-derived: ``ImportBatch.account_id`` is a HEADER column and nothing
    # constrains a row's own ``account_id`` to it. F7 in
    # ``test_skipped_transfer_leg_balance.py`` builds the counterexample --
    # two rows on different accounts, both enrolled in one batch, then paired --
    # and in production ``TransactionUpdate.account_id`` is settable, so a batch
    # row can be moved and then paired with a sibling.
    #
    # The query is correct either way: ``Transaction.id.in_(linked_ids)`` does
    # not exclude batch members, so an in-batch partner resolves normally (and
    # to the same identity-mapped instance). Do not "optimise" this into a
    # lookup over ``transactions`` on the strength of the false claim.
    #
    # ⚠ Mutuality via ``is_reciprocal_pair``, never ``linked_transaction_id is
    # not None``. One bulk query over the linked subset only, skipped entirely
    # when no row is linked -- mirroring the ``fitids_in_batch`` guard above.
    linked_ids = {
        t.linked_transaction_id
        for t in transactions
        if t.linked_transaction_id is not None
    }
    partner_map: dict[int, Transaction] = {}
    if linked_ids:
        partner_result = await db.execute(
            select(Transaction).where(
                Transaction.id.in_(linked_ids),
                Transaction.org_id == org_id,
            )
        )
        partner_map = {p.id: p for p in partner_result.scalars().all()}

    rows: list[ReconciliationRow] = []
    for tx in transactions:
        warning_target = (
            dup_warning_map.get(tx.fitid) if tx.fitid else None
        )
        rows.append(
            ReconciliationRow(
                transaction_id=tx.id,
                date=tx.date,
                description=tx.description,
                amount=tx.amount,
                type=("income" if tx.type.value == "income" else "expense"),
                reconciliation_state=ReconciliationState(
                    tx.reconciliation_state
                ),
                fitid=tx.fitid,
                linked_transaction_id=tx.linked_transaction_id,
                duplicate_warning=warning_target is not None,
                duplicate_warning_target=warning_target,
                is_reciprocal_transfer_leg=is_reciprocal_pair(
                    tx, partner_map.get(tx.linked_transaction_id)
                ),
                bound_occurrence=_bound_occurrence(
                    tx, partner_map.get(tx.linked_transaction_id)
                ),
            )
        )

    header = ImportBatchHeader(
        id=batch.id,
        account_id=batch.account_id,
        source_format=batch.source_format,
        file_name=batch.file_name,
        created_at=batch.created_at,
        created_by_user_id=batch.created_by_user_id,
        status=("closed" if batch.status.value == "closed" else "open"),
        total_rows=batch.row_count,
        pending_count=batch.pending_count,
    )

    return ImportBatchDetail(batch=header, rows=rows)


def _bound_occurrence(tx: Transaction, occ: Transaction | None) -> BoundOccurrence | None:
    if tx.bind_prev_status is None or occ is None or occ.bound_bank_tx_id != tx.id:
        return None
    return BoundOccurrence(
        occurrence_id=occ.id, description=occ.description, date=occ.date, amount=occ.amount,
        can_unbind=(
            occ.recurring_id is not None
            and occ.reconciliation_state not in REVERTED_RECONCILIATION_STATES
        ),
    )


# ── Transition validation ───────────────────────────────────────────────────


def _validate_payload_shape(transition: ReconciliationTransition) -> None:
    """Enforce per-target payload invariants:

    * ``EDITED`` REQUIRES ``edits``;
    * ``MATCHED`` REQUIRES ``match_with_transaction_id``;
    * every other target FORBIDS both.
    """
    target = transition.to_state.value
    if target == ReconciliationState.EDITED.value:
        if transition.edits is None:
            raise ValidationError(
                "EDITED transition requires 'edits'"
            )
        if transition.match_with_transaction_id is not None:
            raise ValidationError(
                "EDITED transition does not accept 'match_with_transaction_id'"
            )
    elif target == ReconciliationState.MATCHED.value:
        if transition.match_with_transaction_id is None:
            raise ValidationError(
                "MATCHED transition requires 'match_with_transaction_id'"
            )
        if transition.edits is not None:
            raise ValidationError(
                "MATCHED transition does not accept 'edits'"
            )
    else:
        if transition.edits is not None:
            raise ValidationError(
                f"{target.upper()} transition does not accept 'edits'"
            )
        if transition.match_with_transaction_id is not None:
            raise ValidationError(
                f"{target.upper()} transition does not accept "
                "'match_with_transaction_id'"
            )


def _validate_transition(
    *, source_state: str, target_state: str
) -> None:
    """Look up (source, target) in ``ALLOWED_TRANSITIONS``. Raise
    ``ConflictError`` (-> 409) for any disallowed transition; the message
    spells out both states so the frontend can render an actionable
    diagnostic."""
    allowed = ALLOWED_TRANSITIONS.get(source_state)
    if allowed is None:
        # source_state value isn't in the enum at all. Shouldn't reach
        # here in practice -- the DB column is a tight ENUM -- but the
        # guard pays for itself the day someone writes an unbounded
        # string by mistake.
        raise ConflictError(
            f"unknown source state {source_state!r}"
        )
    if target_state not in allowed:
        raise ConflictError(
            f"reconciliation transition not allowed: "
            f"{source_state} -> {target_state}"
        )


# ── Single-row reconciliation ───────────────────────────────────────────────


class ReconciliationPreview:
    """Run the same transitions on transient copies of locked rows, without
    flushing a link, moving money or committing. Keep one copy per row so
    later transitions see earlier changes even after a locking refresh.
    """

    def __init__(self) -> None:
        self.rows: dict[Transaction | ImportBatch | Account, Transaction | ImportBatch | Account] = {}

    def project(self, row: Transaction | ImportBatch | Account):
        if row in self.rows:
            return self.rows[row]
        if isinstance(row, Transaction):
            copy = Transaction(**{c.key: getattr(row, c.key) for c in Transaction.__table__.columns})
        elif isinstance(row, ImportBatch):
            copy = ImportBatch(
                id=row.id, status=row.status, pending_count=row.pending_count,
                accepted_count=row.accepted_count,
            )
        else:
            copy = Account(balance=row.balance)
        self.rows[row] = copy
        return copy


async def _apply_edits(
    db: AsyncSession,
    *,
    org_id: int,
    tx: Transaction,
    transition: ReconciliationTransition,
    link_target: Transaction | None,
    source_in_cached_balance: bool,
    projection: ReconciliationPreview | None = None,
) -> None:
    """Apply ``ReconciliationEdits`` to a transaction in place.

    Only updates the fields the user actually changed (the schema lets
    every field be ``None`` to mean "leave it alone"). Integrity rules
    (owner-review fix on PR #247):

    * **Balance bookkeeping** -- an ``amount`` edit on a SETTLED row whose
      amount is ACTUALLY INSIDE ``accounts.balance`` reverts the original
      delta and applies the new one, reusing the same ``revert_balance`` +
      ``apply_balance`` primitives ``transaction_service`` uses on CRUD.
      See the TBD-310 note below for why ``status`` alone is the wrong gate.

    * **Category ownership + type compatibility** -- a ``category_id``
      edit routes through ``transaction_service.validate_category_for_type``
      which rejects cross-org and incompatible-type categories with
      ``ValidationError`` (-> 400 at the wire). We do NOT trust the
      payload to carry a legitimate ID.

    * **TRANSFER guardrail** -- a genuine transfer leg needs the
      partner-locking dance from ``transaction_service.update_transaction``
      (amount mirror, currency + opposite-type invariants) which the inbox
      does not implement, so we refuse it. PENDING rows DO get their balance
      change deferred to settlement just like fresh PENDING rows do.

    Date / description edits are direct attribute writes. SETTLED
    rows mirror ``settled_date = date`` so the SETTLED-implies-
    settled_date model invariant holds.

    ⚠ TBD-310 -- the two parameters below, and why NEITHER may be re-derived
    here. Both are computed by ``_reconcile_one`` from the RAW, org-scoped
    link target BEFORE any mutation, and threaded in:

    * ``link_target`` -- whatever ``linked_transaction_id`` points at. RAW.
      The refusal asks ``is_reciprocal_pair(tx, link_target)``, which fails
      CLOSED: an unproven link never blocks an edit. This guard used to test
      ``linked_transaction_id is not None``, which was WRONG in both
      directions -- ``_apply_match`` writes that column ONE-WAY for a
      reconcile match, ``ACCEPTED -> PENDING_REVIEW`` is a legal reopen, and
      nothing clears the link on reopen, so a reopened matched row was
      uneditable forever and the error blamed a transfer that did not exist.

    * ``source_in_cached_balance`` -- the PRE-MUTATION answer to "is this
      row's amount inside ``accounts.balance`` right now". A one-way matched
      row answers **False**: the MATCHED transition already reverted it. The
      old gate asked ``status == settled``, which answers "was this ever
      applied", not "is it in there now" -- the same wrong question TBD-308
      fixed one function down.

    ⚠⚠ THE TRAP, and it is the highest-probability wrong implementation
    here. Do NOT write::

        partner = link_target if is_reciprocal_pair(tx, link_target) else None
        if contributes_to_cached_balance(tx, partner):   # WRONG

    ``contributes_to_cached_balance`` fails **OPEN** on a ``None`` partner, so
    for every matched row (where that expression yields ``None``) the gate is
    VACUOUSLY TRUE: the refusal disappears, the balance drifts by the full
    edit delta, and every status-code test stays green. Both questions take
    the RAW ``link_target``. Same trap documented at
    ``transaction_service.update_transaction`` and fenced by F41 in
    ``tests/services/test_matched_row_actions.py`` -- measured, the half-fix
    drifts -75.00 with all 122 tests of the seven reconcile suites green.

    ⚠ The revert and the apply are ONE gate in two halves. Gating only the
    revert drifts by the full new amount; gating only the apply drifts by the
    full old amount. Either half alone is worse than gating neither.
    """
    # Import here to avoid a circular import: reconciliation_service is
    # imported by import_service, and transaction_service imports a
    # few schemas that touch import paths.
    from app.services.transaction_service import (
        apply_balance,
        get_account_for_update,
        refuse_row_date_at_frontier,
        revert_balance,
        validate_category_for_type,
    )

    edits = transition.edits
    if edits is None:
        return

    # Refuse GENUINE transfer-leg edits: the partner row would drift. Narrow
    # on purpose -- mutuality, never non-nullness. ``is_reciprocal_pair``
    # fails CLOSED, so a one-way reconcile match reads as an ordinary
    # editable row (TBD-310) while a real pair is still refused (F42).
    if is_reciprocal_pair(tx, link_target):
        logger.info(
            "reconcile.edit_refused_transfer_leg",
            extra={
                "org_id": org_id,
                "transaction_id": tx.id,
                "partner_id": link_target.id,
            },
        )
        raise ValidationError(
            "Cannot edit a transfer leg from the reconciliation inbox; "
            "edit it on the transactions page so both legs stay in sync."
        )

    if edits.description is not None:
        tx.description = edits.description

    # ── Category: validate ownership + type compatibility BEFORE write ──
    if edits.category_id is not None:
        await validate_category_for_type(
            db, edits.category_id, org_id, tx.type
        )
        tx.category_id = edits.category_id

    # ── Amount: revert old delta, apply new, never let balance drift ──
    if edits.amount is not None and edits.amount != tx.amount:
        # ⚠ BOTH terms, and both halves under ONE condition. ``settled``
        # alone moved money for a reopened matched row whose amount was
        # already reverted at match time (TBD-310); see the docstring.
        if tx.status.value == "settled" and source_in_cached_balance:
            # Lock the account row so a concurrent transaction can't
            # interleave between revert and apply.
            acct = await get_account_for_update(
                db, tx.account_id, org_id
            )
            if projection is not None:
                acct = projection.project(acct)
            revert_balance(acct, tx.amount, tx.type)
            apply_balance(acct, edits.amount, tx.type)
            # Forensic parity with ``_apply_balance_for_transition``: before
            # TBD-310 an amount edit moved the cached balance and logged
            # NOTHING, because that helper only fires on a membership flip
            # and an EDITED transition can never flip membership.
            #
            # ⚠ ``tx_type`` is NOT optional padding: without it the delta is
            # unsigned, and 100 -> 175 is +75 for INCOME and -75 for EXPENSE.
            # Key parity with the sibling emit below is what lets one query
            # answer "what moved this account's cached balance".
            #
            # ⚠ ``source_state`` is the SOURCE state only because
            # ``_apply_edits`` runs BEFORE ``_reconcile_one``'s state flip,
            # and ``target_state`` is hardcoded only because this function is
            # reached solely on the EDITED branch. Both are order-coupled to
            # the caller; move either and they start lying silently.
            # ``source_amount`` likewise reads the pre-mutation value only
            # because ``tx.amount = edits.amount`` sits BELOW this call.
            if projection is None:
                logger.info(
                    "import.reconcile.balance_changed",
                    extra={
                        "org_id": org_id,
                        "transaction_id": tx.id,
                        "account_id": tx.account_id,
                        "source_state": tx.reconciliation_state,
                        "target_state": ReconciliationState.EDITED.value,
                        "direction": "amount_edit",
                        "amount": str(edits.amount),
                        "tx_type": tx.type.value,
                        "source_amount": str(tx.amount),
                        "target_amount": str(edits.amount),
                    },
                )
        tx.amount = edits.amount

    # ── Date: mirror to settled_date when SETTLED so the model
    # invariant (and the period-bucket query) stay coherent ──
    if edits.date is not None:
        if tx.recurring_id is not None and edits.date != tx.date:
            # TBD-509/TBD-806: same guard as ``update_transaction`` -- refuse a
            # move to or past the frontier, and a move away from a row that
            # already sits at it.
            await refuse_row_date_at_frontier(
                db, org_id, tx.recurring_id, edits.date, tx.date,
            )
        tx.date = edits.date
        if tx.status.value == "settled":
            tx.settled_date = edits.date
        # TBD-407: a PENDING row keeps its EXPECTED settled_date, so moving
        # the date past it silently produces ``settled_date < date``. The
        # model's flush listener enforces only SETTLED-implies-settled_date,
        # never the ordering, and there is no CheckConstraint -- the single
        # enforcement of this rule anywhere is in
        # ``transaction_service.update_transaction``, which the inbox does
        # not call. Same message string on purpose: two surfaces, one rule.
        if tx.settled_date is not None and tx.settled_date < tx.date:
            raise ValidationError(
                "settled_date must be on or after date"
            )


def _is_recurring_occurrence(tx: Transaction) -> bool:
    """A row a series wrote (generation, materialise_next, or a non-imported promoted row).
    recurring_id alone is not enough: promote_to_recurring stamps it on imported rows too."""
    return tx.recurring_id is not None and not tx.is_imported and tx.import_batch_id is None


def _is_bindable_occurrence(tx: Transaction) -> bool:
    """An occurrence a bank row may settle. A transfer leg (paired, or unpaired but still
    carrying recurring_origin_id) is not: re-pricing one leg breaks the pair. A SETTLED leg
    keeps today's dedupe match (Guard 1, find_duplicate_of_linked_leg)."""
    return (
        _is_recurring_occurrence(tx)
        and tx.linked_transaction_id is None
        and tx.recurring_origin_id is None
        and tx.bound_bank_tx_id is None
    )


def _is_pending_hand_entry(tx: Transaction) -> bool:
    """A pending row the user entered: no series, no import, no transfer."""
    return (
        tx.status == TransactionStatus.PENDING
        and tx.recurring_id is None
        and tx.recurring_origin_id is None
        and tx.linked_transaction_id is None
        and tx.bound_bank_tx_id is None
        and not tx.is_imported
        and tx.import_batch_id is None
    )


async def _settle_hand_entry_from_bank(
    db: AsyncSession, *, org_id: int, entry: Transaction, bank_tx: Transaction,
    projection: ReconciliationPreview | None = None,
) -> None:
    """Settle a pending hand entry at the bank row's amount and date (TBD-861).

    The bank row proves the purchase happened. From here it is the match onto a
    settled entry that was always allowed: the entry carries the money and the
    caller's membership diff takes the bank row's out. No bind marker, so the
    user can still edit the entry. ``entry`` is locked by the caller, before the
    account lock taken here.
    """
    from app.services.transaction_service import apply_balance, get_account_for_update

    # Currency lives only on the account.
    if entry.account_id != bank_tx.account_id:
        raise ValidationError(
            "That pending transaction is on a different account.", code="match_account_mismatch",
        )
    if entry.type != bank_tx.type:
        raise ValidationError(
            "That pending transaction is not the same type (income or expense).",
            code="match_type_mismatch",
        )
    old_amount, old_date = entry.amount, entry.date
    entry.amount = bank_tx.amount
    entry.date = min(entry.date, bank_tx.settled_date)  # settled_date is never before date
    entry.settled_date = bank_tx.settled_date
    entry.status = TransactionStatus.SETTLED
    acct = await get_account_for_update(db, entry.account_id, org_id)
    if projection is not None:
        acct = projection.project(acct)
    apply_balance(acct, entry.amount, entry.type)
    # The only record of the earlier values. Ids, amounts and dates only.
    if projection is not None:
        return
    logger.info(
        "reconcile.match_settled_hand_entry",
        extra={
            "org_id": org_id,
            "transaction_id": bank_tx.id,
            "entry_id": entry.id,
            "old_amount": str(old_amount),
            "new_amount": str(entry.amount),
            "old_date": old_date.isoformat(),
            "new_date": entry.date.isoformat(),
        },
    )


async def _settle_occurrence_from_bank(
    db: AsyncSession,
    *,
    org_id: int,
    occurrence: Transaction,
    bank_tx: Transaction,
    projection: ReconciliationPreview | None = None,
) -> None:
    """Settle a recurring occurrence at the bank row's amount and payment date (TBD-755).

    The shared helper behind a reconcile MATCH onto a bindable occurrence, and
    the contract PR2's ``bind_occurrence`` reuses.

    The caller guarantees: ``occurrence`` is locked FOR UPDATE with
    ``populate_existing``, ``_is_bindable_occurrence(occurrence)`` holds and it
    is not reverted, ``bank_tx`` is SETTLED, and ``bank_tx.linked_transaction_id
    == occurrence.id`` is ALREADY assigned (autoflush writes it at this
    function's first query; do not wrap the call in ``no_autoflush``).

    It writes the durable bind marker (PR2): the occurrence's pre-bind state on
    ``bank_tx.bind_prev_*`` and ``occurrence.bound_bank_tx_id``, refusing a bank
    row that already carries one. It never writes the link, never touches the bank row's balance (the
    caller's membership diff reverts it), never locks or writes the template or
    a frontier field, and never commits. An existing occurrence's frontier was
    spent when the row was written, so there is nothing to advance; and taking
    the template lock here, after the occurrence's, would be the wrong order
    (``transaction_service.lock_templates``).

    The result: ``amount = bank amount``, ``date = min(due, paid)``,
    ``settled_date = paid``, SETTLED. The bank amount ends in
    ``accounts.balance`` exactly once, carried by the occurrence.

    ⚠ Residual deadlock, honestly stated. The link is written BEFORE the
    referrer probe on purpose: ``ix_transactions_linked`` is single-column, so
    the empty-result gap of the probe is shared across orgs, and probe-then-write
    deadlocks two concurrent binds (each gap-locks, then needs an
    insert-intention lock into the same gap). Link-first means each transaction
    inserts before it gap-locks. Two concurrent MULTI-transition reconcile
    requests can still cycle (the second transition's link insert can wait on
    the other request's probe gap), and the reconcile vs generation-sweep edges
    are unchanged. Because the index has no ``org_id`` column, all of this also
    applies ACROSS orgs: two different orgs' binds share the same gap. The loser gets InnoDB 1213, which surfaces as a 500; the
    whole request rolls back and a retry succeeds. SQLite cannot prove any of
    this, and no test claims to.
    """
    # Deferred, as in ``_apply_balance_for_transition``: module-load order.
    from app.services.transaction_service import (
        apply_balance,
        get_account_for_update,
        revert_balance,
    )

    # Currency lives only on the account, so this also keeps money from
    # crossing currencies.
    if occurrence.account_id != bank_tx.account_id:
        raise ValidationError(
            "That recurring occurrence is on a different account.",
            code="occurrence_account_mismatch",
        )
    if occurrence.type != bank_tx.type:
        raise ValidationError(
            "That recurring occurrence is not the same type (income or expense).",
            code="occurrence_type_mismatch",
        )

    paid = bank_tx.settled_date
    new_date = min(occurrence.date, paid)
    if new_date != occurrence.date:
        # C1: a promoted source row can BE the frontier occurrence
        # (``next_due_date <= tx.date`` seeds ``occurrences_elapsed=0``), and
        # generation's ``exists`` probe counts it at its date. Moving it earlier
        # would make generation write the occurrence a second time. A PLAIN
        # read, no lock: the frontier only moves forward past an existing row,
        # so a stale value is earlier than the committed one and can only
        # over-refuse; a retry succeeds.
        r = await db.scalar(
            select(RecurringTransaction).where(
                RecurringTransaction.id == occurrence.recurring_id,
                RecurringTransaction.org_id == org_id,
            )
        )
        if r is None or occurrence.date >= r.next_due_date:
            raise ConflictError(
                "That transaction is still the series' next occurrence, so it "
                "cannot move to an earlier date. Move the series' next due date "
                "past it first.",
                code="occurrence_on_frontier",
            )

    # A LOCKING read: two binds onto one occurrence serialize on its row lock,
    # but under MySQL REPEATABLE READ a plain SELECT would read the snapshot
    # from before that wait and miss the winner's committed link. A locking
    # read is a current read. ``id != bank_tx.id`` lets a re-match of the same
    # pair repair a legacy link; the state filter keeps a SKIPPED, stale-linked
    # earlier bank row from blocking.
    referrers = (
        select(Transaction.id)
        .where(
            Transaction.org_id == org_id,
            Transaction.linked_transaction_id == occurrence.id,
            Transaction.id != bank_tx.id,
            Transaction.reconciliation_state.not_in(REVERTED_RECONCILIATION_STATES),
        )
        .limit(1)
    )
    # Only execution has flushed links. In preview, projected rows replace
    # their stored versions, including links just created or released.
    projected_match = False
    if projection is None:
        referrers = referrers.with_for_update()
    else:
        projected = [row for row in projection.rows.values() if isinstance(row, Transaction)]
        projected_match = any(
            row.org_id == org_id and row.id != bank_tx.id
            and row.linked_transaction_id == occurrence.id
            and row.reconciliation_state not in REVERTED_RECONCILIATION_STATES
            for row in projected
        )
        referrers = referrers.where(Transaction.id.notin_([row.id for row in projected]))
    if projected_match or await db.scalar(referrers) is not None:
        raise ConflictError(
            "Another bank transaction is already matched to that recurring occurrence.",
            code="occurrence_already_bound",
        )

    if bank_tx.bind_prev_status is not None:
        raise ConflictError(
            "This bank transaction already settles another recurring occurrence.",
            code="bank_row_already_bound",
        )

    old_amount, old_date = occurrence.amount, occurrence.date
    was_settled = occurrence.status == TransactionStatus.SETTLED
    # The durable bind marker (PR2): the occurrence's pre-bind state on the
    # bank row, so an unbind restores it exactly, and the back-pointer on the
    # occurrence, which every occurrence-side guard reads off its locked row.
    bank_tx.bind_prev_amount = old_amount
    bank_tx.bind_prev_date = old_date
    bank_tx.bind_prev_settled_date = occurrence.settled_date
    bank_tx.bind_prev_status = occurrence.status
    occurrence.bound_bank_tx_id = bank_tx.id
    occurrence.amount = bank_tx.amount
    occurrence.date = new_date
    occurrence.settled_date = paid
    occurrence.status = TransactionStatus.SETTLED
    # Autoflush emits the occurrence UPDATE before the account lock is taken.
    acct = await get_account_for_update(db, occurrence.account_id, org_id)
    if projection is not None:
        acct = projection.project(acct)
    if was_settled:
        revert_balance(acct, old_amount, occurrence.type)
    apply_balance(acct, occurrence.amount, occurrence.type)

    # The only record of the pre-bind values. Ids, amounts and dates only.
    if projection is not None:
        return
    logger.info(
        "reconcile.match_settled_occurrence",
        extra={
            "org_id": org_id,
            "transaction_id": bank_tx.id,
            "occurrence_id": occurrence.id,
            "was_settled": was_settled,
            "old_amount": str(old_amount),
            "new_amount": str(occurrence.amount),
            "old_date": old_date.isoformat(),
            "new_date": new_date.isoformat(),
        },
    )


async def _apply_match(
    db: AsyncSession,
    *,
    org_id: int,
    tx: Transaction,
    transition: ReconciliationTransition,
    projection: ReconciliationPreview | None = None,
) -> Transaction:
    """Validate the match target and link it on ``tx``. Returns the target.

    TBD-308: the target is RETURNED rather than discarded because
    ``_reconcile_one`` needs the POST-mutation partner to evaluate
    ``contributes_to_cached_balance``. Re-querying it there would re-read a row
    this function already holds and could observe a different snapshot.

    The match target must:

    * belong to the same org,
    * be a real (existing) transaction,
    * be different from ``tx`` itself.

    The match is recorded by writing the target ID onto
    ``Transaction.linked_transaction_id``. We deliberately do NOT call
    ``_link_pair`` here -- transfer-pair invariants (opposite types,
    matched amounts, different accounts) are stricter than the user-
    facing "this imported row is the same thing as that existing one"
    intent. The narrower link is enough for the reconciliation inbox to
    show the relationship and for downstream reports to filter on it.

    LOAD-BEARING: this link is ONE-WAY (only ``tx`` points at the target;
    the target is not linked back), and that direction is a discriminator
    ``transaction_filters.balance_contribution_filter`` depends on to tell
    a reconcile match (drop from balance reconstruction) apart from a real
    transfer leg, which ``_link_pair`` links BIDIRECTIONALLY (keep). Do NOT
    "fix" this into a bidirectional link or route it through ``_link_pair``
    without updating that filter -- doing so silently breaks CC carried-
    balance reconstruction. See the ``Transaction.linked_transaction_id``
    model docstring and ``reference_cc_model_v1`` (Slice 3 gotcha).

    TBD-282: two reciprocity guards run BEFORE the write. Two one-way
    matches applied in opposite directions manufacture a MUTUAL link out
    of two reconcile matches, and every downstream predicate then reads
    the pair as a real transfer -- balance reconstruction included. Both
    guards are deliberately NARROW; see the comments at each.

    TBD-755: a match onto a BINDABLE recurring occurrence
    (``_is_bindable_occurrence``) by a SETTLED bank row also settles that
    occurrence at the bank amount and payment date, through
    ``_settle_occurrence_from_bank``. Every other SETTLED target (a non-recurring
    row, a transfer leg, an imported row carrying a ``recurring_id``) and every
    PENDING bank row onto a SETTLED occurrence takes the pre-TBD-755 path
    unchanged. TBD-861: a SETTLED bank row also settles a PENDING row the user
    entered (``_settle_hand_entry_from_bank``), then matches it as any settled
    row. Four refusals are new: any other PENDING target that is not a bindable
    occurrence (400 ``match_target_pending``, rulings §5: the bank row would be
    reverted while the target adds nothing), a PENDING bank row onto a PENDING
    occurrence (400 ``match_source_not_settled``), re-pointing a bank row away
    from a settled entered row (409 ``match_source_bound``), plus the
    helper's own account / type / frontier / already-bound refusals. The link
    is written BEFORE the helper runs (link-first, the gap-lock fix; see the
    helper). No template lock is taken: an existing occurrence's frontier is
    already spent, and after the target's row lock it would be the wrong order
    (``transaction_service.lock_templates``). A refusal after the link write
    rolls back with ``reconcile_request``'s savepoint.
    """
    match_id = transition.match_with_transaction_id
    if match_id is None:
        raise ValidationError(
            "MATCHED transition requires 'match_with_transaction_id'"
        )
    if match_id == tx.id:
        raise ValidationError(
            "MATCHED target must differ from the transaction itself"
        )
    # Locked (TBD-272) so a match serialises with
    # ``recurring_service.skip_occurrence``, which locks the same row before
    # flipping it to skipped. sqlite cannot prove this.
    target = await db.scalar(
        select(Transaction)
        .where(
            Transaction.id == match_id,
            Transaction.org_id == org_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target is None:
        raise NotFoundError("Match target transaction")
    # TBD-272: a skipped/rejected target is out of every aggregate and its
    # amount is not in the balance; matching onto it would make the bank row
    # vanish from reports too, for money that really moved.
    if projection is not None:
        target = projection.project(target)
    if target.reconciliation_state in REVERTED_RECONCILIATION_STATES:
        raise ValidationError(
            f"Transaction {target.id} is {target.reconciliation_state}; "
            "match against a live transaction instead."
        )

    # Guard 1 (target side). NARROW ON PURPOSE: ``== tx.id``, never
    # ``is not None``. Matching an imported row against a leg of a REAL
    # transfer is a supported flow -- it is what
    # ``transaction_service.find_duplicate_of_linked_leg`` exists to
    # surface. Only a target that already links back AT ``tx`` is refused.
    if target.linked_transaction_id == tx.id:
        # Both guards fire only on states the design argues are unreachable.
        # If one EVER fires in production this event is the only way to find
        # it. Ids and org only -- no PII.
        logger.warning(
            "reconcile.match_refused_would_forge_pair",
            extra={
                "org_id": org_id,
                "guard": "target_links_back",
                "transaction_id": tx.id,
                "target_id": target.id,
            },
        )
        raise ValidationError(
            f"Transaction {target.id} is already matched to transaction {tx.id}; "
            "matching in the opposite direction would make them look like a "
            "transfer pair. Accept or reject one of the two rows instead."
        )

    # Guard 2 (tx side). Deliberately narrower than ``_apply_edits``'
    # blanket refusal: it refuses only a MUTUAL link, so re-matching a row
    # that still carries a stale ONE-WAY link after MATCHED -> ACCEPTED ->
    # PENDING_REVIEW keeps working (nothing clears the link on reopen).
    if tx.linked_transaction_id is not None:
        current = await db.scalar(
            select(Transaction).where(
                Transaction.id == tx.linked_transaction_id,
                Transaction.org_id == org_id,
            )
        )
        if projection is not None and current is not None:
            current = projection.project(current)
        if is_reciprocal_pair(tx, current):
            logger.warning(
                "reconcile.match_refused_would_forge_pair",
                extra={
                    "org_id": org_id,
                    "guard": "tx_is_transfer_leg",
                    "transaction_id": tx.id,
                    "target_id": target.id,
                    "existing_partner_id": current.id,
                },
            )
            raise ValidationError(
                f"Transaction {tx.id} is a transfer leg; unlink the transfer "
                "before matching it to another transaction."
            )
        # TBD-755 PR2: a bank row carrying the bind marker settles its
        # occurrence; re-pointing it would leave that occurrence settled by
        # nothing. Keyed on the marker, so it survives pairing and stop.
        if tx.bind_prev_status is not None and tx.linked_transaction_id != target.id:
            raise ConflictError(
                "This bank row settles a recurring occurrence. Unbind it first.",
                code="match_source_bound",
            )
        # TBD-755 Insertion A: a SETTLED row the user entered (not imported,
        # not a transfer leg) may be carrying this bank row's money, so
        # re-pointing the bank row would count the payment twice. Keyed on the
        # row's SHAPE alone, never on values: ``stop_recurring`` and
        # ``delete_recurring`` NULL ``recurring_id`` (so no recurring term
        # survives them), and an EDITED transition or a transactions-page PUT
        # changes the amount or date (so no amount/date tell survives either).
        # A PENDING row carries nothing and a transfer leg's amount is its
        # own, so both keep the re-target. Cost: a dedupe onto a hand-entered
        # settled row can no longer be re-targeted; skip it instead.
        if (
            current is not None
            and current.id != target.id
            and current.status == TransactionStatus.SETTLED
            and not current.is_imported
            and current.import_batch_id is None
            and current.linked_transaction_id is None
            and current.recurring_origin_id is None
        ):
            raise ConflictError(
                "This bank row is matched to a transaction you entered. Skip it, "
                "or unmatch it once unmatching is available.",
                code="match_source_bound",
            )

    # TBD-755 PR2: a bound occurrence is no longer bindable, so without this a
    # second bank row would take the plain dedupe path and drop out of the
    # balance while the occurrence carries the first one's money.
    if target.bound_bank_tx_id is not None and target.bound_bank_tx_id != tx.id:
        raise ConflictError(
            "Another bank transaction is already matched to that recurring occurrence.",
            code="occurrence_already_bound",
        )
    bindable = _is_bindable_occurrence(target)
    source_settled = tx.status == TransactionStatus.SETTLED
    if source_settled and _is_pending_hand_entry(target):
        await _settle_hand_entry_from_bank(db, org_id=org_id, entry=target, bank_tx=tx, projection=projection)
    if target.status == TransactionStatus.PENDING and not (bindable and source_settled):
        if bindable:
            raise ValidationError(
                "Only a settled bank transaction can settle a pending recurring occurrence.",
                code="match_source_not_settled",
            )
        raise ValidationError(
            "That transaction is still pending. Settle it first, or match a "
            "settled transaction.",
            code="match_target_pending",
        )
    tx.linked_transaction_id = match_id
    if bindable and source_settled:
        await _settle_occurrence_from_bank(db, org_id=org_id, occurrence=target, bank_tx=tx, projection=projection)
    return target


async def bind_bank_row(
    db: AsyncSession,
    *,
    org_id: int,
    bank_tx: Transaction,
    recurring_id: int,
    due_date,
    occurrence_id: int | None,
    today=None,
) -> Transaction:
    """Settle the occurrence ``(recurring_id, due_date)`` from an already-written
    SETTLED bank row, creating the occurrence when ``occurrence_id`` is None
    (TBD-755 PR2). Returns the occurrence. Never commits.

    The core of the import confirm's ``bind_occurrence`` and of sync's
    auto-bind. The caller holds the occurrence's row lock taken BEFORE any
    account lock (the confirm pre-locks every bind target at chunk start), so
    the order is occurrence -> account, as in ``_apply_match`` and generation.
    When the occurrence is to be created, the caller holds its template too,
    locked before all of those (``transaction_service.lock_templates``): the
    lock ``materialise_next_no_commit`` takes here is then one it already has.

    Revalidates what the preview offered: within the window, still qualifying
    (amount or merchant), the occurrence still bindable, the series still an
    active non-transfer one. Then, as PR1's match does: link first,
    ``_settle_occurrence_from_bank`` (which writes the bind marker), and the
    membership diff that takes the bank row's own amount back out, so exactly
    one bank amount stays in ``accounts.balance``. Any refusal raises; the
    caller rolls back its savepoint.
    """
    from app.services.occurrence_match_service import WINDOW_DAYS, merchant_key
    from app.services.recurring_service import materialise_next_no_commit

    if bank_tx.status != TransactionStatus.SETTLED:
        raise ValidationError(
            "Only a settled bank transaction can settle a recurring occurrence.",
            code="match_source_not_settled",
        )
    if abs((due_date - bank_tx.date).days) > WINDOW_DAYS:
        raise ValidationError(
            f"That occurrence is more than {WINDOW_DAYS} days from the payment.",
            code="bind_out_of_window",
        )
    template = await db.scalar(
        select(RecurringTransaction).where(
            RecurringTransaction.id == recurring_id, RecurringTransaction.org_id == org_id,
        )
    )
    if template is None:
        raise NotFoundError("Recurring transaction")
    if template.type == "transfer":
        raise ValidationError(
            "A recurring transfer cannot be settled from a bank row.", code="bind_transfer_series",
        )

    if occurrence_id is None:
        expected = template.amount
    else:
        occ = await db.scalar(
            select(Transaction)
            .where(Transaction.id == occurrence_id, Transaction.org_id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            occ is None
            or occ.recurring_id != recurring_id
            or occ.date != due_date
            or not _is_bindable_occurrence(occ)
            or occ.reconciliation_state in REVERTED_RECONCILIATION_STATES
        ):
            raise ConflictError(
                "That recurring occurrence changed since the preview; preview again.",
                code="occurrence_changed",
            )
        expected = occ.amount
    if bank_tx.amount != expected and merchant_key(bank_tx.description) != merchant_key(template.description):
        raise ConflictError(
            "The bank row no longer matches that recurring occurrence; preview again.",
            code="bind_no_longer_matches",
        )
    if occurrence_id is None:
        occ = await materialise_next_no_commit(
            db, org_id, recurring_id, occurrence_date=due_date, skipped=False, today=today,
        )

    bank_tx.linked_transaction_id = occ.id  # link first (see the helper)
    await _settle_occurrence_from_bank(db, org_id=org_id, occurrence=occ, bank_tx=bank_tx)
    await _apply_balance_for_transition(
        db, org_id=org_id, tx=bank_tx,
        source_state=bank_tx.reconciliation_state, target_state=bank_tx.reconciliation_state,
        source_in_cached_balance=True, target_partner=occ,
    )
    return occ


async def unbind_occurrence(
    db: AsyncSession, *, org_id: int, bank_tx_id: int,
    projection: ReconciliationPreview | None = None,
) -> tuple[Transaction, Transaction]:
    """Undo a bind: the occurrence gets its pre-bind state back and the bank row
    counts on its own again (TBD-755 PR2). Returns ``(bank_tx, occurrence)``.

    Locks the bank row's batch first (``reconcile_request``'s order), then both
    rows by ascending id, then the account. Refuses a bank row
    without the marker (a pre-PR2 bind has no snapshot to restore), a stopped or
    deleted series, a reverted occurrence, and a restore date another row of the
    series already holds. An occurrence the bind created is restored to PENDING
    at its due date, never deleted: the frontier has already moved past it.
    Commits unless a projection is supplied, in which case only copies change.
    """
    from app.services.transaction_filters import contributes_to_cached_balance
    from app.services.transaction_service import (
        apply_balance,
        get_account_for_update,
        revert_balance,
    )

    preview = await db.scalar(
        select(Transaction).where(Transaction.id == bank_tx_id, Transaction.org_id == org_id)
    )
    if preview is None:
        raise NotFoundError("Transaction")
    if preview.bind_prev_status is None or preview.linked_transaction_id is None:
        raise ValidationError(
            "This transaction does not settle a recurring occurrence it can be unbound from.",
            code="not_bound",
        )
    # Batch first whenever the row has one (``reconcile_request``'s order); the
    # MATCHED decision below reads the LOCKED state, never this preview.
    batch = None
    if preview.import_batch_id is not None:
        batch = await get_batch_for_update(db, org_id=org_id, batch_id=preview.import_batch_id)
    locked = await db.execute(
        select(Transaction)
        .where(
            Transaction.id.in_(sorted({preview.id, preview.linked_transaction_id})),
            Transaction.org_id == org_id,
        )
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = {r.id: r for r in locked.scalars().all()}
    bank = rows.get(bank_tx_id)
    if bank is None:
        raise NotFoundError("Transaction")
    occ = rows.get(bank.linked_transaction_id) if bank.linked_transaction_id else None
    if bank.bind_prev_status is None or occ is None or occ.bound_bank_tx_id != bank.id:
        raise ConflictError("The bind changed; refresh and retry.", code="bind_changed")
    if occ.recurring_id is None:
        raise ConflictError(
            "The series was stopped or deleted, so this payment can no longer be unbound.",
            code="series_stopped",
        )
    if occ.reconciliation_state in REVERTED_RECONCILIATION_STATES:
        raise ConflictError(
            f"The recurring occurrence is {occ.reconciliation_state}.", code="occurrence_reverted",
        )
    prev_date = bank.bind_prev_date
    if prev_date != occ.date and await db.scalar(
        select(Transaction.id).where(
            Transaction.org_id == org_id,
            Transaction.recurring_id == occ.recurring_id,
            Transaction.date == prev_date,
            Transaction.id != occ.id,
        ).limit(1)
    ):
        raise ConflictError(
            "Another transaction of this series already sits on the date the "
            "occurrence would return to.",
            code="occurrence_date_taken",
        )

    if projection is not None:
        bank, occ = projection.project(bank), projection.project(occ)
        if batch is not None:
            batch = projection.project(batch)
    source_state = bank.reconciliation_state
    bank_was_in = contributes_to_cached_balance(bank, occ)
    acct = await get_account_for_update(db, occ.account_id, org_id)
    if projection is not None:
        acct = projection.project(acct)
    revert_balance(acct, occ.amount, occ.type)  # the bound occurrence is SETTLED
    occ.amount = bank.bind_prev_amount
    occ.date = prev_date
    occ.settled_date = bank.bind_prev_settled_date
    occ.status = bank.bind_prev_status
    occ.bound_bank_tx_id = None
    if occ.status == TransactionStatus.SETTLED:
        apply_balance(acct, occ.amount, occ.type)

    bank.linked_transaction_id = None
    bank.bind_prev_amount = bank.bind_prev_date = bank.bind_prev_settled_date = None
    bank.bind_prev_status = None
    if source_state == "matched" and batch is not None and batch.id == bank.import_batch_id:
        # A MATCHED row with no link would read as matched to nothing.
        bank.reconciliation_state = "accepted"
        batch.accepted_count += 1
    await _apply_balance_for_transition(
        db, org_id=org_id, tx=bank, source_state=source_state,
        target_state=bank.reconciliation_state, source_in_cached_balance=bank_was_in,
        target_partner=None, projection=projection,
    )
    if projection is not None:
        return bank, occ
    logger.info(
        "reconcile.occurrence_unbound",
        extra={"org_id": org_id, "transaction_id": bank.id, "occurrence_id": occ.id},
    )
    await db.commit()
    return bank, occ


# ── Balance bookkeeping (PR #247 round 3 P1) ────────────────────────────────


async def _apply_balance_for_transition(
    db: AsyncSession,
    *,
    org_id: int,
    tx: Transaction,
    source_state: str,
    target_state: str,
    source_in_cached_balance: bool,
    target_partner: Transaction | None,
    projection: ReconciliationPreview | None = None,
) -> None:
    """Revert or re-apply the row's balance contribution based on the
    CACHED-BALANCE-MEMBERSHIP diff between before-mutation and
    after-mutation snapshots of the transaction.

    ⚠ TBD-308: this used to diff ``is_reportable_transaction``, which is the
    wrong question. That predicate ANDs ``linked_transaction_id is None``, so
    it answers False for EVERY linked row -- meaning a genuine, reciprocal
    transfer leg transitioning to SKIPPED produced a ``False -> False`` no-op
    and reverted nothing, while ``balance_contribution_filter``'s state clause
    dropped that row from the reconstruction immediately. Permanent drift.
    "Does this count as income/expense" is not "is this amount inside
    ``accounts.balance``"; ``contributes_to_cached_balance`` is the predicate
    for the latter.

    ``source_in_cached_balance`` is captured by ``_reconcile_one`` BEFORE any
    state-flip or link-mutation runs. The target side is computed here AFTER
    those mutations have landed on the in-memory instance. The diff drives the
    action:

        True  -> True   no-op (still inside the cached balance)
        False -> False  no-op (still outside it)
        True  -> False  revert_balance (amount leaves accounts.balance)
        False -> True   apply_balance  (amount re-enters it)

    ⚠ ``target_partner`` is supplied by the caller and is NEVER resolved here.
    ``contributes_to_cached_balance`` FAILS OPEN on an unresolvable partner
    (``transaction_filters``), so passing ``None`` for a row whose
    ``linked_transaction_id`` is set would answer True, collapse a MATCHED
    transition's diff to ``True -> True``, and silently disable the match
    revert -- a worse and far more common regression than the bug above. The
    caller passes the partner ``_apply_match`` already loaded.

    Fail-open is nonetheless safe on the target side of every REVERTING
    transition, because ``contributes_to_cached_balance`` tests the
    reconciliation-state clause FIRST: for any target in
    ``('skipped','rejected')`` it returns False without reaching the
    partner branch at all.

    This shape stays correct across every state path, including the
    MATCHED -> ACCEPTED case round 3 got wrong: the link is one-way by
    construction (``_apply_match`` guard 1 refuses a target that links back),
    so both states answer False and the diff is False -> False.

    Only SETTLED rows ever touched the cached balance at import time,
    so PENDING rows skip this dance entirely (their balance is virtual
    until settlement, handled by the existing forecast / pending-delta
    code path).

    The account row is locked via ``get_account_for_update`` for the
    duration of the revert/apply pair so two concurrent state
    transitions on rows in the same account can't interleave and
    double-mutate the cached balance. The lock is released when the
    outer transaction commits.
    """
    if tx.status.value != "settled":
        return

    # Imports are deferred so module-load order stays safe (transaction_service
    # does NOT import reconciliation_service, but reconciliation_service is
    # referenced from import_service which transaction_service touches
    # transitively).
    from app.services.transaction_filters import contributes_to_cached_balance
    from app.services.transaction_service import (
        apply_balance,
        get_account_for_update,
        revert_balance,
    )

    # ``contributes_to_cached_balance`` reads ``reconciliation_state`` and
    # ``linked_transaction_id`` off the instance, plus the partner passed in.
    # By this point ``_apply_edits`` / ``_apply_match`` plus the caller's state
    # flip have already mutated the instance, so this is the POST-transition
    # membership. No status term is needed: the non-SETTLED early return above
    # already satisfies the predicate's documented caller contract.
    target_in_cached_balance = contributes_to_cached_balance(tx, target_partner)
    if source_in_cached_balance == target_in_cached_balance:
        # Same side of the diff; cached balance already correct.
        return

    acct = await get_account_for_update(db, tx.account_id, org_id)
    if projection is not None:
        acct = projection.project(acct)
    if source_in_cached_balance and not target_in_cached_balance:
        # Amount leaves the cached balance: pull it out.
        #
        # ⚠ TBD-310 -- this reverts the POST-mutation ``tx.amount``
        # DELIBERATELY, and NO TEST CAN PIN THAT. ``_validate_payload_shape``
        # permits ``edits`` only on an EDITED target, and an EDITED
        # transition can never flip cached-balance membership (its only
        # sources are PENDING_REVIEW / UNMATCHED, none of the three states is
        # reconciliation-excluded, and ``ReconciliationEdits`` is
        # ``extra="forbid"`` with four fields that cannot touch the link, the
        # state or the status). So this line and ``_apply_edits``' amount arm
        # are MUTUALLY EXCLUSIVE, and pre- and post-mutation ``tx.amount`` are
        # provably equal here on every reachable input.
        #
        # If a future edge ever carries ``edits`` AND flips membership, this
        # must be hardened to a pre-mutation snapshot AND ``_apply_edits``'
        # balance arm gated off, IN THE SAME CHANGE. Do not do one without
        # the other: hardening this alone leaves ``_apply_edits`` holding the
        # new amount while this reverts the old, drifting by the delta.
        #
        # The same proof covers the ``apply_balance`` arm below and the
        # ``amount=str(tx.amount)`` field in the emit at the end of this
        # function -- all three read the post-mutation value, none of them is
        # exempt for some separate reason.
        revert_balance(acct, tx.amount, tx.type)
        direction = "revert"
    else:
        # Amount enters (or re-enters) the cached balance.
        apply_balance(acct, tx.amount, tx.type)
        direction = "reapply"

    # Forensic audit: structured JSON so the user can be told later
    # "your skipped row on 2026-05-10 moved the cached balance by
    # -12.50". The router-level ``import.reconcile.applied`` event
    # summarises the request; this one is per-row.
    if projection is not None:
        return
    logger.info(
        "import.reconcile.balance_changed",
        extra={
            "org_id": org_id,
            "transaction_id": tx.id,
            "account_id": tx.account_id,
            "source_state": source_state,
            "target_state": target_state,
            "direction": direction,
            "amount": str(tx.amount),
            "tx_type": tx.type.value,
            "source_in_cached_balance": source_in_cached_balance,
            "target_in_cached_balance": target_in_cached_balance,
        },
    )


async def _reconcile_one(
    db: AsyncSession,
    *,
    org_id: int,
    batch: ImportBatch,
    transition: ReconciliationTransition,
    projection: ReconciliationPreview | None = None,
) -> Transaction:
    """Apply ONE transition. Validates payload shape, batch membership,
    and the (source, target) edge in the state machine. Returns the
    mutated transaction.

    Side-effects:

    * sets ``transaction.reconciliation_state``,
    * optionally applies edits / match metadata,
    * updates batch counters in memory (caller flushes at the end).
    """
    _validate_payload_shape(transition)

    target_state = transition.to_state.value
    tx = await db.scalar(
        select(Transaction).where(
            Transaction.id == transition.transaction_id,
            Transaction.org_id == org_id,
        )
    )
    if tx is None:
        raise NotFoundError("Transaction")
    # The batch lock serializes requests, but the read above can predate the
    # wait for it (MySQL REPEATABLE READ snapshot, or an instance already in the
    # session). Re-read the row, its partner and the match target as they are
    # now, locked together in id order like every other transaction lock, so a
    # bank row that was just matched cannot be matched a second time.
    if projection is not None:
        tx = projection.rows.get(tx, tx)
    ids_to_lock = {tx.id, tx.linked_transaction_id, transition.match_with_transaction_id} - {None}
    locked = await db.scalars(
        select(Transaction)
        .where(Transaction.id.in_(sorted(ids_to_lock)), Transaction.org_id == org_id)
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = {row.id: row for row in locked}
    if projection is not None:
        rows = {key: projection.project(row) for key, row in rows.items()}
    tx = rows.get(transition.transaction_id)
    if tx is None:
        raise NotFoundError("Transaction")

    if tx.import_batch_id != batch.id:
        raise ValidationError(f"transaction {tx.id} does not belong to batch {batch.id}")
    source_state = tx.reconciliation_state
    if source_state == target_state and target_state not in (
        ReconciliationState.EDITED.value,
        ReconciliationState.MATCHED.value,
    ):
        # No-op: idempotent self-transition. Skip counter updates so the
        # batch stays consistent. Only targets that carry no payload qualify
        # (``_validate_payload_shape`` allows ``edits`` solely for EDITED and
        # ``match_with_transaction_id`` solely for MATCHED). EDITED -> EDITED
        # and MATCHED -> MATCHED carry one, so returning here would drop it
        # and answer success; they fall through to ``_validate_transition``,
        # which refuses both (TBD-408).
        return tx

    _validate_transition(
        source_state=source_state, target_state=target_state
    )
    # TBD-755 PR2: a bound bank row carries its occurrence's settlement. SKIP,
    # REJECT or EDIT would drop or change that money behind the occurrence's
    # back; a MATCHED onto another row is refused by ``_apply_match``.
    if tx.bind_prev_status is not None and target_state not in (
        "accepted", "pending_review", "matched",
    ):
        raise ConflictError(
            "This bank row settles a recurring occurrence. Unbind it first.",
            code="bank_row_bound",
        )

    # Capture the source cached-balance-membership snapshot BEFORE any
    # mutation. ``contributes_to_cached_balance`` reads live attributes off the
    # instance, so this must run before ``_apply_edits`` / ``_apply_match`` /
    # the state flip touch anything. The diff against the post-mutation
    # membership drives balance bookkeeping below (PR #247 round 4 P1;
    # predicate corrected by TBD-308).
    #
    # ⚠ The partner is resolved HERE, org-scoped, and threaded into the helper
    # -- never resolved inside it, and never passed as ``None`` to mean
    # "unknown". The predicate FAILS OPEN on an unresolvable partner, so a
    # ``None`` on one side of the diff and a resolved row on the other silently
    # suppresses or duplicates a revert. It comes from the locked read above.
    from app.services.transaction_filters import contributes_to_cached_balance

    source_partner: Transaction | None = None
    if tx.linked_transaction_id is not None:
        if tx.linked_transaction_id not in ids_to_lock:
            raise ConflictError("That transaction just changed; refresh and retry.")
        source_partner = rows.get(tx.linked_transaction_id)
    source_in_cached_balance = contributes_to_cached_balance(tx, source_partner)

    # ── TBD-385: the inbox does not act on a transfer leg ──────────────────
    #
    # THE RULE: a reciprocal transfer leg may move only between states that do
    # NOT change its cached-balance membership. ``MATCHED`` and ``EDITED`` were
    # already refused (``_apply_match`` guard 2, ``_apply_edits``); this closes
    # the two that actually move money, leaving exactly {ACCEPTED,
    # PENDING_REVIEW} -- both membership-neutral. "The inbox never moves the
    # cached balance of a transfer leg" is therefore true BY CONSTRUCTION here
    # rather than by audit.
    #
    # WHY, and it is not symmetry: a transfer is ONE money movement recorded as
    # two rows. Skipping one leg reverts its amount out of ``accounts.balance``
    # while BOTH rows stay outside ``reportable_transaction_filter`` (which
    # requires ``linked_transaction_id IS NULL``). Net worth steps by the full
    # leg amount with NO reportable row anywhere to explain it -- and SKIPPED is
    # terminal, so the user cannot undo it from this screen.
    #
    # ⚠ The ticket's premise that ``unpair``-then-skip already reaches this
    # state is FALSE. ``unpair_transactions`` NULLs BOTH link columns, so the
    # survivor becomes reportable and the movement is visible. Same balances,
    # different books. That false equivalence was the entire case for
    # permitting this.
    #
    # ⚠⚠ THIS DOES NOT CLOSE THE STATE, ONLY THIS ROUTE. The same book-shape is
    # still reachable by SKIP-THEN-PAIR: skip an unlinked imported row (the
    # revert fires correctly), then pair it on the transactions page --
    # ``find_match_candidates`` and ``_link_pair`` carry no
    # ``reconciliation_state`` term, and F4 pins that ABSENCE deliberately,
    # because refusing to pair a reverted row would strand a mis-skipped row
    # with delete as its only exit (the TBD-295 closed loop). That route was
    # examined and left open on purpose; TBD-386 already taught
    # ``_transfer_collapse_clause`` to render the resulting pair correctly.
    #
    # The invariant this guard establishes is therefore exactly as narrow as it
    # is written: THE INBOX never moves the cached balance of a transfer leg.
    # Do not read it as "a half-reverted pair cannot exist".
    #
    # ⚠ ``is_reciprocal_pair``, never ``linked_transaction_id is not None``.
    # Mutuality is the discriminator: a STALE ONE-WAY link left by a reconcile
    # match that was later reopened must stay skippable, and it does, for free,
    # because this predicate fails CLOSED on a partner that does not link back.
    # A blanket non-nullness guard refuses that row too (fenced: F1 + F5
    # together, neither alone).
    #
    # ⚠ ``source_partner`` is the instance resolved ABOVE, org-scoped. Do NOT
    # re-resolve it here: that reopens the documented fail-open trap, and it
    # would let the guard and the balance bookkeeping disagree about what the
    # partner is. Costs zero additional queries.
    #
    # ⚠ The roster comes from ``REVERTED_RECONCILIATION_STATES``, not a fresh
    # ``("skipped", "rejected")`` literal -- that module says "one roster, two
    # names; do NOT fork it into a second literal", and a future reverting
    # state is then refused automatically.
    #
    # Placed BEFORE the payload dispatch and the state flip, so a refusal
    # leaves no partial write behind.
    if target_state in REVERTED_RECONCILIATION_STATES and is_reciprocal_pair(
        tx, source_partner
    ):
        logger.info(
            "reconcile.transition_refused_transfer_leg",
            extra={
                "org_id": org_id,
                "transaction_id": tx.id,
                "partner_id": source_partner.id if source_partner else None,
                "target_state": target_state,
            },
        )
        # Voice matches its sibling refusal in ``_apply_edits`` deliberately:
        # no raw id, remedy named. This string is customer-facing -- the inbox
        # surfaces it through ``extractErrorMessage`` into the global error.
        raise ValidationError(
            "Cannot skip or reject a transfer leg from the reconciliation "
            "inbox; unlink the transfer on the transactions page so both legs "
            "stay in sync."
        )

    # Optional payload application (edits / match) BEFORE the state flip
    # so a payload validation error doesn't leave the row in a half-
    # updated state. ``_apply_edits`` handles its own amount-delta
    # balance bookkeeping when the membership side does NOT flip
    # (e.g. PENDING_REVIEW -> EDITED, both inside the balance).
    # ``_apply_match`` writes ``linked_transaction_id``, which DOES flip
    # membership; the diff-based helper below absorbs that.
    matched_target: Transaction | None = None
    if target_state == ReconciliationState.EDITED.value:
        # ⚠ TBD-310: both values come from HERE, pre-mutation, and are never
        # re-derived inside ``_apply_edits``. ``source_partner`` is the RAW
        # link target; ``source_in_cached_balance`` was computed from it
        # above. Re-deriving either inside the callee is how the fail-open
        # trap documented on ``_apply_edits`` gets reopened.
        await _apply_edits(
            db,
            org_id=org_id,
            tx=tx,
            transition=transition,
            link_target=source_partner, projection=projection,
            source_in_cached_balance=source_in_cached_balance,
        )
    elif target_state == ReconciliationState.MATCHED.value:
        matched_target = await _apply_match(
            db, org_id=org_id, tx=tx, transition=transition, projection=projection,
        )

    tx.reconciliation_state = target_state

    # Balance bookkeeping (PR #247 round 4 P1; predicate corrected by TBD-308).
    # Diff source membership against target membership; the helper reads the
    # post-mutation state off the instance, so the state flip above must run
    # first.
    #
    # MATCHED is the ONLY transition that rewrites ``linked_transaction_id``,
    # so it is the only one whose target partner differs from its source
    # partner -- and there the partner is the row ``_apply_match`` already
    # loaded and returned, not a second query that could see a different
    # snapshot. Every other transition leaves the link untouched, so the
    # source partner IS the target partner.
    await _apply_balance_for_transition(
        db,
        org_id=org_id,
        tx=tx,
        source_state=source_state,
        target_state=target_state,
        source_in_cached_balance=source_in_cached_balance,
        projection=projection,
        target_partner=(
            matched_target
            if target_state == ReconciliationState.MATCHED.value
            else source_partner
        ),
    )

    # Counter bookkeeping.
    source_was_pending = source_state in PENDING_STATES
    target_is_pending = target_state in PENDING_STATES
    if source_was_pending and not target_is_pending:
        batch.pending_count = max(0, batch.pending_count - 1)
    elif (not source_was_pending) and target_is_pending:
        batch.pending_count += 1

    source_was_accepted = (
        source_state == ReconciliationState.ACCEPTED.value
    )
    target_is_accepted = (
        target_state == ReconciliationState.ACCEPTED.value
    )
    if source_was_accepted and not target_is_accepted:
        batch.accepted_count = max(0, batch.accepted_count - 1)
    elif (not source_was_accepted) and target_is_accepted:
        batch.accepted_count += 1

    return tx


# ── Auto-close helper ────────────────────────────────────────────────────────


async def close_batch_if_complete(
    db: AsyncSession,
    *,
    batch: ImportBatch,
    exclude_transaction_ids: set[int] | None = None,
    projection: ReconciliationPreview | None = None,
) -> bool:
    """Flip ``batch.status`` to ``CLOSED`` and stamp ``closed_at`` when
    no row is in a pending state. Returns True iff the batch transitioned
    on this call.

    Note: ``pending_count`` on the batch is the source of truth, kept in
    sync by ``_reconcile_one``. We could re-query the underlying rows
    here, but the denormalized counter is the whole point of the
    column. A defensive SQL count is run only if the counter is zero --
    a belt-and-braces guard against future code paths that mutate
    ``reconciliation_state`` without going through ``_reconcile_one``.

    ``exclude_transaction_ids`` exists for the delete paths (TBD-294).
    ``transaction_service._settle_batch_counters_and_demote_orphans`` runs BEFORE the caller's
    ``db.delete()`` -- it has to, since the point is to move the
    discriminator out of the column the FK is about to null -- so rows in the
    delete set are still physically present when this recount runs. Without
    the exclusion, a PENDING-state row inside that delete set makes the
    belt-and-braces branch conclude "counter drift", write the counter back
    up, and leave the batch OPEN with no surviving row able to ever move it.
    """
    if batch.status == ImportBatchStatus.CLOSED:
        return False
    if batch.pending_count > 0:
        return False

    # Belt-and-braces re-check against the underlying rows.
    recount = select(func.count(Transaction.id)).where(
        Transaction.import_batch_id == batch.id,
        Transaction.reconciliation_state.in_(list(PENDING_STATES)),
    )
    if exclude_transaction_ids:
        recount = recount.where(Transaction.id.notin_(exclude_transaction_ids))
    projected_pending = 0
    if projection is not None:
        # Only execution has flushed these changes before the recount.
        changed = [
            after for before, after in projection.rows.items()
            if isinstance(after, Transaction) and after.import_batch_id == batch.id
            and before.reconciliation_state != after.reconciliation_state
        ]
        recount = recount.where(Transaction.id.notin_([t.id for t in changed]))
        projected_pending = sum(t.reconciliation_state in PENDING_STATES for t in changed)
    pending = await db.scalar(recount) + projected_pending
    if pending and pending > 0:
        # Counter drift -- fix it but stay open.
        batch.pending_count = int(pending)
        if projection is not None:
            return False
        logger.warning(
            "import.batch_pending_count_drift",
            extra={
                "batch_id": batch.id,
                "counter_value": 0,
                "actual": int(pending),
            },
        )
        return False

    batch.status = ImportBatchStatus.CLOSED
    batch.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if projection is not None:
        return True
    logger.info(
        "import.batch_auto_closed",
        extra={
            "batch_id": batch.id,
            "row_count": batch.row_count,
        },
    )
    return True


# ── Top-level request handler ───────────────────────────────────────────────


async def preview_reconciliation(
    db: AsyncSession, *, org_id: int, batch_id: int, transitions: list[ReconciliationTransition],
) -> ReconciliationPreview:
    projection = ReconciliationPreview()
    batch = projection.project(await get_batch_for_update(db, org_id=org_id, batch_id=batch_id))
    for transition in transitions:
        await _reconcile_one(db, org_id=org_id, batch=batch, transition=transition, projection=projection)
    await close_batch_if_complete(db, batch=batch, projection=projection)
    return projection


async def reconcile_request(
    db: AsyncSession,
    *,
    org_id: int,
    batch_id: int,
    request: ReconcileBatchRequest,
) -> ReconcileBatchResponse:
    """Apply every transition in ``request`` atomically.

    Spec §3.4 invariant 5: "All transitions atomic per request (one
    savepoint, all-or-nothing)." We wrap the per-row loop in a single
    ``db.begin_nested()``. Any error -- domain or unexpected --
    bubbles, the savepoint rolls back, and the response is the
    appropriate 4xx.

    The endpoint shape is "apply many, return summary". Errors propagate
    as exceptions and are mapped by the global handlers (ConflictError
    -> 409, ValidationError -> 400, NotFoundError -> 404). The
    ``errors`` field on the response stays empty in the success path --
    its presence in the schema is for forward-compat with a future
    best-effort variant.
    """
    batch = await get_batch_for_update(
        db, org_id=org_id, batch_id=batch_id
    )

    transitioned: list[int] = []
    errors: list[ReconciliationError] = []

    async with db.begin_nested():
        for transition in request.transitions:
            try:
                tx = await _reconcile_one(
                    db,
                    org_id=org_id,
                    batch=batch,
                    transition=transition,
                )
                transitioned.append(tx.id)
            except (
                ConflictError,
                NotFoundError,
                ValidationError,
            ):
                # Re-raise to roll back the savepoint -- the request is
                # all-or-nothing per §3.4.5.
                raise

        await close_batch_if_complete(db, batch=batch)

    await db.commit()

    return ReconcileBatchResponse(
        import_id=batch.id,
        transitioned=transitioned,
        errors=errors,
        remaining_pending=batch.pending_count,
        batch_status=(
            "closed"
            if batch.status == ImportBatchStatus.CLOSED
            else "open"
        ),
    )
