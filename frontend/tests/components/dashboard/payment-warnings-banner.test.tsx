/**
 * TBD-851 — the payment-warnings banner on the dashboard.
 *
 * It renders one line per warning with the right action per kind; "Link as
 * transfer" first confirms — naming both rows — then posts the existing
 * pair endpoint's exact body and refetches; a failed post shows the
 * server's detail; "Dismiss" hides one warning and persists the key in
 * localStorage; and it renders nothing on an empty list — which is also
 * the state the provider keeps when /forecast/payment-warnings 404s
 * (Forecast gated off).
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";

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

const PAIR: PaymentWarning = {
  kind: "unpaired_card_payment",
  amount: "250.00",
  currency: "EUR",
  date: "2026-05-10",
  description: "Card payment",
  account_name: "Visa",
  expense_account_name: "Main",
  income_account_name: "Visa",
  expense_id: 11,
  income_id: 22,
  transaction_id: null,
  recurring_id: null,
};

const CATEGORIZED: PaymentWarning = {
  kind: "transfer_category_counted",
  amount: "80.00",
  currency: "EUR",
  date: "2026-05-11",
  description: "Card payment",
  account_name: "Main",
  expense_account_name: null,
  income_account_name: null,
  expense_id: null,
  income_id: null,
  transaction_id: 33,
  recurring_id: null,
};

const TEMPLATE: PaymentWarning = {
  kind: "recurring_not_transfer",
  amount: "300.00",
  currency: "EUR",
  date: null,
  description: "Card payment",
  account_name: "Main",
  expense_account_name: null,
  income_account_name: null,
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
  window.localStorage.clear();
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

  it("confirms, naming both rows, before posting the pair body", async () => {
    const refresh = setWarnings([PAIR], vi.fn().mockResolvedValue(undefined));
    vi.mocked(apiFetch).mockResolvedValue([] as never);
    render(<PaymentWarningsBanner />);

    fireEvent.click(screen.getByRole("button", { name: /link as transfer/i }));

    // Nothing posts before the confirm; the dialog names both rows.
    expect(apiFetch).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(/250\.00 on 2026-05-10/);
    expect(dialog).toHaveTextContent(/expense on Main/);
    expect(dialog).toHaveTextContent(/income on Visa/);

    fireEvent.click(
      within(dialog).getByRole("button", { name: /link as transfer/i }),
    );

    await waitFor(() => {
      expect(apiFetch).toHaveBeenCalledWith("/api/v1/transactions/pair", {
        method: "POST",
        body: JSON.stringify({ expense_id: 11, income_id: 22 }),
      });
    });
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it("cancelling the confirm posts nothing", () => {
    setWarnings([PAIR]);
    render(<PaymentWarningsBanner />);

    fireEvent.click(screen.getByRole("button", { name: /link as transfer/i }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /cancel/i }),
    );
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows the server's detail when linking fails", async () => {
    setWarnings([PAIR]);
    vi.mocked(apiFetch).mockRejectedValue(
      new Error("Transaction is already linked"),
    );
    render(<PaymentWarningsBanner />);

    fireEvent.click(screen.getByRole("button", { name: /link as transfer/i }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: /link as transfer/i,
      }),
    );

    await waitFor(() =>
      expect(
        screen.getByText("Transaction is already linked"),
      ).toBeInTheDocument(),
    );
  });

  it("dismisses one warning and keeps it dismissed on remount", () => {
    setWarnings([PAIR, TEMPLATE]);
    const { unmount } = render(<PaymentWarningsBanner />);
    const dismissals = screen.getAllByRole("button", { name: /dismiss/i });
    expect(dismissals).toHaveLength(2);

    fireEvent.click(dismissals[0]);
    expect(screen.queryByText(/counted as spending on top/)).not.toBeInTheDocument();
    expect(screen.getByText(/every generated charge counts twice/)).toBeInTheDocument();

    unmount();
    render(<PaymentWarningsBanner />);
    expect(screen.queryByText(/counted as spending on top/)).not.toBeInTheDocument();
    expect(screen.getByText(/every generated charge counts twice/)).toBeInTheDocument();
  });

  it("renders nothing when every warning is dismissed", () => {
    setWarnings([TEMPLATE]);
    const { container } = render(<PaymentWarningsBanner />);
    fireEvent.click(screen.getByRole("button", { name: /dismiss/i }));
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing on an empty list", () => {
    setWarnings([]);
    const { container } = render(<PaymentWarningsBanner />);
    expect(container).toBeEmptyDOMElement();
  });
});
