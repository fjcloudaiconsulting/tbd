"""Snapshot + security tests for L5.6 brand-aligned email templates.

Covers the five customer email helpers in ``app.services.email_service``:

* send_password_reset_email
* send_mfa_email_code
* send_verification_email
* send_invitation_email
* send_trial_expiring_email

Tests assert:

* Brand-mandatory structure: inline chevron SVG, wordmark, brass CTA pill,
  light page background, tagline footer.
* Brand voice: no em-dashes, no emoji, no off-brand phrases ("AI-powered",
  "revolutionize", "effortlessly"), full product name appears.
* Plain-text fallback is provided and carries the link / code.
* Security: HTML-escaping for user-controlled fields (XSS), URL-encoding
  for tokens (no attribute escape), and dev-mode logging redacts the
  rendered body + token.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from app.services import email_service

# ─── Brand structural constants the templates MUST emit. ───
_CHEVRON_SIGNATURE = 'aria-label="The Better Decision"'
_CHEVRON_BRASS_PATH = "M 14 8 L 23 16 L 14 24"
_WORDMARK_TEXT = "The Better Decision"
_BRASS_HEX = "#D4A64A"
_INK_HEX = "#0B1F3A"
_TAGLINE = "There's no best decision. Only better ones."
_LIGHT_BG = "#f0f2f5"

_OFF_BRAND_PHRASES = (
    "ai-powered",
    "revolutionize",
    "effortlessly",
    "effortless",
    "limited time",
    "don't miss out",
)


# ─── Async send-helper harness ───
# The send_* helpers funnel into ``send_email``; we patch that to capture
# the rendered payload without going near Mailgun.


@pytest.fixture
def captured_send(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace ``send_email`` with a capture list and return that list."""
    captured: list[dict[str, Any]] = []

    async def _fake_send(
        to: str, subject: str, body_html: str, body_text: str | None = None
    ) -> bool:
        captured.append(
            {
                "to": to,
                "subject": subject,
                "body_html": body_html,
                "body_text": body_text,
            }
        )
        return True

    monkeypatch.setattr(email_service, "send_email", _fake_send)
    return captured


def _assert_brand_chrome(body_html: str) -> None:
    """Every customer email MUST carry the brand chrome."""
    assert _CHEVRON_SIGNATURE in body_html, "missing inline chevron mark"
    assert _CHEVRON_BRASS_PATH in body_html, "missing brass chevron stroke"
    assert _WORDMARK_TEXT in body_html, "missing wordmark"
    assert _BRASS_HEX in body_html, "missing brass accent"
    assert _INK_HEX in body_html, "missing brand ink color"
    assert _LIGHT_BG in body_html, "missing light page background"
    assert _TAGLINE in body_html, "missing locked tagline in footer"


def _assert_brand_voice(*texts: str) -> None:
    """No em-dashes, no off-brand phrases."""
    for t in texts:
        assert "—" not in t and "–" not in t, f"em/en-dash found in: {t[:80]}..."
        lowered = t.lower()
        for phrase in _OFF_BRAND_PHRASES:
            assert phrase not in lowered, f"off-brand phrase {phrase!r} in: {t[:80]}..."


# ─── Snapshot tests ───


@pytest.mark.asyncio
async def test_notification_email_includes_preferences_link(
    captured_send: list[dict[str, Any]],
):
    """Scheduler/generic notification emails carry a link to the notification
    preferences page so members can opt out of these notifications."""
    ok = await email_service.send_notification_email(
        to="member@example.com",
        title="Your budget period closed",
        body="Your budget period was closed and a new one started on 2026-08-01.",
        link_url="/budgets",
    )
    assert ok is True
    assert len(captured_send) == 1
    sent = captured_send[0]
    prefs_url = f"{email_service.settings.app_url}/settings/notifications"
    # HTML body: a clickable manage-preferences link
    assert prefs_url in sent["body_html"]
    assert "notification preferences" in sent["body_html"].lower()
    # plain-text alternative carries the same URL
    assert prefs_url in sent["body_text"]
    assert "notification preferences" in sent["body_text"].lower()
    _assert_brand_voice(sent["body_text"])


