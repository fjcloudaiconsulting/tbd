import { useEffect, useState } from "react";
import useSWR from "swr";

import { PlanProjection } from "@/components/scenarios/PlanProjection";
import ConfirmModal from "@/components/ui/ConfirmModal";
import Switch from "@/components/ui/Switch";
import { apiFetch, extractErrorMessage } from "@/lib/api";
import { formatMoney, maskMoneyText } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import {
  kinds,
  plansPath,
  projectionPath,
  tiers,
  type Plan,
  type PlanGoal,
  type PlanProjectionResponse,
} from "@/lib/plans";
import { btnDanger, btnPrimary, btnSecondary, card, error, warning } from "@/lib/styles";
import { GoalForm, PlanForm } from "./PlanForms";

type Progress = {
  needs_attention: string[];
  goals: { goal_id: number; saved: string | null; spent: string | null }[];
};
type Action = "Start" | "Finish" | "Delete" | "Remove goal";

const messages = {
  Start:
    "Starting creates or links a category and tag. Enabled goals can schedule real expenses or transfers. The plan gets a budget only if you set a monthly budget or it schedules expenses. To add its costs to a forecast you already made, refresh that forecast. You cannot return to a draft.",
  Finish:
    "Future funding and later budgets will stop. This period’s budget and your history stay. The finished plan will be read-only.",
  Delete:
    "This permanently removes the plan and all its goals. Future funding and later budgets stop. Current and past budgets, accounts and transactions stay.",
  "Remove goal": "This permanently removes the goal from this shared draft.",
};

function total(goals: PlanGoal[], currency: string) {
  // Monthly contributions and one-time costs have different units.
  const amounts = (field: "monthly_amount" | "target_amount") =>
    goals.reduce((sum, goal) => sum + Math.round(Number(goal[field]) * 100), 0) / 100;
  const monthly = amounts("monthly_amount");
  const targets = amounts("target_amount");
  return [
    monthly && formatMoney(monthly, currency) + " / month",
    targets && formatMoney(targets, currency) + " in targets",
  ]
    .filter(Boolean)
    .join(" · ");
}

