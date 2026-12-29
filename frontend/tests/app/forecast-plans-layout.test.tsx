import React from "react";
import {
  fireEvent,
  renderWithSWR,
  screen,
  waitFor,
} from "../utils/render-with-swr";

import ForecastPlansClient from "@/app/forecast-plans/ForecastPlansClient";
import { useAuth } from "@/components/auth/AuthProvider";
import { apiFetch } from "@/lib/api";
import type { BillingPeriod, Category, ForecastPlan } from "@/lib/types";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/forecast-plans",
  useSearchParams: () => ({ get: () => null }),
}));

vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="app-shell">{children}</div>
  ),
}));

vi.mock("@/components/auth/AuthProvider", () => ({
  useAuth: vi.fn(() => ({
    user: { id: 1, role: "owner", is_superadmin: false },
  })),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

// Weak mock: the chart is absent here, not rendered. For real chart output see rechartsWithFixedSize() in tests/utils/recharts.tsx (TBD-446).
vi.mock("recharts", () => ({
  ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  BarChart: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  Bar: () => null,
  XAxis: () => null,
  YAxis: () => null,
  Tooltip: () => null,
  Cell: () => null,
}));

const CATEGORIES: Category[] = [
  {
    id: 20,
    name: "Groceries",
    type: "expense",
    parent_id: null,
    parent_name: null,
    description: null,
    slug: "groceries",
    is_system: false,
    transaction_count: 0,
  },
];

const PERIOD: BillingPeriod = {
  id: 1,
  start_date: "2026-05-01",
  end_date: null,
};

function makePlan(
  items: Array<{
    id?: number;
    category_id: number;
    category_name?: string;
    type: "income" | "expense";
    planned_amount: number;
    actual_amount?: number;
    variance?: number;
    source?: "manual" | "recurring" | "history";
    parent_id?: number | null;
  }> = [],
): ForecastPlan {
  const totalPlannedIncome = items
    .filter((i) => i.type === "income")
    .reduce((s, i) => s + i.planned_amount, 0);
  const totalPlannedExpense = items
    .filter((i) => i.type === "expense")
    .reduce((s, i) => s + i.planned_amount, 0);
  return {
    id: 100,
    billing_period_id: PERIOD.id,
    period_start: PERIOD.start_date,
    period_end: null,
    status: "draft" as ForecastPlan["status"],
    total_planned_income: totalPlannedIncome,
    total_planned_expense: totalPlannedExpense,
    total_actual_income: 0,
    total_actual_expense: 0,
    forecast_input_granularity: "master",
    items: items.map((it, idx) => ({
      id: it.id ?? idx + 1,
      plan_id: 100,
      category_id: it.category_id,
      category_name: it.category_name ?? "Cat",
      parent_id: it.parent_id ?? null,
      type: it.type,
      planned_amount: it.planned_amount,
      source: it.source ?? "manual",
      actual_amount: it.actual_amount ?? 0,
      variance: it.variance ?? 0,
    })),
  };
}

function mockApiFetch(plan: ForecastPlan) {
  (apiFetch as unknown as ReturnType<typeof vi.fn>).mockImplementation(
    (path: string) => {
      if (path.startsWith("/api/v1/settings/billing-periods/ensure-future")) {
        return Promise.resolve([]);
      }
      if (path === "/api/v1/settings/billing-periods") {
        return Promise.resolve([PERIOD]);
      }
      if (path.startsWith("/api/v1/forecast-plans?")) {
        return Promise.resolve(plan);
      }
      if (path.startsWith("/api/v1/forecast-plans/refresh-from-sources")) {
        return Promise.resolve(plan);
      }
      if (path.includes("/populate")) {
        return Promise.resolve(plan);
      }
      return Promise.resolve(plan);
    },
  );
}

function renderClient(plan: ForecastPlan) {
  return renderWithSWR(
    <ForecastPlansClient
      initialPeriods={[PERIOD]}
      initialCategories={CATEGORIES}
      initialPlan={plan}
    />,
  );
}

describe("ForecastPlans page — proportional layout", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    vi.mocked(useAuth).mockReturnValue({
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      user: { id: 1, role: "owner", is_superadmin: false } as any,
    } as never);
  });

  it("KPI summary tiles: all four labels and values render when plan has items", async () => {
    const plan = makePlan([
      {
        category_id: 20,
        category_name: "Groceries",
        type: "expense",
        planned_amount: 500,
        actual_amount: 300,
        variance: -200,
        source: "manual",
      },
    ]);
    mockApiFetch(plan);
    renderClient(plan);

    await waitFor(() => {
      expect(screen.getByText("Planned Income")).toBeInTheDocument();
    });

    expect(screen.getByText("Planned Expenses")).toBeInTheDocument();
    expect(screen.getByText("Planned Net")).toBeInTheDocument();
    expect(screen.getByText("Actual Net")).toBeInTheDocument();

    // All four tiles rendered — each StatCard wraps its label in a <p>;
    // verify the StatCard outer div contains the label.
    const expensesLabel = screen.getByText("Planned Expenses");
    const tile = expensesLabel.closest("div");
    expect(tile).not.toBeNull();
    // Planned Income and Planned Expenses carry sub rows (Actual: …);
    // assert those sub elements render (confirms StatCard sub prop is wired).
    const subs = screen.getAllByTestId("stat-card-sub");
    expect(subs.length).toBeGreaterThanOrEqual(2);
  });

  it("Planned vs Actual chart sits inside forecast-chart-container", async () => {
    const plan = makePlan([
      {
        category_id: 20,
        category_name: "Groceries",
        type: "expense",
        planned_amount: 500,
        actual_amount: 300,
        variance: -200,
        source: "manual",
      },
    ]);
    mockApiFetch(plan);
    renderClient(plan);

    // Wait for the toggle to appear (defaults off), then click to show details.
    // The chart heading renders whenever chartData is non-empty (the
    // expense item above populates chartData). TBD-465 removed the toggle.
    await waitFor(() => {
      expect(
        screen.getByText("Planned vs Actual (Expenses)"),
      ).toBeInTheDocument();
    });

    const chartContainer = screen.getByTestId("forecast-chart-container");
    const chartHeading = screen.getByText("Planned vs Actual (Expenses)");
    expect(chartContainer).toContainElement(chartHeading);
  });

  it("legend card renders beside the chart", async () => {
    const plan = makePlan([
      {
        category_id: 20,
        category_name: "Groceries",
        type: "expense",
        planned_amount: 500,
        actual_amount: 200,
        variance: -300,
        source: "manual",
      },
    ]);
    mockApiFetch(plan);
    renderClient(plan);

    // Wait for the toggle to appear (defaults off).
    await waitFor(() => {
      expect(
        screen.getByText("Planned vs Actual (Expenses)"),
      ).toBeInTheDocument();
    });

    // Both chart container and legend card must be present.
    expect(screen.getByTestId("forecast-chart-container")).toBeInTheDocument();
    expect(screen.getByTestId("forecast-chart-legend")).toBeInTheDocument();
  });
});

