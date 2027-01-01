/**
 * Tests for DashboardDataProvider + useDashboard().
 *
 * Mock strategy: vi.mock("@/lib/api") intercepts apiFetch at the module
 * boundary (same pattern as dashboard-refresh-error-banner.test.tsx and
 * dashboard-projection-race.test.tsx).
 * Mock strategy for fetchAll: vi.mock("@/lib/pagination") — fetchAll calls
 * apiFetch internally, but since pagination.ts imports apiFetch at module
 * level we mock the whole module so fetchAll returns a controllable value.
 * Mock strategy for usePersistedSort: vi.mock("@/lib/hooks/use-persisted-sort")
 * — mocked to avoid localStorage side-effects and to allow sort-toggle
 * assertions without full hook wiring.
 *
 * SWR Phase 2: accounts + billing periods flow through the shared SWR hooks,
 * so every mount goes through renderWithSWR for a per-test cache — the
 * module-scoped default cache would leak one test's refs into the next
 * (warm-cache trap).
 */
import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";

import { renderWithSWR } from "@/tests/utils/render-with-swr";
import { DashboardDataProvider, useDashboard } from "@/components/dashboard/DashboardDataProvider";
import { useAuth } from "@/components/auth/AuthProvider";
import { apiFetch } from "@/lib/api";
import { formatLocalDate, todayISO } from "@/lib/format";
import * as pagination from "@/lib/pagination";
import * as usePersistedSortModule from "@/lib/hooks/use-persisted-sort";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/lib/pagination", async () => {
  const actual = await vi.importActual<typeof import("@/lib/pagination")>("@/lib/pagination");
  return { ...actual, fetchAll: vi.fn() };
});

// FIX 5: DashboardDataProvider now calls useAuth() to seed billingCycleDay.
vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/auth/AuthProvider")
  >("@/components/auth/AuthProvider");
  return {
    ...actual,
    useAuth: vi.fn(() => ({ user: { billing_cycle_day: 1 }, loading: false })),
  };
});

// Mock usePersistedSort to avoid localStorage side-effects. Returns a
// controllable state object; tests that need to verify sort toggling
// inspect the mock call count / args.
vi.mock("@/lib/hooks/use-persisted-sort", async () => {
  const actual = await vi.importActual<
    typeof import("@/lib/hooks/use-persisted-sort")
  >("@/lib/hooks/use-persisted-sort");
  return {
    ...actual,
    usePersistedSort: vi.fn(() => ({
      field: "amount",
      dir: "desc",
      setSort: vi.fn(),
      reset: vi.fn(),
      isDefault: true,
    })),
  };
});

// ── fixtures ──────────────────────────────────────────────────────────────────

const PAST_PERIOD = { id: 1, start_date: "2026-04-01", end_date: "2026-04-30" };
const CURRENT_PERIOD = { id: 2, start_date: "2026-05-01", end_date: null };
const FUTURE_PERIOD = { id: 3, start_date: "2099-07-01", end_date: "2099-07-31" };

const PERIODS = [CURRENT_PERIOD, PAST_PERIOD];

// Phase 2b fixtures
const TX_EXPENSE = {
  id: 1,
  account_id: 1,
  account_name: "Checking",
  category_id: 10,
  category_name: "Groceries",
  description: "Supermarket",
  amount: 50,
  type: "expense" as const,
  status: "settled" as const,
  linked_transaction_id: null,
  recurring_id: null,
  date: "2026-05-10",
  settled_date: null,
  is_imported: false,
  is_manual_adjustment: false,
  tags: [],
};

const TX_TRANSFER = {
  ...TX_EXPENSE,
  id: 2,
  category_name: "Transfer",
  linked_transaction_id: 1, // transfer half — should be excluded from donut
};

const TX_INCOME = {
  ...TX_EXPENSE,
  id: 3,
  category_name: "Salary",
  type: "income" as const,
};

const BUDGET_1 = {
  id: 1,
  category_id: 10,
  category_name: "Groceries",
  amount: 200,
  spent: 50,
  remaining: 150,
  percent_used: 25,
  period_start: "2026-05-01",
  period_end: "2026-05-31",
};

const FORECAST_PLAN_WITH_ITEMS = {
  id: 1,
  billing_period_id: 2,
  period_start: "2026-05-01",
  period_end: null,
  status: "active" as const,
  total_planned_income: "3000",
  total_planned_expense: "2000",
  total_actual_income: "3000",
  total_actual_expense: "1500",
  items: [
    {
      id: 1,
      plan_id: 1,
      category_id: 10,
      category_name: "Groceries",
      parent_id: null,
      type: "expense" as const,
      planned_amount: "200",
      source: "manual" as const,
      actual_amount: "50",
      variance: "150",
    },
    {
      id: 2,
      plan_id: 1,
      category_id: 20,
      category_name: "Salary",
      parent_id: null,
      type: "income" as const,
      planned_amount: "3000",
      source: "manual" as const,
      actual_amount: "3000",
      variance: "0",
    },
  ],
};

// FIX 6: forecast plan with a >12-char category name + decimal-string amounts
// to verify name truncation and numeric coercion in forecastChartRows.
const FORECAST_PLAN_LONG_NAME = {
  id: 2,
  billing_period_id: 2,
  period_start: "2026-05-01",
  period_end: null,
  status: "active" as const,
  total_planned_income: "3000",
  total_planned_expense: "2000",
  total_actual_income: "3000",
  total_actual_expense: "1500",
  items: [
    {
      id: 10,
      plan_id: 2,
      category_id: 30,
      category_name: "Entertainment & Dining",  // 22 chars — must be truncated
      parent_id: null,
      type: "expense" as const,
      planned_amount: "150.75",   // decimal string — must coerce to number
      source: "manual" as const,
      actual_amount: "89.50",     // decimal string — must coerce to number
      variance: "61.25",
    },
  ],
};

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

const INACTIVE_ACCT = { ...ACCT, id: 2, name: "Closed", is_active: false };

const FORECAST_PROJECTION = {
  period_start: "2026-05-01",
  period_end: "2026-05-31",
  executed_income: "0",
  executed_expense: "100",
  executed_net: "-100",
  pending_income: "0",
  pending_expense: "0",
  recurring_income: "0",
  recurring_expense: "0",
  forecast_income: "0",
  forecast_expense: "500",
  forecast_net: "-500",
  // ⚠ TBD-221: the donut does NOT read this. `/api/v1/forecast` is
  // feature-gated (TBD-197) and the donut is a historical-actuals tile, so its
  // source is SPENDING_ROLLUP below. Keeping a rival rollup here is
  // deliberate: it makes any regression that reads the forecast's copy show up
  // as the wrong category ("FromForecast") rather than as an empty tile.
  categories: [
    {
      category_id: 88, category_name: "FromForecast", parent_id: null,
      executed: "777", pending: "0", recurring: "0", forecast: "777",
    },
  ],
};

// `GET /api/v1/transactions/spending-by-category` — the Spending donut's
// source. Matches TX_EXPENSE (Groceries, 50) so the pre-existing donut
// assertions keep asserting the same numbers off their new source.
const SPENDING_ROLLUP = {
  period_start: "2026-05-01",
  period_end: "2026-05-31",
  executed_expense: "50",
  categories: [
    { category_id: 10, category_name: "Groceries", parent_id: null, executed: "50" },
  ],
};

// A rollup carrying no per-category spend at all.
const EMPTY_ROLLUP = { ...SPENDING_ROLLUP, executed_expense: "0", categories: [] };

const ACCOUNT_MONTH_END = {
  period_start: "2026-05-01",
  period_end: "2026-05-31",
  totals: [],
  accounts: [],
};

// ── helpers ───────────────────────────────────────────────────────────────────

function makeApiFetchHandler(overrides: Record<string, unknown> = {}) {
  return async (url: string) => {
    if (url.startsWith("/api/v1/accounts")) return overrides.accounts ?? [ACCT];
    if (url.startsWith("/api/v1/settings/billing-periods"))
      return overrides.periods ?? PERIODS;
    if (url.startsWith("/api/v1/settings/billing-period"))
      return overrides.period ?? CURRENT_PERIOD;
    if (url.startsWith("/api/v1/settings/billing-cycle"))
      return overrides.billingCycle ?? { billing_cycle_day: 1 };
    if (url.startsWith("/api/v1/forecast-plans/current"))
      return overrides.forecastPlan ?? null;
    if (url.startsWith("/api/v1/forecast/account-balances"))
      return overrides.accountMonthEnd ?? ACCOUNT_MONTH_END;
    // ⚠ MUST precede the generic /api/v1/forecast branch (TBD-851).
    if (url.startsWith("/api/v1/forecast/payment-warnings"))
      return overrides.paymentWarnings ?? { warnings: [] };
    if (url.startsWith("/api/v1/forecast"))
      return overrides.projection ?? FORECAST_PROJECTION;
    // ⚠ MUST precede the generic /api/v1/transactions branch: the rollup lives
    // on the transactions router and shares its URL prefix (TBD-221).
    if (url.startsWith("/api/v1/transactions/spending-by-category"))
      return overrides.spendingRollup ?? SPENDING_ROLLUP;
    // Phase 2b: transactions snapshot + budgets
    if (url.startsWith("/api/v1/transactions"))
      return overrides.transactions ?? { items: [], total: 0 };
    if (url.startsWith("/api/v1/budgets"))
      return overrides.budgets ?? [];
    return null;
  };
}

/**
 * A consumer component that renders the useDashboard() context values as
 * data-testid attributes so tests can assert on them without coupling to
 * display copy.
 */
