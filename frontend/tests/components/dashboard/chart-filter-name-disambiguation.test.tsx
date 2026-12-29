/**
 * TBD-326: the filter badge and the forecast bars disambiguate same-named
 * subcategories.
 *
 * Both live dashboard shells are covered:
 *   - CustomDashboard: DashboardDataProvider + SpendingDonutWidget +
 *     ForecastBarsWidget.
 *   - LegacyDashboard (flag-gated rollback): app/dashboard/page.tsx.
 *
 * A forecast bar can filter a subcategory, and two subcategories under
 * different masters may share a name. When they do, the badge must read
 * "Name (Master)"; a unique name stays unqualified. The filter itself keeps
 * using the category id (exact match for a forecast-bar filter).
 */
import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";

import { renderWithSWR } from "@/tests/utils/render-with-swr";
import {
  DashboardDataProvider,
  useDashboard,
} from "@/components/dashboard/DashboardDataProvider";
import ForecastBarsWidget from "@/components/dashboard/widgets/ForecastBarsWidget";
import SpendingDonutWidget from "@/components/dashboard/widgets/SpendingDonutWidget";
import DashboardPage from "@/app/dashboard/page";
import { useAuth } from "@/components/auth/AuthProvider";
import { apiFetch } from "@/lib/api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/lib/pagination", async () => {
  const actual =
    await vi.importActual<typeof import("@/lib/pagination")>("@/lib/pagination");
  return { ...actual, fetchAll: vi.fn(async () => []) };
});

vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/auth/AuthProvider")
  >("@/components/auth/AuthProvider");
  return {
    ...actual,
    useAuth: vi.fn(),
    AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  };
});

const stableRouter = { push: vi.fn(), replace: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: () => stableRouter,
  usePathname: () => "/dashboard",
}));

// The legacy Forecast by Category bar is a Recharts <Bar>; jsdom has no chart
// layout, so stub the pieces this page touches and make the planned bar
// clickable (index 0 = first forecast expense item).
vi.mock("recharts", async () => {
  const actual = await vi.importActual<typeof import("recharts")>("recharts");
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="responsive-container">{children}</div>
    ),
    BarChart: ({
      data,
      children,
    }: {
      data?: readonly { name: string }[];
      children: React.ReactNode;
    }) => (
      <div
        data-testid="bar-chart"
        data-names={(data ?? []).map((d) => d.name).join("|")}
      >
        {children}
      </div>
    ),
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
        type="button"
        data-testid={`bar-${dataKey ?? "unknown"}`}
        onClick={() => onClick?.({}, 0)}
      >
        {children}
      </button>
    ),
    Cell: () => <span data-testid="cell" />,
    XAxis: () => null,
    YAxis: () => null,
    Tooltip: () => null,
    PieChart: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="pie-chart">{children}</div>
    ),
    Pie: () => null,
  };
});

// ── fixtures ─────────────────────────────────────────────────────────────────

const USER = {
  id: 1,
  username: "u",
  email: "u@x.io",
  first_name: null,
  last_name: null,
  phone: null,
  avatar_url: null,
  email_verified: true,
  role: "owner",
  org_id: 1,
  org_name: "Acme",
  billing_cycle_day: 1,
  is_superadmin: false,
  is_active: true,
  mfa_enabled: false,
  subscription_status: null,
  subscription_plan: null,
  trial_end: null,
};

const PERIOD = { id: 1, start_date: "2026-05-01", end_date: null };

const HOUSEHOLD_ID = 100;
const PERSONAL_ID = 101;
const GROCERIES_HOUSEHOLD_ID = 110;
const GROCERIES_PERSONAL_ID = 120;
const DINING_ID = 130;

function category(
  id: number,
  name: string,
  parentId: number | null,
  parentName: string | null,
) {
  return {
    id,
    name,
    type: "expense" as const,
    parent_id: parentId,
    parent_name: parentName,
    description: null,
    slug: `cat-${id}`,
    is_system: false,
    transaction_count: 0,
  };
}

// Two subcategories named "Groceries" under different masters, plus a unique
// subcategory "Dining".
const CATEGORIES = [
  category(HOUSEHOLD_ID, "Household", null, null),
  category(PERSONAL_ID, "Personal", null, null),
  category(GROCERIES_HOUSEHOLD_ID, "Groceries", HOUSEHOLD_ID, "Household"),
  category(GROCERIES_PERSONAL_ID, "Groceries", PERSONAL_ID, "Personal"),
  category(DINING_ID, "Dining", HOUSEHOLD_ID, "Household"),
];

function planItem(
  id: number,
  categoryId: number,
  categoryName: string,
  parentId: number | null,
) {
  return {
    id,
    plan_id: 1,
    category_id: categoryId,
    category_name: categoryName,
    parent_id: parentId,
    type: "expense" as const,
    planned_amount: "100.00",
    source: "manual" as const,
    actual_amount: "0.00",
    variance: "-100.00",
  };
}

