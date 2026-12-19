"""Verify that the trial-expiring email is gated by billing_ui_enabled.

When billing UI is hidden (pre-payment beta default), the user has no way
to act on a trial reminder, so we suppress the send entirely. PR B
2026-05-29 — spec section 1.
"""
import json
from unittest.mock import AsyncMock

import pytest

from app.services import subscription_service


@pytest.mark.asyncio
async def test_send_trial_email_safe_no_op_when_flag_off(monkeypatch):
    """When billing_ui_enabled=False, the trial reminder email is not sent."""
    monkeypatch.setattr(
        "app.services.subscription_service.settings.billing_ui_enabled",
        False,
    )
    sent = AsyncMock()
    monkeypatch.setattr(
        "app.services.subscription_service.send_trial_expiring_email",
        sent,
    )
    await subscription_service._send_trial_email_safe(
        email="u@x.com",
        days_left=3,
        org_name="Doe Household",
    )
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_send_trial_email_safe_sends_when_flag_on(monkeypatch):
    """When billing_ui_enabled=True, the trial reminder email IS sent."""
    monkeypatch.setattr(
        "app.services.subscription_service.settings.billing_ui_enabled",
        True,
    )
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "app.services.subscription_service.send_trial_expiring_email",
        sent,
    )
    await subscription_service._send_trial_email_safe(
        email="u@x.com",
        days_left=3,
        org_name="Doe Household",
    )
    sent.assert_called_once_with("u@x.com", 3, "Doe Household")


@pytest.mark.asyncio
async def test_trial_email_failure_logs_days_left_without_recipient(monkeypatch, log_lines):
    email = "trial-owner@example.com"
    monkeypatch.setattr(subscription_service.settings, "billing_ui_enabled", True)
    monkeypatch.setattr(
        subscription_service,
        "send_trial_expiring_email",
        AsyncMock(side_effect=RuntimeError(f"Delivery failed for {email}")),
    )

    await subscription_service._send_trial_email_safe(email, 3, "Doe Household")

    lines = log_lines()
    failed, = (line for line in lines if line["msg"] == "trial_reminder_email_failed")
    assert failed["days_left"] == 3
    assert email not in json.dumps(lines)
