import { cleanup, render, screen } from "@testing-library/react";

import { PlanLongView, ProjectionScopeNote } from "@/components/scenarios/PlanProjection";
import { setBalancesHidden } from "@/lib/format";
import type { PlanGoal, PlanProjectionResponse } from "@/lib/plans";
import { renderChartsWithReducedMotion } from "@/tests/utils/recharts";

vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});
renderChartsWithReducedMotion();
// Unmount first: the reset re-renders every mounted money component outside act().
afterEach(() => {
  cleanup();
  setBalancesHidden(false);
});

const goal = (over: Partial<PlanGoal>): PlanGoal => ({
  id: 7, org_id: 1, scenario_id: 1, name: "House", tier: "want", kind: "savings_target",
  target_amount: "1000.00", target_date: "2030-01-01", monthly_amount: null, enabled: true,
  sort_order: 0, category_id: null, account_id: 3, start_balance: null,
  funding_recurring_id: null, created_at: "", updated_at: "", ...over,
});

const base: PlanProjectionResponse = {
  currency: "EUR",
  actual: [["2027-01-10", "1000.00"], ["2028-12-31", "5000.00"]],
  with_plans: [["2027-01-10", "1000.00"], ["2028-12-31", "3800.00"]],
  goal_accounts: {}, months: [], overlays: [], over_funded: [], lifetime: null,
};

// 1985 to 2085, one row a year is enough: the component indexes, it does not count months.
const lifetime = (over: object = {}) => ({
  months: ["2027-01-01", "2035-01-01", "2045-01-01"], ages: [42, 50, 60],
  nominal: ["1000.00", "400.00", "-250.00"], real: ["1000.00", "400.00", "-250.00"],
  goal_accounts: {}, depletion_month: "2045-01-01", depletion_age: 60, required: [], ...over,
});

function show(projection: Partial<PlanProjectionResponse> = {}) {
  return render(<PlanLongView projection={{ ...base, ...projection }} goals={[goal({})]} />);
}

describe("PlanLongView", () => {
  it("shows nothing without a lifetime", () => {
    expect(show().container).toBeEmptyDOMElement();
  });

  it("says the long view carries recurring income and expenses, not the books", () => {
    show({ lifetime: lifetime() });
    expect(
      screen.getByText(/A projection, not advice\. It carries your recurring income and expenses forward/),
    ).toBeInTheDocument();
    expect(screen.getByText(/does not count everyday spending/)).toBeInTheDocument();
  });

  it("says when and at what age the money runs out, on an age axis", () => {
    const { container } = show({ lifetime: lifetime() });
    expect(screen.getByText("Counting recurring items only, your money runs out in Jan 2045, at age 60.")).toBeInTheDocument();
    expect(container).toHaveTextContent("Runs out");
    expect(container).toHaveTextContent("Age 50");
  });

  it("falls back to a date axis without a birth year", () => {
    const { container } = show({
      lifetime: lifetime({
        months: ["2027-01-01", "2030-01-01", "2040-01-01"], ages: [null, null, null],
        nominal: ["1.00", "2.00", "3.00"], real: ["1.00", "2.00", "3.00"],
        depletion_month: null, depletion_age: null,
      }),
    });
    expect(screen.getByText("Counting recurring items only, your money lasts through 2040.")).toBeInTheDocument();
    expect(container).toHaveTextContent("2030");
    expect(container).not.toHaveTextContent("Age ");
  });

  it("names the income it leaves out, and only when there is some", () => {
    const projection = { ...base, lifetime: lifetime() };
    const { rerender } = render(<PlanLongView projection={projection} goals={[]} leftOutIncome={2500} />);
    // Before the "runs out" line: it explains it.
    const missing = screen.getByText(/About €2,500\.00 a month of your income is not a recurring item/);
    expect(missing.compareDocumentPosition(screen.getByText(/runs out in/))).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(screen.getByRole("link", { name: "Recurring" })).toHaveAttribute("href", "/recurring");
    rerender(<PlanLongView projection={projection} goals={[]} leftOutIncome={0} />);
    expect(screen.queryByText(/is not a recurring item/)).not.toBeInTheDocument();
  });

  it("does not claim the goal accounts run out", () => {
    show({ goal_accounts: { 3: [] }, lifetime: lifetime() });
    expect(screen.getByText(/the money outside your goal accounts runs out/)).toBeInTheDocument();
  });

  it.each([
    ["250.00", "needs €250.00 more every month to be ready in time."],
    ["0.00", "is on track with what you already set aside."],
    [null, "falls short, and there is no month left to save. Give it a later date."],
  ])("states the required contribution %s as a sentence", (monthly, text) => {
    show({ lifetime: lifetime({ required: [{ goal_id: 7, monthly }] }) });
    expect(screen.getByText("House").closest("li")).toHaveTextContent(`House ${text}`);
  });

  it("masks every amount when balances are hidden", () => {
    setBalancesHidden(true);
    const { container } = show({ lifetime: lifetime({ required: [{ goal_id: 7, monthly: "250.00" }] }) });
    const labels = screen.getAllByRole("img").map((n) => n.getAttribute("aria-label")).join(" ");
    expect(container.textContent + labels).not.toMatch(/\d\.\d\d/);
  });
});

it("says what the compare page's projection leaves out", () => {
  render(<ProjectionScopeNote />);
  const note = screen.getByTestId("plan-projection-scope");
  expect(note).toHaveTextContent("This counts your recurring income and expenses and your pending payments");
  expect(note).toHaveTextContent("It does not count everyday spending");
  expect(note.querySelector("a")).toHaveAttribute("href", "/recurring");
});
