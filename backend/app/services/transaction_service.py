"""Transaction business logic — balance mutations, validation, and guards.

All balance-affecting operations go through this module so they can be reused
from HTTP routers, recurring transaction jobs, or any future entry point.

Key rule: only SETTLED transactions affect account balance.
Pending transactions are recorded but do not change the balance.

Raises domain exceptions (NotFoundError, ValidationError, ConflictError)
instead of HTTPException — callers map these to the appropriate response.
"""

import datetime
import enum
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

import logging
from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.models.account import Account, AccountType
from app.models.category import Category, CategoryType
from app.models.recurring import Frequency, RecurringTransaction
from app.models.tag import Tag, TransactionTag
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.schemas.tag import TagResponse
from app.schemas.transaction import (
    PromoteToRecurringRequest,
    TransactionCreate,
    TransactionResponse,
    TransactionUpdate,
    TransferCreate,
)
from app.services.category_rules_service import learn_from_choice
from app.services.date_utils import advance_date, occurrences_in_window
from app.services.currency_service import normalise_currency
from app.services.exceptions import ConflictError, NotFoundError, ValidationError
from app.services.list_query import resolve_order_by
from app.services.recurring_filters import has_remaining_occurrences
from app.services.transaction_filters import (
    REVERTED_RECONCILIATION_STATES,
    account_currency_matches,
    balance_contribution_filter,
    contributes_to_cached_balance,
    effective_period_date_expr,
    is_reciprocal_pair,
    is_reportable_transaction,
    reportable_transaction_filter,
    spent_status_filter,
)
from app import tracing

logger = logging.getLogger(__name__)


# ── Response helpers ──────────────────────────────────────────────────────────

def _load_opts():
    return [
        selectinload(Transaction.account),
        selectinload(Transaction.category),
        selectinload(Transaction.tags),
        # TBD-273: one batched query for ``differs_from_series``.
        selectinload(Transaction.recurring),
    ]


def _tag_responses(tx: Transaction) -> list[TagResponse]:
    """Build the embedded tag list for the response.

    Reads ``tx.tags`` which must be eager-loaded via
    :func:`_load_opts` (otherwise SQLAlchemy raises MissingGreenlet
    on attribute access from the async context). ``usage_count`` is
    deliberately set to 0 in the embedded shape: per-transaction
    response doesn't carry the global org usage count for each tag,
    only the tag identity. Frontend reads the dedicated
    ``GET /api/v1/tags`` endpoint when it needs counts.
    """
    tags = getattr(tx, "tags", None) or []
    return [
        TagResponse(
            id=t.id,
            name=t.name,
            name_normalized=t.name_normalized,
            usage_count=0,
        )
        for t in tags
    ]


def to_response(tx: Transaction) -> TransactionResponse:
    # TBD-268: surface the partner leg's account name so a COLLAPSED transfer
    # row can still render "source -> destination" with the partner absent
    # from the page. Shared by every transaction endpoint, so it must never
    # trigger a lazy load (MissingGreenlet from the async context): probe the
    # loaded relationship via __dict__ exactly as _link_pair does. Only
    # list_transactions(collapse_transfers=True) eager-loads it; everywhere
    # else the probe misses and this stays None.
    #
    # Mutuality is required: reconciliation_service._apply_match writes
    # linked_transaction_id ONE-WAY, and such a row is not a transfer. The
    # test lives in is_reciprocal_pair, the one discriminator every link
    # call site shares (TBD-280). Keep the __dict__ probe around it: the
    # predicate is pure and reads plain attributes, but resolving the
    # relationship itself would lazy-load and raise MissingGreenlet.
    partner = tx.__dict__.get("linked_transaction")
    linked_account_name = None
    if is_reciprocal_pair(tx, partner):
        acct = partner.__dict__.get("account")
        linked_account_name = acct.name if acct is not None else None

    return TransactionResponse(
        id=tx.id,
        account_id=tx.account_id,
        account_name=tx.account.name if tx.account else "",
        category_id=tx.category_id,
        category_name=tx.category.name if tx.category else "",
        description=tx.description,
        amount=tx.amount,
        type=tx.type.value,
        status=tx.status.value,
        linked_transaction_id=tx.linked_transaction_id,
        linked_account_name=linked_account_name,
        recurring_id=tx.recurring_id,
        date=tx.date,
        settled_date=tx.settled_date,
        is_imported=tx.is_imported,
        is_manual_adjustment=tx.is_manual_adjustment,
        # TBD-309: derived HERE, in the one funnel every transaction endpoint
        # goes through, from the shared roster -- never re-literalled. See the
        # field's own note in schemas/transaction.py for why the roster's
        # RESULT ships instead of the ``reconciliation_state`` enum.
        is_reverted=tx.reconciliation_state in REVERTED_RECONCILIATION_STATES,
        differs_from_series=_differs_from_series(tx),
        tags=_tag_responses(tx),
    )


def _differs_from_series(tx: Transaction) -> bool:
    """TBD-273: a PENDING, non-reverted occurrence whose amount is not its
    template's. Derived, never stored.

    The ``__dict__`` probe reads the template only when ``_load_opts`` loaded
    it; resolving the relationship here would lazy-load and raise
    MissingGreenlet. Unloaded reads as False.
    """
    template = tx.__dict__.get("recurring")
    return (
        template is not None
        and tx.recurring_id is not None
        and tx.status == TransactionStatus.PENDING
        and tx.reconciliation_state not in REVERTED_RECONCILIATION_STATES
        and tx.amount != template.amount
    )


# ── Validation ────────────────────────────────────────────────────────────────

async def validate_account(db: AsyncSession, account_id: int, org_id: int) -> None:
    """Check that account exists and belongs to the org (no row lock)."""
    acct = await db.scalar(
        select(Account.id).where(Account.id == account_id, Account.org_id == org_id)
    )
    if acct is None:
        raise ValidationError("Invalid account")


async def validate_category(db: AsyncSession, category_id: int, org_id: int) -> None:
    cat = await db.scalar(
        select(Category.id).where(Category.id == category_id, Category.org_id == org_id)
    )
    if cat is None:
        raise ValidationError("Invalid category")


async def validate_category_for_type(
    db: AsyncSession, category_id: int, org_id: int, tx_type: TransactionType,
) -> None:
    """Validate org ownership AND that the category's type is compatible
    with ``tx_type``.

    Compatibility:
      - INCOME tx  → category.type ∈ {INCOME, BOTH}
      - EXPENSE tx → category.type ∈ {EXPENSE, BOTH}
      - For subcategories, the parent master must also be compatible (a
        subcategory whose master is income-only can't tag an expense, and
        vice versa, even if the sub itself happens to be CategoryType.BOTH).
      - TRANSFER is never user-supplied on the create/update path. Transfer
        legs are typed EXPENSE/INCOME at the leg level (see Transaction
        model invariant 8). The system Transfer category is CategoryType.BOTH
        so transfer pairs pass the check naturally — no carve-out needed.

    Raises ValidationError when the category is missing, cross-org, or
    type-incompatible. Mapped by app.main.validation_handler to HTTP 400.
    """
    result = await db.execute(
        select(Category).where(
            Category.id == category_id, Category.org_id == org_id
        )
    )
    cat = result.scalar_one_or_none()
    if cat is None:
        raise ValidationError("Invalid category")

    if not _category_type_matches(cat.type, tx_type):
        raise ValidationError(
            f"Category type ({cat.type.value}) does not match "
            f"transaction type ({tx_type.value})"
        )

    if cat.parent_id is not None:
        parent_type = await db.scalar(
            select(Category.type).where(
                Category.id == cat.parent_id, Category.org_id == org_id
            )
        )
        if parent_type is not None and not _category_type_matches(
            parent_type, tx_type
        ):
            raise ValidationError(
                f"Subcategory's master type ({parent_type.value}) does "
                f"not match transaction type ({tx_type.value})"
            )


def _category_type_matches(
    cat_type: CategoryType, tx_type: TransactionType,
) -> bool:
    """Pure compatibility check between a CategoryType and a TransactionType.

    BOTH always matches. TRANSFER is rejected, transactions on the create/
    update path are never user-typed as TRANSFER (transfer legs are typed
    EXPENSE/INCOME at the leg level).
    """
    if cat_type == CategoryType.BOTH:
        return True
    if tx_type == TransactionType.INCOME:
        return cat_type == CategoryType.INCOME
    if tx_type == TransactionType.EXPENSE:
        return cat_type == CategoryType.EXPENSE
    return False


async def validate_transfer_category(
    db: AsyncSession, category_id: int, org_id: int,
) -> None:
    """Validate a user-supplied transfer category.

    A transfer pair shares one category across both legs (expense and income).
    Anything other than CategoryType.BOTH is structurally wrong: the opposite
    leg would end up with a one-sided category that fails the same
    (type, category) compatibility rule enforced on regular writes.

    Raises ValidationError when the category is missing, cross-org, or
    not CategoryType.BOTH. Mapped by app.main.validation_handler to HTTP 400.
    """
    cat = await db.scalar(
        select(Category).where(
            Category.id == category_id, Category.org_id == org_id
        )
    )
    if cat is None:
        raise ValidationError("Invalid category")
    if cat.type != CategoryType.BOTH:
        raise ValidationError(
            "Transfer category must accept both income and expense "
            f"(got type={cat.type.value})"
        )


