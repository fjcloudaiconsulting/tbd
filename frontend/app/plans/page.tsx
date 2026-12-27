"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";
import useSWR from "swr";

import AppShell from "@/components/AppShell";
import { useAuth } from "@/components/auth/AuthProvider";
import { PlanEditor } from "./PlanEditor";
import { PlanForm } from "./PlanForms";
import { ApiResponseError, apiFetch, extractErrorMessage } from "@/lib/api";
import { formatMoney, maskMoneyText } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import { plansPath, type Plan } from "@/lib/plans";
import {
  badgeInfo,
  badgeNeutral,
  badgeSuccess,
  btnPrimary,
  btnSecondary,
  card,
  error,
  pageTitle,
} from "@/lib/styles";

const statuses = {
  draft: ["Draft", badgeInfo],
  active: ["Active", badgeSuccess],
  finished: ["Finished", badgeNeutral],
};

export default function PlansPage() {
  const { user, loading, features } = useAuth();
  const router = useRouter();
  const search = useSearchParams();
  const [creating, setCreating] = useState(false);
  const enabled = !loading && !!user && !!features?.plans;
  const {
    data,
    error: loadError,
    mutate,
  } = useSWR(
    enabled ? plansPath : null,
    () => apiFetch<(Omit<Plan, "currency"> & { currency: string | null })[]>(plansPath),
    { revalidateOnFocus: false },
  );
  useBalancesHidden();

  useEffect(() => {
    if (!loading && !user) router.replace("/login");
  }, [loading, user, router]);

  if (loading || !user) return null;
  if (!enabled || (loadError instanceof ApiResponseError && loadError.status === 404))
    return (
      <AppShell>
        <div className={card + " p-6 text-center"} data-testid="plans-feature-unavailable">
          <h1 className={pageTitle}>Plans</h1>This feature is currently unavailable.
        </div>
      </AppShell>
    );

  // A null currency identifies the older, private simulations.
  const plans = data?.filter((p): p is Plan => p.currency != null) ?? [];
  const selected = plans.find((p) => p.id === Number(search.get("open")));
  const drafts = plans.filter((p) => p.status === "draft");
  function updateList(plan: Plan, remove = false) {
    void mutate(
      (rows) =>
        remove
          ? rows?.filter((row) => row.id !== plan.id)
          : rows?.map((row) => (row.id === plan.id ? plan : row)),
      false,
    );
    if (remove) router.replace("/plans");
  }

  return (
    <AppShell>
      <header className="mb-6 flex flex-wrap items-center justify-between gap-4" data-tour-id="plans.title">
        <div className="min-w-0">
          {selected && (
            <Link href="/plans" className="text-sm text-text-secondary underline">
              All plans
            </Link>
          )}
          <h1 className={pageTitle + " mt-1 mb-0! wrap-anywhere"}>{selected?.name ?? "Plans"}</h1>
          {!selected && (
            <p className="mt-1 text-sm text-text-secondary">
              Try a goal against your household budget before you commit.{" "}
              <Link href="/docs/plans" className="underline" data-testid="plans-docs-link">
                Read the Plans guide
              </Link>
            </p>
          )}
        </div>
        {selected ? (
          <span className={statuses[selected.status][1]}>{statuses[selected.status][0]}</span>
        ) : (
          data &&
          !creating && (
            <div className="flex flex-wrap gap-2">
              {drafts.length > 1 && (
                <Link className={btnSecondary + " inline-flex items-center"} href="/plans/compare">
                  Compare drafts
                </Link>
              )}
              <button type="button" className={btnPrimary} onClick={() => setCreating(true)}>
                New plan
              </button>
            </div>
          )
        )}
      </header>
      {loadError && (
        <p role="alert" className={error}>
          {maskMoneyText(extractErrorMessage(loadError, "Could not load plans."))}
        </p>
      )}
      {!data && !loadError && <p role="status">Loading plans…</p>}
      {selected ? (
        <PlanEditor
          key={selected.id}
          plan={selected}
          plans={plans}
          canEdit={selected.user_id === user.id || user.role === "owner" || user.role === "admin"}
          onChange={updateList}
        />
      ) : (
        data && (
          <div className="space-y-5">
            {creating && (
              <PlanForm
                onCancel={() => setCreating(false)}
                onSave={(plan) => {
                  void mutate((rows) => [plan, ...(rows ?? [])], false);
                  setCreating(false);
                  router.push("/plans?open=" + plan.id);
                }}
              />
            )}
            {!plans.length && !creating && (
              <section className={card + " p-8"}>
                <h2 className="font-display text-xl">What would you like to plan for?</h2>
                <p className="mt-2 max-w-prose text-sm text-text-secondary">
                  Start with a draft for a trip, a move or a longer-term goal. Everyone in your household can
                  see it. Your accounts and budgets stay as they are until you start the plan.
                </p>
              </section>
            )}
            {(["active", "draft", "finished"] as const).map((status) => {
              const group = plans.filter((p) => p.status === status);
              if (!group.length) return null;
              return (
                <section key={status}>
                  <h2 className="mb-2 font-display text-lg">
                    {status === "draft" ? "Drafts" : statuses[status][0]}
                  </h2>
                  <ul className={card + " divide-y divide-border"}>
                    {group.map((p) => (
                      <li key={p.id}>
                        <Link
                          href={"/plans?open=" + p.id}
                          className="flex flex-wrap items-center justify-between gap-3 px-5 py-4 hover:bg-surface-raised"
                        >
                          <span className="min-w-0 font-medium wrap-anywhere">{p.name}</span>
                          <span className="text-sm text-text-secondary tabular-nums">
                            {p.monthly_budget != null
                              ? formatMoney(p.monthly_budget, p.currency) + " monthly budget"
                              : "View goals"}
                          </span>
                        </Link>
                      </li>
                    ))}
                  </ul>
                </section>
              );
            })}
            {plans.length < data.length && (
              <Link className="text-sm underline" href="/plans/legacy">
                Older private simulations
              </Link>
            )}
          </div>
        )
      )}
    </AppShell>
  );
}
