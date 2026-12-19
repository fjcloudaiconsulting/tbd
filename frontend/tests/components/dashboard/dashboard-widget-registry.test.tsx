/**
 * Tests for the dashboard widget registry:
 *   - emptyDashboardWidget (widget-types.ts)
 *   - renderDashboardWidget (renderDashboardWidget.tsx)
 *
 * Mock strategy:
 *   - useDashboard is mocked at the module boundary so the 3 tile wrappers
 *     can render without a real DashboardDataProvider.
 *   - Reports widget components are mocked to lightweight stubs so the
 *     fall-through branch can be tested without real API/SWR wiring.
 */
import React from "react";
import { render, screen } from "@testing-library/react";

import {
  emptyDashboardWidget,
  type DashboardWidget,
  type DashboardWidgetType,
} from "@/lib/dashboard/widget-types";
import { renderDashboardWidget } from "@/components/dashboard/renderDashboardWidget";
import type { Widget } from "@/lib/reports/types";
import {
  useDashboard,
  type DashboardData,
} from "@/components/dashboard/DashboardDataProvider";

// ── Mock DashboardDataProvider ────────────────────────────────────────────────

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
  // Phase 2b chart data
  budgets: [],
  dashBudgets: [],
  budgetChartData: [],
  donutData: [],
  totalSpend: 0,
  sortedSpending: [],
  spendingSort: {
    field: "amount",
    dir: "desc",
    setSort: vi.fn(),
    reset: vi.fn(),
    isDefault: true,
  },
  toggleSpendingSort: vi.fn(),
  forecastExpenseItems: [],
  forecastChartRows: [],
  chartFilter: null,
  chartFilterMatch: "exact",
  chartFilterName: null,
  setChartFilter: vi.fn(),
  // Phase 2c recent transactions
  transactions: [],
  txTotal: 0,
  page: 0,
  setPage: vi.fn(),
  pageSize: 10,
  setPageSize: vi.fn(),
  sortedVisibleTxs: [],
  dashSort: {
    field: "date",
    dir: "desc",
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

// ── Mock reports widget components (fall-through branch) ──────────────────────
// Lightweight stubs so the fall-through dispatch renders without SWR/API.

vi.mock("@/components/reports/widgets/KPIWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="kpi-widget-stub" data-widget-type={widget.type}>
      KPIWidget
    </div>
  ),
}));
vi.mock("@/components/reports/widgets/BarWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="bar-widget-stub" data-widget-type={widget.type}>
      BarWidget
    </div>
  ),
}));
vi.mock("@/components/reports/widgets/LineWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="line-widget-stub" data-widget-type={widget.type}>
      LineWidget
    </div>
  ),
}));
vi.mock("@/components/reports/widgets/AreaWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="area-widget-stub" data-widget-type={widget.type}>
      AreaWidget
    </div>
  ),
}));
vi.mock("@/components/reports/widgets/PieWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="pie-widget-stub" data-widget-type={widget.type}>
      PieWidget
    </div>
  ),
}));
vi.mock("@/components/reports/widgets/SparklineWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="sparkline-widget-stub" data-widget-type={widget.type}>
      SparklineWidget
    </div>
  ),
}));
vi.mock("@/components/reports/widgets/TableWidget", () => ({
  default: ({ widget }: { widget: Widget }) => (
    <div data-testid="table-widget-stub" data-widget-type={widget.type}>
      TableWidget
    </div>
  ),
}));

// ── emptyDashboardWidget ──────────────────────────────────────────────────────

describe("emptyDashboardWidget", () => {
  it("returns a widget with the correct type for dash_on_track", () => {
    const w = emptyDashboardWidget("dash_on_track", "w1");
    expect(w.type).toBe("dash_on_track");
    expect(w.id).toBe("w1");
    expect(w.config).toEqual({});
  });

  it("returns the full-width hero grid for dash_on_track", () => {
    const w = emptyDashboardWidget("dash_on_track", "w1");
    expect(w.grid).toEqual({ x: 0, y: 0, w: 12, h: 4 });
  });

  it("returns a widget with the correct type for dash_accounts", () => {
    const w = emptyDashboardWidget("dash_accounts", "w2");
    expect(w.type).toBe("dash_accounts");
    expect(w.id).toBe("w2");
    expect(w.config).toEqual({});
  });

  it("returns the left-column grid for dash_accounts", () => {
    const w = emptyDashboardWidget("dash_accounts", "w2");
    expect(w.grid).toEqual({ x: 0, y: 4, w: 4, h: 9 });
  });

  it("returns a widget with the correct type for dash_account_forecast", () => {
    const w = emptyDashboardWidget("dash_account_forecast", "w3");
    expect(w.type).toBe("dash_account_forecast");
    expect(w.id).toBe("w3");
    expect(w.config).toEqual({});
  });

  it("returns the right-column grid for dash_account_forecast", () => {
    const w = emptyDashboardWidget("dash_account_forecast", "w3");
    expect(w.grid).toEqual({ x: 4, y: 4, w: 8, h: 9 });
  });

  it("each call returns an independent grid object (no aliasing)", () => {
    const a = emptyDashboardWidget("dash_on_track", "a");
    const b = emptyDashboardWidget("dash_on_track", "b");
    a.grid.x = 99;
    expect(b.grid.x).toBe(0);
  });

  const ALL_TYPES: DashboardWidgetType[] = [
    "dash_on_track",
    "dash_accounts",
    "dash_account_forecast",
  ];

  it.each(ALL_TYPES)("has a non-empty title for %s", (type) => {
    const w = emptyDashboardWidget(type, "t");
    expect(w.title.length).toBeGreaterThan(0);
  });
});

