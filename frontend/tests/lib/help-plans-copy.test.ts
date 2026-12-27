/**
 * Plans help copy regression test (TBD-878).
 *
 * Both maps once said Plans never touches real transactions or budgets. That
 * holds for previews and private simulations only: starting a shared plan
 * creates Budget rows and schedules the goals' funding series
 * (backend/app/services/plan_lifecycle_service.py start / _has_budget).
 *
 * Each assertion is a fence against a named wrong copy:
 *   - the old absolute claim ("Nothing here touches your real transactions",
 *     "Whatever you do here ... never modifies your real transactions or
 *     budgets") decides the real-data sentence without naming previews or
 *     private simulations;
 *   - a copy that only says "previews are safe" decides nothing about starting
 *     a shared plan;
 *   - dropping either "previews" or "private simulations" leaves one safe path
 *     unnamed;
 *   - "Starting a shared plan creates a budget" implies every plan does, when
 *     a plan without a cap and without spend goals creates none.
 */
import { describe, expect, it } from "vitest";

import { EXTENDED_TOUR_STEPS, STEP_COPY } from "@/lib/help/tour";
import { HELP_TOOLTIPS } from "@/lib/help/tooltips";

const COPIES: { key: string; text: string }[] = [
  {
    key: "STEP_COPY[plans.title]",
    text: `${STEP_COPY["plans.title"].title}. ${STEP_COPY["plans.title"].body}`,
  },
  {
    key: "HELP_TOOLTIPS[plans.sandbox]",
    text: HELP_TOOLTIPS["plans.sandbox"].content,
  },
];

function sentences(text: string): string[] {
  return text
    .split(/(?<=[.!?])\s+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

describe("Plans help copy distinguishes previews from starting a plan", () => {
  it("keeps the existing keys and tour anchor", () => {
    expect(STEP_COPY["plans.title"]).toBeTruthy();
    expect(STEP_COPY["plans.title"].title).toBeTruthy();
    expect(STEP_COPY["plans.title"].body).toBeTruthy();
    expect(HELP_TOOLTIPS["plans.sandbox"]).toBeTruthy();
    expect(HELP_TOOLTIPS["plans.sandbox"].content).toBeTruthy();
    expect(EXTENDED_TOUR_STEPS).toContain("plans.title");
  });

  for (const { key, text } of COPIES) {
    it(`${key}: names previews and private simulations and starting a shared plan`, () => {
      // Kills the pre-fix copy, which named neither, and a copy that drops
      // either of the two safe paths.
      expect(text, key).toMatch(/previews?/i);
      expect(text, key).toMatch(/private simulations?/i);
      expect(text, key).toMatch(/\bstart(?:ing)?\b/i);
      expect(text, key).toMatch(/\bshared plan\b/i);
    });

    it(`${key}: says starting can affect budgets and schedule transactions`, () => {
      // Kills a copy that only clears previews without saying what starting does.
      const startSentences = sentences(text).filter((s) => /\bstart(?:ing)?\b/i.test(s));
      expect(startSentences.length, key).toBeGreaterThan(0);
      const startText = startSentences.join(" ");
      expect(startText, key).toMatch(/\bbudgets?\b/i);
      expect(startText, key).toMatch(/\bschedul\w*\b|\brecurring\b/i);
      expect(startText, key).toMatch(/\btransactions?\b/i);
    });

    it(`${key}: hedges the budget effect, so it does not imply every plan creates a budget`, () => {
      // Kills "Starting a shared plan creates a budget": _has_budget needs a
      // cap or a spend goal (plan_lifecycle_service.py _has_budget).
      const startText = sentences(text)
        .filter((s) => /\bstart(?:ing)?\b/i.test(s))
        .join(" ");
      expect(startText, key).toMatch(/\b(can|may|might|could|sometimes)\b/i);
      expect(startText, key).not.toMatch(/\b(every|each|all|always)\b/i);
    });

    it(`${key}: scopes the no-real-effect claim to previews and private simulations`, () => {
      // Kills the old unscoped claim: any sentence denying a transaction or
      // budget effect must itself be about a preview and a private
      // simulation, whether or not it says "real". A preview that moves money
      // is the inverse defect.
      const negation = /\b(never|nothing|do not|does not|no)\b/i;
      const realEffect = sentences(text).filter(
        (s) => negation.test(s) && /\b(transactions?|budgets?)\b/i.test(s),
      );
      expect(realEffect.length, key).toBeGreaterThan(0);
      for (const s of realEffect) {
        expect(s, `${key}: "${s}" denies a real effect without naming previews`).toMatch(
          /previews?/i,
        );
        expect(s, `${key}: "${s}" denies a real effect without naming private simulations`).toMatch(
          /private simulations?/i,
        );
      }
    });

    it(`${key}: uses no em-dash or en-dash`, () => {
      expect(text, key).not.toMatch(/[—–]/);
    });
  }
});
