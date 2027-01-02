"use client";

/**
 * Plans compare page (TBD-871, TBD-932) — two or three plans side by side,
 * each from the purchase schedule the Plans screen reads for it, so both
 * screens give the same figures.
 *
 * Invariants:
 * - Read-only. There is no horizon input: the server's outlook is fixed
 *   at 24 billing periods.
 * - Only rows with ``currency !== null`` are plans (the marker
 *   ``plan_draft_service.is_plan`` uses); legacy ``currency IS NULL``
 *   scenarios live at /plans/legacy/compare. A finished plan has no
 *   schedule (409), so it is not offered.
 * - Hard cap of 3 plans; Compare needs at least 2.
 * - A 404 from the schedule has two authors: the Plans
 *   feature gate closed since the page loaded, or a selected plan was
 *   deleted meanwhile. Re-fetching the list tells them apart — the
 *   gate makes it 404 too, a deleted plan just drops out of it, and so
 *   does one finished meanwhile (409).
 */

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";

import AppShell from "@/components/AppShell";
import { useAuth } from "@/components/auth/AuthProvider";
import { PlanCompareView } from "@/components/scenarios/PlanCompareView";
import { ApiResponseError, apiFetch, extractErrorMessage } from "@/lib/api";
import { plansPath, type Plan, type PurchaseSchedule } from "@/lib/plans";
import {
  btnPrimary,
  btnSecondary,
  card,
  cardHeader,
  cardTitle,
  error as errorCls,
  pageTitle,
} from "@/lib/styles";

// The list endpoint returns legacy scenarios (``currency: null``)
// alongside plans; the picker keeps only the plans still to come or running.
type ScenarioRow = Plan & { currency: string | null };

async function fetchPlans() {
  const rows = await apiFetch<ScenarioRow[]>(plansPath);
  return rows.filter((row) => row.currency !== null && row.status !== "finished");
}

const MAX_COMPARE = 3;

const STATUS_LABEL: Record<Plan["status"], string> = {
  draft: "Draft",
  active: "Active",
  finished: "Finished",
};

