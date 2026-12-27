import { useState, type FormEvent } from "react";

import ConfirmModal from "@/components/ui/ConfirmModal";
import { apiFetch, extractErrorMessage } from "@/lib/api";
import { maskMoneyText, todayISO } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import { useAccounts } from "@/lib/hooks/use-accounts";
import { kinds, plansPath, tiers, type Plan, type PlanGoal } from "@/lib/plans";
import { btnPrimary, btnSecondary, card, error, input, label } from "@/lib/styles";

function AccountField({
  name,
  title,
  currency,
  selected,
  exclude,
  required,
}: {
  name: string;
  title: string;
  currency?: string;
  selected?: number | null;
  exclude?: number | null;
  required?: boolean;
}) {
  const { data, error: failed } = useAccounts();
  const accounts = data?.filter(
    (a) =>
      a.is_active &&
      a.id !== exclude &&
      (!currency || currency === a.currency) &&
      !["credit_card", "loan"].includes(a.account_type_slug ?? ""),
  );
  return (
    <label>
      <span className={label}>{title}</span>
      {accounts ? (
        <select className={input} name={name} defaultValue={selected ?? ""} required={required}>
          <option value="">{required ? "Choose an account" : "Choose later"}</option>
          {selected && !accounts.some((a) => a.id === selected) && (
            <option value={selected}>Unavailable account</option>
          )}
          {accounts.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name} ({a.currency})
            </option>
          ))}
        </select>
      ) : (
        <span role="status">{failed ? "Could not load accounts." : "Loading accounts…"}</span>
      )}
    </label>
  );
}

const money = { type: "number", min: "0.01", step: "0.01", max: "9999999999.99", className: input };
const rate = { type: "number", min: "-100", max: "100", step: "0.01", className: input, required: true };
const fields = "grid gap-4 sm:grid-cols-2";
const actions = "flex flex-wrap justify-end gap-2";

export function PlanForm({
  plan,
  onCancel,
  onSave,
}: {
  plan?: Plan;
  onCancel: () => void;
  onSave: (plan: Plan) => void;
}) {
  const active = plan?.status === "active";
  const [busy, setBusy] = useState(false);
  useBalancesHidden();
  const [problem, setProblem] = useState("");
  const [pending, setPending] = useState<FormData | null>(null);
  async function save(data: FormData) {
    setBusy(true);
    setProblem("");
    const name = String(data.get("name")).trim();
    const changes = {
      name,
      ...(!active || data.get("monthly_budget")
        ? { monthly_budget: data.get("monthly_budget") || null }
        : {}),
      birth_year: Number(data.get("birth_year")) || null,
      return_pct: data.get("return_pct"),
      inflation_pct: data.get("inflation_pct"),
      ...(data.has("funding_account_id") && {
        funding_account_id: Number(data.get("funding_account_id")) || null,
      }),
    };
    try {
      const path = plan ? plansPath + "/" + plan.id + (active ? "?confirm=true" : "") : plansPath;
      // A settings edit should not rewrite a housemate’s unrelated changes or trigger a rebudget.
      const body = plan
        ? Object.fromEntries(
            Object.entries(changes).filter(([field, value]) => plan[field as keyof Plan] !== value),
          )
        : changes;
      onSave(await apiFetch<Plan>(path, { method: plan ? "PATCH" : "POST", body: JSON.stringify(body) }));
    } catch (e) {
      const message = extractErrorMessage(e, "Could not save your plan.");
      setProblem(
        message === "set a currency scope to start a plan"
          ? "Your household needs a single currency before it can create a plan."
          : message,
      );
    } finally {
      setBusy(false);
      setPending(null);
    }
  }

  return (
    <>
      <form
        className={card + " space-y-4 p-5"}
        onSubmit={(event) => {
          event.preventDefault();
          const data = new FormData(event.currentTarget);
          if (active) setPending(data);
          else void save(data);
        }}
      >
        <h2 className="font-display text-xl">{plan ? "Plan settings" : "New shared draft"}</h2>
        {!plan && (
          <p className="text-sm text-text-secondary">
            Everyone in your household can see this draft. Only the name is required.
          </p>
        )}
        <div className={fields}>
          <label>
            <span className={label}>Plan name</span>
            <input
              className={input}
              name="name"
              required
              pattern=".*\S.*"
              maxLength={120}
              defaultValue={plan?.name}
              placeholder="A year abroad"
            />
          </label>
          <label>
            <span className={label}>Monthly budget {plan?.currency}</span>
            <input
              {...money}
              min="0"
              name="monthly_budget"
              required={active && plan.monthly_budget != null}
              defaultValue={plan?.monthly_budget ?? ""}
              placeholder="Optional"
            />
          </label>
          {!active && (
            <AccountField
              title="Funding account"
              name="funding_account_id"
              currency={plan?.currency}
              selected={plan?.funding_account_id}
            />
          )}
        </div>
        <details open={!!plan}>
          <summary className="cursor-pointer text-sm font-medium">Lifetime assumptions</summary>
          <p className="my-3 text-sm text-text-secondary">
            Projection, not advice. Leave birth year blank to see dates instead of ages.
          </p>
          <div className="grid gap-4 sm:grid-cols-3">
            <label>
              <span className={label}>Birth year</span>
              <input
                className={input}
                type="number"
                name="birth_year"
                min="1900"
                max={todayISO().slice(0, 4)}
                defaultValue={plan?.birth_year ?? ""}
                placeholder="Optional"
              />
            </label>
            <label>
              <span className={label}>Annual return (%)</span>
              <input {...rate} name="return_pct" defaultValue={plan?.return_pct ?? "0"} />
            </label>
            <label>
              <span className={label}>Annual inflation (%)</span>
              <input {...rate} name="inflation_pct" defaultValue={plan?.inflation_pct ?? "0"} />
            </label>
          </div>
        </details>
        {problem && (
          <p role="alert" className={error}>
            {maskMoneyText(problem)}
          </p>
        )}
        <div className={actions}>
          <button type="button" className={btnSecondary} disabled={busy} onClick={onCancel}>
            Cancel
          </button>
          <button className={btnPrimary} disabled={busy}>
            {plan ? "Save changes" : "Create draft"}
          </button>
        </div>
      </form>
      <ConfirmModal
        open={!!pending}
        title="Change an active plan?"
        variant="warning"
        submitting={busy}
        message="Changing the monthly budget affects real budgets. Try a new draft first if you are exploring options."
        confirmLabel="Update active plan"
        onConfirm={() => pending && void save(pending)}
        onCancel={() => !busy && setPending(null)}
      />
    </>
  );
}