export function PlanEditor({
  plan,
  plans,
  canEdit,
  onChange,
}: {
  plan: Plan;
  plans: Plan[];
  canEdit: boolean;
  onChange: (plan: Plan, remove?: boolean) => void;
}) {
  const hidden = useBalancesHidden();
  const draft = plan.status === "draft";
  const active = plan.status === "active";
  const path = plansPath + "/" + plan.id;
  const goalPath = path + "/goals";
  const {
    data: goals,
    error: goalError,
    mutate: refreshGoals,
  } = useSWR(goalPath, () => apiFetch<PlanGoal[]>(goalPath));
  const progress = useSWR(!draft ? path + "/progress" : null, () => apiFetch<Progress>(path + "/progress"));
  const [form, setForm] = useState<"settings" | "new" | PlanGoal | null>(null);
  const [action, setAction] = useState<Action | null>(null);
  const [remove, setRemove] = useState<PlanGoal | null>(null);
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const [withPlans, setWithPlans] = useState(true);
  const [others, setOthers] = useState<number[]>([]);
  const [flipped, setFlipped] = useState<number[]>([]);
  const included = (g: PlanGoal) => g.enabled !== flipped.includes(g.id);
  const eligible = plans.filter(
    (p) => p.id !== plan.id && p.currency === plan.currency && p.status !== "finished",
  );
  const selected = eligible.filter((p) => others.includes(p.id));
  const preview = new URLSearchParams({ lifetime: "true" });
  for (const goal of goals ?? []) {
    if (flipped.includes(goal.id)) preview.append(goal.enabled ? "off" : "on", String(goal.id));
  }
  const url = projectionPath([plan.id, ...selected.map((p) => p.id)]) + "&" + preview;
  const [debounced, setDebounced] = useState(url);
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(url), 350);
    return () => clearTimeout(timer);
  }, [url]);
  const projection = useSWR(
    goals && (draft || active) && debounced === url
      ? [
          url,
          plan.status,
          plan.monthly_budget,
          plan.funding_account_id,
          plan.birth_year,
          plan.return_pct,
          plan.inflation_pct,
          goals,
        ]
      : null,
    () => apiFetch<PlanProjectionResponse>(url),
    { revalidateOnFocus: false, shouldRetryOnError: false },
  );

  function resetPreview() {
    setFlipped([]);
    setProblem("");
    setForm(null);
  }

  async function confirm() {
    if (!action || busy) return;
    setBusy(true);
    setProblem("");
    try {
      if (action === "Remove goal" && remove) {
        await apiFetch(goalPath + "/" + remove.id, { method: "DELETE" });
        await refreshGoals(
          goals?.filter((g) => g.id !== remove.id),
          false,
        );
        setRemove(null);
      } else if (action === "Delete") {
        await apiFetch(path, { method: "DELETE" });
        onChange(plan, true);
      } else if (action === "Start" || action === "Finish") {
        const updated = await apiFetch<Plan>(path + "/" + action.toLowerCase(), { method: "POST" });
        onChange(updated);
        void refreshGoals();
        if (active) void progress.mutate();
      }
      resetPreview();
    } catch (e) {
      setProblem(extractErrorMessage(e, "Could not update this plan."));
    } finally {
      setBusy(false);
      setAction(null);
    }
  }

  async function saveToggle(goal: PlanGoal) {
    setBusy(true);
    setProblem("");
    try {
      const updated = await apiFetch<PlanGoal>(goalPath + "/" + goal.id, {
        method: "PATCH",
        body: JSON.stringify({ enabled: included(goal) }),
      });
      await refreshGoals(
        goals?.map((g) => (g.id === goal.id ? updated : g)),
        false,
      );
      setFlipped((ids) => ids.filter((id) => id !== goal.id));
    } catch (e) {
      setProblem(extractErrorMessage(e, "Could not save this choice."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-5">
      <div className={card + " flex flex-wrap items-center justify-between gap-4 p-5"}>
        <div className="space-y-1">
          <p className="font-display text-xl tabular-nums">
            {plan.monthly_budget != null
              ? formatMoney(plan.monthly_budget, plan.currency) + " monthly budget"
              : "No monthly budget set"}
          </p>
          <p className="text-sm text-text-secondary">
            {draft
              ? "Shared draft. No money moves until you start."
              : active
                ? "This plan affects your household finances. Make changes with care."
                : "This plan has ended. Its goals are kept for reference."}
          </p>
          {!canEdit && (
            <p className="text-sm text-text-muted">
              Only the creator, an owner or an admin can change this plan.
            </p>
          )}
        </div>
        {canEdit && !form && (
          <div className="flex flex-wrap gap-2">
            {(draft || active) && !hidden && (
              <button
                className={btnSecondary}
                disabled={busy || !!flipped.length}
                onClick={() => setForm("settings")}
              >
                {draft ? "Plan settings" : "Edit active plan"}
              </button>
            )}
            {draft && (
              <button
                className={btnPrimary}
                disabled={
                  busy ||
                  !goals ||
                  !!flipped.length ||
                  !!selected.length ||
                  !projection.data ||
                  !!projection.error
                }
                onClick={() => setAction("Start")}
              >
                Start plan
              </button>
            )}
            {active && (
              <button className={btnSecondary} disabled={busy} onClick={() => setAction("Finish")}>
                Finish plan
              </button>
            )}
          </div>
        )}
      </div>
      {problem && (
        <p role="alert" className={error}>
          {maskMoneyText(problem)}
        </p>
      )}
      {progress.error && (
        <p role="alert" className={error}>
          Could not load goal progress.
        </p>
      )}
      {progress.data?.needs_attention.map((reason) => (
        <p role="alert" className={warning} key={reason}>
          {maskMoneyText(reason)}
        </p>
      ))}
      {form === "settings" && !hidden && (
        <PlanForm
          plan={plan}
          onCancel={() => setForm(null)}
          onSave={(updated) => {
            onChange(updated);
            resetPreview();
          }}
        />
      )}
      <div className="grid items-start gap-5 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <section className="min-w-0 space-y-3">
          <div className="flex items-center justify-between gap-3">
            <h2 className="font-display text-xl">Goals</h2>
            {draft && canEdit && !form && goals && !hidden && (
              <button
                className={btnSecondary}
                disabled={busy || !!flipped.length}
                onClick={() => {
                  setForm("new");
                  setProblem("");
                }}
              >
                Add goal
              </button>
            )}
          </div>
          {hidden && canEdit && (draft || active) && (
            <p className="text-sm text-text-secondary">Show balances to edit amounts.</p>
          )}
          {goalError ? (
            <p className={error} role="alert">
              Could not load goals.
            </p>
          ) : !goals ? (
            <p role="status">Loading goals…</p>
          ) : (
            !goals.length &&
            !form && (
              <p className={card + " p-5 text-sm text-text-secondary"}>
                {draft && canEdit
                  ? "Add a goal to see how it changes your projection."
                  : "No goals in this plan."}
              </p>
            )
          )}
          {form && form !== "settings" && !hidden && (
            <GoalForm
              plan={plan}
              goal={form === "new" ? undefined : form}
              onCancel={() => setForm(null)}
              onSave={(goal) => {
                void refreshGoals(
                  form === "new"
                    ? [...(goals ?? []), goal]
                    : goals?.map((g) => (g.id === goal.id ? goal : g)),
                  false,
                );
                resetPreview();
              }}
            />
          )}
          {!!flipped.length && (
            <div className={warning}>
              {canEdit
                ? "Preview only. Save each choice or reset before starting."
                : "Preview only. This does not change the shared draft."}
              <button type="button" className="ml-2 underline" disabled={busy} onClick={() => setFlipped([])}>
                Reset preview
              </button>
            </div>
          )}
          {Object.entries(tiers).map(([tier, title]) => {
            const group = goals?.filter((g) => g.tier === tier);
            if (!group?.length) return null;
            return (
              <div key={tier} className={card}>
                <div className="flex flex-wrap items-baseline justify-between gap-2 px-4 py-3">
                  <h3 className="font-semibold">{title}</h3>
                  <span className="text-sm text-text-secondary tabular-nums">
                    {total(group.filter(included), plan.currency)}
                  </span>
                </div>
                {group.map((g) => {
                  const actual = progress.data?.goals.find((p) => p.goal_id === g.id);
                  return (
                    <div key={g.id} className="space-y-2 border-t border-border p-4">
                      <div className="flex items-center justify-between gap-3">
                        <div className="min-w-0 wrap-anywhere">
                          <p className="font-medium">{g.name}</p>
                          <p className="text-sm text-text-secondary">
                            {kinds[g.kind]}{" "}
                            {g.target_date &&
                              " · " +
                                new Date(g.target_date + "T00:00:00").toLocaleDateString(undefined, {
                                  day: "numeric",
                                  month: "short",
                                  year: "numeric",
                                })}
                          </p>
                        </div>
                        {draft ? (
                          <Switch
                            checked={included(g)}
                            label={g.name}
                            pending={busy}
                            disabled={!!form}
                            onChange={() => {
                              setWithPlans(true);
                              setFlipped((ids) =>
                                ids.includes(g.id) ? ids.filter((id) => id !== g.id) : [...ids, g.id],
                              );
                            }}
                          />
                        ) : (
                          !g.enabled && <span className="text-sm">Disabled</span>
                        )}
                      </div>
                      <p className="text-sm tabular-nums">{total([g], plan.currency)}</p>
                      {actual?.saved != null && (
                        <p className="text-sm">Saved {formatMoney(actual.saved, plan.currency)}</p>
                      )}
                      {actual?.spent != null && (
                        <p className="text-sm">Spent {formatMoney(actual.spent, plan.currency)}</p>
                      )}
                      {draft && canEdit && !form && (
                        <div className="flex flex-wrap gap-3 text-sm">
                          {flipped.includes(g.id) && (
                            <button
                              className={btnSecondary}
                              disabled={busy}
                              onClick={() => void saveToggle(g)}
                            >
                              Save choice for {g.name}
                            </button>
                          )}
                          {!flipped.length && !hidden && (
                            <>
                              <button
                                className="min-h-11 underline"
                                aria-label={"Edit " + g.name}
                                disabled={busy}
                                onClick={() => setForm(g)}
                              >
                                Edit
                              </button>
                              <button
                                className="min-h-11 text-danger underline"
                                aria-label={"Remove " + g.name}
                                disabled={busy}
                                onClick={() => {
                                  setRemove(g);
                                  setAction("Remove goal");
                                }}
                              >
                                Remove
                              </button>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            );
          })}
        </section>
        {(draft || active) && (
          <section className="min-w-0 space-y-3">
            {!!eligible.length && (
              <details className={card + " px-4 py-3"}>
                <summary className="cursor-pointer font-medium">
                  Include other plans {selected.length ? "(" + selected.length + ")" : ""}
                </summary>
                <p className="my-2 text-sm text-text-secondary">
                  See the combined impact using this plan’s timeline. These choices only affect the preview.
                </p>
                {eligible.map((p) => (
                  <label key={p.id} className="flex min-h-11 items-center gap-3 text-sm">
                    <input
                      type="checkbox"
                      checked={others.includes(p.id)}
                      disabled={!others.includes(p.id) && selected.length >= 19}
                      onChange={(e) => {
                        setWithPlans(true);
                        setOthers(e.target.checked ? [...others, p.id] : others.filter((id) => id !== p.id));
                      }}
                    />
                    {p.name} ({p.status})
                  </label>
                ))}
              </details>
            )}
            {!!selected.length && draft && (
              <p className={warning}>Clear the other plans before starting this one.</p>
            )}
            {projection.error ? (
              <p className={error} role="alert">
                {maskMoneyText(extractErrorMessage(projection.error, "Could not project this plan."))}
              </p>
            ) : projection.data && goals ? (
              <PlanProjection
                projection={projection.data}
                goals={goals.filter(included).map((g) => (g.enabled ? g : { ...g, enabled: true }))}
                withPlans={withPlans}
                onWithPlansChange={setWithPlans}
              />
            ) : (
              !goalError && <p role="status">Updating projection…</p>
            )}
          </section>
        )}
      </div>
      {canEdit && !form && (
        <button className={btnDanger} disabled={busy} onClick={() => setAction("Delete")}>
          Delete plan
        </button>
      )}
      <ConfirmModal
        open={action !== null}
        title={action === "Remove goal" ? "Remove " + remove?.name + "?" : action + " " + plan.name + "?"}
        message={action ? messages[action] : ""}
        confirmLabel={action === "Remove goal" ? action : action + " plan"}
        variant={action === "Start" ? "warning" : "danger"}
        submitting={busy}
        onCancel={() => !busy && setAction(null)}
        onConfirm={() => void confirm()}
      />
    </div>
  );
}
