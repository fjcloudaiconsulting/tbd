"""The retry the MySQL bind fences share with the no-database test of it (TBD-819).

Kept out of ``test_occurrence_bind_mysql``, which raises at import when
``OCCURRENCE_BIND_MYSQL_REQUIRED=1`` and the URL is unset: a test that needs no database must not
import a module gated on one.
"""
from __future__ import annotations

from sqlalchemy.exc import OperationalError

from app import logs


async def _retry_once(make):
    try:
        return await make()
    except OperationalError as exc:
        # A deadlock inside a SAVEPOINT surfaces as 1305 (MySQL rolled the whole transaction
        # back, so ROLLBACK TO SAVEPOINT finds nothing): count it as the error before it.
        errno = logs.mysql_errno(exc)
        if errno == logs.SAVEPOINT_DOES_NOT_EXIST:
            errno = logs.original_errno(exc)
        if errno not in (1213, 1205):
            raise
        return await make()
