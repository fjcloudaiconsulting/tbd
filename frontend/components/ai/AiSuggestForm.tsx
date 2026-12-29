"use client";

import { btnSecondary, input as inputCls, label as labelCls } from "@/lib/styles";

/** The most a budget or plan item can hold (`Money` in the API). */
export const MAX_AMOUNT = 9999999999.99;

/** The part of an AI suggestion response both suggestion windows read. */
export interface AiOutcome {
  source?: "ai" | "calculated";
  fallback_reason?: string | null;
}

export function aiOutcomeMessage(res: AiOutcome): string {
  if (res.source === "ai") return "AI adjusted the rows marked AI. The other amounts are calculated.";
  if (res.fallback_reason === "ai_no_usable_suggestion") {
    return "The AI had no changes to suggest. These are the calculated amounts.";
  }
  return "AI is not available right now. These are the calculated amounts.";
}

/** AI is included but no provider is connected, so the form is not shown. */
export const AI_NOT_SET_UP = "AI is not set up for your organization. These are the calculated amounts.";

interface Props {
  instruction: string;
  onInstruction: (value: string) => void;
  onAsk: () => void;
  asking: boolean;
  disabled: boolean;
}

/** The optional instruction and the button that asks the AI. Nothing else calls it. */
export default function AiSuggestForm({ instruction, onInstruction, onAsk, asking, disabled }: Props) {
  return (
    <form
      className="mb-4"
      onSubmit={(e) => {
        e.preventDefault();
        onAsk();
      }}
    >
      <label htmlFor="suggest-instruction" className={labelCls}>
        What should the AI keep in mind? (optional)
      </label>
      <div className="flex flex-col gap-2 sm:flex-row">
        <input
          id="suggest-instruction"
          type="text"
          maxLength={300}
          value={instruction}
          onChange={(e) => onInstruction(e.target.value)}
          placeholder="For example: spend less on dining out"
          aria-describedby="suggest-hint"
          className={inputCls}
        />
        <button type="submit" disabled={asking || disabled} className={`${btnSecondary} shrink-0`}>
          {asking ? "Asking AI..." : "Suggest with AI"}
        </button>
      </div>
      <p id="suggest-hint" className="mt-1 text-xs text-text-muted">
        Sends category names, amounts and your text to your AI provider.
      </p>
    </form>
  );
}
