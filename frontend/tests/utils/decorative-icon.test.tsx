import React from "react";
import { render } from "@testing-library/react";
import { Check } from "lucide-react";

import { expectDecorativeIcon } from "@/tests/utils/decorative-icon";

function renderIcon(el: React.ReactElement): Element {
  const { container } = render(el);
  return container.querySelector("svg")!;
}

/**
 * Fence on the fence: the sweep in the lucide tests is only worth anything if
 * `expectDecorativeIcon` actually goes RED when the icon is announced. Each
 * case below is one row of the measured table in the helper's docstring.
 */
describe("expectDecorativeIcon (the decorative-icon rule)", () => {
  it("passes for a lucide icon hidden from assistive tech", () => {
    const svg = renderIcon(<Check className="h-4 w-4" aria-hidden="true" />);
    expect(() => expectDecorativeIcon(svg)).not.toThrow();
  });

  it("fails when the icon is announced by aria-label (injection stopped, no aria-hidden)", () => {
    const svg = renderIcon(<Check aria-label="Verdict" />);
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("fails when the icon is announced by aria-labelledby", () => {
    const svg = renderIcon(<Check aria-labelledby="verdict-label" />);
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("fails for role img with no label (only the attribute check catches it)", () => {
    const svg = renderIcon(<Check role="img" />);
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("fails when aria-hidden is explicitly false", () => {
    const svg = renderIcon(<Check aria-hidden="false" />);
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("stays green when aria-hidden is true alongside a label (still hidden)", () => {
    const svg = renderIcon(<Check aria-hidden="true" aria-label="Verdict" />);
    expect(() => expectDecorativeIcon(svg)).not.toThrow();
  });

  it("stays green for children alone (measured limit: children do not stop the injection)", () => {
    const svg = renderIcon(<Check>check</Check>);
    expect(() => expectDecorativeIcon(svg)).not.toThrow();
  });

  it("fails for a hand-written svg (not a lucide icon)", () => {
    const svg = renderIcon(
      <svg viewBox="0 0 8 8" aria-hidden="true">
        <path d="M0 0h8v8H0z" />
      </svg>,
    );
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("fails when no element was found", () => {
    expect(() => expectDecorativeIcon(null)).toThrow();
  });
});
