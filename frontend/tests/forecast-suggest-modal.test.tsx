// ForecastSuggestModal (TBD-885): calculated amounts first, AI on request, and
// one bulk save of only the rows that change the plan.

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import ForecastSuggestModal from "@/components/forecast/ForecastSuggestModal";
import { ApiResponseError, apiFetch } from "@/lib/api";
import { setBalancesHidden } from "@/lib/format";
import { serve, type ServeRoute } from "@/tests/utils/serve-api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

const BASE_URL = "/api/v1/forecast-plans/suggestion-base?period_start=2026-08-01";
const AI_URL = "/api/v1/ai/forecast/suggest";
const BULK_URL = "/api/v1/forecast-plans/7/items/bulk";

const SALARY = { category_id: 1, category_name: "Salary", parent_id: null, type: "income", committed_amount: "0.00", calculated_amount: "3000.00", source: "recurring" };
const DINING = { item_id: 22, category_id: 2, category_name: "Dining", parent_id: null, type: "expense", committed_amount: "0.00", planned_amount: "200.00", recurring_minimum: "0.00", source: "history" };
const RENT = { item_id: 33, category_id: 3, category_name: "Rent", parent_id: null, type: "expense", committed_amount: "0.00", planned_amount: "950.00", recurring_minimum: "0.00", source: "manual" };
const BASE = { period_start: "2026-08-01", plan_id: 7, plan_status: "draft", suggestions: [SALARY], existing: [DINING, RENT] };

const { planned_amount: _planned, recurring_minimum: _least, ...diningRow } = DINING;
const AI_OK = {
  period_start: "2026-08-01", plan_id: 7, source: "ai", fallback_reason: null,
  suggestions: [
    { ...SALARY, item_id: null, suggested_amount: "3000.00", suggested_by: "calculated", reasoning: "Based on your recurring items and recent history." },
    { ...diningRow, calculated_amount: "200.00", suggested_amount: "150.00", suggested_by: "ai", reasoning: "Lowered to 150.00 as you asked." },
  ],
  fixed: [RENT],
};
const PLAN = { id: 7, items: [] };

const bodies = (path: string) =>
  vi.mocked(apiFetch).mock.calls
    .filter(([url]) => String(url) === path)
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)));

async function open(routes: ServeRoute[], aiAvailable = true, aiNotSetUp = false) {
  serve(routes);
  const onApplied = vi.fn();
  const onClose = vi.fn();
  render(
    <ForecastSuggestModal open planId={7} periodStart="2026-08-01" aiAvailable={aiAvailable} aiNotSetUp={aiNotSetUp} onApplied={onApplied} onClose={onClose} />,
  );
  await screen.findByRole("button", { name: /^Apply \d/ });
  return { onApplied, onClose };
}

const askAi = () => fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));

beforeEach(() => {
  vi.mocked(apiFetch).mockReset();
});

it("opens on calculated amounts, without AI, and offers only rows that change the plan", async () => {
  await open([{ path: BASE_URL, body: BASE }]);
  expect(vi.mocked(apiFetch).mock.calls).toHaveLength(1);
  expect(within(screen.getByTestId("forecast-suggest-income")).getByLabelText("Apply Salary")).toBeChecked();
  // Already in the plan at this amount: nothing to apply.
  const dining = screen.getByTestId("forecast-suggest-row-2:expense");
  expect(dining).toHaveTextContent("In plan");
  expect(within(dining).queryByRole("checkbox")).toBeNull();
  expect(screen.getByTestId("forecast-suggest-fixed")).toHaveTextContent("Rent (expense)");
  expect(screen.getByRole("button", { name: "Apply 1 item" })).toBeEnabled();
});

it("raises an automatic item to what the period already has, and leaves out one too large to save", async () => {
  const big = "11000000000.00";
  await open([
    { path: BASE_URL, body: { ...BASE, suggestions: [{ ...SALARY, calculated_amount: big }], existing: [{ ...DINING, committed_amount: "950.00" }, RENT] } },
    { path: BULK_URL, method: "POST", body: PLAN },
  ]);
  const dining = screen.getByTestId("forecast-suggest-row-2:expense");
  expect(dining).toHaveTextContent(/950\.00.*In plan: .*200\.00.*This period already has this much\./);
  const salary = screen.getByTestId("forecast-suggest-row-1:income");
  expect(salary).toHaveTextContent("Too large to save");
  expect(within(salary).queryByRole("checkbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 item" }));
  await waitFor(() => expect(bodies(BULK_URL)).toEqual([
    { items: [{ category_id: 2, type: "expense", planned_amount: "950.00", expected_amount: "200.00" }] },
  ]));
});

