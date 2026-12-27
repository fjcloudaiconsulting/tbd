/**
 * Tests for the new /plans/compare page (TBD-871): two or three plans,
 * each projected alone by GET /api/v1/scenarios/projection/compare.
 *
 * Checks:
 * - Picker renders one checkbox per plan row (``currency`` set);
 *   legacy scenarios (``currency`` null) are excluded.
 * - Status shows as text (Draft / Active / Finished).
 * - Compare is disabled below 2 selections; the picker caps at 3.
 * - Compare calls the projection compare endpoint with plan_id params.
 * - A 404 from the endpoint shows the feature-unavailable state.
 */
import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import ComparePlansPage from "@/app/plans/compare/page";
import { useAuth } from "@/components/auth/AuthProvider";
import { ApiResponseError, apiFetch } from "@/lib/api";

const replaceMock = vi.fn();
const pushMock = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, replace: replaceMock }),
  usePathname: () => "/plans/compare",
}));

vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="app-shell">{children}</div>
  ),
}));

vi.mock("@/components/auth/AuthProvider", () => ({
  useAuth: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual =
    await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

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

const USER = {
  id: 1,
  username: "alice",
  email: "alice@acme.io",
  first_name: null,
  last_name: null,
  phone: null,
  avatar_url: null,
  email_verified: true,
  role: "owner" as const,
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

function planRow(id: number, name: string, status: "draft" | "active" | "finished") {
  return {
    id,
    user_id: 1,
    name,
    status,
    currency: "EUR",
    monthly_budget: null,
    birth_year: null,
    return_pct: "0",
    inflation_pct: "0",
    funding_account_id: null,
  };
}

// Rows 1-4 are plans; row 5 is a legacy scenario and must not appear.
const PLANS = [
  planRow(1, "House fund", "active"),
  planRow(2, "Trip to Japan", "draft"),
  planRow(3, "Retire at 60", "active"),
  planRow(4, "Old car fund", "finished"),
  { id: 5, name: "Legacy scenario", scenario_type: "trip", horizon_months: 24, currency: null },
];

function makeComparison(planId: number) {
  return {
    plan_id: planId,
    projection: {
      currency: "EUR",
      actual: [
        ["2026-06-30", "4000.00"],
        ["2026-07-31", "4100.00"],
      ] as [string, string][],
      with_plans: [
        ["2026-06-30", "3900.00"],
        ["2026-07-31", "3950.00"],
      ] as [string, string][],
      goal_accounts: {},
      months: [
        { month: "2026-06-01", free_pool_net: "0", surplus_ex_plans: "500.00", allocated: "100.00", under_over: "400.00", annualised: "4800.00" },
        { month: "2026-07-01", free_pool_net: "0", surplus_ex_plans: "500.00", allocated: "100.00", under_over: "400.00", annualised: "4800.00" },
      ],
      overlays: [],
      over_funded: [],
      lifetime: null,
    },
  };
}

const COMPARE_URL = (ids: number[]) =>
  "/api/v1/scenarios/projection/compare?" +
  ids.map((id) => `plan_id=${id}`).join("&");

describe("/plans/compare page", () => {
  const apiFetchMock = vi.mocked(apiFetch);
  const useAuthMock = vi.mocked(useAuth);

  beforeEach(() => {
    apiFetchMock.mockReset();
    replaceMock.mockReset();
    pushMock.mockReset();
  });

  function setUser(features: { plans: boolean; reports: boolean } = { plans: true, reports: false }) {
    useAuthMock.mockReturnValue({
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

  function mockPlans(rows: unknown[] = PLANS) {
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") return Promise.resolve(rows);
      return Promise.resolve(undefined);
    }) as never);
  }

  it("renders one checkbox per plan with its status as text, and excludes legacy rows", async () => {
    setUser();
    mockPlans();
    render(<ComparePlansPage />);
    await waitFor(() => {
      expect(screen.getByTestId("compare-plan-checkbox-1")).toBeInTheDocument();
      expect(screen.getByTestId("compare-plan-checkbox-2")).toBeInTheDocument();
      expect(screen.getByTestId("compare-plan-checkbox-3")).toBeInTheDocument();
      expect(screen.getByTestId("compare-plan-checkbox-4")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("compare-plan-checkbox-5")).not.toBeInTheDocument();
    expect(screen.getByText("House fund").textContent).toContain("Active");
    expect(screen.getByText("Trip to Japan").textContent).toContain("Draft");
    expect(screen.getByText("Old car fund").textContent).toContain("Finished");
  });

  it("keeps Compare disabled until two plans are picked, and caps at 3", async () => {
    setUser();
    mockPlans();
    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");

    const run = screen.getByTestId("compare-run") as HTMLButtonElement;
    expect(run.disabled).toBe(true);
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    expect(run.disabled).toBe(true);
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    expect(run.disabled).toBe(false);

    fireEvent.click(screen.getByTestId("compare-plan-checkbox-3"));
    const fourth = screen.getByTestId("compare-plan-checkbox-4") as HTMLInputElement;
    expect(fourth.disabled).toBe(true);
  });

  it("calls the projection compare endpoint and renders the results", async () => {
    setUser();
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") return Promise.resolve(PLANS);
      if (url === COMPARE_URL([1, 2])) {
        return Promise.resolve([makeComparison(1), makeComparison(2)]);
      }
      return Promise.resolve(undefined);
    }) as never);

    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByTestId("compare-results");
    expect(apiFetchMock).toHaveBeenCalledWith(COMPARE_URL([1, 2]));
    expect(screen.getByTestId("plan-compare-view-row-1")).toBeInTheDocument();
    expect(screen.getByTestId("plan-compare-view-row-2")).toBeInTheDocument();
  });

  it("ignores a compare response that lands after the selection changed", async () => {
    setUser();
    let resolveCompare!: (v: unknown) => void;
    const comparePromise = new Promise((r) => {
      resolveCompare = r;
    });
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") return Promise.resolve(PLANS);
      if (url === COMPARE_URL([1, 2])) return comparePromise;
      return Promise.resolve(undefined);
    }) as never);

    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    fireEvent.click(screen.getByTestId("compare-run"));
    // Untick before the response arrives: the stale result must be dropped.
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    await act(async () => {
      resolveCompare([makeComparison(1), makeComparison(2)]);
      await comparePromise;
    });
    expect(screen.queryByTestId("compare-results")).toBeNull();
    // Ticking it again must leave Compare usable without a reload.
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    expect(screen.getByTestId("compare-run")).toBeEnabled();
  });

  it("shows the empty state linking to /plans when fewer than two plans exist", async () => {
    setUser();
    mockPlans([planRow(1, "Only plan", "draft")]);
    render(<ComparePlansPage />);
    await screen.findByTestId("compare-picker");
    expect(screen.getByText(/at least two plans/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /open plans/i })).toHaveAttribute("href", "/plans");
    expect((screen.getByTestId("compare-run") as HTMLButtonElement).disabled).toBe(true);
  });

  it("a 404 from the projection endpoint plus a 404 list reload shows the unavailable state", async () => {
    setUser();
    let listCalls = 0;
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") {
        listCalls += 1;
        // The reload after the compare 404 fails the same way: gate closed.
        if (listCalls > 1) return Promise.reject(new ApiResponseError(404, "not found"));
        return Promise.resolve(PLANS);
      }
      if (url.startsWith("/api/v1/scenarios/projection/compare")) {
        return Promise.reject(new ApiResponseError(404, "not found"));
      }
      return Promise.resolve(undefined);
    }) as never);

    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByTestId("plans-feature-unavailable");
    expect(screen.getByText(/This feature is currently unavailable/i)).toBeInTheDocument();
  });

  it("a 404 with a working list reload means a selected plan was deleted", async () => {
    setUser();
    let listCalls = 0;
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") {
        listCalls += 1;
        // The reload no longer contains plan 2: it was deleted meanwhile.
        return Promise.resolve(listCalls === 1 ? PLANS : PLANS.filter((p) => p.id !== 2));
      }
      if (url.startsWith("/api/v1/scenarios/projection/compare")) {
        return Promise.reject(new ApiResponseError(404, "not found"));
      }
      return Promise.resolve(undefined);
    }) as never);

    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByText(/no longer exists\. Pick again\./i);
    expect(screen.queryByTestId("plans-feature-unavailable")).not.toBeInTheDocument();
    // The deleted plan left the picker and the selection.
    await waitFor(() => {
      expect(screen.queryByTestId("compare-plan-checkbox-2")).not.toBeInTheDocument();
    });
    expect(
      (screen.getByTestId("compare-plan-checkbox-1") as HTMLInputElement).checked,
    ).toBe(true);
  });

  it("changing the selection clears the previous results", async () => {
    setUser();
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") return Promise.resolve(PLANS);
      if (url === COMPARE_URL([1, 2])) {
        return Promise.resolve([makeComparison(1), makeComparison(2)]);
      }
      return Promise.resolve(undefined);
    }) as never);

    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    fireEvent.click(screen.getByTestId("compare-run"));
    await screen.findByTestId("compare-results");

    // Unticking a plan clears the chart rather than showing it stale.
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    await waitFor(() => {
      expect(screen.queryByTestId("compare-results")).not.toBeInTheDocument();
    });
  });

  it("navigates back to /plans and opens a plan via /plans?open=<id>", async () => {
    setUser();
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/scenarios") return Promise.resolve(PLANS);
      if (url === COMPARE_URL([1, 2])) {
        return Promise.resolve([makeComparison(1), makeComparison(2)]);
      }
      return Promise.resolve(undefined);
    }) as never);

    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-back"));
    expect(pushMock).toHaveBeenCalledWith("/plans");

    fireEvent.click(screen.getByTestId("compare-plan-checkbox-1"));
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    fireEvent.click(screen.getByTestId("compare-run"));
    await screen.findByTestId("plan-compare-view-open-1");
    fireEvent.click(screen.getByTestId("plan-compare-view-open-1"));
    expect(pushMock).toHaveBeenCalledWith("/plans?open=1");
  });

  // ── Feature gate: features.plans === false ──────────────────────────────

  it("renders the feature-unavailable empty state when features.plans is false", async () => {
    setUser({ plans: false, reports: false });
    render(<ComparePlansPage />);

    const empty = await screen.findByTestId("plans-feature-unavailable");
    expect(empty).toBeInTheDocument();
    expect(screen.getByText(/This feature is currently unavailable/i)).toBeInTheDocument();
  });

  it("does not call /api/v1/scenarios when features.plans is false", async () => {
    setUser({ plans: false, reports: false });
    render(<ComparePlansPage />);

    await screen.findByTestId("plans-feature-unavailable");
    expect(apiFetchMock).not.toHaveBeenCalledWith("/api/v1/scenarios");
  });
});