// ── renderDashboardWidget — dashboard-native tiles ────────────────────────────

describe("renderDashboardWidget — dashboard-native tiles", () => {
  function renderWidget(w: DashboardWidget) {
    const { container } = render(<>{renderDashboardWidget(w)}</>);
    return container;
  }

  it("renders OnTrackTile for dash_on_track", () => {
    const w = emptyDashboardWidget("dash_on_track", "w1");
    renderWidget(w);
    // OnTrackTile renders a section with data-testid="on-track-tile"
    expect(screen.getByTestId("on-track-tile")).toBeInTheDocument();
  });

  it("renders nothing (null) for dash_accounts with no accounts", () => {
    // AccountTilesCard returns null when accounts array is empty.
    const w = emptyDashboardWidget("dash_accounts", "w2");
    const container = renderWidget(w);
    // No account-tiles-card — AccountTilesCard returns null for empty accounts.
    expect(container.querySelector("[data-testid='account-tiles-card']")).toBeNull();
  });

  it("renders AccountForecastWidget without throwing when no accounts present", () => {
    const w = emptyDashboardWidget("dash_account_forecast", "w3");
    // AccountMonthEndForecast returns null when hasAnyAccounts is false.
    // With our mock (activeAccounts: []), the container renders empty.
    // Assert that the component is registered and the dispatch returns null
    // gracefully (no crash, no error-state testid in the DOM).
    const container = renderWidget(w);
    expect(
      container.querySelector("[data-testid='account-month-end-forecast']"),
    ).toBeNull();
  });

  it("renders LoanPayoffTile for dash_loan_payoff (guards the silent-blank render arm)", () => {
    // The switch has a default arm delegating to renderReportWidget (→ null for
    // an unknown dash_* type), so a MISSING case compiles clean and ships a blank
    // tile. This is the only test that fails loudly if the render arm is dropped.
    const w = emptyDashboardWidget("dash_loan_payoff", "wlp");
    renderWidget(w);
    // Empty activeAccounts → the tile still renders its shell (empty state).
    expect(screen.getByTestId("loan-payoff-tile")).toBeInTheDocument();
  });

  it("renders the forecast tile wrapper with accounts present", () => {
    const ACCT = {
      id: 1,
      name: "Checking",
      account_type_id: 1,
      account_type_name: "Checking",
      account_type_slug: "checking",
      balance: 1000,
      currency: "EUR",
      is_active: true,
      close_day: null,
      is_default: true,
    };
    vi.mocked(useDashboard).mockReturnValueOnce({
      ...MOCK_DASHBOARD_DATA,
      activeAccounts: [ACCT],
    });
    const w = emptyDashboardWidget("dash_account_forecast", "w3");
    render(<>{renderDashboardWidget(w)}</>);
    expect(screen.getByTestId("account-month-end-forecast")).toBeInTheDocument();
  });
});

// ── renderDashboardWidget — reports fall-through ──────────────────────────────

describe("renderDashboardWidget — reports fall-through", () => {
  const CANVAS_FILTERS = {};

  function stubWidget(type: Widget["type"]): Widget {
    return {
      id: "w_stub",
      type,
      title: "stub",
      grid: { x: 0, y: 0, w: 6, h: 4 },
      config: {
        dataset: "transactions",
        measure: { agg: "sum", field: "amount" },
        dimensions: [],
        format: "currency",
      },
    } as unknown as Widget;
  }

  // "sankey" is intentionally absent: the backend WidgetType enum does not
  // accept "sankey", so a sankey widget can never be persisted/loaded on the
  // dashboard. The arm was removed from renderDashboardWidget (FIX 1).
  const REPORT_TYPES: Array<[Widget["type"], string]> = [
    ["kpi", "kpi-widget-stub"],
    ["bar", "bar-widget-stub"],
    ["line", "line-widget-stub"],
    ["area", "area-widget-stub"],
    ["pie", "pie-widget-stub"],
    ["sparkline", "sparkline-widget-stub"],
    ["stacked_bar", "bar-widget-stub"],
    ["table", "table-widget-stub"],
  ];

  // ⚠ F29 — after TBD-382 both `bar` and `stacked_bar` route to
  // `bar-widget-stub`. Asserting only that the stub rendered would let a
  // retargeted row pass while proving strictly less, so each stub echoes the
  // widget it was handed and every case asserts its OWN type came through.
  it.each(REPORT_TYPES)(
    "delegates %s widget to the reports renderer, carrying its OWN type through",
    (type, testId) => {
      const w = stubWidget(type);
      render(<>{renderDashboardWidget(w, CANVAS_FILTERS, false)}</>);
      const el = screen.getByTestId(testId);
      expect(el).toBeInTheDocument();
      expect(el).toHaveAttribute("data-widget-type", type);
    },
  );
});