// The suggestion API refuses any other period, though each of these is an editable draft.
it("offers suggested amounts for the open period and the next one only", async () => {
  const roster: BillingPeriod[] = [
    { id: 3, start_date: "2026-07-01", end_date: "2026-07-31" },
    { id: 2, start_date: "2026-06-01", end_date: "2026-06-30" },
    PERIOD,
    { id: 4, start_date: "2026-04-01", end_date: "2026-04-30" },
  ];
  const plan = makePlan([{ category_id: 20, type: "expense", planned_amount: 500 }]);
  mockApiFetch(plan);
  const byPlan = vi.mocked(apiFetch).getMockImplementation()!;
  vi.mocked(apiFetch).mockImplementation((path, init) => {
    if (path === "/api/v1/settings/billing-periods") return Promise.resolve(roster);
    const period = roster.find((p) => path === `/api/v1/forecast-plans?period_start=${p.start_date}`);
    return period
      ? Promise.resolve({ ...plan, billing_period_id: period.id, period_start: period.start_date, period_end: period.end_date })
      : byPlan(path, init);
  });
  renderWithSWR(
    <ForecastPlansClient initialPeriods={roster} initialCategories={CATEGORIES} initialPlan={plan} />,
  );
  const offered = async () => {
    await screen.findByRole("button", { name: "+ Add Item" });
    return screen.queryByRole("button", { name: "Suggest amounts" }) !== null;
  };
  const go = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

  expect(await offered()).toBe(true); // open
  go("Newer period");
  expect(await offered()).toBe(true); // next
  go("Newer period");
  expect(await offered()).toBe(false); // the one after
  go("Older period");
  go("Older period");
  go("Older period");
  expect(await offered()).toBe(false); // past
});