function forecastPlan(items: ReturnType<typeof planItem>[]) {
  return {
    id: 1,
    billing_period_id: 1,
    period_start: "2026-05-01",
    period_end: null,
    status: "active" as const,
    total_planned_income: "0.00",
    total_planned_expense: "100.00",
    total_actual_income: "0.00",
    total_actual_expense: "0.00",
    items,
  };
}

const ROLLUP = {
  period_start: "2026-05-01",
  period_end: "2026-05-31",
  executed_expense: "0.00",
  categories: [],
};

function makeHandler(opts: {
  categories?: ReturnType<typeof category>[];
  plan?: ReturnType<typeof forecastPlan> | null;
}) {
  const { categories = CATEGORIES, plan = null } = opts;
  return async (url: string) => {
    if (url.startsWith("/api/v1/accounts")) return [];
    if (url.startsWith("/api/v1/categories")) return categories;
    if (url.startsWith("/api/v1/budgets")) return [];
    if (url.startsWith("/api/v1/settings/billing-periods")) return [PERIOD];
    if (url.startsWith("/api/v1/settings/billing-period")) return PERIOD;
    if (url.startsWith("/api/v1/settings/billing-cycle"))
      return { billing_cycle_day: 1 };
    if (url.startsWith("/api/v1/forecast-plans/current")) return plan;
    if (url.startsWith("/api/v1/forecast/account-balances"))
      return { period_start: "2026-05-01", period_end: "2026-05-31", totals: [], accounts: [] };
    if (url.startsWith("/api/v1/forecast/payment-warnings"))
      return { warnings: [] };
    if (url.startsWith("/api/v1/forecast")) return null;
    if (url.startsWith("/api/v1/transactions/spending-by-category"))
      return ROLLUP;
    if (url.startsWith("/api/v1/transactions?status=pending"))
      return { items: [], total: 0 };
    if (url.startsWith("/api/v1/transactions"))
      return { items: [], total: 0 };
    return null;
  };
}

function setAuth(features?: Record<string, boolean>) {
  vi.mocked(useAuth).mockReturnValue({
    user: USER as never,
    loading: false,
    needsSetup: false,
    features,
    login: vi.fn(),
    register: vi.fn(),
    logout: vi.fn(),
    refreshMe: vi.fn(),
  } as never);
}

function FilterProbe({ filterId }: { filterId: number }) {
  const ctx = useDashboard();
  return (
    <div>
      <span data-testid="chart-filter-name">{ctx.chartFilterName ?? ""}</span>
      <span data-testid="forecast-count">{ctx.forecastExpenseItems.length}</span>
      <button
        type="button"
        data-testid="set-forecast-filter"
        onClick={() => ctx.setChartFilter(filterId, "exact")}
      />
    </div>
  );
}

function listUrls(): string[] {
  return vi
    .mocked(apiFetch)
    .mock.calls.map((c) => String(c[0]))
    .filter((u) => u.startsWith("/api/v1/transactions?"));
}

/** The labels the Forecast by Category chart draws, in bar order. */
function barNames(): string[] {
  const names = screen.getByTestId("bar-chart").getAttribute("data-names")!;
  return names.replaceAll("\u00a0", " ").split("|");
}

const EXPECTED_BAR_NAMES = ["Grocer… (Pers…)", "Grocer… (Hous…)", "Dining"];

/** The bar and the badge name the same category, and the query uses its id. */
async function expectPersonalGroceriesFilter() {
  await waitFor(() =>
    expect(
      screen.getByText(/Filtering: Groceries \(Personal\)/),
    ).toBeInTheDocument(),
  );
  await waitFor(() =>
    expect(
      listUrls().some(
        (u) =>
          u.includes(`category_id=${GROCERIES_PERSONAL_ID}`) &&
          u.includes("category_match=exact"),
      ),
    ).toBe(true),
  );
}

// ── CustomDashboard shell (DashboardDataProvider) ────────────────────────────

