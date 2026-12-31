"use client";

/**
 * Whether a plan fits, and when each purchase can be paid (TBD-907), from
 * GET /api/v1/scenarios/{id}/purchase-schedule. Every figure is the server's:
 * the only sum here is the average of a year of its balances.
 *
 * The plan is blamed for its own part only: what the household has left a month
 * is stated before the plan, and never without its everyday spending.
 */

import Link from "next/link";
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceDot,
  ReferenceLine,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { SeriesTooltip } from "@/components/charts/SeriesTooltip";
import { Chart, Key, TICK, isoOf, time } from "@/components/scenarios/PlanProjection";
import { CHART_SERIES, chartColor } from "@/lib/chart-colors";
import { formatMoney, formatMonthYear } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import type { PurchaseSchedule } from "@/lib/plans";
import {
  badgeError,
  badgeNeutral,
  badgeSuccess,
  badgeWarning,
  card,
  cardTitle,
  warning,
} from "@/lib/styles";

const PAST = { label: "Until now", color: "var(--color-text-primary)" };
const WITHOUT = { label: "If nothing changes", color: chartColor.axisTick };
const WITH = { label: "With this plan", color: CHART_SERIES[5] };
const SERIES = { past: PAST, without: WITHOUT, plan: WITH };

const HEADLINES = {
  fits: "This plan fits",
  tight: "This plan is tight",
  not_yet: "This plan does not fit yet",
};
const STATUS = {
  paid: ["Paid", badgeNeutral],
  fits: ["Fits", badgeSuccess],
  tight: ["Tight", badgeWarning],
  not_yet: ["Not yet", badgeError],
} as const;

type Money = (value: number | string) => string;
type Reason = PurchaseSchedule["reasons"][number];

const day = (iso: string) =>
  new Date(iso + "T00:00:00").toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });

/** What the household has left in an average month of the next year, before
 *  this plan: its everyday spending and other active plans taken off. */
export function leftEachMonth(schedule: PurchaseSchedule) {
  const first = schedule.periods[0];
  const last = schedule.periods[12];
  return (Number(last.without_plan) - Number(first.without_plan)) / 12;
}

function reasonText(r: Reason, names: Map<number, string>, schedule: PurchaseSchedule, money: Money) {
  const periods = schedule.periods.length;
  const name = (r.goal_id != null && names.get(r.goal_id)) || "A purchase";
  switch (r.code) {
    case "missing":
      return `${money(r.amount!)} is still missing after ${periods} months.`;
    case "late":
      return `The money is there by ${day(r.on!)}, after its date.`;
    case "same_period":
      return `The money is there by ${day(r.on!)}, but maybe not on its date.`;
    case "small_margin":
      return r.goal_id == null
        ? "The monthly amounts no longer fit if you spend 10% more and earn 10% less than usual."
        : "Late if you spend 10% more and earn 10% less than usual.";
    case "after_outlook":
      return Number(r.amount) > 0
        ? `Its date is more than ${periods} months away. ${money(r.amount!)} is not covered yet.`
        : `Its date is more than ${periods} months away, so this can still change.`;
    case "no_price":
      return `${name} has no price, so it is not counted.`;
    case "short_history":
      return "You have less than three months of history, so your everyday spending is still a guess.";
    case "below_buffer":
      return Number(schedule.buffer) > 0
        ? `By ${day(r.on!)} you would have ${money(r.amount!)} less than when this period started.`
        : `By ${day(r.on!)} you would be ${money(r.amount!)} below zero.`;
  }
}

export function PlanOutlook({
  schedule,
  names,
}: {
  schedule: PurchaseSchedule;
  names: Map<number, string>;
}) {
  useBalancesHidden(); // repaint on Hide balances (TBD-527)
  const money = (value: number | string) => formatMoney(value, schedule.currency);
  const say = (r: Reason) => reasonText(r, names, schedule, money);

  return (
    <section aria-label="Does this plan fit?" className="space-y-4">
      <Checks checks={schedule.checks} />
      <Answer schedule={schedule} money={money} say={say} />
      <Balance schedule={schedule} money={money} />
      <Purchases schedule={schedule} money={money} say={say} />
      <WhatWouldHelp schedule={schedule} money={money} />
      <p className="text-xs text-text-muted">
        A projection, not advice. It counts your recurring items, pending payments, all card debt,
        your usual everyday spending and your other active plans. Debt is paid off before purchases.
      </p>
    </section>
  );
}

function Checks({ checks }: { checks: PurchaseSchedule["checks"] }) {
  if (!checks.length) return null;
  const missing = checks.includes("no_income");
  return (
    <div className={warning} role="status">
      <p className="font-medium">
        {missing ? "No regular income found" : "Your recurring income does not show up in recent months"}
      </p>
      <p>
        {missing
          ? "Without it, no plan can fit. Add your salary in "
          : "The last three months had less than half of it. Check the amount in "}
        <Link href="/recurring" className="underline underline-offset-2">
          Recurring
        </Link>
        .
      </p>
    </div>
  );
}

