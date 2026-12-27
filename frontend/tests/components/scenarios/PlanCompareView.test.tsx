/**
 * Tests for PlanCompareView (TBD-871): the summary of
 * GET /api/v1/scenarios/projection/compare.
 *
 * Checks:
 * - One row per plan, named in text (never colour alone).
 * - End of horizon and its difference from the last Actual point.
 * - The yearly consequence is the panel's ``yearAhead``: the total
 *   under_over over the next 12 full months (months[0], the partial
 *   current month, is left out), stated as a monthly and a yearly
 *   figure in both directions plus months that still fall short.
 * - The over_funded note counts distinct goals.
 * - The chart has an accessible name; Open calls back with the plan id.
 */
import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";

import {
  PlanCompareView,
  type PlanComparisonResponse,
} from "@/components/scenarios/PlanCompareView";
import type { Plan, PlanProjectionResponse } from "@/lib/plans";

// Weak mock: the chart is absent here, not rendered. For real chart output see rechartsWithFixedSize() in tests/utils/recharts.tsx (TBD-446).
vi.mock("recharts", () => ({
  ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="recharts-responsive">{children}</div>
  ),
  LineChart: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="recharts-line-chart">{children}</div>
  ),
  CartesianGrid: () => null,
  XAxis: () => null,
  YAxis: () => null,
  Tooltip: () => null,
  Legend: () => null,
  Line: () => null,
}));

const ACTUAL: [string, string][] = [
  ["2026-06-30", "4000.00"],
  ["2026-07-31", "4100.00"],
];

type MonthRow = PlanProjectionResponse["months"][number];

// months[0] is the partial current month and never counts; the rest
// are full months. `underOvers` fills slice(1, 13).
function makeMonths(underOvers: number[]): MonthRow[] {
  const row = (day: string, underOver: number): MonthRow => ({
    month: day,
    free_pool_net: "0",
    surplus_ex_plans: "0",
    allocated: "0",
    under_over: underOver.toFixed(2),
    annualised: (underOver * 12).toFixed(2),
  });
  return [
    row("2026-06-01", -999),
    ...underOvers.map((v, i) => {
      const d = new Date(Date.UTC(2026, 6 + i, 1));
      return row(d.toISOString().slice(0, 10), v);
    }),
  ];
}

function makeProjection(overrides: Partial<PlanProjectionResponse> = {}): PlanProjectionResponse {
  return {
    currency: "EUR",
    actual: ACTUAL,
    with_plans: [
      ["2026-06-30", "3900.00"],
      ["2026-07-31", "4000.00"],
    ],
    goal_accounts: {},
    months: makeMonths([400]),
    overlays: [],
    over_funded: [],
    lifetime: null,
    ...overrides,
  };
}

function makeResult(planId: number, overrides: Partial<PlanProjectionResponse> = {}): PlanComparisonResponse {
  return { plan_id: planId, projection: makeProjection(overrides) };
}

const PLANS: Plan[] = [
  { id: 1, user_id: 1, name: "House fund", status: "active", currency: "EUR", monthly_budget: null, birth_year: null, return_pct: "0", inflation_pct: "0", funding_account_id: null },
  { id: 2, user_id: 1, name: "Trip to Japan", status: "draft", currency: "EUR", monthly_budget: null, birth_year: null, return_pct: "0", inflation_pct: "0", funding_account_id: null },
];