describe("TBD-326 — CustomDashboard", () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
    window.localStorage.clear();
    setAuth();
  });

  function mount(filterId: number) {
    return renderWithSWR(
      <DashboardDataProvider>
        <SpendingDonutWidget />
        <FilterProbe filterId={filterId} />
      </DashboardDataProvider>,
    );
  }

  it("shared name: the badge shows 'Name (Master)' for the selected namesake, and the filter still uses its id", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        plan: forecastPlan([
          planItem(1, GROCERIES_HOUSEHOLD_ID, "Groceries", HOUSEHOLD_ID),
          planItem(2, GROCERIES_PERSONAL_ID, "Groceries", PERSONAL_ID),
        ]),
      }) as never,
    );

    // The SECOND namesake: Household's Groceries comes first in CATEGORIES,
    // so resolving by name (or taking sameName[0]) would show "Household".
    mount(GROCERIES_PERSONAL_ID);

    await waitFor(() =>
      expect(screen.getByTestId("forecast-count").textContent).toBe("2"),
    );

    act(() => {
      screen.getByTestId("set-forecast-filter").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("chart-filter-name").textContent).toBe(
        "Groceries (Personal)",
      ),
    );
    expect(
      screen.getByText(/Filtering: Groceries \(Personal\)/),
    ).toBeInTheDocument();

    // The filter is still an id: the drilldown query carries it, exact match.
    await waitFor(() =>
      expect(
        listUrls().some(
          (u) =>
            u.includes(`category_id=${GROCERIES_PERSONAL_ID}`) &&
            u.includes("category_match=exact"),
        ),
      ).toBe(true),
    );
  });

  it("shared name in the org data: still qualified even when only one of the two is in the forecast plan", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        plan: forecastPlan([
          planItem(1, GROCERIES_PERSONAL_ID, "Groceries", PERSONAL_ID),
        ]),
      }) as never,
    );

    mount(GROCERIES_PERSONAL_ID);

    await waitFor(() =>
      expect(screen.getByTestId("forecast-count").textContent).toBe("1"),
    );
    act(() => {
      screen.getByTestId("set-forecast-filter").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("chart-filter-name").textContent).toBe(
        "Groceries (Personal)",
      ),
    );
  });

  it("unique name: the badge stays unqualified", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        plan: forecastPlan([planItem(1, DINING_ID, "Dining", HOUSEHOLD_ID)]),
      }) as never,
    );

    mount(DINING_ID);

    await waitFor(() =>
      expect(screen.getByTestId("forecast-count").textContent).toBe("1"),
    );
    act(() => {
      screen.getByTestId("set-forecast-filter").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("chart-filter-name").textContent).toBe("Dining"),
    );
    expect(screen.getByText(/Filtering: Dining/)).toBeInTheDocument();
    expect(screen.queryByText(/Dining \(Household\)/)).toBeNull();
  });

  it("forecast bars: two namesakes get two labels, a unique name stays bare, and a click still filters by id", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        plan: forecastPlan([
          planItem(1, GROCERIES_PERSONAL_ID, "Groceries", PERSONAL_ID),
          planItem(2, GROCERIES_HOUSEHOLD_ID, "Groceries", HOUSEHOLD_ID),
          planItem(3, DINING_ID, "Dining", HOUSEHOLD_ID),
        ]),
      }) as never,
    );

    renderWithSWR(
      <DashboardDataProvider>
        <SpendingDonutWidget />
        <ForecastBarsWidget />
      </DashboardDataProvider>,
    );

    await waitFor(() => expect(barNames()).toEqual(EXPECTED_BAR_NAMES));
    act(() => {
      screen.getByTestId("bar-planned").click();
    });
    await expectPersonalGroceriesFilter();
  });
});

// ── LegacyDashboard shell (app/dashboard/page.tsx) ───────────────────────────

describe("TBD-326 — LegacyDashboard", () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
    window.localStorage.clear();
    window.history.pushState({}, "", "/dashboard");
    setAuth();
  });

  async function clickFirstForecastBar() {
    render(<DashboardPage />);
    const bar = await screen.findByTestId("bar-planned");
    await waitFor(() =>
      expect(screen.getByText("Forecast by Category")).toBeInTheDocument(),
    );
    act(() => {
      bar.click();
    });
  }

  it("shared name: the badge shows 'Name (Master)' for the selected namesake, and the filter still uses its id", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        // The stub clicks bar index 0, so the Personal namesake goes first;
        // Household's Groceries is first in CATEGORIES, so resolving by name
        // (or taking sameName[0]) would show "Household".
        plan: forecastPlan([
          planItem(1, GROCERIES_PERSONAL_ID, "Groceries", PERSONAL_ID),
          planItem(2, GROCERIES_HOUSEHOLD_ID, "Groceries", HOUSEHOLD_ID),
        ]),
      }) as never,
    );

    await clickFirstForecastBar();

    await waitFor(() =>
      expect(
        screen.getByText(/Filtering: Groceries \(Personal\)/),
      ).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(
        listUrls().some(
          (u) =>
            u.includes(`category_id=${GROCERIES_PERSONAL_ID}`) &&
            u.includes("category_match=exact"),
        ),
      ).toBe(true),
    );
  });

  it("unique name: the badge stays unqualified", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        plan: forecastPlan([planItem(1, DINING_ID, "Dining", HOUSEHOLD_ID)]),
      }) as never,
    );

    await clickFirstForecastBar();

    await waitFor(() =>
      expect(screen.getByText(/Filtering: Dining/)).toBeInTheDocument(),
    );
    expect(screen.queryByText(/Dining \(Household\)/)).toBeNull();
  });

  it("forecast bars: two namesakes get two labels, a unique name stays bare, and a click still filters by id", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeHandler({
        plan: forecastPlan([
          planItem(1, GROCERIES_PERSONAL_ID, "Groceries", PERSONAL_ID),
          planItem(2, GROCERIES_HOUSEHOLD_ID, "Groceries", HOUSEHOLD_ID),
          planItem(3, DINING_ID, "Dining", HOUSEHOLD_ID),
        ]),
      }) as never,
    );

    render(<DashboardPage />);

    await waitFor(() => expect(barNames()).toEqual(EXPECTED_BAR_NAMES));
    act(() => {
      screen.getByTestId("bar-planned").click();
    });
    await expectPersonalGroceriesFilter();
  });
});
