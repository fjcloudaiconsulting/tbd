"""Import router -- CSV upload, preview, confirm, and reconciliation.

Wave 1 contract additions (2026-05-12, L3.2): OFX preview endpoint and
post-import reconciliation endpoint. L3.2 Wave 2B (this PR) replaces
the 501 reconciliation stub with a working state-machine handler. See
spec at ``~/.claude/projects/-Users-fjorge-src-pfv/specs/2026-05-12-l3-2-import-contracts.md``.
"""

from typing import Callable

import logging
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import registry
from app.auth.feature_deps import require_feature
from app.auth.pat import require_interactive_session
from app.deps import get_current_user, get_db
from app.models.user import User
from app.rate_limit import limiter
from app.rate_limit_overrides import dynamic_limit, load_rate_limit_overrides
from app.schemas.import_reconciliation import (
    ImportBatchDetail,
    ReconcileBatchRequest,
    ReconcileBatchResponse,
)
from app.schemas.import_schemas import (
    ImportConfirmRequest,
    ImportConfirmResponse,
    ImportPreviewResponse,
    ImportReference,
)
from app.services import import_preview, import_service, reconciliation_service
from app.services.exceptions import MissingCategoryTypeError, ValidationError
from app.services.import_abn_tab import parse_tab
from app.services.import_ofx_service import parse_ofx
from app.services.import_parser import ParsedRow, ParseError, parse_csv

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB

router = APIRouter(prefix="/api/v1/import", tags=["import"])


def _missing_category_type_response(exc: MissingCategoryTypeError) -> HTTPException:
    """Translate a Layer B preflight failure into a structured 400.

    Frontend reads ``detail.code`` to render a targeted message (e.g.
    "you have no expense category"). ``message`` is the fallback copy
    when the client doesn't recognize the code.
    """
    return HTTPException(
        status_code=400,
        detail={
            "code": "missing_category_type",
            "missing_types": exc.missing_types,
            "message": exc.message,
        },
    )


def _decode_tab_bytes(raw: bytes) -> str:
    """Decode ABN ``.TAB`` upload bytes: UTF-8, then cp1252 (Dutch accents).

    If both fail the upload is not text we can read; surface a clean 400
    rather than letting an unguarded decode raise an unhandled 500.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            raise ValidationError("File is not valid UTF-8 or Windows-1252 text")


def _decode_csv_bytes(raw: bytes) -> str:
    """Decode CSV upload bytes as UTF-8, tolerating a BOM.

    Undecodable bytes are a clean 400, as on the TAB path, rather than an
    unhandled ``UnicodeDecodeError`` 500.
    """
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValidationError("File is not valid UTF-8 text")


async def _read_upload(file: UploadFile) -> bytes:
    """Read an upload, never more than one byte past ``MAX_UPLOAD_BYTES``.

    BE-13: a bare ``file.read()`` copied the whole spooled part into memory
    before the size check ran. One byte past the cap is all the callers'
    ``>`` check needs, so an oversized upload costs at most the cap.
    """
    return await file.read(MAX_UPLOAD_BYTES + 1)


async def _preview_text_upload(
    *,
    file: UploadFile,
    account_id: int,
    current_user: User,
    db: AsyncSession,
    decode: Callable[[bytes], str],
    parse: Callable[[str], list[ParsedRow]],
    source_format: str,
) -> ImportPreviewResponse:
    """Shared scaffold for the text-based preview endpoints (CSV, TAB).

    Both read the upload, enforce the 5 MB cap, decode, parse, translate a
    ``ParseError`` into a 400 (with a ``Row N:`` prefix when the parser
    pinpoints the offending row), then run ``build_preview`` and surface a
    Layer-B ``MissingCategoryTypeError`` as a structured 400. Only the
    decode strategy, parser, and ``source_format`` differ.

    OFX is deliberately NOT routed through here: its size/row caps raise
    413 (not 400) from inside ``parse_ofx``, and it runs under an async
    parse timeout, so it keeps its own handler below.
    """
    raw = await _read_upload(file)
    if len(raw) > MAX_UPLOAD_BYTES:
        # The capped read no longer sees the whole file; Starlette counted it.
        size = file.size if file.size is not None else len(raw)
        raise ValidationError(
            f"File too large ({size} bytes, max {MAX_UPLOAD_BYTES // 1024 // 1024} MB)"
        )
    content = decode(raw)

    try:
        parsed_rows = parse(content)
    except ParseError as exc:
        detail = str(exc)
        if exc.row_number:
            detail = f"Row {exc.row_number}: {detail}"
        raise ValidationError(detail)

    try:
        return await import_service.build_preview(
            db,
            org_id=current_user.org_id,
            account_id=account_id,
            file_name=file.filename or f"unknown.{source_format}",
            parsed_rows=parsed_rows,
            source_format=source_format,
        )
    except MissingCategoryTypeError as exc:
        raise _missing_category_type_response(exc) from exc


# BE-07. A preview parses up to ``MAX_ROWS`` rows (OFX: ``ofx_max_rows``) and
# runs the duplicate / transfer detectors on each, so the three preview routes
# carry a per-client limit: generous for a person re-previewing a file, and
# tunable per org or user through the rate-limit override catalogue.
@router.post(
    "/preview",
    response_model=ImportPreviewResponse,
    dependencies=[Depends(load_rate_limit_overrides)],
)
@limiter.limit(dynamic_limit("import.preview", "30/minute"))
async def preview_import(
    request: Request,
    file: UploadFile = File(...),
    account_id: int = Form(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload a CSV file and get a preview with duplicate/transfer flags.

    The file is parsed in memory — no persistence happens at this stage.
    """
    return await _preview_text_upload(
        file=file,
        account_id=account_id,
        current_user=current_user,
        db=db,
        decode=_decode_csv_bytes,
        parse=parse_csv,
        source_format="csv",
    )


