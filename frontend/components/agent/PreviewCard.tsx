"use client";

// A staged agent write, rendered from the server's stored preview (TBD-581,
// spec TBD-558 4.4). Never from model text: the headline, the change rows and
// the warnings are all server fields. Applying or discarding is an explicit
// click; the model has no way to press either.

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { statementChanges } from "./StatementChanges";
import { AlertTriangle, ArrowRight, Check } from "lucide-react";

import { ApiResponseError, apiFetch, extractErrorMessage } from "@/lib/api";
import {
  actionHeadline, changeLabel, changeValue, drillDown, isDelta, isNew, rowLabel, summaryChange,
  summaryLabel, summaryTotal, text, utcDate,
} from "@/lib/agent/present";
import type { ActionChange, DriftRow, StagedAction } from "@/lib/agent/types";
import { maskMoneyText } from "@/lib/format";
import { useBalancesHidden } from "@/lib/hooks/use-org-currency";
import {
  badgeError, badgeNeutral, badgeSuccess, btnPrimary, btnSecondary, cardTitle, focusInset,
  error as errorCls, warning as warningCls,
} from "@/lib/styles";

export type Outcome = "done" | "cancelled" | "expired" | "failed" | "decided";

interface Props {
  tool: string;
  action: StagedAction;
  // Revert only: what moved since the original action ran (409 revert_drift).
  drift?: DriftRow[];
  // Move focus to the heading when the card mounts (a fresh preview).
  autoFocus?: boolean;
  // The brass Apply belongs to one card per screen (the One Brass Rule).
  emphasis?: boolean;
  applyLabel?: string;
  // A restored decision: a card that was already applied shows no Apply.
  outcome?: Outcome;
  // A stale swap replaced the action; the host records the fresh one.
  onSwap?: (action: StagedAction) => void;
  onDecided?: (outcome: Outcome, action: StagedAction) => void;
  // The action the card currently holds (a stale swap replaces it) and
  // whether a decision is in flight, for a host that may close the card.
  onState?: (state: { actionId: string; busy: boolean }) => void;
}

const TH = "pb-1 text-left text-xs font-semibold uppercase tracking-[0.08em] text-text-secondary";

// After a stale swap, Apply ignores clicks briefly, so the second click of a
// double click cannot apply a diff nobody has read.
const REARM_MS = 750;

const OUTCOME: Record<Outcome, { label: string; cls: string }> = {
  done: { label: "Applied", cls: badgeSuccess },
  cancelled: { label: "Discarded", cls: badgeNeutral },
  expired: { label: "Expired", cls: badgeNeutral },
  failed: { label: "Not applied", cls: badgeError },
  decided: { label: "Already decided", cls: badgeNeutral },
};

function subject(tool: string, ctx: Record<string, unknown>): string {
  return text(tool.startsWith("transactions_") ? ctx.description : ctx.category_name);
}

const rowKey = (c: { entity: string; id: unknown }) => `${c.entity}:${JSON.stringify(c.id)}`;

// How each change row reads: a counter or balance by its movement, a new row
// by its value, and a deleted row as deleted. Deletion is what the server
// states in `context.deleted`, never inferred from fields going to null (an
// edit can clear several fields).
function shapes(changes: ActionChange[], ctx: Record<string, unknown>) {
  const stated = Array.isArray(ctx.deleted) ? (ctx.deleted as { entity: string; id: unknown }[]) : [];
  const deleted = new Set(stated.map(rowKey));
  // Name the row only when the preview touches several rows of one kind.
  const kinds = new Map<string, number>();
  for (const k of new Set(changes.map(rowKey))) kinds.set(k.split(":")[0], (kinds.get(k.split(":")[0]) ?? 0) + 1);
  return {
    deleted: (c: ActionChange) => deleted.has(rowKey(c)),
    named: (c: ActionChange) => (kinds.get(c.entity) ?? 0) > 1,
  };
}

