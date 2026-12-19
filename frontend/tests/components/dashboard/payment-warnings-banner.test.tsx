/**
 * TBD-851 — the payment-warnings banner on the dashboard.
 *
 * Three clauses: it renders one line per warning with the right action per
 * kind; "Link as transfer" posts the existing pair endpoint's exact body and
 * refetches; and it renders nothing on an empty list — which is also the
 * state the provider keeps when /forecast/payment-warnings 404s (Forecast
 * gated off).
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

import PaymentWarningsBanner from "@/components/dashboard/PaymentWarningsBanner";
import { useDashboard, type PaymentWarning } from "@/components/dashboard/DashboardDataProvider";
import { apiFetch } from "@/lib/api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/components/dashboard/DashboardDataProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/dashboard/DashboardDataProvider")
  >("@/components/dashboard/DashboardDataProvider");
  return { ...actual, useDashboard: vi.fn() };
});

vi.mock("@/lib/hooks/use-org-currency", async () => {
  const actual = await vi.importActual<
    typeof import("@/lib/hooks/use-org-currency")
  >("@/lib/hooks/use-org-currency");
  return { ...actual, useMoney: vi.fn(() => (v: string) => `€${v}`) };
});

const PAIR: PaymentWarning = {
  kind: "unpaired_card_payment",
  amount: "250.00",
  date: "2026-05-10",
  description: "Card payment",
  account_name: "Visa",
  expense_id: 11,
  income_id: 22,
  transaction_id: null,
  recurring_id: null,
};

const CATEGORIZED: PaymentWarning = {
  kind: "transfer_category_counted",
  amount: "80.00",
  date: "2026-05-11",
  description: "Card payment",
  account_name: "Main",
  expense_id: null,
  income_id: null,
  transaction_id: 33,
  recurring_id: null,
};

const TEMPLATE: PaymentWarning = {
  kind: "recurring_not_transfer",
  amount: "300.00",
  date: null,
  description: "Card payment",
  account_name: "Main",
  expense_id: null,
  income_id: null,
  transaction_id: null,
  recurring_id: 44,
};

function setWarnings(warnings: PaymentWarning[], refresh = vi.fn()) {
  vi.mocked(useDashboard).mockReturnValue({
    paymentWarnings: warnings,
    refresh,
  } as never);
  return refresh;
}

beforeEach(() => {
  vi.mocked(apiFetch).mockReset();
  vi.mocked(useDashboard).mockReset();
});

describe("PaymentWarningsBanner", () => {
  it("renders one line per warning with the right action per kind", () => {
    setWarnings([PAIR, CATEGORIZED, TEMPLATE]);
    render(<PaymentWarningsBanner />);

    expect(screen.getByText(/counted as spending on top/)).toBeInTheDocument();
    expect(screen.getByText(/unlinked/)).toBeInTheDocument();
    expect(screen.getByText(/every generated charge counts twice/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /link as transfer/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /open the transaction/i }),
    ).toHaveAttribute("href", "/transactions?transaction_id=33");
    expect(
      screen.getByRole("link", { name: /open the template/i }),
    ).toHaveAttribute("href", "/recurring?recurring_id=44");
  });

  it("posts the pair body and refetches on Link as transfer", async () => {
    const refresh = setWarnings([PAIR], vi.fn().mockResolvedValue(undefined));
    vi.mocked(apiFetch).mockResolvedValue([] as never);
    render(<PaymentWarningsBanner />);

    fireEvent.click(screen.getByRole("button", { name: /link as transfer/i }));

    await waitFor(() => {
      expect(apiFetch).toHaveBeenCalledWith("/api/v1/transactions/pair", {
        method: "POST",
        body: JSON.stringify({ expense_id: 11, income_id: 22 }),
      });
    });
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it("renders nothing on an empty list", () => {
    setWarnings([]);
    const { container } = render(<PaymentWarningsBanner />);
    expect(container).toBeEmptyDOMElement();
  });
});
