/**
 * Tests for PlanCompareView (TBD-871, TBD-932): two or three plans' purchase
 * schedules, side by side.
 *
 * Checks:
 * - One row per plan, named in text (never colour alone).
 * - The end balance is the one the Plans screen states for the same answer.
 * - The change is with the plan against without it, at the end.
 * - The yearly figures are the server's ``year_ahead``, stated as a monthly
 *   and a yearly figure in both directions, plus the months that fall short.
 * - What is not counted is said: everyday money without history, and
 *   purchases that never leave the balance.
 * - The chart has an accessible name; Open calls back with the plan id.
 */
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";

import {
  compareRows,
  compareTickLabel,
  PlanCompareView,
} from "@/components/scenarios/PlanCompareView";
import { PlanOutlook } from "@/components/scenarios/PlanOutlook";
import type { Plan, PurchaseSchedule } from "@/lib/plans";
import { planSchedule } from "@/tests/utils/purchase-schedule";
import { renderChartsWithReducedMotion } from "@/tests/utils/recharts";

vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});
renderChartsWithReducedMotion();

const PLANS: Plan[] = [
  { id: 1, user_id: 1, name: "House fund", status: "active", currency: "EUR", monthly_budget: null, birth_year: null, return_pct: "0", inflation_pct: "0", funding_account_id: null },
  { id: 2, user_id: 1, name: "Trip to Japan", status: "draft", currency: "EUR", monthly_budget: null, birth_year: null, return_pct: "0", inflation_pct: "0", funding_account_id: null },
];

const show = (...results: PurchaseSchedule[]) => render(<PlanCompareView results={results} plans={PLANS} />);
const yearly = (id = 1) => screen.getByTestId(`plan-compare-view-yearly-${id}`).textContent;
const year = (monthly: string, total: string, short: string[] = []) => ({ year_ahead: { monthly, total, short } });
/** No average in the first full period, and `income` counted up to the end of each period. */
const noAverage = (history_months: number, income: (i: number) => number) => ({
  everyday: { ...planSchedule(1).everyday, history_months, average_spending: "0.00", average_income: "0.00" },
  periods: planSchedule(1).periods.map((p, i) => ({
    ...p, everyday_spending: "0.00", everyday_income: income(i).toFixed(2),
  })),
});
const NO_EVERYDAY = noAverage(0, () => 0);

