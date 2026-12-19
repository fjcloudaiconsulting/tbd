"use client";

/**
 * PaymentWarningsBanner (TBD-851) — one line per place a card payment (or
 * other transfer) is still counted as income/expense, which counts the
 * card's spend twice in forecasts and budgets.
 *
 * The action per row:
 *   - `unpaired_card_payment` → "Link as transfer" opens a confirmation
 *     naming both rows, then posts the existing
 *     `POST /api/v1/transactions/pair` and refetches (the warning and the
 *     forecast both change). An API failure shows the server's detail.
 *   - `transfer_category_counted` → deep-link to the transaction.
 *   - `recurring_not_transfer` → deep-link to the recurring template.
 *
 * "Dismiss" hides one warning by its stable key (kind + ids), persisted in
 * localStorage scoped to the org id from the access token (or the browser
 * when no token is readable). A warning that comes back with different ids
 * surfaces again — the dismissal is for THAT finding, not the kind.
 *
 * Renders nothing on an empty list — which is also the state with
 * Forecast gated off (the endpoint shares the feature gate and 404s,
 * and the provider quietly keeps `[]`).
 */
import Link from "next/link";
import { useState } from "react";

import { apiFetch, decodeJwtPayload, getAccessToken } from "@/lib/api";
import { formatMoney } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import ConfirmModal from "@/components/ui/ConfirmModal";
import { warning as warningCls } from "@/lib/styles";

import { useDashboard, type PaymentWarning } from "./DashboardDataProvider";

const DISMISS_KEY = "payment-warnings-dismissed";

/** The dismissal scope: this org when the token decodes, else the browser. */
function dismissKey(): string {
  const token = getAccessToken();
  const orgId = token ? decodeJwtPayload(token)?.org_id : null;
  return orgId != null ? `${DISMISS_KEY}.${String(orgId)}` : DISMISS_KEY;
}

/** kind + ids: stable across refetches, unique per finding. */
function warningKey(w: PaymentWarning): string {
  const ids = [w.expense_id, w.income_id, w.transaction_id, w.recurring_id]
    .filter((id) => id != null)
    .join("-");
  return `${w.kind}:${ids}`;
}

function readDismissed(): Set<string> {
  if (typeof window === "undefined") return new Set();
  try {
    const raw = window.localStorage.getItem(dismissKey());
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(parsed) ? (parsed as string[]) : []);
  } catch {
    return new Set();
  }
}

function line(w: PaymentWarning): string {
  const amount = formatMoney(w.amount, w.currency);
  switch (w.kind) {
    case "unpaired_card_payment":
      return `${amount} left your account as an expense and arrived on ${w.account_name ?? "your card"} as income on ${w.date}. The payment is counted as spending on top of the card's own charges.`;
    case "transfer_category_counted":
      return `${w.description ?? "A transaction"} (${amount}, ${w.date}) sits on a payment category but is unlinked, so it counts as spending or income.`;
    case "recurring_not_transfer":
      return `Your recurring "${w.description ?? "template"}" (${amount}) is typed as income or expense under a payment category, so every generated charge counts twice.`;
  }
}

function confirmMessage(w: PaymentWarning): string {
  const amount = formatMoney(w.amount, w.currency);
  const expenseSide = w.expense_account_name ?? "an account";
  const incomeSide = w.income_account_name ?? "your card";
  return `Link these two rows as a transfer? ${amount} on ${w.date}: an expense on ${expenseSide} and a matching income on ${incomeSide}. Linked, the payment counts once instead of twice.`;
}

export default function PaymentWarningsBanner() {
  const { paymentWarnings, refresh } = useDashboard();
  // The subscription the F4 convention requires: formatMoney reads the
  // "Hide balances" flag itself, this hook repaints the component.
  useBalancesHidden();
  const [confirmFor, setConfirmFor] = useState<PaymentWarning | null>(null);
  const [linking, setLinking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState<Set<string>>(readDismissed);

  const visible = paymentWarnings.filter((w) => !dismissed.has(warningKey(w)));
  if (visible.length === 0) return null;

  function dismiss(w: PaymentWarning) {
    const next = new Set(dismissed).add(warningKey(w));
    setDismissed(next);
    try {
      window.localStorage.setItem(dismissKey(), JSON.stringify([...next]));
    } catch {
      // A refusal to persist (private mode) just means it reappears next load.
    }
  }

  async function linkPair(w: PaymentWarning) {
    if (w.expense_id == null || w.income_id == null) return;
    setLinking(true);
    setError(null);
    setConfirmFor(null);
    try {
      await apiFetch("/api/v1/transactions/pair", {
        method: "POST",
        body: JSON.stringify({
          expense_id: w.expense_id,
          income_id: w.income_id,
        }),
      });
      // Linking changes both the warning list and the forecast.
      await refresh();
    } catch (err) {
      // ApiResponseError's message already carries the server's detail.
      setError(
        err instanceof Error
          ? err.message
          : "Could not link the pair, nothing was changed.",
      );
    } finally {
      setLinking(false);
    }
  }

  return (
    <div
      role="status"
      data-testid="payment-warnings-banner"
      className={`${warningCls} mb-4 space-y-2`}
    >
      <p className="font-medium">
        A card payment is counting as spending. Your forecast may be
        double-counted.
      </p>
      <ul className="space-y-1">
        {visible.map((w) => (
          <li key={warningKey(w)} className="flex flex-wrap items-center gap-2">
            <span>{line(w)}</span>
            {w.kind === "unpaired_card_payment" && (
              <button
                type="button"
                disabled={linking}
                onClick={() => setConfirmFor(w)}
                className="rounded-md bg-warning px-2 py-0.5 text-xs font-semibold text-warning-text hover:bg-warning-hover disabled:opacity-60"
              >
                Link as transfer
              </button>
            )}
            {w.kind === "transfer_category_counted" &&
              w.transaction_id != null && (
                <Link
                  href={`/transactions?transaction_id=${w.transaction_id}`}
                  className="text-xs font-semibold underline"
                >
                  Open the transaction
                </Link>
              )}
            {w.kind === "recurring_not_transfer" &&
              w.recurring_id != null && (
                <Link
                  href={`/recurring?recurring_id=${w.recurring_id}`}
                  className="text-xs font-semibold underline"
                >
                  Open the template
                </Link>
              )}
            <button
              type="button"
              onClick={() => dismiss(w)}
              className="text-xs font-semibold underline"
            >
              Dismiss
            </button>
          </li>
        ))}
      </ul>
      {error && <p className="text-xs">{error}</p>}
      <ConfirmModal
        open={confirmFor != null}
        title="Link as transfer"
        message={confirmFor ? confirmMessage(confirmFor) : ""}
        confirmLabel="Link as transfer"
        submitting={linking}
        onConfirm={() => {
          if (confirmFor) void linkPair(confirmFor);
        }}
        onCancel={() => setConfirmFor(null)}
      />
    </div>
  );
}