function Consumer() {
  const ctx = useDashboard();
  return (
    <div>
      <span data-testid="accounts-count">{ctx.accounts.length}</span>
      <span data-testid="active-accounts-count">{ctx.activeAccounts.length}</span>
      <span data-testid="loading">{String(ctx.loading)}</span>
      <span data-testid="error">{ctx.error ?? ""}</span>
      <span data-testid="period-idx">{ctx.periodIdx}</span>
      <span data-testid="month-from">{ctx.monthFrom}</span>
      <span data-testid="month-to">{ctx.monthTo}</span>
      <span data-testid="is-current">{String(ctx.isCurrentSelectedPeriod)}</span>
      <span data-testid="is-past">{String(ctx.isPastSelectedPeriod)}</span>
      <span data-testid="is-future">{String(ctx.isFutureSelectedPeriod)}</span>
      <span data-testid="projection-failed">{String(ctx.projectionFailed)}</span>
      <span data-testid="projection-loading">{String(ctx.projectionLoading)}</span>
      <span data-testid="has-projection">{String(ctx.forecastProjection !== null)}</span>
      <span data-testid="projection-expense">{ctx.forecastProjection?.executed_expense ?? ""}</span>
      <span data-testid="forecast-actual-0">{ctx.forecastChartRows[0]?.actual ?? ""}</span>
      <span data-testid="budget-spent-0">{ctx.budgetChartData[0]?.spent ?? ""}</span>
      <span data-testid="has-account-forecast">{String(ctx.accountMonthEndForecast !== null)}</span>
      <span data-testid="account-forecast-error">{String(ctx.accountMonthEndForecastError)}</span>
      <span data-testid="pending-acct-1">{ctx.pendingByAccount[1] ?? 0}</span>
      {/* Phase 2c recent-tx surface */}
      <span data-testid="tx-count">{ctx.transactions.length}</span>
      <span data-testid="tx-total">{ctx.txTotal}</span>
      <span data-testid="page">{ctx.page}</span>
      <span data-testid="sorted-visible-count">{ctx.sortedVisibleTxs.length}</span>
      <span data-testid="can-add">{String(ctx.canAdd)}</span>
      <button data-testid="retry-projection" onClick={ctx.onRetryProjection} />
      <button data-testid="jump-to-current" onClick={ctx.jumpToCurrentPeriod} />
      <button data-testid="refresh" onClick={() => void ctx.refresh()} />
      <button data-testid="set-page-1" onClick={() => ctx.setPage(1)} />
      <button data-testid="set-period-idx-1" onClick={() => ctx.setPeriodIdx(1)} />
      <button data-testid="set-chart-filter" onClick={() => ctx.setChartFilter(10)} />
      <button data-testid="toggle-dash-sort" onClick={() => ctx.toggleDashSort("date")} />
      <button
        data-testid="toggle-status"
        onClick={() => {
          const tx = ctx.sortedVisibleTxs[0];
          if (tx) void ctx.onToggleTransactionStatus(tx);
        }}
      />
    </div>
  );
}

function renderProvider() {
  return renderWithSWR(
    <DashboardDataProvider>
      <Consumer />
    </DashboardDataProvider>,
  );
}

// ── tests ─────────────────────────────────────────────────────────────────────

beforeEach(() => {
  // The recent-tx page size now write-throughs to localStorage; clear it so a
  // size persisted by one test can't leak into the next as a stale default.
  window.localStorage.clear();
  vi.mocked(apiFetch).mockReset();
  vi.mocked(pagination.fetchAll).mockReset();
  // Default: no pending transactions.
  vi.mocked(pagination.fetchAll).mockResolvedValue([]);
  // Normalize useAuth for every test (the auth-gate tests override it).
  vi.mocked(useAuth).mockReturnValue({
    user: { billing_cycle_day: 1 },
    loading: false,
  } as never);
  // Reset the usePersistedSort mock to its default state.
  vi.mocked(usePersistedSortModule.usePersistedSort).mockReturnValue({
    field: "amount",
    dir: "desc",
    setSort: vi.fn(),
    reset: vi.fn(),
    isDefault: true,
  });
});

describe("DashboardDataProvider — initial fetch", () => {
  it("fetches refs, projection, account forecast and budgets on mount", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    await waitFor(() => {
      expect(screen.getByTestId("loading").textContent).toBe("false");
    });

    // De-flake: `loading` flips false right after loadRefs resolves, but the
    // period-scoped fetches (forecast / account-balances / forecast-plan /
    // snapshot / budgets) fire in SEPARATE effects keyed on realPeriodStart,
    // which resolves a render later. Asserting on the call log immediately
    // after loading=false races those effects, so poll for the calls inside
    // waitFor until every expected endpoint has been hit.
    await waitFor(() => {
      const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
      // refs (fire on mount)
      expect(calls.some((u) => u.startsWith("/api/v1/accounts"))).toBe(true);
      expect(calls.some((u) => u.startsWith("/api/v1/settings/billing-periods"))).toBe(true);
      expect(calls.some((u) => u.startsWith("/api/v1/settings/billing-cycle"))).toBe(true);
      // period-scoped (fire once realPeriodStart resolves)
      expect(calls.some((u) => u.startsWith("/api/v1/forecast?period_start="))).toBe(true);
      expect(calls.some((u) => u.startsWith("/api/v1/forecast/account-balances"))).toBe(true);
      expect(calls.some((u) => u.startsWith("/api/v1/forecast-plans/current"))).toBe(true);
      // Phase 2b: budgets. SWR Phase 2: the budgets call fires once periods
      // settle and carries period_start (no bare mount fetch).
      // ⚠ TBD-221 DELETED the `limit=200` period snapshot that used to be
      // asserted here; see the inverted fence in the cold-mount describe.
      expect(calls.some((u) => u.startsWith("/api/v1/budgets"))).toBe(true);
    });
  });

  it("exposes accounts and activeAccounts (filters inactive)", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ accounts: [ACCT, INACTIVE_ACCT] }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    expect(screen.getByTestId("accounts-count").textContent).toBe("2");
    expect(screen.getByTestId("active-accounts-count").textContent).toBe("1");
  });
});

describe("DashboardDataProvider — period derivations", () => {
  it("defaults to the current period (end_date === null)", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    expect(screen.getByTestId("is-current").textContent).toBe("true");
    expect(screen.getByTestId("is-past").textContent).toBe("false");
    expect(screen.getByTestId("is-future").textContent).toBe("false");
    expect(screen.getByTestId("month-from").textContent).toBe("2026-05-01");
  });

  it("isPastSelectedPeriod is true when end_date is before today", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ periods: [PAST_PERIOD], period: PAST_PERIOD }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    expect(screen.getByTestId("is-past").textContent).toBe("true");
    expect(screen.getByTestId("is-current").textContent).toBe("false");
    expect(screen.getByTestId("is-future").textContent).toBe("false");
  });

  it("isFutureSelectedPeriod is true when start_date is after today", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        periods: [FUTURE_PERIOD, CURRENT_PERIOD],
        period: CURRENT_PERIOD,
      }) as never,
    );

    // Use a consumer that also exposes setPeriodIdx so we can navigate to
    // the future period (index 0 in [FUTURE_PERIOD, CURRENT_PERIOD]).
    function ConsumerWithSetIdx() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="loading">{String(ctx.loading)}</span>
          <span data-testid="is-current">{String(ctx.isCurrentSelectedPeriod)}</span>
          <span data-testid="is-future">{String(ctx.isFutureSelectedPeriod)}</span>
          <button data-testid="go-to-0" onClick={() => ctx.setPeriodIdx(0)} />
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <ConsumerWithSetIdx />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // Provider defaults to current period (end_date === null), which is
    // index 1 in [FUTURE_PERIOD, CURRENT_PERIOD].
    expect(screen.getByTestId("is-current").textContent).toBe("true");
    expect(screen.getByTestId("is-future").textContent).toBe("false");

    // Navigate to periodIdx 0 (the future period).
    act(() => {
      screen.getByTestId("go-to-0").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("is-future").textContent).toBe("true"),
    );
    expect(screen.getByTestId("is-current").textContent).toBe("false");
  });

  it("fence: an OPEN row whose start_date is in the future is current, NOT future (TBD-242 D1)", async () => {
    // Kills: reverting `isFutureSelectedPeriod` to a second, raw-clock rule —
    //   const isFutureSelectedPeriod = selectedPeriod.start_date > _today;
    // which is what `main` did. Spec §1 rules `open` and `upcoming` mutually
    // exclusive: `periodStatus`'s `open` branch precedes `upcoming`, so this
    // row is `open` and nothing else. Under the revert it is BOTH, and every
    // consumer of the flag (OnTrackWidget's "Plan ahead" panel,
    // BudgetBarsWidget / ForecastBarsWidget empty states) flips to its
    // future-period variant on the CURRENT period.
    //
    // The test above uses a CLOSED future stub, where both rules agree, so it
    // fences nothing here. The rosters diverge only on an open row whose
    // start is still ahead — which a reader west of Greenwich sees for up to
    // ~12 hours after the server opens the period at ITS UTC date.
    //
    // Anchored to the local clock, not literals
    // (`reference_wall_clock_date_bomb_tests`).
    const today = new Date(`${todayISO()}T00:00:00`);
    today.setDate(today.getDate() + 1);
    const OPEN_FUTURE_START = {
      id: 4,
      start_date: formatLocalDate(today),
      end_date: null,
    };

    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        periods: [OPEN_FUTURE_START, PAST_PERIOD],
        period: OPEN_FUTURE_START,
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // `selectCurrentPeriodIndex` is clock-free, so it seeds onto the open row
    // regardless — which is what makes the flags below meaningful.
    expect(screen.getByTestId("month-from").textContent).toBe(
      OPEN_FUTURE_START.start_date,
    );
    expect(screen.getByTestId("is-future").textContent).toBe("false");
    // Positive half: absent-because-the-rule-worked, not absent because the
    // provider never classified the row at all.
    expect(screen.getByTestId("is-current").textContent).toBe("true");
    expect(screen.getByTestId("is-past").textContent).toBe("false");
  });
});

