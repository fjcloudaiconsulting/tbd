"""Catalogue of endpoint patterns that the rate-limit override system
recognises (L4.10).

Why this exists. An override row carries a free-form
``endpoint_pattern`` string. Without a catalogue an operator can save
"transactiosn.list" (typo) or "ai.chat" (route doesn't exist yet) and
the override silently no-ops because no ``@limiter.limit`` decorator
in the codebase resolves against that string. The catalogue is the
single source of truth used to:

- 422-reject unknown / non-overridable patterns at the Pydantic schema
  layer.
- Populate the admin UI's pattern dropdown so an operator picks from a
  known-good list instead of typing.
- Document each pattern's default static limit and whether it is a
  pre-auth route (see ``PRE_AUTH_ENDPOINT_PATTERNS``).

How the catalogue maps to the codebase. Each entry corresponds to one
``@limiter.limit(...)`` or ``@limiter.shared_limit(...)`` decorator on a FastAPI route. The pattern
string is ``<router_module>.<short_action>`` chosen by the route
author (not derived from the function name) so renames stay tracked
here. When you add a new ``@limiter.limit(...)`` or ``@limiter.shared_limit(...)`` decorator, append the
matching pattern below. When you remove one, delete the pattern; an
override row referencing a removed pattern is harmless (it just
no-ops) but the catalogue must be truthful.

That instruction is no longer merely advisory: since TBD-353,
``backend/tests/test_rate_limit_catalogue_drift.py`` AST-walks every
router and fails when a decorator has no pattern, when a pattern has no
live decorator, or when a limit value changes without review. It had
drifted six times before that fence existed.

Two-tier split (architect-locked, 2026-05-22).
``OVERRIDABLE_ENDPOINT_PATTERNS`` lists the patterns where per-org or
per-user overrides ACTUALLY take effect at request time. These are
the only strings the schema layer accepts for create / update.
``PRE_AUTH_ENDPOINT_PATTERNS`` lists patterns whose decorator site
runs BEFORE the request has an authenticated identity (no Bearer JWT,
or only a cookie / one-time token). Those routes keep static
limits and never load overrides, so overrides for them would be no-op rows.
They are exposed via the catalogue endpoint so the admin UI can show
the full surface (and explain why those routes are not overridable),
but the schema validator rejects them with a typed 422 to prevent
operators creating no-op config.

To tune a pre-auth route's limit, edit the static slowapi decorator
default in code instead.
"""
from __future__ import annotations


# Patterns where per-org / per-user overrides ACTUALLY take effect at
# request time. These are the only patterns the schema layer accepts
# on create / update. Update this whenever a post-auth
# ``@limiter.limit(...)`` or ``@limiter.shared_limit(...)`` decorator is added or removed. Order is
# alphabetical for human readability.
OVERRIDABLE_ENDPOINT_PATTERNS: frozenset[str] = frozenset({
    # accounts router
    "accounts.adjust_balance",
    # admin_orgs router (TBD-585). Both routes carry ``{org_id}`` and so use
    # ``shared_limit``: a plain ``limit`` would bucket per concrete path and
    # give every target org a private budget.
    "admin_orgs.limit_override_delete",
    "admin_orgs.limit_override_set",
    # admin_users router (TBD-362 operator email recovery). Both routes sit
    # behind ``users.reset_credentials`` + ``require_interactive_session``, so
    # the decorator runs with an authenticated identity behind it.
    #
    # ⚠ Both use ``shared_limit``, NOT ``limit``, and that is load-bearing.
    # slowapi buckets a plain ``limit`` on ``request.url.path`` -- the
    # CONCRETE path (``limit_scope = lim.scope or endpoint``) -- so on a route
    # carrying ``{user_id}`` every target id gets its own private 10/hour
    # budget. Measured: request 11 to ``/users/99999/email-change`` 429s while
    # ``/users/99998`` is admitted immediately. The abuse this bound exists to
    # stop -- a stolen interactive superadmin session mass-repointing recovery
    # channels -- varies ``user_id`` BY DEFINITION, so a plain ``limit`` bounds
    # 10 attempts per victim and nothing in aggregate.
    #
    # ⚠ Still on the shared IP key, not per actor: the single
    # ``Limiter(key_func=rate_limit_key)`` cannot express a per-actor bound.
    # That part remains a deliberate subtraction, and it fails CLOSED when two
    # operators share an IP.
    "admin_users.email_change",
    # TBD-191 admin password-reset trigger: same {user_id} shared-bucket
    # reasoning as the two routes above.
    "admin_users.password_reset",
    "admin_users.pending_email_cancel",
    # agent router (TBD-577). ``shared_limit`` because both routes carry
    # ``{action_id}``: a plain ``limit`` would bucket per concrete path.
    "agent.cancel",
    "agent.chat",  # TBD-560, no path param: plain ``limit``
    "agent.confirm",
    "agent.revert",  # TBD-589, ``{action_id}`` path param: ``shared_limit``
    # agent_tokens router (TBD-578). Mint is ``dynamic_limit`` (IP); the
    # path-param routes use ``shared_limit`` for the same reason as above.
    "agent_tokens.mint",
    "agent_tokens.org_revoke",
    "agent_tokens.revoke",
    "agent_tokens.revoke_all",
    "agent_tokens.update",
    # ai_budget and ai_forecast routers (TBD-882, TBD-884). Keyed per user
    # (``user_rate_limit_key``).
    "ai_budget.suggest",
    "ai_forecast.suggest",
    # api-tokens router (superadmin PAT mint)
    "api_tokens.mint",
    # auth router (post-auth resend, requires get_current_user)
    "auth.resend_verification",
    # TBD-346. Post-auth: the route is interactive-session gated, so its
    # decorator runs with an identity behind it.
    #
    "auth.sso_stepup_initiate",
    # feedback router
    "feedback.submit",
    # import router (BE-07): the three file-preview routes, no path params,
    # so a plain ``limit`` each.
    "import.ofx_preview",
    "import.preview",
    "import.tab_preview",
    # oauth router (TBD-587). The consent decision is a credential mint,
    # JWT + interactive session; no path param, so a plain ``limit``.
    "oauth.authorize",
    # org_members router. Backfilled by TBD-353: the decorator has
    # existed without a pattern, so no override for it could be stored.
    "org_members.invite",  # BE-06, no path param: plain ``limit``
    "org_members.remove_member",
    # onboarding router
    "onboarding.complete",
    "onboarding.restart_tour",
    "onboarding.seed_demo",
    # orgs router
    "orgs.rename",
    # reports router. ``sankey_query`` is a SECOND decorator that was
    # sharing ``reports.query``'s pattern; backfilled by TBD-353 so the
    # two are separately addressable.
    "reports.query",
    "reports.sankey_query",
    # scenarios router (TBD-726): the engine routes, and the lifecycle's
    # start and finish (TBD-602). Keyed per user (``user_rate_limit_key``),
    # not per IP. Simulate, start, finish and the purchase schedule carry
    # ``{scenario_id}``, so they use ``shared_limit``.
    "scenarios.compare",
    "scenarios.finish",
    "scenarios.projection",
    "scenarios.projection_compare",
    "scenarios.purchase_schedule",
    "scenarios.simulate",
    "scenarios.start",
    # tags router (BE-18): the two routes that create tags. The transaction
    # route carries ``{transaction_id}``, so it uses ``shared_limit``.
    "tags.create",
    "tags.set_transaction_tags",
    # users router
    "users.cancel_pending_email",
    "users.change_password",
    "users.update_profile",
})


