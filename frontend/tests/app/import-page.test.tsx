import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { renderWithSWR } from "../utils/render-with-swr";
import { serve, type ServeRoute } from "../utils/serve-api";

import ImportPage from "@/app/import/page";
import { apiFetch } from "@/lib/api";
import type { ImportConfirmResponse, ImportPreviewResponse, ImportPreviewRow, OccurrenceCandidate } from "@/lib/types";

// Mock Next.js navigation hooks. The page uses both useRouter and
// useSearchParams; the latter must implement .get().
vi.mock("@/lib/hooks/use-ai-status", () => ({ useAiStatus: () => ({ agent: { entitled: true } }) }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => ({ get: () => null }),
}));

vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="app-shell">{children}</div>
  ),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

function serveConfirm(body: ImportConfirmResponse) {
  const route: ServeRoute = { path: "/api/v1/import/confirm", method: "POST", body };
  serve([route]);
}

const ACCOUNT = {
  id: 1,
  name: "Checking",
  account_type_id: 1,
  account_type_name: "Bank",
  account_type_slug: "bank",
  balance: 100,
  currency: "EUR",
  is_active: true,
  close_day: null,
  is_default: true,
};

const CATEGORY_EXP = {
  id: 5,
  name: "Groceries",
  type: "expense" as const,
  parent_id: null,
  parent_name: null,
  description: null,
  slug: "groceries",
  is_system: false,
  transaction_count: 0,
};

const CATEGORY_INC = {
  id: 6,
  name: "Salary",
  type: "income" as const,
  parent_id: null,
  parent_name: null,
  description: null,
  slug: "salary",
  is_system: false,
  transaction_count: 0,
};

function baseRow(overrides: Partial<ImportPreviewRow> = {}): ImportPreviewRow {
  return {
    row_number: 1,
    date: "2026-05-01",
    description: "Test row",
    amount: 50,
    type: "expense",
    counterparty: null,
    transaction_type: null,
    is_duplicate: false,
    duplicate_transaction_id: null,
    suggested_category_id: null,
    suggestion_source: null,
    is_duplicate_of_linked_leg: false,
    duplicate_candidate: null,
    default_action_drop: false,
    transfer_match_action: "none",
    transfer_match_confidence: null,
    pair_with_transaction_id: null,
    transfer_candidates: [],
    ...overrides,
  };
}

function basePreview(rows: ImportPreviewRow[]): ImportPreviewResponse {
  return {
    rows,
    account_id: 1,
    file_name: "test.csv",
    total_rows: rows.length,
    duplicate_count: 0,
    auto_paired_count: rows.filter((r) => r.transfer_match_action === "pair_with").length,
    suggested_pair_count: rows.filter((r) => r.transfer_match_action === "suggest_pair").length,
    multi_candidate_count: rows.filter((r) => r.transfer_match_action === "choose_candidate").length,
    duplicate_of_linked_count: rows.filter((r) => r.is_duplicate_of_linked_leg).length,
  };
}

/**
 * Render the page, wait for accounts/categories to load (so the upload form
 * shows), then trigger the file upload to drop the preview into state.
 */
async function renderAndPreview(
  preview: ImportPreviewResponse,
  extraRoutes: ServeRoute[] = [],
) {
  serve([
    { path: "/api/v1/accounts", body: [ACCOUNT] },
    { path: "/api/v1/categories", body: [CATEGORY_EXP, CATEGORY_INC] },
    { path: "/api/v1/import/preview", method: "POST", body: preview },
    ...extraRoutes,
  ]);

  render(<ImportPage />);

  // Upload step renders once the categories array is populated.
  const uploadButton = await screen.findByRole("button", { name: /upload & preview/i });

  // Drop a fake CSV file onto the file input.
  const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
  const file = new File(["date,desc,amt\n"], "test.csv", { type: "text/csv" });
  fireEvent.change(fileInput, { target: { files: [file] } });

  fireEvent.click(uploadButton);

  // Wait for the preview table to render.
  await screen.findByText("test.csv");
}