describe("DashboardDataProvider — pendingByAccount", () => {
  it("computes pendingByAccount from pending transactions", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);
    vi.mocked(pagination.fetchAll).mockResolvedValue([
      {
        id: 10,
        account_id: 1,
        type: "expense",
        amount: "50",
        status: "pending",
      },
      {
        id: 11,
        account_id: 1,
        type: "income",
        amount: "20",
        status: "pending",
      },
    ] as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // expense sign = -1: -50; income sign = +1: +20 → net = -30
    expect(screen.getByTestId("pending-acct-1").textContent).toBe("-30");
  });
});

describe("DashboardDataProvider — projection failure + retry", () => {
  it("sets projectionFailed when projection fetch throws", async () => {
    vi.mocked(apiFetch).mockImplementation(((url: string) => {
      if (url.startsWith("/api/v1/accounts")) return Promise.resolve([ACCT]);
      if (url.startsWith("/api/v1/settings/billing-periods")) return Promise.resolve(PERIODS);
      if (url.startsWith("/api/v1/settings/billing-period")) return Promise.resolve(CURRENT_PERIOD);
      if (url.startsWith("/api/v1/settings/billing-cycle")) return Promise.resolve({ billing_cycle_day: 1 });
      if (url.startsWith("/api/v1/forecast-plans/current")) return Promise.resolve(null);
      if (url.startsWith("/api/v1/forecast/account-balances")) return Promise.resolve(null);
      if (url.startsWith("/api/v1/forecast")) return Promise.reject(new Error("backend 500"));
      return Promise.resolve(null);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("projection-failed").textContent).toBe("true"),
    );
    expect(screen.getByTestId("has-projection").textContent).toBe("false");
  });

  it("onRetryProjection re-fetches the projection", async () => {
    let projectionCalls = 0;
    vi.mocked(apiFetch).mockImplementation(((url: string) => {
      if (url.startsWith("/api/v1/accounts")) return Promise.resolve([ACCT]);
      if (url.startsWith("/api/v1/settings/billing-periods")) return Promise.resolve(PERIODS);
      if (url.startsWith("/api/v1/settings/billing-period")) return Promise.resolve(CURRENT_PERIOD);
      if (url.startsWith("/api/v1/settings/billing-cycle")) return Promise.resolve({ billing_cycle_day: 1 });
      if (url.startsWith("/api/v1/forecast-plans/current")) return Promise.resolve(null);
      if (url.startsWith("/api/v1/forecast/account-balances")) return Promise.resolve(null);
      if (url.startsWith("/api/v1/forecast?")) {
        projectionCalls += 1;
        if (projectionCalls === 1) return Promise.reject(new Error("first attempt fails"));
        return Promise.resolve(FORECAST_PROJECTION);
      }
      return Promise.resolve(null);
    }) as never);

    renderProvider();

    // Wait for initial projection failure.
    await waitFor(() =>
      expect(screen.getByTestId("projection-failed").textContent).toBe("true"),
    );

    // Retry.
    act(() => {
      screen.getByTestId("retry-projection").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("has-projection").textContent).toBe("true"),
    );
    expect(screen.getByTestId("projection-failed").textContent).toBe("false");
    expect(projectionCalls).toBe(2);
  });
});

describe("DashboardDataProvider — jumpToCurrentPeriod", () => {
  it("sets periodIdx to the period with end_date === null", async () => {
    // Periods with past at index 0 and current at index 1.
    const periodsOldestFirst = [PAST_PERIOD, CURRENT_PERIOD];
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ periods: periodsOldestFirst, period: PAST_PERIOD }) as never,
    );

    /**
     * Component that also exposes a button to set periodIdx to 0 (the past
     * period) so we can then jump back to current.
     */
    function ConsumerWithSetIdx() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="period-idx">{ctx.periodIdx}</span>
          <span data-testid="is-current">{String(ctx.isCurrentSelectedPeriod)}</span>
          <button data-testid="go-to-0" onClick={() => ctx.setPeriodIdx(0)} />
          <button data-testid="jump-to-current" onClick={ctx.jumpToCurrentPeriod} />
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <ConsumerWithSetIdx />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      // After loadRefs, provider jumps to current period (index 1).
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );

    // Manually navigate to period 0 (past).
    act(() => {
      screen.getByTestId("go-to-0").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("false"),
    );

    // Jump back to current.
    act(() => {
      screen.getByTestId("jump-to-current").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );
  });
});

describe("DashboardDataProvider — pfv:transaction-added event", () => {
  it("re-fetches data when pfv:transaction-added is dispatched", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    const accountCallsBefore = vi
      .mocked(apiFetch)
      .mock.calls.filter((c) => (c[0] as string).startsWith("/api/v1/accounts")).length;

    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });

    await waitFor(() => {
      const accountCallsAfter = vi
        .mocked(apiFetch)
        .mock.calls.filter((c) => (c[0] as string).startsWith("/api/v1/accounts")).length;
      expect(accountCallsAfter).toBeGreaterThan(accountCallsBefore);
    });
  });
});

describe("useDashboard — throws outside provider", () => {
  it("throws when used outside DashboardDataProvider", () => {
    const err = console.error;
    console.error = () => {};
    expect(() => render(<Consumer />)).toThrow(
      /useDashboard must be used within a DashboardDataProvider/,
    );
    console.error = err;
  });
});

// ── Phase 2b: chart data tests ────────────────────────────────────────────────

/**
 * Extended consumer that exposes Phase 2b context values as data-testid spans.
 */
function ConsumerChart() {
  const ctx = useDashboard();
  // First-row values for strengthened memo assertions (FIX 6).
  const firstBudget = ctx.budgetChartData[0];
  const firstForecastRow = ctx.forecastChartRows[0];
  const firstSortedSpending = ctx.sortedSpending[0];
  const firstDonut = ctx.donutData[0];
  return (
    <div>
      <span data-testid="loading">{String(ctx.loading)}</span>
      <span data-testid="budgets-count">{ctx.budgets.length}</span>
      <span data-testid="dash-budgets-count">{ctx.dashBudgets.length}</span>
      <span data-testid="donut-data-count">{ctx.donutData.length}</span>
      <span data-testid="total-spend">{ctx.totalSpend}</span>
      <span data-testid="sorted-spending-count">{ctx.sortedSpending.length}</span>
      <span data-testid="budget-chart-data-count">{ctx.budgetChartData.length}</span>
      <span data-testid="forecast-expense-items-count">{ctx.forecastExpenseItems.length}</span>
      <span data-testid="forecast-chart-rows-count">{ctx.forecastChartRows.length}</span>
      <span data-testid="chart-filter">{ctx.chartFilter ?? "null"}</span>
      <span data-testid="spending-sort-field">{ctx.spendingSort.field}</span>
      {/* FIX 6: first-row budget chart fields */}
      <span data-testid="budget-row-0-name">{firstBudget?.name ?? ""}</span>
      <span data-testid="budget-row-0-spent">{firstBudget?.spent ?? ""}</span>
      <span data-testid="budget-row-0-remaining">{firstBudget?.remaining ?? ""}</span>
      <span data-testid="budget-row-0-pct">{firstBudget?.pct ?? ""}</span>
      {/* FIX 6: first-row forecast chart fields */}
      <span data-testid="forecast-row-0-name">{firstForecastRow?.name ?? ""}</span>
      <span data-testid="forecast-row-0-planned">{firstForecastRow?.planned ?? ""}</span>
      <span data-testid="forecast-row-0-actual">{firstForecastRow?.actual ?? ""}</span>
      {/* FIX 6: first-row sorted spending fields */}
      <span data-testid="sorted-spending-row-0-pct">{firstSortedSpending?.pct ?? ""}</span>
      <span data-testid="sorted-spending-row-0-name">{firstSortedSpending?.name ?? ""}</span>
      {/* FIX 6: first-row donut fields */}
      <span data-testid="donut-row-0-name">{firstDonut?.name ?? ""}</span>
      <span data-testid="donut-row-0-value">{firstDonut?.value ?? ""}</span>
      <button
        data-testid="set-chart-filter"
        onClick={() => ctx.setChartFilter(10)}
      />
      <button
        data-testid="clear-chart-filter"
        onClick={() => ctx.setChartFilter(null)}
      />
      <button
        data-testid="toggle-spending-sort"
        onClick={() => ctx.toggleSpendingSort("name")}
      />
      <button
        data-testid="set-period-idx"
        onClick={() => ctx.setPeriodIdx(1)}
      />
      <button
        data-testid="jump-to-current"
        onClick={ctx.jumpToCurrentPeriod}
      />
      <button data-testid="refresh" onClick={() => void ctx.refresh()} />
    </div>
  );
}

function renderChartProvider() {
  return renderWithSWR(
    <DashboardDataProvider>
      <ConsumerChart />
    </DashboardDataProvider>,
  );
}

describe("DashboardDataProvider — Phase 2b: budgets fetch", () => {
  // ⚠ INVERTED by TBD-221. This slot used to assert "fetches the period
  // snapshot once realPeriodStart resolves". The snapshot was the only fetch
  // on this screen bound by the endpoint's `le=200` cap, and it had exactly
  // two consumers — the donut memo and the chart-filter branch of visibleTxs
  // — both of which are now server work. Deleting it IS the fix, so the fence
  // has to point the other way or the cap creeps back in the next refactor.
  it("never issues the deleted limit=200 period snapshot", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 1 },
      }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    // Non-vacuity guard: the paginated page fetch DID fire, so an empty call
    // log cannot pass this.
    await waitFor(() => {
      const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
      expect(calls.some((u) => u.startsWith("/api/v1/transactions?limit=10"))).toBe(true);
    });

    const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
    expect(calls.filter((u) => u.startsWith("/api/v1/transactions?limit=200"))).toEqual([]);
  });

  it("fetches budgets once realPeriodStart resolves", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ budgets: [BUDGET_1] }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("budgets-count").textContent).toBe("1"),
    );

    const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
    expect(calls.some((u) => u.startsWith("/api/v1/budgets?period_start="))).toBe(true);
  });

  it("refresh() re-fetches the transaction page and budgets", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);
    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    const txCallsBefore = vi
      .mocked(apiFetch)
      .mock.calls.filter((c) => (c[0] as string).startsWith("/api/v1/transactions?limit=10")).length;

    const budgetCallsBefore = vi
      .mocked(apiFetch)
      .mock.calls.filter((c) => (c[0] as string).startsWith("/api/v1/budgets?period_start=")).length;

    act(() => {
      screen.getByTestId("refresh").click();
    });

    await waitFor(() => {
      const txCallsAfter = vi
        .mocked(apiFetch)
        .mock.calls.filter((c) => (c[0] as string).startsWith("/api/v1/transactions?limit=10")).length;
      expect(txCallsAfter).toBeGreaterThan(txCallsBefore);
    });

    const budgetCallsAfter = vi
      .mocked(apiFetch)
      .mock.calls.filter((c) => (c[0] as string).startsWith("/api/v1/budgets?period_start=")).length;
    expect(budgetCallsAfter).toBeGreaterThan(budgetCallsBefore);
  });
});