describe("PlanCompareView", () => {
  it("states what is counted, only once plans are compared", () => {
    const { unmount } = show();
    expect(screen.getByTestId("plan-compare-view-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("plan-compare-scope")).toBeNull();
    unmount();

    show(planSchedule(1), planSchedule(2));
    const note = screen.getByTestId("plan-compare-scope");
    expect(note).toHaveTextContent(
      "This counts your recurring items, pending payments, all card debt, your active plans and your usual everyday income and spending.",
    );
    expect(note).toHaveTextContent("Money in a goal’s own account is not in it.");
    expect(note.querySelector("a")).toHaveAttribute("href", "/recurring");
    expect(note.textContent).not.toMatch(/does not count|no everyday/i);
  });

  it("says so when no everyday money is counted for any plan", () => {
    const { unmount } = show(planSchedule(1, NO_EVERYDAY), planSchedule(2, NO_EVERYDAY));
    const note = screen.getByTestId("plan-compare-scope");
    expect(note).toHaveTextContent("No everyday income or spending is counted: your past months show none yet.");
    expect(note.textContent).not.toMatch(/usual everyday/);
    unmount();

    // A plan can cover the household's only everyday category itself.
    show(planSchedule(1, NO_EVERYDAY), planSchedule(2));
    expect(screen.getByTestId("plan-compare-scope")).toHaveTextContent("usual everyday income and spending");
  });

  it("counts everyday money that only comes in later periods", () => {
    // 500 a month in past months, already in for this one, and 1,500 every
    // third month from the next one on in the same category: no everyday
    // income in those months, 500 in each of the others.
    const later = noAverage(3, (i) => 500 * (i - 1 - Math.floor((i - 1) / 3)));
    expect(later.periods.slice(0, 5).map((p) => p.everyday_income)).toEqual(["0.00", "0.00", "500.00", "1000.00", "1000.00"]);
    show(planSchedule(1, later), planSchedule(2, later));
    const note = screen.getByTestId("plan-compare-scope");
    expect(note).toHaveTextContent("your active plans and your usual everyday income and spending.");
    expect(note.textContent).not.toMatch(/no everyday/i);
  });

  it("ends a plan on the balance the Plans screen states for it", () => {
    const schedule = planSchedule(1);
    render(<PlanOutlook schedule={schedule} names={new Map([[7, "Boiler"]])} />);
    const plans = screen.getByText(/^By Dec 2028 you would have/).textContent!;
    const [, withPlan, withoutPlan] = plans.match(/have (\S+) with this plan, and (\S+) if nothing changes/)!;
    cleanup();

    show(schedule, planSchedule(2));
    const row = screen.getByTestId("plan-compare-view-row-1");
    expect(within(row).getByText("House fund")).toBeInTheDocument();
    expect(within(row).getByText(withPlan)).toBeInTheDocument();
    expect([withPlan, withoutPlan]).toEqual(["€6,378.00", "€11,278.00"]);
    expect(compareRows([schedule]).at(-1)).toEqual({ t: Date.parse("2028-12-31T00:00:00Z"), plan_1: 6378 });
    // What the plan adds, not what the household loses anyway.
    expect(screen.getByTestId("plan-compare-view-diff-1").textContent).toBe("-€4,900.00");
  });

  it("states each plan's change from its own path and draws one line per plan", () => {
    const { container } = show(
      planSchedule(1),
      planSchedule(2, { periods: planSchedule(2).periods.map((p) => ({ ...p, with_plan: p.without_plan })) }),
    );
    expect(screen.getByTestId("plan-compare-view-diff-1").textContent).toBe("-€4,900.00");
    expect(screen.getByTestId("plan-compare-view-diff-2").textContent).toBe("no change");
    expect(container.querySelectorAll(".recharts-line-curve")).toHaveLength(2);
    expect(container).toHaveTextContent("With House fund");
    expect(container).toHaveTextContent("With Trip to Japan");
  });

  it("draws every plan from the last known balance over the ends of the periods", () => {
    const rows = compareRows([planSchedule(1), planSchedule(2)]);
    expect(rows).toHaveLength(25);
    expect(rows[0]).toEqual({ t: Date.parse("2026-12-31T00:00:00Z"), plan_1: 35278, plan_2: 35278 });
    expect(rows[8]).toEqual({ t: Date.parse("2027-08-31T00:00:00Z"), plan_1: 22378, plan_2: 22378 });
  });

  it("labels a mid-month tick as Mon YYYY", () => {
    expect(compareTickLabel(Date.parse("2026-08-17T00:00:00Z"))).toBe("Aug 2026");
  });

  it("states money left over as about-X a month and Y over the next year", () => {
    const { container } = show(planSchedule(1, year("600.00", "7200.00")));
    expect(yearly()).toBe("About €600.00 a month left, €7,200.00 over the next year");
    expect(container.textContent).not.toMatch(/before everyday spending/);
    expect(container).toHaveTextContent("The yearly figures leave out one-time purchases of the plan itself; the balances include them.");
  });

  it("states going over in words, not just colour", () => {
    show(planSchedule(1));
    expect(yearly()).toBe("Goes over by about €1,000.00 a month, €12,000.00 over the next year");
    expect(screen.queryByTestId("plan-compare-view-short-1")).not.toBeInTheDocument();
  });

  it("names a fully planned year when the total is zero", () => {
    show(planSchedule(1, year("0.00", "0.00")));
    expect(yearly()).toBe("Uses exactly what is free over the next year");
  });

  it("names the months that still fall short in a year that ends ahead", () => {
    show(
      planSchedule(1, year("33.33", "400.00", ["2027-08-01"])),
      planSchedule(2, year("62.50", "750.00", ["2027-08-01", "2027-10-01"])),
    );
    expect(screen.getByTestId("plan-compare-view-short-1").textContent).toBe(
      "One month still falls short, starting in Aug 2027",
    );
    expect(screen.getByTestId("plan-compare-view-short-2").textContent).toBe(
      "2 months still fall short, starting in Aug 2027",
    );
  });

  it("notes over-funded goals", () => {
    show(planSchedule(1, { over_funded_goal_ids: [7, 8] }), planSchedule(2, { over_funded_goal_ids: [9] }));
    expect(screen.getByTestId("plan-compare-view-overfunded-1").textContent).toBe(
      "Already funded above target for 2 goals",
    );
    expect(screen.getByTestId("plan-compare-view-overfunded-2").textContent).toBe(
      "Already funded above target for 1 goal",
    );
  });

  it("says which plans have purchases that never leave the balance", () => {
    const [boiler] = planSchedule(1).purchases;
    const never = { ...boiler, goal_id: 8, target_date: null, balance_after: null };
    const paid = { ...boiler, goal_id: 9, status: "paid" as const, balance_after: null };
    show(
      planSchedule(1, { purchases: [boiler, never, paid], unpriced_goal_ids: [10] }),
      planSchedule(2, { purchases: [boiler, never] }),
    );
    expect(screen.getByTestId("plan-compare-view-uncounted-1").textContent).toBe(
      "2 purchases are not counted: they have no price, or are not paid within 24 months",
    );
    expect(screen.getByTestId("plan-compare-view-uncounted-2").textContent).toBe(
      "One purchase is not counted: it has no price, or is not paid within 24 months",
    );
    cleanup();

    show(planSchedule(1, { purchases: [boiler, paid] }));
    expect(screen.queryByTestId("plan-compare-view-uncounted-1")).toBeNull();
  });

  it("gives the chart an accessible name and calls onOpen with the plan id", () => {
    const onOpen = vi.fn();
    render(<PlanCompareView results={[planSchedule(1)]} plans={PLANS} onOpen={onOpen} />);
    expect(screen.getByRole("img")).toHaveAccessibleName();
    fireEvent.click(screen.getByTestId("plan-compare-view-open-1"));
    expect(onOpen).toHaveBeenCalledWith(1);
  });

  it("stacks each plan as a labelled block below the sm breakpoint", () => {
    const onOpen = vi.fn();
    render(<PlanCompareView results={[planSchedule(1)]} plans={PLANS} onOpen={onOpen} />);
    const card = screen.getByTestId("plan-compare-view-card-1");
    expect(within(card).getByText("House fund")).toBeInTheDocument();
    expect(card.textContent).toContain("End of horizon: €6,378.00 · change from today's path -€4,900.00");
    expect(card.textContent).toContain("Goes over by about €1,000.00 a month, €12,000.00 over the next year");
    fireEvent.click(within(card).getByTestId("plan-compare-view-card-open-1"));
    expect(onOpen).toHaveBeenCalledWith(1);
  });
});
