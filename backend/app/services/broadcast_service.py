"""Superadmin email broadcast service (spec ``2026-07-18-admin-email-broadcast-design.md``).

This module grows across Tasks 2-4 of the implementation plan.

- ``count_segment`` — live COUNT for a segment, used both for the
  draft's advertised ``recipient_count`` and for the send-time
  recipient-cap check.
- ``iter_segment_users`` — the rows materialization will snapshot into
  ``email_broadcast_recipients`` in a later task.
- ``render_email`` (Task 3) — per-recipient HTML + text render of the
  admin-authored ``body_template``.
- ``materialize_recipients`` (Task 3) — snapshots the segment into
  ``EmailBroadcastRecipient`` rows at send time.
- ``build_batch_bodies`` / ``build_recipient_variables`` (2026-07-19
  batch-sending revision, MA1/MA2) — the Mailgun batch-send primitives:
  translate ``body_template`` into ``%recipient.*%``-tokenized HTML/text
  and build the per-recipient ``recipient-variables`` map. ``render_email``
  is unchanged and stays the dry-run renderer AND the batch-parity oracle
  (MA3).

``active_verified`` is, per Ruling 10, the only segment v1 accepts —
any other value is an app-level ``ValueError`` before it ever reaches
the DB (there is no promotional/re-engagement audience without an
unsubscribe + suppression mechanism first).
"""
from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Sequence

import logging
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models.email_broadcast import (
    SEGMENT_ACTIVE_VERIFIED,
    BroadcastStatus,
    EmailBroadcast,
    EmailBroadcastRecipient,
    RecipientStatus,
)
from app.models.user import User
from app.services.email_service import (
    BatchSendResult,
    SendDisposition,
    send_batch,
    send_failure_summary,
)
from app import tracing

logger = logging.getLogger(__name__)

# Static account-context footer for every broadcast email (Ruling 11 /
# spec "Email content"). No user-controlled content, so no escaping needed,
# but it is still routed through both the HTML and text renders verbatim.
_FOOTER_TEXT = "You're receiving this because you have a The Better Decision account."


def _html_paragraphs(escaped_text: str) -> str:
    """Render already-HTML-escaped text into paragraph markup.

    ``body_template`` is authored as plain text with blank lines between
    paragraphs (``\\n\\n``) and occasional single newlines. HTML collapses
    all newlines to whitespace, so without this the whole body renders as
    one run-on block. Here: blank-line-separated blocks become
    ``<p>...</p>``; single newlines inside a block become ``<br>``.

    Input MUST already be ``html.escape``-d — this only adds ``<p>``/``<br>``
    tags, it never escapes. Kept as a shared helper so ``render_email``
    (dry-run) and ``build_batch_bodies`` (real send) paragraph-format
    identically, preserving MA3 byte-parity: the Mailgun token and the
    substituted name are both newline-free inline text, so paragraph
    boundaries are identical whether the name is substituted before or after
    this runs.
    """
    blocks = re.split(r"\n[ \t]*\n", escaped_text)
    out = []
    for block in blocks:
        block = block.strip("\n")
        if not block.strip():
            continue
        out.append("<p>" + block.replace("\n", "<br>") + "</p>")
    return "".join(out)


def _require_known_segment(segment: str) -> None:
    if segment != SEGMENT_ACTIVE_VERIFIED:
        raise ValueError(f"unknown broadcast segment: {segment!r}")


async def count_segment(db: AsyncSession, segment: str) -> int:
    """Return the live count of users targeted by ``segment``.

    Raises ``ValueError`` for any segment other than
    ``SEGMENT_ACTIVE_VERIFIED`` (Ruling 10).
    """
    _require_known_segment(segment)
    result = await db.execute(
        select(func.count())
        .select_from(User)
        .where(User.is_active.is_(True), User.email_verified.is_(True))
    )
    return int(result.scalar_one())


async def iter_segment_users(
    db: AsyncSession, segment: str
) -> Sequence[tuple[int, str, str | None]]:
    """Return ``(user_id, email, first_name)`` for every user in ``segment``.

    Materialization (a later task) snapshots these tuples into
    ``EmailBroadcastRecipient`` rows. Raises ``ValueError`` for any
    segment other than ``SEGMENT_ACTIVE_VERIFIED`` (Ruling 10).
    """
    _require_known_segment(segment)
    result = await db.execute(
        select(User.id, User.email, User.first_name)
        .where(User.is_active.is_(True), User.email_verified.is_(True))
        .order_by(User.id)
    )
    return [tuple(row) for row in result.all()]


def render_email(body_template: str, first_name: str | None) -> tuple[str, str]:
    """Render one recipient's broadcast email as ``(html, text)``.

    ``body_template`` is admin-authored copy that may contain the literal
    ``{first_name}`` token. Substitution goes through ``str.replace`` —
    **never** ``str.format()`` (Ruling 11) — so a stray ``{`` or ``}``
    elsewhere in the operator's copy can't raise ``KeyError`` or open a
    format-string vector.

    The greeting name falls back to ``"there"`` when the recipient has no
    first name on file. Both the name and the body template are
    HTML-escaped for the HTML path, since ``body_template`` is
    admin-authored free text, not a trusted literal; the text path keeps
    everything raw. A static account-context footer is appended to both.
    """
    name = first_name or "there"

    # Text path: raw name, raw body, plain footer.
    text_body = body_template.replace("{first_name}", name)
    text = f"{text_body}\n\n{_FOOTER_TEXT}"

    # HTML path: escape the body template as literal text FIRST (html.escape
    # leaves braces untouched, so the {first_name} token survives intact),
    # then substitute in the escaped name. This way user-controlled and
    # admin-authored content are both escaped before ever reaching the
    # shell markup below.
    name_safe = html.escape(name)
    body_html = html.escape(body_template).replace("{first_name}", name_safe)
    html_out = (
        "<html><body>"
        f"{_html_paragraphs(body_html)}"
        "<hr>"
        f"<p>{_FOOTER_TEXT}</p>"
        "</body></html>"
    )
    return html_out, text