describe("ImportPage transfer pill column", () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
  });

  it("renders Pair as transfer pill on same-day match", async () => {
    const preview = basePreview([
      baseRow({
        row_number: 1,
        transfer_match_action: "pair_with",
        transfer_match_confidence: "same_day",
        pair_with_transaction_id: 99,
        transfer_candidates: [
          {
            id: 99,
            date: "2026-05-01",
            settled_date: "2026-05-01",
            description: "Counter leg",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 0,
            confidence: "same_day",
          },
        ],
      }),
    ]);

    await renderAndPreview(preview);

    // Pill text visible.
    const pill = await screen.findByTestId("transfer-pill-1");
    expect(pill).toHaveTextContent("Pair as transfer");

    // Click pill to open panel and assert checkbox is pre-checked.
    fireEvent.click(pill);
    const panel = await screen.findByTestId("transfer-panel-1");
    const checkbox = panel.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(checkbox).not.toBeNull();
    expect(checkbox.checked).toBe(true);
  });

  it("renders Possible transfer pill on near-date match without preselect", async () => {
    const preview = basePreview([
      baseRow({
        row_number: 1,
        transfer_match_action: "suggest_pair",
        transfer_match_confidence: "near_date",
        pair_with_transaction_id: 99,
        transfer_candidates: [
          {
            id: 99,
            date: "2026-04-29",
            settled_date: "2026-04-29",
            description: "Counter leg near",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 2,
            confidence: "near_date",
          },
        ],
      }),
    ]);

    await renderAndPreview(preview);

    const pill = await screen.findByTestId("transfer-pill-1");
    expect(pill.textContent).toMatch(/Possible transfer/);
    expect(pill.textContent).toMatch(/±2 days/);

    fireEvent.click(pill);
    const panel = await screen.findByTestId("transfer-panel-1");
    const checkbox = panel.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(checkbox).not.toBeNull();
    expect(checkbox.checked).toBe(false);
  });

  it("renders Multiple candidates pill that opens chooser", async () => {
    const preview = basePreview([
      baseRow({
        row_number: 1,
        transfer_match_action: "choose_candidate",
        transfer_match_confidence: "multi_candidate",
        pair_with_transaction_id: null,
        transfer_candidates: [
          {
            id: 101,
            date: "2026-05-01",
            settled_date: "2026-05-01",
            description: "First candidate",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 0,
            confidence: "same_day",
          },
          {
            id: 102,
            date: "2026-04-30",
            settled_date: "2026-04-30",
            description: "Second candidate",
            amount: 50,
            account_id: 3,
            account_name: "Brokerage",
            date_diff_days: 1,
            confidence: "near_date",
          },
        ],
      }),
    ]);

    await renderAndPreview(preview);

    const pill = await screen.findByTestId("transfer-pill-1");
    expect(pill).toHaveTextContent("Multiple candidates");

    // Click pill to open chooser panel.
    fireEvent.click(pill);
    const panel = await screen.findByTestId("transfer-panel-1");

    // Both candidates plus the "Skip — don't pair" radio.
    const radios = panel.querySelectorAll('input[type="radio"]');
    expect(radios.length).toBe(3);

    expect(panel.textContent).toContain("First candidate");
    expect(panel.textContent).toContain("Second candidate");

    // Closest hint is rendered next to candidate 0.
    expect(panel.textContent).toContain("closest");
  });

  it("renders Drop as duplicate pill with synthetic-leg badge when existing_leg_is_imported is false", async () => {
    const preview = basePreview([
      baseRow({
        row_number: 1,
        is_duplicate_of_linked_leg: true,
        default_action_drop: true,
        duplicate_candidate: {
          id: 77,
          date: "2026-05-01",
          description: "Existing linked leg",
          amount: 50,
          account_id: 1,
          account_name: "Checking",
          existing_leg_is_imported: false,
        },
      }),
    ]);

    await renderAndPreview(preview);

    const pill = await screen.findByTestId("transfer-pill-1");
    expect(pill).toHaveTextContent("Drop as duplicate");

    fireEvent.click(pill);
    const panel = await screen.findByTestId("transfer-panel-1");
    expect(panel.textContent).toContain("Synthetic leg from convert-to-transfer");

    // Default Drop checkbox is pre-checked.
    const checkbox = panel.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(checkbox).not.toBeNull();
    expect(checkbox.checked).toBe(true);
  });

  it("Review pairings filter shows only rows with transfer_match_action != none or duplicate", async () => {
    const preview = basePreview([
      baseRow({
        row_number: 1,
        description: "Plain row",
        // transfer_match_action defaults to "none".
      }),
      baseRow({
        row_number: 2,
        description: "Pair row",
        transfer_match_action: "pair_with",
        transfer_match_confidence: "same_day",
        pair_with_transaction_id: 99,
        transfer_candidates: [
          {
            id: 99,
            date: "2026-05-01",
            settled_date: "2026-05-01",
            description: "Counter leg",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 0,
            confidence: "same_day",
          },
        ],
      }),
      baseRow({
        row_number: 3,
        description: "Duplicate-of-linked row",
        is_duplicate_of_linked_leg: true,
        default_action_drop: true,
        duplicate_candidate: {
          id: 77,
          date: "2026-05-01",
          description: "Existing leg",
          amount: 50,
          account_id: 1,
          account_name: "Checking",
          existing_leg_is_imported: true,
        },
      }),
    ]);

    await renderAndPreview(preview);

    // Initially all 3 rows visible.
    expect(screen.getByText("Plain row")).toBeInTheDocument();
    expect(screen.getByText("Pair row")).toBeInTheDocument();
    expect(screen.getByText("Duplicate-of-linked row")).toBeInTheDocument();

    // Toggle filter on.
    const toggle = screen.getByTestId("review-pairings-toggle") as HTMLInputElement;
    fireEvent.click(toggle);
    expect(toggle.checked).toBe(true);

    // The "none" row should be hidden; pair + duplicate-of-linked stay.
    expect(screen.queryByText("Plain row")).toBeNull();
    expect(screen.getByText("Pair row")).toBeInTheDocument();
    expect(screen.getByText("Duplicate-of-linked row")).toBeInTheDocument();
  });

  it("Confirm payload sets action correctly per row state", async () => {
    const preview = basePreview([
      baseRow({
        row_number: 1,
        description: "Same-day pair",
        transfer_match_action: "pair_with",
        transfer_match_confidence: "same_day",
        pair_with_transaction_id: 201,
        transfer_candidates: [
          {
            id: 201,
            date: "2026-05-01",
            settled_date: "2026-05-01",
            description: "Counter A",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 0,
            confidence: "same_day",
          },
        ],
      }),
      baseRow({
        row_number: 2,
        description: "Suggest pair",
        transfer_match_action: "suggest_pair",
        transfer_match_confidence: "near_date",
        pair_with_transaction_id: 202,
        transfer_candidates: [
          {
            id: 202,
            date: "2026-04-29",
            settled_date: "2026-04-29",
            description: "Counter B",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 2,
            confidence: "near_date",
          },
        ],
      }),
      baseRow({
        row_number: 3,
        description: "Drop linked",
        is_duplicate_of_linked_leg: true,
        default_action_drop: true,
        duplicate_candidate: {
          id: 303,
          date: "2026-05-01",
          description: "Existing leg",
          amount: 50,
          account_id: 1,
          account_name: "Checking",
          existing_leg_is_imported: true,
        },
      }),
    ]);

    await renderAndPreview(preview);

    // The suggest_pair row's checkbox starts unchecked. Open panel and accept.
    const suggestPill = await screen.findByTestId("transfer-pill-2");
    fireEvent.click(suggestPill);
    const suggestPanel = await screen.findByTestId("transfer-panel-2");
    const suggestCheckbox = suggestPanel.querySelector(
      'input[type="checkbox"]',
    ) as HTMLInputElement;
    fireEvent.click(suggestCheckbox);
    expect(suggestCheckbox.checked).toBe(true);

    // Provide a default category so confirm is enabled. The page renders only
    // the "Default Category" native <select> on the preview step; per-row
    // category pickers use a custom CategorySelect (not a native select).
    const selects = document.querySelectorAll("select");
    const defaultCatSelect = selects[selects.length - 1] as HTMLSelectElement;
    fireEvent.change(defaultCatSelect, { target: { value: "5" } });

    // Stub the confirm response so the click resolves cleanly.
    const apiFetchMock = vi.mocked(apiFetch);
    serveConfirm({
      imported_count: 2,
      paired_count: 0,
      dropped_duplicate_count: 0,
      skipped_count: 1,
      error_count: 0,
      errors: [],
      import_id: 9,
    });

    const confirmBtn = screen.getByRole("button", { name: /import 3 transactions/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      const confirmCall = apiFetchMock.mock.calls.find(
        ([url]) => url === "/api/v1/import/confirm",
      );
      expect(confirmCall).toBeDefined();
    });

    const confirmCall = apiFetchMock.mock.calls.find(
      ([url]) => url === "/api/v1/import/confirm",
    )!;
    const body = JSON.parse((confirmCall[1] as RequestInit).body as string);

    expect(body.idempotency_key).toMatch(/^[A-Za-z0-9_-]{16,64}$/);
    expect(body.rows).toHaveLength(3);
    expect(body.rows[0].action).toBe("pair_with_existing");
    expect(body.rows[0].pair_with_transaction_id).toBe(201);
    expect(body.rows[0].duplicate_of_transaction_id).toBeNull();

    expect(body.rows[1].action).toBe("pair_with_existing");
    expect(body.rows[1].pair_with_transaction_id).toBe(202);

    expect(body.rows[2].action).toBe("drop_as_duplicate");
    expect(body.rows[2].duplicate_of_transaction_id).toBe(303);
    expect(body.rows[2].pair_with_transaction_id).toBeNull();
  });

  it("hides the Transfer column header when no row has any transfer state", async () => {
    // All rows are plain (no detector hits, no duplicate-of-linked).
    const preview = basePreview([
      baseRow({ row_number: 1, description: "Plain row 1" }),
      baseRow({ row_number: 2, description: "Plain row 2" }),
    ]);

    await renderAndPreview(preview);

    // Body is rendered.
    expect(screen.getByText("Plain row 1")).toBeInTheDocument();

    // Transfer header should NOT be present when there is no transfer state at all.
    const transferHeader = screen.queryByRole("columnheader", { name: /^Transfer$/i });
    expect(transferHeader).toBeNull();
  });

  it("shows the Transfer column header when at least one row has transfer state", async () => {
    const preview = basePreview([
      baseRow({ row_number: 1, description: "Plain row" }),
      baseRow({
        row_number: 2,
        description: "Pair row",
        transfer_match_action: "pair_with",
        transfer_match_confidence: "same_day",
        pair_with_transaction_id: 99,
        transfer_candidates: [
          {
            id: 99,
            date: "2026-05-01",
            settled_date: "2026-05-01",
            description: "Counter leg",
            amount: 50,
            account_id: 2,
            account_name: "Savings",
            date_diff_days: 0,
            confidence: "same_day",
          },
        ],
      }),
    ]);

    await renderAndPreview(preview);

    // Transfer header is present.
    const transferHeader = screen.getByRole("columnheader", { name: /^Transfer$/i });
    expect(transferHeader).toBeInTheDocument();

    // Pill is rendered for the matched row.
    expect(screen.getByTestId("transfer-pill-2")).toBeInTheDocument();
  });

  it("Mark as transfer button visible only on rows without detector flags when eligible accounts exist", async () => {
    const SAVINGS = {
      ...ACCOUNT,
      id: 2,
      name: "Savings",
      is_default: false,
    };

    // Two same-currency accounts (Checking + Savings) so manual mark is eligible.
    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT, SAVINGS]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/preview")
        return Promise.resolve(
          basePreview([
            // Plain (un-flagged) row → should show Mark button.
            baseRow({ row_number: 1, description: "Plain row 1" }),
            // Detector-flagged row → should NOT show Mark button.
            baseRow({
              row_number: 2,
              description: "Pair row",
              transfer_match_action: "pair_with",
              transfer_match_confidence: "same_day",
              pair_with_transaction_id: 99,
              transfer_candidates: [
                {
                  id: 99,
                  date: "2026-05-01",
                  settled_date: "2026-05-01",
                  description: "Counter leg",
                  amount: 50,
                  account_id: 2,
                  account_name: "Savings",
                  date_diff_days: 0,
                  confidence: "same_day",
                },
              ],
            }),
          ]),
        );
      return Promise.resolve(undefined);
    }) as never);

    renderWithSWR(<ImportPage />);
    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(["x"], "test.csv", { type: "text/csv" })] },
    });
    fireEvent.click(uploadButton);
    await screen.findByText("test.csv");

    // Plain un-flagged row gets the Mark button.
    expect(screen.getByTestId("mark-transfer-button-1")).toBeInTheDocument();

    // The detector-flagged row should NOT get a Mark button (it gets a pill instead).
    expect(screen.queryByTestId("mark-transfer-button-2")).toBeNull();
    expect(screen.getByTestId("transfer-pill-2")).toBeInTheDocument();
  });

  it("Confirm payload sets create_transfer_pair when user marks a row", async () => {
    const SAVINGS = {
      ...ACCOUNT,
      id: 2,
      name: "Savings",
      is_default: false,
    };

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT, SAVINGS]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/preview")
        return Promise.resolve(
          basePreview([
            baseRow({ row_number: 1, description: "Plain row" }),
          ]),
        );
      return Promise.resolve(undefined);
    }) as never);

    renderWithSWR(<ImportPage />);
    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(["x"], "test.csv", { type: "text/csv" })] },
    });
    fireEvent.click(uploadButton);
    await screen.findByText("test.csv");

    // Click the Mark as transfer button.
    fireEvent.click(screen.getByTestId("mark-transfer-button-1"));

    // Modal opens. Pick destination account = Savings (id=2).
    const destSelect = (await screen.findByTestId(
      "import-mark-transfer-dest-select-1",
    )) as HTMLSelectElement;
    fireEvent.change(destSelect, { target: { value: "2" } });

    // Confirm modal.
    fireEvent.click(screen.getByTestId("import-mark-transfer-confirm-1"));

    // Confirmation pill replaces the button.
    await waitFor(() => {
      expect(screen.getByTestId("mark-transfer-pill-1")).toBeInTheDocument();
    });
    expect(screen.getByTestId("mark-transfer-pill-1")).toHaveTextContent(
      /Will create transfer to Savings/i,
    );

    // Provide default category so confirm is enabled.
    const selects = document.querySelectorAll("select");
    const defaultCatSelect = selects[selects.length - 1] as HTMLSelectElement;
    fireEvent.change(defaultCatSelect, { target: { value: "5" } });

    serveConfirm({
      imported_count: 1,
      paired_count: 1,
      dropped_duplicate_count: 0,
      skipped_count: 0,
      error_count: 0,
      errors: [],
      import_id: 9,
    });

    const confirmBtn = screen.getByRole("button", { name: /import 1 transaction/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      const confirmCall = apiFetchMock.mock.calls.find(
        ([url]) => url === "/api/v1/import/confirm",
      );
      expect(confirmCall).toBeDefined();
    });

    const confirmCall = apiFetchMock.mock.calls.find(
      ([url]) => url === "/api/v1/import/confirm",
    )!;
    const body = JSON.parse((confirmCall[1] as RequestInit).body as string);

    expect(body.idempotency_key).toMatch(/^[A-Za-z0-9_-]{16,64}$/);
    expect(body.rows).toHaveLength(1);
    expect(body.rows[0].action).toBe("create_transfer_pair");
    expect(body.rows[0].partner_account_id).toBe(2);
    expect(body.rows[0].pair_with_transaction_id).toBeNull();
    expect(body.rows[0].duplicate_of_transaction_id).toBeNull();
    expect(body.rows[0].recategorize).toBe(true);
  });

  it("routes OFX uploads to the OFX parser and keeps bank identifiers in the app payload", async () => {
    const row = baseRow({ fitid: "statement-line", bank_id: "bank", account_type_ofx: "CHECKING" });
    serve([
      { path: "/api/v1/accounts", body: [ACCOUNT] },
      { path: "/api/v1/categories", body: [CATEGORY_EXP] },
      { path: "/api/v1/import/ofx/preview", method: "POST",
        body: { ...basePreview([row]), source_format: "ofx", file_name: "bank.OFX" } },
      { path: "/api/v1/import/handoff", method: "POST", body: { preview_id: "a".repeat(64) } },
    ]);
    render(<ImportPage />);
    const upload = await screen.findByRole("button", { name: /upload & preview/i });
    fireEvent.change(screen.getByLabelText(/CSV, OFX or ABN/i), { target: { files: [new File([""], "bank.OFX")] } });
    fireEvent.click(upload);
    await screen.findByText("bank.OFX");
    fireEvent.change(document.getElementById("import-default-category")!, { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Share preview" }));
    await screen.findByText("Copy ID");
    const [, init] = vi.mocked(apiFetch).mock.calls.find(([url]) => url.endsWith("/handoff"))!;
    expect(JSON.parse(init?.body as string)).toMatchObject({
      source_format: "ofx", rows: [{ fitid: "statement-line", bank_id: "bank", account_type_ofx: "CHECKING" }],
    });
  });

  it("shares only on request, reusing the reviewed payload and key for direct import", async () => {
    const id = "b".repeat(64);
    await renderAndPreview(basePreview([baseRow()]), [
      { path: "/api/v1/import/handoff", method: "POST", body: { preview_id: id } },
      { path: "/api/v1/import/confirm", method: "POST", body: {
        imported_count: 1, paired_count: 0, dropped_duplicate_count: 0,
        skipped_count: 0, error_count: 0, errors: [], import_id: 7,
      } },
    ]);
    const calls = vi.mocked(apiFetch).mock.calls;
    expect(calls.some(([url]) => url.endsWith("/handoff"))).toBe(false);
    fireEvent.change(document.getElementById("import-default-category")!, { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Share preview" }));
    expect(await screen.findByText(id)).toBeVisible();
    expect(calls.some(([url]) => url.endsWith("/confirm"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: /import 1 transaction/i }));
    await screen.findByText(/import complete/i);
    const bodies = calls.filter(([url]) => /\/(handoff|confirm)$/.test(url)).map(([, init]) => init?.body);
    expect(bodies).toHaveLength(2);
    expect(bodies[0]).toEqual(bodies[1]);
  });

  it("a retried confirm reuses the preview's idempotency key (TBD-737)", async () => {
    const preview = basePreview([baseRow({ row_number: 1 })]);

    await renderAndPreview(preview, [
      {
        path: "/api/v1/import/confirm",
        method: "POST",
        sequence: [
          new Error("network down"),
          {
            imported_count: 1,
            paired_count: 0,
            dropped_duplicate_count: 0,
            skipped_count: 0,
            error_count: 0,
            errors: [],
            import_id: 7,
            replayed: true,
          },
        ],
      },
    ]);

    const selects = document.querySelectorAll("select");
    const defaultCatSelect = selects[selects.length - 1] as HTMLSelectElement;
    fireEvent.change(defaultCatSelect, { target: { value: "5" } });

    const apiFetchMock = vi.mocked(apiFetch);

    fireEvent.click(screen.getByRole("button", { name: /import 1 transaction/i }));
    await screen.findByText(/network down|import failed/i);
    fireEvent.click(screen.getByRole("button", { name: /import 1 transaction/i }));
    await screen.findByText(/import complete/i);

    const keys = apiFetchMock.mock.calls
      .filter(([url]) => url === "/api/v1/import/confirm")
      .map(([, init]) => JSON.parse((init as RequestInit).body as string).idempotency_key);
    expect(keys).toHaveLength(2);
    expect(keys[0]).toMatch(/^[A-Za-z0-9_-]{16,64}$/);
    expect(keys[1]).toBe(keys[0]);
  });

  it("results page surfaces paired_count and dropped_duplicate_count", async () => {
    const preview = basePreview([baseRow({ row_number: 1 })]);

    await renderAndPreview(preview);

    // Provide a default category so the confirm button is enabled.
    const selects = document.querySelectorAll("select");
    const defaultCatSelect = selects[selects.length - 1] as HTMLSelectElement;
    fireEvent.change(defaultCatSelect, { target: { value: "5" } });

    // Stub the confirm response with non-zero paired/dropped counters.
    serveConfirm({
      imported_count: 3,
      paired_count: 2,
      dropped_duplicate_count: 1,
      skipped_count: 0,
      error_count: 0,
      errors: [],
      import_id: 9,
    });

    const confirmBtn = screen.getByRole("button", { name: /import 1 transaction/i });
    fireEvent.click(confirmBtn);

    // Results step renders the new counter rows.
    await screen.findByText(/import complete/i);
    expect(screen.getByText(/2 paired as transfers/i)).toBeInTheDocument();
    expect(
      screen.getByText(/1 dropped as duplicate of existing transfer leg/i),
    ).toBeInTheDocument();
  });

  it("Review pairings only filter includes manually marked rows", async () => {
    // Two same-currency accounts so the manual "Mark as transfer" path is
    // eligible. Three plain rows, none with a detector flag set — without
    // the fix, toggling the filter would hide all rows.
    const SAVINGS = {
      ...ACCOUNT,
      id: 2,
      name: "Savings",
      is_default: false,
    };

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT, SAVINGS]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/preview")
        return Promise.resolve(
          basePreview([
            baseRow({ row_number: 1, description: "Plain row 1" }),
            baseRow({ row_number: 2, description: "Plain row 2" }),
            baseRow({ row_number: 3, description: "Plain row 3" }),
          ]),
        );
      return Promise.resolve(undefined);
    }) as never);

    renderWithSWR(<ImportPage />);
    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(["x"], "test.csv", { type: "text/csv" })] },
    });
    fireEvent.click(uploadButton);
    await screen.findByText("test.csv");

    // All three rows visible initially.
    expect(screen.getByText("Plain row 1")).toBeInTheDocument();
    expect(screen.getByText("Plain row 2")).toBeInTheDocument();
    expect(screen.getByText("Plain row 3")).toBeInTheDocument();

    // Manually mark row 2 as a transfer to Savings.
    fireEvent.click(screen.getByTestId("mark-transfer-button-2"));
    const destSelect = (await screen.findByTestId(
      "import-mark-transfer-dest-select-2",
    )) as HTMLSelectElement;
    fireEvent.change(destSelect, { target: { value: "2" } });
    fireEvent.click(screen.getByTestId("import-mark-transfer-confirm-2"));
    await waitFor(() => {
      expect(screen.getByTestId("mark-transfer-pill-2")).toBeInTheDocument();
    });

    // Toggle "Review pairings only" ON.
    const toggle = screen.getByTestId("review-pairings-toggle") as HTMLInputElement;
    fireEvent.click(toggle);
    expect(toggle.checked).toBe(true);

    // Only the manually-marked row 2 stays visible. Rows 1 and 3 are
    // hidden because they have no detector flag and no manual mark.
    expect(screen.queryByText("Plain row 1")).toBeNull();
    expect(screen.getByText("Plain row 2")).toBeInTheDocument();
    expect(screen.queryByText("Plain row 3")).toBeNull();
  });

  it("Manual transfer mark uses 'from' wording for income rows", async () => {
    const SAVINGS = {
      ...ACCOUNT,
      id: 2,
      name: "Savings",
      is_default: false,
    };

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT, SAVINGS]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/preview")
        return Promise.resolve(
          basePreview([
            baseRow({
              row_number: 1,
              description: "Salary deposit",
              type: "income",
              amount: 1000,
            }),
          ]),
        );
      return Promise.resolve(undefined);
    }) as never);

    renderWithSWR(<ImportPage />);
    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(["x"], "test.csv", { type: "text/csv" })] },
    });
    fireEvent.click(uploadButton);
    await screen.findByText("test.csv");

    // Open modal for the income row.
    fireEvent.click(screen.getByTestId("mark-transfer-button-1"));

    // Modal label is "Other account", not "Destination account".
    expect(await screen.findByText("Other account")).toBeInTheDocument();
    expect(screen.queryByText("Destination account")).toBeNull();

    // Pick Savings as the other account.
    const destSelect = (await screen.findByTestId(
      "import-mark-transfer-dest-select-1",
    )) as HTMLSelectElement;
    fireEvent.change(destSelect, { target: { value: "2" } });

    // Direction preview shows "other -> import" for income rows.
    const direction = screen.getByTestId("import-mark-transfer-direction-1");
    expect(direction).toHaveTextContent(/Savings\s*→\s*Checking/);

    // Confirm modal.
    fireEvent.click(screen.getByTestId("import-mark-transfer-confirm-1"));

    // Pill uses "from" wording for income rows (NOT "to").
    await waitFor(() => {
      expect(screen.getByTestId("mark-transfer-pill-1")).toBeInTheDocument();
    });
    const pill = screen.getByTestId("mark-transfer-pill-1");
    expect(pill).toHaveTextContent(/Will create transfer from Savings/i);
    expect(pill).not.toHaveTextContent(/Will create transfer to Savings/i);
  });

  it("routes a .tab file to the ABN AMRO tab preview endpoint", async () => {
    const preview = { ...basePreview([baseRow({ row_number: 1 })]), file_name: "extrato.tab" };

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/tab/preview") return Promise.resolve(preview);
      return Promise.resolve(undefined);
    }) as never);

    render(<ImportPage />);

    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    // Uppercase extension exercises the case-insensitive match.
    const file = new File(["...\t...\n"], "extrato.TAB", { type: "" });
    fireEvent.change(fileInput, { target: { files: [file] } });
    fireEvent.click(uploadButton);

    await screen.findByText("extrato.tab");

    // The preview request went to the tab endpoint, NOT the CSV one.
    expect(apiFetchMock).toHaveBeenCalledWith(
      "/api/v1/import/tab/preview",
      expect.objectContaining({ method: "POST" }),
    );
    expect(apiFetchMock).not.toHaveBeenCalledWith(
      "/api/v1/import/preview",
      expect.anything(),
    );
  });

  it("Confirm payload carries source_format='tab' for a .tab import", async () => {
    // Regression guard: the confirm body echoes preview.source_format. A .tab
    // preview returns source_format="tab", and that value must reach the
    // confirm POST so the batch is not silently stamped as "csv" by the
    // ?? "csv" fallback in the page.
    const preview = {
      ...basePreview([baseRow({ row_number: 1, description: "ABN row" })]),
      file_name: "extrato.tab",
      source_format: "tab" as const,
    };

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/tab/preview") return Promise.resolve(preview);
      return Promise.resolve(undefined);
    }) as never);

    render(<ImportPage />);

    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(["...\t...\n"], "extrato.tab", { type: "" });
    fireEvent.change(fileInput, { target: { files: [file] } });
    fireEvent.click(uploadButton);

    await screen.findByText("extrato.tab");

    // Provide a default category so the confirm button is enabled.
    const selects = document.querySelectorAll("select");
    const defaultCatSelect = selects[selects.length - 1] as HTMLSelectElement;
    fireEvent.change(defaultCatSelect, { target: { value: "5" } });

    // Stub the confirm response so the click resolves cleanly.
    serveConfirm({
      imported_count: 1,
      paired_count: 0,
      dropped_duplicate_count: 0,
      skipped_count: 0,
      error_count: 0,
      errors: [],
      import_id: 9,
    });

    const confirmBtn = screen.getByRole("button", { name: /import 1 transaction/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      const confirmCall = apiFetchMock.mock.calls.find(
        ([url]) => url === "/api/v1/import/confirm",
      );
      expect(confirmCall).toBeDefined();
    });

    const confirmCall = apiFetchMock.mock.calls.find(
      ([url]) => url === "/api/v1/import/confirm",
    )!;
    const body = JSON.parse((confirmCall[1] as RequestInit).body as string);

    expect(body.source_format).toBe("tab");
    expect(body.file_name).toBe("extrato.tab");
  });

  it("sniffs an ambiguous .txt file with 8 tab fields to the tab endpoint", async () => {
    // A real ABN AMRO export saved by the browser/OS as .txt. The extension
    // is ambiguous, so the head is sniffed: the first non-empty line has
    // exactly 8 tab-separated fields → tab endpoint.
    const preview = { ...basePreview([baseRow({ row_number: 1 })]), file_name: "extrato.txt" };

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/tab/preview") return Promise.resolve(preview);
      return Promise.resolve(undefined);
    }) as never);

    render(<ImportPage />);

    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    // 8 tab-separated fields, no .csv/.tab extension to force the sniff path.
    const tabLine = ["a", "b", "c", "d", "e", "f", "g", "h"].join("\t") + "\n";
    const file = new File([tabLine], "extrato.txt", { type: "text/plain" });
    fireEvent.change(fileInput, { target: { files: [file] } });
    fireEvent.click(uploadButton);

    await screen.findByText("extrato.txt");

    expect(apiFetchMock).toHaveBeenCalledWith(
      "/api/v1/import/tab/preview",
      expect.objectContaining({ method: "POST" }),
    );
    expect(apiFetchMock).not.toHaveBeenCalledWith(
      "/api/v1/import/preview",
      expect.anything(),
    );
  });

  it("respects an explicit .csv extension even when content contains tabs", async () => {
    // A .csv whose body happens to contain 8 tab-separated fields. The
    // explicit extension wins — no sniffing — so it routes to the CSV parser.
    const preview = basePreview([baseRow({ row_number: 1 })]);

    const apiFetchMock = vi.mocked(apiFetch);
    apiFetchMock.mockImplementation(((url: string) => {
      if (url === "/api/v1/accounts") return Promise.resolve([ACCOUNT]);
      if (url === "/api/v1/categories")
        return Promise.resolve([CATEGORY_EXP, CATEGORY_INC]);
      if (url === "/api/v1/import/preview") return Promise.resolve(preview);
      return Promise.resolve(undefined);
    }) as never);

    render(<ImportPage />);

    const uploadButton = await screen.findByRole("button", {
      name: /upload & preview/i,
    });
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const tabLine = ["a", "b", "c", "d", "e", "f", "g", "h"].join("\t") + "\n";
    const file = new File([tabLine], "test.csv", { type: "text/csv" });
    fireEvent.change(fileInput, { target: { files: [file] } });
    fireEvent.click(uploadButton);

    await screen.findByText("test.csv");

    expect(apiFetchMock).toHaveBeenCalledWith(
      "/api/v1/import/preview",
      expect.objectContaining({ method: "POST" }),
    );
    expect(apiFetchMock).not.toHaveBeenCalledWith(
      "/api/v1/import/tab/preview",
      expect.anything(),
    );
  });

  it("routes a .csv file to the CSV preview endpoint", async () => {
    // renderAndPreview drops a test.csv file; assert it hits the CSV endpoint
    // and never the tab endpoint.
    const preview = basePreview([baseRow({ row_number: 1 })]);

    await renderAndPreview(preview);

    const apiFetchMock = vi.mocked(apiFetch);
    expect(apiFetchMock).toHaveBeenCalledWith(
      "/api/v1/import/preview",
      expect.objectContaining({ method: "POST" }),
    );
    expect(apiFetchMock).not.toHaveBeenCalledWith(
      "/api/v1/import/tab/preview",
      expect.anything(),
    );
  });

  it("import preview is called with IMPORT_REQUEST_TIMEOUT_MS (15s)", async () => {
    const preview = basePreview([baseRow({ row_number: 1 })]);

    await renderAndPreview(preview);

    const apiFetchMock = vi.mocked(apiFetch);
    expect(apiFetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/import/preview"),
      expect.objectContaining({ timeoutMs: 15_000 }),
    );
  });

  it("import confirm is called with IMPORT_REQUEST_TIMEOUT_MS (15s)", async () => {
    const preview = basePreview([baseRow({ row_number: 1 })]);

    await renderAndPreview(preview);

    // Provide a default category so confirm is enabled.
    const selects = document.querySelectorAll("select");
    const defaultCatSelect = selects[selects.length - 1] as HTMLSelectElement;
    fireEvent.change(defaultCatSelect, { target: { value: "5" } });

    // Stub the confirm response so the click resolves cleanly.
    const apiFetchMock = vi.mocked(apiFetch);
    serveConfirm({
      imported_count: 1,
      paired_count: 0,
      dropped_duplicate_count: 0,
      skipped_count: 0,
      error_count: 0,
      errors: [],
      import_id: 9,
    });

    const confirmBtn = screen.getByRole("button", { name: /import 1 transaction/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      const confirmCall = apiFetchMock.mock.calls.find(
        ([url]) => url === "/api/v1/import/confirm",
      );
      expect(confirmCall).toBeDefined();
    });

    expect(apiFetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/import/confirm"),
      expect.objectContaining({ timeoutMs: 15_000 }),
    );
  });
});

