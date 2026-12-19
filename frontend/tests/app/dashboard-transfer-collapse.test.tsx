/**
 * TBD-268 fences F8 / F9 — both dashboard surfaces.
 *
 * Both the legacy dashboard page and the canvas RecentTransactionsWidget
 * carried the same client-side "hide the higher-id leg" rule that TBD-268 is
 * about. With the collapse moved server-side, that rule must be GONE from both
 * or a full page of `PAGE_SIZE` rows renders short again.
 *
 * Row counting uses the per-row `dash-settled-{id}` test id, which exists on
 * both surfaces. The bulk of the dashboard also renders account/category
 * strips, so text-based counting would over-match.
 */
import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

// Recharts' ResponsiveContainer measures its parent, and jsdom reports 0x0 —
// so every chart in the page renders NOTHING and no bar can be clicked. F8d
// needs a real click on the Budget Progress bar (the only production path that
// sets a chart filter naming a category with no matching transaction), so give
// the container a fixed size (400 x 300). Measured: without this stub the page
// renders 0 `.recharts-bar-rectangle` elements; with it, 2.
vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});

import DashboardPage from "@/app/dashboard/page";
import { apiFetch } from "@/lib/api";
import { useAuth } from "@/components/auth/AuthProvider";
import { barPathWidth, renderChartsWithReducedMotion } from "@/tests/utils/recharts";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<typeof import("@/components/auth/AuthProvider")>(
    "@/components/auth/AuthProvider",
  );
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

const USER = {
  id: 1, username: "u", email: "u@x.io",
  first_name: null, last_name: null, phone: null, avatar_url: null,
  email_verified: true, role: "owner", org_id: 1, org_name: "Acme",
  billing_cycle_day: 1, is_superadmin: false, is_active: true,
  mfa_enabled: false, subscription_status: null, subscription_plan: null,
  trial_end: null,
};

function tx(over: Record<string, unknown> = {}) {
  return {
    id: 1, account_id: 10, amount: "12.00", type: "expense", status: "settled",
    date: "2026-05-10", description: "Row", category_id: 1,
    category_name: "Groceries", account_name: "Checking", currency: "EUR",
    linked_transaction_id: null, linked_account_name: null,
    is_imported: false, is_manual_adjustment: false, settled_date: "2026-05-11",
    tags: [],
    ...over,
  };
}

// The legacy dashboard's PAGE_SIZE is 10. A collapsed page therefore holds 10
// rows, two of which are transfers whose partner is NOT in the page — exactly
// the shape a leftover client hide would shrink to 8.
function collapsedPage() {
  const rows = [];
  for (let i = 1; i <= 8; i++) {
    rows.push(tx({ id: i, description: `Row ${i}` }));
  }
  // Both survivors hold a HIGHER id than their partner, so the old
  // `id > linked_transaction_id` rule removes both.
  rows.push(tx({
    id: 101, description: "Transfer A", type: "income",
    account_name: "Savings", linked_transaction_id: 100,
    linked_account_name: "Checking",
  }));
  rows.push(tx({
    id: 103, description: "Transfer B", type: "income",
    account_name: "Savings", linked_transaction_id: 102,
    linked_account_name: "Checking",
  }));
  return rows;
}

// TBD-339 fixture: Home is a master with 90.00 of DIRECT spend and Utilities
// its subcategory with 160.00. Both halves are needed: without either, the
// subtree and exact drilldowns return the same rows and nothing is pinned.
const HOME_ID = 10;
const HOME_ROLLUP = [
  { category_id: HOME_ID, category_name: "Home", parent_id: null, parent_name: null, executed: "90.00" },
  { category_id: 11, category_name: "Utilities", parent_id: HOME_ID, parent_name: "Home", executed: "160.00" },
];
const HOME_DIRECT_ROW = tx({ id: 201, amount: "90.00", category_id: HOME_ID, category_name: "Home", description: "Home direct" });
const UTILITIES_ROW = tx({ id: 202, amount: "160.00", category_id: 11, category_name: "Utilities", description: "Utilities sub" });
const HOME_BUDGET = {
  id: 1, category_id: HOME_ID, category_name: "Home",
  amount: "300.00", spent: "250.00", percent_used: 83,
  period_start: "2026-05-01", period_end: null,
};
// Forecast items are per OWN category: the Home item is the 90.00 direct spend.
const HOME_PLAN = {
  id: 1, billing_period_id: 1, period_start: "2026-05-01", period_end: null,
  status: "active", total_planned_income: "0", total_planned_expense: "100.00",
  total_actual_income: "0", total_actual_expense: "90.00",
  items: [{
    id: 1, plan_id: 1, category_id: HOME_ID, category_name: "Home", parent_id: null,
    type: "expense", planned_amount: "100.00", source: "manual",
    actual_amount: "90.00", variance: "10.00",
  }],
};

