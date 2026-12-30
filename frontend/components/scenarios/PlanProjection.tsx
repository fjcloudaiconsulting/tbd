"use client";

import Link from "next/link";
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { SeriesTooltip } from "@/components/charts/SeriesTooltip";
import { CHART_SERIES, chartColor } from "@/lib/chart-colors";
import { formatMoney, formatMonthYear } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import type { PlanGoal, PlanProjectionResponse } from "@/lib/plans";
import { card, cardTitle } from "@/lib/styles";

type Lifetime = NonNullable<PlanProjectionResponse["lifetime"]>;

const WITH = { label: "With plans", color: CHART_SERIES[5] };
const TODAYS_MONEY = { label: "In today's money", color: CHART_SERIES[2] };

export const TICK = { fill: chartColor.axisTick, fontSize: 12 };
export const time = (iso: string) => Date.parse(`${iso}T00:00:00Z`);
// Deliberately UTC (TBD-314): paired with `time`, the chart's time scale is
// UTC epoch ms, so the ISO label must be read back in UTC too.
export const isoOf = (ms: number) => new Date(ms).toISOString().slice(0, 10);

/** The months a year's consequence is stated over: the next 12 full ones.
 *  Month 0 holds only the rest of the current month. */
export function yearAhead(months: PlanProjectionResponse["months"]) {
  const year = months.slice(1, 13);
  const total = year.reduce((sum, m) => sum + Number(m.under_over), 0);
  return { total, short: year.filter((m) => Number(m.under_over) < 0), count: year.length };
}

/** What the compare page's projection counts. */
export function ProjectionScopeNote({
  testId = "plan-projection-scope",
}: {
  testId?: string;
}) {
  return (
    <p className="text-sm text-text-secondary" data-testid={testId}>
      This counts your recurring income and expenses and your pending payments.
      Add your salary and regular bills in{" "}
      <Link href="/recurring" className="text-accent underline-offset-2 hover:underline">
        Recurring
      </Link>{" "}
      first, or they are missing here. It does not count everyday spending, such as groceries.
    </p>
  );
}

/** The money over a lifetime, for a plan with a retirement goal or a birth year. */
export function PlanLongView({ projection, goals, leftOutIncome = 0 }: {
  projection: PlanProjectionResponse;
  goals: PlanGoal[];
  /** Monthly income the schedule sees in past months that no recurring item covers. */
  leftOutIncome?: number;
}) {
  useBalancesHidden(); // repaint on Hide balances (TBD-527)
  if (!projection.lifetime) return null;
  return (
    <LongView
      lifetime={projection.lifetime}
      hasGoalAccounts={Object.keys(projection.goal_accounts).length > 0}
      goals={goals}
      leftOutIncome={leftOutIncome}
      money={(value) => formatMoney(value, projection.currency)}
    />
  );
}

type Money = (value: number | string) => string;

