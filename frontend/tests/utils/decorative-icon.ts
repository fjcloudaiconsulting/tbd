import { expect } from "vitest";

/**
 * Rule: fencing a decorative lucide-react icon.
 *
 * A decorative icon carries no meaning, so it must stay hidden from assistive
 * tech. Fence it with `expectDecorativeIcon(icon)` and never with a bare
 * `expect(icon).toHaveAttribute("aria-hidden", "true")`:
 *
 *     const svg = container.querySelector("h2 svg");
 *     expectDecorativeIcon(svg);
 *
 * Why the bare assertion is not the fence it looks like: `lucide-react` 1.88.0
 * (`createLucideIcon` -> `hasA11yProp(rest)`) injects `aria-hidden="true"`
 * itself on an icon with no a11y prop, so `<Icon />` and
 * `<Icon aria-hidden="true" />` render identical DOM. Deleting the explicit
 * prop from the JSX leaves the bare assertion green (measured on `HelpAnchor`:
 * 8 passed); no rendered-DOM test can tell which side set the attribute.
 * Keeping `aria-hidden="true"` in the JSX is still the convention, so hiding
 * an icon never rides on a library default that disappears the moment an a11y
 * prop is added.
 *
 * What the helper adds over the bare assertion: one shared home for the rule,
 * the null and `.lucide` guards (a hand-written svg, for example
 * `components/brand/Logo.tsx` whose `aria-hidden` is conditional and fenced by
 * its own test, fails here), and a clearer failure message.
 *
 * What it detects is the same set as the attribute assertion alone (measured
 * against lucide-react 1.88.0; see `decorative-icon.test.tsx`). An announced
 * icon goes red because `hasA11yProp` stops the injection, so `aria-hidden`
 * disappears:
 *   - `<Icon aria-label="..." />`, `aria-labelledby` or `role="img"`: red.
 *   - `aria-hidden="false"`: red.
 *   - `aria-hidden="true"` together with a label or `role="img"`: green, and
 *     correctly so, the icon is still hidden from assistive tech.
 * There is no separate accessible-name assertion because it would add no
 * detection: whenever `aria-hidden="true"` is missing the attribute assertion
 * has already failed.
 *
 * Measured limits, so nobody misreads the fence:
 *   - Deleting the explicit `aria-hidden="true"` from the JSX while leaving
 *     the icon otherwise untouched still passes, because the rendered DOM is
 *     identical: the library injects the attribute.
 *   - `children` is destructured out of `rest` before `hasA11yProp`, so
 *     children alone do not stop the injection in this version and
 *     `<Icon>text</Icon>` stays hidden (green). Children next to an a11y prop
 *     are caught by the attribute assertion, as above.
 */
export function expectDecorativeIcon(icon: Element | null | undefined): void {
  expect(icon ?? null, "no icon element found to fence as decorative").not.toBeNull();
  const el = icon as Element;
  expect(
    el.tagName.toLowerCase(),
    "expectDecorativeIcon expects an <svg> element",
  ).toBe("svg");
  expect(
    el.classList.contains("lucide"),
    "expectDecorativeIcon expects a lucide-react icon (svg.lucide)",
  ).toBe(true);
  // An announced icon stops the hasA11yProp injection, so aria-hidden is
  // absent and this fails. A deleted source prop still passes here: lucide
  // injects the attribute, and the rendered DOM is identical (measured limit).
  expect(el).toHaveAttribute("aria-hidden", "true");
}