# ─── Batch-sending primitives (2026-07-19 revision, MA1/MA2) ───
#
# Mailgun batch sending substitutes ``recipient-variables`` across the WHOLE
# payload (not just inside a designated placeholder), so a stray literal
# ``%`` anywhere in operator copy, the shared shell, or the footer is a
# hazard: Mailgun would either leave it alone (harmless) or, if it happens
# to match ``%recipient.<key>%`` for a key we didn't populate, drop the
# token silently. ``_assert_only_known_tokens`` is the send-time guard
# (MA1): it raises before anything reaches Mailgun.

_RECIPIENT_TOKEN_RE = re.compile(r"%recipient\.\w+%")
_KNOWN_RECIPIENT_TOKENS = frozenset(
    {"%recipient.first_name_html%", "%recipient.first_name_text%"}
)


def _assert_only_known_tokens(payload: str) -> None:
    """Raise ``ValueError`` if ``payload`` carries any ``%...%`` sequence
    other than the two known Mailgun recipient tokens (MA1).

    Two checks: (1) every ``%recipient.<word>%``-shaped match must be one
    of the two known tokens — an unexpected one (a typo, or a future
    variable we didn't populate) is refused outright; (2) after removing
    the known-token matches, no bare ``%`` may remain — that would be a
    stray operator ``%`` (e.g. "50% off") that Mailgun's substitution pass
    could otherwise mishandle.
    """
    for match in _RECIPIENT_TOKEN_RE.finditer(payload):
        token = match.group(0)
        if token not in _KNOWN_RECIPIENT_TOKENS:
            raise ValueError(
                "broadcast body contains an unexpected Mailgun recipient "
                f"token {token!r}; only {sorted(_KNOWN_RECIPIENT_TOKENS)} "
                "are populated in recipient-variables"
            )
    stray = _RECIPIENT_TOKEN_RE.sub("", payload)
    if "%" in stray:
        raise ValueError(
            "broadcast body contains a stray '%' character; Mailgun batch "
            "sending substitutes recipient-variables across the whole "
            "payload, so a literal '%' in operator copy is a hazard — "
            "rephrase or escape it before sending"
        )


# Public alias: the router's send gate validates the SUBJECT with the same
# MA1 guard the drain applies, so the operator gets a synchronous 422 instead
# of a background drain failure.
assert_only_known_tokens = _assert_only_known_tokens


def build_batch_bodies(body_template: str) -> tuple[str, str]:
    """Build the ``(html, text)`` bodies for ONE Mailgun batch-sending call
    (MA1), carrying Mailgun recipient tokens instead of a rendered name.

    The operator still authors with the literal ``{first_name}`` token
    (same ``body_template`` as ``render_email``). Here we translate it:
    ``%recipient.first_name_html%`` in the HTML part (Mailgun substitutes
    the per-recipient, already-escaped value at send time — see
    ``build_recipient_variables``), ``%recipient.first_name_text%`` in the
    text part. Both parts are wrapped in the SAME shell + footer as
    ``render_email`` so a dry-run (``render_email``) and a real batch send
    are byte-for-byte comparable once Mailgun's substitution is simulated
    (MA3).

    Raises ``ValueError`` (via ``_assert_only_known_tokens``) if the
    resulting payload carries any stray ``%`` or an unrecognized
    ``%recipient.*%`` token — this MUST run before the body ever reaches
    Mailgun (MA1).
    """
    # HTML path: escape the whole body template as literal text FIRST (this
    # is the single html.escape call the revision calls out as "static,
    # shared across the batch" — no per-recipient escaping happens here),
    # then substitute in the HTML recipient token.
    body_html_escaped = html.escape(body_template)
    body_html_tokenized = body_html_escaped.replace(
        "{first_name}", "%recipient.first_name_html%"
    )
    html_out = (
        "<html><body>"
        f"{_html_paragraphs(body_html_tokenized)}"
        "<hr>"
        f"<p>{_FOOTER_TEXT}</p>"
        "</body></html>"
    )

    # Text path: raw body template, text recipient token, plain footer.
    body_text_tokenized = body_template.replace(
        "{first_name}", "%recipient.first_name_text%"
    )
    text_out = f"{body_text_tokenized}\n\n{_FOOTER_TEXT}"

    _assert_only_known_tokens(html_out)
    _assert_only_known_tokens(text_out)

    return html_out, text_out


def build_recipient_variables(recipients) -> dict[str, dict[str, str]]:
    """Build the Mailgun ``recipient-variables`` map for a batch (MA2).

    ``recipients`` is an iterable of either ``(email, first_name)`` tuples
    or objects carrying ``.email`` / ``.first_name`` attributes (e.g.
    ``EmailBroadcastRecipient`` rows). Returns
    ``{email: {"first_name_html": ..., "first_name_text": ...}}`` keyed by
    the EXACT snapshot email string, so the same value is usable both as a
    ``to_list`` entry and as this map's key.

    The "there" fallback for a missing ``first_name`` is applied HERE, in
    the map — never baked into the ``%recipient.*%`` token itself — so
    ``first_name_html`` is the HTML-escaped value (Mailgun substitutes it
    raw into ``build_batch_bodies``' already-escaped shell) and
    ``first_name_text`` stays the raw value.
    """
    variables: dict[str, dict[str, str]] = {}
    for recipient in recipients:
        if isinstance(recipient, tuple):
            email, first_name = recipient
        else:
            email, first_name = recipient.email, recipient.first_name
        name = first_name or "there"
        variables[email] = {
            "first_name_html": html.escape(name),
            "first_name_text": name,
        }
    return variables