it("raises an automatic item to a recurring bill added after it was planned, never a fixed one", async () => {
  await open([
    { path: BASE_URL, body: { ...BASE, suggestions: [], existing: [{ ...DINING, recurring_minimum: "350.00" }, { ...RENT, recurring_minimum: "1200.00" }] } },
    { path: BULK_URL, method: "POST", body: PLAN },
  ]);
  expect(screen.getByTestId("forecast-suggest-row-2:expense")).toHaveTextContent(
    /350\.00.*In plan: .*200\.00.*Based on your recurring items and recent history\./,
  );
  expect(screen.getByTestId("forecast-suggest-fixed")).toHaveTextContent(/950\.00/);
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 item" }));
  await waitFor(() => expect(bodies(BULK_URL)).toEqual([
    { items: [{ category_id: 2, type: "expense", planned_amount: "350.00", expected_amount: "200.00" }] },
  ]));
});

it("applies the AI amount and the new item in one request, and never the fixed one", async () => {
  const { onApplied, onClose } = await open([
    { path: BASE_URL, body: BASE },
    { path: AI_URL, method: "POST", body: AI_OK },
    { path: BULK_URL, method: "POST", body: PLAN },
  ]);
  fireEvent.change(screen.getByLabelText(/keep in mind/i), { target: { value: " less dining " } });
  askAi();
  await screen.findByText(/Lowered to 150\.00/);
  expect(bodies(AI_URL)).toEqual([{ period_start: "2026-08-01", instruction: "less dining" }]);
  expect(screen.getByTestId("forecast-suggest-row-2:expense")).toHaveTextContent(/In plan: .*200\.00/);
  expect(bodies(BULK_URL)).toEqual([]); // nothing saved yet

  fireEvent.click(screen.getByRole("button", { name: "Apply 2 items" }));
  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(onApplied).toHaveBeenCalledWith(PLAN);
  expect(bodies(BULK_URL)).toEqual([{ items: [
    { category_id: 1, type: "income", planned_amount: "3000.00", expected_amount: null },
    { category_id: 2, type: "expense", planned_amount: "150.00", expected_amount: "200.00" },
  ] }]);
});

it("leaves out a row the user skipped, also across an AI answer", async () => {
  await open([
    { path: BASE_URL, body: BASE },
    { path: AI_URL, method: "POST", body: AI_OK },
    { path: BULK_URL, method: "POST", body: PLAN },
  ]);
  fireEvent.click(screen.getByLabelText("Apply Salary"));
  expect(screen.getByRole("button", { name: "Apply 0 items" })).toBeDisabled();
  askAi();
  fireEvent.click(await screen.findByRole("button", { name: "Apply 1 item" }));
  await waitFor(() => expect(bodies(BULK_URL)).toEqual([
    { items: [{ category_id: 2, type: "expense", planned_amount: "150.00", expected_amount: "200.00" }] },
  ]));
});