let listUrls: string[] = [];
let projectionCategories: Record<string, unknown>[] = [];

function mockDashboard(
  rows: ReturnType<typeof tx>[],
  budgets: Record<string, unknown>[] = [],
  categories: Record<string, unknown>[] = [],
  forecastPlan: Record<string, unknown> | null = null,
) {
  listUrls = [];
  projectionCategories = categories;
  vi.mocked(apiFetch).mockImplementation(((url: string) => {
    if (url === "/api/v1/accounts") return Promise.resolve([]);
    if (url === "/api/v1/categories") return Promise.resolve([]);
    if (url === "/api/v1/budgets" || url.startsWith("/api/v1/budgets?")) return Promise.resolve(budgets);
    if (url === "/api/v1/settings/billing-cycle") return Promise.resolve({ billing_cycle_day: 1 });
    if (url === "/api/v1/settings/billing-period")
      return Promise.resolve({ id: 1, start_date: "2026-05-01", end_date: null });
    if (url === "/api/v1/settings/billing-periods")
      return Promise.resolve([{ id: 1, start_date: "2026-05-01", end_date: null }]);
    if (url.startsWith("/api/v1/forecast-plans/current")) return Promise.resolve(forecastPlan);
    // TBD-221: the Spending donut and the chart-filter drilldown both read the
    // UNGATED spending-by-category rollup (and its window), so it can no
    // longer be null.
    //
    // ⚠ This branch MUST precede the generic /api/v1/transactions branch below
    // — the rollup lives on the transactions router and shares its prefix. It
    // must also stay OUT of `listUrls`, which exists to fence the shape of the
    // LIST queries; a rollup URL in there would make F8b's assertions read
    // against a URL that is not a list query at all.
    if (url.startsWith("/api/v1/transactions/spending-by-category"))
      return Promise.resolve({
        period_start: "2026-05-01",
        period_end: "2026-05-31",
        executed_expense: "0",
        categories: projectionCategories,
      });
    // Record EVERY transactions-list URL, the all-time pending fetch included.
    // The push used to sit AFTER the status=pending early return, which made
    // F8b's "the pending fetch must not opt in" assertion true by mock routing
    // rather than by the code under test — it stayed green with the flag added
    // to fetchAll. Recording first is what gives that assertion teeth.
    if (url.startsWith("/api/v1/transactions")) {
      listUrls.push(url);
      if (url.startsWith("/api/v1/transactions?status=pending"))
        return Promise.resolve({ items: [], total: 0, limit: 200, offset: 0 });
      // TBD-339: Home's drilldown answers per mode, as the real endpoint does.
      if (url.includes(`category_id=${HOME_ID}&`)) {
        const items = url.includes("category_match=exact")
          ? [HOME_DIRECT_ROW]
          : [HOME_DIRECT_ROW, UTILITIES_ROW];
        return Promise.resolve({ items, total: items.length, limit: 10, offset: 0 });
      }
      // A drilldown into a category with no settled spend this period.
      if (url.includes("category_id="))
        return Promise.resolve({ items: [], total: 0, limit: 10, offset: 0 });
      return Promise.resolve({ items: rows, total: rows.length, limit: 200, offset: 0 });
    }
    return Promise.resolve({});
  }) as never);
}

function rowCount(): number {
  return screen.getAllByTestId(/^dash-settled-\d+$/).length;
}

