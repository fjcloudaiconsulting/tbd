import { selectCurrentPeriod } from "@/lib/billingPeriodStatus";
import { advanceISO, formatLocalDate, todayISO } from "@/lib/format";
import { transactionPeriodDate } from "@/lib/transactionPeriod";
import type { Account, BillingPeriod, Transaction } from "@/lib/types";

/** Start of the billing cycle holding `today`: the backend's `current_cycle_window`. */
function cycleStart(today: string, cycleDay: number): string {
  const [year, month] = today.split("-").map(Number);
  const inMonth = (offset: number) => {
    const lastDay = new Date(year, month + offset, 0).getDate();
    return formatLocalDate(new Date(year, month - 1 + offset, Math.min(cycleDay, lastDay)));
  };
  return inMonth(0) <= today ? inMonth(0) : inMonth(-1);
}

function dayBefore(iso: string): string {
  const d = new Date(`${iso}T00:00:00`);
  d.setDate(d.getDate() - 1);
  return formatLocalDate(d);
}

/**
 * Last day of the current period, resolved as the backend does for a read
 * (`resolve_period_for_read`, then `resolve_spend_window`):
 *
 * - no open period: the cycle holding today. This also covers a list that is
 *   still loading or failed to load.
 * - a period with an end date ends there; else the day before the next one
 *   starts; else one month after its own start, whatever the cycle day is.
 *
 * Unlike the backend it is never before today: a row dated today is not in a
 * later month, even when the open period is overdue for closing.
 */
function currentPeriodEnd(
  periods: readonly BillingPeriod[],
  cycleDay: number,
  today: string,
): string {
  const open = selectCurrentPeriod(periods);
  const start = open?.start_date ?? cycleStart(today, cycleDay);
  const row = open ?? periods.find((p) => p.start_date === start);
  const nextStart = periods.map((p) => p.start_date).filter((s) => s > start).sort()[0];
  const end = row?.end_date ?? dayBefore(nextStart ?? advanceISO(start, "monthly"));
  return end < today ? today : end;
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
  accounts: readonly Pick<Account, "id" | "account_type_slug">[],
  today: string = todayISO(),
): Record<number, number> {
  const end = currentPeriodEnd(periods, cycleDay, today);
  return transactions.reduce<Record<number, number>>((acc, tx) => {
    if (tx.is_reverted) return acc;
    if (transactionPeriodDate(tx, accounts) > end) return acc;
    const sign = tx.type === "income" ? 1 : -1;
    acc[tx.account_id] = (acc[tx.account_id] ?? 0) + Number(tx.amount) * sign;
    return acc;
  }, {});
}