export default function ComparePlansPage() {
  const { user, loading, features } = useAuth();
  const router = useRouter();
  const [plans, setPlans] = useState<Plan[]>([]);
  const [selected, setSelected] = useState<number[]>([]);
  const [results, setResults] = useState<PurchaseSchedule[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [gateClosed, setGateClosed] = useState(false);
  // Monotonic request number: a response that lands after the
  // selection changed must not repopulate the stale results it was
  // asked for.
  const seq = useRef(0);

  useEffect(() => {
    if (loading) return;
    if (!user) {
      router.replace("/login");
    }
  }, [loading, user, router]);

  const loadPlans = useCallback(async () => {
    try {
      setPlans(await fetchPlans());
    } catch (e) {
      setErr(extractErrorMessage(e, "Failed to load plans"));
    }
  }, []);

  useEffect(() => {
    // Do not fetch scenarios when the Plans feature is disabled for this org.
    // eslint-disable-next-line react-hooks/set-state-in-effect -- initial data fetch: loadPlans() writes the plans list into state once auth + feature gate resolve
    if (user && features?.plans !== false) void loadPlans();
  }, [user, features, loadPlans]);

  function toggle(id: number) {
    // A changed selection invalidates both the chart below and any
    // compare request still in flight.
    seq.current++;
    setResults([]);
    setBusy(false); // the dropped request's finally no longer clears it
    setSelected((cur) => {
      if (cur.includes(id)) return cur.filter((x) => x !== id);
      if (cur.length >= MAX_COMPARE) return cur;
      return [...cur, id];
    });
  }

  async function runCompare() {
    const id = ++seq.current;
    setBusy(true);
    setErr("");
    try {
      // The Plans screen's own request, once per plan.
      const data = await Promise.all(
        selected.map((planId) =>
          apiFetch<PurchaseSchedule>(`${plansPath}/${planId}/purchase-schedule`),
        ),
      );
      if (id !== seq.current) return; // stale: the selection changed
      setResults(data);
    } catch (e) {
      if (id !== seq.current) return; // stale: the selection changed
      const status = e instanceof ApiResponseError ? e.status : undefined;
      if (status === 404 || status === 409) {
        try {
          const fresh = await fetchPlans();
          if (id !== seq.current) return; // the selection changed during the reload
          const ids = new Set(fresh.map((row) => row.id));
          setPlans(fresh);
          setSelected((cur) => cur.filter((planId) => ids.has(planId)));
          setResults([]);
          setErr("One of the selected plans was deleted or finished. Pick again.");
        } catch (listErr) {
          if (id !== seq.current) return; // the selection changed during the reload
          if (listErr instanceof ApiResponseError && listErr.status === 404) {
            setGateClosed(true);
          } else {
            setErr(extractErrorMessage(listErr, "Compare failed"));
          }
        }
      } else if (status === 429) {
        // Shared with the Plans screen: 30 a minute, one per plan here.
        setErr("Too many requests. Wait a minute and try again.");
      } else {
        setErr(extractErrorMessage(e, "Compare failed"));
      }
    } finally {
      if (id === seq.current) setBusy(false);
    }
  }

  if (loading || !user) return null;

  // Feature gate: when Plans is disabled for this org — here, or it
  // closed since the page loaded — show the same unavailable state as
  // /plans. Hooks above remain unconditional; this early-return is
  // after all hooks, matching the /plans pattern exactly.
  if (features?.plans === false || gateClosed) {
    return (
      <AppShell>
        <div className={card} data-testid="plans-feature-unavailable">
          <div className="p-6 text-center">
            <h2 className="mb-2 text-lg font-semibold text-text-primary">
              Plans
            </h2>
            <p className="text-sm text-text-muted">
              This feature is currently unavailable.
            </p>
          </div>
        </div>
      </AppShell>
    );
  }

  return (
    <AppShell>
      <header className="mb-4 flex items-center justify-between">
        <div>
          <h1 className={`${pageTitle} mb-0`}>Compare plans</h1>
          <p className="mt-1 text-sm text-text-muted">
            Pick two or three plans to see what each one would do to your
            money, on top of your active plans. Read-only.
          </p>
        </div>
        <button
          type="button"
          className={`${btnSecondary} sm:min-h-0`}
          onClick={() => router.push("/plans")}
          data-testid="compare-back"
        >
          Back to plans
        </button>
      </header>

      {err && <p className={`mb-3 ${errorCls}`}>{err}</p>}

      <section className={`${card} mb-4 p-5`} data-testid="compare-picker">
        <header className={`mb-3 ${cardHeader}`}>
          <h2 className={cardTitle}>Pick plans (2 or 3)</h2>
        </header>
        {plans.length < 2 ? (
          <p className="text-sm text-text-muted">
            You need at least two plans that are not finished to compare.{" "}
            <Link href="/plans" className="text-accent underline-offset-2 hover:underline">
              Open plans
            </Link>
          </p>
        ) : (
          <ul className="space-y-2">
            {plans.map((plan) => {
              const checked = selected.includes(plan.id);
              const disabled = !checked && selected.length >= MAX_COMPARE;
              return (
                <li key={plan.id} className="flex items-center gap-3">
                  <input
                    id={`compare-plan-${plan.id}`}
                    type="checkbox"
                    checked={checked}
                    disabled={disabled}
                    onChange={() => toggle(plan.id)}
                    data-testid={`compare-plan-checkbox-${plan.id}`}
                  />
                  <label
                    htmlFor={`compare-plan-${plan.id}`}
                    className="text-sm text-text-primary"
                  >
                    {plan.name}
                    <span className="ml-2 text-xs text-text-muted">
                      {STATUS_LABEL[plan.status]}
                    </span>
                  </label>
                </li>
              );
            })}
          </ul>
        )}

        <div className="mt-4">
          <button
            type="button"
            className={`${btnPrimary} sm:min-h-0`}
            onClick={() => void runCompare()}
            disabled={busy || selected.length < 2}
            data-testid="compare-run"
          >
            Compare
          </button>
        </div>
      </section>

      {results.length > 0 && (
        <section className={`${card} p-5`} data-testid="compare-results">
          <header className={`mb-3 ${cardHeader}`}>
            <h2 className={cardTitle}>Projection</h2>
          </header>
          <PlanCompareView
            results={results}
            plans={plans}
            onOpen={(planId) => router.push(`/plans?open=${planId}`)}
          />
        </section>
      )}
    </AppShell>
  );
}