async def materialize_recipients(db: AsyncSession, broadcast: EmailBroadcast) -> int:
    """Snapshot the broadcast's segment into ``PENDING`` recipient rows.

    Reads ``(user_id, email, first_name)`` via ``iter_segment_users`` for
    ``broadcast.segment`` and inserts one ``EmailBroadcastRecipient`` per
    user with ``status=PENDING``. Sets ``broadcast.total_recipients`` to
    the count and returns it. Does not commit; the caller commits.
    """
    rows = await iter_segment_users(db, broadcast.segment)
    for user_id, email, first_name in rows:
        db.add(
            EmailBroadcastRecipient(
                broadcast_id=broadcast.id,
                user_id=user_id,
                email=email,
                first_name=first_name,
                status=RecipientStatus.PENDING,
            )
        )
    broadcast.total_recipients = len(rows)
    return len(rows)


# ─── Send-drain engine (Mailgun BATCH sending — 2026-07-19 revision, R1-R5) ───
#
# The drain now iterates BATCHES, not rows: each iteration SELECTs up to
# ``min(broadcast_batch_size, 1000)`` eligible rows ORDER BY id, re-checks the
# segment per row, then hands the survivors to ONE ``send_batch`` Mailgun call
# with a ``recipient-variables`` map. ``sent`` is repurposed (R1, Model A, no
# enum change / no migration) to mean **"accepted by Mailgun for delivery"**
# (the per-batch 2xx), NOT "delivered" — true per-recipient delivery status only
# arrives via the deferred bounce/complaint webhooks. UI/response copy MUST
# label ``sent_count`` as "Queued" / "Accepted for delivery".
#
# Claim-BEFORE-send (R2). Each batch is claimed to ``sent`` (``attempts+1``,
# ``sent_at=NOW()``, and — TBD-330 — ``error=NULL``, discarding the previous
# attempt's verdict) in ONE UPDATE and COMMITTED *before* the Mailgun call.
#
# ⚠ SUPERSEDED BY TBD-330: this note used to read "a non-2xx result reverts
# exactly that batch ``sent → failed`` with an error". It no longer does, and
# the difference is the whole point of TBD-330. ``send_batch`` now returns a
# typed ``BatchSendResult`` and ONLY a ``REJECTED`` disposition reverts the
# batch, because only ``REJECTED`` asserts Mailgun did not take the message.
# An ``INDETERMINATE`` result — the aggregate deadline, a read timeout, a
# 5xx — is ALSO non-2xx and deliberately leaves the rows ``sent``, recording
# the reason in ``error`` instead. Reverting those would invite an operator's
# Resume click to duplicate a batch Mailgun may already be delivering. The
# full three-way table lives at step (5) of ``_run_drain_loop``.
#
# This favours the never-double-send invariant, which is what matters for real
# customer email. The accepted residual (documented per R2): a crash between the
# claim commit and a successful Mailgun receipt leaves an in-flight batch marked
# ``sent`` but possibly undelivered — it is NOT retried by ``resume``.
# Reconciliation, if ever needed, is via the per-batch ``broadcast_batch_sent`` /
# ``broadcast_batch_failed`` log (MA5).
#
# Never double-send (R2), with several backend replicas (INFRA-177: production
# runs two). The guard that holds ACROSS processes is the per-batch claim in
# ``_drain`` (step 3): one UPDATE moves the batch's rows from the expected
# status(es) (pending, or pending/failed on resume) to ``sent`` and its rowcount
# must equal the batch size. A concurrent drain on another pod that SELECTed an
# overlapping batch blocks on InnoDB's row locks, re-reads those rows as
# ``sent``, matches fewer, rolls back and skips the batch, so no recipient is
# mailed twice. Two further guards only cut down wasted work:
#   1. the in-process ``_ACTIVE_DRAINS`` registry (below), shared by
#      ``launch_drain`` and ``launch_resume``, so a second launch for the same
#      id IN THIS PROCESS is a no-op (another replica is not seen); and
#   2. the ``draft → sending`` CAS in the router (Ruling 3a) gates the SEND
#      entry only; resume has no status gate, so a resume can overlap a live
#      send on another pod (still safe, by the claim above).
# The broadcast counters are recomputed from the authoritative row states
# (never bumped incrementally), so retries and overlaps cannot inflate them;
# with two pods draining one id, the stored counters can briefly lag (last
# writer wins) until the next recompute.

# Broadcast ids with a live in-process drain (Ruling 3b). A second launch for
# an id already draining is a no-op.
_ACTIVE_DRAINS: set[int] = set()
# Strong references to the tracked drain tasks so the GC cannot collect a task
# mid-flight (Ruling 1). The done-callback discards from both sets.
_DRAIN_TASKS: set[asyncio.Task] = set()


