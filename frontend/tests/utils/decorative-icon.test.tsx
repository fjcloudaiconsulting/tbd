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
 * case below is the wrong implementation the helper exists to forbid.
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

  it("fails when the icon is announced by role img + label", () => {
    const svg = renderIcon(<Check role="img" aria-label="Verdict" />);
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("fails when the icon is announced by children plus a label", () => {
    const svg = renderIcon(<Check aria-label="Verdict">check</Check>);
    expect(() => expectDecorativeIcon(svg)).toThrow();
  });

  it("fails when aria-hidden is explicitly false", () => {
    const svg = renderIcon(<Check aria-hidden="false" />);
    expect(() => expectDecorativeIcon(svg)).toThrow();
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
