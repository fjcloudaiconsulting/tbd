/**
 * Tests for the /plans/compare page (TBD-871, TBD-932): two or three plans,
 * each from GET /api/v1/scenarios/{id}/purchase-schedule.
 *
 * Checks:
 * - Picker renders one checkbox per draft or active plan (``currency``
 *   set); finished plans and legacy scenarios are excluded.
 * - Status shows as text (Draft / Active).
 * - Compare is disabled below 2 selections; the picker caps at 3.
 * - Compare asks for each plan's schedule once, as the Plans screen does.
 * - 404, 409 and 429 from the schedule each say what to do.
 */
import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import ComparePlansPage from "@/app/plans/compare/page";
import { useAuth } from "@/components/auth/AuthProvider";
import { ApiResponseError, apiFetch } from "@/lib/api";
import { planSchedule } from "@/tests/utils/purchase-schedule";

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

// Row 4 is finished and row 5 a legacy scenario: neither may appear.
const PLANS = [
  planRow(1, "House fund", "active"),
  planRow(2, "Trip to Japan", "draft"),
  planRow(3, "Retire at 60", "active"),
  planRow(4, "Old car fund", "finished"),
  planRow(6, "New roof", "draft"),
  { id: 5, name: "Legacy scenario", scenario_type: "trip", horizon_months: 24, currency: null },
];

const scheduleUrl = (id: number) => `/api/v1/scenarios/${id}/purchase-schedule`;

/** The list, and what each plan's schedule answers (its own by default). */
function serve(schedule: (id: number) => unknown = planSchedule, list: () => unknown = () => PLANS) {
  vi.mocked(apiFetch).mockImplementation((async (url: string) => {
    if (url === "/api/v1/scenarios") return list();
    const id = url.match(/^\/api\/v1\/scenarios\/(\d+)\/purchase-schedule$/)?.[1];
    if (id) return schedule(Number(id));
    throw new Error("Unexpected request " + url);
  }) as never);
}
const refuse = (status: number) => () => {
  throw new ApiResponseError(status, "refused");
};

async function pick(...ids: number[]) {
  await screen.findByTestId(`compare-plan-checkbox-${ids[0]}`);
  for (const id of ids) fireEvent.click(screen.getByTestId(`compare-plan-checkbox-${id}`));
}

