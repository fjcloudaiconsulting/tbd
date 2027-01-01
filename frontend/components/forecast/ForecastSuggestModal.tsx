"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import AiSuggestForm, { AI_NOT_SET_UP, aiOutcomeMessage, MAX_AMOUNT, type AiOutcome } from "@/components/ai/AiSuggestForm";
import Spinner from "@/components/ui/Spinner";
import { ApiResponseError, apiFetch, extractErrorMessage } from "@/lib/api";
import { maskMoneyText } from "@/lib/format";
import { useFocusTrap } from "@/lib/hooks/use-focus-trap";
import { useMoney } from "@/lib/hooks/use-org-currency";
import { btnPrimary, btnSecondary, card, error as errorCls } from "@/lib/styles";
import type { ForecastPlan } from "@/lib/types";

type ItemType = "income" | "expense";
type ItemSource = "manual" | "recurring" | "history";

interface PlanItem {
  item_id: number;
  category_id: number;
  category_name: string;
  type: ItemType;
  planned_amount: string | number;
  /** Already settled or pending in the period. */
  committed_amount: string | number;
  /** What Refresh would plan here now for a recurring item in the period, else zero. */
  recurring_minimum: string | number;
  source: ItemSource;
}

/** GET /forecast-plans/suggestion-base: what populate would add, and what the plan has. */
interface ForecastBase {
  plan_status: "draft" | "active" | null;
  suggestions: {
    category_id: number;
    category_name: string;
    type: ItemType;
    calculated_amount: string | number;
    committed_amount: string | number;
    source: ItemSource;
  }[];
  existing: PlanItem[];
}

/** One row of POST /ai/forecast/suggest; `rowsOf` builds the same from the base. */
interface Row {
  /** The automatic item already in the plan; null when applying adds one. */
  item_id: number | null;
  category_id: number;
  category_name: string;
  type: ItemType;
  calculated_amount: string | number;
  suggested_amount: string | number;
  suggested_by: "ai" | "calculated";
  source: ItemSource;
  reasoning: string;
}

interface AiResponse extends AiOutcome {
  suggestions: Row[];
  fixed: PlanItem[];
}

interface Props {
  open: boolean;
  planId: number;
  periodStart: string;
  /** AI forecasts are in the plan and a provider is connected. */
  aiAvailable: boolean;
  /** AI forecasts are in the plan, but no provider is connected. */
  aiNotSetUp?: boolean;
  onApplied: (plan: ForecastPlan) => void;
  onClose: () => void;
}

const keyOf = (r: { category_id: number; type: ItemType }) => `${r.category_id}:${r.type}`;
const canSave = (r: Row) => Number(r.suggested_amount) <= MAX_AMOUNT;
/** Applying changes the plan: a new item, or another amount for an automatic one. */
const changesPlan = (r: Row) =>
  canSave(r) && (r.item_id === null || Number(r.suggested_amount) !== Number(r.calculated_amount));

const highest = (...amounts: (string | number)[]) =>
  amounts.reduce((top, amount) => (Number(amount) > Number(top) ? amount : top));
const recurringMinimum = (r: ForecastBase["suggestions"][number] | PlanItem) =>
  "recurring_minimum" in r ? r.recurring_minimum : r.source === "recurring" ? r.calculated_amount : 0;

// Same amounts and reasons as suggest_forecast gives without the AI.
function rowsOf(base: ForecastBase): Row[] {
  const row = (
    r: ForecastBase["suggestions"][number],
    item_id: number | null,
    recurring: string | number,
  ): Row => {
    const planned = highest(r.calculated_amount, recurring);
    const source = Number(recurring) > 0 ? "recurring" : r.source;
    return {
      ...r,
      item_id,
      source,
      suggested_amount: highest(planned, r.committed_amount),
      suggested_by: "calculated",
      reasoning:
        Number(r.committed_amount) > Number(planned)
          ? "This period already has this much."
          : source === "recurring"
            ? "Based on your recurring items and recent history."
            : "Based on your recent history.",
    };
  };
  return [
    ...base.suggestions.map((s) => row(s, null, recurringMinimum(s))),
    ...base.existing
      .filter((i) => i.source !== "manual")
      .map((i) => row({ ...i, calculated_amount: i.planned_amount }, i.item_id, recurringMinimum(i))),
  ];
}

