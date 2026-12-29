// BudgetDraftModal: suggested budgets, created on apply.
//
// Opens on calculated amounts and asks the AI only when the user does. Applies
// by POSTing new budgets into the period; budgets that exist are never sent.

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import BudgetDraftModal from "@/components/budgets/BudgetDraftModal";
import { apiFetch } from "@/lib/api";
import { setBalancesHidden } from "@/lib/format";
import { serve, type ServeRoute } from "@/tests/utils/serve-api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

const BASE_URL = "/api/v1/budgets/suggestion-base?period_start=2026-08-01";
const AI_URL = "/api/v1/ai/budget/suggest";
const CREATE_URL = "/api/v1/budgets?period_start=2026-08-01";

const GROCERIES = {
  category_id: 1, category_name: "Groceries", average_amount: "300.00", months_averaged: 3,
  planned_amount: "0.00", committed_amount: "0.00", calculated_amount: "300.00",
};
const DINING = {
  category_id: 2, category_name: "Dining", average_amount: "100.00", months_averaged: 1,
  planned_amount: "120.00", committed_amount: "20.00", calculated_amount: "120.00",
};
const RENT = { budget_id: 9, category_id: 3, category_name: "Rent", amount: "950.00" };
const BASE = { period_start: "2026-08-01", suggestions: [GROCERIES, DINING], existing: [RENT] };
const AI_OK = {
  ...BASE,
  source: "ai",
  fallback_reason: null,
  suggestions: [
    { ...GROCERIES, suggested_amount: "300.00", source: "calculated", reasoning: "Based on your average over the last 3 months." },
    { ...DINING, suggested_amount: "80.00", source: "ai", reasoning: "Lowered to 80.00 as you asked." },
  ],
};
const AI_DOWN = {
  ...AI_OK,
  source: "calculated",
  fallback_reason: "ai_dispatch_failed",
  suggestions: AI_OK.suggestions.map((s) => ({ ...s, suggested_amount: s.calculated_amount, source: "calculated" })),
};

const calls = (path: string) =>
  vi.mocked(apiFetch).mock.calls.filter(([url]) => String(url).startsWith(path));
const bodies = (path: string) =>
  calls(path).map(([, init]) => JSON.parse(String((init as RequestInit).body)));

async function open(routes: ServeRoute[] = [], props: Partial<Parameters<typeof BudgetDraftModal>[0]> = {}) {
  serve([...routes, { path: BASE_URL, body: BASE }]);
  const onApplied = vi.fn();
  const onClose = vi.fn();
  render(
    <BudgetDraftModal open periodStart="2026-08-01" aiAvailable onApplied={onApplied} onClose={onClose} {...props} />,
  );
  await waitFor(() => expect(screen.queryByTestId("draft-table") ?? screen.queryByTestId("draft-empty-state") ?? screen.queryByRole("alert")).not.toBeNull());
  return { onApplied, onClose };
}

const askAi = () => fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));

beforeEach(() => {
  vi.mocked(apiFetch).mockReset();
});

it("shows an amount no budget can hold, but does not let it stop the others", async () => {
  const big = "11000000000.00";
  const { onClose } = await open([
    { path: BASE_URL, body: { ...BASE, suggestions: [{ ...GROCERIES, committed_amount: big, calculated_amount: big }, DINING] } },
    { path: CREATE_URL, method: "POST", body: {} },
  ]);
  const row = screen.getByTestId("draft-row-1");
  expect(row).toHaveTextContent("11,000,000,000.00");
  expect(row).toHaveTextContent("Too large to save");
  expect(row).toHaveTextContent("This period already has this much.");
  expect(within(row).queryByRole("checkbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 budget" }));
  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(bodies(CREATE_URL)).toEqual([{ category_id: 2, amount: 120 }]);
});

it("opens on calculated amounts without calling the AI, and lists existing budgets as fixed", async () => {
  await open();
  const row = screen.getByTestId("draft-row-1");
  expect(row).toHaveTextContent("300.00");
  expect(row).toHaveTextContent("Based on your average over the last 3 months.");
  expect(screen.getByTestId("draft-row-2")).toHaveTextContent("already planned for this period");
  const existing = screen.getByTestId("existing-budgets");
  expect(existing).toHaveTextContent("Rent");
  expect(within(existing).queryByRole("checkbox")).toBeNull();
  expect(vi.mocked(apiFetch).mock.calls).toHaveLength(1);
});

it("sends the instruction, marks the AI rows and applies the AI amount", async () => {
  const { onApplied, onClose } = await open([
    { path: AI_URL, method: "POST", body: AI_OK },
    { path: CREATE_URL, method: "POST", body: {} },
  ]);
  fireEvent.change(screen.getByLabelText(/keep in mind/i), { target: { value: "  spend less on dining " } });
  fireEvent.click(screen.getByLabelText("Add budget for Groceries")); // unticked before asking
  askAi();
  await waitFor(() => expect(screen.getByTestId("draft-row-2")).toHaveTextContent("Lowered to 80.00"));

  expect(bodies(AI_URL)).toEqual([{ period_start: "2026-08-01", instruction: "spend less on dining" }]);
  expect(screen.getByTestId("draft-row-2")).toHaveTextContent(/Calculated: .*120\.00/);
  expect(screen.getByTestId("draft-row-1")).not.toHaveTextContent("AI");
  expect(screen.getByRole("status")).toHaveTextContent("AI adjusted the rows marked AI");
  expect(screen.getByLabelText("Add budget for Groceries")).not.toBeChecked();
  expect(calls(CREATE_URL)).toHaveLength(0); // nothing saved yet

  fireEvent.click(screen.getByRole("button", { name: "Apply 1 budget" }));
  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(onApplied).toHaveBeenCalled();
  expect(bodies(CREATE_URL)).toEqual([{ category_id: 2, amount: 80 }]);
});