async def get_account_for_update(db: AsyncSession, account_id: int, org_id: int) -> Account:
    # populate_existing=True: every FOR UPDATE in this codebase MUST repopulate
    # the ORM identity-map entry so callers see the locked row state, not
    # stale attributes left over from a prior unlocked read (e.g. a
    # selectinload of Transaction.account before this call).
    result = await db.execute(
        select(Account)
        .where(Account.id == account_id, Account.org_id == org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    acct = result.scalar_one_or_none()
    if acct is None:
        raise ValidationError("Invalid account")
    return acct


async def lock_templates(
    db: AsyncSession, org_id: int, ids: Iterable[int | None],
) -> list[RecurringTransaction]:
    """Lock these series' templates ``FOR UPDATE``, in id order (TBD-926).

    THE order of every write that touches a series: plans, then templates,
    then transaction rows, then accounts. Each path takes all the templates it
    will need before its first transaction row, and before an import batch.
    Taken the other way round, two requests on one series deadlock on MySQL.

    By primary key, so it locks these rows and not the gap after the org's last
    one: a path that holds a row and inserts a new template
    (``promote_to_recurring``) never waits for these locks. Hinted, or MySQL
    scans a small table whole and locks every org's templates.
    """
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return []
    return list((await db.scalars(
        select(RecurringTransaction)
        .where(RecurringTransaction.id.in_(wanted), RecurringTransaction.org_id == org_id)
        .with_hint(RecurringTransaction, BY_ID, "mysql")
        .order_by(RecurringTransaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).all())


# The index hint for every statement that locks a series' rows by ``recurring_id``
# (TBD-926). Such a statement locks each row it passes, not only the matches, and
# once a series has a dozen settled rows MySQL prefers ``status`` or the org's
# dates: then it locks rows of series whose template it does not hold.
# It also holds the index gaps around those rows, which a request that has the
# account may be waiting to insert into (a promote, a generated occurrence). So
# a path that waits for an account afterwards locks the rows by id instead, as
# ``due_auto_settle_units`` does. Known exception: a "this and future" date
# move that also settles the occurrence.
SERIES_INDEX = "FORCE INDEX (ix_transactions_recurring)"
BY_ID = "FORCE INDEX (PRIMARY)"


async def assert_no_dependents(
    db: AsyncSession,
    model: type,
    filters: list,
    noun: str,
    resource: str,
) -> None:
    """Raise ConflictError if any rows match the given filters."""
    count = await db.scalar(
        select(func.count()).select_from(model).where(*filters)
    )
    if count and count > 0:
        raise ConflictError(f"Cannot delete: {count} {noun}(s) use this {resource}")


# ── Balance logic ─────────────────────────────────────────────────────────────

def apply_balance(account: Account, amount: Decimal, tx_type: TransactionType) -> None:
    if tx_type == TransactionType.TRANSFER:
        raise ValidationError("Cannot apply balance for TRANSFER type directly")
    if tx_type == TransactionType.INCOME:
        account.balance += amount
    else:
        account.balance -= amount


def revert_balance(account: Account, amount: Decimal, tx_type: TransactionType) -> None:
    if tx_type == TransactionType.TRANSFER:
        raise ValidationError("Cannot revert balance for TRANSFER type directly")
    if tx_type == TransactionType.INCOME:
        account.balance -= amount
    else:
        account.balance += amount


# ── CRUD operations ───────────────────────────────────────────────────────────

async def _create_transaction_no_commit(
    db: AsyncSession,
    org_id: int,
    body: TransactionCreate,
    *,
    is_imported: bool = False,
    is_manual_adjustment: bool = False,
    fitid: str | None = None,
) -> Transaction:
    """Internal create primitive that flushes but does NOT commit.

    Used by:
      - public create_transaction (wraps with commit + best-effort learning)
      - import_service.execute_import pair_with_existing branch (calls
        directly, then _link_pair, all inside the outer execute_import
        transaction so the pair is atomic).
      - adjust_account_balance (Track E) passes ``is_manual_adjustment=True``
        so the generated row is excluded from reporting aggregates and
        protected against standard CRUD edits.

    Caller owns transaction scope. This function does NOT open db.begin_nested
    or commit; balance application happens unconditionally for SETTLED rows
    and rolls back with the caller's outer transaction if anything raises.
    """
    await validate_account(db, body.account_id, org_id)
    tx_type = TransactionType(body.type)
    tx_status = TransactionStatus(body.status)
    # Type-aware category check covers the existing org/exists guard plus
    # the (type, category.type) compatibility guard added for PR #137.
    await validate_category_for_type(db, body.category_id, org_id, tx_type)

    if tx_status == TransactionStatus.SETTLED:
        acct = await get_account_for_update(db, body.account_id, org_id)
        apply_balance(acct, body.amount, tx_type)

    # settled_date resolution:
    # - SETTLED: prefer caller-supplied settled_date, else fall back to date
    #   (matches the SETTLED-implies-settled_date model invariant).
    # - PENDING: keep the supplied estimate, including None.
    if tx_status == TransactionStatus.SETTLED:
        resolved_settled_date = body.settled_date or body.date
    else:
        resolved_settled_date = body.settled_date
    tx = Transaction(
        org_id=org_id,
        account_id=body.account_id,
        category_id=body.category_id,
        description=body.description,
        amount=body.amount,
        type=tx_type,
        status=tx_status,
        date=body.date,
        settled_date=resolved_settled_date,
        is_imported=is_imported,
        is_manual_adjustment=is_manual_adjustment,
        fitid=fitid,
    )
    db.add(tx)
    await db.flush()
    return tx


async def create_transaction(
    db: AsyncSession, org_id: int, body: TransactionCreate, *, is_imported: bool = False
) -> Transaction:
    """Public create endpoint. Owns transaction scope: wraps the no-commit
    primitive in begin_nested, commits, then runs best-effort smart-rules
    learning post-commit.
    """
    async with db.begin_nested():
        tx = await _create_transaction_no_commit(db, org_id, body, is_imported=is_imported)
    await db.commit()

    # Learn from the explicit category pick on MANUAL creates only.
    # Imports own their own learning in execute_import, with accept-vs-override
    # awareness. Adding a learn here would double-write and clobber user_pick
    # semantics.
    #
    # Learning is best-effort: a failure here must NOT surface as a 500
    # to the caller — the user's transaction is already committed above.
    if not is_imported:
        try:
            await learn_from_choice(
                db,
                org_id=org_id,
                description=body.description,
                category_id=body.category_id,
                source="user_edit",
            )
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "smart_rules.learn_failed",
                extra={
                    "org_id": org_id,
                    "op": "create_transaction",
                    "error": tracing.error_summary(exc),
                    "error_type": type(exc).__name__,
                },
            )

    result = await db.execute(
        select(Transaction).options(*_load_opts()).where(Transaction.id == tx.id)
    )
    return result.scalar_one()


async def _series_sync_targets(
    db: AsyncSession,
    org_id: int,
    recurring_id: int,
    tx_type: TransactionType | None,
    *,
    exclude_id: int | None = None,
    after: datetime.date | None = None,
) -> list[Transaction]:
    """The PENDING siblings an amount or date sync may rewrite (TBD-756), locked.

    Skipped: rows of another type (their amount means something else), transfer
    legs (a bulk write cannot mirror the partner), skipped/rejected rows, and
    rows a bank row was reconcile-matched against (an inbound referrer: their
    amount and date are now the bank's business). ``after`` keeps only rows
    dated after it ("this and future"); ``exclude_id`` is the edited row.
    ``tx_type=None`` keeps rows of every type: the template's name/account
    sync (TBD-760) is type-independent and filters category by type itself.

    Selected first and written by id, not by one UPDATE with the referrer
    EXISTS inline: MySQL refuses a subquery on the UPDATE's own table (1093).

    Lock order: every caller holds the template when it gets here, so this is
    template -> pending rows, as everywhere else (``lock_templates``).
    """
    referrer = aliased(Transaction)
    q = select(Transaction).where(
        Transaction.recurring_id == recurring_id,
        Transaction.org_id == org_id,
        Transaction.status == TransactionStatus.PENDING,
        Transaction.linked_transaction_id.is_(None),
        Transaction.reconciliation_state.not_in(REVERTED_RECONCILIATION_STATES),
        ~exists().where(
            referrer.org_id == org_id, referrer.linked_transaction_id == Transaction.id
        ),
    ).with_hint(Transaction, SERIES_INDEX, "mysql")
    if tx_type is not None:
        q = q.where(Transaction.type == tx_type)
    if exclude_id is not None:
        q = q.where(Transaction.id != exclude_id)
    if after is not None:
        q = q.where(Transaction.date > after)
    rows = await db.execute(q.order_by(Transaction.date, Transaction.id).with_for_update())
    return list(rows.scalars().all())


@dataclass(frozen=True)
class SeriesDateMove:
    """A validated "this and future" date move (TBD-756). ``moves`` maps a
    sibling id to its new (date, settled_date); ``next_due_date`` is the new
    frontier and ``last_spent_date`` the grid date just before it (TBD-509)."""

    moves: dict[int, tuple[datetime.date, datetime.date | None]]
    next_due_date: datetime.date
    last_spent_date: datetime.date


async def _plan_series_date_move(
    db: AsyncSession,
    org_id: int,
    template: RecurringTransaction,
    *,
    row_id: int,
    old_date: datetime.date,
    new_date: datetime.date,
    tx_type: TransactionType,
) -> SeriesDateMove:
    """Re-walk the series grid from the edited row's new date. Writes nothing.

    A sibling k steps after ``old_date`` on the template's grid lands k steps
    after ``new_date``; the frontier likewise. Never a day count: Jan 3 -> Jan
    31 is +28 days, which would turn Feb 3 into Mar 3 and empty February. The
    grid is ``advance_date`` iterated, exactly as generation walks it, so the
    new frontier is where generation itself would have arrived.

    Refuses (nothing written yet, so nothing to undo):
    - a move of one period or more, which re-orders occurrences;
    - a new date before the current billing cycle (user writes never land in a
      closed period, as in ``materialise_next``);
    - a frontier that is not on this row's grid (the schedule was moved apart
      from the row, so there is no honest mapping);
    - a moved row landing on the date of a series row that stays put: occurrence
      identity is ``(recurring_id, date)`` with no unique constraint behind it;
    - a new frontier on or before any row of the series. Generation's and the
      forecasts' materialised probes key on ``(recurring_id, date)``, so a row
      at or after the frontier would be counted twice.
    Siblings off the old grid are left where they are, as the amount sync
    leaves a deliberately changed amount.
    """
    # Local import: recurring_service imports this module at load.
    from app.services.recurring_service import frontier_lower_bound

    freq = template.frequency
    if not (new_date < advance_date(old_date, freq) and old_date < advance_date(new_date, freq)):
        raise ValidationError(
            f"To apply a new date to future occurrences, move it by less than one "
            f"{freq.value} period, or change only this occurrence."
        )
    p_start = await frontier_lower_bound(db, org_id)
    if new_date < p_start:
        raise ValidationError(
            f"A date applied to future occurrences cannot be earlier than "
            f"{p_start.isoformat()}, the start of the current billing cycle."
        )

    old_grid: list[datetime.date] = []
    d = advance_date(old_date, freq)
    while d < template.next_due_date:
        old_grid.append(d)
        d = advance_date(d, freq)
    if d != template.next_due_date:
        raise ValidationError(
            f"This occurrence is not on its series' schedule (the next one is due "
            f"{template.next_due_date.isoformat()}), so the new date cannot be applied "
            f"to future occurrences. Change only this occurrence."
        )
    new_grid: list[datetime.date] = []
    d = new_date
    for _ in old_grid:
        d = advance_date(d, freq)
        new_grid.append(d)
    new_frontier = advance_date(d, freq)

    slot = {old: new for old, new in zip(old_grid, new_grid)}
    targets = await _series_sync_targets(
        db, org_id, template.id, tx_type, exclude_id=row_id, after=old_date,
    )
    # A pending row's settled_date is its EXPECTED settlement: it keeps its
    # offset from the row's own date, so the period it buckets into moves too.
    moves = {
        t.id: (
            slot[t.date],
            t.settled_date + (slot[t.date] - t.date) if t.settled_date is not None else None,
        )
        for t in targets
        if t.date in slot
    }

    staying_q = select(Transaction.date).where(
        Transaction.org_id == org_id,
        Transaction.recurring_id == template.id,
        Transaction.id != row_id,
    )
    if moves:
        staying_q = staying_q.where(Transaction.id.not_in(list(moves)))
    staying_dates = set((await db.execute(staying_q)).scalars().all())
    landing = [new_date, *(new for new, _ in moves.values())]
    for when in sorted(landing):
        if when in staying_dates:
            raise ConflictError(
                f"The series already has a transaction on {when.isoformat()}, so the "
                f"new date cannot be applied to future occurrences. Change only this "
                f"occurrence, or move that transaction first."
            )
    latest = max([*staying_dates, *landing])
    if latest >= new_frontier:
        raise ConflictError(
            f"The series has a transaction on {latest.isoformat()}, on or after where "
            f"its next occurrence would move ({new_frontier.isoformat()}). Change only "
            f"this occurrence."
        )
    return SeriesDateMove(moves=moves, next_due_date=new_frontier, last_spent_date=d)


async def _propagate_fields_to_series(
    db: AsyncSession,
    org_id: int,
    recurring_id: int,
    *,
    description: str | None,
    category_id: int | None,
    tx_type: TransactionType,
    account_id: int | None = None,
    description_was: str | None = None,
    category_was: int | None = None,
    account_was: int | None = None,
    amount: Decimal | None = None,
    amount_was: Decimal | None = None,
    amount_after: datetime.date | None = None,
    exclude_id: int | None = None,
    date_move: SeriesDateMove | None = None,
) -> None:
    """Sync name/category/account from an edited recurring-linked transaction to its
    template and PENDING sibling instances, or from an edited template
    (``update_recurring``) to its PENDING instances. Pass only the fields that
    actually changed; None means leave that field untouched.

    `description` is type-independent: it propagates to the template and ALL
    PENDING siblings. `category_id` is type-dependent: a (type, category) pair
    validated for one type may be invalid for another, so it propagates ONLY to
    rows whose type matches the edited row's `tx_type` (the type its new
    category was validated against). This prevents corrupting a template or a
    sibling whose type has diverged via a per-occurrence edit.

    `account_id` (TBD-315) is type-independent like `description`: template and
    ALL PENDING siblings, with deliberately NO "still on the old account" guard
    on the occurrence call (it would strand a pending row a template move from
    the recurring page left behind before TBD-760; the template call itself
    guards, see `account_was` below). The caller passes the already-VALIDATED
    ``tx.account_id``. No balance logic: PENDING amounts are never inside
    ``accounts.balance``, and SETTLED rows are excluded by the status filter. The target account may
    differ in currency from the old one: ``validate_account`` checks the org
    only, and legacy multi-currency orgs exist (no guard here, by ruling).

    Transfer legs are SKIPPED by the category and account sibling UPDATEs
    (``linked_transaction_id IS NULL``). Moving a pending leg's account can
    land it on its partner's account, which ``_link_pair`` forbids and which
    makes every later edit of either leg raise; a non-BOTH category on a leg
    breaks the transfer-category rule. A pending recurring row never carries a
    one-way reconcile link (those live on the imported row), so the clause
    skips only transfer legs. Description still reaches legs: harmless.

    `amount` and `date_move` (TBD-756) reach the template and only the siblings
    ``_series_sync_targets`` picks. `amount` reaches a sibling only while it
    still holds `amount_was` (the template's amount, read under the template
    lock), so a deliberately changed row keeps its value; `amount_after` and
    `exclude_id` narrow it to "this and future" for an occurrence edit. The
    template call (``update_recurring``) passes neither and reaches every
    pending occurrence. `date_move` comes from ``_plan_series_date_move``,
    which has already refused every unsafe shape; a moved row's expected
    settlement date keeps its offset from the row's own date.

    `description_was` / `category_was` / `account_was` (TBD-760) are the
    template call's: the pre-edit template value, read under the template
    lock. Passed with its field, it replaces that field's "ALL PENDING
    siblings" UPDATE with the amount rule: only ``_series_sync_targets`` rows
    (of any type; category still only on `tx_type` rows) still holding the
    old value follow, so a row whose value differs keeps it. The occurrence
    call passes none of them and keeps the unguarded behaviour above, which
    is also what still pulls a row an older template edit left behind.

    SETTLED instances are never modified (historical fact). Concurrency: two
    edits to different siblings race last-writer-wins on the template, which is
    acceptable (no invariant at stake). Callers holding sibling ORM objects must
    expire/re-select afterward; `update_transaction` re-selects the edited row
    post-commit. Caller commits."""
    if description is not None:
        await db.execute(
            update(RecurringTransaction)
            .where(
                RecurringTransaction.id == recurring_id,
                RecurringTransaction.org_id == org_id,
            )
            .values(description=description)
        )
    if description is not None and description_was is None:
        await db.execute(
            update(Transaction)
            .where(
                Transaction.recurring_id == recurring_id,
                Transaction.org_id == org_id,
                Transaction.status == TransactionStatus.PENDING,
            )
            .with_hint(SERIES_INDEX, dialect_name="mysql")
            .values(description=description)
        )
    if category_id is not None:
        # RecurringTransaction.type is stored as the lowercase string value
        # ("income"/"expense"); Transaction.type is the TransactionType enum.
        await db.execute(
            update(RecurringTransaction)
            .where(
                RecurringTransaction.id == recurring_id,
                RecurringTransaction.org_id == org_id,
                RecurringTransaction.type == tx_type.value,
            )
            .values(category_id=category_id)
        )
    if category_id is not None and category_was is None:
        await db.execute(
            update(Transaction)
            .where(
                Transaction.recurring_id == recurring_id,
                Transaction.org_id == org_id,
                Transaction.status == TransactionStatus.PENDING,
                Transaction.type == tx_type,
                Transaction.linked_transaction_id.is_(None),
            )
            .with_hint(SERIES_INDEX, dialect_name="mysql")
            .values(category_id=category_id)
        )
    if account_id is not None:
        # Both callers already hold the template (``lock_templates``), so this
        # edit waited for a running generation, which holds it while it
        # inserts rows copied from ``template.account_id``: the pending UPDATE
        # below sees (and moves) the rows generation just inserted.
        # TBD-600: never onto a transfer template. Its two accounts are edited
        # on the template only; a leg moved by hand (either side) must not
        # rewrite the source, which could even make it equal the destination.
        await db.execute(
            update(RecurringTransaction)
            .where(
                RecurringTransaction.id == recurring_id,
                RecurringTransaction.org_id == org_id,
                RecurringTransaction.type != "transfer",
            )
            .values(account_id=account_id)
        )
    if account_id is not None and account_was is None:
        await db.execute(
            update(Transaction)
            .where(
                Transaction.recurring_id == recurring_id,
                Transaction.org_id == org_id,
                Transaction.status == TransactionStatus.PENDING,
                Transaction.linked_transaction_id.is_(None),
            )
            .with_hint(SERIES_INDEX, dialect_name="mysql")
            .values(account_id=account_id)
        )
    if amount is not None or date_move is not None:
        template_values: dict = {}
        if amount is not None:
            template_values["amount"] = amount
        if date_move is not None:
            template_values["next_due_date"] = date_move.next_due_date
            template_values["last_spent_date"] = date_move.last_spent_date
        await db.execute(
            update(RecurringTransaction)
            .where(
                RecurringTransaction.id == recurring_id,
                RecurringTransaction.org_id == org_id,
            )
            .values(**template_values)
        )
    if amount is not None:
        targets = await _series_sync_targets(
            db, org_id, recurring_id, tx_type, exclude_id=exclude_id, after=amount_after,
        )
        ids = [t.id for t in targets if t.amount == amount_was]
        if ids:
            await db.execute(
                update(Transaction)
                .where(Transaction.id.in_(ids), Transaction.org_id == org_id)
                .values(amount=amount)
            )
    # TBD-760: the template call's guarded name/category/account sync.
    guarded = [
        (field, value, was, only_type)
        for field, value, was, only_type in (
            ("description", description, description_was, None),
            ("category_id", category_id, category_was, tx_type),
            ("account_id", account_id, account_was, None),
        )
        if value is not None and was is not None
    ]
    if guarded:
        targets = await _series_sync_targets(db, org_id, recurring_id, None)
        for field, value, was, only_type in guarded:
            ids = [
                t.id for t in targets
                if getattr(t, field) == was and (only_type is None or t.type == only_type)
            ]
            if ids:
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id.in_(ids), Transaction.org_id == org_id)
                    .values({field: value})
                )
    if date_move is not None:
        for tx_id, (new_date, new_settled_date) in date_move.moves.items():
            await db.execute(
                update(Transaction)
                .where(Transaction.id == tx_id, Transaction.org_id == org_id)
                .values(date=new_date, settled_date=new_settled_date)
            )


def _on_series_grid(
    next_due: datetime.date, bound: datetime.date, freq: Frequency,
    date: datetime.date,
) -> bool:
    """True when ``date`` sits at or after ``bound`` on the series' iterated
    grid (generation's ``advance_date`` walk, which its probe matches by
    ``date == due``).

    The walk starts at ``next_due``, not ``bound``: a paused template's
    ``bound`` is a cycle floor the resume re-anchor walks up to ON the
    ``next_due`` grid, so walking from ``bound`` would project dates the
    probe never visits. For an active template ``bound == next_due`` and the
    two walks are one.
    """
    return date in occurrences_in_window(next_due, freq, bound, date)


async def refuse_row_date_at_frontier(
    db: AsyncSession, org_id: int, recurring_id: int, new_date: datetime.date,
    current_date: datetime.date,
) -> None:
    """Refuse moving one series row onto or past where generation will probe
    next (TBD-509): its ``exists`` branch would find the row and spend that
    occurrence without writing one. Shared by ``update_transaction`` and the
    import inbox's edits (``reconciliation_service._apply_edits``).

    Also refuse moving a row that already sits ON the series grid at or past
    the frontier (TBD-806). Generation's probe matches a row by date equality
    as it walks ``advance_date`` from ``next_due_date``, so it consumes only
    rows at the frontier or a later ON-grid date. A promoted source row whose
    ``next_due_date`` is on or before its own date IS the frontier occurrence
    (``occurrences_elapsed=0``); moving it to any other date leaves the probe
    empty at ``next_due_date`` and generation writes a SECOND charge instead
    of consuming this row. A row dated OFF-grid past the frontier is never
    consumed, so it moves freely. Rows strictly before the frontier move
    freely.

    A paused template resumes on a frontier re-anchored to at least ``p_start``,
    so its bound is the later of the two — and the re-anchor reaches it by
    walking ``advance_date`` from the frozen ``next_due_date``, so the post-
    resume frontier is on THAT grid, never on a grid anchored at ``bound``
    itself. An exhausted plan generates nothing more, so nothing is refused.
    """
    # Local import: recurring_service imports this module at load.
    from app.services.recurring_service import frontier_lower_bound

    r = await db.scalar(select(RecurringTransaction).where(
        RecurringTransaction.id == recurring_id, RecurringTransaction.org_id == org_id,
    ))
    if r is None or not has_remaining_occurrences(r):
        return
    bound = r.next_due_date
    if not r.is_active:
        bound = max(bound, await frontier_lower_bound(db, org_id))
    if new_date >= bound:
        raise ConflictError(
            f"The series' next occurrence is due {bound.isoformat()}, so this "
            f"transaction's date must be before it. Choose an earlier date, or "
            f"change the series' next due date first."
        )
    if new_date != current_date and _on_series_grid(
        r.next_due_date, bound, r.frequency, current_date
    ):
        # TBD-806: refuse moving a row only when generation's probe can match
        # it -- the frontier (``current_date == bound``) or a later ON-grid
        # date. A row dated off-grid past the frontier is never consumed, so
        # moving it earlier is harmless and must be allowed. Reuses the
        # TBD-755 PR1 code so clients treat both surfaces the same way.
        raise ConflictError(
            "This transaction is an occurrence on the series' schedule, so it "
            "cannot move to an earlier date. Change the series' next due "
            "date first.",
            code="occurrence_on_frontier",
        )


def _edits_series(row, body: TransactionUpdate) -> bool:
    """Whether the update also writes ``row``'s series: a "this and future"
    edit, or a new name, category or account (``_propagate_fields_to_series``)."""
    return row.recurring_id is not None and (
        body.series_scope == "future"
        or any(
            getattr(body, f) not in (None, getattr(row, f))
            for f in ("description", "category_id", "account_id")
        )
    )


def _field_value(tx: Transaction, name: str):
    """``tx``'s value for a ``TransactionUpdate`` field, in the body's form."""
    v = getattr(tx, name)
    return v.value if isinstance(v, enum.Enum) else v


def refuse_bound_money_change(tx: Transaction, body: TransactionUpdate) -> None:
    """TBD-807: a bound pair's money (amount, dates, status, account, type) is
    the bank's; changing it on either row, or flipping the occurrence back
    to pending, would count or project the payment twice. Unbind first."""
    if tx.bound_bank_tx_id is None and tx.bind_prev_status is None:
        return
    money_fields = ("amount", "date", "settled_date", "status", "account_id", "type")
    if any(
        getattr(body, f) is not None and getattr(body, f) != _field_value(tx, f)
        for f in money_fields
    ):
        raise ConflictError(
            "This transaction is bound to a bank row as a recurring payment. "
            "Unbind it first to change its amount, dates, status, account or type.",
            code="transaction_bound",
        )


async def default_settled_date(
    db: AsyncSession,
    *,
    account_id: int,
    date: datetime.date,
    expected: datetime.date | None,
    linked: bool,
) -> datetime.date:
    """The day a pending row settles on when the caller names none.

    Today, except on a card purchase (TBD-858): settling one only confirms it
    is on the bill, often weeks later, and stamping that day moved the spending
    to another budget month and statement. It keeps its expected date once that
    has arrived, else its purchase date.
    """
    today = datetime.date.today()
    # A future purchase keeps today, so the settled_date >= date check refuses it.
    if linked or date > today:
        return today
    # The caller may hold a half-updated row that must not be flushed yet.
    with db.no_autoflush:
        slug = await db.scalar(
            select(AccountType.slug)
            .join(Account, Account.account_type_id == AccountType.id)
            .where(Account.id == account_id)
        )
    if slug != "credit_card":
        return today
    return expected if expected is not None and date <= expected <= today else date


async def update_transaction(
    db: AsyncSession, org_id: int, transaction_id: int, body: TransactionUpdate,
    *, learn: bool = True, commit: bool = True,
) -> Transaction:
    """F2 policy: per-leg edits on linked rows under invariant guards. Amount
    mirrors atomically. Type and linked_transaction_id immutable on linked rows.
    See spec §5.3 (`~/.claude/projects/-Users-fjorge-src-pfv/specs/2026-05-03-transfers-between-accounts-design.md`).

    ``learn=False`` skips the category-rule upsert: an agent in auto mode must
    not write a derived row it cannot undo (TBD-580).

    ``commit=False`` leaves the transaction to the caller, who commits several
    updates as one (TBD-671). The rule is then part of it, not best effort: a
    failed learn raises, because swallowing a deadlock there would lose the
    earlier updates (InnoDB rolls the whole transaction back) and let the
    caller commit the rest.
    """
    # Locks: plans, then the template, then this row (``lock_templates``).
    # TBD-906: a "this and future" date move re-budgets the plans this series
    # funds inside this transaction (``series_moved``, just before the
    # commit), and every plan write locks the org's plan rows before it
    # touches a series or a transaction. ``lock`` rolls back first, so both
    # come before the step-1 preview.
    # Local import: plan_lifecycle_service imports this module at load.
    from app.services import plan_lifecycle_service
    # Columns, not the row: a loaded instance would answer from the session.
    found = (await db.execute(
        select(
            Transaction.recurring_id, Transaction.description,
            Transaction.category_id, Transaction.account_id,
        ).where(Transaction.id == transaction_id, Transaction.org_id == org_id)
    )).one_or_none()
    held: set[int] = set()
    if found is not None and _edits_series(found, body):
        if body.series_scope == "future":
            if funders := await plan_lifecycle_service._spend_funders(
                    db, org_id, found.recurring_id):
                await plan_lifecycle_service.lock(db, funders[0][0])
        held = {t.id for t in await lock_templates(db, org_id, [found.recurring_id])}

    # 1. Pre-read to discover partner (unlocked) and lock both in sorted ID order
    preview = await db.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id, Transaction.org_id == org_id
        )
    )
    if preview is None:
        raise NotFoundError("Transaction")

    ids_to_lock = [transaction_id]
    if preview.linked_transaction_id is not None:
        ids_to_lock.append(preview.linked_transaction_id)
    ids_to_lock.sort()

    locked = await db.execute(
        select(Transaction)
        .options(*_load_opts())
        .where(Transaction.id.in_(ids_to_lock), Transaction.org_id == org_id)
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = {r.id: r for r in locked.scalars().all()}
    tx = rows.get(transaction_id)
    if tx is None:
        raise NotFoundError("Transaction")

    # Track E: manual balance adjustment rows are intentionally read-only.
    # The audit trail relies on each adjustment being a single, immutable
    # delta record; mutating amount/account/type would require recomputing
    # the implied "old/new balance" the adjustment originally captured,
    # and we'd rather force the user to issue a fresh adjustment.
    if tx.is_manual_adjustment:
        raise ValidationError("Manual balance adjustments cannot be edited")

    refuse_bound_money_change(tx, body)

    # TBD-272: moving a skipped RECURRING row onto another date would make that
    # date's real occurrence look materialised (the (recurring_id, date) probe
    # has no state term), silently suppressing it (TBD-271 exception 3).
    # Scoped to ``recurring_id``: an import-inbox SKIPPED row has none, is
    # deliberately pairable (TBD-295), and may have its date corrected.
    if (
        body.date is not None
        and body.date != tx.date
        and tx.recurring_id is not None
        and tx.reconciliation_state in REVERTED_RECONCILIATION_STATES
    ):
        raise ValidationError(
            f"The date of a {tx.reconciliation_state} transaction cannot be changed"
        )

    # "This and future" re-keys the frontier with the row (``_plan_series_date_move``).
    if (
        body.date is not None
        and body.date != tx.date
        and tx.recurring_id is not None
        and body.series_scope != "future"
    ):
        # TBD-509/TBD-806: refuse a move to or past the frontier, and a move
        # away from a row that already sits at it (see the helper's docstring).
        await refuse_row_date_at_frontier(
            db, org_id, tx.recurring_id, body.date, tx.date,
        )

    # Race detection: the unlocked preview saw an unlinked row, but a concurrent
    # pair_existing_transactions may have linked it. If the locked tx now has a
    # linked_transaction_id that wasn't in our lock set, our partner-aware guards
    # would silently skip — corrupting the pair.
    if tx.linked_transaction_id is not None and tx.linked_transaction_id not in rows:
        raise ConflictError("Transaction state changed; refresh and retry")
    # The same race on the series: the row joined one, or took another name,
    # category or account, since the read that decided which template to lock.
    # Locking it now would be row -> template.
    if _edits_series(tx, body) and tx.recurring_id not in held:
        raise ConflictError("Transaction state changed; refresh and retry")

    # THREE NAMES, on purpose (TBD-292) -- the same discipline
    # ``delete_transaction`` documents at "TWO SEPARATE NAMES", with one more
    # name because this path also has to answer the balance question.
    #
    #   ``linked_row``   -- whatever the link points at. RAW. It may be an
    #                       unrelated canonical row that
    #                       ``reconciliation_service._apply_match`` matched
    #                       this row against, a chain hop (A -> B -> C), or
    #                       the real other leg of a transfer.
    #   ``pair_partner`` -- the partner ONLY when the link is MUTUAL, i.e. a
    #                       real transfer leg. Every transfer-shaped rule
    #                       below (type immutability, account/currency
    #                       guards, amount mirror, post-edit pair
    #                       invariants) keys off this and nothing else.
    #   ``tx_in_cached_balance`` -- "is this row's amount inside
    #                       ``accounts.balance`` right now". It takes the RAW
    #                       link, NOT ``pair_partner``.
    #
    # ⚠ THE TRAP: ``contributes_to_cached_balance(tx, None)`` returns True --
    # it fails OPEN by design. So passing ``pair_partner`` here (which is
    # None for every matched row) makes the gate vacuously true, the 409
    # disappears, and the balance silently drifts instead. Collapsing these
    # three names back into fewer is exactly how that returns.
    #
    # Computed ONCE, before the mutation block, and provably invariant across
    # the edit: its only inputs are ``linked_transaction_id`` and
    # ``reconciliation_state``, and ``TransactionUpdate``
    # (``extra="forbid"``) can set neither.
    linked_row = (
        rows.get(tx.linked_transaction_id)
        if tx.linked_transaction_id is not None
        else None
    )
    pair_partner = linked_row if is_reciprocal_pair(tx, linked_row) else None
    tx_in_cached_balance = contributes_to_cached_balance(tx, linked_row)
    # TBD-308: the SAME question, asked about the PARTNER row, for arms 4b/4f.
    # A FOURTH name deliberately, not a reuse of ``tx_in_cached_balance``:
    # that one answers about ``tx``, and 4b/4f move the PARTNER's account.
    # Collapsing the two is the trap the note above warns about, one row over.
    # Invariant across the edit for the same reason as the three above --
    # ``TransactionUpdate`` (``extra="forbid"``) can set neither
    # ``linked_transaction_id`` nor ``reconciliation_state``, on either row.
    partner_in_cached_balance = pair_partner is not None and (
        contributes_to_cached_balance(pair_partner, tx)
    )

    # NOTE (TBD-292): there is deliberately NO "the partner must link back"
    # guard here. It used to raise ConflictError("Transfer pair link integrity
    # violated; refresh and retry") on ANY asymmetric link -- which is what
    # ``_apply_match`` writes on EVERY reconcile match, by design. The message
    # was a lie in every reachable case: retrying can never symmetrise a
    # one-way link, so a matched row was uneditable forever. The genuine race
    # the guard was written for (a concurrent pair landing between the
    # unlocked preview and the locked SELECT) is caught above, by the
    # "link not in lock set" check, which is unchanged.

    # 2. Linked-row schema-level guards
    if pair_partner is not None:
        if body.type is not None:
            raise ValidationError("Type is immutable on transfer legs")
        if body.account_id is not None:
            new_acct = await db.scalar(
                select(Account).where(
                    Account.id == body.account_id, Account.org_id == org_id
                )
            )
            if new_acct is None:
                raise ValidationError("Account not found")
            if new_acct.id == pair_partner.account_id:
                raise ValidationError("Account must differ from partner's account")
            if normalise_currency(new_acct.currency) != normalise_currency(pair_partner.account.currency):
                raise ValidationError("New account currency must match partner's currency")

    # Validate references regardless of linked status
    if body.account_id is not None and body.account_id != tx.account_id and pair_partner is None:
        await validate_account(db, body.account_id, org_id)

    old_account_id = tx.account_id
    old_amount = tx.amount
    old_type = tx.type
    old_status = tx.status
    old_category_id = tx.category_id
    old_description = tx.description
    old_date = tx.date
    old_settled_date = tx.settled_date

    # TBD-756: "this and future". Every refusal lands here, before any write.
    # The template is locked (above, before the row) so the "still at the
    # template amount" guard reads a value no concurrent template edit can
    # move under it.
    series_template: RecurringTransaction | None = None
    series_date_move: SeriesDateMove | None = None
    if body.series_scope == "future":
        if tx.recurring_id is None:
            raise ValidationError(
                "Only a recurring transaction can apply a change to its future occurrences"
            )
        if old_status != TransactionStatus.PENDING:
            raise ValidationError(
                "Only a pending occurrence can apply a change to its future occurrences"
            )
        if tx.reconciliation_state in REVERTED_RECONCILIATION_STATES:
            raise ValidationError(
                f"A {tx.reconciliation_state} occurrence cannot apply a change to its "
                "future occurrences"
            )
        # The RAW column, as ``promote_to_recurring`` and the edit form's gate
        # use it: a transfer leg's amount mirrors its partner and its date move
        # would strand the partner, and the sibling sync skips linked rows for
        # the same reasons.
        if tx.linked_transaction_id is not None:
            raise ValidationError(
                "A linked transaction cannot apply a change to its future occurrences"
            )
        if body.type is not None and TransactionType(body.type) != old_type:
            raise ValidationError(
                "A type change applies to this occurrence only; send it without "
                "applying to future occurrences"
            )
        # Read again, still locked: the row's SELECT above also reloaded its
        # template, unlocked, from a snapshot older than the wait for it.
        series_template = (await db.execute(
            select(RecurringTransaction)
            .where(
                RecurringTransaction.id == tx.recurring_id,
                RecurringTransaction.org_id == org_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one()
        # TBD-906: what ``_payments`` reads, as it stood before the date move
        # is applied, for ``series_moved`` below.
        schedule_was = SimpleNamespace(
            **{f: getattr(series_template, f) for f in plan_lifecycle_service._SCHEDULE_FIELDS})
        if series_template.type != old_type.value:
            raise ValidationError(
                "This occurrence's type differs from its series, so its changes "
                "cannot apply to future occurrences"
            )
        if body.date is not None and body.date != old_date:
            series_date_move = await _plan_series_date_move(
                db, org_id, series_template, row_id=tx.id, old_date=old_date,
                new_date=body.date, tx_type=old_type,
            )

    new_account_id = body.account_id if body.account_id is not None else old_account_id
    new_status = TransactionStatus(body.status) if body.status is not None else old_status

    # Category/type compatibility check (PR #137 review fix). Fires whenever
    # either field is being changed — checks the post-update pair, so a
    # simultaneous (type, category_id) swap to a compatible pair passes.
    # On transfer legs the schema-level guard above already rejects
    # body.type, so the resolved type here is unchanged for linked rows.
    new_category_id = body.category_id if body.category_id is not None else old_category_id
    new_type = TransactionType(body.type) if body.type is not None else old_type
    if body.category_id is not None or body.type is not None:
        await validate_category_for_type(db, new_category_id, org_id, new_type)
    # Transfer legs share one category and only accept CategoryType.BOTH (the
    # same rule create_transfer/_link_pair enforce). validate_category_for_type
    # above would happily accept an expense-only category on an expense leg, so
    # the transfer-specific guard is required on the edit path too.
    if pair_partner is not None and body.category_id is not None:
        await validate_transfer_category(db, new_category_id, org_id)

    # 3. Lock affected accounts in sorted ID order
    account_ids_to_lock: set[int] = set()
    if old_status == TransactionStatus.SETTLED or new_status == TransactionStatus.SETTLED:
        account_ids_to_lock.add(old_account_id)
        account_ids_to_lock.add(new_account_id)
    if pair_partner is not None and body.amount is not None:
        if pair_partner.status == TransactionStatus.SETTLED:
            account_ids_to_lock.add(pair_partner.account_id)
    accounts: dict[int, Account] = {}
    for aid in sorted(account_ids_to_lock):
        accounts[aid] = await get_account_for_update(db, aid, org_id)

    amount_was_changed = body.amount is not None
    pre_edit_amount = old_amount  # for telemetry

    async with db.begin_nested():
        # 4a: revert this leg if currently SETTLED **and its amount is
        # actually inside accounts.balance**. TBD-292: a reconcile-matched
        # row, and a SKIPPED / REJECTED row (TBD-302), already had their
        # contribution reverted at the state transition -- reverting again
        # here drifts the account by the amount, in whichever direction the
        # edit happens to take.
        #
        # ⚠ 4a and 4e are ONE gate in two halves. Gating only one of them is
        # WORSE than gating neither: 4a-only drifts one way, 4e-only the
        # other.
        #
        # ⚠ TBD-308: arms 4b / 4f are now GATED too, and they are ONE gate in
        # two halves for exactly the same reason as 4a/4e. Gating only one is
        # WORSE than gating neither: neither-gated is wrong by the edit delta,
        # 4b-only injects a full new amount, 4f-only removes a full old one.
        #
        # A reciprocal partner is NOT "by definition inside the cached
        # balance" -- ``contributes_to_cached_balance`` tests
        # ``reconciliation_state`` BEFORE reciprocity, so a reciprocal partner
        # sitting in SKIPPED / REJECTED answers False.
        #
        # That shape is REACHABLE, and the route is skip-then-pair, NOT
        # pair-then-skip: ``find_match_candidates`` and ``_link_pair`` carry no
        # ``reconciliation_state`` term, so a SKIPPED row -- whose contribution
        # was already correctly reverted -- is an ordinary "Mark as transfer"
        # candidate. SKIPPED is terminal, so no guard on the reconcile path can
        # ever reach that row. Ungated, editing the surviving partner then
        # reverts an amount that is not in ``accounts.balance`` and applies the
        # new one, moving that account by the delta on every edit.
        #
        # 4d (the amount mirror) stays UNGATED on purpose: it moves no money,
        # and it keeps a legacy pair's two amounts coherent.
        if old_status == TransactionStatus.SETTLED and tx_in_cached_balance:
            revert_balance(accounts[old_account_id], old_amount, old_type)
        # 4b: revert partner if linked + amount-change + partner SETTLED **and
        # the partner's amount is actually inside accounts.balance**
        if (
            pair_partner is not None
            and amount_was_changed
            and pair_partner.status == TransactionStatus.SETTLED
            and partner_in_cached_balance
        ):
            revert_balance(accounts[pair_partner.account_id], pair_partner.amount, pair_partner.type)

        # 4c: apply per-leg field updates
        _apply_field_updates(tx, body)
        if body.category_id is not None:
            tx.category_id = body.category_id
            # Both transfer legs share one category. Mirror the change to the
            # partner leg here so editing the single visible row (the partner
            # is hidden in the list) keeps the pair consistent.
            if pair_partner is not None:
                pair_partner.category_id = body.category_id
        if body.account_id is not None and body.account_id != old_account_id:
            tx.account_id = body.account_id
        if body.status is not None:
            tx.status = new_status
        # settled_date semantics:
        # - SETTLED rows: settled_date is required (model + DB invariant).
        #   Use body.settled_date if provided, else default_settled_date on
        #   transition, else leave existing value alone.
        # - PENDING rows: settled_date is an estimate.
        #   The caller can SET it (non-null), CLEAR
        #   it (explicit null), or LEAVE it alone (key omitted from body). We
        #   distinguish "explicit null" from "key omitted" via model_fields_set
        #   because Pydantic v2 collapses both to attribute value None
        #   otherwise. Without this, clearing the field via the edit form would
        #   silently no-op against the persisted value.
        settled_date_supplied = "settled_date" in body.model_fields_set
        if new_status == TransactionStatus.SETTLED:
            # SETTLED rows must have a settled_date (clearing is illegal).
            # An explicit null on transition gets the default below.
            if body.settled_date is not None:
                tx.settled_date = body.settled_date
            elif old_status != TransactionStatus.SETTLED:
                tx.settled_date = await default_settled_date(
                    db,
                    account_id=tx.account_id,
                    date=tx.date,
                    expected=None if settled_date_supplied else tx.settled_date,
                    linked=tx.linked_transaction_id is not None,
                )
        else:
            # Pending after this update. Honor explicit null (clear) and
            # explicit value (set); leave alone when the key is omitted.
            if settled_date_supplied:
                tx.settled_date = body.settled_date
            elif body.status is not None and old_status == TransactionStatus.SETTLED:
                # Transitioning settled to pending without a supplied settled_date:
                # clear the historical actual so it doesn't leak as an
                # "expected" date for the now-pending row.
                tx.settled_date = None
        # TBD-791: a pending transfer's expected settlement moves both legs
        # together while both are pending (the partner is hidden in the list).
        # Only on a real change: the edit form re-sends the field every save.
        # A settled partner keeps its own date, as before.
        if (
            pair_partner is not None
            and settled_date_supplied
            and tx.status == TransactionStatus.PENDING
            and pair_partner.status == TransactionStatus.PENDING
            and tx.settled_date != old_settled_date
        ):
            if tx.settled_date is not None and tx.settled_date < pair_partner.date:
                raise ValidationError(
                    "settled_date must be on or after the other leg's date"
                )
            pair_partner.settled_date = tx.settled_date
        # TBD-756: on a "this and future" move, a still-pending row's expected
        # settlement keeps its offset, exactly as each moved sibling's does.
        # Only when the request left it as it was (the form re-sends it); a
        # newly chosen date wins.
        if (
            series_date_move is not None
            and tx.status == TransactionStatus.PENDING
            and old_settled_date is not None
            and body.settled_date in (None, old_settled_date)
        ):
            tx.settled_date = old_settled_date + (tx.date - old_date)

        # Validate date ordering after the partial update is applied. Use
        # the resolved date+settled_date pair so a request that touches
        # only one of them is still checked against the persisted other.
        if tx.settled_date is not None and tx.settled_date < tx.date:
            raise ValidationError("settled_date must be on or after date")

        # 4d: amount mirror to partner
        if pair_partner is not None and amount_was_changed:
            pair_partner.amount = body.amount

        # 4e: apply this leg with new state if SETTLED -- same gate as 4a.
        # See the note there: these two are one decision, not two.
        if tx.status == TransactionStatus.SETTLED and tx_in_cached_balance:
            apply_balance(accounts[tx.account_id], tx.amount, tx.type)
        # 4f: apply partner with new state if linked + amount change + partner
        # SETTLED -- same gate as 4b. See the note there: these two are one
        # decision, not two.
        if (
            pair_partner is not None
            and amount_was_changed
            and pair_partner.status == TransactionStatus.SETTLED
            and partner_in_cached_balance
        ):
            apply_balance(accounts[pair_partner.account_id], pair_partner.amount, pair_partner.type)

        await db.flush()

        # 5. Post-update invariant re-check (only when linked)
        if pair_partner is not None:
            if tx.org_id != pair_partner.org_id:
                raise ValidationError("Pair org mismatch after edit")
            if tx.account_id == pair_partner.account_id:
                raise ValidationError("Pair on same account after edit")
            if abs(tx.amount) != abs(pair_partner.amount):
                raise ValidationError("Pair amount mismatch after edit")
            if {tx.type, pair_partner.type} != {TransactionType.EXPENSE, TransactionType.INCOME}:
                raise ValidationError("Pair must have opposite types after edit")
            if normalise_currency(tx.account.currency) != normalise_currency(pair_partner.account.currency):
                raise ValidationError("Pair currencies differ after edit")

        if amount_was_changed and pair_partner is not None:
            logger.info(
                "transfers.edit_mirrored",
                extra={
                    "org_id": org_id,
                    "edited_id": tx.id,
                    "partner_id": pair_partner.id,
                    "old_amount": str(pre_edit_amount),
                    "new_amount": str(tx.amount),
                },
            )

    # Sync name/category/account forward to the recurring series (template +
    # pending siblings) when this row belongs to one and the field actually
    # changed (a re-save with the same value must not propagate).
    # Settled siblings keep their snapshot values. See spec
    # specs/recurring-transaction-field-sync.md.
    # TBD-756: amount and date join only on "this and future". Compared with
    # the old values, not ``amount_was_changed``: the edit form always sends
    # both keys, so presence means nothing.
    if tx.recurring_id is not None:
        desc_changed = body.description is not None and tx.description != old_description
        cat_changed = body.category_id is not None and tx.category_id != old_category_id
        acct_changed = body.account_id is not None and tx.account_id != old_account_id
        series_amount_changed = series_template is not None and tx.amount != old_amount
        if (
            desc_changed or cat_changed or acct_changed
            or series_amount_changed or series_date_move is not None
        ):
            await _propagate_fields_to_series(
                db,
                org_id,
                tx.recurring_id,
                description=tx.description if desc_changed else None,
                category_id=tx.category_id if cat_changed else None,
                tx_type=tx.type,
                account_id=tx.account_id if acct_changed else None,
                amount=tx.amount if series_amount_changed else None,
                amount_was=series_template.amount if series_template is not None else None,
                amount_after=old_date,
                exclude_id=tx.id,
                date_move=series_date_move,
            )

    # TBD-906: the plans this series funds get the new schedule's Budgets.
    if series_date_move is not None:
        await plan_lifecycle_service.series_moved(db, series_template, schedule_was)

    if commit:
        await db.commit()

    # Category-learning gate: only learn from reportable rows (not transfer legs).
    # Wrapped in is_reportable_transaction(tx) — flips from previous "transfers
    # raise ConflictError above" assumption now that linked rows are editable.
    if (
        learn
        and is_reportable_transaction(tx)
        and body.category_id is not None
        and body.category_id != old_category_id
    ):
        try:
            await learn_from_choice(
                db,
                org_id=org_id,
                description=tx.description,
                category_id=body.category_id,
                source="user_edit",
            )
            if commit:
                await db.commit()
        except Exception as exc:
            if not commit:
                raise
            await db.rollback()
            logger.warning(
                "smart_rules.learn_failed",
                extra={
                    "org_id": org_id,
                    "op": "update_transaction",
                    "error": tracing.error_summary(exc),
                    "error_type": type(exc).__name__,
                },
            )

    result = await db.execute(
        select(Transaction).options(*_load_opts()).where(Transaction.id == tx.id)
    )
    return result.scalar_one()


def _validate_promote_candidate(tx: Transaction | None) -> Transaction:
    """Every refusal of ``promote_to_recurring`` on the locked row, so an
    agent preview refuses exactly what the service would."""
    if tx is None:
        raise NotFoundError("Transaction")
    # TBD-295: the refusal STAYS, and it deliberately does NOT get the
    # mutuality treatment the rest of this ticket applies. This guard is
    # not asking "is this a transfer leg?" -- it is asking "may this row
    # seed a repeating template?", and a row that asserts *I am the same
    # event as another row* must not, whichever writer made the link.
    # Only the MESSAGE changes: it was a lie on a reconcile-matched row,
    # a self-linked row and a chain hop, none of which is a transfer leg.
    if tx.linked_transaction_id is not None:
        raise ValidationError(
            "Cannot make a linked transaction recurring: this row is tied "
            "to another transaction. Unlink it first."
        )
    # TBD-295: a SKIPPED or REJECTED row -- including one demoted by
    # TBD-294's orphan handling -- had its balance contribution reverted
    # and sits outside every reportable aggregate. Seeding a repeating
    # series from it would manufacture money the ledger says was never
    # there.
    if tx.reconciliation_state in REVERTED_RECONCILIATION_STATES:
        raise ValidationError(
            "Cannot make a skipped or rejected transaction recurring."
        )
    # Track E: manual adjustments are one-shot delta corrections; a
    # repeating "set my balance to X every month" template would
    # silently rewrite real balances on every cycle.
    if tx.is_manual_adjustment:
        raise ValidationError(
            "Cannot promote a manual balance adjustment to recurring"
        )
    if tx.recurring_id is not None:
        raise ValidationError(
            "Transaction is already linked to a recurring template"
        )
    # TBD-755: a bound occurrence whose series was stopped keeps its
    # back-pointer; seeding a new series from it would let unbind write the
    # old series' snapshot onto the new series' row.
    if tx.bound_bank_tx_id is not None or tx.bind_prev_status is not None:
        raise ConflictError(
            "This transaction is bound to a bank row as a recurring payment. "
            "Unbind it first.",
            code="transaction_bound",
        )
    return tx


def promotion_seed(
    tx: Transaction, next_due_date: datetime.date
) -> tuple[int, datetime.date | None]:
    """``(occurrences_elapsed, last_spent_date)`` the promoted template is
    seeded with."""
    # TBD-275: THE SOURCE TRANSACTION IS INSTALMENT 1 -- but only when
    # ``next_due_date`` is genuinely instalment 2.
    #
    # ``tx.recurring_id`` makes the source row part of this
    # series, so when the caller schedules the frontier AFTER the
    # source row's date the series has already delivered one
    # occurrence and 1 is right: seeding 0 there would give a "12
    # instalments" plan 13 of them. The direct ``POST /recurring``
    # path correctly seeds 0, because nothing has been delivered.
    #
    # ⚠ ``next_due_date <= tx.date`` is NOT a hypothetical. It is what
    # the Add-Transaction FAB sent for every same-day entry until
    # TBD-275 -- next-due default ``max(date, today)`` against a date
    # defaulting to today -- i.e. the default path. Generation's
    # idempotency probe (``recurring_id == r.id AND date == due``, no
    # status term, no lower bound) MATCHES the source row at that
    # frontier, takes the ``exists`` branch and spends an instalment
    # for it -- so seeding 1 as well double-counts instalment 1, and a
    # 4-instalment plan delivers 3 rows while the UI reads "4 of 4".
    # Seeding 0 lets the ``exists`` branch do the counting exactly
    # once.
    #
    # The FAB now sends ``max(advanceISO(date, frequency), today)`` and
    # so normally lands in the ``else 1`` arm. This comparison stays
    # regardless: the endpoint is public, the today-floor still
    # produces the equal case for a back-dated row whose advanced date
    # is also in the past, and a client is not where this invariant
    # belongs.
    if next_due_date <= tx.date:
        return 0, None
    # TBD-509: the source row is the spent instalment 1 in that arm.
    return 1, tx.date


async def promote_to_recurring(
    db: AsyncSession,
    org_id: int,
    transaction_id: int,
    body: PromoteToRecurringRequest,
    today: datetime.date | None = None,
) -> Transaction:
    """Promote an existing transaction into a recurring template.

    Atomic: locks the transaction row, creates a new RecurringTransaction
    cloning the tx's account/category/amount/type/description with the
    supplied frequency + next_due_date, sets tx.recurring_id, then commits
    once. If template creation fails, the row lock + outer transaction roll
    back together — no orphan template, no half-promoted tx.

    Rejects:
      - tx not found / cross-org → NotFoundError
      - tx already has recurring_id → ValidationError
      - tx is linked to another transaction (``linked_transaction_id``,
        whichever writer set it) → ValidationError
      - tx is SKIPPED / REJECTED (contribution already reverted) →
        ValidationError
      - next_due_date before the current billing cycle start → ValidationError

    ``today`` is the caller's resolved clock, used only to derive that cycle
    start. Passing None falls back to ``date.today()``.

    ⚠ TBD-283 RELAXED this path. It used to reject anything before ``today``,
    at the schema layer, as a 422. The bound is now the org's current billing
    cycle start — strictly earlier than ``today`` for all but the cycle-start
    day — and it is enforced in the service layer, as a 400. Deliberate: three
    write paths onto one frontier had three different rules, and only this one
    was expressible without reading ``org.billing_cycle_day``.
    """
    # Local import avoids a circular dependency between
    # transaction_service and recurring_service (the latter imports
    # validate_account/validate_category/apply_balance from this module).
    from app.models.recurring import Frequency, RecurringTransaction
    from app.services import recurring_service

    # The single frontier lower bound, shared with create/update_recurring.
    # There is no schema-layer counterpart to be defense-in-depth against:
    # the bound is org-dependent, so pydantic cannot express it, and the
    # validator that used to sit there was deleted rather than left to
    # pre-empt this check with a different rule.
    await recurring_service.validate_frontier(
        db, org_id, body.next_due_date, today=today
    )

    async with db.begin_nested():
        # Lock the tx row so concurrent promote calls serialize behind
        # the recurring_id IS NOT NULL guard below. populate_existing=True
        # keeps the ORM identity-map state in sync with the locked row,
        # matching the codebase's FOR UPDATE convention.
        result = await db.execute(
            select(Transaction)
            .where(
                Transaction.id == transaction_id,
                Transaction.org_id == org_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        tx = _validate_promote_candidate(result.scalar_one_or_none())
        elapsed, last_spent = promotion_seed(tx, body.next_due_date)

        template = RecurringTransaction(
            org_id=org_id,
            account_id=tx.account_id,
            category_id=tx.category_id,
            description=tx.description,
            amount=tx.amount,
            type=tx.type.value,
            frequency=Frequency(body.frequency),
            next_due_date=body.next_due_date,
            auto_settle=body.auto_settle,
            is_active=True,
            occurrence_count=body.occurrence_count,
            occurrences_elapsed=elapsed,
            last_spent_date=last_spent,
        )
        db.add(template)
        await db.flush()

        tx.recurring_id = template.id
        await db.flush()

    await db.commit()

    refreshed = await db.execute(
        select(Transaction).options(*_load_opts()).where(Transaction.id == transaction_id)
    )
    return refreshed.scalar_one()


def _apply_field_updates(tx: Transaction, body: TransactionUpdate) -> None:
    if body.description is not None:
        tx.description = body.description
    if body.amount is not None:
        tx.amount = body.amount
    if body.type is not None:
        tx.type = TransactionType(body.type)
    if body.date is not None:
        tx.date = body.date


@dataclass(frozen=True)
class BatchSettlementPlan:
    """What ``apply_batch_settlement`` will write, decided without writing.

    ``demoted`` are the inbound referrers to mark REJECTED (``prior_states``
    holds each one's state before); the three ``*_delta`` maps are the
    decrements per import batch id; ``unlocked_ids`` are delete-set ids the
    caller did not lock (reported, never counted). An agent preview renders
    this plan, so the preview and the write cannot disagree.
    """

    deleted_ids: frozenset[int]
    demoted: list[Transaction]
    prior_states: dict[int, str]
    accepted_delta: dict[int, int]
    pending_delta: dict[int, int]
    row_delta: dict[int, int]
    unlocked_ids: list[int]

    @property
    def demoted_ids(self) -> list[int]:
        return [r.id for r in self.demoted]


def plan_batch_settlement(
    org_id: int,
    *,
    locked_rows: dict[int, Transaction],
    deleted_ids: set[int],
) -> BatchSettlementPlan:
    """The decision half of ``_settle_batch_counters_and_demote_orphans``.

    Pure: no SQL, no ORM mutation. It reads only ``locked_rows``, so call it
    on the rows the caller locked, before anything is written.
    """
    from app.services.reconciliation_service import PENDING_STATES

    demoted: list[Transaction] = []
    for r in locked_rows.values():
        if r.id in deleted_ids:
            continue
        if r.linked_transaction_id not in deleted_ids:
            continue
        if r.reconciliation_state in REVERTED_RECONCILIATION_STATES:
            continue
        # DEFENCE IN DEPTH, and NOT test-killable -- deliberately kept, on the
        # same ground as the TBD-280 lock-set comment in ``delete_transaction``.
        # Given the two ``continue``s above, the only inbound referrer that
        # could answer True here is a RECIPROCAL one, and a reciprocal partner
        # of a deleted row is always itself in ``deleted_ids`` (both delete
        # paths cascade it), so the first ``continue`` has already taken it.
        # The clause is the statement of WHY a referrer is demoted -- its
        # amount is not inside ``accounts.balance`` -- rather than a
        # link-shaped proxy for it, and it is what keeps a future widening of
        # the cascade rules from silently demoting a real transfer leg.
        if contributes_to_cached_balance(r, locked_rows.get(r.linked_transaction_id)):
            continue
        demoted.append(r)

    # Counter deltas per batch, computed BEFORE the state write.
    #
    # ⚠ ``pending_count`` is NOT hypothetical here. ACCEPTED -> PENDING_REVIEW
    # is a legal reopen (``reconciliation_service.ALLOWED_TRANSITIONS``) and
    # ``_apply_match`` Guard 2 states outright that nothing clears the link on
    # reopen -- so a PENDING_REVIEW row carrying a live one-way link is a
    # documented, supported state. Demoting it moves it OUT of
    # ``PENDING_STATES``, and a batch whose counter is never decremented never
    # auto-closes.
    accepted_delta: dict[int, int] = {}
    pending_delta: dict[int, int] = {}
    row_delta: dict[int, int] = {}
    unlocked_ids: list[int] = []

    # TBD-311. THE ROWS THE CALLER IS ABOUT TO DELETE.
    #
    # A hard delete is not a state transition, and ``_reconcile_one`` -- the
    # only other maintainer of these counters -- runs on transitions. So the
    # deleted row's contribution used to disappear with the row, uncounted:
    # ``pending_count`` stayed high forever, and because
    # ``close_batch_if_complete`` returns early while ``pending_count > 0``,
    # its belt-and-braces recount could never heal it either (that recount
    # fixes UNDER-counts; a stranded delete is an OVER-count). The batch was
    # stranded OPEN with no surviving row able to move the counter.
    #
    # ``row_count`` goes too, not just ``pending_count``. The reconcile screen
    # renders ``done = total_rows - pending_count`` directly above a table
    # built from the LIVE rows, so a denominator that still counts a deleted
    # row both contradicts what the user can see and silently books the
    # destroyed row as reconciled work they performed. ``row_count`` is also
    # the only column that can absorb a hard delete: leaving it alone makes
    # the row permanently unattributable across the three counters.
    #
    # ``accepted_count`` is maintained for the same reason even though it is
    # not on the wire today (it is absent from ``ImportBatchHeader``) --
    # skipping it would permit ``accepted_count > row_count``.
    for tid in sorted(deleted_ids):
        r = locked_rows.get(tid)
        if r is None:
            # NOT the same condition as "not in a batch", and deliberately
            # not folded into one ``continue``. Every current call site
            # builds its delete set FROM ``locked_rows``, so this is
            # unreachable today -- but this helper's contract is "a fifth
            # delete path must route through it", and a fifth path that
            # passed an id it forgot to lock would reintroduce TBD-311
            # silently, with the suite green. Say so rather than skipping.
            unlocked_ids.append(tid)
            continue
        if r.import_batch_id is None:
            continue
        bid = r.import_batch_id
        row_delta[bid] = row_delta.get(bid, 0) + 1
        if r.reconciliation_state == "accepted":
            accepted_delta[bid] = accepted_delta.get(bid, 0) + 1
        elif r.reconciliation_state in PENDING_STATES:
            pending_delta[bid] = pending_delta.get(bid, 0) + 1

    prior_states: dict[int, str] = {}
    for r in demoted:
        prior = r.reconciliation_state
        prior_states[r.id] = prior
        if r.import_batch_id is not None:
            if prior == "accepted":
                accepted_delta[r.import_batch_id] = (
                    accepted_delta.get(r.import_batch_id, 0) + 1
                )
            elif prior in PENDING_STATES:
                pending_delta[r.import_batch_id] = (
                    pending_delta.get(r.import_batch_id, 0) + 1
                )

    return BatchSettlementPlan(
        deleted_ids=frozenset(deleted_ids),
        demoted=demoted,
        prior_states=prior_states,
        accepted_delta=accepted_delta,
        pending_delta=pending_delta,
        row_delta=row_delta,
        unlocked_ids=unlocked_ids,
    )


async def apply_batch_settlement(
    db: AsyncSession, org_id: int, plan: BatchSettlementPlan
) -> list[int]:
    """The write half of ``_settle_batch_counters_and_demote_orphans``: it
    performs exactly ``plan`` and returns the demoted ids."""
    from app.services.reconciliation_service import close_batch_if_complete
    from app.models.import_batch import ImportBatch

    for tid in plan.unlocked_ids:
        logger.warning(
            "transactions.delete_counter_skipped_unlocked_row",
            extra={
                "org_id": org_id,
                "transaction_id": tid,
            },
        )

    for r in plan.demoted:
        prior = plan.prior_states[r.id]
        r.reconciliation_state = "rejected"
        # NOT SILENT (ruling condition 2). REJECTED is terminal and
        # ``reconciliation_state`` is not settable through ``TransactionUpdate``,
        # so this demotion is irreversible through every API we expose. Ids and
        # org only -- no PII -- matching the forensic pattern in
        # ``reconciliation_service._apply_balance_for_transition``.
        logger.info(
            "transactions.match_orphan_rejected",
            extra={
                "org_id": org_id,
                "deleted_transaction_id": r.linked_transaction_id,
                "demoted_transaction_id": r.id,
                "prior_state": prior,
                "amount": str(r.amount),
                "tx_type": r.type.value,
            },
        )

    accepted_delta, pending_delta, row_delta = (
        plan.accepted_delta, plan.pending_delta, plan.row_delta
    )
    # ⚠ THE EARLY RETURN LIVES HERE, BELOW BOTH DELTA CLASSES, AND MUST STAY
    # THERE. It used to sit above, guarding on ``demoted`` alone. Moving the
    # deleted-row work in without moving this is the one way to write a
    # correct-looking version of TBD-311 that is dead on the commonest path:
    # every pre-existing fence in this area builds a matched pair, so
    # ``demoted`` is non-empty in all of them and the whole suite stays green
    # while an ordinary delete still strands its batch. F17/F18 exist with no
    # matched pair precisely to kill that variant.
    if not plan.demoted and not row_delta:
        return []

    await db.flush()

    # A floored UPDATE per batch rather than loading + locking ``ImportBatch``
    # rows. ``func.greatest`` is MySQL-only, so the floor is a portable CASE.
    #
    # ⚠ THIS IS A NEW LOCK EDGE AND THE HONEST STATEMENT OF IT (the earlier
    # claim here -- that a core UPDATE keeps ``import_batches`` out of these
    # paths' lock order -- was FALSE; an UPDATE takes the same exclusive row
    # lock a ``SELECT ... FOR UPDATE`` would).
    #
    # The delete paths acquire: transactions -> accounts -> import_batches.
    # ``reconciliation_service.reconcile_request`` acquires:
    # import_batches -> transactions -> accounts. Those orders invert, so two
    # transactions can genuinely cycle and InnoDB will 1213 one of them.
    #
    # ACCEPTED, deliberately, because the alternative is worse: eliminating
    # the inversion means locking ``import_batches`` BEFORE the transaction
    # ``FOR UPDATE``, and the set of batches involved is not knowable until
    # the inbound referrers have been READ -- i.e. the ordering requirement is
    # itself cyclic. Any pre-read used to break it is unlocked, so a referrer
    # appearing in a fourth batch afterwards would be locked out of order
    # anyway: a TOCTOU we would then have to document instead. The residual
    # exposure is a transient rollback of ONE side of a rare race (a reconcile
    # on the same batch, concurrent with a delete demoting into it) -- never
    # corruption, and never a lost update, because the loser rolls back whole.
    #
    # What IS eliminated here: the SELF-inversion between two concurrent
    # deletes. The counters used to be issued as two separate passes over two
    # separate dicts in insertion order, so delete X could take batch 5 then
    # batch 3 while delete Y took 3 then 5. One ascending pass per batch, both
    # columns in one statement, removes that edge entirely.
    #
    # ⚠ Since TBD-311 this paragraph describes the COMMON path, not a rare
    # one. It used to be reached only when a delete produced a demoted
    # referrer; now any delete of a batch-enrolled row takes the
    # ``import_batches`` lock. The inversion CLASS is unchanged and still
    # accepted on the reasoning above, but it is hit far more often, so do
    # not read "rare race" as still bounding the exposure.
    for batch_id in sorted(set(accepted_delta) | set(pending_delta) | set(row_delta)):
        values: dict = {}
        for table_col, n in (
            (ImportBatch.accepted_count, accepted_delta.get(batch_id, 0)),
            (ImportBatch.pending_count, pending_delta.get(batch_id, 0)),
            (ImportBatch.row_count, row_delta.get(batch_id, 0)),
        ):
            if n:
                values[table_col] = case((table_col - n < 0, 0), else_=table_col - n)
        await db.execute(
            update(ImportBatch)
            .where(ImportBatch.id == batch_id, ImportBatch.org_id == org_id)
            .values(values)
        )

    # Re-evaluate auto-close for every batch whose pending_count just moved.
    # populate_existing so the freshly-UPDATEd counter is what the helper
    # reads, not the stale identity-map copy.
    #
    # ``exclude_transaction_ids`` is NOT optional (TBD-294 follow-up): this
    # runs before the caller's ``db.delete()``, so a PENDING-state row inside
    # ``deleted_ids`` is still physically present and the belt-and-braces
    # recount would read it as counter drift, push ``pending_count`` back up,
    # and strand the batch OPEN with no surviving row able to move it.
    #
    # ⚠ ``pending_delta`` and NOT ``row_delta``: a batch touched only by a
    # ``row_count`` change cannot have reached zero pending on this call.
    # A batch emptied entirely by deletes therefore stays OPEN at
    # ``(0, 0, 0)`` -- pre-existing behaviour this change neither creates
    # nor worsens (``main`` leaves the same batch OPEN claiming its
    # original row count), and there is no batch-listing surface where it
    # shows. Widening to ``row_delta`` would also close a fresh,
    # never-reconciled batch the first time any of its rows is deleted,
    # which is a product decision rather than a bug fix. Filed separately.
    for batch_id in sorted(pending_delta):
        batch = await db.scalar(
            select(ImportBatch)
            .where(ImportBatch.id == batch_id, ImportBatch.org_id == org_id)
            .execution_options(populate_existing=True)
        )
        if batch is not None:
            await close_batch_if_complete(
                db, batch=batch, exclude_transaction_ids=set(plan.deleted_ids)
            )

    return plan.demoted_ids


async def _settle_batch_counters_and_demote_orphans(
    db: AsyncSession,
    org_id: int,
    *,
    locked_rows: dict[int, Transaction],
    deleted_ids: set[int],
) -> list[int]:
    """The single pre-delete side-effect pass for every delete path.

    Two jobs, deliberately in ONE function and ONE ``import_batches`` write:

    * **TBD-294** -- mark every row that points AT a row we are about to
      delete, and whose amount is NOT inside ``accounts.balance``, as
      REJECTED.
    * **TBD-311** -- settle the import-batch counters for the rows the caller
      is about to delete, which no state transition will ever do for them.

    They are not separable. A deleted row and a demoted referrer can sit in
    the SAME batch and both decrement ``pending_count``, and the counter write
    below is one floored UPDATE per batch issued in ascending batch id -- a
    shape arrived at deliberately to kill the self-inversion between two
    concurrent deletes (see the long comment on that loop). A second helper
    with its own ``UPDATE import_batches`` would re-create exactly that
    ordering edge, invisibly, since no test can see a lock-order inversion.
    It is also why "a fifth delete path must route through the same helper"
    stays enforceable by a single grep: one helper, not two to remember.

    THE HOLE TBD-294 CLOSES. ``transactions.linked_transaction_id`` is
    ``ON DELETE SET NULL``. A reconcile-matched duplicate ``M -> T`` had its
    contribution reverted at match time and is excluded from balance
    reconstruction and from reports SOLELY because of that link's direction.
    Delete ``T`` and the FK erases the discriminator: ``M`` becomes
    byte-identical to an ordinary row, re-enters
    ``balance_contribution_filter`` (so reconstruction counts an amount that
    is not in ``accounts.balance``) AND ``reportable_transaction_filter`` (so
    budgets and reports are wrong too).

    THE FIX IS A STATE WRITE, NOT A REFUSAL. ``REJECTED`` is in
    ``_RECON_EXCLUDED_STATES``, which BOTH of those filters consult. One
    write moves the discriminator out of a column the FK erases and into one
    it cannot touch, at the instant of erasure. No migration, and the delete
    still succeeds -- refusing it would strand the user with a row they
    cannot remove.

    ``contributes_to_cached_balance(R, target)`` is the discriminator, not
    "is the link one-way": a RECIPROCAL partner is inside the balance and its
    own delete is already handled by the transfer cascade, so it must be left
    alone. Rows already in a reverted state are skipped -- their
    contribution is already out of both filters, and REJECTED is terminal, so
    rewriting SKIPPED to REJECTED would burn a state for nothing.

    TBD-664: it is ``plan_batch_settlement`` (the decision, pure) then
    ``apply_batch_settlement`` (the writes), so a preview can state what a
    delete will do. A delete path calls this function, or both halves on the
    same locked rows (only ``plan_transaction_delete`` / ``plan_bulk_delete`` /
    ``apply_transaction_delete`` and ``recurring_service.plan_pending_removal``
    do, so a preview can render the plan).

    Caller MUST have locked every row in ``locked_rows`` FOR UPDATE, in the
    same ascending-id query that locked the delete set. Mutates state in
    place and adjusts the owning ``ImportBatch`` counters; the caller owns
    the transaction scope.
    """
    return await apply_batch_settlement(
        db,
        org_id,
        plan_batch_settlement(org_id, locked_rows=locked_rows, deleted_ids=deleted_ids),
    )


@dataclass(frozen=True)
class TransactionDeletePlan:
    """What ``apply_transaction_delete`` will do to delete one transaction.

    ``rows`` is every row locked FOR UPDATE (the lock set); ``deleted`` the
    delete set (the row, plus its partner when the link is reciprocal);
    ``reverts`` the deleted rows whose amount comes back out of
    ``accounts.balance``; ``settlement`` the demotions and batch counters.
    """

    transaction_id: int
    rows: dict[int, Transaction]
    deleted: dict[int, Transaction]
    reverts: list[Transaction]
    settlement: BatchSettlementPlan


@dataclass(frozen=True)
class BulkDeletePlan:
    """What ``apply_transaction_delete`` writes for a bulk delete.

    ``requested`` is the deduped input; ``rows`` the lock set (a superset of
    ``deleted``: partners and inbound referrers ride the same ascending FOR
    UPDATE); ``deleted`` the delete set; ``reverts`` the settled rows whose
    amount comes back; ``settlement`` the demotions and batch counters;
    ``skipped_ids``/``skipped_adjustment_ids`` the reported leftovers.
    """

    requested: list[int]
    rows: dict[int, Transaction]
    deleted: dict[int, Transaction]
    reverts: list[Transaction]
    settlement: BatchSettlementPlan
    skipped_ids: list[int]
    skipped_adjustment_ids: list[int]


async def plan_transaction_delete(
    db: AsyncSession, org_id: int, transaction_id: int
) -> TransactionDeletePlan:
    """Lock and decide a single delete, writing nothing (TBD-664).

    Takes the locks ``delete_transaction`` takes, in the same order; the
    caller applies the plan in the same transaction or rolls back.
    """
    # Unlocked pre-read to discover any transfer pair, then acquire tx-row
    # locks in one FOR UPDATE query ordered by ascending id. This matches
    # the order update_transaction and bulk_delete_transactions use, so
    # concurrent deletes of opposite halves — or any delete racing a bulk
    # delete — can't lock the halves in opposite orders and deadlock.
    preview = await db.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id, Transaction.org_id == org_id
        )
    )
    if preview is None:
        raise NotFoundError("Transaction")

    # DELIBERATE (TBD-280, design §5 row 2 / §6.4): the LOCK set still pulls
    # ANY non-null link, not just reciprocal ones. Reciprocity cannot be
    # evaluated before the partner row has been read, and deciding it on the
    # UNLOCKED preview would reintroduce the TOCTOU window the lock exists to
    # close. A superset locked in ascending id order can never deadlock, so
    # over-locking is free. Do NOT prune the partner here -- the DELETE set is
    # narrowed below, on the locked rows. Neither this nor the preview
    # decision is test-killable without real concurrency; this comment is the
    # defence.
    #
    # TBD-294 folds the INBOUND-referrer probe into this SAME lock set, on
    # purpose. A second, separate ``FOR UPDATE`` would acquire in an order
    # ``update_transaction`` (which locks {row, its link target} sorted) can
    # take in reverse, and the two would deadlock. One query, one ascending
    # order. ``ix_transactions_linked`` covers the probe.
    #
    # ⚠ That claim is about the TRANSACTIONS table only. The demotion itself
    # DOES add an ``import_batches`` edge to this path's lock order, inverted
    # against ``reconcile_request``; see the accepted-edge note in
    # ``_settle_batch_counters_and_demote_orphans``. Do not read this paragraph as "no new lock
    # edge" -- an earlier revision did say that, and it was wrong.
    ids_to_lock = [transaction_id]
    if preview.linked_transaction_id is not None:
        ids_to_lock.append(preview.linked_transaction_id)
    # The probe covers BOTH ids, not just the requested one. A row may be
    # matched against a leg of a REAL transfer -- ``_apply_match`` Guard 1
    # calls that a supported flow and ``find_duplicate_of_linked_leg`` exists
    # to surface it -- so deleting either leg orphans a referrer of the OTHER
    # leg, which the transfer cascade is about to delete too.
    ids_to_lock.extend(
        (
            await db.scalars(
                select(Transaction.id).where(
                    Transaction.org_id == org_id,
                    Transaction.linked_transaction_id.in_(ids_to_lock),
                    Transaction.id.notin_(ids_to_lock),
                )
            )
        ).all()
    )
    ids_to_lock = sorted(set(ids_to_lock))

    # populate_existing=True refreshes the preview's ORM instances with the
    # locked DB state so we revert balances from the current row values, not
    # the pre-lock snapshot (status/account_id/amount may have just changed).
    locked = await db.execute(
        select(Transaction)
        .where(Transaction.id.in_(ids_to_lock), Transaction.org_id == org_id)
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = {r.id: r for r in locked.scalars().all()}
    tx = rows.get(transaction_id)
    if tx is None:
        # Raced with another delete between preview and lock.
        raise NotFoundError("Transaction")

    # Track E: same logic as update_transaction — manual balance
    # adjustment rows are immutable through the standard CRUD surface.
    # Bulk delete (separate path) skips them silently per the spec
    # rather than aborting the whole batch.
    if tx.is_manual_adjustment:
        raise ValidationError("Manual balance adjustments cannot be deleted")
    # TBD-755: deleting either half of a bind would drop the payment from the
    # books (TBD-294 rejects the referrer) or orphan the marker.
    if tx.bound_bank_tx_id is not None or tx.bind_prev_status is not None:
        raise ConflictError(
            "This transaction is bound to a bank row as a recurring payment. "
            "Unbind it first.",
            code="transaction_bound",
        )

    # TWO SEPARATE NAMES, on purpose (TBD-280). ``raw_partner`` is whatever
    # the link points at -- possibly an unrelated canonical row that
    # ``_apply_match`` matched this row against. ``pair_partner`` is the
    # partner only when the link is MUTUAL, i.e. a real transfer leg.
    #
    # Only ``pair_partner`` may drive the CASCADE. The balance predicate asks
    # a different question and needs the RAW link -- and it needs it PER ROW,
    # so ``to_revert`` below re-resolves each row's own partner out of
    # ``rows`` rather than reusing ``raw_partner``. ``raw_partner`` is
    # ``tx``'s partner and nobody else's; reusing it would gate the partner
    # leg's revert on ``tx``'s link. Collapsing the two names back into one
    # is exactly how this bug returns.
    raw_partner = (
        rows.get(tx.linked_transaction_id)
        if tx.linked_transaction_id is not None
        else None
    )
    pair_partner = raw_partner if is_reciprocal_pair(tx, raw_partner) else None

    # Id-keyed so a self-linked row (corrupt data containing exactly ONE row)
    # is deleted once, reverted once, and counted once.
    to_delete: dict[int, Transaction] = {tx.id: tx}
    if pair_partner is not None:
        to_delete[pair_partner.id] = pair_partner

    # TBD-293: the revert decision is PER ROW, keyed by id. The old code gated
    # BOTH legs' reverts on ``tx``'s status alone, which reverted a PENDING
    # partner's amount (never applied) when ``tx`` was SETTLED, and skipped a
    # SETTLED partner's amount (still applied) when ``tx`` was PENDING.
    #
    # The ``status == SETTLED`` conjunction is NOT optional:
    # ``contributes_to_cached_balance`` has no status term because the SQL has
    # none either. Without it, deleting an ordinary unlinked PENDING row
    # reverts an amount that was never applied.
    to_revert = [
        r
        for r in to_delete.values()
        if r.status == TransactionStatus.SETTLED
        and contributes_to_cached_balance(
            r,
            rows.get(r.linked_transaction_id)
            if r.linked_transaction_id is not None
            else None,
        )
    ]

    return TransactionDeletePlan(
        transaction_id=transaction_id,
        rows=rows,
        deleted=to_delete,
        reverts=to_revert,
        settlement=plan_batch_settlement(
            org_id, locked_rows=rows, deleted_ids=set(to_delete)
        ),
    )


async def apply_transaction_delete(
    db: AsyncSession, org_id: int, plan: TransactionDeletePlan | BulkDeletePlan
) -> list[int]:
    """Perform ``plan`` and commit. Returns the demoted ids."""
    to_revert, to_delete = plan.reverts, plan.deleted

    async with db.begin_nested():
        # Lock every affected account in ascending id order (deadlock-free),
        # then revert per row against its OWN account.
        accounts: dict[int, Account] = {}
        for aid in sorted({r.account_id for r in to_revert}):
            accounts[aid] = await get_account_for_update(db, aid, org_id)
        for r in to_revert:
            revert_balance(accounts[r.account_id], r.amount, r.type)

        # TBD-294: demote BEFORE the delete, so the discriminator has moved
        # into ``reconciliation_state`` by the time ON DELETE SET NULL erases
        # the link.
        demoted_ids = await apply_batch_settlement(db, org_id, plan.settlement)

        # The Transaction.linked_transaction relationship has post_update=True,
        # so SQLAlchemy emits the necessary UPDATEs to clear the self-referential
        # FK before the DELETEs and the flush won't trip on a topological cycle.
        for r in to_delete.values():
            await db.delete(r)

    await db.commit()
    return demoted_ids


async def delete_transaction(
    db: AsyncSession, org_id: int, transaction_id: int
) -> list[int]:
    """Delete one transaction (cascading to a RECIPROCAL partner only).

    Returns the ids of any rows demoted to REJECTED because the row they
    pointed at is being deleted (TBD-294). See ``_settle_batch_counters_and_demote_orphans``.
    It is ``plan_transaction_delete`` then ``apply_transaction_delete``.
    """
    plan = await plan_transaction_delete(db, org_id, transaction_id)
    return await apply_transaction_delete(db, org_id, plan)


async def plan_bulk_delete(
    db: AsyncSession, org_id: int, ids: list[int]
) -> BulkDeletePlan | None:
    """The read half of ``bulk_delete_transactions`` (TBD-820): locks the
    rows, refuses a bound row, and returns the plan the apply half writes.
    ``None`` when no requested row exists. Writes nothing, so a preview can
    state it."""
    # Dedupe input — caller may select both halves of a transfer
    requested = list(dict.fromkeys(ids))

    # Unlocked preview to collect the full set of ids, including any
    # transfer halves linked to the requested rows. Locking everything in
    # a single FOR UPDATE query ordered by ascending id keeps the lock
    # acquisition order strictly ascending across the whole set — same
    # pattern as delete_transaction — so two bulk deletes (or a bulk delete
    # racing a single delete) touching opposite halves of a transfer can't
    # lock them in opposite orders and deadlock.
    preview_result = await db.execute(
        select(Transaction).where(
            Transaction.id.in_(requested), Transaction.org_id == org_id
        )
    )
    preview = list(preview_result.scalars().all())
    all_ids_to_lock = {tx.id for tx in preview} | {
        tx.linked_transaction_id
        for tx in preview
        if tx.linked_transaction_id is not None
    }
    # TBD-294: inbound referrers join the SAME lock query -- see the note in
    # delete_transaction on why a second FOR UPDATE would deadlock.
    if all_ids_to_lock:
        all_ids_to_lock |= set(
            (
                await db.scalars(
                    select(Transaction.id).where(
                        Transaction.org_id == org_id,
                        Transaction.linked_transaction_id.in_(all_ids_to_lock),
                    )
                )
            ).all()
        )

    if not all_ids_to_lock:
        return None

    # populate_existing=True refreshes the preview's ORM instances with the
    # locked DB state — otherwise SQLAlchemy returns the identity-map copy
    # and we'd revert balances from stale status/account_id/amount values.
    result = await db.execute(
        select(Transaction)
        .where(Transaction.id.in_(all_ids_to_lock), Transaction.org_id == org_id)
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked_rows = {tx.id: tx for tx in result.scalars().all()}
    skipped_ids = [i for i in requested if i not in locked_rows]
    # TBD-755: refused whole, as ``delete_transaction`` refuses; a skip would
    # read as "already gone" on the transactions page.
    if any(
        r.bound_bank_tx_id is not None or r.bind_prev_status is not None
        for rid in requested
        if (r := locked_rows.get(rid)) is not None
    ):
        raise ConflictError(
            "Some selected transactions are bound to a bank row as a recurring "
            "payment. Unbind them first, or leave them out of the selection.",
            code="transaction_bound",
        )

    # THE LOCK SET IS NOT THE DELETE SET (TBD-280). ``locked_rows`` above is
    # deliberately a superset: it pulls every non-null link so reciprocity can
    # be evaluated on locked state. The DELETE set is the requested rows plus
    # the RECIPROCAL partners of requested rows -- the documented transfer
    # cascade survives, while a one-way reconcile match no longer drags its
    # canonical target to the grave.
    #
    # Keyed by id so a self-linked row appears once, not twice.
    #
    # Track E (architect override): manual balance adjustment rows are
    # immutable, but bulk delete skips them silently rather than aborting the
    # whole batch. Their IDs land in skipped_ids, and again in
    # skipped_adjustment_ids so the caller can say they were refused rather
    # than missing (TBD-491). That skip applies to REQUESTED rows only:
    # the cascaded partner is NOT adjustment-filtered, matching
    # ``delete_transaction``, which has no such filter either. An adjustment
    # can never BE a reciprocal partner anyway -- ``adjust_account_balance``
    # creates them unlinked and ``convert_and_create_leg`` refuses them -- so
    # a filter there would be dead code no test can kill, which is the same
    # ground on which §3.1 rejected the dead org/self clauses in the frozen
    # SQL filter.
    delete_set: dict[int, Transaction] = {}
    skipped_adjustments: list[int] = []
    for rid in requested:
        row = locked_rows.get(rid)
        if row is None:
            continue
        if row.is_manual_adjustment:
            skipped_adjustments.append(rid)
            continue
        delete_set[row.id] = row
        partner = (
            locked_rows.get(row.linked_transaction_id)
            if row.linked_transaction_id is not None
            else None
        )
        if is_reciprocal_pair(row, partner):
            delete_set[partner.id] = partner
    skipped_ids.extend(skipped_adjustments)

    # Per-row revert decision, same conjunction as delete_transaction. The
    # ``status == SETTLED`` term is NOT optional: contributes_to_cached_balance
    # has no status term because the SQL has none either.
    to_revert = [
        r
        for r in delete_set.values()
        if r.status == TransactionStatus.SETTLED
        and contributes_to_cached_balance(
            r,
            locked_rows.get(r.linked_transaction_id)
            if r.linked_transaction_id is not None
            else None,
        )
    ]

    return BulkDeletePlan(
        requested=requested,
        rows=locked_rows,
        deleted=delete_set,
        reverts=to_revert,
        # A batch that contains BOTH M and T demotes nothing -- M is in
        # ``deleted_ids`` and skipped by the helper's first clause.
        settlement=plan_batch_settlement(
            org_id, locked_rows=locked_rows, deleted_ids=set(delete_set)
        ),
        skipped_ids=skipped_ids,
        skipped_adjustment_ids=skipped_adjustments,
    )


async def bulk_delete_transactions(
    db: AsyncSession, org_id: int, ids: list[int]
) -> tuple[int, list[int], list[int], list[int]]:
    """Delete multiple transactions in one atomic commit.

    Returns (deleted_count, skipped_ids, demoted_ids, skipped_adjustment_ids)
    -- the third element is TBD-294's match-orphan demotion, see
    ``_settle_batch_counters_and_demote_orphans``. ``skipped_ids`` is every
    requested id that was not deleted; ``skipped_adjustment_ids`` is the
    subset refused because it is a manual balance adjustment (TBD-491), so
    the rest of ``skipped_ids`` is rows that are not there.
    Cross-org IDs are silently
    skipped. TRANSFER-pair halves cascade: deleting one half also deletes
    the linked half -- but only when the link is MUTUAL (TBD-280). A one-way
    link is a reconcile match, not a transfer, and its target is an unrelated
    canonical row that must survive. Balance reverts applied per transaction
    for settled rows under SELECT FOR UPDATE locks acquired in sorted-ID
    order to prevent lost updates and deadlocks.
    """
    if not ids:
        return (0, [], [], [])

    plan = await plan_bulk_delete(db, org_id, ids)
    if plan is None:
        return (0, list(dict.fromkeys(ids)), [], [])

    demoted_ids = await apply_transaction_delete(db, org_id, plan)
    return (len(plan.deleted), plan.skipped_ids, demoted_ids, plan.skipped_adjustment_ids)


@dataclass(frozen=True)
class BulkRowPlan:
    """What a bulk update sends to ``update_transaction`` for one row."""

    update: dict
    notes: list[str]  # requested fields this row does not take, and why
    skip: str | None = None  # the row takes nothing


def plan_bulk_row(
    row: Transaction,
    linked_row: Transaction | None,
    *,
    category_id: int | None,
    status: str | None,
    account_id: int | None,
    date: datetime.date | None,
    settled_date: datetime.date | None,
    moved_with_partner: bool = False,
) -> BulkRowPlan:
    """Decide which requested fields ``row`` takes. Reads and writes nothing,
    so the agent's preview (TBD-671) shares it with the update itself.

    ``moved_with_partner``: the other leg, earlier in the batch, already moved
    this leg's settlement date.
    """
    is_transfer = is_reciprocal_pair(row, linked_row)
    update_kwargs: dict = {}
    row_notes: list[str] = []
    if category_id is not None:
        update_kwargs["category_id"] = category_id
    if status is not None:
        if is_transfer:
            row_notes.append("status not applied to transfers")
        else:
            update_kwargs["status"] = status
    if account_id is not None:
        if is_transfer:
            row_notes.append("account not applied to transfers")
        else:
            update_kwargs["account_id"] = account_id
    # TBD-763: the row's status once this update lands. Transfer legs
    # never take ``status`` (above), so theirs stays what it is.
    settles = (
        TransactionStatus(update_kwargs["status"])
        if "status" in update_kwargs
        else row.status
    ) == TransactionStatus.SETTLED
    takes_settled_date = (
        settled_date is not None and not is_transfer and settles
    )
    # The date is decided FIRST: whether this row keeps its date decides
    # whether the batch's settled_date can still land on it.
    if date is not None:
        if is_transfer:
            row_notes.append("date not applied to transfers")
        elif row.recurring_id is not None:
            row_notes.append("date not applied to recurring occurrences")
        elif (
            not takes_settled_date
            and settles
            and row.status == TransactionStatus.SETTLED
            and row.settled_date is not None
            and date > row.settled_date
        ):
            row_notes.append(
                f"date not applied: settled on {row.settled_date.isoformat()}; "
                "set the settlement date too"
            )
        else:
            update_kwargs["date"] = date
    if settled_date is not None:
        # TBD-791: a row that stays pending takes it as its expected
        # settlement. A transfer leg only while both legs are pending:
        # update_transaction then moves the partner with it.
        stays_pending = not settles and row.status == TransactionStatus.PENDING
        if is_transfer and not stays_pending:
            row_notes.append("settlement date not applied to transfers")
        elif is_transfer and linked_row.status != TransactionStatus.PENDING:
            row_notes.append(
                "settlement date not applied: the other leg of this transfer "
                "is settled"
            )
        elif not settles and not stays_pending:
            row_notes.append(
                "settlement date not applied to rows being set to pending"
            )
        elif is_transfer and moved_with_partner:
            # Its leg earlier in this batch already moved it; not a second
            # update.
            row_notes.append(
                "settlement date already moved with the other leg of this "
                "transfer"
            )
        elif (
            (date is not None or stays_pending)
            and "date" not in update_kwargs
            and settled_date < row.date
        ):
            # Before the date this row keeps (chosen for a new date it
            # does not take, or a pending row's own date): it would fail
            # the ordering check and take the rest of the row down with
            # it. Drop it so category/status/... still land.
            row_notes.append(
                "settlement date not applied: before the unchanged date "
                f"{row.date.isoformat()}"
            )
        elif is_transfer and settled_date < linked_row.date:
            # TBD-791: update_transaction refuses it for the partner.
            row_notes.append(
                "settlement date not applied: before the other leg's date "
                f"{linked_row.date.isoformat()}"
            )
        else:
            update_kwargs["settled_date"] = settled_date
    if "date" in update_kwargs and "settled_date" not in update_kwargs:
        if settles and row.status != TransactionStatus.SETTLED:
            # Being settled here stamps today at the latest; a new
            # date after today would fail the ordering check with a reason
            # naming neither field the user touched. Skip with this one.
            if date > datetime.date.today():
                return BulkRowPlan(
                    update_kwargs, row_notes,
                    skip="date is after today's settlement; set the settlement date too",
                )
        elif (
            not settles
            and row.status == TransactionStatus.PENDING
            and row.settled_date is not None
        ):
            # A row that stays pending keeps its expected-settlement gap
            # (the TBD-756 series rule); without it a date moved past the
            # expectation fails the ordering check and the row is skipped.
            update_kwargs["settled_date"] = row.settled_date + (
                date - row.date
            )
    return BulkRowPlan(update_kwargs, row_notes)


async def bulk_update_transactions(
    db: AsyncSession,
    org_id: int,
    ids: list[int],
    *,
    category_id: int | None = None,
    status: str | None = None,
    account_id: int | None = None,
    tags: list[str] | None = None,
    date: datetime.date | None = None,
    settled_date: datetime.date | None = None,
    actor_user_id: int,
) -> tuple[int, list[tuple[int, str]], list[tuple[int, str]]]:
    """Apply an optional set of field updates to many transactions.

    Per-row partial success: a row that successfully applies at least one field
    counts as updated; a row that can apply nothing is returned in ``skipped``
    with a human reason. Transfer legs only accept ``category_id`` (which
    cascades to the partner via update_transaction); ``status``/``account_id``/
    ``tags``/``date`` are skipped for them (``settled_date`` too, unless both
    legs are pending, TBD-791). Reuses
    update_transaction for all balance, transfer-guard, and partner-cascade
    logic (it commits per row, so this is naturally partial-success).

    TBD-763: ``date`` and ``settled_date`` SET a date (no shift) and travel in
    the SAME ``TransactionUpdate`` as category/status/account, so a row stays
    all-or-nothing: if that update fails (e.g. settled_date before date) the
    row is skipped with the reason and none of those fields land on it.

    - ``date`` is not applied to recurring occurrences (several rows of one
      series on one date alias the ``(recurring_id, date)`` identity) nor to
      transfer legs (the partner is not mirrored). A PENDING row keeps its
      expected-settlement gap, the rule the TBD-756 series move uses. A SETTLED
      row whose new date would pass its settled_date keeps its date unless the
      batch sets settled_date too: it is never auto-shifted, that would move
      its cash period silently.
    - ``settled_date`` applies to rows that are SETTLED, or are being
      settled in this batch (they settle on that date instead of the default), and
      (TBD-791) to rows that stay PENDING, as their expected settlement; the
      row stays pending and no balance moves. Not to a row being set to
      pending. A transfer leg takes it only while both legs are pending
      (``update_transaction`` moves the partner too). On a row that keeps
      its date (the skips above) a settled_date before that date is dropped
      with a note, so the row's other fields still land.
    - A row settled in this batch onto a date after today without a
      settled_date is skipped with that reason (``default_settled_date`` never
      settles after today).

    Returns (updated_count, skipped, notes): skipped is a list of (id, reason)
    for rows where nothing applied; notes is a list of (id, note) for rows
    that were updated but left a requested field unapplied.
    """
    from app.services.tag_service import set_transaction_tags

    requested = list(dict.fromkeys(ids))
    updated = 0
    skipped: list[tuple[int, str]] = []
    notes: list[tuple[int, str]] = []
    # TBD-791: transfer legs whose settled_date a partner's update moved.
    moved_with_partner: set[int] = set()

    def _reason(exc: Exception) -> str:
        return getattr(exc, "detail", None) or str(exc)

    for tx_id in requested:
        row = await db.scalar(
            select(Transaction)
            .options(selectinload(Transaction.tags))
            .where(Transaction.id == tx_id, Transaction.org_id == org_id)
        )
        if row is None:
            skipped.append((tx_id, "Transaction not found"))
            continue
        if row.is_manual_adjustment:
            skipped.append((tx_id, "Manual balance adjustments cannot be edited"))
            continue

        # TBD-292: mutuality, never non-nullness. A reconcile-matched row
        # carries a ONE-WAY ``linked_transaction_id``; treating it as a
        # transfer silently dropped status / account / tags from the batch
        # and told the user "not applied to transfers", which is false on
        # both counts. Same discriminator the single-row edit path uses.
        linked_row = (
            await db.scalar(
                select(Transaction).where(
                    Transaction.id == row.linked_transaction_id,
                    Transaction.org_id == org_id,
                )
            )
            if row.linked_transaction_id is not None
            else None
        )
        is_transfer = is_reciprocal_pair(row, linked_row)
        # ⚠ Yes, this is one SELECT per row, on a path capped at 500. It is NOT
        # replaced by a single ``IN (...)`` prefetch, deliberately:
        # ``update_transaction`` COMMITS PER ROW, and it cascades a category
        # change to the reciprocal partner. A partner prefetched before the
        # loop is therefore stale for every row after the first that touched
        # it, and reciprocity would be decided on pre-batch state. The per-row
        # read is what makes each iteration observe the state the previous
        # iteration committed. Batch it only together with making this path
        # transactional, which it is not.
        existing_tag_names = [t.name for t in row.tags]  # capture before commits
        applied = False

        # 1) category / status / account / dates through update_transaction
        plan = plan_bulk_row(
            row, linked_row, category_id=category_id, status=status, account_id=account_id,
            date=date, settled_date=settled_date, moved_with_partner=tx_id in moved_with_partner,
        )
        update_kwargs, row_notes = plan.update, plan.notes
        if plan.skip is not None:
            skipped.append((tx_id, "; ".join([plan.skip, *row_notes])))
            continue
        if update_kwargs:
            try:
                await update_transaction(
                    db, org_id, tx_id, TransactionUpdate(**update_kwargs)
                )
                applied = True
                if is_transfer and "settled_date" in update_kwargs:
                    moved_with_partner.add(linked_row.id)
            except (
                ValidationError,
                ConflictError,
                NotFoundError,
                IntegrityError,
            ) as exc:
                # Degrade a single bad row to a skip (and clear any half-open
                # transaction) rather than aborting the whole batch — parity
                # with the tags branch below.
                await db.rollback()
                # Keep what the row would not have taken anyway in the reason.
                skipped.append((tx_id, "; ".join([_reason(exc), *row_notes])))
                continue

        # 2) tags MERGE (regular rows only)
        if tags:
            if is_transfer:
                row_notes.append("tags not applied to transfers")
            else:
                merged = list(dict.fromkeys([*existing_tag_names, *tags]))
                try:
                    await set_transaction_tags(
                        db,
                        org_id=org_id,
                        transaction_id=tx_id,
                        tag_names=merged,
                        created_by_user_id=actor_user_id,
                    )
                    await db.commit()
                    applied = True
                except (
                    ValidationError,
                    ConflictError,
                    NotFoundError,
                    IntegrityError,
                ) as exc:
                    # Degrade a tag failure (incl. a tag-name unique-constraint
                    # race) to a per-row skip rather than aborting the whole
                    # batch. The field updates this row already committed via
                    # update_transaction are preserved.
                    await db.rollback()
                    if applied:
                        row_notes.append(f"tags not applied ({_reason(exc)})")
                    else:
                        skipped.append(
                            (tx_id, "; ".join([f"Tags: {_reason(exc)}", *row_notes]))
                        )
                        continue

        if applied:
            updated += 1
            # TBD-763: a field this row did not take is reported, not dropped.
            if row_notes:
                notes.append((tx_id, "; ".join(row_notes)))
        else:
            # Nothing applied — every requested field was one this row does
            # not take (a transfer leg's status/account/tags/dates, a
            # recurring occurrence's date, the settled_date of a row being set
            # to pending...).
            reason = (
                "; ".join(row_notes)
                if row_notes
                else "No applicable changes for this row"
            )
            skipped.append((tx_id, reason))

    return updated, skipped, notes


async def _link_pair(
    db: AsyncSession,
    *,
    expense_tx: Transaction,
    income_tx: Transaction,
    recategorize: bool = True,
    transfer_category_id: int | None = None,
) -> tuple[Transaction, Transaction]:
    """Validate transfer-pair invariants and link the rows bidirectionally.

    Caller MUST hold FOR UPDATE locks on both rows (and any accounts whose
    balances are about to mutate) in sorted-ID order. Caller owns transaction
    scope (db.begin_nested / commit) — _link_pair flushes only.

    Re-validates ALL invariants from spec §1.6 after applying mutations. Raises
    ValidationError naming the violated invariant.

    The currency invariant requires that both rows' Account relationships are
    loaded before calling. Caller is responsible for ensuring the relationship
    is populated (typically via a select(Transaction).options(selectinload(...))
    or by passing rows that were just queried with `_load_opts()`).
    """
    # Track E: manual balance adjustments are synthetic deltas, not real
    # money movements. Reject either leg before any other invariant so a
    # bypass via /transactions/pair or convert-to-transfer with
    # pair_with_transaction_id cannot recategorize an adjustment as a
    # transfer or link it to a real row (linking would expose the
    # adjustment to indirect mutation through partner edits / unpair).
    # convert_and_create_leg also guards the source row directly; this is
    # the chokepoint that catches every other path.
    if expense_tx.is_manual_adjustment or income_tx.is_manual_adjustment:
        raise ValidationError(
            "Manual balance adjustments cannot be paired as transfer legs"
        )
    # TBD-807: a bound occurrence is settled by its bank row (and a bound bank
    # row carries that settlement); pairing either would let the bank row be
    # matched again and count the payment twice. Unbind first.
    if any(
        leg.bound_bank_tx_id is not None or leg.bind_prev_status is not None
        for leg in (expense_tx, income_tx)
    ):
        raise ConflictError(
            "This transaction is bound to a bank row as a recurring payment. "
            "Unbind it first.",
            code="transaction_bound",
        )
    if expense_tx.org_id != income_tx.org_id:
        raise ValidationError("Transfer legs must belong to the same org")
    if expense_tx.type != TransactionType.EXPENSE:
        raise ValidationError("Expense leg must have type=EXPENSE")
    if income_tx.type != TransactionType.INCOME:
        raise ValidationError("Income leg must have type=INCOME")
    if expense_tx.account_id == income_tx.account_id:
        raise ValidationError("Transfer legs must be on different accounts")
    if abs(expense_tx.amount) != abs(income_tx.amount):
        raise ValidationError("Transfer legs must have equal absolute amounts")
    # Invariant 7 (strict): neither row may already be linked before pairing.
    # _link_pair is the single creator of linked_transaction_id and refuses to
    # operate on rows that already carry one, even self-referentially. Callers
    # that need to re-link an existing pair must unpair it first via
    # unpair_transactions.
    if expense_tx.linked_transaction_id is not None:
        raise ValidationError("Expense leg is already linked")
    if income_tx.linked_transaction_id is not None:
        raise ValidationError("Income leg is already linked")
    # Currency check. Requires .account relationship to be loaded.
    expense_account = expense_tx.__dict__.get("account")
    income_account = income_tx.__dict__.get("account")
    if expense_account is not None and income_account is not None:
        if normalise_currency(expense_account.currency) != normalise_currency(income_account.currency):
            raise ValidationError("Transfer legs must have the same currency")
    # If account relationship is not loaded, fall back to a query
    else:
        result = await db.execute(
            select(Account.id, Account.currency).where(
                Account.id.in_([expense_tx.account_id, income_tx.account_id]),
                Account.org_id == expense_tx.org_id,
            )
        )
        currencies = {row.id: normalise_currency(row.currency) for row in result.all()}
        if currencies.get(expense_tx.account_id) != currencies.get(income_tx.account_id):
            raise ValidationError("Transfer legs must have the same currency")

    # Recategorize if requested
    if recategorize:
        cat_id = transfer_category_id
        if cat_id is None:
            cat_id = await db.scalar(
                select(Category.id).where(
                    Category.slug == "transfer", Category.org_id == expense_tx.org_id
                )
            )
            if cat_id is None:
                new_cat = Category(
                    org_id=expense_tx.org_id, name="Transfer", slug="transfer",
                    description="Internal transfers between accounts",
                    type=CategoryType.BOTH, is_system=True,
                )
                db.add(new_cat)
                await db.flush()
                cat_id = new_cat.id
        else:
            # Both legs share one category, anything other than BOTH would
            # leave the opposite leg with a one-sided category that fails
            # the (type, category) compatibility guard.
            await validate_transfer_category(db, cat_id, expense_tx.org_id)
        expense_tx.category_id = cat_id
        income_tx.category_id = cat_id

    # Link bidirectionally
    expense_tx.linked_transaction_id = income_tx.id
    income_tx.linked_transaction_id = expense_tx.id
    await db.flush()
    return expense_tx, income_tx


async def find_match_candidates(
    db: AsyncSession,
    org_id: int,
    *,
    source_type: TransactionType,
    amount: Decimal,
    account_id_excluded: int,
    date: datetime.date,
    currency: str,
) -> list[Transaction]:
    """Returns un-linked, settled, non-recurring rows on different accounts in
    the same org with same `currency`, type == opposite(source_type),
    abs(amount) == amount, date within ±3 days.

    Caller passes ``source_type``; helper computes opposite internally. Never
    call this with an already-flipped type.

    Ordered by abs(date_diff) ASC, id ASC. Capped at 25 candidates AFTER
    Python sort (no SQL LIMIT — without ORDER BY in SQL, LIMIT could exclude
    the closest candidate).
    """
    target_type = (
        TransactionType.INCOME if source_type == TransactionType.EXPENSE else TransactionType.EXPENSE
    )
    window_start = date - datetime.timedelta(days=3)
    window_end = date + datetime.timedelta(days=3)

    q = (
        select(Transaction)
        .options(*_load_opts())
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.org_id == org_id,
            Transaction.account_id != account_id_excluded,
            Transaction.type == target_type,
            Transaction.amount == amount,
            Transaction.status == TransactionStatus.SETTLED,
            Transaction.linked_transaction_id.is_(None),
            Transaction.recurring_id.is_(None),
            # Track E: manual balance adjustments are not real money
            # movements, so they must not surface as transfer-pair
            # candidates (a $100 income adjustment on account A and a
            # $100 expense on account B would otherwise look pairable).
            Transaction.is_manual_adjustment.is_(False),
            Transaction.date >= window_start,
            Transaction.date <= window_end,
            account_currency_matches(currency),  # TBD-798
        )
        # NOTE: no SQL .limit() — the ±3-day window + strict filter set keeps
        # the result set naturally tiny. Sort in Python, then slice.
    )
    result = await db.execute(q)
    rows = list(result.scalars().all())
    rows.sort(key=lambda r: (abs((r.date - date).days), r.id))
    return rows[:25]  # defensive cap AFTER sorting


async def find_duplicate_of_linked_leg(
    db: AsyncSession,
    org_id: int,
    *,
    account_id: int,
    amount: Decimal,
    type: TransactionType,
    date: datetime.date,
    currency: str,
) -> list[Transaction]:
    """Returns up to 10 already-linked rows on the SAME account that match the
    CSV row's (type, amount, currency) within ±3 days. Used by import preview
    to flag bank rows that duplicate a synthetic leg created via Op-3.

    Ordered by abs(date_diff) ASC, id ASC. Capped at 10 AFTER Python sort
    (no SQL LIMIT — without ORDER BY in SQL, LIMIT could exclude the
    closest candidate).
    """
    window_start = date - datetime.timedelta(days=3)
    window_end = date + datetime.timedelta(days=3)

    q = (
        select(Transaction)
        .options(*_load_opts())
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.org_id == org_id,
            Transaction.account_id == account_id,
            Transaction.type == type,
            Transaction.amount == amount,
            Transaction.linked_transaction_id.is_not(None),
            # Track E: defensive — adjustment rows can never be linked
            # (they're created with linked_transaction_id=None and
            # convert_and_create_leg refuses to convert them), so this
            # filter is an invariant assertion. Kept explicit so a
            # future regression that lets adjustments slip into a pair
            # cannot surface them in the duplicate-detection UI.
            Transaction.is_manual_adjustment.is_(False),
            Transaction.date >= window_start,
            Transaction.date <= window_end,
            account_currency_matches(currency),  # TBD-798
        )
        # NOTE: no SQL .limit() — see find_match_candidates for rationale.
    )
    result = await db.execute(q)
    rows = list(result.scalars().all())
    rows.sort(key=lambda r: (abs((r.date - date).days), r.id))
    return rows[:10]  # defensive cap AFTER sorting


# ── Batched detectors (TBD-736) ─────────────────────────────────────────────
#
# The import preview used to call ``find_duplicate_of_linked_leg`` and
# ``find_match_candidates`` once per parsed row. The batch variants below run
# ONE query per detector for a whole file: every filter that is the same for
# all rows stays in SQL, and the per-row part (type, amount, ±3-day window) is
# widened to the union of the rows (``type IN``, ``amount IN``, the file's date
# range padded by the window) and then applied per row in Python with the same
# ordering and cap. The result for each key is exactly what the per-row call
# returns for it.

DetectorKey = tuple[TransactionType, Decimal, datetime.date]

_DETECTOR_WINDOW = datetime.timedelta(days=3)


def _per_row_slice(
    fetched: list[Transaction],
    keys: set[DetectorKey],
    *,
    type_for: Callable[[TransactionType], TransactionType],
    cap: int,
) -> dict[DetectorKey, list[Transaction]]:
    """Split one widened result set into the per-row answers.

    ``type_for(key_type)`` maps a key's type to the transaction type the
    per-row query filters on (identity for duplicates, the opposite type for
    transfer candidates).
    """
    by_type_amount: dict[tuple[TransactionType, Decimal], list[Transaction]] = {}
    for tx in fetched:
        by_type_amount.setdefault((tx.type, tx.amount), []).append(tx)
    out: dict[DetectorKey, list[Transaction]] = {}
    for key in keys:
        key_type, amount, date = key
        rows = [
            tx for tx in by_type_amount.get((type_for(key_type), amount), [])
            if date - _DETECTOR_WINDOW <= tx.date <= date + _DETECTOR_WINDOW
        ]
        rows.sort(key=lambda r: (abs((r.date - date).days), r.id))
        out[key] = rows[:cap]
    return out


async def find_duplicate_of_linked_leg_batch(
    db: AsyncSession,
    org_id: int,
    *,
    account_id: int,
    currency: str,
    keys: set[DetectorKey],
) -> dict[DetectorKey, list[Transaction]]:
    """``find_duplicate_of_linked_leg`` for many ``(type, amount, date)`` keys.

    Same filters, ordering and cap of 10 per key, in one query (plus the
    eager loads) however many keys there are.
    """
    if not keys:
        return {}
    q = (
        select(Transaction)
        .options(*_load_opts())
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.org_id == org_id,
            Transaction.account_id == account_id,
            Transaction.type.in_({k[0] for k in keys}),
            Transaction.amount.in_({k[1] for k in keys}),
            Transaction.linked_transaction_id.is_not(None),
            Transaction.is_manual_adjustment.is_(False),
            Transaction.date >= min(k[2] for k in keys) - _DETECTOR_WINDOW,
            Transaction.date <= max(k[2] for k in keys) + _DETECTOR_WINDOW,
            account_currency_matches(currency),  # TBD-798
        )
    )
    fetched = list((await db.execute(q)).scalars().all())
    return _per_row_slice(fetched, keys, type_for=lambda t: t, cap=10)


async def find_match_candidates_batch(
    db: AsyncSession,
    org_id: int,
    *,
    account_id_excluded: int,
    currency: str,
    keys: set[DetectorKey],
) -> dict[DetectorKey, list[Transaction]]:
    """``find_match_candidates`` for many ``(source_type, amount, date)`` keys.

    Same filters, ordering and cap of 25 per key, in one query (plus the
    eager loads) however many keys there are. As with the per-row helper,
    each key carries the SOURCE type; the opposite type is matched.
    """
    if not keys:
        return {}

    def opposite(t: TransactionType) -> TransactionType:
        return (
            TransactionType.INCOME if t == TransactionType.EXPENSE
            else TransactionType.EXPENSE
        )

    q = (
        select(Transaction)
        .options(*_load_opts())
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.org_id == org_id,
            Transaction.account_id != account_id_excluded,
            Transaction.type.in_({opposite(k[0]) for k in keys}),
            Transaction.amount.in_({k[1] for k in keys}),
            Transaction.status == TransactionStatus.SETTLED,
            Transaction.linked_transaction_id.is_(None),
            Transaction.recurring_id.is_(None),
            Transaction.is_manual_adjustment.is_(False),
            Transaction.date >= min(k[2] for k in keys) - _DETECTOR_WINDOW,
            Transaction.date <= max(k[2] for k in keys) + _DETECTOR_WINDOW,
            account_currency_matches(currency),  # TBD-798
        )
    )
    fetched = list((await db.execute(q)).scalars().all())
    return _per_row_slice(fetched, keys, type_for=opposite, cap=25)


async def pair_existing_transactions(
    db: AsyncSession,
    org_id: int,
    expense_tx_id: int,
    income_tx_id: int,
    *,
    recategorize: bool = True,
    transfer_category_id: int | None = None,
) -> tuple[Transaction, Transaction]:
    """Link two existing un-linked rows as a transfer pair.

    Owns transaction scope. Locks both rows in sorted-ID order via SELECT FOR
    UPDATE, validates via _link_pair, links bidirectionally, optionally
    recategorizes both legs to the system Transfer category. Moves no balance:
    each row keeps whatever contribution it already had.

    ⚠ TBD-308: that is deliberately NOT the same claim as "both rows have a
    correct per-leg contribution", which is what this docstring used to say and
    which is FALSE. A row in SKIPPED / REJECTED had its amount reverted out of
    ``accounts.balance`` at the state transition, and pairing it is PERMITTED
    ON PURPOSE: those states are terminal, so refusing the pair would strand a
    mis-skipped row with delete as its only exit (the closed loop TBD-295
    documents, and the same ground on which ``_settle_batch_counters_and_demote_orphans`` refused a
    guard). The resulting reciprocal-plus-reverted row is safe because
    ``update_transaction``'s arms 4b/4f are gated on
    ``contributes_to_cached_balance`` and the state clause keeps the leg out of
    the reconstruction. Do not add a ``reconciliation_state`` guard here
    without reading that fence first.

    Raises ValidationError on identical IDs or invariant violations,
    NotFoundError if either row is missing in this org.
    """
    if expense_tx_id == income_tx_id:
        raise ValidationError("Expense and income IDs must differ")

    ids_sorted = sorted([expense_tx_id, income_tx_id])
    locked = await db.execute(
        select(Transaction)
        .options(*_load_opts())
        .where(Transaction.id.in_(ids_sorted), Transaction.org_id == org_id)
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = list(locked.scalars().all())
    if len(rows) != 2:
        raise NotFoundError("Transaction")
    rows_by_id = {r.id: r for r in rows}
    expense_tx = rows_by_id[expense_tx_id]
    income_tx = rows_by_id[income_tx_id]

    async with db.begin_nested():
        await _link_pair(
            db,
            expense_tx=expense_tx,
            income_tx=income_tx,
            recategorize=recategorize,
            transfer_category_id=transfer_category_id,
        )
    await db.commit()

    logger.info(
        "transfers.linked",
        extra={
            "org_id": org_id,
            "expense_id": expense_tx.id,
            "income_id": income_tx.id,
            "source": "bulk_link",
            "recategorized": recategorize,
        },
    )
    return expense_tx, income_tx


async def convert_and_create_leg(
    db: AsyncSession,
    org_id: int,
    source_tx_id: int,
    *,
    destination_account_id: int,
    recategorize: bool = True,
    transfer_category_id: int | None = None,
) -> tuple[Transaction, Transaction]:
    """Convert an un-linked source row into a transfer leg by creating the
    matching partner leg on the destination account, then linking the pair.

    Owns transaction scope. See pair_existing_transactions for the locking
    discipline. Source may be SETTLED or PENDING; partner mirrors source
    status. Same-currency only.

    Lock order: source transaction FIRST, then accounts (sorted-ID). This
    matches update_transaction's order (tx then accounts) so concurrent
    operations on overlapping (transaction, account) pairs cannot deadlock.
    """
    # 1. Pre-read source transaction (no lock) only to collect IDs needed for
    # subsequent lock acquisition + early existence check.
    source_pre = await db.scalar(
        select(Transaction).where(
            Transaction.id == source_tx_id, Transaction.org_id == org_id
        )
    )
    if source_pre is None:
        raise NotFoundError("Transaction")
    pre_account_id = source_pre.account_id
    pre_linked = source_pre.linked_transaction_id
    pre_recurring = source_pre.recurring_id

    # 2. Pre-validate destination account + early invariants on the unlocked
    # read. These will be re-checked under the lock to defeat races.
    if pre_linked is not None:
        raise ValidationError("Source row is already a transfer leg")
    if pre_recurring is not None:
        raise ValidationError("Recurring rows cannot be converted to transfer legs")
    # Track E: manual adjustment rows are read-only synthetic deltas and
    # must never become a transfer leg. The find_* filters above keep them
    # out of candidate lists; this guard catches a direct API call.
    if source_pre.is_manual_adjustment:
        raise ValidationError(
            "Cannot convert a manual balance adjustment to a transfer leg"
        )
    # BE-17: a SKIPPED / REJECTED row's amount was already reverted out of
    # its account, so a NEW partner leg would move the destination balance
    # with no matching outflow while both legs sit outside every report
    # (the TBD-385 invariant). Pairing with an EXISTING row stays allowed:
    # it moves no money (see pair_existing_transactions).
    if source_pre.reconciliation_state in REVERTED_RECONCILIATION_STATES:
        raise ValidationError(
            "This row was skipped or rejected in import review, so it is not "
            "part of the account balance. Pair it with the matching existing "
            "transaction on the other account instead of creating a new one."
        )
    if pre_account_id == destination_account_id:
        raise ValidationError("Source and destination accounts must differ")

    src_account_pre = await db.scalar(
        select(Account).where(Account.id == pre_account_id, Account.org_id == org_id)
    )
    dst_account_pre = await db.scalar(
        select(Account).where(Account.id == destination_account_id, Account.org_id == org_id)
    )
    if dst_account_pre is None:
        raise NotFoundError("Account")
    if normalise_currency(src_account_pre.currency) != normalise_currency(dst_account_pre.currency):
        raise ValidationError("Source and destination accounts must have the same currency")

    # 3. Lock the source transaction FIRST (before accounts) to match the
    # lock-acquisition order used by update_transaction. Refresh with eager
    # relationships so downstream code sees the locked row state.
    locked = await db.execute(
        select(Transaction)
        .options(*_load_opts())
        .where(Transaction.id == source_tx_id, Transaction.org_id == org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    source = locked.scalar_one_or_none()
    if source is None:
        # Row vanished between pre-read and FOR UPDATE.
        raise ConflictError("Source row state changed; refresh and retry")

    # 4. Re-validate locked source state. If anything changed since the
    # unlocked read, abort with ConflictError so the caller can refresh.
    if source.linked_transaction_id is not None:
        raise ConflictError("Source row state changed; refresh and retry")
    if source.recurring_id is not None:
        raise ConflictError("Source row state changed; refresh and retry")
    if source.account_id == destination_account_id:
        raise ConflictError("Source row state changed; refresh and retry")
    if source.reconciliation_state in REVERTED_RECONCILIATION_STATES:
        raise ConflictError("Source row state changed; refresh and retry")

    # 5. Lock both accounts in sorted-ID order using the locked source's
    # account_id (paranoia: in case it differs from the pre-read).
    first_id, second_id = sorted([source.account_id, destination_account_id])
    first_acct = await get_account_for_update(db, first_id, org_id)
    second_acct = await get_account_for_update(db, second_id, org_id)
    src_locked = first_acct if source.account_id == first_id else second_acct
    dst_locked = first_acct if destination_account_id == first_id else second_acct

    # 6. Re-validate currency on the locked accounts.
    if normalise_currency(src_locked.currency) != normalise_currency(dst_locked.currency):
        raise ConflictError("Account currencies changed; refresh and retry")

    # Determine partner type by mirroring source.
    partner_type = (
        TransactionType.INCOME if source.type == TransactionType.EXPENSE
        else TransactionType.EXPENSE
    )

    async with db.begin_nested():
        partner = Transaction(
            org_id=org_id,
            account_id=destination_account_id,
            category_id=source.category_id,
            description=source.description,
            amount=source.amount,
            type=partner_type,
            status=source.status,
            date=source.date,
            settled_date=source.settled_date,
            is_imported=False,
            # Track E: defensive — only adjust_account_balance() should
            # ever set this True. Be explicit here so a future copy-paste
            # of this constructor doesn't accidentally inherit the model
            # default and silently mark a transfer leg as an adjustment.
            is_manual_adjustment=False,
        )
        db.add(partner)
        await db.flush()

        # Apply balance to destination only when SETTLED.
        if partner.status == TransactionStatus.SETTLED:
            apply_balance(dst_locked, partner.amount, partner_type)

        # Determine which leg is expense vs income for _link_pair.
        if source.type == TransactionType.EXPENSE:
            expense_tx, income_tx = source, partner
        else:
            expense_tx, income_tx = partner, source

        # Re-fetch partner with .account loaded so _link_pair's currency check
        # uses the eager path. Source already has it from _load_opts above.
        await db.refresh(partner, attribute_names=["account"])

        await _link_pair(
            db,
            expense_tx=expense_tx,
            income_tx=income_tx,
            recategorize=recategorize,
            transfer_category_id=transfer_category_id,
        )
    await db.commit()

    logger.info(
        "transfers.linked",
        extra={
            "org_id": org_id,
            "expense_id": expense_tx.id,
            "income_id": income_tx.id,
            "source": "convert_create",
            "recategorized": recategorize,
        },
    )
    return expense_tx, income_tx


async def unpair_transactions(
    db: AsyncSession,
    org_id: int,
    transaction_id: int,
    *,
    expense_fallback_category_id: int,
    income_fallback_category_id: int,
) -> tuple[Transaction, Transaction]:
    """Break a transfer pair without deleting either row. The only sanctioned
    code path that clears linked_transaction_id.

    Owns transaction scope. Locks both rows in sorted-ID order via SELECT FOR
    UPDATE. NULLs both link columns atomically. Sets each leg's category_id to
    the type-matched fallback. No balance changes.
    """
    preview = await db.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id, Transaction.org_id == org_id
        )
    )
    if preview is None:
        raise NotFoundError("Transaction")
    if preview.linked_transaction_id is None:
        raise ValidationError("Transaction is not part of a transfer pair")

    # TBD-281: non-nullness is NOT pairhood. ``_apply_match`` writes
    # ``linked_transaction_id`` ONE-WAY onto the imported duplicate, so a
    # non-null link routinely points at an unrelated canonical row. Unpairing
    # such a link used to rewrite BOTH rows' category_id.
    #
    # This is the CHEAP pre-lock probe -- advisory only, it just avoids the
    # category round-trips below in the common case. The AUTHORITATIVE check
    # runs under FOR UPDATE further down.
    #
    # 400, not 409: ConflictError means "refresh and retry" and clients may
    # auto-retry; retrying can never make a one-way link mutual. Same message
    # as the null case above -- at this layer we know the link is non-mutual,
    # not why.
    preview_partner = await db.scalar(
        select(Transaction).where(
            Transaction.id == preview.linked_transaction_id,
            Transaction.org_id == org_id,
        )
    )
    if not is_reciprocal_pair(preview, preview_partner):
        # These refusals fire only on states §1's writer census argues are
        # unproducible (self-link, dangling link, forged mutual link). If one
        # EVER shows up in production this event is the only way to find it.
        # ``stage`` distinguishes the two sites: the preview raises first in
        # the single-threaded case, so a "locked" event means the link went
        # non-mutual between preview and lock. No PII -- ids and org only.
        logger.warning(
            "transfers.unpair_refused_non_mutual",
            extra={
                "org_id": org_id,
                "stage": "preview",
                "transaction_id": preview.id,
                "linked_transaction_id": preview.linked_transaction_id,
                "partner_linked_transaction_id": preview_partner.linked_transaction_id
                if preview_partner is not None
                else None,
            },
        )
        raise ValidationError("Transaction is not part of a transfer pair")

    # Validate fallback categories upfront. NOTE: ``validate_category`` raises
    # ValidationError ("Invalid category") -> 400, NOT NotFoundError -> 404 as
    # this comment used to claim. F21 turns on that distinction: it separates
    # the preview reciprocity check from category validation by DETAIL STRING,
    # because both refusals are 400.
    await validate_category(db, expense_fallback_category_id, org_id)
    await validate_category(db, income_fallback_category_id, org_id)

    # Enforce type compatibility for each fallback. validate_category only
    # checks org/existence; the docstring promises type-matched fallbacks so
    # the API must reject INCOME-only categories for the expense leg, and
    # EXPENSE-only categories for the income leg.
    exp_cat = await db.scalar(
        select(Category).where(
            Category.id == expense_fallback_category_id, Category.org_id == org_id
        )
    )
    inc_cat = await db.scalar(
        select(Category).where(
            Category.id == income_fallback_category_id, Category.org_id == org_id
        )
    )
    if exp_cat.type not in (CategoryType.EXPENSE, CategoryType.BOTH):
        raise ValidationError("expense_fallback_category_id must be EXPENSE or BOTH")
    if inc_cat.type not in (CategoryType.INCOME, CategoryType.BOTH):
        raise ValidationError("income_fallback_category_id must be INCOME or BOTH")

    ids_sorted = sorted([transaction_id, preview.linked_transaction_id])
    locked = await db.execute(
        select(Transaction)
        .options(*_load_opts())
        .where(Transaction.id.in_(ids_sorted), Transaction.org_id == org_id)
        .order_by(Transaction.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    rows = list(locked.scalars().all())

    # AUTHORITATIVE reciprocity check (TBD-281), on the LOCKED rows. Its
    # position is load-bearing and it must stay HERE:
    #
    #   * BEFORE the ``len(rows) != 2`` race test -- a self-linked row makes
    #     ``sorted([id, id])`` collapse to one row, so it would otherwise
    #     report 409 "Pair partner not found", which is a lie: nothing raced.
    #   * BEFORE the type-composition test -- ``_apply_match`` does not
    #     require opposite types, so a same-type one-way link would otherwise
    #     report 409 "Pair has invalid type composition", blaming the data
    #     for what is really a bad request.
    #
    # ``subject is None`` is deliberately left to fall through: that IS the
    # genuine race (the subject row disappeared between preview and lock),
    # and 409 "refresh and retry" is the right answer for it.
    rows_by_id = {r.id: r for r in rows}
    subject = rows_by_id.get(transaction_id)
    if subject is not None:
        locked_partner = (
            rows_by_id.get(subject.linked_transaction_id)
            if subject.linked_transaction_id is not None
            else None
        )
        if not is_reciprocal_pair(subject, locked_partner):
            logger.warning(
                "transfers.unpair_refused_non_mutual",
                extra={
                    "org_id": org_id,
                    "stage": "locked",
                    "transaction_id": subject.id,
                    "linked_transaction_id": subject.linked_transaction_id,
                    "partner_linked_transaction_id": locked_partner.linked_transaction_id
                    if locked_partner is not None
                    else None,
                },
            )
            raise ValidationError("Transaction is not part of a transfer pair")

    if len(rows) != 2:
        raise ConflictError("Pair partner not found; refresh and retry")

    rows_by_type = {r.type: r for r in rows}
    expense_tx = rows_by_type.get(TransactionType.EXPENSE)
    income_tx = rows_by_type.get(TransactionType.INCOME)
    if expense_tx is None or income_tx is None:
        raise ConflictError("Pair has invalid type composition")

    async with db.begin_nested():
        expense_tx.linked_transaction_id = None
        income_tx.linked_transaction_id = None
        expense_tx.category_id = expense_fallback_category_id
        income_tx.category_id = income_fallback_category_id
        await db.flush()
    await db.commit()

    logger.info(
        "transfers.unpaired",
        extra={
            "org_id": org_id,
            "expense_id": expense_tx.id,
            "income_id": income_tx.id,
            "expense_fallback_category_id": expense_fallback_category_id,
            "income_fallback_category_id": income_fallback_category_id,
        },
    )
    return expense_tx, income_tx


async def create_transfer(
    db: AsyncSession, org_id: int, body: TransferCreate, *, is_imported: bool = False
) -> tuple[Transaction, Transaction]:
    """Create a linked pair of transactions for a transfer between accounts."""
    if body.from_account_id == body.to_account_id:
        raise ValidationError("Source and destination accounts must be different")

    await validate_account(db, body.from_account_id, org_id)
    await validate_account(db, body.to_account_id, org_id)

    # Auto-generate description if not provided
    description = body.description.strip()
    if not description:
        from_name = await db.scalar(
            select(Account.name).where(Account.id == body.from_account_id, Account.org_id == org_id)
        )
        to_name = await db.scalar(
            select(Account.name).where(Account.id == body.to_account_id, Account.org_id == org_id)
        )
        description = f"Transfer from {from_name} to {to_name}"

    # Auto-assign Transfer category if not provided
    category_id = body.category_id
    if category_id is None:
        transfer_cat = await db.scalar(
            select(Category.id).where(Category.slug == "transfer", Category.org_id == org_id)
        )
        if transfer_cat is None:
            # Auto-create the Transfer category if missing (legacy data)
            new_cat = Category(
                org_id=org_id, name="Transfer", slug="transfer",
                description="Internal transfers between accounts",
                type=CategoryType.BOTH, is_system=True,
            )
            db.add(new_cat)
            await db.flush()
            transfer_cat = new_cat.id
        category_id = transfer_cat
    else:
        # Both legs share one category, a one-sided category would leave
        # the opposite leg with an incompatible (type, category) pair.
        await validate_transfer_category(db, category_id, org_id)

    tx_status = TransactionStatus(body.status)

    async with db.begin_nested():
        # Expense side (source account) — uses EXPENSE type so existing
        # balance logic (apply/revert) works unchanged
        settled = body.date if tx_status == TransactionStatus.SETTLED else None
        expense_tx = Transaction(
            org_id=org_id,
            account_id=body.from_account_id,
            category_id=category_id,
            description=description,
            amount=body.amount,
            type=TransactionType.EXPENSE,
            status=tx_status,
            date=body.date,
            settled_date=settled,
            is_imported=is_imported,
            is_manual_adjustment=False,  # Track E defensive
        )
        # Income side (destination account)
        income_tx = Transaction(
            org_id=org_id,
            account_id=body.to_account_id,
            category_id=category_id,
            description=description,
            amount=body.amount,
            type=TransactionType.INCOME,
            status=tx_status,
            date=body.date,
            settled_date=settled,
            is_imported=is_imported,
            is_manual_adjustment=False,  # Track E defensive
        )
        db.add(expense_tx)
        db.add(income_tx)
        await db.flush()

        await _link_pair(
            db,
            expense_tx=expense_tx,
            income_tx=income_tx,
            recategorize=False,
            transfer_category_id=category_id,
        )

        if tx_status == TransactionStatus.SETTLED:
            first_id, second_id = sorted([body.from_account_id, body.to_account_id])
            first = await get_account_for_update(db, first_id, org_id)
            second = await get_account_for_update(db, second_id, org_id)
            from_acct = first if body.from_account_id == first_id else second
            to_acct = first if body.to_account_id == first_id else second
            from_acct.balance -= body.amount
            to_acct.balance += body.amount

    await db.commit()

    result = await db.execute(
        select(Transaction).options(*_load_opts()).where(
            Transaction.id.in_([expense_tx.id, income_tx.id])
        ).order_by(Transaction.id)
    )
    tx_by_id = {tx.id: tx for tx in result.scalars().all()}
    return tx_by_id[expense_tx.id], tx_by_id[income_tx.id]


# ── Track E: manual balance adjustment ────────────────────────────────────


BALANCE_ADJUSTMENT_CATEGORY_SLUG = "balance-adjustment"
_DESCRIPTION_MAX_LENGTH = 255


async def get_or_create_balance_adjustment_category(
    db: AsyncSession, *, org_id: int
) -> int:
    """Lazily seed the per-org system category that
    ``adjust_account_balance`` tags every adjustment row with.

    Mirrors the existing lazy Transfer-category pattern (see
    ``create_transfer`` and ``_link_pair``). The category is
    ``CategoryType.BOTH`` so both INCOME-direction and EXPENSE-direction
    adjustments pass the (type, category) compatibility guard.

    Race-safe under the ``UNIQUE(org_id, slug, is_system)`` constraint
    added in migration 035: a concurrent first-call inserts the row
    behind us, our INSERT trips an IntegrityError, the savepoint rolls
    back, and we re-SELECT to pick up the winner. Returns the category
    id either way.
    """
    existing = await db.scalar(
        select(Category.id).where(
            Category.slug == BALANCE_ADJUSTMENT_CATEGORY_SLUG,
            Category.org_id == org_id,
            Category.is_system.is_(True),
        )
    )
    if existing is not None:
        return existing

    sp = await db.begin_nested()
    try:
        new_cat = Category(
            org_id=org_id,
            name="Balance Adjustment",
            slug=BALANCE_ADJUSTMENT_CATEGORY_SLUG,
            description="Generated by manual balance adjustments",
            type=CategoryType.BOTH,
            is_system=True,
        )
        db.add(new_cat)
        await db.flush()
    except IntegrityError:
        # Race: another caller's INSERT committed first. Roll back the
        # savepoint and re-SELECT to pick up the winner's id. Done via
        # an explicit savepoint object (not `async with`) so the except
        # handler runs while the savepoint is still pending and we can
        # call ``await sp.rollback()`` ourselves; the `async with` form
        # exits with the error already propagated.
        await sp.rollback()
        existing = await db.scalar(
            select(Category.id).where(
                Category.slug == BALANCE_ADJUSTMENT_CATEGORY_SLUG,
                Category.org_id == org_id,
                Category.is_system.is_(True),
            )
        )
        if existing is None:
            # IntegrityError without a winning row is unexpected — let
            # the original exception bubble.
            raise
        return existing
    else:
        await sp.commit()
        return new_cat.id


async def adjust_account_balance(
    db: AsyncSession,
    org_id: int,
    account_id: int,
    *,
    target_balance: Decimal,
    reason: str | None,
    actor_user_id: int,
    actor_email: str,
    actor_org_name: str,
    request_id: str | None,
    ip_address: str | None,
) -> tuple[Transaction, Decimal, Decimal, Decimal]:
    """Set account.balance to ``target_balance`` by generating a synthetic
    transaction representing the delta.

    Returns ``(tx, old_balance, new_balance, delta)``.

    Atomic: locks the account FOR UPDATE, builds an INCOME or EXPENSE row
    (typed by sign of delta), runs the standard balance-application path
    via ``_create_transaction_no_commit``, stages an audit row in the
    SAME transaction via ``add_audit_event_to_session``, and commits.
    A failed audit insert rolls the whole thing back — the adjustment
    row exists iff the audit row exists.

    Raises ``ConflictError`` if delta is exactly zero (no change to apply).
    """
    # Local import: audit_service is unrelated to the rest of this module
    # and pulling it at module scope risks a future circular import (the
    # audit_event model lives next to user models the rest of the codebase
    # imports widely).
    from app.services import audit_service

    acct = await get_account_for_update(db, account_id, org_id)
    old_balance = acct.balance
    delta = target_balance - old_balance
    if delta == 0:
        raise ConflictError("No change to apply")

    if delta > 0:
        tx_type: str = "income"
        amount = delta
    else:
        tx_type = "expense"
        amount = -delta  # abs(delta) — Decimal supports unary minus

    today = datetime.date.today()
    description = (
        f"Balance adjustment: {old_balance} -> {target_balance}"
    )
    if reason:
        description = f"{description} ({reason})"
    if len(description) > _DESCRIPTION_MAX_LENGTH:
        description = description[:_DESCRIPTION_MAX_LENGTH]

    category_id = await get_or_create_balance_adjustment_category(db, org_id=org_id)

    body = TransactionCreate(
        account_id=account_id,
        category_id=category_id,
        description=description,
        amount=amount,
        type=tx_type,  # type: ignore[arg-type]
        status="settled",
        date=today,
    )

    async with db.begin_nested():
        tx = await _create_transaction_no_commit(
            db, org_id, body, is_imported=False, is_manual_adjustment=True,
        )
        # The created row's settled_date is set by _create_transaction_no_commit
        # (= body.date for SETTLED). Pin it explicitly to "today" to honour the
        # spec field list even if the schema defaults shift later.
        tx.settled_date = today
        await db.flush()
        new_balance = acct.balance
        # Stage the audit row in the same business transaction so a failed
        # audit insert (FK violation, JSON-encoder bug) rolls the
        # adjustment back too. The row carries the actor snapshot the
        # caller passed — we don't trust SQLAlchemy lazy-loads after
        # rollback.
        audit_service.add_audit_event_to_session(
            db,
            event_type="org.account.balance.adjust",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            target_org_id=org_id,
            target_org_name=actor_org_name,
            request_id=request_id,
            ip_address=ip_address,
            outcome="success",
            detail={
                "account_id": account_id,
                "account_name": acct.name,
                "old_balance": str(old_balance),
                "new_balance": str(new_balance),
                "delta": str(delta),
                "reason": reason,
                "generated_transaction_id": tx.id,
            },
        )

    await db.commit()

    refreshed = await db.execute(
        select(Transaction).options(*_load_opts()).where(Transaction.id == tx.id)
    )
    return refreshed.scalar_one(), old_balance, new_balance, delta


async def get_transaction(db: AsyncSession, org_id: int, transaction_id: int) -> Transaction:
    result = await db.execute(
        select(Transaction)
        .options(*_load_opts())
        .where(Transaction.id == transaction_id, Transaction.org_id == org_id)
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        raise NotFoundError("Transaction")
    return tx


def _parse_search_amount(raw: str) -> Decimal | None:
    """Best-effort extraction of a Decimal amount from a free-text search.

    Returns ``None`` when the input does not look like a number so the
    caller can skip the amount predicate. We intentionally accept a small
    set of normalizations rather than try to be a full currency parser:

    - Strip leading/trailing whitespace.
    - Strip a leading sign ("+" or "-") since the search is sign-agnostic
      (the caller matches both +value and -value).
    - Strip common currency markers ("$", "€", "£") and whitespace.
    - Strip thousands separators (commas). Decimal point stays ".".

    Anything else that isn't a valid Decimal yields ``None``, and so does a
    Decimal that is not a storable amount (``Money``, BE-01): it can match no
    ``Numeric(12, 2)`` row, and binding it unbounded would render a literal
    as long as its exponent.
    """
    from app.schemas.common import money_or_none

    if not raw:
        return None
    s = raw.strip()
    # Remove leading sign — we match both signs downstream.
    if s.startswith(("+", "-")):
        s = s[1:]
    # Strip currency symbols and inner whitespace.
    for ch in ("$", "€", "£", " ", "\t"):
        s = s.replace(ch, "")
    # Treat commas as thousands separators.
    s = s.replace(",", "")
    if not s:
        return None
    try:
        return money_or_none(Decimal(s))
    except (InvalidOperation, ValueError):
        return None


# Self-join alias for the TBD-268 transfer-collapse reciprocity check.
# Defined once at module level so the correlated EXISTS below can reference
# it. Mirrors ``transaction_filters._bcf_partner``, which encodes the same
# mutuality test for balance reconstruction.
_collapse_partner = aliased(Transaction)

# TBD-386: a SECOND self-join alias, for the liveness probe in branch 4.
# Distinct from ``_collapse_partner`` on purpose -- two sibling EXISTS bodies
# built from ONE alias render the same table alias name in two independent FROM
# scopes. That is legal but indistinguishable in an EXPLAIN, and it breaks the
# day either subquery is lifted into the outer FROM.
_collapse_partner_state = aliased(Transaction)


def _transfer_collapse_clause(filtered_ids_subq):
    """Keep exactly ONE row per reciprocally-linked transfer pair that is
    fully inside the filtered set. See TBD-268, and TBD-386 for branch 4.

    A row is KEPT when any of:
      1. it is not linked at all;
      2. it is self-linked (corrupt data - never drop a row we cannot pair);
      3. its partner does not link back (a reconciliation match per
         reconciliation_service._apply_match, a dangling link, or a
         cross-org link);
      4. it OUTRANKS its partner under the key ``(liveness, id)``:
         4a. it is live and its partner is not; or
         4b. both share a liveness class and it is the lower-id leg;
      5. its partner is not in the filtered set (the partner was excluded by
         account/type/date/tag filters, so this leg is the transfer's only
         representative and MUST render, else the row is reachable from
         nowhere).

    ⚠ TBD-386: branch 4 used to be a bare ``id <`` tiebreak, and was therefore
    STATE-BLIND. A pair with one leg in ``skipped`` / ``rejected`` -- reverted
    out of ``accounts.balance`` and outside every reportable aggregate --
    rendered the REVERTED leg whenever it held the lower id, and hid the live
    one. That is not display-only: the surviving leg is the pair's ONLY
    editable handle, because ``_link_pair`` mirrors only ``category_id`` while
    ``description``, ``date``, ``settled_date``, ``status`` and ``tags`` stay
    per-leg. So a rename landed on a row counting toward nothing while the leg
    that IS in the ledger kept a stale description, with no way to reach it
    (the ``?transaction_id=`` deep link only scrolls within the already
    collapsed page, else DEEP_LINK_MISS).

    Reachable by an ordinary action: skip an unlinked imported row, then pair
    it via "Mark as transfer". ``find_match_candidates`` and ``_link_pair``
    carry no ``reconciliation_state`` term, and pairing a reverted row is
    permitted ON PURPOSE -- refusing it would strand a mis-skipped row, since
    those states are terminal.

    EXACTLY-ONE PROOF. Take a reciprocal, same-org, non-self pair (a, b) with
    both legs inside the filtered set, and write ``S_x`` for "x is live".
    Branches 1/2/3/5 are false for both legs, so survival is decided by branch
    4 alone. ``reconciliation_state`` is NOT NULL, and EXISTS is total, so
    ``S_a`` and ``S_b`` are each strictly TRUE or FALSE -- never NULL. Because
    ``id`` is the primary key, the EXISTS body matches at most one row, so
    "the partner" is well defined. Let ``T_x`` be ``x.id < partner.id``;
    exactly one of ``T_a``, ``T_b`` holds, ids being a strict total order on
    distinct values. Keep is
    ``K(x) = (S_x and (not S_partner or T_x)) or (not S_x and not S_partner and T_x)``:

      * both live (S_a = S_b = 1) -- the second disjunct dies on ``not S_x``;
        the first reduces to ``T_x``. Exactly one, the lower id. Unchanged
        from the pre-TBD-386 behaviour.
      * exactly one reverted, say S_a = 1, S_b = 0 -- ``K(a)`` is TRUE via
        ``not S_partner``; ``K(b)``'s first disjunct dies on ``S_b``, its
        second on ``not S_partner(b) = not S_a = 0``. Exactly one, and it is
        the LIVE leg, INDEPENDENT OF ID ORDER. The defect is gone by
        construction, not by a special case.
      * both reverted -- the first disjunct dies for both; the second reduces
        to ``T_x``. Exactly one, the lower id.

    The case analysis is exhaustive over the four values of ``(S_a, S_b)`` and
    never enumerates the roster, so GROWING ``REVERTED_RECONCILIATION_STATES``
    cannot create a fifth case -- it only relabels which case a pair falls in.
    ⚠ Both sides of the comparison must read the SAME roster; a rank whose two
    sides consult different rosters stops being a function. That is why the
    roster is read here, inside the function, from the single
    ``transaction_filters`` export, and never inlined as a second literal.
    Fenced by test_b20.

    Nothing here depends on the type/amount pair invariants, so corrupt pair
    data over-renders (visible, fixable) rather than vanishing.

    ⚠ NULL POLARITY -- an earlier revision of this docstring had it BACKWARDS.
    It claimed "every NULL path yields 'not outranked', so the failure polarity
    stays KEEP-on-uncertainty". MEASURED FALSE. The only NULL-capable input is
    ``reconciliation_state``; with it NULL on BOTH legs of a reciprocal pair,
    branch 4a is ``NULL AND (...)`` = NULL and 4b likewise, so the whole
    ``or_`` is NULL and **both legs are DROPPED** -- from ``items`` and from
    ``total``. Branch 4 was previously a bare ``id <`` comparison, NULL-free,
    which always kept exactly one. So this change INTRODUCES a fail-CLOSED path
    where none existed.

    Unreachable today, and that is the only reason it is acceptable:
    ``reconciliation_state`` is NOT NULL in both dialects (``VARCHAR(14) NOT
    NULL`` on SQLite, ``ENUM(...) NOT NULL`` on MySQL). ⚠ If any key added to
    this rank is ever nullable, branch 4 fails CLOSED -- do not cite the old
    sentence.

    ``linked_transaction_id`` is NOT a transfer marker: it has three writers
    with different semantics. ``_link_pair`` sets it BIDIRECTIONALLY;
    ``unpair_transactions`` clears both sides; and
    ``reconciliation_service._apply_match`` sets it ONE-WAY, and that
    direction is a load-bearing discriminator (see the
    ``Transaction.linked_transaction_id`` model docstring). Branch 3 is what
    keeps a reconcile-matched row from being suppressed as a transfer leg.
    ⚠ Since TBD-386, branch 4a keeps a LIVE higher-id one-way row on its own,
    so branch 3's mutant is only visible on a REVERTED one-way row -- see
    test_b4b, which exists for exactly that reason.

    The org clause inside the EXISTS is redundant with branch 5 as called from
    ``list_transactions``: an org-scoped ``filtered_ids_subq`` means a
    cross-org partner is never in the filtered set, so branch 5 already fails
    open. It is kept so the EXISTS stands on its own if this builder is ever
    paired with a differently scoped subquery. Measured, not assumed -- see
    test_b7_cross_org_reciprocal_link_is_not_collapsed.

    ⚠ Written as explicit ``and_``/``or_``/``~``, never as a boolean equality
    between two SQL predicates (``self_live == partner_live``). That renders
    ``(a NOT IN (...)) = (EXISTS (...))``, which both engines evaluate by
    incidental 0/1 coercion, and whose NULL behaviour would silently invert
    this clause's fail-open polarity. Do not "simplify" it back.

    Cost, measured on MySQL 8.4 by hand -- no CI job runs this predicate
    against MySQL, since the shards are all aiosqlite and ``Backend Migrations``
    runs migrations rather than list queries. Both correlated subqueries are
    ``eq_ref`` PK point lookups, so no index helps and none could be added.
    ``partner_live`` genuinely renders TWICE (SQLAlchemy does no CSE): three
    EXISTS per statement against one before. ⚠ But branch 1
    (``linked_transaction_id IS NULL``) is the FIRST ``or_`` term and both
    engines short-circuit ``OR``, so the subqueries never execute for unlinked
    rows -- cost scales with the number of LINKED rows, not with table size.

    Fallback if profiling ever disagrees: branches 2, 3 and 4 can be folded
    into a SINGLE ``~exists`` carrying a ``partner_beats_me`` conjunct, which
    restores the pre-TBD-386 subquery count. It was measured cheaper and
    rejected deliberately -- it collapses the one-fence-per-branch mapping the
    B-series tests are built on, for a saving nobody has measured.
    """
    # Read the roster INSIDE the function so it resolves per call. An
    # import-time-captured expression would make test_b20's monkeypatch a
    # silent no-op, i.e. a fence that cannot fail.
    self_live = Transaction.reconciliation_state.notin_(
        REVERTED_RECONCILIATION_STATES
    )
    partner_live = exists().where(
        and_(
            _collapse_partner_state.id == Transaction.linked_transaction_id,
            _collapse_partner_state.org_id == Transaction.org_id,
            _collapse_partner_state.linked_transaction_id == Transaction.id,
            _collapse_partner_state.reconciliation_state.notin_(
                REVERTED_RECONCILIATION_STATES
            ),
        )
    )
    tiebreak = Transaction.id < Transaction.linked_transaction_id

    return or_(
        Transaction.linked_transaction_id.is_(None),                       # 1
        Transaction.linked_transaction_id == Transaction.id,               # 2
        ~exists().where(                                                   # 3
            and_(
                _collapse_partner.id == Transaction.linked_transaction_id,
                _collapse_partner.org_id == Transaction.org_id,
                _collapse_partner.linked_transaction_id == Transaction.id,
            )
        ),
        and_(self_live, or_(~partner_live, tiebreak)),                     # 4a + 4b
        and_(~self_live, ~partner_live, tiebreak),                         # 4b, reverted half
        # NOT IN over a PK column: `select(Transaction.id)` is NOT NULL, so
        # this can never evaluate to the SQL NULL that silently swallows rows.
        Transaction.linked_transaction_id.notin_(select(filtered_ids_subq.c.id)),  # 5
    )


def _apply_transaction_filters(
    q,
    org_id: int,
    *,
    account_id: int | list[int] | None,
    category_id: int | list[int] | None,
    tx_type: str | None,
    status: str | None,
    date_from: datetime.date | None,
    date_to: datetime.date | None,
    search: str | None,
    tags: list[str] | None,
    tags_exclude: list[str] | None,
    tag_match: str,
    category_match: str = "subtree",
    reportable: bool = False,
    spent: bool = False,
):
    """Apply all transaction list filters to a query. Used for BOTH the page
    query and the count query so `total` is computed over the same filtered
    set (org-scoping contract; see app.services.list_query). The caller must
    already have scoped `q` to org_id. Returns the filtered query.

    ``category_match`` and ``reportable`` (TBD-221 PR A) both default to
    today's behaviour. They are keyword args WITH defaults on purpose: this
    helper is the single definition of the items/total contract and is called
    from three sites in ``list_transactions``; a required kwarg would have to
    be threaded through all three to say "unchanged".
    """
    # TBD-463: both accept one id or a list (the router sends a list; the
    # service's own callers and tests still pass a bare int). A list is OR.
    if account_id is not None:
        account_ids = [account_id] if isinstance(account_id, int) else list(account_id)
        q = q.where(Transaction.account_id.in_(account_ids))
    if category_id is not None:
        category_ids = [category_id] if isinstance(category_id, int) else list(category_id)
        if category_match == "exact":
            # TBD-221: the row's OWN category, which is what the
            # /api/v1/forecast per-category rollup groups by
            # (forecast_service.py:266-278). Opt-in only -- see the
            # subtree branch below for why it cannot be the default.
            q = q.where(Transaction.category_id.in_(category_ids))
        else:
            # Master-includes-subs semantics: the /transactions filter
            # dropdown lists masters and subs flat, so a user picking a
            # master expects every row in that bucket (direct hits AND
            # rows tagged with any of the master's subcategories). Subs
            # remain exact-match (one-directional inclusion). Regression
            # guard for the 2026-05-13 user report that the category
            # filter "did not filter anything".
            #
            # ⚠ This stays the DEFAULT. Flipping it would silently narrow
            # every existing caller of a PAT-reachable endpoint
            # (TBD-268 §5) and re-open the 2026-05-13 report.
            #
            # ⚠ TBD-463: WHERE predicates only, never a JOIN or UNION. A row
            # on a child whose master is also selected matches twice, and a
            # join would return it twice and count it twice.
            sub_ids_q = (
                select(Category.id)
                .where(
                    Category.org_id == org_id,
                    Category.parent_id.in_(category_ids),
                )
            )
            q = q.where(
                or_(
                    Transaction.category_id.in_(category_ids),
                    Transaction.category_id.in_(sub_ids_q),                )
            )
    if reportable:
        # TBD-221: the SAME clause every server aggregate uses, so a
        # drilldown into a rollup slice cannot return rows the slice
        # excluded. It drops transfer legs, manual balance adjustments AND
        # reverted (skipped/rejected) reconciliation rows.
        #
        # ⚠ TBD-309 REMOVED THE OLD REASON WITHOUT WEAKENING THE RULE, and the
        # difference matters. This note used to say only
        # ``is_manual_adjustment`` was on the wire, so a client reconstruction
        # "can only ever be half of it". ``is_reverted`` now ships too, and
        # with it ALL THREE of this clause's columns are on the wire, so the
        # ROW-LEVEL predicate is exactly reconstructible client-side. That
        # argument is spent; do not reach for it.
        #
        # The filter still belongs here, for reasons no wire field can fix: a
        # client holds one PAGE rather than the period's row set, and buckets
        # by a calendar window rather than ``effective_period_date_expr``
        # against the org's billing-period boundaries. Those are aggregation
        # errors rather than filter errors, and they are silent.
        #
        # Do NOT pair this with ``collapse_transfers``: this clause already
        # excludes every non-null ``linked_transaction_id``, a strict superset.
        q = q.where(reportable_transaction_filter())
    if spent:
        # The status half of every "spent" aggregate, for a drilldown into one
        # of them: spent is settled.
        q = q.where(spent_status_filter(org_id))
    if tx_type is not None:
        q = q.where(Transaction.type == TransactionType(tx_type))
    if status is not None:
        q = q.where(Transaction.status == TransactionStatus(status))
    if date_from is not None:
        q = q.where(effective_period_date_expr() >= date_from)
    if date_to is not None:
        q = q.where(effective_period_date_expr() <= date_to)
    if search is not None and search.strip():
        # Extended search: match description OR amount.
        #
        # The text predicate is always applied (a numeric input like "1234"
        # may still appear in a description such as "Order #1234"). The
        # amount predicate is added only when the input parses cleanly to
        # a Decimal — and matches both signs so that searching "42" finds
        # both +42.00 and -42.00 rows (users don't think in signs when
        # they look for "that 42 euro charge").
        #
        # TBD-463: it also matches the row's OWN category name (never its
        # parent's). A subquery, not a join: sort_by=category_name already
        # joins Category onto the page query, and a join would also land in
        # the count query.
        #
        # BE-27: ``%``, ``_`` and ``\`` in the search are literal characters,
        # not wildcards.
        from app.services.admin_users_search_service import _normalize_like

        like = f"%{_normalize_like(search)}%"
        predicates = [
            Transaction.description.ilike(like, escape="\\"),
            Transaction.category_id.in_(
                select(Category.id).where(
                    Category.org_id == org_id,
                    Category.name.ilike(like, escape="\\"),
                )
            ),
        ]
        amount_value = _parse_search_amount(search)
        if amount_value is not None:
            predicates.append(
                Transaction.amount.in_([amount_value, -amount_value])
            )
        q = q.where(or_(*predicates))

    # Tag filters (PR-Tags-A contract).
    #
    # ``tags`` and ``tags_exclude`` are lists of normalized tag names
    # (caller is expected to pre-normalize, but we lowercase + strip
    # defensively here too). ``tag_match`` is "all" (default, AND
    # semantics) or "any" (OR semantics) for the ``tags`` filter.
    # ``tags_exclude`` is always AND-NOT.
    if tags:
        tag_names = [t.strip().lower() for t in tags if t and t.strip()]
        if tag_names:
            if tag_match == "any":
                # OR: transaction is included if it has at least one
                # of the named tags.
                q = q.where(
                    Transaction.id.in_(
                        select(TransactionTag.transaction_id)
                        .join(Tag, Tag.id == TransactionTag.tag_id)
                        .where(
                            Tag.org_id == org_id,
                            Tag.name_normalized.in_(tag_names),
                        )
                    )
                )
            else:
                # AND: transaction must have ALL of the named tags.
                # One IN-subquery per name keeps the SQL flat and
                # the planner happy on small result sets.
                for name in tag_names:
                    q = q.where(
                        Transaction.id.in_(
                            select(TransactionTag.transaction_id)
                            .join(Tag, Tag.id == TransactionTag.tag_id)
                            .where(
                                Tag.org_id == org_id,
                                Tag.name_normalized == name,
                            )
                        )
                    )
    if tags_exclude:
        excl = [t.strip().lower() for t in tags_exclude if t and t.strip()]
        if excl:
            q = q.where(
                ~Transaction.id.in_(
                    select(TransactionTag.transaction_id)
                    .join(Tag, Tag.id == TransactionTag.tag_id)
                    .where(
                        Tag.org_id == org_id,
                        Tag.name_normalized.in_(excl),
                    )
                )
            )
    return q


async def list_transactions(
    db: AsyncSession,
    org_id: int,
    account_id: int | list[int] | None = None,
    category_id: int | list[int] | None = None,
    tx_type: str | None = None,
    status: str | None = None,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    search: str | None = None,
    tags: list[str] | None = None,
    tags_exclude: list[str] | None = None,
    tag_match: str = "all",
    sort_by: str | None = None,
    sort_dir: str | None = None,
    limit: int = 50,
    offset: int = 0,
    collapse_transfers: bool = False,
    *,
    category_match: str = "subtree",
    reportable: bool = False,
    spent: bool = False,
) -> tuple[list[Transaction], int]:
    """List one page of transactions plus the total over the same filtered set.

    ``collapse_transfers`` (TBD-268, opt-in) folds each MUTUALLY-linked
    transfer pair down to a single row BEFORE the LIMIT, so a page of
    ``limit`` rows renders ``limit`` transfers. Without it the server
    paginates and the client then hides a leg, which is how a filtered list
    could render zero rows against a non-zero ``total``.

    ``account_id`` and ``category_id`` (TBD-463) each take one int or a list
    of ints; a list is OR within that filter, and the filters AND with each
    other and with ``search``. Under ``category_match="subtree"`` every listed
    id expands to its direct children; under ``"exact"`` none does.

    Sort caveat (accepted, TBD-268 ruling 9; survivor rule updated by TBD-386):
    the surviving leg is chosen by ``(liveness, id)`` -- a live leg outranks a
    reverted one and id is only the tiebreak WITHIN a liveness class -- and
    never by sort key. A sort-dependent survivor cannot be expressed in
    the count query (which has no ordering) and would make LIMIT/OFFSET paging
    produce gaps and duplicates when a pair's survivor flips between windows.
    So under ``sort_by=account_name`` a pair spanning two accounts sorts under
    the SURVIVING leg's account, which may not be where an alphabetical scan
    expects it. ⚠ Since TBD-386 the survivor can FLIP on a mixed-liveness pair,
    so the same caveat now reaches ``status`` and ``description`` too -- both
    per-leg, and neither mirrored by ``_link_pair`` (which mirrors only
    ``category_id``) nor by ``update_transaction``'s arm 4d (``amount``). ``amount`` is order-neutral (both legs positive and equal by
    pair invariant 4) and ``category_name`` is shared by ``_link_pair``.

    ``category_match`` and ``reportable`` (TBD-221 PR A) and ``spent``
    (TBD-860), all opt-in, let a caller reproduce the ``/api/v1/forecast``
    per-category rollup's WHERE
    clause exactly, so a drilldown into a rollup slice returns that slice and
    not a superset of it. All go into ``filter_kwargs``, so page, count and
    the collapse subquery see one filtered set by construction.

    They sit AFTER the ``*`` rather than in argument order next to
    ``category_id``, because this signature already carries seventeen
    positional-or-keyword params. Every in-repo caller passes at most ``db``
    and ``org_id`` positionally (verified by AST scan over ``app/`` and
    ``tests/``), so keyword-only costs nothing today and makes the
    silent-reordering break structurally impossible for the next param.
    """
    filter_kwargs = dict(
        account_id=account_id, category_id=category_id, tx_type=tx_type,
        status=status, date_from=date_from, date_to=date_to, search=search,
        tags=tags, tags_exclude=tags_exclude, tag_match=tag_match,
        category_match=category_match, reportable=reportable, spent=spent,
    )

    opts = _load_opts()
    if collapse_transfers:
        # Gated: the other _load_opts() call sites pay nothing for this.
        # selectinload batches, so this is two extra queries per page, not N+1.
        opts.append(
            selectinload(Transaction.linked_transaction).selectinload(Transaction.account)
        )

    # org_id is supplied twice on purpose: once as the pre-scoped WHERE on the
    # base query, and again as a param so the category/tag subqueries inside
    # _apply_transaction_filters can org-scope their own lookups.
    page_q = _apply_transaction_filters(
        select(Transaction).options(*opts).where(Transaction.org_id == org_id),
        org_id, **filter_kwargs,
    )
    count_q = _apply_transaction_filters(
        select(func.count()).select_from(Transaction).where(Transaction.org_id == org_id),
        org_id, **filter_kwargs,
    )

    if collapse_transfers:
        # Materialise the filtered id set once by reusing the SAME helper with
        # the SAME kwargs, so its "page and count see one filtered set"
        # guarantee is preserved by construction rather than re-derived.
        #
        # Fallback if profiling ever disagrees: parameterise
        # _apply_transaction_filters on `model=` and inline the filters into a
        # correlated EXISTS. Rejected here because it is a ~12-site mechanical
        # rewrite of the single function that IS the items/total contract.
        filtered_ids = _apply_transaction_filters(
            select(Transaction.id).where(Transaction.org_id == org_id),
            org_id, **filter_kwargs,
        ).subquery("filtered_tx_ids")
        collapse = _transfer_collapse_clause(filtered_ids)
        page_q = page_q.where(collapse)
        count_q = count_q.where(collapse)

    total = (await db.scalar(count_q)) or 0

    allowed = {
        "date": effective_period_date_expr(),
        "amount": Transaction.amount,
        "description": Transaction.description,
        "status": Transaction.status,
        "account_name": Account.name,
        "category_name": Category.name,
    }
    if sort_by == "account_name":
        # isouter: an inner join here can drop rows from `items` that
        # `count_q` still counts, breaking the TBD-268 guarantee that
        # `total` equals the number of rows the client will render.
        # Unreachable while the account_id FK holds, but the guarantee must
        # not depend on referential integrity. Adding the join to count_q
        # instead would make the count depend on the sort key, which is worse.
        page_q = page_q.join(
            Account, Account.id == Transaction.account_id, isouter=True
        )
    elif sort_by == "category_name":
        page_q = page_q.join(
            Category, Category.id == Transaction.category_id, isouter=True
        )

    order_by = resolve_order_by(
        sort_by, sort_dir, allowed=allowed,
        default_key="date", default_dir="desc",
        tiebreaker=Transaction.id.desc(),
    )
    page_q = page_q.order_by(*order_by).limit(limit).offset(offset)

    items = list((await db.execute(page_q)).scalars().all())
    return items, total


async def reconcile_account(
    db: AsyncSession, org_id: int, account: Account
) -> tuple[Decimal, Decimal, bool]:
    """Returns (stored_balance, computed_balance, is_consistent).
    Only settled transactions are included in the computation.

    TBD-303: both sums are gated on ``balance_contribution_filter()`` -- the
    SAME clause that defines which rows make up ``accounts.balance``. Without
    it this query counted rows whose contribution
    ``reconciliation_service._apply_balance_for_transition`` had already
    REVERTED out of the cached balance (matched / skipped / rejected), so any
    account holding one reported ``is_consistent=False`` permanently.

    The filter goes on BOTH subqueries. Gating only one drifts ``computed``
    by the other side's excluded rows -- a half-fix that swaps a permanent
    false negative for a smaller one.

    It is deliberately NOT ``reportable_transaction_filter()``: that one also
    drops reciprocal transfer legs and manual balance adjustments, both of
    which ARE inside ``accounts.balance`` and must stay inside ``computed``.
    Nor a state-only clause: MATCHED is excluded by the ONE-WAY LINK, not by
    any state, so a state-only filter leaves the matched duplicate
    double-counted (TBD-470 fixed ``non_reverted_transaction_filter()`` for
    exactly that; it now delegates to ``balance_contribution_filter()``).
    """
    contributes = balance_contribution_filter()
    income = await db.scalar(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(
            Transaction.account_id == account.id,
            Transaction.org_id == org_id,
            Transaction.type == TransactionType.INCOME,
            Transaction.status == TransactionStatus.SETTLED,
            contributes,
        )
    )
    expense = await db.scalar(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(
            Transaction.account_id == account.id,
            Transaction.org_id == org_id,
            Transaction.type == TransactionType.EXPENSE,
            Transaction.status == TransactionStatus.SETTLED,
            contributes,
        )
    )
    # The live balance is seeded from opening_balance at creation and then
    # moved by each settled row, so the invariant is
    #   balance == opening_balance + Σ settled(income − expense).
    # computed must include opening_balance or every account with a non-zero
    # opening is falsely flagged inconsistent (2026-06-14 incident).
    computed = account.opening_balance + income - expense
    return account.balance, computed, account.balance == computed