# Patterns whose decorator site runs BEFORE the request has an
# authenticated identity. These routes keep static limits and never
# load overrides. Exposed via the catalogue endpoint
# (so the admin UI can render an informational list) but NOT accepted
# by the schema validator: overrides for these would create no-op
# rows that confuse operators. Tune via the slowapi decorator in code.
PRE_AUTH_ENDPOINT_PATTERNS: frozenset[str] = frozenset({
    "auth.check_username",
    "auth.forgot_password",
    # TBD-353 added the next five. All five routes are on the closed
    # public-endpoint allowlist and all five were unlimited; three of
    # them (logout and the two OAuth callbacks) wrote an ``audit_events``
    # row on a fully anonymous call.
    "auth.google_callback",
    "auth.google_login",
    "auth.login",
    "auth.logout",
    "auth.mfa_email_code",
    "auth.mfa_email_verify",
    "auth.mfa_recovery",
    "auth.mfa_verify",
    # BE-10. Keyed on the refresh cookie's session family, not the IP (the
    # decorator passes its own ``key_func``); a cookie that does not verify
    # falls back to the per-IP key.
    "auth.refresh",
    "auth.register",
    "auth.resend_verification_public",
    "auth.reset_password",
    # TBD-654 email-first sign-up: both legs run before any account exists.
    "auth.signup_complete",
    "auth.signup_start",
    "auth.sso_stepup_callback",
    "auth.verify",
    "auth.verify_email",
    # oauth router (TBD-587): open DCR and the token endpoint. Coarse IP
    # ceilings only; the real limits are keyed on the host/pool and on the
    # credential inside the handlers.
    "oauth.register",
    "oauth.token",
    "org_members.accept_invitation",
    "org_members.preview_invitation",
    # Backfilled by TBD-353. These two decorators pre-date this
    # catalogue entry and had none, which made the module's own
    # "single source of truth" claim false and left the admin UI's
    # dropdown implying the routes were unlimited.
    "security.csp_report",
    "webhooks.mailgun",
})


# Convenience union for code paths that need the full surface (docs,
# audits, drift checks against ``@limiter.limit(...)`` or ``@limiter.shared_limit(...)`` decorators in
# the routers). The schema validator does NOT use this set; it uses
# ``OVERRIDABLE_ENDPOINT_PATTERNS`` exclusively.
ALL_KNOWN_ENDPOINT_PATTERNS: frozenset[str] = (
    OVERRIDABLE_ENDPOINT_PATTERNS | PRE_AUTH_ENDPOINT_PATTERNS
)


def is_overridable_pattern(pattern: str) -> bool:
    """Return True iff ``pattern`` may be persisted as an override.

    The schema validator calls this. Pre-auth patterns and unknown
    typos both return False; the validator distinguishes between
    them by checking ``PRE_AUTH_ENDPOINT_PATTERNS`` membership for a
    more specific error code.
    """
    return pattern in OVERRIDABLE_ENDPOINT_PATTERNS


def sorted_overridable_patterns() -> list[str]:
    """Overridable catalogue as a sorted list. Used by the GET
    catalogue endpoint so the admin UI dropdown is deterministic
    across requests.
    """
    return sorted(OVERRIDABLE_ENDPOINT_PATTERNS)


def sorted_pre_auth_patterns() -> list[str]:
    """Pre-auth catalogue as a sorted list. Surfaced via the
    catalogue endpoint so the admin UI can display the full surface
    even though these patterns are not selectable.
    """
    return sorted(PRE_AUTH_ENDPOINT_PATTERNS)
