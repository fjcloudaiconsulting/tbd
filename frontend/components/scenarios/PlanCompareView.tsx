"use client";

/**
 * Compare view for the new Plans projection (TBD-871): two or three
 * plans, each projected alone over the same books by
 * GET /api/v1/scenarios/projection/compare.
 *
 * - One chart, shared Y-axis. ``actual`` is identical across the
 *   responses (every plan is projected over the same books), so it is
 *   drawn once, neutral and dashed; each plan adds one "With <name>"
 *   line. Colour is never the only distinguisher: each line also has
 *   its own dash pattern, and the legend and table carry the names.
 * - The summary table states the yearly consequence exactly as the
 *   projection panel does (``yearAhead`` on PlanProjection): the total
 *   ``under_over`` over the next 12 full months, as about-X a month
 *   and Y over the next year, plus the months that still fall short.
 *   The end-of-horizon column is the last ``with_plans`` point against
 *   the last ``actual`` point.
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
import { yearAhead } from "@/components/scenarios/PlanProjection";
import type { Plan, PlanProjectionResponse } from "@/lib/plans";

export interface PlanComparisonResponse {
  plan_id: number;
  projection: PlanProjectionResponse;
}

// One dash pattern per plan slot, so the lines read differently without
// relying on hue (WCAG 2.2: no information by colour alone). The Actual
// line keeps its own neutral dash.
const ACTUAL_DASH = "4 3";
const PLAN_DASHES = [undefined, "8 3", "1 3"] as const;

function seriesAt(series: [string, string][], month: string): number | undefined {
  const point = series.find(([m]) => m === month);
  return point ? Number(point[1]) : undefined;
}

function lastValue(series: [string, string][]): number | undefined {
  const last = series[series.length - 1];
  return last ? Number(last[1]) : undefined;
}

// Series keys are full ISO dates ("2026-06-30"); format them as
// "Mon 'YY" — or year-only once the horizon passes 36 months, matching
// the other scenario charts.
function tickFormatter(monthsTotal: number) {
  return (label: string) => {
    const match = /^(\d{4})-(\d{2})(?:-\d{2})?$/.exec(label);
    if (!match) return label;
    const [, yyyy, mm] = match;
    if (monthsTotal > 36) {
      if (mm === "01") return yyyy;
      return "";
    }
    const monthShort = new Date(Number(yyyy), Number(mm) - 1, 1).toLocaleString(
      undefined,
      { month: "short" },
    );
    return `${monthShort} '${yyyy.slice(2)}`;
  };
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
  useBalancesHidden(); // repaint on Hide balances (TBD-527)

  const nameOf = useMemo(() => {
    const map = new Map(plans.map((p) => [p.id, p.name]));
    return (id: number) => map.get(id) ?? `plan ${id}`;
  }, [plans]);

  const months = useMemo(() => {
    const seen = new Set<string>();
    for (const r of results) {
      for (const [m] of r.projection.actual) seen.add(m);
      for (const [m] of r.projection.with_plans) seen.add(m);
    }
    return Array.from(seen).sort();
  }, [results]);

  const rows = useMemo(() => {
    const first = results[0];
    return months.map((month) => {
      const row: Record<string, number | string> = { month };
      if (first) {
        const v = seriesAt(first.projection.actual, month);
        if (v !== undefined) row.actual = v;
      }
      for (const r of results) {
        const v = seriesAt(r.projection.with_plans, month);
        if (v !== undefined) row[`plan_${r.plan_id}`] = v;
      }
      return row;
    });
  }, [months, results]);

  const yDomain = useMemo<[number, number]>(() => {
    let min = 0;
    let max = 0;
    for (const row of rows) {
      for (const [key, value] of Object.entries(row)) {
        if (key === "month" || typeof value !== "number") continue;
        if (value < min) min = value;
        if (value > max) max = value;
      }
    }
    const padding = Math.max(1, (max - min) * 0.05);
    return [min < 0 ? min - padding : 0, max + padding];
  }, [rows]);

  const currency = results[0]?.projection.currency ?? plans[0]?.currency ?? "EUR";
  const actualEnd = lastValue(results[0]?.projection.actual ?? []);

  if (results.length === 0) {
    return (
      <p className="text-sm text-text-muted" data-testid={`${testId}-empty`}>
        Pick at least two plans to compare.
      </p>
    );
  }

  return (
    <section data-testid={testId}>
      <div
        className="mb-4 h-80 w-full"
        data-testid={`${testId}-chart`}
        role="img"
        aria-label="Projected balances: your actual books against each selected plan"
      >
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={rows} margin={{ top: 16, right: 16, left: 0, bottom: 0 }}>
            <CartesianGrid stroke="var(--color-border)" strokeDasharray="3 3" />
            <XAxis
              dataKey="month"
              tick={{ fill: chartColor.axisTick, fontSize: 11 }}
              tickFormatter={tickFormatter(months.length)}
              interval="preserveStartEnd"
              minTickGap={20}
            />
            <YAxis
              domain={yDomain}
              tick={{ fill: chartColor.axisTick, fontSize: 11 }}
              tickFormatter={(v) =>
                formatMoney(typeof v === "number" ? v : Number(v), currency)
              }
              width={104}
            />
            <Tooltip
              contentStyle={{
                backgroundColor: "var(--color-surface)",
                border: "1px solid var(--color-border)",
                fontSize: 12,
              }}
              formatter={(value, name) => {
                const num = typeof value === "number" ? value : Number(value);
                return [formatMoney(num, currency), String(name)];
              }}
            />
            <Legend wrapperStyle={{ fontSize: 12 }} />
            <Line
              type="monotone"
              dataKey="actual"
              name="Actual"
              stroke={chartColor.watch}
              strokeWidth={2}
              strokeDasharray={ACTUAL_DASH}
              dot={false}
              animationDuration={220}
            />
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

      <div className="overflow-x-auto" data-testid={`${testId}-summary`}>
        <table className="w-full border-collapse text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs uppercase tracking-wide text-text-muted">
              <th className="py-2 pr-3" scope="col">Plan</th>
              <th className="py-2 pr-3" scope="col">End of horizon</th>
              <th className="py-2 pr-3" scope="col">Vs actual</th>
              <th className="py-2 pr-3" scope="col">Yearly consequence</th>
              {onOpen && <th className="py-2 pr-3" scope="col"><span className="sr-only">Actions</span></th>}
            </tr>
          </thead>
          <tbody>
            {results.map((r, idx) => {
              const end = lastValue(r.projection.with_plans);
              const diff =
                end !== undefined && actualEnd !== undefined
                  ? end - actualEnd
                  : undefined;
              // The same consequence the projection panel states: the
              // total over the next 12 full months (months[0] is the
              // partial current one), as a monthly and a yearly figure.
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
              return (
                <tr
                  key={r.plan_id}
                  className="border-b border-border last:border-0"
                  data-testid={`${testId}-row-${r.plan_id}`}
                >
                  <td className="py-2 pr-3">
                    <span
                      className="mr-2 inline-block h-2 w-2 rounded-full align-middle"
                      style={{
                        backgroundColor: CHART_SERIES[idx % CHART_SERIES.length],
                      }}
                      aria-hidden="true"
                    />
                    <span className="font-medium text-text-primary">
                      {nameOf(r.plan_id)}
                    </span>
                  </td>
                  <td className="py-2 pr-3 tabular-nums text-text-primary">
                    {end !== undefined ? formatMoney(end, currency) : "—"}
                  </td>
                  <td
                    className="py-2 pr-3 tabular-nums text-text-primary"
                    data-testid={`${testId}-diff-${r.plan_id}`}
                  >
                    {diff !== undefined
                      ? `${diff >= 0 ? "+" : ""}${formatMoney(diff, currency)}`
                      : "—"}
                  </td>
                  <td
                    className="py-2 pr-3 text-text-primary"
                    data-testid={`${testId}-yearly-${r.plan_id}`}
                  >
                    {count === 0 ? (
                      <span className="text-text-muted">—</span>
                    ) : cents < 0 ? (
                      <>Goes over by about {monthly} a month, {yearly} over the next year</>
                    ) : cents > 0 ? (
                      <>About {monthly} a month left over, {yearly} over the next year</>
                    ) : (
                      <>Uses exactly what is free over the next year</>
                    )}
                    {cents >= 0 && short.length > 0 && (
                      <span
                        className="block text-xs text-text-muted"
                        data-testid={`${testId}-short-${r.plan_id}`}
                      >
                        {short.length === 1
                          ? "One month still falls"
                          : `${short.length} months still fall`}{" "}
                        short, starting in {formatMonthYear(short[0].month)}
                      </span>
                    )}
                    {fundedCount > 0 && (
                      <span
                        className="block text-xs text-text-muted"
                        data-testid={`${testId}-overfunded-${r.plan_id}`}
                      >
                        Already funded above target for {fundedCount}{" "}
                        {fundedCount === 1 ? "goal" : "goals"}
                      </span>
                    )}
                  </td>
                  {onOpen && (
                    <td className="py-2 pr-3 text-right">
                      <button
                        type="button"
                        className="text-xs text-accent underline-offset-2 hover:underline"
                        onClick={() => onOpen(r.plan_id)}
                        data-testid={`${testId}-open-${r.plan_id}`}
                      >
                        Open
                      </button>
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