describe("Dashboard — transfer collapse (TBD-268 F8)", () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
    window.history.pushState({}, "", "/dashboard");
    window.localStorage.clear();
    vi.mocked(useAuth).mockReturnValue({
      user: USER as never,
      loading: false,
      needsSetup: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      refreshMe: vi.fn(),
    } as never);
  });

  it("F8: a collapsed page of 10 renders 10 rows, transfers included", async () => {
    mockDashboard(collapsedPage());
    render(<DashboardPage />);

    await screen.findByTestId("dash-settled-1");
    await waitFor(() => expect(rowCount()).toBe(10));

    // Kills the legacy hide surviving: it would drop ids 101 and 103.
    const ids = screen
      .getAllByTestId(/^dash-settled-\d+$/)
      .map((el) => Number(el.getAttribute("data-testid")!.replace("dash-settled-", "")));
    expect(ids).toContain(101);
    expect(ids).toContain(103);
  });

  it("F8b: the unfiltered page fetch opts in; the deleted snapshot is not issued at all", async () => {
    mockDashboard(collapsedPage());
    render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    // ⚠ INVERTED by TBD-221. This fence used to require the `limit=200`
    // snapshot to carry collapse_transfers=true, on the grounds that under a
    // chart filter the snapshot BECAME the rendered source. That coupling is
    // exactly what this ticket removed: the filtered list is a server query
    // now, so the snapshot has no consumer and is gone. The unfiltered page
    // still collapses.
    await waitFor(() => {
      expect(listUrls.some((u) => u.includes("limit=10") && u.includes("collapse_transfers=true"))).toBe(true);
    });
    expect(listUrls.filter((u) => u.startsWith("/api/v1/transactions?limit=200"))).toEqual([]);
    // ...but the all-time pending fetch must NOT: each leg of a transfer sits
    // on a different account, so collapsing it would zero an account's pending.
    // Asserted as "the pending URLs that WERE issued carry no flag", with an
    // explicit non-vacuity guard that at least one was issued — the previous
    // shape ("no pending URL was recorded at all") was satisfied by the mock's
    // own routing and could never fail.
    const pending = listUrls.filter((u) => u.includes("status=pending"));
    expect(pending.length).toBeGreaterThan(0);
    pending.forEach((u) => expect(u).not.toContain("collapse_transfers"));
  });

  it("F8c: the transfer subline reads source -> destination on a surviving income leg", async () => {
    mockDashboard(collapsedPage());
    render(<DashboardPage />);
    await screen.findByTestId("dash-settled-101");

    await waitFor(() => {
      expect(screen.getAllByText(/Checking\s*→\s*Savings/).length).toBeGreaterThan(0);
    });
    expect(screen.queryByText(/Savings\s*→\s*Checking/)).toBeNull();
  });

  it("F8d: a Budget bar drilldown re-queries the server and renders ITS answer, empty state included", async () => {
    // ⚠ REWRITTEN by TBD-221. The original property — "the rendered list can
    // be empty while the raw page array is full, so key the empty state off
    // the RENDERED list" — is unreachable now: `sortedVisibleTxs` IS the page
    // the server returned, so the two arrays cannot disagree. What replaced
    // it is the reason they cannot: clicking a chart bar changes the QUERY.
    //
    // Same production path as before — a budget on a category nothing was
    // spent on this period. The server answers that drilldown with zero rows
    // while the unfiltered page still holds four.
    const rows = [];
    for (let i = 1; i <= 4; i++) rows.push(tx({ id: i, description: `Row ${i}` }));
    mockDashboard(rows, [
      {
        id: 1, category_id: 9, category_name: "Rent",
        amount: "500.00", spent: "300.00", percent_used: 60,
        period_start: "2026-05-01", period_end: null,
      },
    ]);
    const { container } = render(<DashboardPage />);

    // Pre-state: rows render and there is NO empty state.
    await screen.findByTestId("dash-settled-1");
    await waitFor(() => expect(rowCount()).toBe(4));
    // The tile's empty state renders one of two strings depending on `canAdd`;
    // this fence is about the BLOCK being present, not which copy it shows.
    const EMPTY = /No transactions this period|Create accounts and categories first/;
    expect(screen.queryByText(EMPTY)).toBeNull();

    const bars = container.querySelectorAll(".recharts-bar-rectangle");
    expect(bars.length).toBeGreaterThan(0);
    fireEvent.click(bars[0]);

    // The badge label is looked up from data already in memory — here the
    // budgets list, since Rent has no rollup row this period.
    await waitFor(() => {
      expect(screen.getByText(/Filtering: Rent/)).toBeInTheDocument();
    });
    // The drilldown carries the budget's grouping and the rollup's window.
    // TBD-339: a budget rolls its master up with the subcategories -> subtree.
    await waitFor(() => {
      const drill = listUrls.find((u) => u.includes("category_id=9"));
      expect(drill).toBeTruthy();
      expect(drill).toContain("category_match=subtree");
      expect(drill).toContain("reportable=true");
      expect(drill).not.toContain("collapse_transfers");
    });
    // …and the server's answer for that slice is what renders.
    await waitFor(() =>
      expect(screen.queryAllByTestId(/^dash-settled-\d+$/)).toHaveLength(0),
    );
    expect(screen.getByText(EMPTY)).toBeInTheDocument();
  });

  it("TBD-339: the Home budget bar opens the 250.00 subtree it reports, not the 90.00 direct rows", async () => {
    // The live bug: Budget Progress rolls Home up to 250.00 (90 direct + 160
    // Utilities) while the drilldown always sent `exact`, opening 90.00.
    mockDashboard([tx()], [HOME_BUDGET], HOME_ROLLUP);
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    const bars = container.querySelectorAll(".recharts-bar-rectangle");
    expect(bars.length).toBeGreaterThan(0);
    fireEvent.click(bars[0]);

    await waitFor(() => {
      const drill = listUrls.find((u) => u.includes(`category_id=${HOME_ID}&`));
      expect(drill).toBeTruthy();
      expect(drill).toContain("category_match=subtree");
    });
    await screen.findByTestId("dash-settled-202");
    expect(screen.getByTestId("dash-settled-201")).toBeInTheDocument();
    expect(rowCount()).toBe(2);
  });

  it("TBD-339: a Forecast bar still drills down with category_match=exact", async () => {
    // Forecast items are grouped by OWN category, so the Home item is the
    // 90.00 of direct spend and its drilldown must not pull Utilities in.
    mockDashboard([tx()], [], HOME_ROLLUP, HOME_PLAN);
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    // No budgets, so the only bar chart is Forecast by Category; its first
    // <Bar> is `planned`, the clickable one.
    const planned = await waitFor(() => {
      const rect = container.querySelector(".recharts-bar .recharts-bar-rectangle");
      expect(rect).toBeTruthy();
      return rect!;
    });
    fireEvent.click(planned);

    await waitFor(() => {
      const drill = listUrls.find((u) => u.includes(`category_id=${HOME_ID}&`));
      expect(drill).toBeTruthy();
      expect(drill).toContain("category_match=exact");
    });
    await screen.findByTestId("dash-settled-201");
    expect(screen.queryByTestId("dash-settled-202")).toBeNull();
  });

  // ── Selection is id AND mode (PR 1129 review) ─────────────────────────────
  // The exact Home filter (forecast, 90.00) and the subtree Home filter
  // (donut / budget, 250.00) share an id. A tile that compared only the id
  // highlighted its 250.00 slice over a 90.00 list, and a click on it CLEARED
  // the filter instead of switching to the subtree.

  const homeDrills = () => listUrls.filter((u) => u.includes(`category_id=${HOME_ID}&`));
  const homeLegendRow = () =>
    within(screen.getByTestId("spending-donut")).getByText("Home").closest("button")!;
  // Budget Progress renders before Forecast by Category; each chart's first
  // <Bar> is the clickable one (spent / planned).
  const barChart = (container: HTMLElement, i: number) =>
    Array.from(container.querySelectorAll(".recharts-wrapper"))
      .filter((w) => w.querySelector(".recharts-bar"))[i]
      ?.querySelector(".recharts-bar-rectangle") ?? null;

  it("TBD-339: forecast bar then donut slice switches exact -> subtree, highlighting only the subtree", async () => {
    mockDashboard([tx()], [], HOME_ROLLUP, HOME_PLAN);
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    const planned = await waitFor(() => {
      const rect = barChart(container, 0);
      expect(rect).toBeTruthy();
      return rect!;
    });
    fireEvent.click(planned);
    await waitFor(() => expect(homeDrills().at(-1)).toContain("category_match=exact"));
    await screen.findByTestId("dash-settled-201");
    // The donut's 250.00 Home slice is NOT the 90.00 selection.
    expect(homeLegendRow().className).not.toContain("bg-surface-overlay");

    const before = homeDrills().length;
    fireEvent.click(homeLegendRow());
    await waitFor(() => expect(homeDrills().length).toBeGreaterThan(before));
    expect(homeDrills().at(-1)).toContain("category_match=subtree");
    await screen.findByTestId("dash-settled-202");
    expect(homeLegendRow().className).toContain("bg-surface-overlay");
    expect(screen.getByText(/Filtering: Home/)).toBeInTheDocument();
  });

  it("TBD-339: budget bar then forecast bar switches subtree -> exact instead of clearing", async () => {
    mockDashboard([tx()], [HOME_BUDGET], HOME_ROLLUP, HOME_PLAN);
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    const spent = await waitFor(() => {
      const rect = barChart(container, 0);
      expect(rect).toBeTruthy();
      return rect!;
    });
    fireEvent.click(spent);
    await waitFor(() => expect(homeDrills().at(-1)).toContain("category_match=subtree"));
    await screen.findByTestId("dash-settled-202");
    expect(homeLegendRow().className).toContain("bg-surface-overlay");

    const before = homeDrills().length;
    const planned = await waitFor(() => {
      const rect = barChart(container, 1);
      expect(rect).toBeTruthy();
      return rect!;
    });
    fireEvent.click(planned);
    await waitFor(() => expect(homeDrills().length).toBeGreaterThan(before));
    expect(homeDrills().at(-1)).toContain("category_match=exact");
    await waitFor(() => expect(screen.queryByTestId("dash-settled-202")).toBeNull());
    expect(screen.getByTestId("dash-settled-201")).toBeInTheDocument();
    expect(screen.getByText(/Filtering: Home/)).toBeInTheDocument();
    // The donut no longer claims the selection.
    expect(homeLegendRow().className).not.toContain("bg-surface-overlay");
  });

  it("TBD-339: forecast bar then budget bar switches exact -> subtree instead of clearing", async () => {
    mockDashboard([tx()], [HOME_BUDGET], HOME_ROLLUP, HOME_PLAN);
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    const planned = await waitFor(() => {
      const rect = barChart(container, 1);
      expect(rect).toBeTruthy();
      return rect!;
    });
    fireEvent.click(planned);
    await waitFor(() => expect(homeDrills().at(-1)).toContain("category_match=exact"));
    await screen.findByTestId("dash-settled-201");
    expect(screen.queryByTestId("dash-settled-202")).toBeNull();

    const before = homeDrills().length;
    const spent = await waitFor(() => {
      const rect = barChart(container, 0);
      expect(rect).toBeTruthy();
      return rect!;
    });
    fireEvent.click(spent);
    await waitFor(() => expect(homeDrills().length).toBeGreaterThan(before));
    expect(homeDrills().at(-1)).toContain("category_match=subtree");
    await screen.findByTestId("dash-settled-202");
    expect(screen.getByText(/Filtering: Home/)).toBeInTheDocument();
  });

  it("TBD-505: the Budget Progress spent bars draw with real width", async () => {
    // The page's own copy of the BudgetSpentBarShape chart (the widget and
    // /budgets copies are fenced in tests/components/charts/budget-bar-geometry).
    // Reduced motion so recharts paints the final geometry on first paint.
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query.includes("prefers-reduced-motion"),
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));
    try {
      mockDashboard([tx()], [
        { id: 1, category_id: 9, category_name: "Rent", amount: "500.00", spent: "300.00",
          percent_used: 60, period_start: "2026-05-01", period_end: null },
        { id: 2, category_id: 8, category_name: "Food", amount: "100.00", spent: "100.00",
          percent_used: 100, period_start: "2026-05-01", period_end: null },
      ]);
      const { container } = render(<DashboardPage />);
      await screen.findByTestId("dash-settled-1");
      // The spent series is the first <Bar> in the Budget Progress chart.
      const spent = await waitFor(() => {
        const layer = Array.from(container.querySelectorAll(".recharts-bar")).find((l) =>
          l.closest(".recharts-wrapper")?.textContent?.includes("Rent"),
        );
        const widths = Array.from(layer?.querySelectorAll(".recharts-bar-rectangle path") ?? []).map(barPathWidth);
        expect(widths).toHaveLength(2);
        return widths;
      });
      for (const w of spent) expect(w).toBeGreaterThan(0);
      expect(spent[0]).toBeGreaterThan(spent[1]); // 300 spent draws wider than 100
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

// ── TBD-446: the page's own donut Pie and forecast `planned` Bar ─────────────
// The widget copies of these handlers are fenced in
// tests/components/dashboard/spending-donut-output.test.tsx and
// chart-widgets.test.tsx; this page carries a verbatim second copy of each
// `onClick` that nothing clicked a rendered shape of. Real recharts, real
// click on the drawn shape, assertion on the drilldown the server is asked for.
describe("Dashboard — chart shapes render and take real clicks (TBD-446)", () => {
  // Reduced motion: a recharts 3 <Pie> draws no path while animating.
  renderChartsWithReducedMotion();

  // Home is a master with a subcategory (rolled into ONE 250.00 slice), plus a
  // second master so the click has to pick the right slice by index.
  const FOOD_ID = 20;
  const ROLLUP = [
    ...HOME_ROLLUP,
    { category_id: FOOD_ID, category_name: "Food", parent_id: null, parent_name: null, executed: "100.00" },
  ];
  const FOOD_ROW = tx({ id: 301, amount: "100.00", category_id: FOOD_ID, category_name: "Food", description: "Food direct" });
  const PLAN = {
    ...HOME_PLAN,
    items: [
      ...HOME_PLAN.items,
      {
        id: 2, plan_id: 1, category_id: FOOD_ID, category_name: "Food", parent_id: null,
        type: "expense", planned_amount: "120.00", source: "manual",
        actual_amount: "100.00", variance: "20.00",
      },
    ],
  };

  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
    window.history.pushState({}, "", "/dashboard");
    window.localStorage.clear();
    vi.mocked(useAuth).mockReturnValue({
      user: USER as never, loading: false, needsSetup: false,
      login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshMe: vi.fn(),
    } as never);
  });

  const slices = (container: HTMLElement) =>
    Array.from(container.querySelectorAll(".recharts-pie-sector"));
  const drillsFor = (id: number) => listUrls.filter((u) => u.includes(`category_id=${id}&`));

  function withFood() {
    mockDashboard([tx()], [], ROLLUP, PLAN);
    const inner = vi.mocked(apiFetch).getMockImplementation()!;
    vi.mocked(apiFetch).mockImplementation(((url: string) => {
      if (url.includes(`category_id=${FOOD_ID}&`)) {
        listUrls.push(url);
        return Promise.resolve({ items: [FOOD_ROW], total: 1, limit: 10, offset: 0 });
      }
      return inner(url);
    }) as never);
  }

  it("the donut draws one sector per main category, and a click on one drills into THAT category as a subtree", async () => {
    withFood();
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    // Home + Utilities fold into one slice, so two sectors, not three.
    await waitFor(() => expect(slices(container)).toHaveLength(2));
    // Painted, not empty: a donut sector is an annular arc.
    for (const s of slices(container)) {
      expect(s.querySelector("path")?.getAttribute("d")).toMatch(/A/);
    }

    // Slices run in amount-desc order: Home (250.00), then Food (100.00).
    fireEvent.click(slices(container)[1]);

    await waitFor(() => expect(drillsFor(FOOD_ID).length).toBeGreaterThan(0));
    expect(drillsFor(FOOD_ID).at(-1)).toContain("category_match=subtree");
    expect(drillsFor(HOME_ID)).toEqual([]);
    await screen.findByTestId("dash-settled-301");
    expect(screen.getByText(/Filtering: Food/)).toBeInTheDocument();
  });

  it("clicking the selected donut sector again clears the filter", async () => {
    withFood();
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");
    await waitFor(() => expect(slices(container)).toHaveLength(2));

    fireEvent.click(slices(container)[0]);
    await screen.findByText(/Filtering: Home/);
    await screen.findByTestId("dash-settled-202");

    fireEvent.click(slices(container)[0]);
    await waitFor(() => expect(screen.queryByText(/Filtering:/)).toBeNull());
    await screen.findByTestId("dash-settled-1");
  });

  it("the forecast planned bars draw per category, and the SECOND one drills into its own category as exact", async () => {
    withFood();
    const { container } = render(<DashboardPage />);
    await screen.findByTestId("dash-settled-1");

    // No budgets, so the forecast chart is the only bar chart; its first <Bar>
    // (`planned`) is the clickable one and draws one rectangle per item.
    const planned = await waitFor(() => {
      const layer = container.querySelector(".recharts-bar");
      const rects = Array.from(layer?.querySelectorAll(".recharts-bar-rectangle") ?? []);
      expect(rects).toHaveLength(2);
      return rects;
    });
    // Rows keep plan order (Home, Food). Clicking index 1 must open Food, not
    // Home: it fails a handler that ignores `idx`.
    fireEvent.click(planned[1]);

    await waitFor(() => expect(drillsFor(FOOD_ID).length).toBeGreaterThan(0));
    expect(drillsFor(FOOD_ID).at(-1)).toContain("category_match=exact");
    expect(drillsFor(HOME_ID)).toEqual([]);
    await screen.findByTestId("dash-settled-301");
  });
});
