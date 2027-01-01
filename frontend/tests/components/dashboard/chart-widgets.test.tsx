/**
 * Tests for the 3 Phase-2b chart widget tiles:
 *   - SpendingDonutWidget
 *   - BudgetBarsWidget
 *   - ForecastBarsWidget
 *
 * Also covers the 3 new entries in emptyDashboardWidget and the 3 new
 * arms in renderDashboardWidget.
 *
 * Mock strategy:
 *   - useDashboard is mocked at the module boundary (same pattern as
 *     dashboard-widget-registry.test.tsx).
 *   - SeriesTooltip and BudgetSpentBarShape are mocked to lightweight
 *     stubs (they have their own test files).
 *   - recharts ResponsiveContainer is replaced with a plain <div> wrapper
 *     so jsdom does not complain about zero-dimension SVG containers.
 */
import React from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { vi } from "vitest";

import {
  emptyDashboardWidget,
  type DashboardWidgetType,
} from "@/lib/dashboard/widget-types";
import { renderDashboardWidget } from "@/components/dashboard/renderDashboardWidget";
import {
  useDashboard,
  type DashboardData,
} from "@/components/dashboard/DashboardDataProvider";
import type { Transaction } from "@/lib/types";

// ── Lightweight chart-lib stubs ───────────────────────────────────────────────

vi.mock("@/components/charts/SeriesTooltip", () => ({
  SeriesTooltip: () => null,
}));

vi.mock("@/lib/chart-shapes", () => ({
  BudgetSpentBarShape: () => null,
}));

vi.mock("recharts", async () => {
  const actual = await vi.importActual<typeof import("recharts")>("recharts");
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="responsive-container">{children}</div>
    ),
    // BarChart must pass children through so the stubbed Bar components render.
    // The real BarChart processes children internally (via React.Children) and
    // never outputs the children's JSX directly — so we stub it to a plain div.
    BarChart: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="bar-chart">{children}</div>
    ),
    // Stub Bar so its onClick prop is invokable via a data-testid button AND
    // its <Cell> children render into the DOM. The click-mapping tests fire
    // the button's onClick; the show-all tests count the rendered Cells (one
    // per category) to prove no per-category cap survives. The real recharts
    // Bar renders SVG in a canvas jsdom can't size and swallows its children,
    // so neither is reachable without this stub.
    Bar: ({
      dataKey,
      onClick,
      children,
    }: {
      dataKey?: string;
      onClick?: (data: unknown, index: number) => void;
      children?: React.ReactNode;
    }) => (
      <button
        data-testid={`bar-${dataKey ?? "unknown"}`}
        onClick={() => onClick?.({}, 0)}
      >
        {children}
      </button>
    ),
    // Each <Cell> becomes a countable span so tests can assert the rendered
    // category count reflects the full (un-capped) dataset. `data-fill`
    // carries the fill so the over/under-plan color pins can read it.
    Cell: ({ fill }: { fill?: string }) => (
      <span data-testid="cell" data-fill={fill} />
    ),
  };
});

// ── Mock DashboardDataProvider ────────────────────────────────────────────────

const MOCK_SETFILTER = vi.fn();
const MOCK_TOGGLE_SORT = vi.fn();

const MOCK_SPENDING_SORT = {
  field: "amount" as const,
  dir: "desc" as const,
  setSort: vi.fn(),
  reset: vi.fn(),
  isDefault: true,
};