it("says AI is not available and keeps the calculated amounts", async () => {
  await open([{ path: AI_URL, method: "POST", body: AI_DOWN }]);
  askAi();
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("AI is not available right now"));
  expect(bodies(AI_URL)[0].instruction).toBeNull();
  expect(screen.getByTestId("draft-row-2")).toHaveTextContent("120.00");
  expect(screen.getByRole("button", { name: "Apply 2 budgets" })).toBeEnabled();
});

it("keeps the rows when the AI request itself fails", async () => {
  await open([{ path: AI_URL, method: "POST", body: new Error("Too many requests.") }]);
  askAi();
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Too many requests."));
  expect(screen.getByTestId("draft-row-1")).toHaveTextContent("300.00");
  expect(screen.getByRole("button", { name: "Suggest with AI" })).toBeEnabled();
});

it("drops an AI answer that arrives after the window was reopened", async () => {
  let answer: (v: unknown) => void = () => {};
  serve([{ path: BASE_URL, body: BASE }]);
  const served = vi.mocked(apiFetch).getMockImplementation()!;
  vi.mocked(apiFetch).mockImplementation(((url: string, init?: RequestInit) =>
    url === AI_URL ? new Promise((r) => { answer = r; }) : served(url, init)) as never);
  const props = { periodStart: "2026-08-01", aiAvailable: true, onApplied: () => {}, onClose: () => {} };
  const { rerender } = render(<BudgetDraftModal open {...props} />);
  await screen.findByTestId("draft-table");
  askAi();
  rerender(<BudgetDraftModal open={false} {...props} />);
  rerender(<BudgetDraftModal open {...props} />);
  await screen.findByTestId("draft-table");
  await act(async () => answer(AI_OK));
  expect(screen.getByTestId("draft-row-2")).toHaveTextContent("120.00");
  expect(screen.getByRole("button", { name: "Suggest with AI" })).toBeEnabled();
});

it("has no AI controls when AI is not set up, and still applies", async () => {
  await open([{ path: CREATE_URL, method: "POST", body: {} }], { aiAvailable: false, aiNotSetUp: true });
  expect(screen.getByRole("status")).toHaveTextContent("AI is not set up for your organization. These are the calculated amounts.");
  expect(screen.queryByRole("button", { name: /with AI/i })).toBeNull();
  expect(screen.queryByLabelText(/keep in mind/i)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Apply 2 budgets" }));
  await waitFor(() => expect(bodies(CREATE_URL)).toEqual([
    { category_id: 1, amount: 300 },
    { category_id: 2, amount: 120 },
  ]));
  expect(calls(AI_URL)).toHaveLength(0);
});

it("does not mention AI when the plan does not include it", async () => {
  await open([], { aiAvailable: false });
  expect(screen.getByRole("status")).toBeEmptyDOMElement();
});

it("stays open while the budgets are being added", async () => {
  const { onClose } = await open();
  const served = vi.mocked(apiFetch).getMockImplementation()!;
  let finish: () => void = () => {};
  vi.mocked(apiFetch).mockImplementation(((url: string, init?: RequestInit) =>
    url.startsWith(CREATE_URL) && init?.method === "POST"
      ? new Promise<void>((r) => { finish = r; }) : served(url, init)) as never);
  fireEvent.click(screen.getByLabelText("Add budget for Dining"));
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 budget" }));
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  expect(onClose).not.toHaveBeenCalled();
  await act(async () => finish());
  expect(onClose).toHaveBeenCalledTimes(1);
});

it("stops at the first failed budget and retries only what is left", async () => {
  const { onApplied, onClose } = await open([
    { path: CREATE_URL, method: "POST", sequence: [{}, new Error("Budget already exists"), {}] },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Apply 2 budgets" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Budget already exists");
  expect(onApplied).toHaveBeenCalledTimes(1);
  expect(onClose).not.toHaveBeenCalled();
  expect(screen.getByLabelText("Add budget for Groceries")).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 budget" }));
  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(bodies(CREATE_URL).map((b) => b.category_id)).toEqual([1, 2, 2]);
});

it.each([
  [[], "Not enough recent or planned spending"],
  [[RENT], "already has a budget"],
])("explains an empty list (existing: %j)", async (existing, text) => {
  serve([{ path: BASE_URL, body: { ...BASE, suggestions: [], existing } }]);
  render(<BudgetDraftModal open periodStart="2026-08-01" aiAvailable onApplied={() => {}} onClose={() => {}} />);
  expect(await screen.findByTestId("draft-empty-state")).toHaveTextContent(text);
  expect(screen.queryByRole("button", { name: "Suggest with AI" })).toBeNull();
});

it("Hide balances masks the amounts and the AI's own words (TBD-527)", async () => {
  await open([{ path: AI_URL, method: "POST", body: AI_OK }]);
  askAi();
  await screen.findByText(/Lowered to 80\.00/);
  try {
    act(() => setBalancesHidden(true));
    expect(document.body.textContent).not.toMatch(/80\.00|120\.00|300\.00|950\.00/);
  } finally {
    act(() => setBalancesHidden(false));
  }
});
