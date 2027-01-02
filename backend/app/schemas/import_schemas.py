"""Pydantic schemas for the transaction import flow (preview + confirm)."""

import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Money
from app.schemas.transaction import DuplicateCandidate, TransferCandidate
from app.services.import_parser import MAX_DESCRIPTION_LENGTH

# BE-08. The largest preview any parser returns: OFX's ``ofx_max_rows``
# default (the CSV and TAB parsers stop at 2000). A confirm is one
# transaction with a savepoint per row, so it must not be larger than a
# preview can be. Raising ``OFX_MAX_ROWS`` past this needs this raised too.
MAX_CONFIRM_ROWS = 10_000


# ── Preview Response ─────────────────────────────────────────────────────────


class OccurrenceCandidate(BaseModel):
    """A recurring occurrence an imported row may settle (TBD-755, detector 3)."""

    recurring_id: int
    occurrence_id: int | None = None  # None: not written yet; a bind creates it
    due_date: datetime.date
    expected_amount: Decimal
    description: str
    date_diff_days: int
    signal: Literal["merchant", "category", "amount"]


class ImportPreviewRow(BaseModel):
    """A single parsed row returned by the preview endpoint."""

    row_number: int
    date: datetime.date
    description: str
    amount: Decimal
    type: Literal["income", "expense"]
    counterparty: str | None = None
    transaction_type: str | None = None

    # Existing duplicate-detection (different from transfer-leg duplicate)
    is_duplicate: bool = False
    duplicate_transaction_id: int | None = None

    # Smart-rules suggestion
    suggested_category_id: int | None = None
    suggestion_source: Literal["org_rule", "shared_dictionary", "default"] | None = None

    # Detector 1: matches an already-linked leg on the same account → drop default
    is_duplicate_of_linked_leg: bool = False
    duplicate_candidate: DuplicateCandidate | None = None
    default_action_drop: bool = False

    # Detector 2: cross-account un-linked match (transfer-pair candidate)
    transfer_match_action: Literal["none", "pair_with", "suggest_pair", "choose_candidate"] = "none"
    transfer_match_confidence: Literal["same_day", "near_date", "multi_candidate"] | None = None
    pair_with_transaction_id: int | None = None
    transfer_candidates: list[TransferCandidate] = []

    # Detector 3 (TBD-755): the recurring occurrence this bank row settles.
    # ``bind`` is the only verdict applied without a human (preselected here,
    # auto-bound by sync); ``suggest_bind`` is an amount-only match.
    occurrence_match_action: Literal["none", "bind", "suggest_bind", "choose_occurrence"] = "none"
    occurrence_candidates: list[OccurrenceCandidate] = []

    # L3.2 Wave 1 contract: OFX-specific extras (populated only by the OFX
    # preview path; NULL on the CSV path). Declared here so OpenAPI exposes
    # the wire shape Wave 2 teams build against. See spec
    # ``~/.claude/projects/-Users-fjorge-src-pfv/specs/2026-05-12-l3-2-import-contracts.md``
    # §1 for field semantics; ``fitid`` is the primary OFX dedup signal
    # (per OFX spec §11.4.4, unique within bank+account).
    fitid: str | None = None
    bank_id: str | None = None
    account_type_ofx: Literal["CHECKING", "SAVINGS", "CREDITLINE", "MONEYMRKT"] | None = None

    model_config = ConfigDict(extra="forbid")


class ImportPreviewResponse(BaseModel):
    """Full preview result returned after parsing a CSV file."""

    rows: list[ImportPreviewRow]
    account_id: int
    file_name: str
    total_rows: int
    duplicate_count: int

    # New per-spec §3.2 summary counters
    auto_paired_count: int = 0
    suggested_pair_count: int = 0
    multi_candidate_count: int = 0
    duplicate_of_linked_count: int = 0
    bind_count: int = 0  # rows whose occurrence_match_action is "bind"

    # L3.2 Wave 2B: source format of the parsed file ('csv' or 'ofx').
    # The frontend echoes this back at confirm so the service can stamp
    # the new ``import_batches`` row with the correct origin.
    source_format: str | None = None


# ── Confirm Request ──────────────────────────────────────────────────────────