function LongView({ lifetime, hasGoalAccounts, goals, leftOutIncome, money }: {
  lifetime: Lifetime;
  hasGoalAccounts: boolean;
  goals: PlanGoal[];
  leftOutIncome: number;
  money: Money;
}) {
  const byAge = lifetime.ages[0] != null;
  const adjusted = lifetime.real.some((v, i) => v !== lifetime.nominal[i]);
  // Drawn at zero once the money is gone: a debt growing for decades would
  // flatten the years that matter. The tooltip keeps the real figure.
  const rows = lifetime.months.map((month, i) => ({
    i,
    month,
    age: lifetime.ages[i],
    nominal: Number(lifetime.nominal[i]),
    real: Number(lifetime.real[i]),
    nominalLine: Math.max(0, Number(lifetime.nominal[i])),
    realLine: adjusted ? Math.max(0, Number(lifetime.real[i])) : undefined,
  }));
  const last = rows.at(-1);
  if (!last) return null;

  // One tick per ten years: at the January they turn 30, 40..., or 2030, 2040...
  const ticks = rows
    .filter((r) => r.month.slice(5, 7) === "01" && (byAge ? r.age! : Number(r.month.slice(0, 4))) % 10 === 0)
    .map((r) => r.i);
  const whose =
    "Counting recurring items only, " +
    (hasGoalAccounts ? "the money outside your goal accounts" : "your money");
  const gone = lifetime.depletion_month;
  const summary = gone
    ? `${whose} runs out in ${formatMonthYear(gone)}` +
      (lifetime.depletion_age != null ? `, at age ${lifetime.depletion_age}.` : ".")
    : `${whose} lasts through ${byAge ? `age ${last.age}` : last.month.slice(0, 4)}.`;
  const nameOf = new Map(goals.map((g) => [g.id, g.name]));

  return (
    <div className={`${card} space-y-3 p-4`}>
      <h3 className={cardTitle}>The long view</h3>
      <p className={`text-sm ${gone ? "font-medium text-danger" : "text-text-primary"}`}>{summary}</p>
      {leftOutIncome > 0 && (
        <p className="text-sm text-text-secondary">
          About {money(leftOutIncome)} a month of your income is not a recurring item, so it is
          missing here. Add it in{" "}
          <Link href="/recurring" className="text-accent underline-offset-2 hover:underline">
            Recurring
          </Link>
          .
        </p>
      )}
      <Chart label={summary}>
        <LineChart data={rows} margin={{ top: 20, right: 16, left: 0, bottom: 0 }}>
          <CartesianGrid stroke="var(--color-border)" vertical={false} />
          <XAxis
            dataKey="i"
            type="number"
            domain={["dataMin", "dataMax"]}
            ticks={ticks}
            tick={TICK}
            tickFormatter={(i: number) =>
              byAge ? `Age ${rows[i].age}` : rows[i].month.slice(0, 4)
            }
            minTickGap={16}
          />
          <YAxis tick={TICK} tickFormatter={money} width={104} />
          <Tooltip
            content={({ active, payload, label }) => {
              const row = typeof label === "number" ? rows[label] : undefined;
              if (!row) return null;
              return (
                <SeriesTooltip
                  active={active}
                  payload={[
                    { dataKey: "nominal", value: row.nominal },
                    ...(adjusted ? [{ dataKey: "real", value: row.real }] : []),
                  ].filter(() => (payload?.length ?? 0) > 0)}
                  label={formatMonthYear(row.month) + (row.age != null ? `, age ${row.age}` : "")}
                  resolve={(e) => (e.dataKey === "real" ? TODAYS_MONEY : WITH)}
                  format={money}
                />
              );
            }}
          />
          {gone && (
            <ReferenceLine
              x={lifetime.months.indexOf(gone)}
              stroke="var(--color-danger)"
              strokeDasharray="2 2"
              label={{ value: "Runs out", position: "top", fill: "var(--color-danger)", fontSize: 12 }}
            />
          )}
          <Line
            dataKey="nominalLine"
            name={WITH.label}
            stroke={WITH.color}
            strokeWidth={2}
            dot={false}
            animationDuration={220}
          />
          {adjusted && (
            <Line
              dataKey="realLine"
              name={TODAYS_MONEY.label}
              stroke={TODAYS_MONEY.color}
              strokeDasharray="4 4"
              dot={false}
              animationDuration={220}
            />
          )}
        </LineChart>
      </Chart>
      {adjusted && <Key items={[{ ...WITH }, { ...TODAYS_MONEY, dashed: true }]} />}
      {lifetime.required.length > 0 && (
        <ul className="space-y-1 text-sm text-text-primary">
          {lifetime.required.map((r) => (
            <li key={r.goal_id}>
              <span className="font-medium">{nameOf.get(r.goal_id) ?? "A goal"}</span>{" "}
              {r.monthly === null
                ? "falls short, and there is no month left to save. Give it a later date."
                : Number(r.monthly) === 0
                  ? "is on track with what you already set aside."
                  : `needs ${money(r.monthly)} more every month to be ready in time.`}
            </li>
          ))}
        </ul>
      )}
      <p className="text-xs text-text-muted">
        A projection, not advice. It carries your recurring income and expenses forward, with the
        return and inflation set in the plan. It does not count everyday spending.
      </p>
    </div>
  );
}

export function Chart({ label, children }: { label: string; children: React.ReactElement }) {
  return (
    <div role="img" aria-label={label} className="h-64 w-full min-w-0">
      {/* A first size, so recharts does not warn about -1 before it measures. */}
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        {children}
      </ResponsiveContainer>
    </div>
  );
}

/** Which line is which, by dash as well as colour. */
export function Key({ items }: { items: { label: string; color: string; dashed?: boolean }[] }) {
  return (
    <ul className="flex flex-wrap gap-4 text-xs text-text-secondary">
      {items.map((s) => (
        <li key={s.label} className="flex items-center gap-2">
          <span
            aria-hidden="true"
            className={`w-6 border-t-2 ${s.dashed ? "border-dashed" : ""}`}
            style={{ borderColor: s.color }}
          />
          {s.label}
        </li>
      ))}
    </ul>
  );
}
