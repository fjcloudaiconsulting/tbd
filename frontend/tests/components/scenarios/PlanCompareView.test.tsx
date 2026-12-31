/**
 * Tests for PlanCompareView (TBD-871): the summary of
 * GET /api/v1/scenarios/projection/compare.
 *
 * Checks:
 * - One row per plan, named in text (never colour alone).
 * - End of horizon and its change from that plan's own path: each
 *   plan's ``actual`` differs (goal accounts are out of its free
 *   pool), so there is no shared Actual line to compare against.
 * - The yearly consequence is ``yearAhead``: the total
 *   under_over over the next 12 full months (months[0], the partial
 *   current month, is left out), stated as a monthly and a yearly
 *   figure in both directions plus months that still fall short.
 * - The over_funded note counts distinct goals.
 * - The chart has an accessible name; Open calls back with the plan id.
 */
import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";

import {
  compareRows,
  compareTickLabel,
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
  // Each Line renders a marker so tests can see which lines exist
  // (e.g. that no shared "Actual" line is drawn).
  Line: ({ dataKey, name }: { dataKey?: string; name?: string }) => (
    <div data-testid={`recharts-line-${dataKey}`} data-line-name={name} />
  ),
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
      // UTC fixture (TBD-314): the projection series is keyed by UTC dates.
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
  it("states what the projection counts, only once plans are compared", () => {
    const { unmount } = render(
      <PlanCompareView results={[]} plans={PLANS} />,
    );
    expect(screen.getByTestId("plan-compare-view-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("plan-compare-scope")).toBeNull();
    unmount();

    render(
      <PlanCompareView results={[makeResult(1), makeResult(2)]} plans={PLANS} />,
    );
    const note = screen.getByTestId("plan-compare-scope");
    expect(note).toHaveTextContent(
      "This counts your recurring income and expenses and your pending payments",
    );
    expect(note.querySelector("a")).toHaveAttribute("href", "/recurring");
  });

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
    // with_plans ends at 4000.00, this plan's own actual at 4100.00 -> -100.00.
    expect(screen.getByTestId("plan-compare-view-diff-1").textContent).toBe("-€100.00");
  });

  it("states each plan's change from its own path and draws no shared Actual line", () => {
    render(
      <PlanCompareView
        results={[
          makeResult(1, {
            actual: [
              ["2026-06-30", "4000.00"],
              ["2026-07-31", "4100.00"],
            ],
            with_plans: [
              ["2026-06-30", "3900.00"],
              ["2026-07-31", "4000.00"],
            ],
          }),
          makeResult(2, {
            // Its own path ends elsewhere (1050, not 4100): the old
            // shared-actual code would read -€3,050.00 here.
            actual: [
              ["2026-06-30", "1000.00"],
              ["2026-07-31", "1050.00"],
            ],
            with_plans: [
              ["2026-06-30", "1000.00"],
              ["2026-07-31", "1050.00"],
            ],
          }),
        ]}
        plans={PLANS}
      />,
    );
    expect(screen.getByTestId("plan-compare-view-diff-1").textContent).toBe("-€100.00");
    expect(screen.getByTestId("plan-compare-view-diff-2").textContent).toBe("no change");
    expect(screen.queryByTestId("recharts-line-actual")).toBeNull();
    expect(screen.getByTestId("recharts-line-plan_1")).toBeInTheDocument();
    expect(screen.getByTestId("recharts-line-plan_2")).toBeInTheDocument();
  });

  it("builds one chart row per date with every plan's value on a daily series", () => {
    const daily = (n: number, base: number): [string, string][] =>
      Array.from({ length: n }, (_, i) => {
        const d = new Date(Date.UTC(2026, 5, 15 + i));
        // UTC fixture (TBD-314): the projection series is keyed by UTC dates.
        return [d.toISOString().slice(0, 10), String(base + i)];
      });
    const rows = compareRows([
      makeResult(1, { with_plans: daily(730, 1000) }),
      makeResult(2, { with_plans: daily(730, 2000) }),
    ]);
    expect(rows).toHaveLength(730);
    expect(rows[0].t).toBe(Date.parse("2026-06-15T00:00:00Z"));
    for (let i = 0; i < rows.length; i++) {
      expect(rows[i].plan_1).toBe(1000 + i);
      expect(rows[i].plan_2).toBe(2000 + i);
      if (i > 0) expect(rows[i].t).toBeGreaterThan(rows[i - 1].t);
    }
  });

  it("labels a mid-month daily tick as Mon YYYY", () => {
    expect(compareTickLabel(Date.parse("2026-08-17T00:00:00Z"))).toBe("Aug 2026");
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
      "About €600.00 a month left before everyday spending, €1,200.00 over the next year",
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
    expect(card.textContent).toContain("change from today");
    expect(card.textContent).toContain("-€100.00");
    expect(card.textContent).toContain(
      "About €400.00 a month left before everyday spending, €400.00 over the next year",
    );
    fireEvent.click(
      within(card).getByTestId("plan-compare-view-card-open-1"),
    );
    expect(onOpen).toHaveBeenCalledWith(1);
  });
});
