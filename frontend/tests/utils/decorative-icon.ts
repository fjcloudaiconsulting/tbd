import { expect } from "vitest";

/**
 * Rule: fencing a decorative lucide-react icon.
 *
 * A decorative icon carries no meaning, so it must be HIDDEN from assistive
 * tech and expose NO accessible name. Fence it with
 * `expectDecorativeIcon(icon)` and never with a bare
 * `expect(icon).toHaveAttribute("aria-hidden", "true")`:
 *
 *     const svg = container.querySelector("h2 svg");
 *     expectDecorativeIcon(svg);
 *
 * Why the bare attribute assertion is vacuous: `lucide-react`
 * (`createLucideIcon` -> `hasA11yProp(rest)`) injects `aria-hidden="true"`
 * itself on an icon with no a11y prop, so `<Icon />` and
 * `<Icon aria-hidden="true" />` render identically and the attribute
 * assertion stays green when the source prop is deleted. The rendered
 * attribute still pins the OUTPUT (which is the WCAG 2.2 AA property), and
 * this helper keeps it; what it adds is the property the bare assertion
 * lacked: the icon must not be announced, i.e. it must have no accessible
 * name. Keeping `aria-hidden="true"` in the JSX is still required by
 * convention (a11y must not ride on a library default that disappears the
 * moment an a11y prop is added).
 *
 * What this fence kills (measured against lucide-react 1.88.0):
 *   - `<Icon aria-label="..." />`, `aria-labelledby` or `role="img"`: an
 *     a11y prop makes `hasA11yProp` true so the injection stops. If the
 *     source also stopped setting `aria-hidden`, the icon is announced and
 *     BOTH assertions fail (accessible name present, attribute missing).
 *   - `aria-hidden="false"`: fails the attribute assertion.
 *   - a hand-rolled `<svg>` or any non-lucide glyph: fails the `.lucide`
 *     check. Hand-written SVGs with their own conditional aria-hidden (for
 *     example `components/brand/Logo.tsx`) are fenced by their own tests.
 *
 * Measured limits, so nobody misreads the fence:
 *   - Deleting the explicit `aria-hidden="true"` from JSX while leaving the
 *     icon otherwise untouched still passes, because the rendered DOM is
 *     identical: the library injects the attribute. A jsdom test on rendered
 *     output cannot see that difference.
 *   - `children` is destructured out of `rest` before `hasA11yProp`, so
 *     children alone do not stop the injection in this version and
 *     `<Icon>text</Icon>` stays hidden. Children alongside an a11y prop are
 *     caught by the accessible-name assertion.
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
  // Property first: an announced icon fails here. With no a11y prop, lucide
  // injects aria-hidden="true" and this is empty; with one, it is not.
  expect(el).not.toHaveAccessibleName();
  expect(el).toHaveAttribute("aria-hidden", "true");
}
