"use client";

/**
 * Compare view for plans (TBD-871, TBD-932): two or three plans, each one's
 * GET /api/v1/scenarios/{id}/purchase-schedule, the answer the Plans screen
 * shows for it. Every figure is the server's.
 *
 * - One chart, shared Y-axis, one "With <name>" line per plan. A plan's
 *   schedule counts the household's other active plans too, so
 *   ``without_plan`` differs per plan and there is no single line for
 *   it to draw. Colour is never the only distinguisher: each
 *   line also has its own dash pattern, and the legend and table
 *   carry the names.
 * - The summary table states the yearly consequence (``year_ahead``):
 *   what the 12 periods after the current one leave after everyday money
 *   and the plan's monthly amounts, as about-X a month and Y over the
 *   next year, plus the months that still fall short. The plan's
 *   one-time purchases are in the balances only.
 *   The end-of-horizon column is the last ``with_plan`` against the
 *   last ``without_plan``.
 * - Read-only: "Open" goes back to the plan on /plans.
 */

import { useMemo } from "react";
import Link from "next/link";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { formatMoney, formatMonthYear } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import { chartColor, CHART_SERIES } from "@/lib/chart-colors";
import { isoOf, time } from "@/components/scenarios/PlanProjection";
import type { Plan, PurchaseSchedule } from "@/lib/plans";

// One dash pattern per plan slot, so the lines read differently without
// relying on hue (WCAG 2.2: no information by colour alone).
const PLAN_DASHES = [undefined, "8 3", "1 3"] as const;

/** Tick label for the time axis, same as the projection panel's. */
export function compareTickLabel(t: number): string {
  return formatMonthYear(isoOf(t));
}

/**
 * Chart rows, one per date, keyed by ``t`` (ms since epoch, UTC) so the
 * X-axis can run on a real time scale. Each line leaves from the last known
 * balance, as on the Plans screen, and goes over the ends of the periods.
 */
export function compareRows(results: PurchaseSchedule[]): Record<string, number>[] {
  const rows = new Map<string, Record<string, number>>();
  for (const r of results) {
    const now = r.history[r.history.length - 1];
    const points = [[now.on, now.balance], ...r.periods.map((p) => [p.end, p.with_plan])];
    for (const [on, balance] of points) {
      const row = rows.get(on) ?? { t: time(on) };
      row[`plan_${r.plan_id}`] = Number(balance);
      rows.set(on, row);
    }
  }
  return [...rows.values()].sort((a, b) => a.t - b.t);
}

/** What the figures count, over the whole outlook: the averages are of the next
 *  period only, and a quarterly salary can make that one's zero. A plan that
 *  covers the household's only everyday category has none of its own, so it
 *  takes all of them to say there is none. */
function ScopeNote({ results }: { results: PurchaseSchedule[] }) {
  const everyday = results.some(({ periods }) => {
    const last = periods[periods.length - 1];
    return Number(last.everyday_spending) > 0 || Number(last.everyday_income) > 0;
  });
  return (
    <p className="text-sm text-text-secondary" data-testid="plan-compare-scope">
      This counts your recurring items, pending payments, all card debt
      {everyday
        ? ", your active plans and your usual everyday income and spending. "
        : " and your active plans. No everyday income or spending is counted: your past months show none yet. "}
      Keep your salary and regular bills up to date in{" "}
      <Link href="/recurring" className="text-accent underline-offset-2 hover:underline">
        Recurring
      </Link>
      . Money in a goal’s own account is not in it.
    </p>
  );
}

