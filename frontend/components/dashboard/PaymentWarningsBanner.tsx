"use client";

/**
 * PaymentWarningsBanner (TBD-851) — one line per place a card payment (or
 * other transfer) is still counted as income/expense, which counts the
 * card's spend twice in forecasts and budgets.
 *
 * The action per row:
 *   - `unpaired_card_payment` → "Link as transfer" posts the existing
 *     `POST /api/v1/transactions/pair`, then everything refetches (the
 *     warning and the forecast both change).
 *   - `transfer_category_counted` → deep-link to the transaction.
 *   - `recurring_not_transfer` → deep-link to the recurring template.
 *
 * Renders nothing on an empty list — which is also the state with
 * Forecast gated off (the endpoint shares the feature gate and 404s,
 * and the provider quietly keeps `[]`).
 */
import Link from "next/link";
import { useState } from "react";

import { apiFetch } from "@/lib/api";
import { useMoney } from "@/lib/hooks/use-org-currency";
import { warning as warningCls } from "@/lib/styles";

import { useDashboard, type PaymentWarning } from "./DashboardDataProvider";

function line(w: PaymentWarning, money: (v: string) => string): string {
  const amount = money(w.amount);
  switch (w.kind) {
    case "unpaired_card_payment":
      return `${amount} left your account as an expense and arrived on ${w.account_name ?? "your card"} as income on ${w.date}. The payment is counted as spending on top of the card's own charges.`;
    case "transfer_category_counted":
      return `${w.description ?? "A transaction"} (${amount}, ${w.date}) sits on a payment category but is unlinked, so it counts as spending or income.`;
    case "recurring_not_transfer":
      return `Your recurring "${w.description ?? "template"}" (${amount}) is typed as income or expense under a payment category, so every generated charge counts twice.`;
  }
}

export default function PaymentWarningsBanner() {
  const { paymentWarnings, refresh } = useDashboard();
  const money = useMoney();
  const [linking, setLinking] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (paymentWarnings.length === 0) return null;

  async function linkPair(w: PaymentWarning) {
    if (w.expense_id == null || w.income_id == null) return;
    setLinking(w.expense_id);
    setError(null);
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
    } catch {
      setError("Could not link the pair, nothing was changed.");
    } finally {
      setLinking(null);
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
        {paymentWarnings.map((w, i) => (
          <li key={i} className="flex flex-wrap items-center gap-2">
            <span>{line(w, money)}</span>
            {w.kind === "unpaired_card_payment" && (
              <button
                type="button"
                disabled={linking === w.expense_id}
                onClick={() => void linkPair(w)}
                className="rounded-md bg-warning px-2 py-0.5 text-xs font-semibold text-warning-text hover:bg-warning-hover disabled:opacity-60"
              >
                {linking === w.expense_id ? "Linking…" : "Link as transfer"}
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
          </li>
        ))}
      </ul>
      {error && <p className="text-xs">{error}</p>}
    </div>
  );
}