export default function ForecastSuggestModal({
  open,
  planId,
  periodStart,
  aiAvailable,
  aiNotSetUp = false,
  onApplied,
  onClose,
}: Props) {
  const money = useMoney();
  const dialogRef = useRef<HTMLDivElement>(null);
  // Bumped on open and close: a late answer must not land in another opening.
  const openingRef = useRef(0);
  const [loading, setLoading] = useState(false);
  const [rows, setRows] = useState<Row[]>([]);
  const [fixed, setFixed] = useState<PlanItem[]>([]);
  // Rows the user unticked. Everything else that changes the plan is applied.
  const [skipped, setSkipped] = useState<Set<string>>(new Set());
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [instruction, setInstruction] = useState("");
  const [asking, setAsking] = useState(false);
  const [applying, setApplying] = useState(false);

  useFocusTrap({ active: open, containerRef: dialogRef });

  useEffect(() => {
    if (!open) return;
    const handleKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      onClose();
    };
    document.addEventListener("keydown", handleKey);
    return () => document.removeEventListener("keydown", handleKey);
  }, [open, onClose]);

  const fetchBase = useCallback(
    () => apiFetch<ForecastBase>(`/api/v1/forecast-plans/suggestion-base?period_start=${periodStart}`),
    [periodStart],
  );

  function show(base: ForecastBase) {
    setRows(rowsOf(base));
    setFixed(base.existing.filter((i) => i.source === "manual"));
  }

  function showChanged(base: ForecastBase) {
    show(base);
    setMessage("The plan changed while this window was open. Nothing was saved. These are the current amounts.");
  }

  useEffect(() => {
    if (!open) return;
    const opening = ++openingRef.current;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- reset the window's state each time it opens, before fetching the calculated amounts
    setLoading(true);
    setRows([]);
    setFixed([]);
    setSkipped(new Set());
    setError("");
    setMessage("");
    setInstruction("");
    setAsking(false);
    setApplying(false);
    // Calculated amounts only: opening the window never calls the AI.
    fetchBase()
      .then((base) => {
        if (openingRef.current === opening && base) show(base);
      })
      .catch((err) => {
        if (openingRef.current === opening) setError(extractErrorMessage(err));
      })
      .finally(() => {
        if (openingRef.current === opening) setLoading(false);
      });
    return () => {
      openingRef.current += 1;
    };
  }, [open, fetchBase]);

  async function handleAskAi() {
    const opening = openingRef.current;
    setAsking(true);
    setMessage("");
    try {
      const res = await apiFetch<AiResponse>("/api/v1/ai/forecast/suggest", {
        method: "POST",
        body: JSON.stringify({ period_start: periodStart, instruction: instruction.trim() || null }),
      });
      if (openingRef.current !== opening || !res) return;
      setRows(res.suggestions);
      setFixed(res.fixed);
      setMessage(aiOutcomeMessage(res));
    } catch (err) {
      if (openingRef.current !== opening) return;
      setMessage(`AI suggestions failed: ${maskMoneyText(extractErrorMessage(err))} The amounts below did not change.`);
    } finally {
      if (openingRef.current === opening) setAsking(false);
    }
  }

  const chosen = useMemo(
    () => rows.filter((r) => changesPlan(r) && !skipped.has(keyOf(r))),
    [rows, skipped],
  );

  async function handleApply() {
    const opening = openingRef.current;
    setError("");
    setMessage("");
    setApplying(true);
    try {
      // Catches what the save cannot see: an item replaced or set by hand at the
      // same amount, or an amount that is now too low. A change after this check is refused by the save itself.
      const base = await fetchBase();
      const now = new Map(base.existing.map((i) => [keyOf(i), i]));
      const least = new Map(
        [...base.suggestions, ...base.existing].map((r) => [
          keyOf(r),
          Number(highest(r.committed_amount, recurringMinimum(r))),
        ]),
      );
      const stale =
        base.plan_status === "active" ||
        chosen.some((r) => {
          const item = now.get(keyOf(r));
          // A payment or bill added since then can need more than this amount.
          if (Number(r.suggested_amount) < (least.get(keyOf(r)) ?? 0)) return true;
          if (r.item_id === null) return item !== undefined;
          return (
            !item ||
            item.item_id !== r.item_id ||
            item.source === "manual" ||
            Number(item.planned_amount) !== Number(r.calculated_amount)
          );
        });
      if (openingRef.current !== opening) return;
      if (stale) {
        showChanged(base);
        return;
      }
      const plan = await apiFetch<ForecastPlan>(`/api/v1/forecast-plans/${planId}/items/bulk`, {
        method: "POST",
        body: JSON.stringify({
          items: chosen.map((r) => ({
            category_id: r.category_id,
            type: r.type,
            planned_amount: r.suggested_amount,
            // null: the item must not exist yet.
            expected_amount: r.item_id === null ? null : r.calculated_amount,
          })),
        }),
      });
      onApplied(plan);
      if (openingRef.current === opening) onClose();
    } catch (err) {
      if (openingRef.current !== opening) return;
      const base =
        err instanceof ApiResponseError && err.code === "forecast_item_changed"
          ? await fetchBase().catch(() => null)
          : null;
      if (openingRef.current !== opening) return;
      if (base) showChanged(base);
      else setError(extractErrorMessage(err));
    } finally {
      if (openingRef.current === opening) setApplying(false);
    }
  }

  function toggle(key: string) {
    setSkipped((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  }

  if (!open) return null;

  const th = "py-2 pr-3 text-xs font-medium text-text-muted";

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-modal-scrim p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="forecast-suggest-title"
    >
      <div ref={dialogRef} className={`${card} relative max-h-[90vh] w-full max-w-3xl overflow-y-auto`}>
        <div className="flex items-start justify-between border-b border-border-subtle px-6 py-4">
          <div>
            <h2 id="forecast-suggest-title" className="text-base font-semibold text-text-primary">
              Suggest plan amounts
            </h2>
            <p className="mt-1 text-xs text-text-muted">
              Calculated from your recurring items and recent history. Nothing is saved until you
              click Apply.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-sm text-text-muted hover:text-text-primary"
            aria-label="Close"
          >
            ✕
          </button>
        </div>

        <div className="px-6 py-5">
          {loading && (
            <div className="flex justify-center py-12">
              <Spinner />
            </div>
          )}

          {!loading && rows.length === 0 && !error && (
            <div className="py-10 text-center" data-testid="forecast-suggest-empty">
              <p className="text-sm font-medium text-text-primary">Nothing to suggest</p>
              <p className="mt-2 text-xs text-text-muted">
                {fixed.length > 0
                  ? "Every item in this plan was set by you."
                  : "Not enough recurring items or recent history to suggest amounts."}
              </p>
            </div>
          )}

          {!loading && rows.length > 0 && aiAvailable && (
            <AiSuggestForm
              instruction={instruction}
              onInstruction={setInstruction}
              onAsk={() => void handleAskAi()}
              asking={asking}
              disabled={applying}
            />
          )}
          <p role="status" className="mb-4 text-sm text-text-secondary empty:hidden">
            {message || (!loading && rows.length > 0 && aiNotSetUp ? AI_NOT_SET_UP : "")}
          </p>

          {(["income", "expense"] as const).map((type) => {
            const ofType = rows.filter((r) => r.type === type);
            if (ofType.length === 0) return null;
            return (
              <section key={type} className="mb-5" data-testid={`forecast-suggest-${type}`}>
                <h3 className="text-sm font-medium text-text-primary">
                  {type === "income" ? "Income" : "Expenses"}
                </h3>
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="border-b border-border-subtle text-left">
                        <th className={th}>Apply</th>
                        <th className={th}>Category</th>
                        <th className={`${th} text-right`}>Suggested</th>
                        <th className="py-2 text-xs font-medium text-text-muted">Basis</th>
                      </tr>
                    </thead>
                    <tbody>
                      {ofType.map((r) => {
                        const key = keyOf(r);
                        return (
                          <tr
                            key={key}
                            className="border-b border-border-subtle/60 align-top"
                            data-testid={`forecast-suggest-row-${key}`}
                          >
                            <td className="py-2 pr-3">
                              {changesPlan(r) ? (
                                <input
                                  type="checkbox"
                                  aria-label={`Apply ${r.category_name}`}
                                  checked={!skipped.has(key)}
                                  onChange={() => toggle(key)}
                                  disabled={applying}
                                  className="h-4 w-4 accent-accent"
                                />
                              ) : (
                                <span className="text-xs text-text-muted">
                                  {canSave(r) ? "In plan" : "Too large to save"}
                                </span>
                              )}
                            </td>
                            <td className="py-2 pr-3 text-text-primary">{r.category_name}</td>
                            <td className="py-2 pr-3 text-right tabular-nums text-text-primary">
                              {money(Number(r.suggested_amount))}
                              {(r.suggested_by === "ai" || Number(r.suggested_amount) !== Number(r.calculated_amount)) && (
                                <span className="block text-xs text-text-muted">
                                  {r.item_id === null ? "Calculated" : "In plan"}:{" "}
                                  {money(Number(r.calculated_amount))}
                                </span>
                              )}
                            </td>
                            <td className="py-2 text-xs text-text-muted">
                              <span className="block font-medium text-text-secondary sm:mr-2 sm:inline">
                                {r.suggested_by === "ai" ? "AI" : "Calculated"}
                              </span>
                              {maskMoneyText(r.reasoning)}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </section>
            );
          })}

          {rows.length > 0 && (
            <p className="text-xs text-text-muted">
              Items you apply count as set by you, so &quot;Refresh from sources&quot; keeps them.
            </p>
          )}

          {fixed.length > 0 && (
            <div className="mt-5" data-testid="forecast-suggest-fixed">
              <h3 className="text-xs font-medium text-text-muted">Set by you. These do not change.</h3>
              <ul className="mt-2 text-sm text-text-secondary">
                {fixed.map((i) => (
                  <li key={i.item_id} className="flex justify-between py-1">
                    <span>
                      {i.category_name} ({i.type})
                    </span>
                    <span className="tabular-nums">{money(Number(i.planned_amount))}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {error && (
            <div className={`mt-4 ${errorCls}`} role="alert">
              {error}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-border-subtle bg-surface-raised/30 px-6 py-3">
          <button type="button" onClick={onClose} className={btnSecondary}>
            Cancel
          </button>
          {rows.length > 0 && (
            <button
              type="button"
              onClick={() => void handleApply()}
              disabled={applying || asking || chosen.length === 0}
              className={btnPrimary}
            >
              {applying ? "Applying..." : `Apply ${chosen.length} item${chosen.length === 1 ? "" : "s"}`}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
