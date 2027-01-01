import type { PurchaseSchedule } from "@/lib/plans";

const DEC_31 = Date.UTC(2026, 11, 31);
// UTC fixture (TBD-314): the ends of 24 calendar months from January 2027.
const monthDay = (i: number, day: number) => new Date(Date.UTC(2027, i, day)).toISOString().slice(0, 10);

/**
 * GET /scenarios/{id}/purchase-schedule for a household with 35,278.00 that
 * loses 1,000.00 a month once everyday spending is counted, and a plan that
 * buys something for 4,900.00 in August 2027 (TBD-932).
 */
export function planSchedule(planId: number, over: Partial<PurchaseSchedule> = {}): PurchaseSchedule {
  return {
    plan_id: planId,
    currency: "EUR",
    buffer: "35278.00",
    buffer_is_default: true,
    answer: "not_yet",
    reasons: [],
    everyday: {
      basis: "average", history_months: 9, average_spending: "4000.00", average_income: "0.00",
      average_net: "-4000.00", recent_net: "-4000.00", used_net: "-4000.00",
    },
    periods: Array.from({ length: 24 }, (_, i) => {
      const without = 35278 - 1000 * (i + 1);
      return {
        start: monthDay(i, 1),
        end: monthDay(i + 1, 0),
        everyday_spending: (4000 * (i + 1)).toFixed(2),
        everyday_income: "0.00",
        without_plan: without.toFixed(2),
        with_plan: (without - (i >= 7 ? 4900 : 0)).toFixed(2),
      };
    }),
    purchases: [{
      goal_id: 7, name: "Boiler", target_date: "2027-08-10", price: "4900.00", paid: "0.00", saved: "0.00",
      needed: "4900.00", status: "not_yet", ready_by: null, missing: "4900.00", balance_after: "22378.00",
    }],
    unpriced_goal_ids: [],
    plan_monthly: "0.00",
    extra_monthly: "1204.17",
    year_ahead: {
      monthly: "-1000.00",
      total: "-12000.00",
      short: Array.from({ length: 12 }, (_, i) => monthDay(i + 1, 1)),
    },
    over_funded_goal_ids: [],
    history: [{ on: new Date(DEC_31).toISOString().slice(0, 10), balance: "35278.00" }],
    rising: [],
    checks: [],
    ...over,
  };
}