class ImportConfirmRow(BaseModel):
    """A single row in the confirm request — user has reviewed and annotated."""

    row_number: int
    date: datetime.date
    # ``transactions.description`` is String(255); the parsers clip to it.
    description: str = Field(max_length=MAX_DESCRIPTION_LENGTH)
    amount: Money = Field(gt=0)
    type: Literal["income", "expense"]
    category_id: int | None = None  # None → use default_category_id
    skip: bool = False

    # Spec §3.2 confirm-row action mapping
    action: Literal[
        "create", "pair_with_existing", "drop_as_duplicate", "create_transfer_pair",
        "bind_occurrence",
    ] = "create"
    pair_with_transaction_id: int | None = None      # required iff action == "pair_with_existing"
    duplicate_of_transaction_id: int | None = None   # required iff action == "drop_as_duplicate"
    partner_account_id: int | None = None            # required iff action == "create_transfer_pair"
    transfer_category_id: int | None = None
    recategorize: bool = True
    # Required iff action == "bind_occurrence" (TBD-755): the occurrence the
    # row settles, by series and due date; ``bind_occurrence_id`` is None when
    # the preview offered an occurrence not written yet.
    bind_recurring_id: int | None = None
    bind_due_date: datetime.date | None = None
    bind_occurrence_id: int | None = None

    # Echoed back from preview for accept-vs-override detection
    suggested_category_id: int | None = None
    suggestion_source: Literal["org_rule", "shared_dictionary", "default"] | None = None

    # L3.2 Wave 1 contract: OFX-specific extras echoed from the preview row
    # so the confirm payload can carry them through to audit / future
    # locale dispatch. Always NULL on the CSV path.
    fitid: str | None = None
    bank_id: str | None = None
    account_type_ofx: Literal["CHECKING", "SAVINGS", "CREDITLINE", "MONEYMRKT"] | None = None

    model_config = ConfigDict(extra="forbid")


class ImportConfirmRequest(BaseModel):
    """Batch confirm request -- the user submits all reviewed rows at once.

    L3.2 Wave 2B owner-review fix: ``file_name`` and ``source_format``
    are REQUIRED so every confirm produces an ``import_batches`` header
    row. They were previously optional, which silently disabled batch
    creation when the frontend forgot to send them (PR #247 P0).
    Pre-launch state, so no back-compat shim; the frontend must send
    both fields on every confirm.
    """

    account_id: int
    default_category_id: int
    rows: list[ImportConfirmRow] = Field(max_length=MAX_CONFIRM_ROWS)
    file_name: str = Field(min_length=1, max_length=255)
    # ``Literal`` so Pydantic surfaces a typed 422 at the wire boundary
    # instead of letting the service reach a ValidationError on unknown
    # values.
    source_format: Literal["csv", "ofx", "tab"]
    # TBD-737: one key per reviewed preview, generated by the client. A
    # repeated confirm with the same key (retry, double submit, replayed
    # request) resumes or replays that confirm instead of importing again.
    idempotency_key: str = Field(
        min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )

    model_config = ConfigDict(extra="forbid")


# ── Confirm Response ─────────────────────────────────────────────────────────


class ImportRowError(BaseModel):
    """Error detail for a single row that failed during import."""

    row_number: int
    error: str


class ImportConfirmResponse(BaseModel):
    """Result of the import execution.

    Counters sum to the total submitted rows:
      imported_count + paired_count + dropped_duplicate_count + bound_count
        + skipped_count + error_count == total_rows.
    """

    imported_count: int          # plain rows created via action == "create"
    paired_count: int = 0        # rows confirmed action == "pair_with_existing"
    dropped_duplicate_count: int = 0   # rows confirmed action == "drop_as_duplicate"
    bound_count: int = 0         # rows that settled a recurring occurrence (TBD-755)
    # Rows sent as "bind_occurrence" whose bind was refused at confirm; each was
    # imported as a plain row instead (counted in imported_count), never lost.
    bind_fallbacks: list[ImportRowError] = []
    skipped_count: int           # rows with skip=True
    error_count: int
    errors: list[ImportRowError]
    # L3.2 Wave 2B: ID of the ``import_batches`` row this confirm
    # created so the frontend can deep-link straight to
    # ``/import/{import_id}/reconcile``. ``None`` when no rows were
    # committed (every row errored, was skipped, or dropped).
    import_id: int | None = None
    # TBD-737: True when this response answers a repeat of an earlier
    # confirm with the same ``idempotency_key``. The counters are those of
    # the whole import, not of this call; no row was imported twice.
    replayed: bool = False


class ImportReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class ImportPage(ImportReference):
    offset: int = Field(default=0, ge=0, le=MAX_CONFIRM_ROWS)
