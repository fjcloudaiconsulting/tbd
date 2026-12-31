import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { SWRConfig } from "swr";

import PlansPage from "@/app/plans/page";
import { apiFetch, ApiResponseError } from "@/lib/api";
import { plansPath, type Plan } from "@/lib/plans";

const push = vi.fn();
let query = "";
let enabled = true;
let userId = 1;
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(query),
  useRouter: () => ({ push, replace: push }),
}));
vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => children,
}));
vi.mock("@/components/auth/AuthProvider", () => ({
  useAuth: () => ({ user: { id: userId, role: "member" }, loading: false, features: { plans: enabled } }),
}));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  apiFetch: vi.fn(),
}));
vi.mock("@/components/scenarios/PlanProjection", () => ({
  PlanLongView: () => <div>Lifetime</div>,
}));
vi.mock("@/components/scenarios/PlanOutlook", () => ({
  PlanOutlook: () => <div>Does it fit</div>,
}));

const draft: Plan = {
  id: 1,
  user_id: 1,
  name: "Time abroad",
  currency: "EUR",
  status: "draft",
  monthly_budget: "100.00",
  birth_year: null,
  return_pct: "0.00",
  inflation_pct: "0.00",
  funding_account_id: 6,
};
const goal = {
  id: 3,
  name: "Train pass",
  tier: "essential",
  kind: "monthly_spend",
  monthly_amount: "19.95",
  target_amount: null,
  enabled: true,
};
const other = { ...draft, id: 2, name: "House" };
const fetcher = vi.mocked(apiFetch);
let current: Plan;
let failure: Error | undefined;
const writes = () => fetcher.mock.calls.filter(([, opt]) => opt?.method);
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const renderPage = () =>
  render(
    <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
      <PlansPage />
    </SWRConfig>,
  );
beforeEach(() => {
  vi.clearAllMocks();
  current = draft;
  userId = 1;
  enabled = true;
  query = "open=1";
  failure = undefined;
  fetcher.mockImplementation(async (path, options) => {
    if (path === "/api/v1/accounts")
      return [{ id: 6, name: "Checking", is_active: true, currency: "EUR", account_type_slug: "bank" }];
    if (path === plansPath && !options?.method)
      return [current, other, { ...draft, id: 7, name: "Rent", status: "active" }, { id: 5, currency: null, name: "Only mine" }];
    if (path === plansPath + "/1/goals" && !options?.method) return [goal];
    if (path.startsWith(plansPath + "/1/purchase-schedule?")) return { everyday: { average_income: "0.00" } };
    if (path.startsWith(plansPath + "/projection?")) return {};
    if (path === plansPath + "/1/progress") return { goals: [], needs_attention: ["Check the account"] };
    if (failure) throw failure;
    if (path === plansPath && options?.method === "POST") return { ...draft, id: 4, name: "Moving" };
    if (path === plansPath + "/1/goals" && options?.method === "POST")
      return { id: 4, enabled: true, ...JSON.parse(String(options.body)) };
    if (path === plansPath + "/1/goals/3" && options?.method === "PATCH")
      return { ...goal, ...JSON.parse(String(options.body)) };
    if (path === plansPath + "/1/goals/3" && options?.method === "DELETE") return undefined;
    if (path === plansPath + "/1/start" && options?.method === "POST") return { ...draft, status: "active" };
    if (path === plansPath + "/1/finish" && options?.method === "POST")
      return { ...draft, status: "finished" };
    if (path === plansPath + "/1" && options?.method === "DELETE") return undefined;
    if (path === plansPath + "/1?confirm=true" && options?.method === "PATCH")
      return { ...current, monthly_budget: "350" };
    throw new Error("Unexpected request " + path);
  });
});

it("does not fetch when gated off and handles a stale entitlement", async () => {
  enabled = false;
  const first = renderPage();
  expect(screen.getByTestId("plans-feature-unavailable")).toBeInTheDocument();
  expect(fetcher).not.toHaveBeenCalled();
  first.unmount();
  enabled = true;
  fetcher.mockRejectedValueOnce(new ApiResponseError(404, "Not found"));
  renderPage();
  expect(await screen.findByTestId("plans-feature-unavailable")).toBeInTheDocument();
});

it("separates private simulations and sends only the shared draft fields", async () => {
  query = "";
  renderPage();
  expect(await screen.findByText("Time abroad")).toBeInTheDocument();
  expect(screen.queryByText("Only mine")).not.toBeInTheDocument();
  expect(screen.getByText("Older private simulations")).toHaveAttribute("href", "/plans/legacy");
  expect(screen.getByText("Compare drafts")).toHaveAttribute("href", "/plans/compare");
  click("New plan");
  await screen.findByText("Checking (EUR)");
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: "Moving" } });
  click("Create draft");
  await waitFor(() => expect(push).toHaveBeenCalledWith("/plans?open=4"));
  expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({
    name: "Moving",
    monthly_budget: null,
    birth_year: null,
    funding_account_id: null,
    return_pct: "0",
    inflation_pct: "0",
  });
});

it("previews a toggle across plans without writing and only saves the explicit choice", async () => {
  renderPage();
  await screen.findByText("Does it fit");
  const toggle = screen.getByRole("switch", { name: "Train pass" });
  expect(screen.getAllByText(/19.95/)).toHaveLength(2);
  fireEvent.click(toggle);
  expect(screen.queryByLabelText("Rent")).not.toBeInTheDocument(); // active: it always counts
  fireEvent.click(screen.getByLabelText("House"));
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(plansPath + "/1/purchase-schedule?off=3&with_plan=2"),
  );
  expect(writes()).toHaveLength(0);
  expect(screen.getByRole("button", { name: "Start plan" })).toBeDisabled();
  click("Save choice for Train pass");
  await waitFor(() => expect(screen.queryByText("Reset preview")).not.toBeInTheDocument());
  expect(writes()).toEqual([[plansPath + "/1/goals/3", { method: "PATCH", body: '{"enabled":false}' }]]);
});