export function PlanCompareView({
  results,
  plans,
  onOpen,
  testId = "plan-compare-view",
}: {
  results: PurchaseSchedule[];
  plans: Plan[];
  onOpen?: (planId: number) => void;
  testId?: string;
}) {
  const hidden = useBalancesHidden(); // repaint on Hide balances (TBD-527)

  const nameOf = useMemo(() => {
    const map = new Map(plans.map((p) => [p.id, p.name]));
    return (id: number) => map.get(id) ?? `plan ${id}`;
  }, [plans]);

  const rows = useMemo(() => compareRows(results), [results]);

  const yDomain = useMemo<[number, number]>(() => {
    let min = 0;
    let max = 0;
    for (const row of rows) {
      for (const [key, value] of Object.entries(row)) {
        if (key === "t" || typeof value !== "number") continue;
        if (value < min) min = value;
        if (value > max) max = value;
      }
    }
    const padding = Math.max(1, (max - min) * 0.05);
    return [min < 0 ? min - padding : 0, max + padding];
  }, [rows]);

  const currency = results[0]?.currency ?? plans[0]?.currency ?? "EUR";

  // One row of figures per plan, shared by the table (sm up)
  // and the stacked blocks (below sm).
  const summary = useMemo(
    () =>
      results.map((r, index) => {
        const last = r.periods[r.periods.length - 1];
        const diff = Number(last.with_plan) - Number(last.without_plan);
        const { monthly, total, short } = r.year_ahead;
        return {
          result: r,
          index,
          name: nameOf(r.plan_id),
          end: formatMoney(last.with_plan, currency),
          diffText:
            Math.round(diff * 100) === 0
              ? "no change"
              : `${diff > 0 ? "+" : ""}${formatMoney(diff, currency)}`,
          total: Number(total),
          monthly: formatMoney(Math.abs(Number(monthly)), currency),
          yearly: formatMoney(Math.abs(Number(total)), currency),
          short,
          fundedCount: r.over_funded_goal_ids.length,
          // In no balance: a paid one is in all of them.
          uncounted:
            r.unpriced_goal_ids.length +
            r.purchases.filter((p) => p.status !== "paid" && p.balance_after === null).length,
        };
      }),
    // `hidden` is read inside formatMoney; listing it repaints the memoised
    // figures, same as useMoney does.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [results, currency, nameOf, hidden],
  );

  if (results.length === 0) {
    return (
      <p className="text-sm text-text-muted" data-testid={`${testId}-empty`}>
        Pick at least two plans to compare.
      </p>
    );
  }

  return (
    <section data-testid={testId}>
      <ScopeNote results={results} />
      <div
        className="mb-4 h-80 w-full"
        data-testid={`${testId}-chart`}
        role="img"
        aria-label="Projected balance of each selected plan, compared side by side"
      >
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={rows} margin={{ top: 16, right: 16, left: 0, bottom: 0 }}>
            <CartesianGrid stroke="var(--color-border)" strokeDasharray="3 3" />
            <XAxis
              dataKey="t"
              type="number"
              scale="time"
              domain={["dataMin", "dataMax"]}
              tick={{ fill: chartColor.axisTick, fontSize: 11 }}
              tickFormatter={compareTickLabel}
              minTickGap={32}
            />
            <YAxis
              domain={yDomain}
              tick={{ fill: chartColor.axisTick, fontSize: 11 }}
              tickFormatter={(v) =>
                formatMoney(typeof v === "number" ? v : Number(v), currency)
              }
              width={88}
            />
            <Tooltip
              contentStyle={{
                backgroundColor: "var(--color-surface)",
                border: "1px solid var(--color-border)",
                fontSize: 12,
              }}
              labelFormatter={(label) =>
                typeof label === "number"
                  ? new Date(label).toLocaleDateString(undefined, {
                      day: "numeric",
                      month: "short",
                      year: "numeric",
                      timeZone: "UTC",
                    })
                  : String(label)
              }
              formatter={(value, name) => {
                const num = typeof value === "number" ? value : Number(value);
                return [formatMoney(num, currency), String(name)];
              }}
            />
            <Legend wrapperStyle={{ fontSize: 12 }} />
            {results.map((r, idx) => (
              <Line
                key={r.plan_id}
                type="monotone"
                dataKey={`plan_${r.plan_id}`}
                name={`With ${nameOf(r.plan_id)}`}
                stroke={CHART_SERIES[idx % CHART_SERIES.length]}
                strokeWidth={2}
                strokeDasharray={PLAN_DASHES[idx % PLAN_DASHES.length]}
                dot={false}
                animationDuration={220}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
      <p className="mb-4 text-xs text-text-muted">
        Each line is one plan on top of your other active plans; the table
        shows how much that plan changes your path. The yearly figures leave
        out one-time purchases of the plan itself; the balances include them.
      </p>

      {/* Below sm the table's columns cannot fit: each plan stacks as
          a labelled block instead, same pattern as the recurring list's
          cards. From sm up, the table. Money never wraps internally:
          the sign stays with the value in one nowrap span. */}
      <div className="hidden overflow-x-auto sm:block" data-testid={`${testId}-summary`}>
        <table className="w-full border-collapse text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              <th className="py-2 pr-3" scope="col">Plan</th>
              <th className="py-2 pr-3" scope="col">End of horizon</th>
              <th className="py-2 pr-3" scope="col">Change from today&#39;s path</th>
              <th className="py-2 pr-3" scope="col">Yearly consequence</th>
              {onOpen && <th className="py-2 pr-3" scope="col"><span className="sr-only">Actions</span></th>}
            </tr>
          </thead>
          <tbody>
            {summary.map((s) => (
              <tr
                key={s.result.plan_id}
                className="border-b border-border last:border-0"
                data-testid={`${testId}-row-${s.result.plan_id}`}
              >
                <td className="py-2 pr-3">
                  <PlanKey name={s.name} index={s.index} />
                </td>
                <td className="py-2 pr-3 tabular-nums text-text-primary">
                  <span className="whitespace-nowrap">{s.end}</span>
                </td>
                <td
                  className="py-2 pr-3 tabular-nums text-text-primary"
                  data-testid={`${testId}-diff-${s.result.plan_id}`}
                >
                  <span className="whitespace-nowrap">{s.diffText}</span>
                </td>
                <td
                  className="py-2 pr-3 text-text-primary"
                  data-testid={`${testId}-yearly-${s.result.plan_id}`}
                >
                  <Yearly s={s} testId={testId} />
                </td>
                {onOpen && (
                  <td className="py-2 pr-3 text-right">
                    <button
                      type="button"
                      className="text-xs text-accent underline-offset-2 hover:underline"
                      onClick={() => onOpen(s.result.plan_id)}
                      data-testid={`${testId}-open-${s.result.plan_id}`}
                    >
                      Open
                    </button>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="space-y-3 sm:hidden" data-testid={`${testId}-summary-cards`}>
        {summary.map((s) => (
          <div
            key={s.result.plan_id}
            className="space-y-1 border-b border-border pb-3 text-sm last:border-0 last:pb-0"
            data-testid={`${testId}-card-${s.result.plan_id}`}
          >
            <p className="font-medium text-text-primary">
              <PlanKey name={s.name} index={s.index} />
            </p>
            <p className="text-text-primary">
              <span className="text-text-muted">End of horizon: </span>
              <span className="whitespace-nowrap tabular-nums">{s.end}</span>
              <span className="text-text-muted"> · change from today&#39;s path </span>
              <span className="whitespace-nowrap tabular-nums">{s.diffText}</span>
            </p>
            <p className="text-text-primary">
              <Yearly s={s} testId={`${testId}-card`} />
            </p>
            {onOpen && (
              <p className="pt-1">
                <button
                  type="button"
                  className="text-xs text-accent underline-offset-2 hover:underline"
                  onClick={() => onOpen(s.result.plan_id)}
                  data-testid={`${testId}-card-open-${s.result.plan_id}`}
                >
                  Open
                </button>
              </p>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

type SummaryRow = {
  result: PurchaseSchedule;
  index: number;
  name: string;
  end: string;
  diffText: string;
  total: number;
  monthly: string;
  yearly: string;
  short: string[];
  fundedCount: number;
  uncounted: number;
};

/** Plan name with its colour key — the legend also carries it. */
function PlanKey({ name, index }: { name: string; index: number }) {
  return (
    <>
      <span
        className="mr-2 inline-block h-2 w-2 rounded-full align-middle"
        style={{ backgroundColor: CHART_SERIES[index % CHART_SERIES.length] }}
        aria-hidden="true"
      />
      {name}
    </>
  );
}

/** The yearly consequence lines, shared by the table cell and the
 *  stacked block (own testids under each). */
function Yearly({ s, testId }: { s: SummaryRow; testId: string }) {
  return (
    <>
      {s.total < 0 ? (
        <>Goes over by about {s.monthly} a month, {s.yearly} over the next year</>
      ) : s.total > 0 ? (
        <>About {s.monthly} a month left, {s.yearly} over the next year</>
      ) : (
        <>Uses exactly what is free over the next year</>
      )}
      {s.total >= 0 && s.short.length > 0 && (
        <span
          className="block text-xs text-text-muted"
          data-testid={`${testId}-short-${s.result.plan_id}`}
        >
          {s.short.length === 1
            ? "One month still falls"
            : `${s.short.length} months still fall`}{" "}
          short, starting in {formatMonthYear(s.short[0])}
        </span>
      )}
      {s.uncounted > 0 && (
        <span
          className="block text-xs text-text-muted"
          data-testid={`${testId}-uncounted-${s.result.plan_id}`}
        >
          {s.uncounted === 1
            ? "One purchase is not counted: it has no price, or is"
            : `${s.uncounted} purchases are not counted: they have no price, or are`}{" "}
          not paid within {s.result.periods.length} months
        </span>
      )}
      {s.fundedCount > 0 && (
        <span
          className="block text-xs text-text-muted"
          data-testid={`${testId}-overfunded-${s.result.plan_id}`}
        >
          Already funded above target for {s.fundedCount}{" "}
          {s.fundedCount === 1 ? "goal" : "goals"}
        </span>
      )}
    </>
  );
}
