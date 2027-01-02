"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import AiSuggestForm, { AI_NOT_SET_UP, aiOutcomeMessage, MAX_AMOUNT, type AiOutcome } from "@/components/ai/AiSuggestForm";
import Spinner from "@/components/ui/Spinner";
import { apiFetch, extractErrorMessage } from "@/lib/api";
import { maskMoneyText } from "@/lib/format";
import { useFocusTrap } from "@/lib/hooks/use-focus-trap";
import { useMoney } from "@/lib/hooks/use-org-currency";
import { btnPrimary, btnSecondary, card, error as errorCls } from "@/lib/styles";

/** A calculated row; the AI endpoint adds the last three fields. */
export interface SuggestionRow {
  category_id: number;
  category_name: string;
  average_amount: string | number;
  months_averaged: number;
  planned_amount: string | number;
  /** Already settled or pending in the period. */
  committed_amount: string | number;
  calculated_amount: string | number;
  suggested_amount?: string | number;
  source?: "ai" | "calculated";
  reasoning?: string;
}

export interface SuggestionResponse extends AiOutcome {
  period_start: string;
  suggestions: SuggestionRow[];
  existing: { budget_id: number; category_name: string; amount: string | number }[];
}

interface Props {
  open: boolean;
  /** The open or next period's start_date; every created budget is scoped to it. */
  periodStart: string;
  /** AI budgets are in the plan and a provider is connected. */
  aiAvailable: boolean;
  /** AI budgets are in the plan, but no provider is connected. */
  aiNotSetUp?: boolean;
  /** Called after budgets are created so the parent can reload its list. */
  onApplied: () => void;
  onClose: () => void;
}

const amountOf = (row: SuggestionRow) => Number(row.suggested_amount ?? row.calculated_amount);
const canSave = (row: SuggestionRow) => amountOf(row) <= MAX_AMOUNT;

function basisOf(row: SuggestionRow): string {
  if (row.reasoning) return row.reasoning;
  if (Number(row.committed_amount) > Math.max(Number(row.planned_amount), Number(row.average_amount))) {
    return "This period already has this much.";
  }
  if (Number(row.planned_amount) > Number(row.average_amount)) {
    return "Based on what is already planned for this period and your recent spending.";
  }
  const months = row.months_averaged;
  return `Based on your average over the last ${months} month${months === 1 ? "" : "s"}.`;
}