const MOCK_DASHBOARD_DATA: DashboardData = {
  accounts: [],
  activeAccounts: [],
  pendingByAccount: {},
  forecast: null,
  forecastProjection: null,
  paymentWarnings: [],
  projectionFailed: false,
  projectionLoading: false,
  onRetryProjection: vi.fn(),
  rollupFailed: false,
  rollupLoading: false,
  onRetryRollup: vi.fn(),
  accountMonthEndForecast: null,
  accountMonthEndForecastError: false,
  periods: [],
  periodIdx: 0,
  setPeriodIdx: vi.fn(),
  selectedPeriod: null,
  isCurrentSelectedPeriod: true,
  isPastSelectedPeriod: false,
  isFutureSelectedPeriod: false,
  monthFrom: "2026-06-01",
  monthTo: "2026-06-30",
  jumpToCurrentPeriod: vi.fn(),
  budgets: [],
  dashBudgets: [],
  budgetChartData: [],
  donutData: [],
  totalSpend: 0,
  sortedSpending: [],
  spendingSort: MOCK_SPENDING_SORT,
  toggleSpendingSort: MOCK_TOGGLE_SORT,
  forecastExpenseItems: [],
  forecastChartRows: [],
  chartFilter: null,
  chartFilterMatch: "exact",
  chartFilterName: null,
  setChartFilter: MOCK_SETFILTER,
  transactions: [],
  txTotal: 0,
  page: 0,
  setPage: vi.fn(),
  pageSize: 10,
  setPageSize: vi.fn(),
  sortedVisibleTxs: [],
  dashSort: {
    field: "date" as const,
    dir: "desc" as const,
    setSort: vi.fn(),
    reset: vi.fn(),
    isDefault: true,
  },
  toggleDashSort: vi.fn(),
  canAdd: true,
  onToggleTransactionStatus: vi.fn(),
  loading: false,
  error: null,
  refresh: vi.fn(),
};

vi.mock("@/components/dashboard/DashboardDataProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/dashboard/DashboardDataProvider")
  >("@/components/dashboard/DashboardDataProvider");
  return {
    ...actual,
    useDashboard: vi.fn(() => MOCK_DASHBOARD_DATA),
  };
});

// Also mock the reports widget components to avoid SWR/API wiring in
// renderDashboardWidget's fall-through branch (same as registry test).
vi.mock("@/components/reports/widgets/KPIWidget", () => ({
  default: () => <div data-testid="kpi-widget-stub">KPIWidget</div>,
}));
vi.mock("@/components/reports/widgets/BarWidget", () => ({
  default: () => <div data-testid="bar-widget-stub">BarWidget</div>,
}));

// ── Helpers ───────────────────────────────────────────────────────────────────

function mockWith(overrides: Partial<DashboardData>) {
  vi.mocked(useDashboard).mockReturnValueOnce({
    ...MOCK_DASHBOARD_DATA,
    ...overrides,
  });
}

// ══════════════════════════════════════════════════════════════════════════════
// renderDashboardWidget — fill wrapper
// ══════════════════════════════════════════════════════════════════════════════

describe("renderDashboardWidget — fill wrapper", () => {
  it("outermost element carries h-full class (guards the fill() wrapper)", () => {
    const { container } = render(
      <>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>,
    );
    const outer = container.firstElementChild as HTMLElement | null;
    expect(outer).not.toBeNull();
    expect(outer!.classList.contains("h-full")).toBe(true);
  });
});

// ══════════════════════════════════════════════════════════════════════════════
// SpendingDonutWidget
// ══════════════════════════════════════════════════════════════════════════════