@pytest.mark.asyncio
async def test_password_reset_template(captured_send: list[dict[str, Any]]):
    ok = await email_service.send_password_reset_email(
        "user@example.com", "tok_abc123"
    )
    assert ok is True
    assert len(captured_send) == 1
    msg = captured_send[0]

    assert msg["to"] == "user@example.com"
    assert "password" in msg["subject"].lower()
    assert _WORDMARK_TEXT in msg["subject"]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])

    assert "Reset password" in msg["body_html"]
    assert "/reset-password?token=tok_abc123" in msg["body_html"]
    assert "1 hour" in msg["body_html"]

    # Plain-text fallback carries the link and the same expiry hint.
    assert msg["body_text"] is not None
    assert "/reset-password?token=tok_abc123" in msg["body_text"]
    assert "1 hour" in msg["body_text"]


@pytest.mark.asyncio
async def test_mfa_email_code_template(captured_send: list[dict[str, Any]]):
    ok = await email_service.send_mfa_email_code("user@example.com", "482915")
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])

    # Code rendered prominently in HTML and plain-text.
    assert "482915" in msg["body_html"]
    assert "482915" in msg["body_text"]
    assert "10 minutes" in msg["body_html"]

    # MFA email has no CTA button; the code IS the call-to-action.
    assert "border-radius:999px" not in msg["body_html"]


@pytest.mark.asyncio
async def test_verification_email_template(captured_send: list[dict[str, Any]]):
    ok = await email_service.send_verification_email(
        "user@example.com", "verifytoken123"
    )
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])

    assert "Confirm email" in msg["body_html"]
    assert "/verify-email?token=verifytoken123" in msg["body_html"]
    assert "/verify-email?token=verifytoken123" in msg["body_text"]


@pytest.mark.asyncio
async def test_signup_link_email_template(captured_send: list[dict[str, Any]]):
    """TBD-654: the "finish signing up" email for an address with no account."""
    ok = await email_service.send_signup_link_email("new@example.com", "signuptok123")
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])
    assert "/signup/complete?token=signuptok123" in msg["body_html"]
    assert "/signup/complete?token=signuptok123" in msg["body_text"]
    assert "1 hour" in msg["body_html"] and "1 hour" in msg["body_text"]


@pytest.mark.asyncio
async def test_existing_account_signup_email_template(captured_send: list[dict[str, Any]]):
    """TBD-654: the notice for an address that already has an account. It
    carries no token and names no username."""
    ok = await email_service.send_existing_account_signup_email("owner@example.com")
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])
    app_url = email_service.settings.app_url
    for body in (msg["body_html"], msg["body_text"]):
        assert f"{app_url}/login" in body
        assert f"{app_url}/forgot-password" in body
        assert "token=" not in body


@pytest.mark.asyncio
async def test_legacy_verification_email_template(captured_send: list[dict[str, Any]]):
    """TBD-654: an unverified account registered before email-first sign-up
    gets a fresh verification link, and is told to reset an unknown password."""
    ok = await email_service.send_legacy_verification_email("old@example.com", "legacytok")
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])
    assert "/verify-email?token=legacytok" in msg["body_html"]
    assert "/verify-email?token=legacytok" in msg["body_text"]
    sentence = "If you don't know this account's password, reset it first."
    assert sentence in msg["body_html"].replace("&#x27;", "'")
    assert sentence in msg["body_text"]


@pytest.mark.asyncio
async def test_invitation_email_template(captured_send: list[dict[str, Any]]):
    ok = await email_service.send_invitation_email(
        "guest@example.com",
        inviter_name="Alice Doe",
        org_name="Doe Household",
        accept_url="http://localhost/accept-invite?token=invtoken",
    )
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])

    assert "Alice Doe" in msg["body_html"]
    assert "Doe Household" in msg["body_html"]
    assert "Accept invitation" in msg["body_html"]
    assert "7 days" in msg["body_html"]
    assert "accept-invite?token=invtoken" in msg["body_text"]