def _launch(
    session_factory: async_sessionmaker[AsyncSession],
    broadcast_id: int,
    coro_fn,
) -> None:
    """Launch a tracked background drain running ``coro_fn`` (Ruling 1 + 3b).

    Shared machinery behind both ``launch_drain`` (fresh send) and
    ``launch_resume`` (retry). No-op if a drain for this id is already live in
    this process (Ruling 3b): the send path and the resume path share ONE
    ``_ACTIVE_DRAINS`` registry, so they never run the same id twice in one
    process. Another replica can still start one; never-double-send across
    processes rests on the per-batch claim in ``_drain``, not on this registry.
    Otherwise a tracked ``asyncio.Task`` is created (strong ref held in
    ``_DRAIN_TASKS``) with a done-callback that logs any exception in the logs
    and discards the task from both module sets, so a failure is observed rather
    than silently swallowed.
    """
    if broadcast_id in _ACTIVE_DRAINS:
        # Observable, not silent (TBD-358). The no-op itself is correct — it is
        # the Ruling 3b mutual exclusion — but a SILENT return is not. If the
        # registry ever holds a stale id (an entry whose task died without its
        # done-callback running, e.g. a task destroyed mid-flight), every later
        # launch for that id becomes a no-op with no task, no log and no
        # signal, and anything downstream that assumes "a drain ran" succeeds
        # vacuously. ``info``, not ``warning``: a genuine concurrent second
        # launch is the expected, healthy shape of this branch.
        logger.info("broadcast_drain_already_active", extra={"broadcast_id": broadcast_id})
        return
    _ACTIVE_DRAINS.add(broadcast_id)
    task = asyncio.create_task(coro_fn(session_factory, broadcast_id))
    _DRAIN_TASKS.add(task)

    def _on_done(finished: asyncio.Task) -> None:
        _DRAIN_TASKS.discard(finished)
        _ACTIVE_DRAINS.discard(broadcast_id)
        if finished.cancelled():
            logger.warning("broadcast_drain_cancelled", extra={"broadcast_id": broadcast_id})
            return
        exc = finished.exception()
        if exc is not None:
            logger.error(
                "broadcast_drain_failed",
                extra={
                    "broadcast_id": broadcast_id,
                    "error": tracing.error_summary(exc),
                    "error_type": type(exc).__name__,
                },
            )

    task.add_done_callback(_on_done)


def launch_drain(
    session_factory: async_sessionmaker[AsyncSession], broadcast_id: int
) -> None:
    """Launch a tracked background drain (fresh send) for ``broadcast_id``.

    No-op if a drain for this id is already live in this process (Ruling 3b).
    Callers MUST launch this only AFTER the materialization transaction has
    committed (Ruling 2), so the drain's own session sees the ``pending`` rows.
    Only batches ``pending`` recipients; retries are the resume path's job.
    """
    _launch(session_factory, broadcast_id, _drain)


def launch_resume(
    session_factory: async_sessionmaker[AsyncSession], broadcast_id: int
) -> None:
    """Launch a tracked background resume for ``broadcast_id`` (Ruling 3 + 12).

    Mirrors ``launch_drain`` and is the ONLY guarded public entry point for a
    resume — the router (Task 5) calls this, never the bare ``resume_pending``
    coroutine. Within one process the shared ``_ACTIVE_DRAINS`` registry makes a
    second concurrent launch a no-op; across replicas the per-batch claim in
    ``_drain`` keeps a recipient from being sent twice. Retries interrupted
    ``pending`` rows and ``failed`` rows still below
    ``broadcast_max_attempts`` (Ruling 12).
    """
    _launch(session_factory, broadcast_id, resume_pending)


async def _user_still_targetable(db: AsyncSession, user_id: int | None) -> bool:
    """Return True if ``user_id`` is still active + verified (Ruling 9)."""
    if user_id is None:
        return False
    result = await db.execute(
        select(User.id).where(
            User.id == user_id,
            User.is_active.is_(True),
            User.email_verified.is_(True),
        )
    )
    return result.scalar_one_or_none() is not None


async def delivery_counts(db: AsyncSession, broadcast_id: int) -> dict[str, int]:
    """Compute-on-read delivery counts for one broadcast (Ruling W9).

    ``GROUP BY delivery_status`` over the recipient rows, mirroring
    ``_recompute_broadcast_counters``. Never stored on ``email_broadcasts``
    and never bumped by the webhook — always derived fresh here. NULL /
    absent ``delivery_status`` values (no webhook event yet) contribute 0 to
    every bucket. ``bounced_permanent`` maps to ``bounced_count`` and
    ``bounced_temporary`` maps to ``soft_bounced_count``.
    """
    counts = dict(
        (
            await db.execute(
                select(
                    EmailBroadcastRecipient.delivery_status, func.count()
                )
                .where(EmailBroadcastRecipient.broadcast_id == broadcast_id)
                .group_by(EmailBroadcastRecipient.delivery_status)
            )
        ).all()
    )
    return {
        "delivered_count": counts.get("delivered", 0),
        "bounced_count": counts.get("bounced_permanent", 0),
        "soft_bounced_count": counts.get("bounced_temporary", 0),
        "complained_count": counts.get("complained", 0),
    }


_EMPTY_DELIVERY_COUNTS: dict[str, int] = {
    "delivered_count": 0,
    "bounced_count": 0,
    "soft_bounced_count": 0,
    "complained_count": 0,
}


