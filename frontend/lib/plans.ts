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

export function projectionPath(ids: number[], compare = false) {
  const params = new URLSearchParams();
  for (const id of ids) params.append("plan_id", String(id));
  return plansPath + "/projection" + (compare ? "/compare" : "") + "?" + params;
}