it.each([
  ["the amount changed", { ...BASE, existing: [{ ...DINING, planned_amount: "210.00" }, RENT] }],
  ["the item became the user's own", { ...BASE, existing: [{ ...DINING, source: "manual" }, RENT] }],
  ["the item was replaced by another at the same amount", { ...BASE, existing: [{ ...DINING, item_id: 55 }, RENT] }],
  ["the item was removed", { ...BASE, existing: [RENT] }],
  ["the new item was added meanwhile", { ...BASE, suggestions: [], existing: [{ ...SALARY, item_id: 44, planned_amount: "2800.00", source: "manual" }, DINING, RENT] }],
  ["the period now has more than the chosen amount", { ...BASE, existing: [{ ...DINING, committed_amount: "180.00" }, RENT] }],
  ["a recurring bill now needs more than the chosen amount", { ...BASE, existing: [{ ...DINING, recurring_minimum: "180.00" }, RENT] }],
  ["the period now has more than a new item's amount", { ...BASE, suggestions: [{ ...SALARY, committed_amount: "3200.00" }] }],
  ["a new item's recurring amount went up", { ...BASE, suggestions: [{ ...SALARY, calculated_amount: "3200.00" }] }],
  ["the plan was finalized", { ...BASE, plan_status: "active" }],
])("saves nothing and reloads when %s", async (_why, changed) => {
  const { onClose } = await open([
    { path: BASE_URL, sequence: [BASE, changed] },
    { path: AI_URL, method: "POST", body: AI_OK },
    { path: BULK_URL, method: "POST", body: PLAN },
  ]);
  askAi();
  await screen.findByText(/Lowered to 150\.00/);
  fireEvent.click(screen.getByRole("button", { name: "Apply 2 items" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Nothing was saved"));
  expect(bodies(BULK_URL)).toEqual([]);
  expect(onClose).not.toHaveBeenCalled();
  expect(screen.queryByText(/Lowered to 150\.00/)).toBeNull();
});

it("reloads and says nothing was saved when the save finds a changed item", async () => {
  const changed = { ...BASE, existing: [{ ...DINING, planned_amount: "210.00", committed_amount: "260.00" }, RENT] };
  const { onApplied, onClose } = await open([
    { path: BASE_URL, sequence: [BASE, BASE, changed] },
    { path: BULK_URL, method: "POST", body: new ApiResponseError(409, "A plan item changed", "forecast_item_changed") },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 item" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Nothing was saved"));
  expect(screen.getByTestId("forecast-suggest-row-2:expense")).toHaveTextContent(/In plan: .*210\.00/);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole("button", { name: "Apply 2 items" })).toBeEnabled();
  expect(bodies(BULK_URL)).toHaveLength(1);
  expect(onApplied).not.toHaveBeenCalled();
  expect(onClose).not.toHaveBeenCalled();
});

it("shows the save's own error when reloading after a changed item fails", async () => {
  await open([
    { path: BASE_URL, sequence: [BASE, BASE, new Error("offline")] },
    { path: BULK_URL, method: "POST", body: new ApiResponseError(409, "A plan item changed", "forecast_item_changed") },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 item" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("A plan item changed");
});

it("says AI is not available and shows the calculated amounts", async () => {
  await open([
    { path: BASE_URL, body: BASE },
    { path: AI_URL, method: "POST", body: {
      ...AI_OK, source: "calculated", fallback_reason: "ai_dispatch_failed",
      suggestions: AI_OK.suggestions.map((s) => ({ ...s, suggested_amount: s.calculated_amount, suggested_by: "calculated" })),
    } },
  ]);
  askAi();
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("AI is not available right now"));
  expect(screen.getByRole("button", { name: "Apply 1 item" })).toBeEnabled();
});

it("says AI is not set up, without calling it, and still applies the calculated amounts", async () => {
  const { onApplied } = await open([
    { path: BASE_URL, body: BASE },
    { path: BULK_URL, method: "POST", body: PLAN },
  ], false, true);
  expect(screen.getByRole("status")).toHaveTextContent("AI is not set up for your organization. These are the calculated amounts.");
  expect(screen.queryByRole("button", { name: "Suggest with AI" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 item" }));
  await waitFor(() => expect(onApplied).toHaveBeenCalledWith(PLAN));
  expect(bodies(AI_URL)).toEqual([]);
});

it("keeps the window open with the reason when the save is refused", async () => {
  const { onApplied, onClose } = await open([
    { path: BASE_URL, body: BASE },
    { path: BULK_URL, method: "POST", body: new Error("Category type does not match") },
  ], false);
  expect(screen.queryByRole("button", { name: "Suggest with AI" })).toBeNull();
  expect(screen.getByRole("status")).toBeEmptyDOMElement();
  fireEvent.click(screen.getByRole("button", { name: "Apply 1 item" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Category type does not match");
  expect(onApplied).not.toHaveBeenCalled();
  expect(onClose).not.toHaveBeenCalled();
});

it("Hide balances masks the amounts and the AI's own words", async () => {
  await open([{ path: BASE_URL, body: BASE }, { path: AI_URL, method: "POST", body: AI_OK }]);
  askAi();
  await screen.findByText(/Lowered to 150\.00/);
  try {
    act(() => setBalancesHidden(true));
    expect(document.body.textContent).not.toMatch(/150\.00|200\.00|3,?000\.00|950\.00/);
  } finally {
    act(() => setBalancesHidden(false));
  }
});