describe("DashboardDataProvider — Phase 2b: donut/spending memos", () => {
  // ⚠ REPOINTED by TBD-221. These fences used to assert the donut aggregated
  // the transaction snapshot client-side (excluding transfer legs and income
  // by inspecting each row). That work now happens in SQL, inside
  // reportable_transaction_filter(), and the client only reads the answer —
  // so the fence has to prove the number comes from the ROLLUP. Transfer legs
  // and income are still served on the tx list here and still must not appear.
  it("donutData comes from the rollup, not from the transaction list", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: {
          items: [TX_EXPENSE, TX_TRANSFER, TX_INCOME],
          total: 3,
        },
      }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // One rollup row (Groceries, executed 50). TX_TRANSFER and TX_INCOME are
    // on the wire and must not become slices — the server already excluded
    // them, and nothing here re-adds them.
    await waitFor(() =>
      expect(screen.getByTestId("donut-data-count").textContent).toBe("1"),
    );
    expect(screen.getByTestId("total-spend").textContent).toBe("50");
    expect(screen.getByTestId("sorted-spending-count").textContent).toBe("1");

    // With a single category, its pct must be 100 (it is the entirety of spend).
    expect(screen.getByTestId("sorted-spending-row-0-pct").textContent).toBe("100");
    expect(screen.getByTestId("sorted-spending-row-0-name").textContent).toBe("Groceries");
    // donutData first row matches.
    expect(screen.getByTestId("donut-row-0-name").textContent).toBe("Groceries");
    expect(screen.getByTestId("donut-row-0-value").textContent).toBe("50");
  });

  it("donutData is empty when the rollup carries no per-category spend", async () => {
    // ⚠ The transaction list still serves a settled expense of 50. A donut
    // that fell back to client aggregation renders 1 slice / 50 here; the
    // rollup is the only source, so it renders nothing.
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        spendingRollup: EMPTY_ROLLUP,
        transactions: { items: [TX_EXPENSE], total: 1 },
      }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("donut-data-count").textContent).toBe("0"),
    );
    expect(screen.getByTestId("total-spend").textContent).toBe("0");
  });
});

describe("DashboardDataProvider — Phase 2b: budgetChartData memo", () => {
  it("budgetChartData maps first 6 budgets correctly", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ budgets: [BUDGET_1] }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("budget-chart-data-count").textContent).toBe("1"),
    );
    expect(screen.getByTestId("dash-budgets-count").textContent).toBe("1");
  });

  it("budgetChartData first row has correct name/spent/remaining/pct values", async () => {
    // BUDGET_1: amount=200, spent=50, remaining=150, percent_used=25, name="Groceries"
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ budgets: [BUDGET_1] }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("budget-chart-data-count").textContent).toBe("1"),
    );

    expect(screen.getByTestId("budget-row-0-name").textContent).toBe("Groceries");
    expect(screen.getByTestId("budget-row-0-spent").textContent).toBe("50");
    expect(screen.getByTestId("budget-row-0-remaining").textContent).toBe("150");
    expect(screen.getByTestId("budget-row-0-pct").textContent).toBe("25");
  });
});

describe("DashboardDataProvider — Phase 2b: forecastChartRows memo", () => {
  it("forecastChartRows contains only expense items (up to 8)", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ forecastPlan: FORECAST_PLAN_WITH_ITEMS }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // FORECAST_PLAN_WITH_ITEMS has 1 expense + 1 income → 1 expense item
    await waitFor(() =>
      expect(screen.getByTestId("forecast-expense-items-count").textContent).toBe("1"),
    );
    expect(screen.getByTestId("forecast-chart-rows-count").textContent).toBe("1");
  });

  it("forecastChartRows is empty when forecast is null", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("forecast-expense-items-count").textContent).toBe("0"),
    );
    expect(screen.getByTestId("forecast-chart-rows-count").textContent).toBe("0");
  });

  it("truncates category names >12 chars and coerces decimal-string amounts to numbers", async () => {
    // FORECAST_PLAN_LONG_NAME: "Entertainment & Dining" (22 chars) → "Entertainment..."
    // planned_amount="150.75" → 150.75; actual_amount="89.50" → 89.5
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ forecastPlan: FORECAST_PLAN_LONG_NAME }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("forecast-chart-rows-count").textContent).toBe("1"),
    );

    // Name must be truncated to first 12 chars + "...":
    // "Entertainment & Dining".slice(0, 12) = "Entertainmen"
    expect(screen.getByTestId("forecast-row-0-name").textContent).toBe("Entertainmen...");
    // Amounts must be numeric (not strings)
    expect(screen.getByTestId("forecast-row-0-planned").textContent).toBe("150.75");
    expect(screen.getByTestId("forecast-row-0-actual").textContent).toBe("89.5");
  });
});

describe("DashboardDataProvider — show all categories (no slice cap)", () => {
  it("dashBudgets exposes ALL budgets, not just the first 6", async () => {
    // 10 budgets — the old code capped dashBudgets/budgetChartData at 6.
    const tenBudgets = Array.from({ length: 10 }, (_, i) => ({
      ...BUDGET_1,
      id: i + 1,
      category_id: 100 + i,
      category_name: `Cat ${i + 1}`,
    }));
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ budgets: tenBudgets }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("budgets-count").textContent).toBe("10"),
    );
    // The bug: these were capped at 6. All 10 must flow through.
    expect(screen.getByTestId("dash-budgets-count").textContent).toBe("10");
    expect(screen.getByTestId("budget-chart-data-count").textContent).toBe("10");
  });

  it("forecastChartRows exposes ALL expense items, not just the first 8", async () => {
    // Forecast plan with 10 expense items — the old code capped rows at 8.
    const tenExpenseItems = Array.from({ length: 10 }, (_, i) => ({
      id: i + 1,
      plan_id: 1,
      category_id: 200 + i,
      category_name: `Exp ${i + 1}`,
      parent_id: null,
      type: "expense" as const,
      planned_amount: "100",
      source: "manual" as const,
      actual_amount: "50",
      variance: "50",
    }));
    const planTenItems = {
      ...FORECAST_PLAN_WITH_ITEMS,
      items: tenExpenseItems,
    };
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ forecastPlan: planTenItems }) as never,
    );

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    await waitFor(() =>
      expect(screen.getByTestId("forecast-expense-items-count").textContent).toBe("10"),
    );
    // The bug: these were capped at 8. All 10 must flow through.
    expect(screen.getByTestId("forecast-chart-rows-count").textContent).toBe("10");
  });
});

/**
 * TBD-851: the payment-warnings fetch is period-keyed like the projection —
 * it fires once realPeriodStart resolves (and again on a period switch) and
 * its setState lands a microtask after the call is logged. A test that ends
 * before then leaves a stray act() warning; drain it here.
 */