async def delivery_counts_for_broadcasts(
    db: AsyncSession, broadcast_ids: Sequence[int]
) -> dict[int, dict[str, int]]:
    """Batched sibling of ``delivery_counts`` for the LIST endpoint (Ruling
    W9): ONE ``GROUP BY broadcast_id, delivery_status`` query across every
    id in ``broadcast_ids``, instead of one query per row (N+1). Every
    requested id is present in the result — ids with no recipient rows (a
    still-draft broadcast) map to the all-zero shape — so the caller never
    needs a per-row fallback (which would reintroduce the N+1 for a page of
    drafts).
    """
    if not broadcast_ids:
        return {}
    result: dict[int, dict[str, int]] = {
        bid: dict(_EMPTY_DELIVERY_COUNTS) for bid in broadcast_ids
    }
    rows = (
        await db.execute(
            select(
                EmailBroadcastRecipient.broadcast_id,
                EmailBroadcastRecipient.delivery_status,
                func.count(),
            )
            .where(EmailBroadcastRecipient.broadcast_id.in_(broadcast_ids))
            .group_by(
                EmailBroadcastRecipient.broadcast_id,
                EmailBroadcastRecipient.delivery_status,
            )
        )
    ).all()
    for broadcast_id, delivery_status, count in rows:
        bucket = result.setdefault(broadcast_id, dict(_EMPTY_DELIVERY_COUNTS))
        if delivery_status == "delivered":
            bucket["delivered_count"] = count
        elif delivery_status == "bounced_permanent":
            bucket["bounced_count"] = count
        elif delivery_status == "bounced_temporary":
            bucket["soft_bounced_count"] = count
        elif delivery_status == "complained":
            bucket["complained_count"] = count
    return result


async def _recompute_broadcast_counters(
    db: AsyncSession, broadcast_id: int
) -> int:
    """Recompute ``sent/failed/skipped`` counters from the recipient rows.

    Counters are derived from the authoritative row states rather than bumped
    incrementally, so retries stay consistent: when a resume re-attempts a
    ``failed`` row and it now succeeds, the row flips ``failed→sent`` and the
    recompute simply reflects the new totals — no decrement/increment bookkeeping
    and no risk of double-counting a row across attempts. Returns the number of
    rows still ``pending`` (used to decide completion).
    """
    counts = dict(
        (
            await db.execute(
                select(
                    EmailBroadcastRecipient.status, func.count()
                )
                .where(EmailBroadcastRecipient.broadcast_id == broadcast_id)
                .group_by(EmailBroadcastRecipient.status)
            )
        ).all()
    )
    await db.execute(
        update(EmailBroadcast)
        .where(EmailBroadcast.id == broadcast_id)
        .values(
            sent_count=counts.get(RecipientStatus.SENT, 0),
            failed_count=counts.get(RecipientStatus.FAILED, 0),
            skipped_count=counts.get(RecipientStatus.SKIPPED, 0),
        )
    )
    return int(counts.get(RecipientStatus.PENDING, 0))


# Recipient statuses a resume re-batches (Ruling 12). The claim UPDATE re-checks
# them, so the drain and ``retryable_recipient`` must share this one tuple.
_RESUME_RECIPIENT_STATUSES = (RecipientStatus.PENDING, RecipientStatus.FAILED)


def retryable_recipient(max_attempts: int):
    """The rows a resume would re-batch: ``pending`` or ``failed``, below the
    attempts cap (Ruling 12), and never reported on by a webhook (TBD-330).

    The ONE definition, shared by the resume drain's eligibility SELECT and the
    resume endpoint's ``completed`` gate (TBD-348), so the gate can never admit
    a resume the drain would then find nothing to do for, or refuse one it
    would act on. (The drain also ANDs the ``delivery_status`` term for the
    fresh-send path; repeating it on resume is harmless.)
    """
    return and_(
        EmailBroadcastRecipient.status.in_(_RESUME_RECIPIENT_STATUSES),
        EmailBroadcastRecipient.attempts < max_attempts,
        EmailBroadcastRecipient.delivery_status.is_(None),
    )


async def has_retryable_recipients(db: AsyncSession, broadcast_id: int) -> bool:
    """Whether a resume of ``broadcast_id`` would have anything to send."""
    found = await db.execute(
        select(EmailBroadcastRecipient.id)
        .where(
            EmailBroadcastRecipient.broadcast_id == broadcast_id,
            retryable_recipient(settings.broadcast_max_attempts),
        )
        .limit(1)
    )
    return found.first() is not None