export function GoalForm({
  plan,
  goal,
  onSave,
  onCancel,
}: {
  plan: Plan;
  goal?: PlanGoal;
  onSave: (goal: PlanGoal) => void;
  onCancel: () => void;
}) {
  const [kind, setKind] = useState<PlanGoal["kind"]>(goal?.kind ?? "monthly_spend");
  const [busy, setBusy] = useState(false);
  useBalancesHidden();
  const [problem, setProblem] = useState("");
  const saving = kind === "savings_target";
  const retiring = kind === "retirement";
  const monthly = kind === "monthly_spend";
  const lump = kind === "lump";

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    if ((saving || retiring) && !data.get("account_id")) {
      setProblem("Choose a goal account before saving.");
      return;
    }
    const changes = {
      name: String(data.get("name")).trim(),
      kind,
      tier: data.get("tier"),
      monthly_amount: data.get("monthly_amount") || null,
      target_amount: data.get("target_amount") || null,
      target_date: data.get("target_date") || null,
      ...(monthly || data.has("account_id") ? { account_id: Number(data.get("account_id")) || null } : {}),
    };
    setBusy(true);
    setProblem("");
    try {
      const path = plansPath + "/" + plan.id + "/goals" + (goal ? "/" + goal.id : "");
      onSave(
        await apiFetch<PlanGoal>(path, { method: goal ? "PATCH" : "POST", body: JSON.stringify(changes) }),
      );
    } catch (e) {
      setProblem(extractErrorMessage(e, "Could not save this goal."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className={card + " space-y-4 p-5"} onSubmit={submit}>
      <h3 className="font-display text-lg">{goal ? "Edit goal" : "Add a goal"}</h3>
      <div className={fields}>
        <label>
          <span className={label}>Goal name</span>
          <input
            className={input}
            name="name"
            required
            pattern=".*\S.*"
            maxLength={100}
            defaultValue={goal?.name}
          />
        </label>
        <label>
          <span className={label}>Priority</span>
          <select className={input} name="tier" defaultValue={goal?.tier}>
            {Object.entries(tiers).map(([v, title]) => (
              <option key={v} value={v}>
                {title}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span className={label}>Type of goal</span>
          <select
            className={input}
            value={kind}
            onChange={(e) => setKind(e.target.value as PlanGoal["kind"])}
          >
            {Object.entries(kinds).map(([v, title]) => (
              <option key={v} value={v}>
                {title}
              </option>
            ))}
          </select>
        </label>
        {!lump && (
          <label>
            <span className={label}>
              {retiring ? "Monthly retirement income" : "Monthly amount"} ({plan.currency})
            </span>
            <input
              {...money}
              name="monthly_amount"
              defaultValue={goal?.monthly_amount ?? ""}
              required={!saving}
            />
          </label>
        )}
        {(lump || saving) && (
          <label>
            <span className={label}>
              {saving ? "Savings target" : "Cost"} ({plan.currency})
            </span>
            <input {...money} name="target_amount" defaultValue={goal?.target_amount ?? ""} required />
          </label>
        )}
        <label>
          <span className={label}>
            {monthly ? "End date (optional)" : retiring ? "Retirement date" : "Target date"}
          </span>
          <input
            className={input}
            type="date"
            name="target_date"
            required={!monthly}
            defaultValue={goal?.target_date ?? ""}
          />
        </label>
        {!monthly && (
          <AccountField
            title={lump ? "Pay from (optional)" : "Goal account"}
            name="account_id"
            selected={goal?.account_id}
            exclude={plan.funding_account_id}
            currency={plan.currency}
            required={!lump}
          />
        )}
      </div>
      {saving && (
        <p className="text-sm text-text-secondary">
          Leave the monthly amount blank to see how much you would need to save. Only a monthly amount you
          enter creates transfers when you start.
        </p>
      )}
      {retiring && (
        <p className="text-sm text-text-secondary">
          The projection models this monthly withdrawal in today’s money. Starting the plan also schedules
          monthly transfers of this amount into the goal account until retirement.
        </p>
      )}
      {problem && (
        <p role="alert" className={error}>
          {maskMoneyText(problem)}
        </p>
      )}
      <div className={actions}>
        <button type="button" className={btnSecondary} disabled={busy} onClick={onCancel}>
          Cancel
        </button>
        <button className={btnPrimary} disabled={busy}>
          Save goal
        </button>
      </div>
    </form>
  );
}