@pytest.mark.asyncio
async def test_invitation_subject_carries_no_inviter_text(captured_send: list[dict[str, Any]]):
    """BE-06: the subject is the line a recipient trusts before opening the
    message, so neither the inviter's name nor the org name reaches it."""
    for inviter, org in (("Alice Doe", "Doe Household"), ("Bank Support", "Verify at evil")):
        await email_service.send_invitation_email(
            "guest@example.com",
            inviter_name=inviter,
            org_name=org,
            accept_url="http://localhost/accept-invite?token=invtoken",
        )
    first, second = captured_send[0]["subject"], captured_send[1]["subject"]
    assert first == second
    for text in ("Alice", "Doe", "Bank", "Verify", "evil"):
        assert text not in first


@pytest.mark.asyncio
async def test_member_removed_template(captured_send: list[dict[str, Any]]):
    """The org name is another member's text: escaped in the body, absent from
    the subject."""
    for org in ("Doe Household", "Verify <b>now</b>"):
        assert await email_service.send_member_removed_email("gone@example.com", org_name=org)
    plain, hostile = captured_send
    assert plain["to"] == "gone@example.com"

    _assert_brand_chrome(plain["body_html"])
    _assert_brand_voice(plain["subject"], plain["body_html"], plain["body_text"])

    for body in (plain["body_html"], plain["body_text"]):
        assert "Doe Household" in body
        assert "no longer sign in" in body.replace("\n", " ")
    assert plain["subject"] == hostile["subject"]
    assert "<b>now</b>" not in hostile["body_html"]
    assert "Verify &lt;b&gt;now&lt;/b&gt;" in hostile["body_html"]


@pytest.mark.asyncio
async def test_trial_expiring_template_plural(captured_send: list[dict[str, Any]]):
    ok = await email_service.send_trial_expiring_email(
        "user@example.com", days_left=3, org_name="Doe Household"
    )
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])

    assert "3 days" in msg["subject"]
    assert "Doe Household" in msg["body_html"]
    assert "Keep Pro" in msg["body_html"]
    assert "settings/billing" in msg["body_text"]


@pytest.mark.asyncio
async def test_trial_expiring_template_singular(
    captured_send: list[dict[str, Any]],
):
    await email_service.send_trial_expiring_email(
        "user@example.com", days_left=1, org_name="Doe Household"
    )
    msg = captured_send[0]
    assert "1 day" in msg["subject"]
    assert "1 days" not in msg["subject"]


@pytest.mark.asyncio
async def test_account_deleted_template(captured_send: list[dict[str, Any]]):
    ok = await email_service.send_account_deleted_email(
        "gone@example.com",
        username="gone",
    )
    assert ok is True
    msg = captured_send[0]

    _assert_brand_chrome(msg["body_html"])
    _assert_brand_voice(msg["subject"], msg["body_html"], msg["body_text"])

    assert msg["subject"] == (
        "[The Better Decision] Your account has been deleted"
    )
    assert "gone" in msg["body_html"]
    # Privacy: the acting administrator's email / IP must NOT leak to the
    # now-external recipient. Those identifiers live in the audit row only.
    assert "admin@platform.io" not in msg["body_html"]
    assert "admin@platform.io" not in msg["body_text"]
    assert "203.0.113.7" not in msg["body_html"]
    assert "203.0.113.7" not in msg["body_text"]


@pytest.mark.asyncio
async def test_account_deleted_escapes_username_for_xss(
    captured_send: list[dict[str, Any]],
):
    """Attacker-controlled username must be HTML-escaped in the body, and
    the actor's identity must not appear at all."""
    await email_service.send_account_deleted_email(
        "gone@example.com",
        username="<script>alert(1)</script>",
    )
    msg = captured_send[0]
    # The username is still rendered (greeting) but escaped.
    assert "<script>alert(1)</script>" not in msg["body_html"]
    assert "&lt;script&gt;" in msg["body_html"]
    # No actor email / IP disclosure path remains in either body.
    assert "@evil.io" not in msg["body_html"]
    assert "@evil.io" not in msg["body_text"]