it("asks for the long view only when the plan looks that far", async () => {
  const asked = () => fetcher.mock.calls.filter(([path]) => path.startsWith(plansPath + "/projection?"));
  const first = renderPage();
  await screen.findByText("Does it fit");
  expect(asked()).toHaveLength(0);
  expect(screen.queryByText("Lifetime")).not.toBeInTheDocument();
  first.unmount();
  current = { ...draft, birth_year: 1985 };
  renderPage();
  await screen.findByText("Lifetime");
  expect(asked()).toEqual([[plansPath + "/projection?plan_id=1&lifetime=true"]]);
});

it("keeps other members read-only, including during a preview", async () => {
  userId = 8;
  renderPage();
  await screen.findByText("Does it fit");
  fireEvent.click(screen.getByRole("switch", { name: "Train pass" }));
  expect(
    screen.queryByRole("button", { name: /start plan|add goal|edit|delete|save choice|plan settings/i }),
  ).not.toBeInTheDocument();
  expect(writes()).toHaveLength(0);
});

it("confirms real effects and keeps a refused start in draft", async () => {
  renderPage();
  await screen.findByText("Does it fit");
  click("Start plan");
  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveTextContent("Enabled goals can schedule real expenses or transfers.");
  expect(dialog).toHaveTextContent("The plan gets a budget only if you set a monthly budget or it schedules expenses.");
  expect(dialog).toHaveTextContent("You cannot return to a draft.");
  expect(writes()).toHaveLength(0);
  failure = new ApiResponseError(409, "Choose another account", "plan_account_taken");
  fireEvent.click(within(screen.getByRole("dialog")).getByText("Start plan"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Choose another account");
  expect(screen.getByText("Draft")).toBeInTheDocument();
  failure = undefined;
  click("Start plan");
  fireEvent.click(within(screen.getByRole("dialog")).getByText("Start plan"));
  await screen.findByText("Check the account");
  expect(screen.queryByRole("switch")).not.toBeInTheDocument();
  click("Finish plan");
  fireEvent.click(within(screen.getByRole("dialog")).getByText("Finish plan"));
  await screen.findByText("Finished");
  expect(screen.queryByText("Edit active plan")).not.toBeInTheDocument();
  click("Delete plan");
  fireEvent.click(within(screen.getByRole("dialog")).getByText("Delete plan"));
  await waitFor(() => expect(push).toHaveBeenCalledWith("/plans"));
  expect(writes().map(([path]) => path)).toEqual(
    ["/start", "/start", "/finish", ""].map((s) => plansPath + "/1" + s),
  );
});

it("requires confirmation for active edits and leaves funding unchanged", async () => {
  current = { ...draft, status: "active" };
  renderPage();
  await screen.findByText("Check the account");
  click("Edit active plan");
  fireEvent.change(screen.getByLabelText(/Monthly budget/), { target: { value: "350" } });
  click("Save changes");
  fireEvent.click(within(screen.getByRole("dialog")).getByText("Cancel"));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(writes()).toHaveLength(0);
  click("Save changes");
  click("Update active plan");
  await screen.findByText(/350.00 monthly budget/);
  expect(writes()[0][0]).toBe(plansPath + "/1?confirm=true");
  expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({ monthly_budget: "350" });
});

it("keeps one-time totals separate from monthly goals when adding, editing and removing", async () => {
  renderPage();
  await screen.findByText("Does it fit");
  click("Add goal");
  fireEvent.change(screen.getByLabelText("Goal name"), { target: { value: "Visa" } });
  fireEvent.change(screen.getByLabelText("Type of goal"), { target: { value: "lump" } });
  fireEvent.change(screen.getByLabelText("Cost (EUR)"), { target: { value: "135.50" } });
  fireEvent.change(screen.getByLabelText("Target date"), { target: { value: "2030-01-02" } });
  click("Save goal");
  await screen.findByText("€19.95 / month · €135.50 one-time");
  expect(JSON.parse(String(writes()[0][1]?.body))).toMatchObject({
    name: "Visa",
    kind: "lump",
    monthly_amount: null,
    target_amount: "135.50",
    target_date: "2030-01-02",
  });
  click("Edit Train pass");
  fireEvent.change(screen.getByLabelText("Priority"), { target: { value: "want" } });
  click("Save goal");
  await screen.findByText("Want");
  click("Remove Train pass");
  expect(writes()).toHaveLength(2);
  click("Remove goal");
  await waitFor(() => expect(screen.queryByText("Want")).not.toBeInTheDocument());
  expect(writes()[2]).toEqual([plansPath + "/1/goals/3", { method: "DELETE" }]);
});

it("keeps a failed draft form open and explains the currency requirement", async () => {
  query = "";
  renderPage();
  fireEvent.click(await screen.findByText("New plan"));
  await screen.findByText("Checking (EUR)");
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: "Moving" } });
  failure = new ApiResponseError(422, "set a currency scope to start a plan");
  click("Create draft");
  expect(await screen.findByRole("alert")).toHaveTextContent("single currency");
  expect(screen.getByLabelText("Plan name")).toHaveValue("Moving");
  expect(push).not.toHaveBeenCalled();
});
