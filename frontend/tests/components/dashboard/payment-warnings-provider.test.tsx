/**
 * TBD-851 — provider half of the payment-warnings banner.
 *
 * `/api/v1/forecast/payment-warnings` shares the Feature.FORECAST handler
 * gate, so with Forecast off it 404s. The loader carries the same skip as
 * `loadForecastProjection` and a silent catch: the list stays empty and no
 * error state exists — the banner renders nothing.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen, waitFor } from "@testing-library/react";

import { renderWithSWR } from "@/tests/utils/render-with-swr";
import {
  DashboardDataProvider,
  useDashboard,
} from "@/components/dashboard/DashboardDataProvider";
import { useAuth } from "@/components/auth/AuthProvider";
import { apiFetch } from "@/lib/api";
import * as pagination from "@/lib/pagination";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/lib/pagination", async () => {
  const actual = await vi.importActual<typeof import("@/lib/pagination")>(
    "@/lib/pagination",
  );
  return { ...actual, fetchAll: vi.fn() };
});

vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/auth/AuthProvider")
  >("@/components/auth/AuthProvider");
  return { ...actual, useAuth: vi.fn() };
});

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

const CURRENT_PERIOD = { id: 2, start_date: "2026-05-01", end_date: null };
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

function handler() {
  return async (url: string) => {
    if (url.startsWith("/api/v1/accounts")) return [ACCT];
    if (url.startsWith("/api/v1/settings/billing-periods")) return [CURRENT_PERIOD];
    if (url.startsWith("/api/v1/settings/billing-period")) return CURRENT_PERIOD;
    if (url.startsWith("/api/v1/settings/billing-cycle"))
      return { billing_cycle_day: 1 };
    if (url.startsWith("/api/v1/forecast/payment-warnings"))
      return { warnings: [{ kind: "unpaired_card_payment", amount: "10.00" }] };
    if (url.startsWith("/api/v1/forecast")) return null;
    if (url.startsWith("/api/v1/transactions")) return { items: [], total: 0 };
    if (url.startsWith("/api/v1/budgets")) return [];
    return null;
  };
}

function Consumer() {
  const ctx = useDashboard();
  return (
    <div>
      <span data-testid="loading">{String(ctx.loading)}</span>
      <span data-testid="warnings">{ctx.paymentWarnings.length}</span>
    </div>
  );
}

function setAuth(features: Record<string, boolean> | undefined) {
  vi.mocked(useAuth).mockReturnValue({
    user: { billing_cycle_day: 1 },
    loading: false,
    features,
  } as never);
}

beforeEach(() => {
  window.localStorage.clear();
  vi.mocked(apiFetch).mockReset();
  vi.mocked(pagination.fetchAll).mockReset();
  vi.mocked(pagination.fetchAll).mockResolvedValue([]);
  vi.mocked(apiFetch).mockImplementation(handler() as never);
});

describe("DashboardDataProvider — payment warnings (TBD-851)", () => {
  it("loads warnings when forecast is on", async () => {
    setAuth({ forecast: true });
    renderWithSWR(
      <DashboardDataProvider>
        <Consumer />
      </DashboardDataProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("warnings").textContent).toBe("1"),
    );
  });

  it("never requests payment-warnings when forecast is off", async () => {
    setAuth({ forecast: false, budgets: true });
    renderWithSWR(
      <DashboardDataProvider>
        <Consumer />
      </DashboardDataProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    const calls = vi.mocked(apiFetch).mock.calls.map((c) => String(c[0]));
    expect(
      calls.filter((u) => u.startsWith("/api/v1/forecast/payment-warnings")),
    ).toEqual([]);
    expect(screen.getByTestId("warnings").textContent).toBe("0");
  });

  it("a 404/error on the endpoint keeps the empty list, no error state", async () => {
    setAuth({ forecast: true });
    const base = handler();
    vi.mocked(apiFetch).mockImplementation((async (url: string) => {
      if (url.startsWith("/api/v1/forecast/payment-warnings")) {
        throw new Error("404");
      }
      return base(url);
    }) as never);
    renderWithSWR(
      <DashboardDataProvider>
        <Consumer />
      </DashboardDataProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("loading").textContent).toBe("false"),
    );
    expect(screen.getByTestId("warnings").textContent).toBe("0");
  });
});