export default function BudgetDraftModal({
  open,
  periodStart,
  aiAvailable,
  aiNotSetUp = false,
  onApplied,
  onClose,
}: Props) {
  const money = useMoney();
  const dialogRef = useRef<HTMLDivElement>(null);
  // Bumped on open and close: a late AI answer must not land in another opening.
  const openingRef = useRef(0);
  const [loading, setLoading] = useState(false);
  const [response, setResponse] = useState<SuggestionResponse | null>(null);
  const [acceptedIds, setAcceptedIds] = useState<Set<number>>(new Set());
  const [fetchError, setFetchError] = useState("");
  const [applyError, setApplyError] = useState("");
  const [applying, setApplying] = useState(false);
  const [createdIds, setCreatedIds] = useState<Set<number>>(new Set());
  const [instruction, setInstruction] = useState("");
  const [asking, setAsking] = useState(false);
  const [aiMessage, setAiMessage] = useState("");

  useFocusTrap({ active: open, containerRef: dialogRef });

  useEffect(() => {
    if (!open) return;
    const handleKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      if (!applying) onClose();
    };
    document.addEventListener("keydown", handleKey);
    return () => document.removeEventListener("keydown", handleKey);
  }, [open, applying, onClose]);

  useEffect(() => {
    if (!open) return;
    const opening = ++openingRef.current;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- reset the modal's state each time it opens, before fetching the calculated amounts
    setLoading(true);
    setResponse(null);
    setFetchError("");
    setApplyError("");
    setAcceptedIds(new Set());
    setCreatedIds(new Set());
    setInstruction("");
    setAsking(false);
    setAiMessage("");
    // Calculated amounts only: opening the window never calls the AI.
    apiFetch<SuggestionResponse>(`/api/v1/budgets/suggestion-base?period_start=${periodStart}`)
      .then((res) => {
        if (openingRef.current !== opening || !res) return;
        setResponse(res);
        // Every row starts ticked; the user unticks what they do not want.
        setAcceptedIds(new Set(res.suggestions.filter(canSave).map((s) => s.category_id)));
      })
      .catch((err) => {
        if (openingRef.current === opening) setFetchError(extractErrorMessage(err));
      })
      .finally(() => {
        if (openingRef.current === opening) setLoading(false);
      });
    return () => {
      openingRef.current += 1;
    };
  }, [open, periodStart]);

  const hasSuggestions = (response?.suggestions.length ?? 0) > 0;
  const acceptedCount = acceptedIds.size;

  async function handleAskAi() {
    if (!response || asking) return;
    const opening = openingRef.current;
    const known = new Set(response.suggestions.map((s) => s.category_id));
    setAsking(true);
    setAiMessage("");
    try {
      const res = await apiFetch<SuggestionResponse>("/api/v1/ai/budget/suggest", {
        method: "POST",
        body: JSON.stringify({ period_start: periodStart, instruction: instruction.trim() || null }),
      });
      if (openingRef.current !== opening || !res) return;
      setResponse(res);
      // Keep the user's unticked rows unticked.
      setAcceptedIds(
        (prev) =>
          new Set(res.suggestions.filter(canSave).map((s) => s.category_id).filter((id) => !known.has(id) || prev.has(id))),
      );
      setAiMessage(aiOutcomeMessage(res));
    } catch (err) {
      if (openingRef.current !== opening) return;
      setAiMessage(`AI suggestions failed: ${maskMoneyText(extractErrorMessage(err))} The amounts below did not change.`);
    } finally {
      if (openingRef.current === opening) setAsking(false);
    }
  }

  function toggleRow(categoryId: number) {
    setAcceptedIds((prev) => {
      const next = new Set(prev);
      if (next.has(categoryId)) next.delete(categoryId);
      else next.add(categoryId);
      return next;
    });
  }

  async function handleApply() {
    if (!response) return;
    setApplyError("");
    setApplying(true);
    const created = new Set<number>(createdIds);
    const pending = response.suggestions.filter(
      (s) => acceptedIds.has(s.category_id) && !created.has(s.category_id),
    );
    let firstError: unknown = null;
    for (const s of pending) {
      try {
        await apiFetch(`/api/v1/budgets?period_start=${periodStart}`, {
          method: "POST",
          body: JSON.stringify({
            category_id: s.category_id,
            amount: amountOf(s),
          }),
        });
        created.add(s.category_id);
      } catch (err) {
        if (firstError === null) firstError = err;
        // Stop on first failure so the user can see exactly what landed.
        break;
      }
    }
    setCreatedIds(created);
    // Uncheck rows that already landed so a retry only targets the rest.
    setAcceptedIds((prev) => {
      const next = new Set(prev);
      for (const id of created) next.delete(id);
      return next;
    });
    setApplying(false);
    const landedThisAttempt = created.size > createdIds.size;
    if (landedThisAttempt) onApplied();
    if (firstError !== null) {
      setApplyError(extractErrorMessage(firstError));
    } else if (pending.every((s) => created.has(s.category_id))) {
      onClose();
    }
  }

  const totalDraft = useMemo(
    () =>
      response
        ? response.suggestions
            .filter((s) => acceptedIds.has(s.category_id))
            .reduce((acc, s) => acc + amountOf(s), 0)
        : 0,
    [response, acceptedIds],
  );

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-modal-scrim p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="draft-title"
    >
      <div ref={dialogRef} className={`${card} relative w-full max-w-3xl max-h-[90vh] overflow-y-auto`}>
        <div className="flex items-start justify-between border-b border-border-subtle px-6 py-4">
          <div>
            <h2 id="draft-title" className="text-base font-semibold text-text-primary">
              Suggest budgets
            </h2>
            <p className="mt-1 text-xs text-text-muted">
              Calculated from your recent spending and what is already planned.
              Nothing is saved until you click Apply.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={applying}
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

          {!loading && fetchError && (
            <div className={`mb-4 ${errorCls}`} role="alert">
              {fetchError}
            </div>
          )}

          {!loading && response && !hasSuggestions && (
            <div className="py-10 text-center" data-testid="draft-empty-state">
              <p className="text-sm font-medium text-text-primary">
                Nothing to suggest
              </p>
              <p className="mt-2 text-xs text-text-muted">
                {response.existing.length > 0
                  ? "Every category with recent or planned spending already has a budget."
                  : "Not enough recent or planned spending to suggest a budget."}
              </p>
            </div>
          )}

          {!loading && response && hasSuggestions && (
            <>
              {aiAvailable && (
                <AiSuggestForm
                  instruction={instruction}
                  onInstruction={setInstruction}
                  onAsk={() => void handleAskAi()}
                  asking={asking}
                  disabled={applying}
                />
              )}
              <p role="status" className="mb-4 text-sm text-text-secondary empty:hidden">
                {aiMessage || (aiNotSetUp ? AI_NOT_SET_UP : "")}
              </p>
              <div className="overflow-x-auto">
                <table className="w-full text-sm" data-testid="draft-table">
                  <thead>
                    <tr className="border-b border-border-subtle text-left">
                      <th className="py-2 pr-3 text-xs font-medium text-text-muted">
                        Add
                      </th>
                      <th className="py-2 pr-3 text-xs font-medium text-text-muted">
                        Category
                      </th>
                      <th className="py-2 pr-3 text-right text-xs font-medium text-text-muted">
                        Suggested
                      </th>
                      <th className="py-2 pr-3 text-xs font-medium text-text-muted">
                        Basis
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {response.suggestions.map((s) => {
                      const accepted = acceptedIds.has(s.category_id);
                      const wasCreated = createdIds.has(s.category_id);
                      return (
                        <tr
                          key={s.category_id}
                          className="border-b border-border-subtle/60 align-top"
                          data-testid={`draft-row-${s.category_id}`}
                        >
                          <td className="py-2 pr-3">
                            {canSave(s) ? (
                              <input
                                type="checkbox"
                                aria-label={`Add budget for ${s.category_name}`}
                                checked={accepted}
                                onChange={() => toggleRow(s.category_id)}
                                disabled={wasCreated}
                                className="h-4 w-4 accent-accent"
                              />
                            ) : (
                              <span className="text-xs text-text-muted">Too large to save</span>
                            )}
                          </td>
                          <td className="py-2 pr-3 text-text-primary">
                            {s.category_name}
                            {wasCreated && (
                              <span className="ml-2 text-[10px] uppercase tracking-wide text-success">
                                added
                              </span>
                            )}
                          </td>
                          <td className="py-2 pr-3 text-right tabular-nums text-text-primary">
                            {money(amountOf(s))}
                            {s.source === "ai" && (
                              <span className="block text-xs text-text-muted">
                                Calculated: {money(Number(s.calculated_amount))}
                              </span>
                            )}
                          </td>
                          <td className="py-2 text-xs text-text-muted">
                            <span className="block font-medium text-text-secondary sm:mr-2 sm:inline">
                              {s.source === "ai" ? "AI" : "Calculated"}
                            </span>
                            {maskMoneyText(basisOf(s))}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              <p className="mt-3 text-xs text-text-muted">
                {acceptedCount} of {response.suggestions.length} selected. Total:{" "}
                {money(totalDraft)}.
              </p>
            </>
          )}

          {!loading && response && response.existing.length > 0 && (
            <div className="mt-5" data-testid="existing-budgets">
              <h3 className="text-xs font-medium text-text-muted">
                Already set for this period. These do not change.
              </h3>
              <ul className="mt-2 text-sm text-text-secondary">
                {response.existing.map((b) => (
                  <li key={b.budget_id} className="flex justify-between py-1">
                    <span>{b.category_name}</span>
                    <span className="tabular-nums">{money(Number(b.amount))}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {applyError && (
            <div className={`mt-4 ${errorCls}`} role="alert">
              {applyError}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-border-subtle bg-surface-raised/30 px-6 py-3">
          <button type="button" onClick={onClose} disabled={applying} className={btnSecondary}>
            Cancel
          </button>
          {hasSuggestions && (
            <button
              type="button"
              onClick={handleApply}
              disabled={applying || asking || acceptedCount === 0}
              className={btnPrimary}
            >
              {applying
                ? "Adding..."
                : `Apply ${acceptedCount} budget${acceptedCount === 1 ? "" : "s"}`}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
