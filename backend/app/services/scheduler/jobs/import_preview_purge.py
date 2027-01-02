"""Physically remove expired handoffs. Access checks expiry independently."""
import logging

from opentelemetry import trace
from sqlalchemy import delete

from app import tracing
from app._time import utcnow_naive
from app.database import async_session
from app.models.import_batch import ImportPreview

logger = logging.getLogger(__name__)


async def run_import_preview_purge(session_factory=async_session) -> None:
    try:
        async with session_factory() as db:
            await db.execute(delete(ImportPreview).where(ImportPreview.expires_at <= utcnow_naive()))
            await db.commit()
    except Exception as exc:  # noqa: BLE001 -- never stop the tick or log SQL parameters
        tracing.mark_error(trace.get_current_span(), exc)
        logger.error("scheduler.import_preview_purge.failed", extra={"error": type(exc).__name__})