describe("PlanCompareView", () => {
  it("renders one row per plan with end of horizon and the diff vs Actual", () => {
    render(
      <PlanCompareView
        results={[makeResult(1), makeResult(2)]}
        plans={PLANS}
      />,
    );
    const row = screen.getByTestId("plan-compare-view-row-1");
    expect(row).toBeInTheDocument();
    expect(screen.getByTestId("plan-compare-view-row-2")).toBeInTheDocument();
    expect(within(row).getByText("House fund")).toBeInTheDocument();
    // with_plans ends at 4000.00, actual at 4100.00 -> -100.00.
    expect(screen.getByTestId("plan-compare-view-diff-1").textContent).toBe("-€100.00");
  });

  it("states money left over as about-X a month and Y over the next year", () => {
    render(
      <PlanCompareView
        results={[makeResult(1, { months: makeMonths([600, 600]) })]}
        plans={PLANS}
      />,
    );
    // total 1200 over 2 months -> 600 a month, 1200 over the year.
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toContain(
      "About €600.00 a month left over, €1,200.00 over the next year",
    );
  });

  it("states going over in words, not just colour", () => {
    render(
      <PlanCompareView
        results={[makeResult(1, { months: makeMonths([-50, -50, -20]) })]}
        plans={PLANS}
      />,
    );
    // total -120 over 3 months -> 40 a month, 120 over the year.
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toContain(
      "Goes over by about €40.00 a month, €120.00 over the next year",
    );
    expect(
      screen.queryByTestId("plan-compare-view-short-1"),
    ).not.toBeInTheDocument();
  });

  it("names a fully planned year when the total is zero", () => {
    render(
      <PlanCompareView
        results={[makeResult(1, { months: makeMonths([0, 0, 0]) })]}
        plans={PLANS}
      />,
    );
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toContain(
      "Uses exactly what is free over the next year",
    );
  });

  it("names the months that still fall short in a year that ends ahead", () => {
    // +500 then -100: the year ends ahead but one month is short.
    render(
      <PlanCompareView
        results={[makeResult(1, { months: makeMonths([500, -100]) })]}
        plans={PLANS}
      />,
    );
    expect(screen.getByTestId("plan-compare-view-short-1").textContent).toBe(
      "One month still falls short, starting in Aug 2026",
    );
  });

  it("names several short months together", () => {
    render(
      <PlanCompareView
        results={[makeResult(1, { months: makeMonths([900, -100, -50]) })]}
        plans={PLANS}
      />,
    );
    expect(screen.getByTestId("plan-compare-view-short-1").textContent).toBe(
      "2 months still fall short, starting in Aug 2026",
    );
  });

  it("shows a dash when there are no full months to total", () => {
    const months: MonthRow[] = [];
    render(
      <PlanCompareView
        results={[makeResult(1, { months })]}
        plans={PLANS}
      />,
    );
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toBe("—");
  });

  it("notes over-funded goals, counting each goal once", () => {
    const over_funded = [
      { plan_id: 1, goal_id: 7, month: "2026-06-30", excess: "10.00" },
      { plan_id: 1, goal_id: 7, month: "2026-07-31", excess: "10.00" },
      { plan_id: 1, goal_id: 8, month: "2026-07-31", excess: "5.00" },
    ];
    render(<PlanCompareView results={[makeResult(1, { over_funded })]} plans={PLANS} />);
    expect(screen.getByTestId("plan-compare-view-overfunded-1").textContent).toContain(
      "Already funded above target for 2 goals",
    );
  });

  it("gives the chart an accessible name and calls onOpen with the plan id", () => {
    const onOpen = vi.fn();
    render(
      <PlanCompareView results={[makeResult(1)]} plans={PLANS} onOpen={onOpen} />,
    );
    expect(screen.getByRole("img")).toHaveAccessibleName();
    fireEvent.click(screen.getByTestId("plan-compare-view-open-1"));
    expect(onOpen).toHaveBeenCalledWith(1);
  });

  it("stacks each plan as a labelled block below the sm breakpoint", () => {
    const onOpen = vi.fn();
    render(
      <PlanCompareView results={[makeResult(1)]} plans={PLANS} onOpen={onOpen} />,
    );
    const card = screen.getByTestId("plan-compare-view-card-1");
    expect(within(card).getByText("House fund")).toBeInTheDocument();
    expect(card.textContent).toContain("End of horizon:");
    expect(card.textContent).toContain("€4,000.00");
    expect(card.textContent).toContain("vs actual");
    expect(card.textContent).toContain("-€100.00");
    expect(card.textContent).toContain(
      "About €400.00 a month left over, €400.00 over the next year",
    );
    fireEvent.click(
      within(card).getByTestId("plan-compare-view-card-open-1"),
    );
    expect(onOpen).toHaveBeenCalledWith(1);
  });
});
