import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import "@/app/budgets/BudgetOverviewChart"; // Warm the lazy chart before test timeouts start.
import BudgetsPage from "@/app/budgets/page";
import { useAuth } from "@/components/auth/AuthProvider";
import { apiFetch } from "@/lib/api";
import { useAiStatus } from "@/lib/hooks/use-ai-status";
import { renderChartsWithReducedMotion } from "@/tests/utils/recharts";

vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="app-shell">{children}</div>
  ),
}));

vi.mock("@/components/auth/AuthProvider", () => ({
  useAuth: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/lib/hooks/use-ai-status", () => ({
  useAiStatus: vi.fn(),
}));

const push = vi.hoisted(() => vi.fn());

vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push, replace: vi.fn() }),
  usePathname: () => "/budgets",
  useSearchParams: () => ({ get: () => null }),
}));

const USER = {
  id: 1,
  username: "u",
  email: "u@x.io",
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
  allow_manual_balance_adjustment: false,
};

const PERIOD_OPEN = { id: 1, start_date: "2026-05-01", end_date: null };

const BUDGET = {
  id: 1,
  category_id: 10,
  category_name: "Groceries",
  amount: "500",
  spent: "200",
  percent_used: 40,
};

function setupAuth() {
  vi.mocked(useAuth).mockReturnValue({
    user: { ...USER } as never,
    loading: false,
    needsSetup: false,
    login: vi.fn(),
    register: vi.fn(),
    logout: vi.fn(),
    refreshMe: vi.fn(),
  } as never);
}

function setupApiFetch(budgets: unknown[] = [BUDGET]) {
  vi.mocked(apiFetch).mockImplementation(async (url: string) => {
    if (url.startsWith("/api/v1/categories")) return [] as never;
    if (url.startsWith("/api/v1/settings/billing-periods")) return [PERIOD_OPEN] as never;
    if (url.startsWith("/api/v1/budgets")) return budgets as never;
    return null as never;
  });
}

beforeEach(() => {
  vi.mocked(apiFetch).mockReset();
  vi.mocked(useAiStatus).mockReset();
  vi.mocked(useAiStatus).mockReturnValue({
    categorize: { entitled: false, configured: false },
    forecast: { entitled: false, configured: false },
    budget: { entitled: false, configured: false },
  });
  setupAuth();
});

renderChartsWithReducedMotion();

async function renderBudgets() {
  const page = render(<BudgetsPage />);
  await act(async () => {}); // Flush the mocked API responses.
  await act(() => vi.dynamicImportSettled());
  return page;
}

describe("Budgets page — proportional layout", () => {
  it("WITH budgets: Budget Overview card is in an xl:col-span-3 ancestor, Details card in xl:col-span-2 ancestor", async () => {
    setupApiFetch([BUDGET]);
    await renderBudgets();

    const overviewHeading = screen.getByText("Budget Overview");
    expect(overviewHeading.closest('[class*="xl:col-span-3"]')).not.toBeNull();

    const detailsHeading = screen.getByText("Details");
    expect(detailsHeading.closest('[class*="xl:col-span-2"]')).not.toBeNull();
  });

  it("EMPTY (no budgets): Details card is in an xl:col-span-5 ancestor, Budget Overview chart is absent", async () => {
    setupApiFetch([]);
    await renderBudgets();

    const detailsHeading = screen.getByText("Details");
    expect(detailsHeading.closest('[class*="xl:col-span-5"]')).not.toBeNull();

    expect(screen.queryByText("Budget Overview")).toBeNull();
  });

  it("a Budget Overview bar links to its transactions by category_id, not by name", async () => {
    // FENCE (TBD-464). Kills: linking by `?category=<name>`. Names are not
    // unique, so a name link can open the wrong category. Budgets are
    // master-only and their spend includes subs, so the default subtree
    // match is right and no category_match is sent.
    push.mockReset();
    setupApiFetch([BUDGET]);
    const { container } = await renderBudgets();

    const bar = container.querySelector(".recharts-bar .recharts-bar-rectangle");
    expect(bar).not.toBeNull();
    fireEvent.click(bar!);

    expect(push).toHaveBeenCalledWith("/transactions?category_id=10");
  });
});