# ─── Security tests ───


@pytest.mark.asyncio
async def test_invitation_escapes_inviter_and_org_for_xss(
    captured_send: list[dict[str, Any]],
):
    """Attacker-controlled inviter / org names must be HTML-escaped."""
    payload = '<script>alert(1)</script>'
    await email_service.send_invitation_email(
        "guest@example.com",
        inviter_name=payload,
        org_name=f'evil"{payload}',
        accept_url="http://localhost/accept-invite?token=t",
    )
    msg = captured_send[0]
    # Raw script tag must NOT appear inside the HTML body. (The subject is
    # plain-text per Mailgun semantics and is not HTML-rendered.)
    assert "<script>" not in msg["body_html"]
    # Escaped form is present.
    assert "&lt;script&gt;" in msg["body_html"]
    # The attribute-breaking quote in the org name should be escaped too.
    assert 'evil"' not in msg["body_html"]
    assert "evil&quot;" in msg["body_html"] or "evil&#34;" in msg["body_html"]


@pytest.mark.asyncio
async def test_token_is_url_encoded_in_query_string(
    captured_send: list[dict[str, Any]],
):
    """Token characters that could escape the query string are quoted."""
    # Token containing a quote-mark and an ampersand would otherwise let
    # an attacker pivot into another HTML attribute.
    bad_token = 'abc"&xss=1'
    await email_service.send_verification_email("user@example.com", bad_token)
    msg = captured_send[0]
    body = msg["body_html"]
    assert 'abc"&xss=1' not in body
    # quote_plus encodes " as %22, & as %26
    assert "abc%22%26xss%3D1" in body


@pytest.mark.asyncio
async def test_send_email_dev_mode_does_not_log_body_or_token(
    monkeypatch: pytest.MonkeyPatch, log_lines,
):
    """Dev mode logs the subject without the recipient, body or token."""
    # Force dev mode.
    monkeypatch.setattr(email_service.settings, "mailgun_api_key", "")

    ok = await email_service.send_email(
        "user@example.com",
        "Confirm your email for The Better Decision",
        '<a href="http://localhost/verify-email?token=SECRET_TOKEN_123">x</a>',
        "Open http://localhost/verify-email?token=SECRET_TOKEN_123",
    )
    assert ok is True

    # Every line the service wrote, as rendered (context and extras included).
    lines = log_lines()
    dev_events = [line for line in lines if line["msg"] == "email_sent_dev"]
    assert len(dev_events) == 1
    assert "user@example.com" not in json.dumps(lines)
    fields = {k: v for k, v in dev_events[0].items() if k not in ("ts", "level", "logger", "msg")}
    assert fields == {
        "subject": "Confirm your email for The Better Decision",
    }
    # Tokens must never appear anywhere in what was printed.
    assert "SECRET_TOKEN_123" not in json.dumps(lines)


