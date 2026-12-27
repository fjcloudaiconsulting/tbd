import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { PlanProjection } from "@/components/scenarios/PlanProjection";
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

const month = (m: string, under_over: string) => ({
  month: m, free_pool_net: "0", surplus_ex_plans: "0", allocated: "0", under_over,
  annualised: String(Number(under_over) * 12),
});
// Month 0 is partial and wildly different: it must not reach the yearly figure.
const months = (value: string) => [
  month("2027-01-01", "-9999.00"),
  ...Array.from({ length: 14 }, (_, i) =>
    month(`${2027 + Math.floor((i + 1) / 12)}-${String(((i + 1) % 12) + 1).padStart(2, "0")}-01`, value)),
];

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
  goal_accounts: {}, months: months("100.00"), overlays: [], over_funded: [], lifetime: null,
};

// 1985 to 2085, one row a year is enough: the component indexes, it does not count months.
const lifetime = (over: object = {}) => ({
  months: ["2027-01-01", "2035-01-01", "2045-01-01"], ages: [42, 50, 60],
  nominal: ["1000.00", "400.00", "-250.00"], real: ["1000.00", "400.00", "-250.00"],
  goal_accounts: {}, depletion_month: "2045-01-01", depletion_age: 60, required: [], ...over,
});

function show(projection: Partial<PlanProjectionResponse> = {}, props: object = {}) {
  const onWithPlansChange = vi.fn();
  const view = render(
    <PlanProjection projection={{ ...base, ...projection }} goals={[goal({})]} withPlans
      onWithPlansChange={onWithPlansChange} {...props} />,
  );
  return { ...view, onWithPlansChange };
}

describe("PlanProjection", () => {
  it("switches the whole panel between Actual and With plans", () => {
    const { container, onWithPlansChange } = show();
    expect(screen.getByRole("button", { name: "With plans" })).toHaveAttribute("aria-pressed", "true");
    expect(container.querySelectorAll(".recharts-line-curve")).toHaveLength(2);
    expect(screen.getByText(/€3,800\.00 in Dec 2028, €1,200\.00 less than/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Actual" }));
    expect(onWithPlansChange).toHaveBeenCalledWith(false);
  });

  it.each([false, true])("states what the projection counts (withPlans=%s)", (on) => {
    show({}, { withPlans: on });
    const note = screen.getByTestId("plan-projection-scope");
    expect(note).toHaveTextContent(
      "This counts your recurring income and expenses and your pending payments",
    );
    expect(note.querySelector("a")).toHaveAttribute("href", "/recurring");
  });

  it("says the long view carries recurring income and expenses, not the books", () => {
    show({ lifetime: lifetime() });
    expect(
      screen.getByText(/A projection, not advice\. It carries your recurring income and expenses forward/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/today's income and spending/)).toBeNull();
  });

  it("shows only the books on Actual", () => {
    const { container } = show({ lifetime: lifetime() }, { withPlans: false });
    expect(container.querySelectorAll(".recharts-line-curve")).toHaveLength(1);
    expect(screen.getByText(/€5,000\.00 in Dec 2028\./)).toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByText("The long view")).toBeNull();
  });

  it("names money left without a plan, over the next 12 full months", () => {
    show();
    expect(screen.getByRole("status")).toHaveTextContent("You have money without a plan");
    expect(screen.getByRole("status")).toHaveTextContent("€100.00 a month is left over, €1,200.00 over the next year");
  });

  it("names plans that need more than is free", () => {
    show({ months: months("-50.00") });
    expect(screen.getByRole("status")).toHaveTextContent("Your plans need more than you have free");
    expect(screen.getByRole("status")).toHaveTextContent("€50.00 a month, €600.00 over the next year");
  });

  it("still names the short months of a year that ends ahead", () => {
    const m = months("100.00");
    m[3] = month("2027-04-01", "-20.00");
    show({ months: m });
    expect(screen.getByRole("status")).toHaveTextContent("One month still falls short, starting in Apr 2027");
  });

  it("says every month is planned only when none falls short", () => {
    const { unmount } = show({ months: months("0.00") });
    expect(screen.getByRole("status")).toHaveTextContent("Every month is fully planned");
    unmount();
    const m = months("0.00");
    m[3] = month("2027-04-01", "-50.00");
    m[4] = month("2027-05-01", "50.00");
    show({ months: m });
    expect(screen.getByRole("status")).toHaveTextContent("Your plans fit over the year, but not every month");
    expect(screen.getByRole("status")).toHaveTextContent("One month still falls short, starting in Apr 2027");
    expect(screen.getByRole("status")).not.toHaveTextContent("Every month is fully planned");
  });

  it("says one-time expenses are outside the monthly figure", () => {
    show({}, { goals: [goal({ kind: "lump" })] });
    expect(screen.getByRole("status")).toHaveTextContent("One-time expenses are not counted here");
  });

  it("says when the balance drops below zero", () => {
    show({ with_plans: [["2027-01-10", "10.00"], ["2027-05-02", "-1.00"], ["2028-12-31", "9.00"]] });
    expect(screen.getByText("The balance drops below zero in May 2027.")).toBeInTheDocument();
  });

  it("says when and at what age the money runs out, on an age axis", () => {
    const { container } = show({ lifetime: lifetime() });
    expect(screen.getByText("Your money runs out in Jan 2045, at age 60.")).toBeInTheDocument();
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
    expect(screen.getByText("Your money lasts through 2040.")).toBeInTheDocument();
    expect(container).toHaveTextContent("2030");
    expect(container).not.toHaveTextContent("Age ");
  });

  it("does not claim the goal accounts run out", () => {
    show({ goal_accounts: { 3: [] }, lifetime: lifetime() });
    expect(screen.getByText(/^The money outside your goal accounts runs out/)).toBeInTheDocument();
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
