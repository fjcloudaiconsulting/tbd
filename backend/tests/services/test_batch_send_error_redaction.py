"""A failed batch send never carries the provider's error text (TBD-825).

``send_batch`` turns an exception into a ``BatchSendResult.reason`` that the
drain stores in ``email_broadcast_recipients.error`` and logs. A provider's
error text can quote recipient addresses or request data, so the reason holds
``tracing.error_summary(exc)`` plus the HTTP status, never ``str(exc)``.
Same class as TBD-815 and TBD-823.

The fence raises an error whose message holds ``SECRET`` on the real
``send_batch`` path (the drain end of this is in ``test_broadcast_drain.py``)
and checks both the returned reason and every log record. Each leak check is
paired with an assertion that the disposition and the operator-facing meaning
are unchanged, so an implementation that blanked the reason would fail too.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.services import email_service
from app.services.email_service import SendDisposition

SECRET = "SECRET-quoted-recipient-leak@provider.example"

_REAL_ASYNC_CLIENT_INIT = httpx.AsyncClient.__init__


def _prod_mailgun(monkeypatch) -> None:
    monkeypatch.setattr(email_service.settings, "mailgun_api_key", "key-123")
    monkeypatch.setattr(email_service.settings, "mailgun_domain", "mg.example.com")
    monkeypatch.setattr(email_service.settings, "mailgun_region", "eu")
    monkeypatch.setattr(
        email_service.settings, "email_from", "TBD <no-reply@mg.example.com>"
    )


def _install_exploding_transport(monkeypatch, exc: BaseException) -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        raise exc

    transport = httpx.MockTransport(_handler)

    def _patched_init(self, *args, **kwargs):
        kwargs["transport"] = transport
        _REAL_ASYNC_CLIENT_INIT(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.eu.mailgun.net/v3/mg/messages")
    response = httpx.Response(status, request=request, text=SECRET)
    return httpx.HTTPStatusError(f"{status} for {SECRET}", request=request, response=response)


async def _send(monkeypatch, exc: BaseException):
    _prod_mailgun(monkeypatch)
    _install_exploding_transport(monkeypatch, exc)
    return await email_service.send_batch(
        ["alice@acme.io"], "An update", "<p>hi</p>", "hi", {}, broadcast_id=7
    )


@pytest.mark.asyncio
async def test_rejected_reason_has_class_and_status_but_not_the_message(
    monkeypatch, log_lines
) -> None:
    result = await _send(monkeypatch, _status_error(400))

    assert result.disposition is SendDisposition.REJECTED
    assert result.reason == (
        "Mailgun did not accept the batch (HTTPStatusError status=400); "
        "nothing was queued"
    )
    assert "SECRET" not in result.reason
    assert "SECRET" not in json.dumps(log_lines())


@pytest.mark.asyncio
async def test_indeterminate_reason_has_class_and_status_but_not_the_message(
    monkeypatch, log_lines
) -> None:
    result = await _send(monkeypatch, _status_error(502))

    assert result.disposition is SendDisposition.INDETERMINATE
    assert result.reason == (
        "the batch send did not complete (HTTPStatusError status=502) and "
        "Mailgun's answer is unknown, so these rows are NOT re-sent"
    )
    assert "SECRET" not in json.dumps(log_lines())


@pytest.mark.asyncio
async def test_connect_failure_reason_has_the_class_only(
    monkeypatch, log_lines
) -> None:
    """No response, so no status: the class alone, still without the message."""
    result = await _send(monkeypatch, httpx.ConnectError(f"cannot reach {SECRET}"))

    assert result.disposition is SendDisposition.REJECTED
    assert result.reason == (
        "Mailgun did not accept the batch (ConnectError); nothing was queued"
    )
    assert "SECRET" not in json.dumps(log_lines())


@pytest.mark.asyncio
async def test_unrecognised_failure_reason_has_the_class_only(
    monkeypatch, log_lines
) -> None:
    result = await _send(monkeypatch, RuntimeError(f"boom {SECRET}"))

    assert result.disposition is SendDisposition.INDETERMINATE
    assert result.reason == (
        "the batch send did not complete (RuntimeError) and Mailgun's answer "
        "is unknown, so these rows are NOT re-sent"
    )
    assert "SECRET" not in json.dumps(log_lines())