async def _run_drain_loop(
    db: AsyncSession, broadcast_id: int, *, only_retryable: bool
) -> None:
    """Drain ``broadcast_id`` in Mailgun batches (R2 — claim-before-send).

    Per batch: SELECT the next ``min(broadcast_batch_size, 1000)`` eligible rows
    ORDER BY id, segment-re-check each (a lapsed user is claimed ``skipped`` and
    EXCLUDED), CLAIM the surviving set to ``sent`` in ONE UPDATE and COMMIT, THEN
    make ONE ``send_batch`` Mailgun call.

    TBD-330 — the outcome is THREE-way, not two, and "non-2xx reverts the
    batch" (what this docstring used to say) is no longer true:

    * ``ACCEPTED``      → rows stay ``sent``; ``error`` stays NULL.
    * ``REJECTED``      → and ONLY ``REJECTED`` — reverts exactly that batch
      ``sent → failed`` with the reason, so a resume re-batches it.
    * ``INDETERMINATE`` → also non-2xx, but rows STAY ``sent`` and only
      ``error`` is written. Re-sending an unanswered batch duplicates real
      customer email.

    One batch's failure never halts the drain (R3): the
    loop moves on. Pacing (``broadcast_pacing_seconds``) is applied BETWEEN
    batches, never after the last. When no eligible rows remain the broadcast is
    ``completed`` (even with some ``failed``/``skipped``).

    Another replica may drain the same id concurrently (production runs two), so
    the SELECT set can differ from what this drain is able to claim. The claim
    UPDATE (batch ids + expected status(es)) and its rowcount check are what
    keep a recipient from being mailed twice: a short count rolls the batch
    back and skips it.
    """
    broadcast = (
        await db.execute(
            select(EmailBroadcast).where(EmailBroadcast.id == broadcast_id)
        )
    ).scalar_one()
    subject = broadcast.subject

    # Tokenized bodies are STATIC across the whole drain (MA1): build ONCE. A
    # stray ``%`` or unknown ``%recipient.*%`` token raises here and propagates
    # to the wrapper (status=FAILED), before anything reaches Mailgun.
    body_html_tokens, body_text_tokens = build_batch_bodies(broadcast.body_template)
    # The SUBJECT is part of the same Mailgun payload, and recipient-variable
    # substitution runs across the WHOLE payload — subject included. So the
    # MA1 guard has to cover it too, not just the bodies: a subject like
    # "50% off" or one carrying an unpopulated ``%recipient.X%`` is exactly
    # the same hazard as it would be in the body.
    _assert_only_known_tokens(subject)

    batch_size = min(settings.broadcast_batch_size, 1000)
    max_attempts = settings.broadcast_max_attempts

    if only_retryable:
        # ``resume`` re-batches interrupted ``pending`` rows AND ``failed`` rows,
        # but only those still below the attempts cap (Ruling 12 / R3) — so a
        # row that keeps failing eventually reaches ``max_attempts`` and is left
        # alone rather than re-batched on every resume.
        expected_statuses = list(_RESUME_RECIPIENT_STATUSES)
        eligible = retryable_recipient(max_attempts)
    else:
        # Fresh send: only ever batch ``pending`` rows. Retries are resume-only.
        expected_statuses = [RecipientStatus.PENDING]
        eligible = EmailBroadcastRecipient.status == RecipientStatus.PENDING

    # Rows already handled in THIS drain run (survivors sent, or skipped). A
    # ``failed``-reverted row re-enters the resume eligibility set, so we exclude
    # seen ids to keep ``attempts`` batch-coarse (R3): at most one attempt per
    # row per resume run, which also guarantees the loop terminates.
    seen_ids: set[int] = set()
    did_send = False

    while True:
        conditions = [
            EmailBroadcastRecipient.broadcast_id == broadcast_id,
            eligible,
            # (TBD-330) Never batch a row a Mailgun webhook has already
            # reported on. ``delivery_status`` has ONE producer
            # (``mailgun_webhook.map_event``) and a closed value set, and
            # EVERY non-NULL value suppresses a re-send: ``delivered``
            # duplicates, ``bounced_temporary`` stacks a second message on
            # top of Mailgun's own internal retry, ``bounced_permanent`` is
            # the fastest way to get a sending domain throttled, and
            # ``complained`` is the worst available action. The
            # "safe to re-send" set is EMPTY, so the discriminator is
            # non-nullness.
            #
            # ⚠ ``is_(None)``, never a value list. A
            # ``delivery_status NOT IN ('delivered', ...)`` term evaluates
            # to SQL NULL for a NULL row, excluding it — resume would then
            # send to nobody, which passes any naive "no duplicates" check.
            # ``IS NULL`` is also collation-independent, where a value
            # comparison against this ``utf8mb4_0900_ai_ci`` VARCHAR is
            # case-insensitive on MySQL and case-sensitive on the SQLite
            # test DB (the TBD-322 class, invisible to CI).
            #
            # On the FRESH-send path this is vacuous by construction: a
            # ``pending`` row was never claimed, so no Mailgun message
            # exists for a webhook to report on. It ships there as an
            # invariant, not as a fence-able behaviour.
            EmailBroadcastRecipient.delivery_status.is_(None),
        ]
        if seen_ids:
            conditions.append(EmailBroadcastRecipient.id.notin_(seen_ids))
        rows = (
            await db.execute(
                select(
                    EmailBroadcastRecipient.id,
                    EmailBroadcastRecipient.user_id,
                    EmailBroadcastRecipient.email,
                    EmailBroadcastRecipient.first_name,
                    EmailBroadcastRecipient.status,
                )
                .where(*conditions)
                .order_by(EmailBroadcastRecipient.id)
                .limit(batch_size)
            )
        ).all()
        if not rows:
            break

        # (1) Segment re-check each row (Ruling 9). A lapsed user is claimed
        # ``skipped`` individually and EXCLUDED from the batch; survivors go on.
        survivors: list[tuple[int, str, str | None]] = []
        skipped_any = False
        for rid, user_id, email, first_name, status in rows:
            seen_ids.add(rid)
            if await _user_still_targetable(db, user_id):
                survivors.append((rid, email, first_name))
            else:
                await db.execute(
                    update(EmailBroadcastRecipient)
                    .where(
                        EmailBroadcastRecipient.id == rid,
                        EmailBroadcastRecipient.status == status,
                    )
                    .values(
                        status=RecipientStatus.SKIPPED,
                        error="user no longer active and verified",
                    )
                )
                await db.commit()
                skipped_any = True

        if not survivors:
            # A batch of only-lapsed rows: recompute so progress polling reflects
            # the new ``skipped`` tally, then move to the next batch. No pacing —
            # no Mailgun call happened.
            if skipped_any:
                await _recompute_broadcast_counters(db, broadcast_id)
                await db.commit()
            continue

        # (2) Pace BETWEEN batches (never before the first send, never after the
        # last — the loop exits via the empty-SELECT break above).
        if did_send:
            await asyncio.sleep(settings.broadcast_pacing_seconds)

        survivor_ids = [rid for rid, _email, _name in survivors]
        to_list = [email for _rid, email, _name in survivors]
        recipient_variables = build_recipient_variables(
            [(email, first_name) for _rid, email, first_name in survivors]
        )
        # (MA2) Every ``to`` address must have a complete, key-matched vars entry
        # under the EXACT same snapshot email string. A real ``raise``, not a
        # bare ``assert`` — asserts are stripped under ``python -O``, and this
        # is the guard standing between us and Mailgun exposing every address
        # in the ``To`` header. ``send_batch`` re-checks it independently.
        if set(recipient_variables.keys()) != set(to_list):
            raise ValueError(
                "recipient-variables key set does not match the batch to-list "
                f"({len(recipient_variables)} vars vs {len(to_list)} addresses)"
            )

        # (3) CLAIM the whole survivor set BEFORE the send (R2). ONE UPDATE,
        # committed first, so a crash mid-call never re-sends this batch.
        #
        # (TBD-330) The ``delivery_status IS NULL`` term is repeated HERE,
        # and this copy is the one that actually closes the door. The
        # SELECT above, the per-row segment re-check loop (one await plus a
        # commit per row, up to 1000 round-trips) and this UPDATE are
        # separated by real time, during which the webhook sink keeps
        # accepting events. A SELECT-only fix is internally consistent and
        # passes every naive fence while leaving the race open — and the
        # rowcount guard below does NOT save it: without the term here the
        # UPDATE matches every ``survivor_id`` regardless of
        # ``delivery_status``, so ``claimed == len(survivor_ids)``, the
        # guard never fires, and the just-delivered row is mailed.
        #
        # ⚠ LIVENESS COST, deliberate and accepted: one late webhook makes
        # ``claimed != len(survivor_ids)``, so the guard below rolls back
        # and ``continue``s — skipping the ENTIRE batch (up to 1000
        # recipients) to a later resume click, because those ids are
        # already in ``seen_ids`` and are excluded for the rest of this
        # run. That is safe (never-double-send holds, and no recipient is
        # consumed) and consistent with the existing claim-mismatch
        # semantics, but it looks like a bug from the outside. It is not.
        claim_result = await db.execute(
            update(EmailBroadcastRecipient)
            .where(
                EmailBroadcastRecipient.broadcast_id == broadcast_id,
                EmailBroadcastRecipient.id.in_(survivor_ids),
                EmailBroadcastRecipient.status.in_(expected_statuses),
                EmailBroadcastRecipient.delivery_status.is_(None),
                # Resume only: re-check the cap at claim time, a concurrent
                # resume may have taken the row to max since the SELECT.
                # Fresh-send rows are PENDING (attempts 0), always below it.
                EmailBroadcastRecipient.attempts < max_attempts,
            )
            .values(
                status=RecipientStatus.SENT,
                attempts=EmailBroadcastRecipient.attempts + 1,
                sent_at=func.now(),
                # (TBD-330) Clear the PREVIOUS attempt's verdict. Without
                # this, a row that was REJECTED (``failed`` + a rejection
                # reason), then resumed and ACCEPTED, keeps the stale
                # rejection string forever — the ACCEPTED path writes
                # nothing, so nothing else ever erases it. The row then
                # reads ``status='sent' AND error IS NOT NULL``, which is
                # byte-identical to an INDETERMINATE row. That is the one
                # query an operator has to find unresolved batches (the
                # comment on ``RecipientResponse.error`` says this column
                # is the ONLY place that fact surfaces), and stale reasons
                # make it return false positives.
                #
                # The claim is the correct place: it is the "a new attempt
                # begins, discard the last verdict" point, and it COMMITS
                # before the send, so it cannot race the reason write that
                # follows. The SKIPPED path is unaffected — a skipped row
                # is excluded from ``survivor_ids`` before this UPDATE runs.
                error=None,
            )
        )
        # The claim MUST cover exactly the set we are about to hand Mailgun.
        # This check is THE cross-replica double-send guard: if another pod's
        # drain (or a late webhook) moved a row underneath us, this batch's ``to``
        # list no longer equals the set we own — sending it would mail someone
        # we did not claim (the double-send hazard R2 exists to prevent).
        # Roll the partial claim back and skip the batch entirely; the rows
        # stay eligible, so a resume picks them up cleanly.
        claimed = claim_result.rowcount or 0
        if claimed != len(survivor_ids):
            await db.rollback()
            logger.error(
                "broadcast_batch_claim_mismatch",
                extra={
                    "broadcast_id": broadcast_id,
                    "expected": len(survivor_ids),
                    "actual": claimed,
                },
            )
            continue
        await db.commit()

        # (4) ONE Mailgun batch call. ``send_batch`` returns a typed
        # ``BatchSendResult`` and never raises (it catches internally, MA4);
        # a defensive guard stays anyway.
        #
        # ⚠ ONLY the await is inside the ``try``. Reading ``.disposition``
        # deliberately sits outside it: a stale test double still returning a
        # bare ``True`` must blow up with ``AttributeError`` and fail the
        # drain loudly, not get swallowed into "indeterminate" — silence here
        # is exactly the defect class TBD-330 fixes.
        try:
            result = await send_batch(
                to_list,
                subject,
                body_html_tokens,
                body_text_tokens,
                recipient_variables,
                broadcast_id,
            )
        except Exception as exc:  # noqa: BLE001 - one batch's failure must not halt the drain
            # We do not know how far the call got before it raised, so the
            # fail-safe classification is INDETERMINATE, never REJECTED.
            result = BatchSendResult(
                SendDisposition.INDETERMINATE,
                f"send_batch raised ({send_failure_summary(exc)}); Mailgun's "
                "answer is unknown, so these rows are NOT re-sent",
            )
        did_send = True

        # (5) TBD-330. Three outcomes, not two:
        #
        #   ACCEPTED      → rows stay ``sent``. Mailgun owns the message.
        #   REJECTED      → revert THIS batch ``sent → failed`` with the
        #                   reason, so a later resume (while
        #                   ``attempts < max``) re-batches it. This is
        #                   licensed ONLY because ``REJECTED`` asserts
        #                   Mailgun did not take the message.
        #   INDETERMINATE → rows stay ``sent``. The request went out and no
        #                   answer came back, which is informationally
        #                   identical to a crash between the claim commit and
        #                   the Mailgun receipt — a state R2 already rules is
        #                   NOT retried by ``resume`` (see the module note
        #                   above). Reverting these to ``failed`` would be an
        #                   assertion we cannot make, and would invite an
        #                   operator's Resume click to duplicate up to a full
        #                   batch of real customer email.
        #
        # ─── Column-ownership invariant (TBD-330 §4) ───────────────────
        # ``status`` / ``attempts`` / ``sent_at`` / ``error`` are the HANDOFF
        # record and are written ONLY by this drain. ``delivery_status`` /
        # ``delivery_updated_at`` are the OUTCOME record and are written ONLY
        # by ``webhooks._apply_delivery_status``. The two writers touch
        # disjoint column sets, which is what makes them race-free without
        # locking against each other.
        #
        # A ``status='failed'`` row carrying a non-NULL ``delivery_status`` is
        # therefore left exactly as it is. It is a near-impossible state (a
        # rejected batch was never queued, so no webhook can fire for it), and
        # reconciling it would add a THIRD writer to ``status`` and put an
        # N-row UPDATE into lock contention with the webhook's
        # ``SELECT ... FOR UPDATE``. Do not add one.
        if result.disposition is SendDisposition.REJECTED:
            await db.execute(
                update(EmailBroadcastRecipient)
                .where(
                    EmailBroadcastRecipient.broadcast_id == broadcast_id,
                    EmailBroadcastRecipient.id.in_(survivor_ids),
                    EmailBroadcastRecipient.status == RecipientStatus.SENT,
                )
                .values(status=RecipientStatus.FAILED, error=result.reason)
            )
            await db.commit()
        elif result.disposition is SendDisposition.INDETERMINATE:
            # Status untouched. Record WHY in the queryable column, because
            # under this design an indeterminate batch changes no status, no
            # counter and no UI element — it looks exactly like a clean send,
            # so the operator has no trigger to go looking.
            await db.execute(
                update(EmailBroadcastRecipient)
                .where(
                    EmailBroadcastRecipient.broadcast_id == broadcast_id,
                    EmailBroadcastRecipient.id.in_(survivor_ids),
                    EmailBroadcastRecipient.status == RecipientStatus.SENT,
                )
                .values(error=result.reason)
            )
            await db.commit()
            # ``error`` level, not ``info``: an unresolved delivery question
            # must never sort alongside ``broadcast_batch_sent``. MA5 — the
            # size of the uncertainty, never the addresses.
            logger.error(
                "broadcast_batch_indeterminate",
                extra={
                    "broadcast_id": broadcast_id,
                    "count": len(survivor_ids),
                    "reason": result.reason,
                },
            )

        # Recompute live so GET /{id} progress polling advances per batch.
        await _recompute_broadcast_counters(db, broadcast_id)
        await db.commit()

    # Recompute counters from the authoritative row states and read back how many
    # rows are still ``pending``. When none remain, the broadcast is done (even
    # with some ``failed``/``skipped``). Rows still pending (e.g. a resume that
    # left a ``pending`` row already at the attempts cap) keep it in ``sending``.
    remaining_pending = await _recompute_broadcast_counters(db, broadcast_id)
    await db.commit()
    if remaining_pending == 0:
        await db.execute(
            update(EmailBroadcast)
            .where(EmailBroadcast.id == broadcast_id)
            .values(status=BroadcastStatus.COMPLETED, completed_at=func.now())
        )
        await db.commit()


