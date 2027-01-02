import { act, render, screen, within } from "@testing-library/react";

import PreviewCard from "@/components/agent/PreviewCard";
import type { ActionChange, StagedAction, Wire } from "@/lib/agent/types";
import { setBalancesHidden } from "@/lib/format";

function insert(entity: string, id: string, fields: Record<string, Wire>) {
  return Object.entries(fields).map(([field, after]) => ({
    entity, id, field, before: null, after, currency: field === "amount" ? "EUR" : null,
  }));
}

const makeStatement = (count: number): StagedAction => ({
  action_id: "statement", summary: "Import", context: { skipped_count: 2 },
  expires_at: "2027-01-02T12:00:00", warnings: [], requires_confirmation: true,
  changes: [
    ...insert("import_batches", "new:batch", {
      account_id: 42, row_count: count, accepted_count: count, created_by_user_id: 7, source_format: "ofx",
    }),
    ...Array.from({ length: count }, (_, i) => insert("transactions", `new:${i}`, {
      account_id: 42, category_id: i + 1, description: { untrusted: `Market <img> ${i}` },
      date: "2027-01-02", settled_date: "2027-01-02", type: "expense", amount: "12.34",
      is_imported: true, import_batch_id: "new:batch", status: "settled",
    })).flat(),
    { entity: "accounts", id: 42, field: "balance_delta", before: null, after: (-12.34 * count).toFixed(2), currency: "EUR" },
    { entity: "import_previews", id: 7, field: "user_id", before: 7, after: null },
  ],
});

const statement = makeStatement(100);

it("shows one entry per transaction and displays the account and balance movement once", () => {
  render(<PreviewCard action={statement} tool="imports_confirm" />);
  const region = screen.getByRole("region", { name: "Statement transactions" });
  const rows = within(region).getAllByRole("listitem");
  expect(rows).toHaveLength(100);
  expect(region.querySelector("img")).toBeNull();
  for (const field of ["2027-01-02", "Market <img> 99", "expense", "category #100", "€12.34"]) {
    expect(rows[99]).toHaveTextContent(field);
  }
  expect(screen.getByTestId("preview-card")).toHaveTextContent("New OFX statement · account #42");
  expect(screen.getByText(/100 accepted · 2 skipped/)).toBeInTheDocument();
  expect(screen.getByText("−€1,234.00")).toBeInTheDocument();
});

it("uses the account name and matches categories by id, falling back only for missing names", () => {
  const context = {
    ...statement.context, account_names: { "42": { untrusted: "Everyday <img>" } },
    category_names: { "100": { untrusted: "Books <img>" }, "1": { untrusted: "Groceries" } },
  };
  render(<PreviewCard action={{ ...statement, context }} tool="imports_confirm" />);
  const card = screen.getByTestId("preview-card");
  expect(card).toHaveTextContent("Everyday <img>");
  expect(card).not.toHaveTextContent(/user #/i);
  expect(card.querySelector("img")).toBeNull();
  const rows = within(card).getAllByRole("listitem");
  expect(rows[0]).toHaveTextContent("Groceries");
  expect(rows[1]).toHaveTextContent("category #2");
  expect(rows[99]).toHaveTextContent("Books <img>");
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

const single = makeStatement(1);
const { changes } = single;
const balance = changes.find((c) => c.field === "balance_delta")!;
const deletion = changes.find((c) => c.entity === "import_previews")!;
const edit = (field: string, patch: Partial<ActionChange>) =>
  changes.map((c) => c.field === field ? { ...c, ...patch } : c);

it.each([
  ["a repeated amount", [...changes, ...insert("transactions", "new:0", { amount: "20.00" })]],
  ["two balance movements", [...changes, { ...balance, id: 43 }]],
  ["an existing transaction", changes.map((c) => c.entity === "transactions" ? { ...c, id: 8, before: c.after } : c)],
  ["a second batch", edit("source_format", { id: "new:other" })],
  ["an unexpected preview change", edit("user_id", { after: 9 })],
  ["a previous amount", edit("amount", { before: "9.50" })],
  ["a batch update", edit("source_format", { before: "csv" })],
  ["a repeated batch field", [...changes, ...insert("import_batches", "new:batch", { row_count: 1 })]],
  ["a different balance account", edit("balance_delta", { id: 43 })],
  ["a repeated preview deletion", [...changes, deletion]],
  ["a missing preview deletion", changes.filter((c) => c !== deletion)],
  ["a different preview owner", edit("user_id", { id: 8, before: 8 })],
] as const)("shows every change for %s", (_, fields) => {
  render(<PreviewCard action={{ ...single, changes: [...fields] }} tool="imports_confirm" />);
  expect(screen.queryByRole("region", { name: "Statement transactions" })).toBeNull();
  expect(screen.getAllByRole("term")).toHaveLength(fields.length);
});