describe("SpendingDonutWidget", () => {
  it("renders 'Spending by Category' heading", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    expect(screen.getByText("Spending by Category")).toBeInTheDocument();
    // TBD-339: the slices are main categories; the tile says so.
    expect(
      screen.getByText("Subcategories are counted in their main category."),
    ).toBeInTheDocument();
  });

  it("renders empty state 'No expense data yet' when donutData is empty", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    expect(screen.getByText("No expense data yet")).toBeInTheDocument();
  });

  it("renders chart content when donutData has items", () => {
    mockWith({
      donutData: [{ categoryId: 7, name: "Food", value: 200 }],
      sortedSpending: [
        { categoryId: 7, name: "Food", value: 200, pct: 100, origIdx: 0 },
      ],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    // The legend row should appear for the category
    expect(screen.getByText("Food")).toBeInTheDocument();
  });

  it("clicking legend row calls setChartFilter with the category ID", () => {
    const setChartFilter = vi.fn();
    mockWith({
      donutData: [{ categoryId: 7, name: "Food", value: 200 }],
      sortedSpending: [
        { categoryId: 7, name: "Food", value: 200, pct: 100, origIdx: 0 },
      ],
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    // The legend buttons are the category rows — click the one with "Food"
    const btn = screen.getByRole("button", { name: /Food/i });
    fireEvent.click(btn);
    // TBD-221: the id, not the name (names are not unique). TBD-339: the
    // slice is a rolled-up master, so its drilldown is the subtree.
    expect(setChartFilter).toHaveBeenCalledWith(7, "subtree");
  });

  it("shows active filter badge when chartFilter is set", () => {
    mockWith({
      donutData: [{ categoryId: 7, name: "Food", value: 200 }],
      sortedSpending: [{ categoryId: 7, name: "Food", value: 200, pct: 100, origIdx: 0 }],
      chartFilter: 7,
      chartFilterName: "Food",
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    expect(screen.getByText(/Filtering: Food/)).toBeInTheDocument();
  });

  it("an EXACT filter on the same id (forecast bar) is not this slice's selection: no highlight, and a click switches to subtree", () => {
    const setChartFilter = vi.fn();
    mockWith({
      donutData: [{ categoryId: 7, name: "Food", value: 200 }],
      sortedSpending: [{ categoryId: 7, name: "Food", value: 200, pct: 100, origIdx: 0 }],
      chartFilter: 7,
      chartFilterMatch: "exact",
      chartFilterName: "Food",
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    const row = screen.getByRole("button", { name: /^Food/ });
    expect(row.className).not.toContain("bg-surface-overlay");
    fireEvent.click(row);
    expect(setChartFilter).toHaveBeenCalledWith(7, "subtree");
  });

  it("clicking filter badge clears chartFilter (calls setChartFilter(null))", () => {
    const setChartFilter = vi.fn();
    mockWith({
      donutData: [{ categoryId: 7, name: "Food", value: 200 }],
      sortedSpending: [{ categoryId: 7, name: "Food", value: 200, pct: 100, origIdx: 0 }],
      chartFilter: 7,
      chartFilterName: "Food",
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "w1"))}</>);
    // The filter badge button text contains "Filtering: Food ×"
    const badge = screen.getByText(/Filtering: Food/);
    fireEvent.click(badge);
    expect(setChartFilter).toHaveBeenCalledWith(null);
  });
});

// ══════════════════════════════════════════════════════════════════════════════
// BudgetBarsWidget
// ══════════════════════════════════════════════════════════════════════════════

const MOCK_BUDGET = {
  id: 1,
  category_id: 10,
  category_name: "Groceries",
  amount: 500,
  spent: 300,
  remaining: 200,
  percent_used: 60,
  over_budget: false,
  period_start: "2026-06-01",
  period_end: "2026-06-30",
};

describe("BudgetBarsWidget", () => {
  it("renders 'Budget Progress' heading", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    expect(screen.getByText("Budget Progress")).toBeInTheDocument();
  });

  it("renders empty state for current period when budgets is empty", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    expect(screen.getByText(/No budgets for this period/)).toBeInTheDocument();
  });

  it("renders past period empty state when isPastSelectedPeriod=true", () => {
    mockWith({ isPastSelectedPeriod: true });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    expect(screen.getByText(/No budgets were set for this period/)).toBeInTheDocument();
  });

  it("renders future period empty state when isFutureSelectedPeriod=true", () => {
    mockWith({ isFutureSelectedPeriod: true });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    expect(screen.getByText(/Future budgets live in Forecasts/)).toBeInTheDocument();
  });

  it("renders chart when budgets has items", () => {
    mockWith({
      budgets: [MOCK_BUDGET],
      dashBudgets: [MOCK_BUDGET],
      budgetChartData: [
        { name: "Groceries", spent: 300, remaining: 200, pct: 60 },
      ],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    // The chart container should be present (mocked ResponsiveContainer)
    expect(screen.getByTestId("responsive-container")).toBeInTheDocument();
  });

  it("clicking spent bar calls setChartFilter with the category ID", () => {
    const setChartFilter = vi.fn();
    mockWith({
      budgets: [MOCK_BUDGET],
      dashBudgets: [MOCK_BUDGET],
      budgetChartData: [{ name: "Groceries", spent: 300, remaining: 200, pct: 60 }],
      chartFilter: null,
      chartFilterName: null,
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    fireEvent.click(screen.getByTestId("bar-spent"));
    // TBD-221: the cross-tile filter is a category_id — the drilldown has to
    // reproduce the rollup's grouping, which is by id.
    // TBD-339: budgets roll a master up with its subcategories -> subtree.
    expect(setChartFilter).toHaveBeenCalledWith(MOCK_BUDGET.category_id, "subtree");
  });

  it("an EXACT filter on the same id (forecast bar) is not this bar's: a click switches to subtree instead of clearing", () => {
    const setChartFilter = vi.fn();
    mockWith({
      budgets: [MOCK_BUDGET],
      dashBudgets: [MOCK_BUDGET],
      budgetChartData: [{ name: "Groceries", spent: 300, remaining: 200, pct: 60 }],
      chartFilter: MOCK_BUDGET.category_id,
      chartFilterMatch: "exact",
      chartFilterName: "Groceries",
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    fireEvent.click(screen.getByTestId("bar-spent"));
    expect(setChartFilter).toHaveBeenCalledWith(MOCK_BUDGET.category_id, "subtree");
  });

  it("clicking spent bar when already active toggles filter to null", () => {
    const setChartFilter = vi.fn();
    mockWith({
      budgets: [MOCK_BUDGET],
      dashBudgets: [MOCK_BUDGET],
      budgetChartData: [{ name: "Groceries", spent: 300, remaining: 200, pct: 60 }],
      chartFilter: MOCK_BUDGET.category_id,
      chartFilterMatch: "subtree",
      chartFilterName: "Groceries",
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    fireEvent.click(screen.getByTestId("bar-spent"));
    expect(setChartFilter).toHaveBeenCalledWith(null, "subtree");
  });

  it("chart area flex-fills its box (flex-1 min-h-0, no fixed inline height) so all categories fit the resizable tile", () => {
    mockWith({
      budgets: [MOCK_BUDGET],
      dashBudgets: [MOCK_BUDGET],
      budgetChartData: [{ name: "Groceries", spent: 300, remaining: 200, pct: 60 }],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    const wrapper = screen.getByTestId("responsive-container").parentElement!;
    // The old code hard-coded style={{ height: dashBudgets.length * 40 }},
    // which capped the tile to the sliced count. The chart must now flex-fill.
    expect(wrapper.classList.contains("flex-1")).toBe(true);
    expect(wrapper.classList.contains("min-h-0")).toBe(true);
    expect(wrapper.style.height).toBe("");
  });

  it("renders one Cell per budget so ALL categories reach the chart (no per-category cap)", () => {
    // Seed 10 budgets. The spent Bar renders one <Cell> per dashBudgets entry;
    // the old code sliced the list, so a cap would show fewer than 10 cells.
    const budgets = Array.from({ length: 10 }, (_, i) => ({
      ...MOCK_BUDGET,
      id: i + 1,
      category_id: 100 + i,
      category_name: `Cat ${i}`,
    }));
    mockWith({
      budgets,
      dashBudgets: budgets,
      budgetChartData: budgets.map((b) => ({
        name: b.category_name,
        spent: 300,
        remaining: 200,
        pct: 60,
      })),
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "w2"))}</>);
    // Cells live in the spent Bar (the remaining Bar has no Cell children).
    const spentBar = screen.getByTestId("bar-spent");
    expect(spentBar.querySelectorAll('[data-testid="cell"]')).toHaveLength(10);
  });
});

// ══════════════════════════════════════════════════════════════════════════════
// ForecastBarsWidget
// ══════════════════════════════════════════════════════════════════════════════

const MOCK_FORECAST = {
  id: 1,
  org_id: 1,
  period_start: "2026-06-01",
  total_planned_expense: 1000,
  total_planned_income: 2000,
  items: [],
};

const MOCK_FORECAST_EXPENSE_ITEM = {
  id: 1,
  plan_id: 1,
  category_id: 5,
  category_name: "Transport",
  parent_id: null,
  type: "expense" as const,
  planned_amount: "200.00",
  actual_amount: "150.00",
  variance: "50.00",
  source: "manual" as const,
};

describe("ForecastBarsWidget", () => {
  it("renders 'Forecast by Category' heading", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    expect(screen.getByText("Forecast by Category")).toBeInTheDocument();
  });

  it("renders empty state when forecast is null", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    expect(screen.getByText(/No forecast for this period/)).toBeInTheDocument();
  });

  it("renders empty state when forecastExpenseItems is empty even with forecast", () => {
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    expect(screen.getByText(/No forecast for this period/)).toBeInTheDocument();
  });

  it("renders chart when forecast has expense items", () => {
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [MOCK_FORECAST_EXPENSE_ITEM],
      forecastChartRows: [
        {
          categoryId: 5,
          name: "Transport",
          planned: 200,
          actual: 150,
        },
      ],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    expect(screen.getByTestId("responsive-container")).toBeInTheDocument();
  });

  it("clicking planned bar calls setChartFilter with the category ID", () => {
    const setChartFilter = vi.fn();
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [MOCK_FORECAST_EXPENSE_ITEM],
      forecastChartRows: [{ categoryId: 5, name: "Transport", planned: 200, actual: 150 }],
      chartFilter: null,
      chartFilterName: null,
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    fireEvent.click(screen.getByTestId("bar-planned"));
    // TBD-221: category_id, matching the rollup's identity.
    // TBD-339: forecast rows are per own category -> exact.
    expect(setChartFilter).toHaveBeenCalledWith(MOCK_FORECAST_EXPENSE_ITEM.category_id, "exact");
  });

  it("a SUBTREE filter on the same id (budget bar) is not this bar's: a click switches to exact instead of clearing", () => {
    const setChartFilter = vi.fn();
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [MOCK_FORECAST_EXPENSE_ITEM],
      forecastChartRows: [{ categoryId: 5, name: "Transport", planned: 200, actual: 150 }],
      chartFilter: MOCK_FORECAST_EXPENSE_ITEM.category_id,
      chartFilterMatch: "subtree",
      chartFilterName: "Transport",
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    fireEvent.click(screen.getByTestId("bar-planned"));
    expect(setChartFilter).toHaveBeenCalledWith(MOCK_FORECAST_EXPENSE_ITEM.category_id, "exact");
  });

  it("clicking planned bar when already active toggles filter to null", () => {
    const setChartFilter = vi.fn();
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [MOCK_FORECAST_EXPENSE_ITEM],
      forecastChartRows: [{ categoryId: 5, name: "Transport", planned: 200, actual: 150 }],
      chartFilter: MOCK_FORECAST_EXPENSE_ITEM.category_id,
      chartFilterName: "Transport",
      setChartFilter,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    fireEvent.click(screen.getByTestId("bar-planned"));
    expect(setChartFilter).toHaveBeenCalledWith(null, "exact");
  });

  it("chart area flex-fills its box (flex-1 min-h-0, no fixed inline height) so all categories fit the resizable tile", () => {
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [MOCK_FORECAST_EXPENSE_ITEM],
      forecastChartRows: [{ categoryId: 5, name: "Transport", planned: 200, actual: 150 }],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    const wrapper = screen.getByTestId("responsive-container").parentElement!;
    // The old code hard-coded style={{ height: min(items,8) * 32 }}, capping
    // the tile to the sliced count. The chart must now flex-fill.
    expect(wrapper.classList.contains("flex-1")).toBe(true);
    expect(wrapper.classList.contains("min-h-0")).toBe(true);
    expect(wrapper.style.height).toBe("");
  });

  it("renders one Cell per forecast expense row so ALL categories reach the chart (no per-category cap)", () => {
    // Seed 10 forecast expense rows. The actual Bar renders one <Cell> per
    // forecastChartRows entry; the old code sliced the list, so a cap would
    // show fewer than 10 cells.
    const rows = Array.from({ length: 10 }, (_, i) => ({
      categoryId: i + 1,
      name: `Cat ${i}`,
      planned: 200,
      actual: 150,
    }));
    const items = Array.from({ length: 10 }, (_, i) => ({
      ...MOCK_FORECAST_EXPENSE_ITEM,
      id: i + 1,
      category_id: i + 1,
      category_name: `Cat ${i}`,
    }));
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: items,
      forecastChartRows: rows,
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);
    // Cells live in the actual Bar (the planned Bar has no Cell children).
    const actualBar = screen.getByTestId("bar-actual");
    expect(actualBar.querySelectorAll('[data-testid="cell"]')).toHaveLength(10);
  });

  // ── Ported from the deleted legacy dashboard-forecast-by-category-colors
  // test (TBD-341 review): the canvas tile renders the same chart, so the
  // fill classification and legend pins live here.
  it("paints actual-bar Cells red when actual > planned and green otherwise", () => {
    // Housing: actual 39.50 > planned 20 → over (danger). Groceries:
    // actual 200 < planned 500 → under (success). Mirrors the legacy
    // page-level repro of 2026-05-10.
    const items = [
      { ...MOCK_FORECAST_EXPENSE_ITEM, id: 1, category_id: 100, category_name: "Housing" },
      { ...MOCK_FORECAST_EXPENSE_ITEM, id: 2, category_id: 101, category_name: "Groceries" },
    ];
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: items,
      forecastChartRows: [
        { categoryId: 100, name: "Housing", planned: 20, actual: 39.5 },
        { categoryId: 101, name: "Groceries", planned: 500, actual: 200 },
      ],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);

    const actualBar = screen.getByTestId("bar-actual");
    const cells = actualBar.querySelectorAll('[data-testid="cell"]');
    expect(cells).toHaveLength(2);
    expect(cells[0].getAttribute("data-fill")).toBe("var(--color-danger)");
    expect(cells[1].getAttribute("data-fill")).toBe("var(--color-success)");
  });

  it("legend lists Planned, Under plan, and Over plan", () => {
    mockWith({
      forecast: MOCK_FORECAST,
      forecastExpenseItems: [MOCK_FORECAST_EXPENSE_ITEM],
      forecastChartRows: [{ categoryId: 5, name: "Transport", planned: 200, actual: 150 }],
    });
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "w3"))}</>);

    expect(screen.getByText("Planned")).toBeInTheDocument();
    expect(screen.getByText("Under plan")).toBeInTheDocument();
    expect(screen.getByText("Over plan")).toBeInTheDocument();
  });
});

// ══════════════════════════════════════════════════════════════════════════════
// emptyDashboardWidget — 3 new types
// ══════════════════════════════════════════════════════════════════════════════

describe("emptyDashboardWidget — 3 new chart tile types", () => {
  it("dash_spending returns correct grid {x:0,y:13,w:4,h:6}", () => {
    const w = emptyDashboardWidget("dash_spending", "ws");
    expect(w.grid).toEqual({ x: 0, y: 13, w: 4, h: 6 });
  });

  it("dash_budget returns correct grid {x:4,y:13,w:4,h:6}", () => {
    const w = emptyDashboardWidget("dash_budget", "wb");
    expect(w.grid).toEqual({ x: 4, y: 13, w: 4, h: 6 });
  });

  it("dash_forecast_category returns correct grid {x:8,y:13,w:4,h:6}", () => {
    const w = emptyDashboardWidget("dash_forecast_category", "wf");
    expect(w.grid).toEqual({ x: 8, y: 13, w: 4, h: 6 });
  });

  const NEW_TYPES: DashboardWidgetType[] = [
    "dash_spending",
    "dash_budget",
    "dash_forecast_category",
  ];

  it.each(NEW_TYPES)("has a non-empty title for %s", (type) => {
    const w = emptyDashboardWidget(type, "t");
    expect(w.title.length).toBeGreaterThan(0);
  });

  it.each(NEW_TYPES)("config is {} for %s", (type) => {
    const w = emptyDashboardWidget(type, "t");
    expect(w.config).toEqual({});
  });

  it("each call returns an independent grid object (no aliasing)", () => {
    const a = emptyDashboardWidget("dash_spending", "a");
    const b = emptyDashboardWidget("dash_spending", "b");
    a.grid.x = 99;
    expect(b.grid.x).toBe(0);
  });
});

// ══════════════════════════════════════════════════════════════════════════════
// renderDashboardWidget — 3 new arms
// ══════════════════════════════════════════════════════════════════════════════

describe("renderDashboardWidget — 3 new chart tile types", () => {
  it("dash_spending renders SpendingDonutWidget (check for 'Spending by Category')", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_spending", "ws"))}</>);
    expect(screen.getByText("Spending by Category")).toBeInTheDocument();
  });

  it("dash_budget renders BudgetBarsWidget (check for 'Budget Progress')", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_budget", "wb"))}</>);
    expect(screen.getByText("Budget Progress")).toBeInTheDocument();
  });

  it("dash_forecast_category renders ForecastBarsWidget (check for 'Forecast by Category')", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_forecast_category", "wf"))}</>);
    expect(screen.getByText("Forecast by Category")).toBeInTheDocument();
  });

  it("dash_recent_transactions renders RecentTransactionsWidget (check for 'Recent Transactions')", () => {
    render(<>{renderDashboardWidget(emptyDashboardWidget("dash_recent_transactions", "wr"))}</>);
    expect(screen.getByText("Recent Transactions")).toBeInTheDocument();
  });
});