async def _drain_with_wrapper(
    session_factory: async_sessionmaker[AsyncSession],
    broadcast_id: int,
    *,
    only_retryable: bool,
) -> None:
    """Open an OWN session and run the drain, wrapping the whole body so an
    unhandled error sets ``status=FAILED`` and re-raises (Ruling 1) — the
    done-callback then observes and logs it. The drain's session is always
    separate from any request session (Ruling 2)."""
    async with session_factory() as db:
        try:
            await _run_drain_loop(db, broadcast_id, only_retryable=only_retryable)
        except Exception:
            await db.rollback()
            try:
                await db.execute(
                    update(EmailBroadcast)
                    .where(EmailBroadcast.id == broadcast_id)
                    .values(status=BroadcastStatus.FAILED)
                )
                await db.commit()
            except Exception:  # noqa: BLE001 - best-effort status flip; re-raise original below
                await db.rollback()
            raise


async def _drain(
    session_factory: async_sessionmaker[AsyncSession], broadcast_id: int
) -> None:
    """Drain all ``pending`` recipients of ``broadcast_id`` (fresh send)."""
    await _drain_with_wrapper(session_factory, broadcast_id, only_retryable=False)


async def resume_pending(
    session_factory: async_sessionmaker[AsyncSession], broadcast_id: int
) -> None:
    """Re-drain a broadcast, retrying interrupted ``pending`` rows AND
    ``failed`` rows still below the attempts cap (Ruling 12) — so a definitively
    failed recipient is re-attempted until it succeeds or hits
    ``broadcast_max_attempts``, then left alone. Each attempt bumps ``attempts``.
    Idempotent: safe to call after a restart or a partial run. Guard concurrent
    resumes via ``launch_resume`` (the registry), not this bare coroutine."""
    await _drain_with_wrapper(session_factory, broadcast_id, only_retryable=True)
