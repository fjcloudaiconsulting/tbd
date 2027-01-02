export const plansPath = "/api/v1/scenarios";

export interface Plan {
  id: number;
  user_id: number;
  name: string;
  status: "draft" | "active" | "finished";
  currency: string;
  monthly_budget: string | null;
  birth_year: number | null;
  return_pct: string;
  inflation_pct: string;
  funding_account_id: number | null;
}

export const tiers = { essential: "Essential", want: "Want", dream: "Dream" };
export const kinds = {
  lump: "One-time expense",
  monthly_spend: "Monthly expense",
  savings_target: "Savings target",
  retirement: "Retirement",
};

export interface PlanGoal {
  id: number;
  org_id: number;
  scenario_id: number;
  name: string;
  tier: keyof typeof tiers;
  kind: keyof typeof kinds;
  target_amount: string | null;
  target_date: string | null;
  monthly_amount: string | null;
  enabled: boolean;
  sort_order: number;
  category_id: number | null;
  account_id: number | null;
  start_balance: string | null;
  funding_recurring_id: number | null;
  created_at: string;
  updated_at: string;
}

type Series = [string, string][];
export interface PlanProjectionResponse {
  currency: string;
  actual: Series;
  with_plans: Series;
  goal_accounts: Record<number, Series>;
  months: {
    month: string;
    free_pool_net: string;
    surplus_ex_plans: string;
    allocated: string;
    under_over: string;
    annualised: string;
  }[];
  overlays: {
    plan_id: number;
    goal_id: number | null;
    month: string;
    on: string;
    amount: string;
    goal_account_id: number | null;
    from_pool: boolean;
  }[];
  over_funded: {
    plan_id: number;
    goal_id: number | null;
    month: string;
    excess: string;
  }[];
  lifetime: {
    months: string[];
    ages: (number | null)[];
    nominal: string[];
    real: string[];
    goal_accounts: Record<number, string[]>;
    depletion_month: string | null;
    depletion_age: number | null;
    required: { goal_id: number; monthly: string | null }[];
  } | null;
}

/** GET /scenarios/{id}/purchase-schedule: whether a plan fits, and when. */
export interface PurchaseSchedule {
  plan_id: number;
  currency: string;
  buffer: string;
  buffer_is_default: boolean;
  answer: "fits" | "tight" | "not_yet" | null;
  reasons: {
    code:
      | "missing"
      | "late"
      | "same_period"
      | "small_margin"
      | "after_outlook"
      | "no_price"
      | "short_history"
      | "below_buffer";
    goal_id: number | null;
    amount: string | null;
    on: string | null;
  }[];
  everyday: {
    basis: "average" | "recent" | "not_compared";
    history_months: number;
    average_spending: string;
    average_income: string;
    average_net: string;
    recent_net: string | null;
    used_net: string;
  };
  /** 24 billing periods; amounts are what is there at each one's end, the
   *  everyday ones what is counted up to it. */
  periods: {
    start: string;
    end: string;
    everyday_spending: string;
    everyday_income: string;
    without_plan: string;
    with_plan: string;
  }[];
  purchases: {
    goal_id: number;
    name: string;
    target_date: string | null;
    price: string;
    paid: string;
    saved: string;
    needed: string;
    status: "paid" | "fits" | "tight" | "not_yet";
    ready_by: string | null;
    missing: string;
    balance_after: string | null;
  }[];
  unpriced_goal_ids: number[];
  plan_monthly: string;
  extra_monthly: string;
  /** The 12 periods after the current one: what is left after everyday money and
   *  this plan's monthly amounts, without its purchases. `short`: the periods that end with less. */
  year_ahead: { monthly: string; total: string; short: string[] };
  over_funded_goal_ids: number[];
  history: { on: string; balance: string }[];
  rising: { category_id: number; name: string; usual: string; recent: string }[];
  checks: ("no_income" | "income_not_seen")[];
}

export function projectionPath(ids: number[]) {
  const params = new URLSearchParams();
  for (const id of ids) params.append("plan_id", String(id));
  return plansPath + "/projection?" + params;
}
