"""Temporary, user-selected statement rows. The upload never enters this store."""
import datetime
import hashlib
import json
import secrets

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app._time import utcnow_naive
from app.models.import_batch import ImportPreview
from app.schemas.import_schemas import ImportConfirmRequest, ImportReference
from app.services import import_service, transaction_service
from app.services.exceptions import NotFoundError, ValidationError

TTL = datetime.timedelta(minutes=15)
PAGE_ROWS = 20
MAX_BYTES = 1024 * 1024
UNAVAILABLE = "Import preview (expired, replaced or already used)"


def _reference(payload: dict) -> str:
    # Bind even non-displayed fields and the app replay key to this one share.
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def stage(
    db: AsyncSession, org_id: int, user_id: int, body: ImportConfirmRequest,
) -> ImportReference:
    if len(body.model_dump_json(exclude_defaults=True).encode()) > MAX_BYTES:
        raise ValidationError("This statement is too large to share. Finish importing in the app.")
    if not any(not row.skip for row in body.rows):
        raise ValidationError("Select at least one row.")
    await transaction_service.validate_account(db, body.account_id, org_id)
    payload = {"nonce": secrets.token_hex(32), "body": body.model_dump(mode="json", exclude_defaults=True)}
    ref = ImportReference(preview_id=_reference(payload))
    await db.execute(delete(ImportPreview).where(ImportPreview.user_id == user_id))
    db.add(ImportPreview(
        user_id=user_id, org_id=org_id, preview_id=ref.preview_id,
        expires_at=utcnow_naive() + TTL, payload=payload,
    ))
    await db.commit()
    return ref


async def load(
    db: AsyncSession, org_id: int, user_id: int, preview_id: str, *, lock: bool = False,
) -> tuple[ImportConfirmRequest, datetime.datetime]:
    query = select(ImportPreview).where(
        ImportPreview.user_id == user_id, ImportPreview.org_id == org_id,
        ImportPreview.preview_id == preview_id,
    ).execution_options(populate_existing=True)
    stored = await db.scalar(query.with_for_update() if lock else query)
    if stored is None or stored.expires_at <= utcnow_naive():
        raise NotFoundError(UNAVAILABLE)
    if not secrets.compare_digest(_reference(stored.payload), preview_id):
        raise NotFoundError(UNAVAILABLE)
    body = ImportConfirmRequest.model_validate(stored.payload["body"])
    if await import_service.find_keyed_batch(db, org_id, body.idempotency_key):
        raise NotFoundError(UNAVAILABLE)
    return body, stored.expires_at


def page(body: ImportConfirmRequest, offset: int) -> dict:
    active = [r for r in body.rows if not r.skip]
    end = offset + PAGE_ROWS
    return {
        "source_format": body.source_format, "account_id": body.account_id,
        "total": len(body.rows), "skipped": len(body.rows) - len(active),
        "next_offset": end if end < len(active) else None,
        "rows": [
            r.model_dump(mode="json", include={
                "row_number", "date", "description", "amount", "type", "action",
            })
            for r in active[offset:end]
        ],
    }


async def consume(db: AsyncSession, org_id: int, user_id: int, preview_id: str) -> dict:
    body, _ = await load(db, org_id, user_id, preview_id, lock=True)
    removed = await db.execute(delete(ImportPreview).where(
        ImportPreview.org_id == org_id, ImportPreview.user_id == user_id,
        ImportPreview.preview_id == preview_id, ImportPreview.expires_at > utcnow_naive(),
    ))
    if removed.rowcount != 1:
        raise NotFoundError(UNAVAILABLE)
    result = await import_service.apply_statement(db, org_id, user_id, body)
    return result.model_dump(mode="json")
