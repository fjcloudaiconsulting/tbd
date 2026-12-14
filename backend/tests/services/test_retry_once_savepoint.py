"""TBD-819: the MySQL bind fences retry a deadlock victim once. Inside a SAVEPOINT the victim's
error is 1305 (the transaction, and the savepoint with it, is already gone), so ``_retry_once``
must read it as the 1213/1205 before it. No database needed: the errors are built by hand."""
import pymysql
import pytest
from sqlalchemy.exc import OperationalError

from tests.services.test_occurrence_bind_mysql import _retry_once


def _driver(errno: int) -> pymysql.err.OperationalError:
    return pymysql.err.OperationalError(errno, "x")


def _after(first: int, then: int) -> OperationalError:
    """``then`` raised by ROLLBACK TO SAVEPOINT while ``first`` was being handled."""
    try:
        try:
            raise OperationalError("UPDATE ...", {}, _driver(first))
        except OperationalError:
            raise OperationalError("ROLLBACK TO SAVEPOINT sa_savepoint_1", None, _driver(then)) from None
    except OperationalError as error:
        return error


def _attempts(*errors: BaseException):
    calls = []

    async def make():
        calls.append(1)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return "ok"

    return make, calls


@pytest.mark.parametrize("first", [1213, 1205])
async def test_a_1305_after_a_deadlock_or_lock_wait_is_retried(first):
    make, calls = _attempts(_after(first, 1305))

    assert await _retry_once(make) == "ok"
    assert len(calls) == 2


@pytest.mark.parametrize("error", [OperationalError("SELECT 1", {}, _driver(1305)), _after(2013, 1305)])
async def test_a_1305_with_no_deadlock_before_it_is_raised(error):
    make, calls = _attempts(error)

    with pytest.raises(OperationalError):
        await _retry_once(make)
    assert len(calls) == 1


async def test_a_plain_1213_is_still_retried_once_and_a_second_failure_raises():
    deadlock = OperationalError("UPDATE ...", {}, _driver(1213))
    make, calls = _attempts(deadlock, deadlock)

    with pytest.raises(OperationalError):
        await _retry_once(make)
    assert len(calls) == 2