function timeOf(iso: string): string {
  return utcDate(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

export default function PreviewCard({
  tool, action: initial, drift, autoFocus, emphasis = true, applyLabel = "Apply change", outcome: seeded,
  onSwap, onDecided, onState,
}: Props) {
  const hidden = useBalancesHidden(); // repaints amounts on Hide balances (TBD-527)
  const [action, setAction] = useState(initial);
  const [outcome, setOutcome] = useState<Outcome | null>(seeded ?? null);
  const [busy, setBusy] = useState<"confirm" | "cancel" | null>(null);
  const [notice, setNotice] = useState("");
  const [failure, setFailure] = useState("");
  const busyRef = useRef(false);
  const armedAt = useRef(0);
  // Focus lands on the whole card (announced by its heading) and the card is
  // scrolled fully into view, Apply included.
  const cardRef = useRef<HTMLElement>(null);
  const focusCard = () => {
    cardRef.current?.focus({ preventScroll: true });
    cardRef.current?.scrollIntoView?.({ block: "nearest" });
  };

  useEffect(() => {
    if (autoFocus) focusCard();
  }, [autoFocus]);

  useEffect(() => {
    onState?.({ actionId: action.action_id, busy: busy !== null });
  }, [onState, action.action_id, busy]);

  const finish = (o: Outcome, a: StagedAction) => {
    setOutcome(o);
    focusCard(); // the buttons are gone; keep the reader in the card
    onDecided?.(o, a);
  };

  // Hidden balances mask every amount; applying a money change unseen would be
  // blind consent to a ledger write, so Apply waits until balances are shown.
  const headline = actionHeadline(tool, action.summary, action.changes);
  const summaries = action.summaries ?? [];
  const blind = hidden && (
    action.changes.some((c) => c.currency) || maskMoneyText(headline) !== headline
    || summaries.some((s) => s.totals.currency || s.sample.some((c) => c.currency))
  );

  async function decide(kind: "confirm" | "cancel") {
    if (busyRef.current || (kind === "confirm" && (blind || Date.now() < armedAt.current))) return;
    busyRef.current = true;
    setBusy(kind);
    setFailure("");
    try {
      await apiFetch(`/api/v1/agent/actions/${encodeURIComponent(action.action_id)}/${kind}`, {
        method: "POST",
      });
      finish(kind === "confirm" ? "done" : "cancelled", action);
    } catch (err) {
      const code = err instanceof ApiResponseError ? err.code : undefined;
      const detail = (err instanceof ApiResponseError ? err.detail : null) as
        | (StagedAction & { status?: string })
        | null;
      if (code === "preview_stale" && detail?.action_id) {
        setAction({ ...detail });
        onSwap?.({ ...detail });
        setNotice("The data changed since this was proposed. Review the updated change.");
        armedAt.current = Date.now() + REARM_MS;
        focusCard();
      } else if (code === "action_expired") {
        finish("expired", action);
      } else if (code === "action_in_progress") {
        finish("decided", action);
      } else if (code === "action_already_decided") {
        const s = detail?.status;
        finish(s === "done" ? "done" : s === "cancelled" ? "cancelled" : "decided", action);
      } else {
        setFailure(extractErrorMessage(err, "") || "The change was not applied.");
        // Rate limits and an unavailable store refuse before the action is
        // claimed, so it can still be applied; any other failure is final.
        const status = err instanceof ApiResponseError ? err.status : 0;
        if (kind === "confirm" && status !== 429 && status !== 503 && status !== 0) finish("failed", action);
      }
    } finally {
      busyRef.current = false;
      setBusy(null);
    }
  }

  const ctx = action.context ?? {};
  const primary = action.changes[0];
  const shape = shapes(action.changes, ctx);
  const about = subject(tool, ctx);
  const link = drillDown(primary);
  const headingId = `preview-${action.action_id}`;
  const changeRow = (c: ActionChange, i: number, named: boolean, deleted: boolean) => (
    <div
      key={`${c.entity}-${text(c.id)}-${c.field}-${i}`}
      className="grid gap-1 px-5 py-2.5 sm:grid-cols-[11rem_1fr] sm:gap-4"
    >
      <dt className="text-xs text-text-secondary sm:pt-0.5">
        {named && <span className="block text-text-muted">{rowLabel(c)}</span>}
        {changeLabel(c)}
      </dt>
      <dd className="flex flex-wrap items-center gap-x-2 text-sm tabular-nums [overflow-wrap:anywhere]">
        {isDelta(c) || (isNew(c.id) && c.before === null) ? (
          <bdi className="font-medium text-text-primary">{changeValue(c, "after", primary, ctx)}</bdi>
        ) : (
          <>
            <bdi className="text-text-secondary">{changeValue(c, "before", primary, ctx)}</bdi>
            <ArrowRight aria-hidden className="h-3.5 w-3.5 shrink-0 text-text-muted" strokeWidth={1.75} />
            <span className="sr-only">to</span>
            <bdi className="font-medium text-text-primary">
              {deleted ? "Deleted" : changeValue(c, "after", primary, ctx)}
            </bdi>
          </>
        )}
      </dd>
    </div>
  );
  const sameRow = (d: DriftRow) => (c: ActionChange) =>
    c.entity === d.entity && text(c.id) === text(d.id) && c.field === d.field;

  return (
    <section
      ref={cardRef}
      tabIndex={-1}
      aria-labelledby={headingId}
      className={`rounded-lg border border-border bg-surface ${focusInset}`}
      data-testid="preview-card"
    >
      <div className="px-5 pt-4">
        <p className={cardTitle}>Proposed change</p>
        <h3
          id={headingId}
          className="mt-1 text-base font-semibold text-text-primary"
        >
          {maskMoneyText(headline)}
        </h3>
        {about && (
          <p className="mt-0.5 text-sm text-text-secondary [overflow-wrap:anywhere]">
            <bdi>{about}</bdi>
          </p>
        )}
      </div>

      {(tool === "imports_confirm" ? statementChanges(action) : null) ?? (
        <dl className="mt-3 divide-y divide-border-subtle border-y border-border-subtle">
          {action.changes.map((c, i) => changeRow(c, i, shape.named(c), shape.deleted(c)))}
        </dl>
      )}

      {summaries.map((s, i) => {
        const id = `${headingId}-summary-${i}`;
        const shown = new Set(s.sample.map(rowKey)).size;
        const change = summaryChange(s);
        const total = summaryTotal(s);
        return (
          <div
            key={id}
            role="group"
            aria-labelledby={id}
            className="border-b border-border-subtle pt-3"
            data-testid="preview-summary"
          >
            <p id={id} className="px-5 text-sm font-medium text-text-primary">{summaryLabel(s)}</p>
            {change && (
              <p className="mt-0.5 flex px-5 flex-wrap items-center gap-x-2 text-sm tabular-nums text-text-secondary">
                <span>{changeLabel(change)}:</span>
                <bdi>{changeValue(change, "before", primary, ctx)}</bdi>
                <ArrowRight aria-hidden className="h-3.5 w-3.5 shrink-0 text-text-muted" strokeWidth={1.75} />
                <span className="sr-only">to</span>
                <bdi className="font-medium text-text-primary">{changeValue(change, "after", primary, ctx)}</bdi>
              </p>
            )}
            {total && <p className="mt-0.5 px-5 text-sm tabular-nums text-text-secondary">Total <bdi>{total}</bdi></p>}
            <p className="mt-1 px-5 text-xs text-text-muted">Showing {shown} of {s.count}</p>
            <dl className="mt-1 divide-y divide-border-subtle">
              {s.sample.map((c, j) => changeRow(c, j, true, s.change === "delete"))}
            </dl>
          </div>
        );
      })}

      <div className="space-y-3 px-5 py-4">
        {(action.warnings ?? []).map((w) => (
          <p key={w} className={`${warningCls} flex gap-2`}>
            <AlertTriangle aria-hidden className="mt-0.5 h-4 w-4 shrink-0" strokeWidth={1.75} />
            <span>{text(w)}</span>
          </p>
        ))}

        {drift && drift.length > 0 && (
          <div data-testid="drift">
            <p className={`${warningCls} flex gap-2`}>
              <AlertTriangle aria-hidden className="mt-0.5 h-4 w-4 shrink-0" strokeWidth={1.75} />
              <span>This changed after the agent applied it. Reverting overwrites the current value.</span>
            </p>
            <table className="mt-3 w-full text-left text-sm">
              <thead>
                <tr>
                  <th scope="col" className={`${TH} pr-3`}>Field</th>
                  <th scope="col" className={`${TH} pr-3`}>After the change</th>
                  <th scope="col" className={TH}>Now</th>
                </tr>
              </thead>
              <tbody>
                {drift.map((d, i) => {
                  const c: ActionChange = {
                    entity: d.entity, id: d.id, field: d.field, before: d.expected, after: d.current,
                    currency: action.changes.find(sameRow(d))?.currency,
                  };
                  return (
                    <tr key={`${d.field}-${i}`} className="align-top tabular-nums">
                      <td className="py-1 pr-3 text-text-secondary">{changeLabel(c)}</td>
                      <td className="py-1 pr-3 text-text-primary"><bdi>{changeValue(c, "before", primary, ctx)}</bdi></td>
                      <td className="py-1 font-medium text-text-primary"><bdi>{changeValue(c, "after", primary, ctx)}</bdi></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {notice && !outcome && <p role="status" className="text-sm text-info">{notice}</p>}
        {blind && !outcome && (
          <p id={`${headingId}-hidden`} className="text-sm text-text-secondary">
            Amounts are hidden. Show balances to review this change before applying it.
          </p>
        )}
        {outcome === "expired" && (
          <p className="text-sm text-text-secondary">
            This change expired before it was applied. Ask again for a fresh one.
          </p>
        )}
        {failure && <p role="alert" className={errorCls}>{failure}</p>}

        <div className="flex flex-col-reverse gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-text-secondary">
            {!outcome && <span>Expires at {timeOf(action.expires_at)}</span>}
            {link && (
              <Link
                href={link.href}
                prefetch={false}
                className="inline-flex min-h-6 items-center text-sm text-text-primary underline underline-offset-2 hover:text-accent"
              >
                {link.label}
              </Link>
            )}
          </div>
          {outcome ? (
            <p role="status" className="flex items-center">
              <span className={OUTCOME[outcome].cls}>
                {outcome === "done" && <Check aria-hidden className="h-3.5 w-3.5" strokeWidth={2} />}
                {OUTCOME[outcome].label}
              </span>
            </p>
          ) : (
            <div className="flex flex-col-reverse gap-2 sm:flex-row">
              <button
                type="button"
                onClick={() => decide("cancel")}
                aria-disabled={busy !== null}
                className={`${btnSecondary} min-h-[44px] aria-disabled:opacity-60 sm:min-h-0`}
              >
                {busy === "cancel" ? "Discarding…" : "Discard"}
              </button>
              <button
                type="button"
                onClick={() => decide("confirm")}
                aria-disabled={busy !== null || blind}
                aria-describedby={blind ? `${headingId}-hidden` : undefined}
                className={`${emphasis ? btnPrimary : btnSecondary} min-h-[44px] aria-disabled:opacity-60 sm:min-h-0`}
              >
                {busy === "confirm" ? "Applying…" : drift?.length ? "Revert anyway" : applyLabel}
              </button>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