// ══════════════════════════════════════════════════════════════════════════════
// RecentTransactionsWidget (Phase 2c)
// ══════════════════════════════════════════════════════════════════════════════

const TX: Transaction = {
  id: 1,
  account_id: 1,
  account_name: "Checking",
  category_id: 10,
  category_name: "Groceries",
  description: "Supermarket",
  amount: 50,
  type: "expense",
  status: "settled",
  linked_transaction_id: null,
  recurring_id: null,
  date: "2026-06-10",
  settled_date: null,
  is_imported: false,
  is_manual_adjustment: false,
  is_reverted: false,
  tags: [],
} as unknown as Transaction;

function renderRecentTx() {
  return render(
    <>{renderDashboardWidget(emptyDashboardWidget("dash_recent_transactions", "wr"))}</>,
  );
}

describe("RecentTransactionsWidget", () => {
  it("renders the 'No transactions this period.' empty state when canAdd and no rows", () => {
    mockWith({ transactions: [], sortedVisibleTxs: [], canAdd: true });
    renderRecentTx();
    expect(screen.getByText("No transactions this period.")).toBeInTheDocument();
  });

  it("renders the setup-incomplete empty state when canAdd is false", () => {
    mockWith({ transactions: [], sortedVisibleTxs: [], canAdd: false });
    renderRecentTx();
    expect(
      screen.getByText("Create accounts and categories first."),
    ).toBeInTheDocument();
  });

  it("renders a transaction row and clicking the status pill calls onToggleTransactionStatus", () => {
    const onToggleTransactionStatus = vi.fn().mockResolvedValue(undefined);
    mockWith({
      transactions: [TX],
      sortedVisibleTxs: [TX],
      onToggleTransactionStatus,
    });
    renderRecentTx();
    expect(screen.getByText("Supermarket")).toBeInTheDocument();
    const pill = screen.getByRole("button", { name: /Mark as pending/i });
    fireEvent.click(pill);
    expect(onToggleTransactionStatus).toHaveBeenCalledWith(TX);
  });

  it("clicking a sort header calls toggleDashSort with that field", () => {
    const toggleDashSort = vi.fn();
    mockWith({
      transactions: [TX],
      sortedVisibleTxs: [TX],
      toggleDashSort,
    });
    renderRecentTx();
    fireEvent.click(
      screen.getByRole("button", { name: /Sort transactions by amount/i }),
    );
    expect(toggleDashSort).toHaveBeenCalledWith("amount");
  });

  it("shows pagination when txTotal exceeds the page size and no chartFilter", () => {
    mockWith({
      transactions: [TX],
      sortedVisibleTxs: [TX],
      txTotal: 25,
      page: 0,
      pageSize: 10,
      chartFilter: null,
      chartFilterName: null,
    });
    renderRecentTx();
    expect(
      screen.getByRole("button", { name: /Next page/i }),
    ).toBeInTheDocument();
  });

  it("clicking Next calls setPage with the zero-based next page (n-1 mapping)", () => {
    const setPage = vi.fn();
    mockWith({
      transactions: [TX],
      sortedVisibleTxs: [TX],
      txTotal: 25,
      page: 0,
      pageSize: 10,
      chartFilter: null,
      chartFilterName: null,
      setPage,
    });
    renderRecentTx();
    // Pagination is 1-based (page={page+1}); Next → onPageChange(2) → setPage(1).
    fireEvent.click(screen.getByRole("button", { name: /Next page/i }));
    expect(setPage).toHaveBeenCalledWith(1);
  });

  it("offers a page-size selector (10–100) and calls setPageSize on change, even when rows fit one page", () => {
    const setPageSize = vi.fn();
    mockWith({
      transactions: [TX],
      sortedVisibleTxs: [TX],
      // Fewer rows than a page — the selector must still render so the user can
      // ask for more rows to fill a resized card.
      txTotal: 5,
      page: 0,
      pageSize: 10,
      chartFilter: null,
      chartFilterName: null,
      setPageSize,
    });
    renderRecentTx();
    const select = screen.getByRole("combobox");
    // Default option set is PAGE_SIZE_OPTIONS = [10, 25, 50, 100].
    expect(
      Array.from(select.querySelectorAll("option")).map((o) => o.textContent),
    ).toEqual(expect.arrayContaining(["10", "25", "50", "100"]));
    fireEvent.change(select, { target: { value: "50" } });
    expect(setPageSize).toHaveBeenCalledWith(50);
  });

  it("keeps pagination while a chartFilter is active (the drilldown is paginated)", () => {
    // ⚠ INVERTED by TBD-221. The pager used to hide under a chart filter
    // because the filtered list was a client slice of an in-memory snapshot
    // and had no server pages. The drilldown is a paginated SERVER query now,
    // and `txTotal` is that query's own total — so hiding the pager would cap
    // the slice's list at one page while its total said otherwise, which is
    // the same silent truncation this ticket removed.
    mockWith({
      transactions: [TX],
      sortedVisibleTxs: [TX],
      txTotal: 25,
      page: 0,
      pageSize: 10,
      chartFilter: 5,
      chartFilterName: "Groceries",
    });
    renderRecentTx();
    expect(
      screen.getByRole("button", { name: /Next page/i }),
    ).toBeInTheDocument();
  });

  it("does not render pager or page-size selector when txTotal is 0", () => {
    mockWith({
      transactions: [],
      sortedVisibleTxs: [],
      txTotal: 0,
      page: 0,
      pageSize: 10,
      chartFilter: null,
      chartFilterName: null,
      canAdd: true,
    });
    renderRecentTx();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("scroll region carries flex-1 and overflow-y-auto classes", () => {
    const { container } = renderRecentTx();
    const scrollEl = container.querySelector("[aria-label='Recent transactions list']");
    expect(scrollEl).not.toBeNull();
    expect(scrollEl!.classList.contains("flex-1")).toBe(true);
    expect(scrollEl!.classList.contains("overflow-y-auto")).toBe(true);
  });
});
