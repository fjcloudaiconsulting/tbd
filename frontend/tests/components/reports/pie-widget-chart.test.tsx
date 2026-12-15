import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

import { renderChartsWithReducedMotion } from "@/tests/utils/recharts";

// TBD-446: this file rendered the chart under jsdom's 0x0 container (the old
// `global.ResizeObserver` stub here duplicated vitest.setup.ts and never gave
// the container a size), so every assertion read the DOM overlay ABOVE the
// container and the pie itself was never drawn. Only `ResponsiveContainer` is
// replaced, with a fixed size, so the real pie renders.
vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});

// recharts 3 draws no sector path while animating.
renderChartsWithReducedMotion();

import PieWidgetChart from "@/components/reports/widgets/PieWidgetChart";

const COLORS = ["var(--color-chart-1)", "var(--color-chart-2)"];

describe("PieWidgetChart", () => {
  it("renders a center total label summing all slice values (currency format)", () => {
    const rows = [
      { label: "Food", value: 300 },
      { label: "Transport", value: 200 },
    ];
    render(
      <PieWidgetChart rows={rows} sliceColors={COLORS} format="currency" currency="EUR" />,
    );
    // Total = 500, formatted as currency EUR → "€500.00"
    expect(screen.getByTestId("pie-center-total")).toBeInTheDocument();
    expect(screen.getByTestId("pie-center-total").textContent).toMatch(/500/);
  });

  it("renders a center total label with number format (no currency symbol)", () => {
    const rows = [
      { label: "A", value: 1000 },
      { label: "B", value: 2000 },
    ];
    render(<PieWidgetChart rows={rows} sliceColors={COLORS} format="number" />);
    // Total = 3000
    expect(screen.getByTestId("pie-center-total").textContent).toMatch(/3,000|3000/);
  });

  // TBD-430. KILLS: annotating a wrong number instead of withholding it,
  // and KILLS hiding only the VISIBLE half — `rows.reduce(...)` is painted
  // in the donut hole AND exposed as an `sr-only` "Total: …", so under
  // truncation the wrong figure is what assistive tech announces. Both go
  // together or the fix is cosmetic.
  it("withholds the donut total AND its sr-only twin under suppressTotal", () => {
    const rows = [
      { label: "A", value: 1000 },
      { label: "B", value: 2000 },
    ];
    const shown = render(<PieWidgetChart rows={rows} sliceColors={COLORS} format="number" />);
    expect(screen.getByTestId("pie-center-total")).toBeInTheDocument();
    expect(shown.container.textContent).toContain("Total:");
    shown.unmount();

    const hidden = render(
      <PieWidgetChart rows={rows} sliceColors={COLORS} format="number" suppressTotal />,
    );
    expect(screen.queryByTestId("pie-center-total")).toBeNull();
    expect(hidden.container.textContent).not.toContain("Total:");
  });

  describe("the rendered pie (TBD-446)", () => {
    const ROWS = [
      { label: "Food", value: 300 },
      { label: "Transport", value: 200 },
      { label: "Fun", value: 100 },
    ];
    const FILLS = ["var(--color-chart-1)", "var(--color-chart-2)", "var(--color-border-strong)"];

    const sectors = (c: HTMLElement) => [...c.querySelectorAll(".recharts-pie-sector")];

    // KILLS: the chart rendering nothing. The tests above read a sibling `div`
    // above the container and stay green with the whole <Pie> deleted.
    it("draws one sector per row, each a real arc", () => {
      const { container } = render(
        <PieWidgetChart rows={ROWS} sliceColors={FILLS} format="number" />,
      );
      expect(sectors(container)).toHaveLength(3);
      for (const s of sectors(container)) {
        expect(s.querySelector("path")?.getAttribute("d")).toMatch(/^M[\s\S]*A[\s\S]*Z$/);
      }
    });

    it("paints each sector with the colour it was handed, by index (Cell)", () => {
      const { container } = render(
        <PieWidgetChart rows={ROWS} sliceColors={FILLS} format="number" />,
      );
      const fills = sectors(container).map((s) => s.querySelector("path")!.getAttribute("fill"));
      expect(fills).toEqual(FILLS);
    });

    it("sizes sectors by value: a different split draws different geometry", () => {
      const a = render(<PieWidgetChart rows={ROWS} sliceColors={FILLS} format="number" />);
      const before = sectors(a.container).map((s) => s.querySelector("path")!.getAttribute("d"));
      a.unmount();
      const b = render(
        <PieWidgetChart
          rows={[
            { label: "Food", value: 100 },
            { label: "Transport", value: 200 },
            { label: "Fun", value: 300 },
          ]}
          sliceColors={FILLS}
          format="number"
        />,
      );
      const after = sectors(b.container).map((s) => s.querySelector("path")!.getAttribute("d"));
      expect(new Set(before).size).toBe(3);
      expect(after[0]).not.toBe(before[0]);
      expect(after[2]).not.toBe(before[2]);
    });

    it("mounts a Tooltip that formats the hovered slice's value and names it", async () => {
      const { container } = render(
        <PieWidgetChart rows={ROWS} sliceColors={FILLS} format="currency" currency="EUR" />,
      );
      expect(container.querySelector(".recharts-tooltip-wrapper")).not.toBeNull();

      fireEvent.mouseEnter(sectors(container)[0]);
      fireEvent.mouseOver(sectors(container)[0]);
      await waitFor(() => {
        const tip = container.querySelector(".recharts-tooltip-wrapper");
        expect(tip?.textContent).toContain("Food");
        expect(tip?.textContent).toMatch(/300/);
      });
    });

    // The pie's legend is a DOM legend owned by PieWidget (TBD-427), and its
    // colours are fenced in report-legends-chart.test.tsx (L5). PieWidgetChart
    // itself must not add a second, recharts legend beside it.
    it("renders no recharts legend of its own", () => {
      const { container } = render(
        <PieWidgetChart rows={ROWS} sliceColors={FILLS} format="number" />,
      );
      expect(sectors(container)).toHaveLength(3);
      expect(container.querySelector(".recharts-legend-wrapper")).toBeNull();
    });

    it("withholding the total leaves the pie drawn", () => {
      const { container } = render(
        <PieWidgetChart rows={ROWS} sliceColors={FILLS} format="number" suppressTotal />,
      );
      expect(sectors(container)).toHaveLength(3);
      expect(screen.queryByTestId("pie-center-total")).toBeNull();
    });
  });
});