describe("ImportPage recurring occurrence bind (TBD-755)", () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
  });

  const occ = (overrides: Partial<OccurrenceCandidate> = {}): OccurrenceCandidate => ({
    recurring_id: 40,
    occurrence_id: 400,
    due_date: "2026-05-01",
    expected_amount: "50.00",
    description: "Netflix",
    date_diff_days: 2,
    signal: "merchant",
    ...overrides,
  });

  function bindPreview(): ImportPreviewResponse {
    return {
      ...basePreview([
        baseRow({
          row_number: 1,
          description: "NETFLIX",
          occurrence_match_action: "bind",
          occurrence_candidates: [occ()],
        }),
        baseRow({
          row_number: 2,
          description: "GYM",
          occurrence_match_action: "bind",
          occurrence_candidates: [occ({ recurring_id: 41, occurrence_id: 410, description: "Gym" })],
        }),
        baseRow({
          row_number: 3,
          description: "SOMETHING 50",
          occurrence_match_action: "suggest_bind",
          occurrence_candidates: [
            occ({ recurring_id: 42, occurrence_id: 420, description: "Insurance", signal: "amount" }),
          ],
        }),
        baseRow({
          row_number: 4,
          description: "ENERGY",
          occurrence_match_action: "choose_occurrence",
          occurrence_candidates: [
            occ({ recurring_id: 43, occurrence_id: 430, description: "Energy A" }),
            occ({ recurring_id: 44, occurrence_id: null, due_date: "2026-05-03", description: "Energy B" }),
          ],
        }),
      ]),
      bind_count: 2,
    };
  }

  it("preselects bind, offers suggest_bind, requires a pick for choose_occurrence, and sends bind_occurrence", async () => {
    await renderAndPreview(bindPreview());

    expect(screen.getByText(/2 settle a recurring payment/i)).toBeInTheDocument();

    // The occurrence is shown by series name, due date and amount.
    const panel1 = screen.getByTestId("bind-panel-1");
    expect(panel1).toHaveTextContent(/Netflix · due 2026-05-01/);
    expect(within(panel1).getByRole("radio", { name: /Netflix/ })).toBeChecked();

    // suggest_bind: offered, but the plain-row choice is selected.
    const panel3 = screen.getByTestId("bind-panel-3");
    expect(within(panel3).getByRole("radio", { name: /Insurance/ })).not.toBeChecked();
    expect(within(panel3).getByRole("radio", { name: /plain row/i })).toBeChecked();

    // choose_occurrence: nothing selected, the frontier is labelled, confirm blocked.
    const panel4 = screen.getByTestId("bind-panel-4");
    for (const r of within(panel4).getAllByRole("radio")) expect(r).not.toBeChecked();
    expect(panel4).toHaveTextContent(/not generated yet/i);
    expect(panel4).toHaveTextContent(/required/i);

    const selects = document.querySelectorAll("select");
    fireEvent.change(selects[selects.length - 1], { target: { value: "5" } });
    const confirmBtn = screen.getByRole("button", { name: /import 4 transactions/i });
    expect(confirmBtn).toBeDisabled();
    expect(screen.getByText(/1 row needs a recurring payment pick/i)).toBeInTheDocument();

    // Opt row 2 out of its preselected bind; pick the frontier for row 4.
    fireEvent.click(
      within(screen.getByTestId("bind-panel-2")).getByRole("radio", { name: /plain row/i }),
    );
    fireEvent.click(within(panel4).getByRole("radio", { name: /Energy B/ }));
    expect(confirmBtn).toBeEnabled();

    const apiFetchMock = vi.mocked(apiFetch);
    serveConfirm({
      imported_count: 2,
      paired_count: 0,
      dropped_duplicate_count: 0,
      bound_count: 2,
      bind_fallbacks: [],
      skipped_count: 0,
      error_count: 0,
      errors: [],
      import_id: 9,
    });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(
        apiFetchMock.mock.calls.find(([url]) => url === "/api/v1/import/confirm"),
      ).toBeDefined();
    });
    const confirmCall = apiFetchMock.mock.calls.find(
      ([url]) => url === "/api/v1/import/confirm",
    )!;
    const body = JSON.parse((confirmCall[1] as RequestInit).body as string);

    expect(body.rows[0]).toMatchObject({
      action: "bind_occurrence",
      bind_recurring_id: 40,
      bind_due_date: "2026-05-01",
      bind_occurrence_id: 400,
    });
    expect(body.rows[1].action).toBe("create");
    expect(body.rows[2].action).toBe("create");
    expect(body.rows[3]).toMatchObject({
      action: "bind_occurrence",
      bind_recurring_id: 44,
      bind_due_date: "2026-05-03",
      bind_occurrence_id: null,
    });
  });

  it("a skipped choose_occurrence row does not block confirm", async () => {
    await renderAndPreview(
      basePreview([
        baseRow({
          row_number: 1,
          occurrence_match_action: "choose_occurrence",
          occurrence_candidates: [occ(), occ({ recurring_id: 41 })],
        }),
        baseRow({ row_number: 2 }),
      ]),
    );
    const selects = document.querySelectorAll("select");
    fireEvent.change(selects[selects.length - 1], { target: { value: "5" } });
    expect(screen.getByRole("button", { name: /import 2 transactions/i })).toBeDisabled();

    // Row 1's Skip checkbox.
    fireEvent.click(document.querySelector('tbody input[type="checkbox"]') as HTMLInputElement);
    expect(screen.queryByTestId("bind-panel-1")).toBeNull();
    expect(screen.getByRole("button", { name: /import 1 transaction/i })).toBeEnabled();
  });

  it("results surface bound_count and bind_fallbacks", async () => {
    await renderAndPreview(basePreview([baseRow({ row_number: 1 })]));
    const selects = document.querySelectorAll("select");
    fireEvent.change(selects[selects.length - 1], { target: { value: "5" } });

    serveConfirm({
      imported_count: 1,
      paired_count: 0,
      dropped_duplicate_count: 0,
      bound_count: 3,
      bind_fallbacks: [
        {
          row_number: 7,
          error: "That recurring occurrence changed since the preview; preview again.",
        },
      ],
      skipped_count: 0,
      error_count: 0,
      errors: [],
      import_id: 9,
    });
    fireEvent.click(screen.getByRole("button", { name: /import 1 transaction/i }));

    await screen.findByText(/import complete/i);
    expect(screen.getByText(/3 settled a recurring payment/i)).toBeInTheDocument();
    const fallbacks = screen.getByTestId("bind-fallbacks");
    expect(fallbacks).toHaveTextContent(/1 imported as plain row because/i);
    expect(fallbacks).toHaveTextContent(/Row 7: That recurring occurrence changed/);
  });
});