async function settlePaymentWarnings() {
  await waitFor(() =>
    expect(
      vi.mocked(apiFetch).mock.calls.some((c) =>
        String(c[0]).startsWith("/api/v1/forecast/payment-warnings"),
      ),
    ).toBe(true),
  );
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("DashboardDataProvider — Phase 2b: toggleSpendingSort", () => {
  it("toggleSpendingSort calls setSort with new field + default dir on field change", async () => {
    const mockSetSort = vi.fn();
    vi.mocked(usePersistedSortModule.usePersistedSort).mockReturnValue({
      field: "amount",
      dir: "desc",
      setSort: mockSetSort,
      reset: vi.fn(),
      isDefault: true,
    });

    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderChartProvider();

    // toggleSpendingSort("name") — different field → setSort("name", "asc")
    act(() => {
      screen.getByTestId("toggle-spending-sort").click();
    });

    expect(mockSetSort).toHaveBeenCalledWith("name", "asc");
    await settlePaymentWarnings();
  });

  it("toggleSpendingSort flips direction when same field", async () => {
    const mockSetSort = vi.fn();
    vi.mocked(usePersistedSortModule.usePersistedSort).mockReturnValue({
      field: "name",
      dir: "asc",
      setSort: mockSetSort,
      reset: vi.fn(),
      isDefault: false,
    });

    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderChartProvider();

    // toggleSpendingSort("name") with field already "name" + dir "asc" → setSort("name", "desc")
    act(() => {
      screen.getByTestId("toggle-spending-sort").click();
    });

    expect(mockSetSort).toHaveBeenCalledWith("name", "desc");
    await settlePaymentWarnings();
  });
});

/**
 * The latest recent-transactions page request. A chart-filter change starts
 * one, and its setStates land after the click's act() has closed. A test that
 * ends on the click must await this in waitFor, which also flushes the
 * response, or they land after the test body as act() warnings (TBD-447).
 */
function lastPageUrl(): string {
  return vi
    .mocked(apiFetch)
    .mock.calls.map((c) => String(c[0]))
    .filter((u) => u.startsWith("/api/v1/transactions?"))
    .at(-1)!;
}

describe("DashboardDataProvider — Phase 2b: chartFilter", () => {
  it("setChartFilter sets the filter value", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    expect(screen.getByTestId("chart-filter").textContent).toBe("null");

    act(() => {
      screen.getByTestId("set-chart-filter").click();
    });

    // TBD-221: a category_id, not a name.
    expect(screen.getByTestId("chart-filter").textContent).toBe("10");
    await waitFor(() => expect(lastPageUrl()).toContain("&category_id=10&"));
  });

  it("setChartFilter(null) clears the filter", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    act(() => {
      screen.getByTestId("set-chart-filter").click();
    });
    expect(screen.getByTestId("chart-filter").textContent).toBe("10");
    await waitFor(() => expect(lastPageUrl()).toContain("&category_id=10&"));

    act(() => {
      screen.getByTestId("clear-chart-filter").click();
    });
    expect(screen.getByTestId("chart-filter").textContent).toBe("null");
    await waitFor(() => expect(lastPageUrl()).not.toContain("category_id="));
  });

  it("setPeriodIdx clears chartFilter", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderChartProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // Set filter first
    act(() => {
      screen.getByTestId("set-chart-filter").click();
    });
    expect(screen.getByTestId("chart-filter").textContent).toBe("10");

    // Navigate to period index 1 — should clear the filter
    act(() => {
      screen.getByTestId("set-period-idx").click();
    });

    expect(screen.getByTestId("chart-filter").textContent).toBe("null");
    await settlePaymentWarnings();
  });

  it("jumpToCurrentPeriod clears chartFilter", async () => {
    // Use periods with past at idx 0 and current at idx 1 so jumpToCurrentPeriod
    // actually changes the idx and the clear fires.
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        periods: [PAST_PERIOD, CURRENT_PERIOD],
        period: CURRENT_PERIOD,
      }) as never,
    );

    function ConsumerWithJump() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="loading">{String(ctx.loading)}</span>
          <span data-testid="chart-filter">{ctx.chartFilter ?? "null"}</span>
          <span data-testid="has-projection">{String(ctx.forecastProjection !== null)}</span>
          <span data-testid="period-idx">{ctx.periodIdx}</span>
          <button
            data-testid="set-filter"
            onClick={() => ctx.setChartFilter(10)}
          />
          <button
            data-testid="go-to-0"
            onClick={() => ctx.setPeriodIdx(0)}
          />
          <button
            data-testid="jump-to-current"
            onClick={ctx.jumpToCurrentPeriod}
          />
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <ConsumerWithJump />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // Navigate away from current period
    act(() => {
      screen.getByTestId("go-to-0").click();
    });

    // ⚠ Wait for the new period's projection to land before filtering. TBD-221
    // gates the chart filter on the rollup's window being known: during a
    // projection refetch there is no window, so there is also nothing to
    // click (the donut is empty) and the filter reads null.
    await waitFor(() =>
      expect(screen.getByTestId("has-projection").textContent).toBe("true"),
    );

    // Set filter while on past period
    act(() => {
      screen.getByTestId("set-filter").click();
    });
    expect(screen.getByTestId("chart-filter").textContent).toBe("10");

    // jumpToCurrentPeriod should clear the filter
    act(() => {
      screen.getByTestId("jump-to-current").click();
    });

    expect(screen.getByTestId("chart-filter").textContent).toBe("null");
    await settlePaymentWarnings();
  });
});

