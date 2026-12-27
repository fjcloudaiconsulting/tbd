/**
 * Tests for PlanCompareView (TBD-871): the summary of
 * GET /api/v1/scenarios/projection/compare.
 *
 * Checks:
 * - One row per plan, named in text (never colour alone).
 * - End of horizon and its difference from the last Actual point.
 * - Yearly consequence reads months[1] (the first FULL month) and
 *   names both under- and over-allocation.
 * - The over_funded note counts distinct goals.
 * - The chart has an accessible name; Open calls back with the plan id.
 */
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";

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

function makeProjection(overrides: Partial<PlanProjectionResponse> = {}): PlanProjectionResponse {
  return {
    currency: "EUR",
    actual: ACTUAL,
    with_plans: [
      ["2026-06-30", "3900.00"],
      ["2026-07-31", "4000.00"],
    ],
    goal_accounts: {},
    months: [
      {
        month: "2026-06-01",
        free_pool_net: "0",
        surplus_ex_plans: "10.00",
        allocated: "10.00",
        under_over: "0.00",
        annualised: "0.00",
      },
      {
        month: "2026-07-01",
        free_pool_net: "0",
        surplus_ex_plans: "500.00",
        allocated: "100.00",
        under_over: "400.00",
        annualised: "4800.00",
      },
    ],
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
    expect(screen.getByTestId("plan-compare-view-row-1")).toBeInTheDocument();
    expect(screen.getByTestId("plan-compare-view-row-2")).toBeInTheDocument();
    expect(screen.getByText("House fund")).toBeInTheDocument();
    // with_plans ends at 4000.00, actual at 4100.00 -> -100.00.
    expect(screen.getByTestId("plan-compare-view-diff-1").textContent).toBe("-€100.00");
  });

  it("reads the yearly consequence from months[1] and names unallocated", () => {
    render(<PlanCompareView results={[makeResult(1)]} plans={PLANS} />);
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toContain(
      "Leaves €4,800.00 a year unallocated",
    );
  });

  it("names over-allocation when under_over is negative", () => {
    const months = makeProjection().months.map((m, i) =>
      i === 1 ? { ...m, under_over: "-50.00", annualised: "-600.00" } : m,
    );
    render(<PlanCompareView results={[makeResult(1, { months })]} plans={PLANS} />);
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toContain(
      "Over-allocated by €600.00 a year",
    );
  });

  it("falls back to months[0] when it is the only month", () => {
    const months = [makeProjection().months[0]];
    render(<PlanCompareView results={[makeResult(1, { months })]} plans={PLANS} />);
    expect(screen.getByTestId("plan-compare-view-yearly-1").textContent).toContain(
      "unallocated",
    );
  });

  it("notes over-funded goals, counting each goal once", () => {
    const over_funded = [
      { plan_id: 1, goal_id: 7, month: "2026-06-01", excess: "10.00" },
      { plan_id: 1, goal_id: 7, month: "2026-07-01", excess: "10.00" },
      { plan_id: 1, goal_id: 8, month: "2026-07-01", excess: "5.00" },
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
});
