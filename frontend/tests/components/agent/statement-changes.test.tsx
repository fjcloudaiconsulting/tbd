import { act, render, screen, within } from "@testing-library/react";

import PreviewCard from "@/components/agent/PreviewCard";
import type { StagedAction, Wire } from "@/lib/agent/types";
import { setBalancesHidden } from "@/lib/format";

function insert(entity: string, id: string, fields: Record<string, Wire>) {
  return Object.entries(fields).map(([field, after]) => ({
    entity, id, field, before: null, after, currency: field === "amount" ? "EUR" : null,
  }));
}

const statement: StagedAction = {
  action_id: "statement", summary: "Import", context: { skipped_count: 2 },
  expires_at: "2027-01-02T12:00:00", warnings: [], requires_confirmation: true,
  changes: [
    ...insert("import_batches", "new:batch", {
      account_id: 42, row_count: 100, accepted_count: 100, created_by_user_id: 7, source_format: "ofx",
    }),
    ...Array.from({ length: 100 }, (_, i) => insert("transactions", `new:${i}`, {
      account_id: 42, category_id: i + 1, description: { untrusted: `Market <img> ${i}` },
      date: "2027-01-02", settled_date: "2027-01-02", type: "expense", amount: "12.34",
      is_imported: true, import_batch_id: "new:batch", status: "settled",
    })).flat(),
    { entity: "accounts", id: 42, field: "balance_delta", before: null, after: "-1234.00", currency: "EUR" },
  ],
};

it("shows one entry per transaction and displays the account and balance movement once", () => {
  render(<PreviewCard action={statement} tool="imports_confirm" />);
  const region = screen.getByRole("region", { name: "Statement transactions" });
  const rows = within(region).getAllByRole("listitem");
  expect(rows).toHaveLength(100);
  expect(region.querySelector("img")).toBeNull();
  for (const field of ["2027-01-02", "Market <img> 99", "expense", "category #100", "€12.34"]) {
    expect(rows[99]).toHaveTextContent(field);
  }
  expect(screen.getByText(/New OFX statement · account #42/)).toBeInTheDocument();
  expect(screen.getByText(/100 accepted · 2 skipped/)).toBeInTheDocument();
  expect(screen.getByText("−€1,234.00")).toBeInTheDocument();
});

it("masks statement amounts and blocks blind confirmation", () => {
  setBalancesHidden(true);
  try {
    render(<PreviewCard action={statement} tool="imports_confirm" />);
    expect(screen.getByTestId("preview-card")).not.toHaveTextContent(/12\.34|1,234\.00/);
    expect(screen.getByRole("button", { name: "Apply change" })).toHaveAttribute("aria-disabled", "true");
  } finally {
    act(() => setBalancesHidden(false));
  }
});

it("keeps the complete field view for unfamiliar changes", () => {
  const extra = insert("transactions", "new:0", { another_field: "must remain visible" });
  render(<PreviewCard action={{ ...statement, changes: [...statement.changes, ...extra] }} tool="imports_confirm" />);
  expect(screen.getByText("must remain visible")).toBeInTheDocument();
});
