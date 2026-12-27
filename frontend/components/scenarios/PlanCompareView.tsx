"use client";

/**
 * Compare view for the new Plans projection (TBD-871): two or three
 * plans, each projected alone over the same books by
 * GET /api/v1/scenarios/projection/compare.
 *
 * - One chart, shared Y-axis, one "With <name>" line per plan. Each
 *   plan is projected on its own — its goal accounts are out of its
 *   free pool — so ``actual`` differs per plan and there is no single
 *   Actual line to draw. Colour is never the only distinguisher: each
 *   line also has its own dash pattern, and the legend and table
 *   carry the names.
 * - The summary table states the yearly consequence exactly as the
 *   projection panel does (``yearAhead`` on PlanProjection): the total
 *   ``under_over`` over the next 12 full months, as about-X a month
 *   and Y over the next year, plus the months that still fall short.
 *   The end-of-horizon column is the last ``with_plans`` point against
 *   the last point of that plan's own ``actual``.
 * - Read-only: "Open" goes back to the plan on /plans.
 */

import { useMemo } from "react";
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
import { ProjectionScopeNote, yearAhead } from "@/components/scenarios/PlanProjection";
import type { Plan, PlanProjectionResponse } from "@/lib/plans";

export interface PlanComparisonResponse {
  plan_id: number;
  projection: PlanProjectionResponse;
}

// One dash pattern per plan slot, so the lines read differently without
// relying on hue (WCAG 2.2: no information by colour alone).
const PLAN_DASHES = [undefined, "8 3", "1 3"] as const;

function lastValue(series: [string, string][]): number | undefined {
  const last = series[series.length - 1];
  return last ? Number(last[1]) : undefined;
}

const time = (iso: string) => Date.parse(`${iso}T00:00:00Z`);
// Deliberately UTC (TBD-314): paired with `time`, the chart's time scale is
// UTC epoch ms, so the ISO label must be read back in UTC too.
const isoOf = (ms: number) => new Date(ms).toISOString().slice(0, 10);

/** Tick label for the time axis, same as the projection panel's. */
export function compareTickLabel(t: number): string {
  return formatMonthYear(isoOf(t));
}

/**
 * Chart rows, one per date, keyed by ``t`` (ms since epoch, UTC) so the
 * X-axis can run on a real time scale — the series arrive daily (~700
 * points over 24 months), so a category axis labels nothing. One Map
 * per plan: a linear scan per date would be quadratic on this volume.
 */
export function compareRows(
  results: PlanComparisonResponse[],
): Record<string, number>[] {
  const byPlan = results.map((r) => ({
    id: r.plan_id,
    values: new Map(
      r.projection.with_plans.map(([d, v]) => [d, Number(v)] as const),
    ),
  }));
  const dates = new Set<string>();
  for (const p of byPlan) {
    for (const d of p.values.keys()) dates.add(d);
  }
  return [...dates].sort().map((d) => {
    const row: Record<string, number> = { t: time(d) };
    for (const p of byPlan) {
      const v = p.values.get(d);
      if (v !== undefined) row[`plan_${p.id}`] = v;
    }
    return row;
  });
}

export function PlanCompareView({
  results,
  plans,
  onOpen,
  testId = "plan-compare-view",
}: {
  results: PlanComparisonResponse[];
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

  const currency = results[0]?.projection.currency ?? plans[0]?.currency ?? "EUR";

  // One row of derived figures per plan, shared by the table (sm up)
  // and the stacked blocks (below sm).
  const summary = useMemo(
    () =>
      results.map((r, index) => {
        const end = lastValue(r.projection.with_plans);
        const ownActualEnd = lastValue(r.projection.actual);
        const diff =
          end !== undefined && ownActualEnd !== undefined
            ? end - ownActualEnd
            : undefined;
        // The same consequence the projection panel states: the total
        // over the next 12 full months (months[0] is the partial
        // current one), as a monthly and a yearly figure.
        const { total, short, count } = yearAhead(r.projection.months);
        const cents = Math.round(total * 100);
        const monthly = count
          ? formatMoney(Math.abs(total) / count, currency)
          : "—";
        const yearly = formatMoney(Math.abs(total), currency);
        const fundedCount = new Set(
          r.projection.over_funded
            .filter((o) => o.plan_id === r.plan_id)
            .map((o) => o.goal_id),
        ).size;
        return {
          result: r,
          index,
          name: nameOf(r.plan_id),
          end,
          diffText:
            diff !== undefined
              ? Math.round(diff * 100) === 0
                ? "no change"
                : `${diff > 0 ? "+" : ""}${formatMoney(diff, currency)}`
              : "—",
          cents,
          monthly,
          yearly,
          short,
          count,
          fundedCount,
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
      <ProjectionScopeNote testId="plan-compare-scope" />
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
        Each plan is projected on its own; the table shows how much it
        changes your path.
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
                  <span className="whitespace-nowrap">
                    {s.end !== undefined ? formatMoney(s.end, currency) : "—"}
                  </span>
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
              <span className="whitespace-nowrap tabular-nums">
                {s.end !== undefined ? formatMoney(s.end, currency) : "—"}
              </span>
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
  result: PlanComparisonResponse;
  index: number;
  name: string;
  end: number | undefined;
  diffText: string;
  cents: number;
  monthly: string;
  yearly: string;
  short: { month: string }[];
  count: number;
  fundedCount: number;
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
      {s.count === 0 ? (
        <span className="text-text-muted">—</span>
      ) : s.cents < 0 ? (
        <>Goes over by about {s.monthly} a month, {s.yearly} over the next year</>
      ) : s.cents > 0 ? (
        <>About {s.monthly} a month left over, {s.yearly} over the next year</>
      ) : (
        <>Uses exactly what is free over the next year</>
      )}
      {s.cents >= 0 && s.short.length > 0 && (
        <span
          className="block text-xs text-text-muted"
          data-testid={`${testId}-short-${s.result.plan_id}`}
        >
          {s.short.length === 1
            ? "One month still falls"
            : `${s.short.length} months still fall`}{" "}
          short, starting in {formatMonthYear(s.short[0].month)}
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