describe("DashboardDataProvider — Phase 2c: paginated recent transactions", () => {
  it("fetches the paginated page (limit=PAGE_SIZE) once realPeriodStart resolves", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 1 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("tx-count").textContent).toBe("1"),
    );
    expect(screen.getByTestId("tx-total").textContent).toBe("1");

    const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
    expect(
      calls.some((u) => u.startsWith("/api/v1/transactions?limit=10&offset=0")),
    ).toBe(true);
  });

  it("changing page re-fetches with the new offset (period nav untouched)", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 25 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("tx-total").textContent).toBe("25"),
    );

    act(() => {
      screen.getByTestId("set-page-1").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    await waitFor(() => {
      const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
      expect(
        calls.some((u) =>
          u.startsWith("/api/v1/transactions?limit=10&offset=10"),
        ),
      ).toBe(true);
    });
  });

  it("onToggleTransactionStatus PUTs the flipped status and runs the legacy refresh cascade", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 1 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    // The page tx must be visible so the toggle button has a row to act on.
    await waitFor(() =>
      expect(screen.getByTestId("sorted-visible-count").textContent).toBe("1"),
    );

    const countCalls = (pred: (u: string) => boolean) =>
      vi.mocked(apiFetch).mock.calls.filter((c) => pred(c[0] as string)).length;

    const refsBefore = countCalls((u) => u.startsWith("/api/v1/accounts"));
    const budgetsBefore = countCalls((u) => u.startsWith("/api/v1/budgets"));
    const pageBefore = countCalls((u) =>
      u.startsWith("/api/v1/transactions?limit=10"),
    );
    const projectionBefore = countCalls((u) =>
      u.startsWith("/api/v1/forecast?period_start="),
    );
    const pendingBefore = vi.mocked(pagination.fetchAll).mock.calls.length;

    act(() => {
      screen.getByTestId("toggle-status").click();
    });

    // The PUT flips settled → pending (TX_EXPENSE is settled).
    await waitFor(() => {
      const put = vi
        .mocked(apiFetch)
        .mock.calls.find(
          (c) =>
            c[0] === "/api/v1/transactions/1" &&
            (c[1] as { method?: string } | undefined)?.method === "PUT",
        );
      expect(put).toBeTruthy();
      expect((put?.[1] as { body?: string }).body).toContain("pending");
    });

    // Refresh cascade: refs + page + (page-0) budgets + projection refetched,
    // and the all-time pending refetch fired.
    await waitFor(() => {
      expect(countCalls((u) => u.startsWith("/api/v1/accounts"))).toBeGreaterThan(
        refsBefore,
      );
    });
    expect(
      countCalls((u) => u.startsWith("/api/v1/transactions?limit=10")),
    ).toBeGreaterThan(pageBefore);
    expect(countCalls((u) => u.startsWith("/api/v1/budgets"))).toBeGreaterThan(
      budgetsBefore,
    );
    expect(
      countCalls((u) => u.startsWith("/api/v1/forecast?period_start=")),
    ).toBeGreaterThan(projectionBefore);
    expect(vi.mocked(pagination.fetchAll).mock.calls.length).toBeGreaterThan(
      pendingBefore,
    );
  });

  it("chartFilter re-queries the SERVER rather than re-slicing an in-memory snapshot", async () => {
    // ⚠ REPLACED by TBD-221. The fence in this slot asserted that a chart
    // filter switched `sortedVisibleTxs` from the paginated page to the
    // `limit=200` snapshot — i.e. it pinned the exact design being deleted
    // (client filtering, on a name, over a capped array). The property that
    // replaced it: the filter changes the QUERY, and the rendered list is
    // whatever the server answered.
    //
    // The filtered URL serves two rows, the unfiltered one serves one. A
    // surviving client-side filter renders the unfiltered page's single row.
    const SECOND_GROCERY = { ...TX_EXPENSE, id: 5 };
    const seen: string[] = [];
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      // ⚠ The rollup shares the /api/v1/transactions prefix (TBD-221) but is
      // not a list query: it must be answered BEFORE the list branches and
      // must stay out of `seen`, which fences the shape of the LIST URLs. It
      // also supplies the window without which no drilldown can be built.
      if (url.startsWith("/api/v1/transactions/spending-by-category"))
        return SPENDING_ROLLUP;
      if (url.startsWith("/api/v1/transactions")) seen.push(url);
      if (url.startsWith("/api/v1/transactions?limit=10") && url.includes("category_id=10"))
        return { items: [TX_EXPENSE, SECOND_GROCERY], total: 2 };
      if (url.startsWith("/api/v1/transactions"))
        return { items: [TX_EXPENSE], total: 1 };
      if (url.startsWith("/api/v1/accounts")) return [ACCT];
      if (url.startsWith("/api/v1/settings/billing-periods")) return PERIODS;
      if (url.startsWith("/api/v1/settings/billing-period")) return CURRENT_PERIOD;
      if (url.startsWith("/api/v1/settings/billing-cycle"))
        return { billing_cycle_day: 1 };
      if (url.startsWith("/api/v1/forecast-plans/current")) return null;
      if (url.startsWith("/api/v1/forecast/account-balances"))
        return ACCOUNT_MONTH_END;
      if (url.startsWith("/api/v1/forecast")) return FORECAST_PROJECTION;
      if (url.startsWith("/api/v1/budgets")) return [];
      return null;
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    // No filter: the plain period page (1 row).
    await waitFor(() =>
      expect(screen.getByTestId("sorted-visible-count").textContent).toBe("1"),
    );

    act(() => {
      screen.getByTestId("set-chart-filter").click();
    });

    // Filter active: the server was asked a different question…
    await waitFor(() =>
      expect(seen.some((u) => u.includes("category_match=exact"))).toBe(true),
    );
    // …and its answer is what renders.
    await waitFor(() =>
      expect(screen.getByTestId("sorted-visible-count").textContent).toBe("2"),
    );
  });

  it("onToggleTransactionStatus on page>0 refreshes budgets AND the forecast plan alongside the donut", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 25 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // Move to page 1 and let the page fetch settle.
    act(() => {
      screen.getByTestId("set-page-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    const countCalls = (pred: (u: string) => boolean) =>
      vi.mocked(apiFetch).mock.calls.filter((c) => pred(c[0] as string)).length;

    // ⚠ REPOINTED THREE TIMES. TBD-221 moved the page-0 cascade from
    // snapshot+budgets+forecast-plan to budgets+forecast-plan; PR 630's review
    // (N6) then lifted BUDGETS out of the gate, and TBD-341 lifted the
    // forecast plan out of it too. The rollup behind the Spending donut has
    // always refreshed on every page, so page-gating either load let a status
    // toggle from page 2 move the donut while its tile kept the old figure —
    // two tiles, one write, two different answers.
    const budgetsBefore = countCalls((u) => u.startsWith("/api/v1/budgets"));
    const planBefore = countCalls((u) =>
      u.startsWith("/api/v1/forecast-plans/current"),
    );
    const rollupBefore = countCalls((u) =>
      u.startsWith("/api/v1/transactions/spending-by-category"),
    );
    const pageBefore = countCalls((u) =>
      u.startsWith("/api/v1/transactions?limit=10"),
    );

    act(() => {
      screen.getByTestId("toggle-status").click();
    });

    // The page refetch (limit=10) and the PUT must fire …
    await waitFor(() => {
      expect(
        countCalls((u) => u.startsWith("/api/v1/transactions?limit=10")),
      ).toBeGreaterThan(pageBefore);
    });
    // … the donut's rollup refreshes off page 0 (it always did) …
    await waitFor(() =>
      expect(
        countCalls((u) =>
          u.startsWith("/api/v1/transactions/spending-by-category"),
        ),
      ).toBeGreaterThan(rollupBefore),
    );
    // … and budgets refresh WITH it, so the two tiles cannot disagree.
    await waitFor(() =>
      expect(countCalls((u) => u.startsWith("/api/v1/budgets"))).toBeGreaterThan(
        budgetsBefore,
      ),
    );
    // … and the forecast plan refreshes with them (TBD-341): a toggle from
    // page 2 must not leave Forecast by Category stale.
    expect(
      countCalls((u) => u.startsWith("/api/v1/forecast-plans/current")),
    ).toBeGreaterThan(planBefore);
  });

  it("onToggleTransactionStatus on page>0 re-fetches the forecast plan too (TBD-341)", async () => {
    // The stale Forecast by Category bug: a status toggle from page 2
    // refreshed the donut and Budget Progress but left the forecast plan
    // behind the page-0 gate. A page-0 fixture pins nothing — both versions
    // agree there — so this test toggles from page index 1.
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 25 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    act(() => {
      screen.getByTestId("set-page-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    const countCalls = (pred: (u: string) => boolean) =>
      vi.mocked(apiFetch).mock.calls.filter((c) => pred(c[0] as string)).length;
    const planBefore = countCalls((u) =>
      u.startsWith("/api/v1/forecast-plans/current"),
    );

    act(() => {
      screen.getByTestId("toggle-status").click();
    });

    await waitFor(() =>
      expect(
        countCalls((u) => u.startsWith("/api/v1/forecast-plans/current")),
      ).toBeGreaterThan(planBefore),
    );
  });

  // ── TBD-341 review: the toggle PUT can outlive a period switch ────────────
  // May and April carry different plan/budget figures, so a stale loader
  // captured before the nav committing after it shows as the WRONG NUMBER —
  // the request-id guard accepts it because it holds the newest id.
  const MAY_PLAN = {
    ...FORECAST_PLAN_WITH_ITEMS,
    items: [{ ...FORECAST_PLAN_WITH_ITEMS.items[0], actual_amount: "90" }],
  };
  const APR_PLAN = {
    ...FORECAST_PLAN_WITH_ITEMS,
    items: [{ ...FORECAST_PLAN_WITH_ITEMS.items[0], actual_amount: "40" }],
  };
  const MAY_BUDGET = { ...BUDGET_1, spent: 90 };
  const APR_BUDGET = { ...BUDGET_1, spent: 40 };

  function mountHeldPutPeriodSwitch() {
    let resolvePut!: () => void;
    const putHeld = new Promise<unknown>((r) => {
      resolvePut = () => r({});
    });
    const fallback = makeApiFetchHandler({
      transactions: { items: [TX_EXPENSE], total: 25 },
    });
    vi.mocked(apiFetch).mockImplementation((async (
      url: string,
      init?: { method?: string },
    ) => {
      if (init?.method === "PUT") return putHeld;
      const apr = url.includes("period_start=2026-04-01");
      if (url.startsWith("/api/v1/forecast-plans/current"))
        return apr ? APR_PLAN : MAY_PLAN;
      if (url.startsWith("/api/v1/budgets"))
        return apr ? [APR_BUDGET] : [MAY_BUDGET];
      return fallback(url);
    }) as never);
    return { resolvePut };
  }

  // May, page 2: click the toggle (PUT held), switch to April, wait for
  // April's figures to land, then release the PUT.
  async function toggleWithPutHeldAcrossPeriodNav() {
    const { resolvePut } = mountHeldPutPeriodSwitch();
    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    // May's figures are on screen before anything else happens.
    await waitFor(() =>
      expect(screen.getByTestId("forecast-actual-0").textContent).toBe("90"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("budget-spent-0").textContent).toBe("90"),
    );

    act(() => {
      screen.getByTestId("set-page-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    act(() => {
      screen.getByTestId("toggle-status").click();
    });
    await waitFor(() =>
      expect(
        vi
          .mocked(apiFetch)
          .mock.calls.some(
            (c) =>
              (c[1] as { method?: string } | undefined)?.method === "PUT",
          ),
      ).toBe(true),
    );

    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01"),
    );
    return { resolvePut };
  }

  const countCalls = (pred: (u: string) => boolean) =>
    vi.mocked(apiFetch).mock.calls.filter((c) => pred(c[0] as string)).length;

  it("a toggle PUT held across a period switch must not let the stale forecast plan win (TBD-341 review)", async () => {
    const { resolvePut } = await toggleWithPutHeldAcrossPeriodNav();
    // April's €40 has landed under April's heading.
    await waitFor(() =>
      expect(screen.getByTestId("forecast-actual-0").textContent).toBe("40"),
    );

    const planBefore = countCalls((u) =>
      u.startsWith("/api/v1/forecast-plans/current"),
    );
    await act(async () => {
      resolvePut();
    });
    // The post-PUT cascade ran its plan refetch…
    await waitFor(() =>
      expect(
        countCalls((u) => u.startsWith("/api/v1/forecast-plans/current")),
      ).toBeGreaterThan(planBefore),
    );
    await act(async () => {});
    // …and whatever it fetched belongs to April, so the tile still shows €40.
    expect(screen.getByTestId("forecast-actual-0").textContent).toBe("40");
    expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01");
  });

  it("a toggle PUT held across a period switch must not let the stale budgets win (TBD-341 review)", async () => {
    const { resolvePut } = await toggleWithPutHeldAcrossPeriodNav();
    await waitFor(() =>
      expect(screen.getByTestId("budget-spent-0").textContent).toBe("40"),
    );

    const budgetsBefore = countCalls((u) => u.startsWith("/api/v1/budgets"));
    await act(async () => {
      resolvePut();
    });
    await waitFor(() =>
      expect(
        countCalls((u) => u.startsWith("/api/v1/budgets")),
      ).toBeGreaterThan(budgetsBefore),
    );
    await act(async () => {});
    expect(screen.getByTestId("budget-spent-0").textContent).toBe("40");
    expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01");
  });

  it("onToggleTransactionStatus on page>0 also refreshes the all-time pending list (ported L3.4)", async () => {
    // The pending strip is period-independent; a toggle on page 2 must still
    // refetch it. Ported from the deleted legacy page test.
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 25 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    act(() => {
      screen.getByTestId("set-page-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    const pendingBefore = vi.mocked(pagination.fetchAll).mock.calls.length;
    expect(pendingBefore).toBeGreaterThan(0);

    act(() => {
      screen.getByTestId("toggle-status").click();
    });

    await waitFor(() =>
      expect(vi.mocked(pagination.fetchAll).mock.calls.length).toBeGreaterThan(
        pendingBefore,
      ),
    );
  });

  it("a stale projection response is discarded after the period has changed (ported race fence)", async () => {
    // Ported from the deleted legacy projection-race test: May's projection
    // response is held while the user navigates to April; releasing it must
    // not overwrite April's figures.
    let resolveMay!: (v: unknown) => void;
    const mayProjection = new Promise<unknown>((r) => {
      resolveMay = r;
    });
    const APRIL_PROJECTION = {
      ...FORECAST_PROJECTION,
      period_start: "2026-04-01",
      period_end: "2026-04-30",
      executed_expense: "1500",
    };
    const MAY_STALE = { ...FORECAST_PROJECTION, executed_expense: "200" };
    const fallback = makeApiFetchHandler({
      transactions: { items: [TX_EXPENSE], total: 1 },
    });
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url === "/api/v1/forecast?period_start=2026-05-01")
        return mayProjection;
      if (url === "/api/v1/forecast?period_start=2026-04-01")
        return APRIL_PROJECTION;
      return fallback(url);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // May's projection is still in flight; navigate to April.
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("projection-expense").textContent).toBe("1500"),
    );

    // The stale May response lands now — the request-id guard must drop it.
    await act(async () => {
      resolveMay(MAY_STALE);
      await new Promise((r) => setTimeout(r, 50));
    });

    expect(screen.getByTestId("projection-expense").textContent).toBe("1500");
    expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01");
  });

  it("period navigation does NOT reset the page (re-fetches the same offset for the new period)", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 25 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    act(() => {
      screen.getByTestId("set-page-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    // Clear the call log AFTER the page-1 fetch has settled so the post-nav
    // assertion can only see fetches triggered by the period change itself
    // (otherwise the page-1 click's offset=10 fetch would false-pass it).
    vi.mocked(apiFetch).mockClear();

    // Navigate to the past period (index 1).
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });

    // Page stays 1 …
    expect(screen.getByTestId("page").textContent).toBe("1");
    // … and the period-change refetch keeps offset=10 (page 1), never resetting
    // to offset=0 (which is what a setPage(0)-on-nav regression would emit).
    await waitFor(() => {
      const pageCalls = vi
        .mocked(apiFetch)
        .mock.calls.map((c) => c[0] as string)
        .filter((u) => u.startsWith("/api/v1/transactions?limit=10"));
      expect(pageCalls.length).toBeGreaterThan(0);
      expect(pageCalls.every((u) => u.includes("offset=10"))).toBe(true);
      expect(pageCalls.some((u) => u.includes("offset=0"))).toBe(false);
    });
  });

  it("canAdd is false when there are no active accounts", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({ accounts: [INACTIVE_ACCT] }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    expect(screen.getByTestId("can-add").textContent).toBe("false");
  });

  it("toggleDashSort flips the persisted dash sort", async () => {
    const setSort = vi.fn();
    vi.mocked(usePersistedSortModule.usePersistedSort).mockReturnValue({
      field: "date",
      dir: "desc",
      setSort,
      reset: vi.fn(),
      isDefault: true,
    });
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    act(() => {
      screen.getByTestId("toggle-dash-sort").click();
    });

    // Same field ("date") → direction flips desc → asc.
    expect(setSort).toHaveBeenCalledWith("date", "asc");
  });

  it("setPageSize(25) resets page to 0 and re-fetches with limit=25&offset=0", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 50 },
      }) as never,
    );

    // Minimal consumer that exposes page, setPage, and setPageSize.
    function PageSizeConsumer() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="loading">{String(ctx.loading)}</span>
          <span data-testid="page">{ctx.page}</span>
          <span data-testid="page-size">{ctx.pageSize}</span>
          <button data-testid="go-to-page-1" onClick={() => ctx.setPage(1)} />
          <button data-testid="set-page-size-25" onClick={() => ctx.setPageSize(25)} />
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <PageSizeConsumer />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    // Navigate to page 1 first so we can verify page resets to 0.
    act(() => {
      screen.getByTestId("go-to-page-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("1"),
    );

    // Now change the page size — this must reset page to 0.
    act(() => {
      screen.getByTestId("set-page-size-25").click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("page").textContent).toBe("0"),
    );
    expect(screen.getByTestId("page-size").textContent).toBe("25");

    // The transactions fetch must be called with limit=25 and offset=0.
    await waitFor(() => {
      const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
      expect(
        calls.some((u) => u.includes("limit=25") && u.includes("offset=0")),
      ).toBe(true);
    });
  });

  it("persists the chosen page size to localStorage", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 50 },
      }) as never,
    );

    function PageSizeConsumer() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="loading">{String(ctx.loading)}</span>
          <button data-testid="set-page-size-50" onClick={() => ctx.setPageSize(50)} />
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <PageSizeConsumer />
      </DashboardDataProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );

    act(() => {
      screen.getByTestId("set-page-size-50").click();
    });

    await waitFor(() =>
      expect(window.localStorage.getItem("pfv:page-size:dashboard-recent")).toBe(
        "50",
      ),
    );
  });

  it("restores a persisted page size on mount (and fetches at that size)", async () => {
    // A previously-chosen size is honored on the next visit.
    window.localStorage.setItem("pfv:page-size:dashboard-recent", "50");
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 200 },
      }) as never,
    );

    function PageSizeConsumer() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="loading">{String(ctx.loading)}</span>
          <span data-testid="page-size">{ctx.pageSize}</span>
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <PageSizeConsumer />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    expect(screen.getByTestId("page-size").textContent).toBe("50");
    await waitFor(() => {
      const calls = vi.mocked(apiFetch).mock.calls.map((c) => c[0] as string);
      // `limit=50&` (not a bare `limit=50`) so it can't false-match limit=500.
      expect(calls.some((u) => u.includes("limit=50&"))).toBe(true);
    });
  });

  it("ignores an off-menu persisted page size, falling back to the default", async () => {
    window.localStorage.setItem("pfv:page-size:dashboard-recent", "999");
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 50 },
      }) as never,
    );

    function PageSizeConsumer() {
      const ctx = useDashboard();
      return (
        <div>
          <span data-testid="loading">{String(ctx.loading)}</span>
          <span data-testid="page-size">{ctx.pageSize}</span>
        </div>
      );
    }

    renderWithSWR(
      <DashboardDataProvider>
        <PageSizeConsumer />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    expect(screen.getByTestId("page-size").textContent).toBe("10");
  });
});