@pytest.mark.asyncio
async def test_send_email_failure_does_not_log_body(
    monkeypatch: pytest.MonkeyPatch, log_lines,
):
    """A Mailgun transport failure must not log the recipient or rendered body."""
    monkeypatch.setattr(email_service.settings, "mailgun_api_key", "real-key")
    monkeypatch.setattr(email_service.settings, "mailgun_domain", "mg.example.com")
    monkeypatch.setattr(email_service.settings, "mailgun_region", "")

    class _BoomClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_BoomClient":
            return self

        async def __aexit__(self, *exc_info: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("delivery failed for user@example.com")

    monkeypatch.setattr(email_service.httpx, "AsyncClient", _BoomClient)

    ok = await email_service.send_email(
        "user@example.com",
        "Reset your The Better Decision password",
        '<a href="http://x/reset-password?token=SECRET_RESET">x</a>',
        "http://x/reset-password?token=SECRET_RESET",
    )
    assert ok is False
    lines = log_lines()
    fail_events = [line for line in lines if line["msg"] == "email_send_failed"]
    assert len(fail_events) == 1
    kw = fail_events[0]
    assert kw["subject"] == "Reset your The Better Decision password"
    assert kw["error_type"] == "RuntimeError"
    assert "user@example.com" not in json.dumps(lines)
    assert "body_html" not in kw and "body_text" not in kw
    assert "SECRET_RESET" not in json.dumps(lines)


@pytest.mark.asyncio
async def test_send_timeout_does_not_log_body(
    monkeypatch: pytest.MonkeyPatch, log_lines,
):
    """Same PII bound on the timeout event (TBD-266).

    A timed-out send no longer lands on ``email_send_failed`` — it has its
    own ``email_send_timeout`` event, because ``str(TimeoutError())`` is
    ``""`` and the shared handler would log a blank reason. That rename
    would otherwise walk the timeout path straight out of the sweep above,
    so this test checks the subject is logged without the recipient or the
    body, which carries the raw reset token.
    """
    monkeypatch.setattr(email_service.settings, "mailgun_api_key", "real-key")
    monkeypatch.setattr(email_service.settings, "mailgun_domain", "mg.example.com")
    monkeypatch.setattr(email_service.settings, "mailgun_region", "")

    class _TimeoutClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_TimeoutClient":
            return self

        async def __aexit__(self, *exc_info: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> Any:
            # Bare, exactly as ``asyncio.timeout`` raises it: str() is "".
            raise TimeoutError()

    monkeypatch.setattr(email_service.httpx, "AsyncClient", _TimeoutClient)

    ok = await email_service.send_email(
        "user@example.com",
        "Reset your The Better Decision password",
        '<a href="http://x/reset-password?token=SECRET_RESET">x</a>',
        "http://x/reset-password?token=SECRET_RESET",
    )
    assert ok is False
    lines = log_lines()
    timeout_events = [line for line in lines if line["msg"] == "email_send_timeout"]
    assert len(timeout_events) == 1
    kw = timeout_events[0]
    assert kw["subject"] == "Reset your The Better Decision password"
    assert "user@example.com" not in json.dumps(lines)
    assert "body_html" not in kw and "body_text" not in kw
    assert "SECRET_RESET" not in json.dumps(lines)


# ─── Bulk hygiene sweep over every template ───


@pytest.mark.asyncio
async def test_no_offbrand_phrases_anywhere(monkeypatch: pytest.MonkeyPatch):
    """Render every template once with realistic args and sweep all text."""
    captured: list[dict[str, Any]] = []

    async def _fake_send(
        to: str, subject: str, body_html: str, body_text: str | None = None
    ) -> bool:
        captured.append(
            {"subject": subject, "body_html": body_html, "body_text": body_text}
        )
        return True

    monkeypatch.setattr(email_service, "send_email", _fake_send)

    await email_service.send_password_reset_email("u@x.com", "tok")
    await email_service.send_mfa_email_code("u@x.com", "123456")
    await email_service.send_verification_email("u@x.com", "tok")
    await email_service.send_invitation_email(
        "u@x.com",
        inviter_name="Alice",
        org_name="Doe Household",
        accept_url="http://localhost/accept-invite?token=t",
    )
    await email_service.send_trial_expiring_email("u@x.com", 3, "Doe Household")

    assert len(captured) == 5
    for m in captured:
        _assert_brand_voice(m["subject"], m["body_html"], m["body_text"])
        # Strip HTML tags for a soft emoji sweep over the visible text.
        visible = re.sub(r"<[^>]+>", " ", m["body_html"])
        assert not re.search(r"[\U0001F300-\U0001FAFF]", visible), (
            f"emoji found in rendered HTML: {visible[:120]!r}"
        )