function Answer({ schedule, money, say }: {
  schedule: PurchaseSchedule;
  money: Money;
  say: (r: Reason) => string;
}) {
  const { answer, everyday, purchases, reasons } = schedule;
  // The first purchase that decides the answer. The others' reasons are in the list below.
  const worst = purchases.find((p) => p.status === answer);
  const shown = reasons.filter(
    (r) => r.goal_id == null || r.goal_id === worst?.goal_id || r.code === "no_price",
  );
  const left = leftEachMonth(schedule);
  const months = `${everyday.history_months} ${everyday.history_months === 1 ? "month" : "months"}`;

  return (
    <div className={`${card} space-y-3 p-4`}>
      <h3 className="flex flex-wrap items-center gap-2 text-lg font-semibold text-text-primary">
        {answer ? HEADLINES[answer] : "Nothing to pay for yet"}
        {answer && <span className={STATUS[answer][1]}>{STATUS[answer][0]}</span>}
      </h3>
      {!answer && (
        <p className="text-sm text-text-secondary">
          Add a purchase with a price, or a monthly amount, to see if it fits.
        </p>
      )}
      {left < 0 && (
        <p className="text-sm text-danger">
          Even without this plan, you spend about {money(-left)} a month more than comes in.
        </p>
      )}
      {shown.length > 0 && (
        <ul className="space-y-1 text-sm text-text-primary">
          {shown.map((r) => (
            <li key={r.code + r.goal_id}>
              {r.goal_id != null && r.goal_id === worst?.goal_id && `${worst.name}: `}
              {say(r)}
            </li>
          ))}
        </ul>
      )}
      {purchases.length > 0 && (
        <p className="text-sm text-text-secondary">
          Purchases are paid from new money only. What you had when this period started is not used.
        </p>
      )}
      <dl className="grid gap-3 text-sm sm:grid-cols-2">
        <Figure label="Left each month without this plan" value={money(left)} />
        <Figure label="This plan’s monthly amounts" value={money(schedule.plan_monthly)} />
      </dl>
      <p className="text-xs text-text-muted">
        {everyday.history_months === 0
          ? "No everyday spending is counted: there is no history yet."
          : everyday.basis === "recent"
            ? `Your last three months were about ${money(
                Number(everyday.average_net) - Number(everyday.used_net),
              )} a month worse than your ${months} average, so this counts on those.`
            : `Everyday spending is about ${money(everyday.average_spending)} a month, from your last ${months}. It is already taken off.`}
      </p>
    </div>
  );
}

function Figure({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-text-secondary">{label}</dt>
      <dd className="text-lg font-medium tabular-nums text-text-primary">{value}</dd>
    </div>
  );
}

/** The period a purchase is paid in: the one its ``balance_after`` is of. */
function paidIn(schedule: PurchaseSchedule, p: PurchaseSchedule["purchases"][number]) {
  if (p.balance_after === null) return undefined;
  const date = p.target_date ?? p.ready_by!;
  return schedule.periods.find((period) => date <= period.end);
}

function Balance({ schedule, money }: { schedule: PurchaseSchedule; money: Money }) {
  const { history, periods, purchases } = schedule;
  type Row = { t: number; past?: number; without?: number; plan?: number };
  const rows: Row[] = history.map((h) => ({ t: time(h.on), past: Number(h.balance) }));
  // The lines leave from the last known balance.
  const now = rows[rows.length - 1];
  now.without = now.plan = now.past;
  for (const p of periods) {
    rows.push({ t: time(p.end), without: Number(p.without_plan), plan: Number(p.with_plan) });
  }

  // One dot per period, carrying the list numbers of what is paid in it.
  const dots = new Map<string, { y: number; numbers: number[] }>();
  purchases.forEach((p, i) => {
    const period = paidIn(schedule, p);
    if (!period) return;
    const dot = dots.get(period.end) ?? { y: Number(period.with_plan), numbers: [] };
    dot.numbers.push(i + 1);
    dots.set(period.end, dot);
  });

  const last = periods[periods.length - 1];
  const below = periods.find((p) => Number(p.with_plan) < 0);
  const already = periods.find((p) => Number(p.without_plan) < 0);
  const summary =
    `By ${formatMonthYear(last.end)} you would have ${money(last.with_plan)} with this plan, ` +
    `and ${money(last.without_plan)} if nothing changes.`;

  return (
    <div className={`${card} space-y-3 p-4`}>
      <h3 className={cardTitle}>What you have, less card debt</h3>
      <p className="text-sm text-text-primary">{summary}</p>
      {below && (
        <p className="text-sm text-danger">
          {already && already.end <= below.end
            ? `It drops below zero by ${day(already.end)}, even without this plan.`
            : `With this plan it drops below zero by ${day(below.end)}.`}
        </p>
      )}
      <Chart label={summary}>
        <LineChart data={rows} margin={{ top: 20, right: 16, left: 0, bottom: 0 }}>
          <CartesianGrid stroke="var(--color-border)" vertical={false} />
          <XAxis
            dataKey="t"
            type="number"
            scale="time"
            domain={["dataMin", "dataMax"]}
            tick={TICK}
            tickFormatter={(t: number) => formatMonthYear(isoOf(t))}
            minTickGap={32}
          />
          <YAxis tick={TICK} tickFormatter={money} width={104} />
          <ReferenceLine y={0} stroke="var(--color-border-strong)" />
          <Tooltip
            content={({ active, payload, label }) => (
              <SeriesTooltip
                active={active}
                payload={payload as never}
                label={typeof label === "number" ? day(isoOf(label)) : undefined}
                resolve={(e) => SERIES[e.dataKey as keyof typeof SERIES] ?? null}
                format={money}
              />
            )}
          />
          <Line
            dataKey="without"
            name={WITHOUT.label}
            stroke={WITHOUT.color}
            strokeDasharray="4 4"
            dot={false}
            animationDuration={220}
          />
          <Line
            dataKey="plan"
            name={WITH.label}
            stroke={WITH.color}
            strokeWidth={2}
            dot={false}
            animationDuration={220}
          />
          <Line
            dataKey="past"
            name={PAST.label}
            stroke={PAST.color}
            strokeWidth={2}
            dot={false}
            animationDuration={220}
          />
          {[...dots].map(([end, dot]) => (
            <ReferenceDot
              key={end}
              x={time(end)}
              y={dot.y}
              r={5}
              fill={WITH.color}
              stroke="var(--color-surface)"
              label={{
                value: dot.numbers.join(", "),
                position: "top",
                fill: "var(--color-text-primary)",
                fontSize: 12,
              }}
            />
          ))}
        </LineChart>
      </Chart>
      <Key items={[PAST, { ...WITHOUT, dashed: true }, WITH]} />
      <p className="text-xs text-text-muted">
        {dots.size > 0 && "The numbers are the purchases in the list below. "}
        Money in a goal’s own account is not in this chart.
      </p>
    </div>
  );
}