describe("/plans/compare page", () => {
  const apiFetchMock = vi.mocked(apiFetch);
  const useAuthMock = vi.mocked(useAuth);
  const schedulesAsked = () =>
    apiFetchMock.mock.calls.map(([url]) => url).filter((url) => url !== "/api/v1/scenarios");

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

  it("offers the drafts and active plans with their status, and no finished or legacy row", async () => {
    setUser();
    serve();
    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    expect(screen.getAllByRole("checkbox").map((box) => box.id)).toEqual([
      "compare-plan-1", "compare-plan-2", "compare-plan-3", "compare-plan-6",
    ]);
    expect(screen.getByText("House fund").textContent).toContain("Active");
    expect(screen.getByText("Trip to Japan").textContent).toContain("Draft");
  });

  it("keeps Compare disabled until two plans are picked, and caps at 3", async () => {
    setUser();
    serve();
    render(<ComparePlansPage />);
    const run = screen.getByTestId("compare-run") as HTMLButtonElement;
    await pick(1);
    expect(run.disabled).toBe(true);
    await pick(2);
    expect(run.disabled).toBe(false);

    await pick(3);
    const fourth = screen.getByTestId("compare-plan-checkbox-6") as HTMLInputElement;
    expect(fourth.disabled).toBe(true);
  });

  it("asks for the schedule the Plans screen shows, once per picked plan", async () => {
    setUser();
    // A different end per plan, so a mixed-up answer shows.
    serve((id) =>
      planSchedule(id, {
        periods: planSchedule(id).periods.map((p) => ({ ...p, with_plan: `${id}000.00` })),
      }),
    );
    render(<ComparePlansPage />);
    await pick(3, 1);
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByTestId("compare-results");
    expect(schedulesAsked()).toEqual([scheduleUrl(3), scheduleUrl(1)]);
    expect(screen.getByTestId("plan-compare-view-row-1")).toHaveTextContent(/House fund.*€1,000\.00/);
    expect(screen.getByTestId("plan-compare-view-row-3")).toHaveTextContent(/Retire at 60.*€3,000\.00/);
  });

  it("ignores a compare response that lands after the selection changed", async () => {
    setUser();
    let resolveSecond!: (v: unknown) => void;
    const second = new Promise((r) => {
      resolveSecond = r;
    });
    serve((id) => (id === 2 ? second : planSchedule(id)));

    render(<ComparePlansPage />);
    await pick(1, 2);
    fireEvent.click(screen.getByTestId("compare-run"));
    // Untick before the response arrives: the stale result must be dropped.
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    await act(async () => {
      resolveSecond(planSchedule(2));
      await second;
    });
    expect(screen.queryByTestId("compare-results")).toBeNull();
    // Ticking it again must leave Compare usable without a reload.
    fireEvent.click(screen.getByTestId("compare-plan-checkbox-2"));
    expect(screen.getByTestId("compare-run")).toBeEnabled();
  });

  it("shows the empty state linking to /plans when fewer than two plans can be compared", async () => {
    setUser();
    serve(planSchedule, () => [planRow(1, "Only plan", "draft"), planRow(4, "Old car fund", "finished")]);
    render(<ComparePlansPage />);
    await waitFor(() => expect(apiFetchMock).toHaveBeenCalled());
    expect(await screen.findByText(/at least two plans that are not finished/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /open plans/i })).toHaveAttribute("href", "/plans");
    expect((screen.getByTestId("compare-run") as HTMLButtonElement).disabled).toBe(true);
  });

  it("a 404 from the schedule plus a 404 list reload shows the unavailable state", async () => {
    setUser();
    let listCalls = 0;
    // The reload after the compare 404 fails the same way: gate closed.
    serve(refuse(404), () => (++listCalls > 1 ? refuse(404)() : PLANS));

    render(<ComparePlansPage />);
    await pick(1, 2);
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByTestId("plans-feature-unavailable");
    expect(screen.getByText(/This feature is currently unavailable/i)).toBeInTheDocument();
  });

  it.each([
    ["deleted", 404, PLANS.filter((p) => p.id !== 2)],
    ["finished", 409, PLANS.map((p) => (p.id === 2 ? { ...p, status: "finished" } : p))],
  ])("a selected plan that was %s meanwhile leaves the picker", async (_, status, reloaded) => {
    setUser();
    let listCalls = 0;
    serve(
      (id) => (id === 2 ? refuse(status)() : planSchedule(id)),
      () => (++listCalls === 1 ? PLANS : reloaded),
    );

    render(<ComparePlansPage />);
    await pick(1, 2);
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByText("One of the selected plans was deleted or finished. Pick again.");
    expect(screen.queryByTestId("plans-feature-unavailable")).not.toBeInTheDocument();
    expect(screen.queryByTestId("compare-results")).not.toBeInTheDocument();
    // The plan left the picker and the selection.
    await waitFor(() => {
      expect(screen.queryByTestId("compare-plan-checkbox-2")).not.toBeInTheDocument();
    });
    expect(
      (screen.getByTestId("compare-plan-checkbox-1") as HTMLInputElement).checked,
    ).toBe(true);
    expect(screen.getByTestId("compare-run")).toBeDisabled();
  });

  it.each([
    [409, "answers", () => PLANS.filter((p) => p.id !== 2)],
    [404, "answers", () => PLANS.filter((p) => p.id !== 2)],
    [404, "says the feature is off", refuse(404)],
    [409, "fails", refuse(500)],
  ])("keeps a newer comparison when the list reload after a %i %s late", async (status, _, reloaded) => {
    setUser();
    let listCalls = 0;
    let release!: () => void;
    const held = new Promise<void>((r) => {
      release = r;
    });
    serve(
      (id) => (id === 2 ? refuse(status)() : planSchedule(id)),
      () => (++listCalls === 1 ? PLANS : held.then(reloaded)),
    );

    render(<ComparePlansPage />);
    await pick(1, 2);
    fireEvent.click(screen.getByTestId("compare-run"));
    await waitFor(() => expect(listCalls).toBe(2));
    await pick(2, 3); // 2 off, 3 on
    fireEvent.click(screen.getByTestId("compare-run"));
    await screen.findByTestId("compare-results");

    await act(async () => {
      release();
      // A macrotask: the whole reload has run by then.
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(screen.getByTestId("plan-compare-view-row-1")).toBeInTheDocument();
    expect(screen.getByTestId("plan-compare-view-row-3")).toBeInTheDocument();
    expect(screen.queryByText(/Pick again|refused|Compare failed/)).not.toBeInTheDocument();
  });

  it("asks to wait when the schedule's limit is reached, and keeps the selection", async () => {
    setUser();
    let limited = true;
    serve((id) => (limited && id === 2 ? refuse(429)() : planSchedule(id)));
    render(<ComparePlansPage />);
    await pick(1, 2);
    fireEvent.click(screen.getByTestId("compare-run"));

    await screen.findByText("Too many requests. Wait a minute and try again.");
    expect(screen.queryByTestId("compare-results")).not.toBeInTheDocument();
    limited = false;
    fireEvent.click(screen.getByTestId("compare-run"));
    await screen.findByTestId("compare-results");
    expect(screen.queryByText(/Too many requests/)).not.toBeInTheDocument();
  });

  it("changing the selection clears the previous results", async () => {
    setUser();
    serve();
    render(<ComparePlansPage />);
    await pick(1, 2);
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
    serve();
    render(<ComparePlansPage />);
    await screen.findByTestId("compare-plan-checkbox-1");
    fireEvent.click(screen.getByTestId("compare-back"));
    expect(pushMock).toHaveBeenCalledWith("/plans");

    await pick(1, 2);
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
