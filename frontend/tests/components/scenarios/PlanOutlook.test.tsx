import { cleanup, render, screen } from "@testing-library/react";

import { PlanOutlook } from "@/components/scenarios/PlanOutlook";
import { setBalancesHidden } from "@/lib/format";
import type { PurchaseSchedule } from "@/lib/plans";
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

const iso = (i: number, day: number) =>
  `${2027 + Math.floor(i / 12)}-${String((i % 12) + 1).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
/** 24 months from January 2027, `left` more each month without the plan. */
const periods = (left: number, plan = (_: number) => 0) =>
  Array.from({ length: 24 }, (_, i) => ({
    start: iso(i, 1),
    end: iso(i, 28),
    everyday_spending: String(500 * (i + 1)),
    everyday_income: "0.00",
    without_plan: String(1000 + left * (i + 1)),
    with_plan: String(1000 + left * (i + 1) - plan(i)),
  }));

const sofa: PurchaseSchedule["purchases"][number] = {
  goal_id: 7, name: "Sofa", target_date: "2027-06-10", price: "900.00", paid: "0.00", saved: "0.00",
  needed: "900.00", status: "fits", ready_by: "2027-03-28", missing: "0.00", balance_after: "2500.00",
};
const base: PurchaseSchedule = {
  plan_id: 1, currency: "EUR", buffer: "1000.00", buffer_is_default: true, answer: "fits", reasons: [],
  everyday: {
    basis: "average", history_months: 9, average_spending: "500.00", average_income: "0.00",
    average_net: "-500.00", recent_net: "-510.00", used_net: "-500.00",
  },
  periods: periods(400, (i) => (i >= 5 ? 900 : 0)), purchases: [sofa], unpriced_goal_ids: [], plan_monthly: "0.00",
  extra_monthly: "0.00", year_ahead: { monthly: "400.00", total: "4800.00", short: [] }, over_funded_goal_ids: [],
  history: [{ on: "2026-11-30", balance: "800.00" }, { on: "2026-12-31", balance: "1000.00" }],
  rising: [], checks: [],
};
const reason = (over: Partial<PurchaseSchedule["reasons"][number]>) => ({
  code: "late" as const, goal_id: 7, amount: null, on: null, ...over,
});

function show(over: Partial<PurchaseSchedule> = {}) {
  return render(
    <PlanOutlook schedule={{ ...base, ...over }} names={new Map([[7, "Sofa"], [8, "Lamp"], [9, "Rug"]])} />,
  );
}

it("says a plan fits, what is left a month and when the money is there", () => {
  const { container } = show();
  expect(screen.getByRole("heading", { name: /This plan fits/ })).toHaveTextContent("Fits");
  expect(screen.getByText("Left each month without this plan").nextSibling).toHaveTextContent("€400.00");
  expect(container).toHaveTextContent("Everyday spending is about €500.00 a month, from your last 9 months. It is already taken off.");
  const purchase = screen.getByText("1. Sofa").closest("li")!;
  expect(purchase).toHaveTextContent(/€900\.00 on .*2027/);
  expect(purchase).toHaveTextContent(/The money is there by .*Mar.*2027/);
  expect(purchase).toHaveTextContent("You would have €2,500.00 at the end of that period.");
  expect(screen.queryByText("What would help")).toBeNull();
  expect(container.textContent).not.toMatch(/left over|money without a plan/);
});

it("draws the past, both futures, and each purchase by its number", () => {
  const lamp = { ...sofa, goal_id: 8, name: "Lamp" };
  const later = { ...sofa, goal_id: 9, name: "Rug", target_date: "2027-09-02" };
  const { container } = show({ purchases: [sofa, lamp, later] });
  expect(container.querySelectorAll(".recharts-line-curve")).toHaveLength(3);
  expect(container.querySelectorAll(".recharts-reference-dot")).toHaveLength(2);
  expect(screen.getByText("1, 2")).toBeInTheDocument();
  expect(screen.getByText("3")).toBeInTheDocument();
  expect(screen.getByRole("img")).toHaveAccessibleName(
    "By Dec 2028 you would have €9,700.00 with this plan, and €10,600.00 if nothing changes.",
  );
});

it("does not blame a one-time purchase for a household that spends more than it earns", () => {
  const { container } = show({
    answer: "not_yet", periods: periods(-100), extra_monthly: "137.50",
    purchases: [{ ...sofa, status: "not_yet", ready_by: null, missing: "900.00" }],
    reasons: [reason({ code: "missing", amount: "900.00" })],
  });
  expect(screen.getByRole("heading", { name: /does not fit yet/ })).toBeInTheDocument();
  expect(screen.getByText("Even without this plan, you spend about €100.00 a month more than comes in.")).toBeInTheDocument();
  expect(container).toHaveTextContent(/drops below zero by .*2027, even without this plan/);
  expect(screen.getByText(/About €137\.50 more each month/)).toBeInTheDocument();
  expect(container.textContent).not.toMatch(/[Ll]ower a goal|switch one off|need more than/);
});

it("names the plan when it is the plan that empties the account", () => {
  const { container } = show({
    answer: "not_yet", plan_monthly: "700.00", extra_monthly: "300.00", purchases: [],
    periods: periods(400, (i) => 700 * (i + 1)),
    reasons: [reason({ code: "below_buffer", goal_id: null, amount: "7200.00", on: "2028-12-28" })],
  });
  expect(screen.getByText("This plan’s monthly amounts").nextSibling).toHaveTextContent("€700.00");
  expect(container).toHaveTextContent(/With this plan it drops below zero by .*Apr.*2027/);
  expect(container.textContent).not.toMatch(/[Ee]ven without this plan/);
  expect(screen.queryByText("Your purchases, in order")).toBeNull();
});

it("puts missing income first, with a link to Recurring", () => {
  const { container } = show({ checks: ["no_income"], answer: "not_yet", periods: periods(-100) });
  const text = container.textContent!;
  expect(text.indexOf("No regular income found")).toBe(0);
  expect(text.indexOf("No regular income found")).toBeLessThan(text.indexOf("drops below zero"));
  expect(screen.getByRole("link", { name: "Recurring" })).toHaveAttribute("href", "/recurring");
});

it("says when the recurring income did not come in", () => {
  show({ checks: ["income_not_seen"] });
  expect(screen.getByRole("status")).toHaveTextContent("does not show up in recent months");
});

it("counts on the recent months when they are worse, and says so", () => {
  const { container } = show({
    everyday: { ...base.everyday, basis: "recent", used_net: "-800.00", recent_net: "-800.00" },
  });
  expect(container).toHaveTextContent("Your last three months were about €300.00 a month worse than your 9 months average");
});

it("offers what would help: money, a later date, and what went up", () => {
  show({
    answer: "not_yet", extra_monthly: "120.00", reasons: [reason({ on: "2027-08-28" })],
    purchases: [{ ...sofa, status: "not_yet", ready_by: "2027-08-28" }],
    rising: [{ category_id: 1, name: "Food", usual: "400.00", recent: "600.00" }],
  });
  expect(screen.getByText(/^Sofa: The money is there by .*Aug.*2027, after its date\.$/)).toBeInTheDocument();
  const box = screen.getByText("Either of these would be just enough").parentElement!;
  expect(box).toHaveTextContent("About €120.00 more each month");
  expect(box).toHaveTextContent(/Later dates: Sofa after .*Aug.*2027/);
  expect(box).toHaveTextContent("Food: €600.00 a month, usually €400.00");
});

it("does not promise that later dates are enough when another purchase is never paid", () => {
  show({
    answer: "not_yet", extra_monthly: "120.00",
    reasons: [reason({ on: "2027-08-28" }), reason({ code: "missing", goal_id: 8, amount: "50.00" })],
    purchases: [
      { ...sofa, status: "not_yet", ready_by: "2027-08-28" },
      { ...sofa, goal_id: 8, name: "Lamp", status: "not_yet", ready_by: null },
    ],
  });
  expect(screen.getByText("What would help").parentElement).not.toHaveTextContent("Later dates");
});

it("says that the money already there is not used, next to the answer", () => {
  show();
  expect(screen.getByText(/paid from new money only/)).toBeInTheDocument();
});

it.each([
  [reason({ code: "same_period", on: "2027-06-28" }), /^The money is there by .*Jun.*2027, but maybe not on its date/],
  [reason({ code: "small_margin" }), "Late if you spend 10% more and earn 10% less than usual."],
  [reason({ code: "small_margin", goal_id: null }), "The monthly amounts no longer fit if you spend 10% more and earn 10% less than usual."],
  [reason({ code: "after_outlook", amount: "50.00" }), "Its date is more than 24 months away. €50.00 is not covered yet."],
  [reason({ code: "after_outlook", amount: "0.00" }), "Its date is more than 24 months away, so this can still change."],
  [reason({ code: "no_price", goal_id: 9 }), "Rug has no price, so it is not counted."],
  [reason({ code: "short_history", goal_id: null }), /less than three months of history/],
])("explains why it is tight: %#", (r, text) => {
  show({ answer: "tight", purchases: [{ ...sofa, status: "tight" }], reasons: [r] });
  expect(screen.getAllByText(text).length).toBeGreaterThan(0);
});

it("shows a paid purchase without a date or a balance, and what is already saved for another", () => {
  show({
    purchases: [
      { ...sofa, status: "paid", ready_by: null, needed: "0.00", paid: "900.00", balance_after: null },
      { ...sofa, goal_id: 8, name: "Lamp", saved: "50.00", needed: "850.00" },
    ],
  });
  expect(screen.getByText("1. Sofa").closest("li")).toHaveTextContent(/^1\. SofaPaid€900\.00 on .*2027$/);
  expect(screen.getByText("2. Lamp").closest("li")).toHaveTextContent("€50.00 already paid or saved");
});

it("says how far below zero a household without a buffer ends", () => {
  show({ answer: "not_yet", buffer: "0.00", purchases: [],
    reasons: [reason({ code: "below_buffer", goal_id: null, amount: "40.00", on: "2027-04-28" })] });
  expect(screen.getByText(/By .*Apr.*2027.* you would be €40\.00 below zero\./)).toBeInTheDocument();
});

it("asks for something to pay for when the plan is empty", () => {
  show({ answer: null, purchases: [] });
  expect(screen.getByRole("heading", { name: "Nothing to pay for yet" })).toBeInTheDocument();
});

it("masks every amount when balances are hidden", () => {
  setBalancesHidden(true);
  const { container } = show({
    answer: "not_yet", extra_monthly: "120.00", periods: periods(-100),
    reasons: [reason({ code: "missing", amount: "900.00" })],
    purchases: [{ ...sofa, status: "not_yet", saved: "10.00" }],
    rising: [{ category_id: 1, name: "Food", usual: "400.00", recent: "600.00" }],
  });
  expect(container.textContent! + screen.getByRole("img").getAttribute("aria-label")).not.toMatch(/\d\.\d\d/);
});