function Purchases({ schedule, money, say }: {
  schedule: PurchaseSchedule;
  money: Money;
  say: (r: Reason) => string;
}) {
  if (!schedule.purchases.length) return null;
  return (
    <div className={card}>
      <h3 className={`${cardTitle} px-4 pt-4`}>Your purchases, in order</h3>
      <ol className="divide-y divide-border">
        {schedule.purchases.map((p, i) => {
          const [label, badge] = STATUS[p.status];
          const reason = schedule.reasons.find((r) => r.goal_id === p.goal_id);
          const covered = Number(p.paid) + Number(p.saved);
          return (
            <li key={p.goal_id} className="space-y-1 p-4 text-sm">
              <div className="flex items-start justify-between gap-3">
                <p className="min-w-0 font-medium text-text-primary wrap-anywhere">
                  {i + 1}. {p.name}
                </p>
                <span className={`${badge} shrink-0`}>{label}</span>
              </div>
              <p className="tabular-nums text-text-secondary">
                {money(p.price)}
                {p.target_date && ` on ${day(p.target_date)}`}
                {p.status !== "paid" && covered > 0 && `, ${money(covered)} already paid or saved`}
              </p>
              {reason ? (
                <p className="text-text-primary">{say(reason)}</p>
              ) : (
                p.status === "fits" &&
                Number(p.needed) > 0 && (
                  <p className="text-text-primary">The money is there by {day(p.ready_by!)}.</p>
                )
              )}
              {p.balance_after !== null && (
                <p className="tabular-nums text-text-secondary">
                  You would have {money(p.balance_after)} at the end of that period.
                </p>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}

function WhatWouldHelp({ schedule, money }: { schedule: PurchaseSchedule; money: Money }) {
  const { answer, extra_monthly, purchases, reasons, rising } = schedule;
  if (answer !== "not_yet") return null;
  const late = purchases.filter(
    (p) => p.ready_by && reasons.some((r) => r.code === "late" && r.goal_id === p.goal_id),
  );
  // Later dates are enough only when every purchase that does not fit is late.
  const move = late.length > 0 && late.length === purchases.filter((p) => p.status === "not_yet").length;
  const more = Number(extra_monthly) > 0;
  return (
    <div className={`${card} space-y-3 p-4 text-sm`}>
      <h3 className={cardTitle}>{more && move ? "Either of these would be just enough" : "What would help"}</h3>
      <ul className="list-disc space-y-1 pl-5 text-text-primary">
        {more && (
          <li>About {money(extra_monthly)} more each month, by earning more or spending less.</li>
        )}
        {move && (
          <li>
            Later dates: {late.map((p) => `${p.name} after ${day(p.ready_by!)}`).join(", ")}.
          </li>
        )}
      </ul>
      {rising.length > 0 && (
        <>
          <p className="font-medium text-text-primary">Spending that went up in the last three months</p>
          <ul className="space-y-1 tabular-nums text-text-secondary">
            {rising.map((r) => (
              <li key={r.category_id}>
                {r.name}: {money(r.recent)} a month, usually {money(r.usual)}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
