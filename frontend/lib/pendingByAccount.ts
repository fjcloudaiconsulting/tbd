import { selectCurrentPeriod } from "@/lib/billingPeriodStatus";
import { projectedPeriodEnd, todayISO } from "@/lib/format";
import type { BillingPeriod, Transaction } from "@/lib/types";

/**
 * Last day of the current period, by the rule of the backend's
 * `billing_service.period_spend_window_end`: the day before the next period
 * starts, and never before today. Without a next period it is projected from
 * the cycle day. `null` = no current period known.
 */
function currentPeriodEnd(
  periods: readonly BillingPeriod[],
  cycleDay: number,
  today: string,
): string | null {
  const current = selectCurrentPeriod(periods);
  if (current === null) return null;
  const nextStart = periods
    .map((p) => p.start_date)
    .filter((start) => start > current.start_date)
    .sort()[0];
  const end = nextStart ? dayBefore(nextStart) : projectedPeriodEnd(current.start_date, cycleDay);
  return end !== null && end < today ? today : end;
}

function dayBefore(iso: string): string {
  const d = new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - 1);
  return d.toISOString().slice(0, 10);
}

/**
 * Pending total per account id: income positive, expense negative.
 *
 * Old pending rows always count, whichever period is on screen. Rows planned
 * for after the current period do not (TBD-864): they belong to a later
 * month's forecast. Reverted rows will never land (TBD-272).
 */
export function pendingByAccount(
  transactions: readonly Transaction[],
  periods: readonly BillingPeriod[] = [],
  cycleDay: number,
  today: string = todayISO(),
): Record<number, number> {
  const end = currentPeriodEnd(periods, cycleDay, today);
  return transactions.reduce<Record<number, number>>((acc, tx) => {
    if (tx.is_reverted) return acc;
    if (end !== null && (tx.settled_date ?? tx.date) > end) return acc;
    const sign = tx.type === "income" ? 1 : -1;
    acc[tx.account_id] = (acc[tx.account_id] ?? 0) + Number(tx.amount) * sign;
    return acc;
  }, {});
}