// ── SWR Phase 2: refs via shared hooks ────────────────────────────────────────

function countCallsByPrefix(prefix: string): number {
  return vi
    .mocked(apiFetch)
    .mock.calls.filter((c) => (c[0] as string).startsWith(prefix)).length;
}

describe("DashboardDataProvider — SWR refs auth gate", () => {
  it("fetches nothing before auth resolves", async () => {
    vi.mocked(useAuth).mockReturnValue({ user: null, loading: true } as never);
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    // Real microtask barrier: an (incorrectly) fired fetch would have been
    // dispatched synchronously from the mount effects / SWR before this.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(vi.mocked(apiFetch)).not.toHaveBeenCalled();
    expect(vi.mocked(pagination.fetchAll)).not.toHaveBeenCalled();
    expect(screen.getByTestId("loading").textContent).toBe("true");
  });

  it("fetches each ref exactly once when the auth gate opens", async () => {
    vi.mocked(useAuth).mockReturnValue({ user: null, loading: true } as never);
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    const view = renderProvider();

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(vi.mocked(apiFetch)).not.toHaveBeenCalled();

    // Auth resolves: the gate opens on the SAME mounted provider.
    vi.mocked(useAuth).mockReturnValue({
      user: { billing_cycle_day: 1 },
      loading: false,
    } as never);
    view.rerender(
      <DashboardDataProvider>
        <Consumer />
      </DashboardDataProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(countCallsByPrefix("/api/v1/transactions?limit=10")).toBeGreaterThan(0),
    );

    expect(countCallsByPrefix("/api/v1/accounts")).toBe(1);
    expect(countCallsByPrefix("/api/v1/settings/billing-periods")).toBe(1);
    expect(countCallsByPrefix("/api/v1/settings/billing-cycle")).toBe(1);
  });
});

describe("DashboardDataProvider — cold-mount single fetch per endpoint", () => {
  it("fetches each ref and period-scoped endpoint exactly once", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    // Wait until every loader class has fired at least once.
    await waitFor(() => {
      expect(countCallsByPrefix("/api/v1/transactions?limit=10")).toBeGreaterThan(0);
      expect(countCallsByPrefix("/api/v1/budgets")).toBeGreaterThan(0);
      expect(countCallsByPrefix("/api/v1/forecast?period_start=")).toBeGreaterThan(0);
    });

    // Refs: one SWR fetch each.
    expect(countCallsByPrefix("/api/v1/accounts")).toBe(1);
    expect(countCallsByPrefix("/api/v1/settings/billing-periods")).toBe(1);
    // Budgets used to double-fetch on cold mount (bare mount fetch + a
    // period-scoped refetch once realPeriodStart resolved). Now a single
    // request fires after periods settle, carrying period_start.
    expect(countCallsByPrefix("/api/v1/budgets")).toBe(1);
    expect(
      vi
        .mocked(apiFetch)
        .mock.calls.map((c) => c[0] as string)
        .filter((u) => u.startsWith("/api/v1/budgets"))
        .every((u) => u.includes("period_start=2026-05-01")),
    ).toBe(true);
    // Period-scoped loaders must not re-fire after the settings aux load
    // commits (billingCycleDay / period fallback are render-stable).
    expect(countCallsByPrefix("/api/v1/transactions?limit=10")).toBe(1);
    // ⚠ INVERTED by TBD-221: this line read `.toBe(1)` for the `limit=200`
    // period snapshot. Deleting that fetch is how the endpoint's 200-row cap
    // stops affecting correctness, so the assertion now pins its ABSENCE.
    // It also guards the cheap regression the swap could have introduced: the
    // rollup window arriving (null -> known) must not re-fire an identical
    // unfiltered page query, which is why the URL tail is a plain string
    // compared by value rather than a fresh object each render.
    expect(countCallsByPrefix("/api/v1/transactions?limit=200")).toBe(0);
    expect(countCallsByPrefix("/api/v1/forecast?period_start=")).toBe(1);
  });
});

