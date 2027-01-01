"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import { ApiResponseError, apiFetch, extractErrorMessage } from "@/lib/api";
import { useFocusTrap } from "@/lib/hooks/use-focus-trap";
import { EMAIL_RECOVERY_REASON_MAX, EMAIL_RECOVERY_REASON_MIN } from "@/lib/email-recovery";
import {
  btnPrimary,
  btnSecondary,
  card,
  error as errorCls,
  input,
  label,
} from "@/lib/styles";
import type { AdminPasswordResetResponse } from "@/lib/types";

// Operator password-reset trigger (TBD-191). Modelled on
// AdminEmailChangeModal: same `<form role="dialog">` recipe, useFocusTrap,
// Escape to close, and the lib/styles.ts primitives -- there is no shared
// field-modal component in this repo.
//
// The link is a credential: the copy says plainly that it reaches only the
// mailbox on the account and that the operator never sees it.

interface Props {
  userId: number;
  /** The verified address on `users.email` -- where the link actually goes. */
  email: string;
  onClose: () => void;
  onSent: () => void;
}

// Plain-language messages for the refusal codes the server can return,
// shown inline instead of the raw wire message.
const REFUSAL_MESSAGES: Record<string, string> = {
  user_not_found: "This user no longer exists.",
  target_is_superadmin:
    "A platform superadmin's password cannot be reset here.",
  user_inactive: "This account is deactivated.",
  email_not_verified: "This account's email is not verified.",
};

export default function AdminPasswordResetModal({
  userId,
  email,
  onClose,
  onSent,
}: Props) {
  const [reason, setReason] = useState("");
  const [errorMsg, setErrorMsg] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [sentTo, setSentTo] = useState("");

  const dialogRef = useRef<HTMLFormElement>(null);
  const firstFieldRef = useRef<HTMLTextAreaElement>(null);
  const doneRef = useRef<HTMLButtonElement>(null);

  // The trap stays engaged for the modal's WHOLE life: deactivating it on
  // the success view runs the hook's cleanup early and drops focus back to
  // the trigger behind the still-open dialog. Cleanup on unmount is what
  // returns focus to the trigger on close -- do not add a second mechanism.
  useFocusTrap({
    active: true,
    containerRef: dialogRef,
    initialFocusRef: firstFieldRef,
  });

  // The success view replaces the form fields, so nothing would hold focus
  // there: land it on Done, the only remaining control.
  useEffect(() => {
    if (sentTo !== "") doneRef.current?.focus();
  }, [sentTo]);

  useEffect(() => {
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    };
    document.addEventListener("keydown", handleKey);
    return () => document.removeEventListener("keydown", handleKey);
  }, [onClose]);

  useEffect(() => {
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = "";
    };
  }, []);

  const trimmedReason = reason.trim();

  const blockedReason = useMemo(() => {
    if (trimmedReason.length < EMAIL_RECOVERY_REASON_MIN)
      return `Give a reason of at least ${EMAIL_RECOVERY_REASON_MIN} characters. It is recorded in the audit log.`;
    return null;
  }, [trimmedReason]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (blockedReason !== null || submitting) return;
    setSubmitting(true);
    setErrorMsg("");
    try {
      const res = await apiFetch<AdminPasswordResetResponse>(
        `/api/v1/admin/users/${userId}/password-reset`,
        {
          method: "POST",
          body: JSON.stringify({ reason: trimmedReason }),
        },
      );
      setSentTo(res.email);
      onSent();
    } catch (err) {
      // Inline, and the modal STAYS OPEN: a refusal is something the
      // operator reads, not a state they are walked out of.
      const code = err instanceof ApiResponseError ? err.code : undefined;
      setErrorMsg(
        (code && REFUSAL_MESSAGES[code]) ||
          extractErrorMessage(err, "Could not send the reset link"),
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-scrim p-4"
      onClick={onClose}
    >
      <form
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="admin-password-reset-title"
        onSubmit={handleSubmit}
        onClick={(e) => e.stopPropagation()}
        className={`${card} w-full max-w-[min(32rem,calc(100vw-2rem))] max-h-[90vh] overflow-y-auto p-6`}
      >
        <h2
          id="admin-password-reset-title"
          className="font-display text-lg text-text-primary"
        >
          Send password reset
        </h2>

        {sentTo !== "" ? (
          <>
            <p className="mt-2 text-sm text-text-secondary" role="status">
              Reset link sent to <strong className="text-text-primary">{sentTo}</strong>.
            </p>
            <div className="mt-6 flex justify-end">
              <button
                type="button"
                ref={doneRef}
                onClick={onClose}
                className={`${btnPrimary} w-full sm:w-auto`}
              >
                Done
              </button>
            </div>
          </>
        ) : (
          <>
            <p className="mt-2 text-sm text-text-secondary">
              The reset link goes to the user&apos;s own verified address. You
              never see the link.
            </p>

            {/* Read-only context: the address the link is mailed to. */}
            <dl className="mt-4 rounded-md border border-border-subtle bg-surface-raised px-4 py-3 text-sm">
              <div className="flex justify-between gap-4 py-1">
                <dt className="text-text-muted">Reset link goes to</dt>
                <dd className="text-text-primary">{email}</dd>
              </div>
            </dl>

            {errorMsg && (
              <div className={`${errorCls} mt-4`} role="alert">
                {errorMsg}
              </div>
            )}

            <div className="mt-4">
              <label htmlFor="admin-password-reset-reason" className={label}>
                Reason
              </label>
              <textarea
                id="admin-password-reset-reason"
                ref={firstFieldRef}
                maxLength={EMAIL_RECOVERY_REASON_MAX}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                className={input}
                rows={3}
              />
              <p className="mt-1.5 text-xs text-text-muted">
                Recorded in the audit log. The user gave no consent to this, so
                this note is the only account of why it happened.
              </p>
            </div>

            <div className="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
              <button
                type="button"
                onClick={onClose}
                disabled={submitting}
                className={`${btnSecondary} w-full min-h-[44px] sm:w-auto`}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={blockedReason !== null || submitting}
                className={`${btnPrimary} w-full sm:w-auto`}
              >
                {submitting ? "Sending…" : "Send reset link"}
              </button>
            </div>
            {/* A disabled control is paired with a VISIBLE reason, never a
                `title` alone. */}
            {blockedReason && (
              <p
                data-testid="submit-blocked-reason"
                className="mt-2 text-right text-xs text-text-muted"
              >
                {blockedReason}
              </p>
            )}
          </>
        )}
      </form>
    </div>
  );
}