@router.post(
    "/tab/preview",
    response_model=ImportPreviewResponse,
    dependencies=[Depends(load_rate_limit_overrides)],
)
@limiter.limit(dynamic_limit("import.tab_preview", "30/minute"))
async def preview_tab_import(
    request: Request,
    file: UploadFile = File(...),
    account_id: int = Form(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload an ABN AMRO ``.TAB`` file and get a preview.

    Shares the text-upload scaffold with the CSV path (5 MB cap,
    ``ParseError`` row-prefixed 400, ``MissingCategoryTypeError`` 400). The
    only ABN-specific piece is the UTF-8 → cp1252 decode. Spec:
    ``specs/2026-06-09-abn-tab-import.md``.
    """
    return await _preview_text_upload(
        file=file,
        account_id=account_id,
        current_user=current_user,
        db=db,
        decode=_decode_tab_bytes,
        parse=parse_tab,
        source_format="tab",
    )


@router.post(
    "/handoff",
    dependencies=[Depends(require_feature(registry.AGENT_FEATURE_KEY)), Depends(load_rate_limit_overrides)],
)
@limiter.limit(dynamic_limit("import.handoff", "30/minute"))
async def share_preview(
    request: Request,
    body: ImportConfirmRequest, user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
) -> ImportReference:
    """Opt in to sharing these reviewed rows with the assistant."""
    return await import_preview.stage(db, user.org_id, user.id, body)


@router.get("/handoff", dependencies=[Depends(require_feature(registry.AGENT_FEATURE_KEY))])
async def read_preview(
    response: Response, preview_id: str = Header(pattern=r"^[a-f0-9]{64}$"),
    offset: int = Query(0, ge=0, le=10_000), user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """Keep the reference out of request URLs and the response out of caches."""
    response.headers["Cache-Control"] = "no-store"
    from app.routers.agent import _http

    try:
        args = {"preview_id": preview_id, "offset": offset}
        return (await registry.invoke(db, user, "imports_preview", args, channel="in_app"))["data"]
    except registry.ToolError as exc:
        raise _http(exc) from None


@router.post("/handoff/propose")
async def propose_import(
    body: ImportReference, user: User = Depends(require_interactive_session),
    db: AsyncSession = Depends(get_db),
):
    """Stage only. The normal browser action endpoint owns the decision."""
    from app.routers.agent import _http

    try:
        return (await registry.invoke(db, user, "imports_confirm", body.model_dump(), channel="in_app"))["data"]
    except registry.ToolError as exc:
        raise _http(exc) from None


@router.post("/confirm", response_model=ImportConfirmResponse)
async def confirm_import(
    body: ImportConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Execute the import -- create transactions for all confirmed rows.

    L3.2 Wave 2B: passes ``user_id`` so the service can stamp the
    ``import_batches.created_by_user_id`` column when grouping the
    imported rows under a fresh batch header.

    TBD-737: rows commit in chunks. A repeat with the same
    ``idempotency_key`` (required) resumes an interrupted confirm or
    returns the stored result with ``replayed=true``; the same key with
    different content is a 409.
    """
    return await import_service.execute_import(
        db,
        org_id=current_user.org_id,
        body=body,
        user_id=current_user.id,
    )


# ── L3.2 Wave 1 contract stubs ───────────────────────────────────────────────
# These endpoints exist to publish the OpenAPI shape so downstream Wave 2
# teams (OFX Parser, Reconciliation UI) can build against frozen contracts.
# Each stub returns 501 with a pointer to the L3.2 dispatch. Auth and
# org-scoping are wired so contract tests can assert them.


@router.post(
    "/ofx/preview",
    response_model=ImportPreviewResponse,
    dependencies=[Depends(load_rate_limit_overrides)],
)
@limiter.limit(dynamic_limit("import.ofx_preview", "30/minute"))
async def preview_ofx_import(
    request: Request,
    file: UploadFile = File(...),
    account_id: int = Form(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload an OFX 1.x SGML / 2.x XML file and get a preview.

    Same response shape as the CSV preview; OFX-only extras
    (``fitid``, ``bank_id``, ``account_type_ofx``) populate the
    nullable fields on each row. Contract spec at
    ``~/.claude/projects/-Users-fjorge-src-pfv/specs/2026-05-12-l3-2-import-contracts.md``
    §1. Bounds enforced in ``app.services.import_ofx_service``.
    """
    raw = await _read_upload(file)
    try:
        parsed_rows = await parse_ofx(raw, org_id=current_user.org_id)
    except ParseError as exc:
        raise ValidationError(str(exc))
    try:
        return await import_service.build_preview(
            db,
            org_id=current_user.org_id,
            account_id=account_id,
            file_name=file.filename or "unknown.ofx",
            parsed_rows=parsed_rows,
            source_format="ofx",
        )
    except MissingCategoryTypeError as exc:
        raise _missing_category_type_response(exc) from exc


@router.get(
    "/{import_id}",
    response_model=ImportBatchDetail,
)
async def get_import_batch(
    import_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the header + per-row state of an import batch.

    Powers the reconciliation inbox UI. Per-row payload includes the
    current ``reconciliation_state`` and a ``duplicate_warning`` flag
    (set when ``fitid`` matches a transaction outside this batch).
    """
    return await reconciliation_service.get_batch_detail(
        db,
        org_id=current_user.org_id,
        batch_id=import_id,
    )


@router.post(
    "/{import_id}/reconcile",
    response_model=ReconcileBatchResponse,
)
async def reconcile_import_batch(
    import_id: int,
    body: ReconcileBatchRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply state-machine transitions to rows in an import batch.

    Contract: ``specs/2026-05-12-l3-2-import-contracts.md`` §3. All
    transitions in a request commit atomically (one savepoint). The
    batch auto-closes when ``remaining_pending`` hits 0.

    Disallowed transitions return 409 with the source + target state in
    the detail (``ConflictError`` -> global handler). Bad payload
    (missing edits / match target, transaction belongs to a different
    batch) returns 400. Missing batch returns 404.
    """
    response = await reconciliation_service.reconcile_request(
        db,
        org_id=current_user.org_id,
        batch_id=import_id,
        request=body,
    )
    logger.info(
        "import.reconcile.applied",
        extra={
            "org_id": current_user.org_id,
            "batch_id": import_id,
            "actor_user_id": current_user.id,
            "transitioned": len(response.transitioned),
            "remaining_pending": response.remaining_pending,
            "batch_status": response.batch_status,
        },
    )
    return response