describe("DashboardDataProvider — period selection survives refs revalidation", () => {
  const NEW_CURRENT = { id: 4, start_date: "2026-06-01", end_date: null };
  const CLOSED_MAY = { id: 2, start_date: "2026-05-01", end_date: "2026-05-31" };

  it("keeps the user's selected period when a post-write revalidation returns the same list", async () => {
    vi.mocked(apiFetch).mockImplementation(makeApiFetchHandler() as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );

    // Navigate to the past period (index 1 of [CURRENT, PAST]).
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01"),
    );

    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });

    // The post-write refresh revalidates billing periods…
    await waitFor(() =>
      expect(
        countCallsByPrefix("/api/v1/settings/billing-periods"),
      ).toBeGreaterThan(1),
    );
    // …flush the resolution…
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    // …and the selection stays put. (The legacy imperative loadRefs reset
    // periodIdx to the current period on every post-write refresh.)
    expect(screen.getByTestId("period-idx").textContent).toBe("1");
    expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01");
    expect(screen.getByTestId("is-current").textContent).toBe("false");
  });

  it("re-maps the selected period by identity when the list shifts after revalidation", async () => {
    // Start with [CURRENT(05-01, open), PAST(04-01)]; after the write a new
    // period opened, so the list becomes [NEW(06-01, open), MAY(closed),
    // PAST(04-01)] and every index shifts by one.
    let servedPeriods: unknown = PERIODS;
    const base = makeApiFetchHandler();
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url.startsWith("/api/v1/settings/billing-periods")) {
        return servedPeriods;
      }
      return base(url);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );

    // Navigate to PAST (04-01), currently index 1.
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01"),
    );

    servedPeriods = [NEW_CURRENT, CLOSED_MAY, PAST_PERIOD];
    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });

    // The selection follows the period's IDENTITY to its new index (2) —
    // the user stays on April even though the list re-ordered around it.
    await waitFor(() =>
      expect(screen.getByTestId("period-idx").textContent).toBe("2"),
    );
    expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01");
    expect(screen.getByTestId("is-current").textContent).toBe("false");

    // Flush trailing effect-driven fetches, then verify the period-scoped
    // loads stayed on the SELECTED period: no request was ever issued for
    // the new current period (a transient idx flap would have fired one).
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const budgetCalls = vi
      .mocked(apiFetch)
      .mock.calls.map((c) => c[0] as string)
      .filter((u) => u.startsWith("/api/v1/budgets"));
    expect(budgetCalls.some((u) => u.includes("period_start=2026-04-01"))).toBe(
      true,
    );
    expect(
      budgetCalls.every((u) => !u.includes("period_start=2026-06-01")),
    ).toBe(true);
  });

  it("follows the new current period after revalidation when the user never navigated", async () => {
    let servedPeriods: unknown = PERIODS;
    const base = makeApiFetchHandler();
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url.startsWith("/api/v1/settings/billing-periods")) {
        return servedPeriods;
      }
      return base(url);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-05-01"),
    );

    servedPeriods = [NEW_CURRENT, CLOSED_MAY, PAST_PERIOD];
    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });

    // No explicit navigation → the default tracks the (new) open period.
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-06-01"),
    );
    expect(screen.getByTestId("is-current").textContent).toBe("true");
  });

  it("jumpToCurrentPeriod restores follow-current: a later rollover tracks the NEW current period", async () => {
    let servedPeriods: unknown = PERIODS;
    const base = makeApiFetchHandler();
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url.startsWith("/api/v1/settings/billing-periods")) {
        return servedPeriods;
      }
      return base(url);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );

    // Navigate away, then come back with "Today".
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01"),
    );
    act(() => {
      screen.getByTestId("jump-to-current").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );

    // Month rollover: a new period opens. The jump must NOT have pinned the
    // user to 05-01's identity — the dashboard follows the new current.
    servedPeriods = [NEW_CURRENT, CLOSED_MAY, PAST_PERIOD];
    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });

    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-06-01"),
    );
    expect(screen.getByTestId("is-current").textContent).toBe("true");
  });

  it("falls back to the CURRENT open period (not index 0) when the selected period disappears, and never resurrects it", async () => {
    let servedPeriods: unknown = PERIODS; // [CURRENT(05-01, open), PAST(04-01)]
    const base = makeApiFetchHandler();
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url.startsWith("/api/v1/settings/billing-periods")) {
        return servedPeriods;
      }
      return base(url);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("is-current").textContent).toBe("true"),
    );

    // Select PAST (04-01).
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01"),
    );

    // The selected period vanishes. The new list is deliberately ordered
    // with the open period at a NON-zero index: an index-0 fallback (instead
    // of the current-open fallback) would land on the future period.
    servedPeriods = [FUTURE_PERIOD, CURRENT_PERIOD];
    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });

    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-05-01"),
    );
    expect(screen.getByTestId("period-idx").textContent).toBe("1");
    expect(screen.getByTestId("is-current").textContent).toBe("true");
    expect(screen.getByTestId("is-future").textContent).toBe("false");

    // Resurrection guard: the old selection's start_date reappears in a
    // later revalidation — the dashboard must stay on current, because the
    // stale pin was cleared when the fallback engaged.
    servedPeriods = [FUTURE_PERIOD, CURRENT_PERIOD, PAST_PERIOD];
    const periodsCallsBefore = countCallsByPrefix(
      "/api/v1/settings/billing-periods",
    );
    act(() => {
      window.dispatchEvent(new Event("pfv:transaction-added"));
    });
    await waitFor(() =>
      expect(
        countCallsByPrefix("/api/v1/settings/billing-periods"),
      ).toBeGreaterThan(periodsCallsBefore),
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByTestId("month-from").textContent).toBe("2026-05-01");
    expect(screen.getByTestId("is-current").textContent).toBe("true");
  });

  it("onToggleTransactionStatus preserves the selected period (the other legacy loadRefs reset site)", async () => {
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 1 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("sorted-visible-count").textContent).toBe("1"),
    );

    // Navigate to the past period; the period-scoped refetch repopulates
    // the visible row for it (same mock payload).
    act(() => {
      screen.getByTestId("set-period-idx-1").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("sorted-visible-count").textContent).toBe("1"),
    );

    const refsBefore = countCallsByPrefix("/api/v1/accounts");
    act(() => {
      screen.getByTestId("toggle-status").click();
    });

    // Wait for the refs step of the toggle cascade (accounts revalidation)…
    await waitFor(() =>
      expect(countCallsByPrefix("/api/v1/accounts")).toBeGreaterThan(
        refsBefore,
      ),
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // …the user stays on the period they were viewing.
    expect(screen.getByTestId("period-idx").textContent).toBe("1");
    expect(screen.getByTestId("month-from").textContent).toBe("2026-04-01");
  });
});

describe("DashboardDataProvider — stalled billing-periods fallback", () => {
  it("renders after the 10s bound when the periods request never settles", async () => {
    vi.useFakeTimers();
    try {
      const base = makeApiFetchHandler();
      vi.mocked(apiFetch).mockImplementation(((url: string) => {
        if (url.startsWith("/api/v1/settings/billing-periods")) {
          // Neither resolves nor rejects — a stalled connection.
          return new Promise(() => {});
        }
        return base(url);
      }) as never);

      renderProvider();

      // Accounts + aux settle, but periods never do → still loading.
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(screen.getByTestId("loading").textContent).toBe("true");

      await act(async () => {
        vi.advanceTimersByTime(10001);
      });
      await act(async () => {
        await Promise.resolve();
      });

      // The bounded fallback unblocks the page rather than stranding it on
      // the skeleton; the single-period settings fallback still provides a
      // real period, so period-scoped tiles keep working.
      expect(screen.getByTestId("loading").textContent).toBe("false");
      const budgetCalls = vi
        .mocked(apiFetch)
        .mock.calls.map((c) => c[0] as string)
        .filter((u) => u.startsWith("/api/v1/budgets"));
      expect(budgetCalls).toHaveLength(1);
      // …and the budgets request carries the settings-fallback period.
      expect(budgetCalls[0]).toContain("period_start=2026-05-01");
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders after the bound when the ACCOUNTS and settings-aux requests never settle (all legs covered)", async () => {
    vi.useFakeTimers();
    try {
      const base = makeApiFetchHandler();
      vi.mocked(apiFetch).mockImplementation(((url: string) => {
        // Stall the accounts SWR leg AND the imperative aux leg — the bound
        // must cover every loading leg, not just billing periods.
        if (url.startsWith("/api/v1/accounts")) return new Promise(() => {});
        if (url.startsWith("/api/v1/settings/billing-cycle")) {
          return new Promise(() => {});
        }
        return base(url);
      }) as never);

      renderProvider();

      // Periods settle, but accounts + aux never do → still loading.
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(screen.getByTestId("loading").textContent).toBe("true");

      await act(async () => {
        vi.advanceTimersByTime(10001);
      });
      await act(async () => {
        await Promise.resolve();
      });

      // The page renders with what it has: periods drive the tiles, the
      // accounts strip shows its empty state.
      expect(screen.getByTestId("loading").textContent).toBe("false");
      expect(screen.getByTestId("accounts-count").textContent).toBe("0");
      expect(screen.getByTestId("month-from").textContent).toBe("2026-05-01");
    } finally {
      vi.useRealTimers();
    }
  });
});

// ── TBD-268: the provider must not hide rows the server already collapsed ────

describe("DashboardDataProvider — transfer collapse (TBD-268)", () => {
  it("F9d: visibleTxs keeps a transfer leg whose id exceeds its partner's", async () => {
    // The collapse now happens server-side, BEFORE the limit. The provider
    // therefore receives one leg per pair — and that leg is NOT always the
    // lower-id one: when a filter or page boundary excluded the partner, the
    // surviving leg is whichever matched. Re-applying the old
    // `id > linked_transaction_id` hide here drops it, re-creating TBD-268 one
    // layer down.
    const survivor = {
      ...TX_EXPENSE,
      id: 99,
      description: "Transfer in",
      type: "income" as const,
      account_name: "Savings",
      linked_transaction_id: 98, // partner NOT in the page, and LOWER
      linked_account_name: "Checking",
    };
    vi.mocked(apiFetch).mockImplementation(
      makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE, survivor], total: 2 },
      }) as never,
    );

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("tx-count").textContent).toBe("2"),
    );
    // Both rows must render. A restored client hide yields 1.
    await waitFor(() =>
      expect(screen.getByTestId("sorted-visible-count").textContent).toBe("2"),
    );
  });

  it("F9e: the unfiltered page fetch opts in; the pending fetch does not", async () => {
    const urls: string[] = [];
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url.startsWith("/api/v1/transactions")) urls.push(url);
      return makeApiFetchHandler({
        transactions: { items: [TX_EXPENSE], total: 1 },
      })(url);
    }) as never);

    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    await waitFor(() => {
      // TBD-221 deleted the limit=200 snapshot that used to be asserted here
      // alongside the page fetch. The UNFILTERED page still collapses; the
      // drilldown deliberately does not (reportable=true is a strict superset
      // of collapse_transfers, and sending both contradicts itself).
      expect(urls.some((u) => u.includes("offset=0") && u.includes("collapse_transfers=true"))).toBe(true);
    });
    // The all-time pending list goes through fetchAll, which this file mocks
    // at the module boundary — so it never reaches `apiFetch`, and asserting
    // "apiFetch saw no pending URL" was true by MOCK CONSTRUCTION and could
    // never fail (proved: adding collapse_transfers=true inside fetchAll left
    // it green). Assert on the URL the provider actually hands fetchAll, with
    // a non-vacuity guard that it was handed one at all.
    //
    // Complementary coverage: this fence watches the provider's call site;
    // accounts-pending-visibility F4 drives the REAL fetchAll and therefore
    // also covers the flag being added inside lib/pagination.ts.
    const pendingCalls = vi
      .mocked(pagination.fetchAll)
      .mock.calls.map((c) => String(c[0]))
      .filter((u) => u.includes("status=pending"));
    expect(pendingCalls.length).toBeGreaterThan(0);
    pendingCalls.forEach((u) => expect(u).not.toContain("collapse_transfers"));
  });
});
