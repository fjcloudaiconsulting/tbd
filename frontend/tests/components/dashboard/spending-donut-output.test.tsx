/**
 * TBD-446: SpendingDonutWidget, REAL recharts output.
 *
 * `chart-widgets.test.tsx` renders this widget under a `ResponsiveContainer`
 * stub that gives the chart no size, so the `<Pie>` renders nothing and every
 * assertion there lands on the DOM legend beside it. It stays green with the
 * pie deleted, and the slice `onClick` (`SpendingDonutWidget.tsx`) was
 * unreachable from a test.
 *
 * Here only `ResponsiveContainer` is replaced (`rechartsWithFixedSize`), so the
 * real `Pie` draws `.recharts-pie-sector` paths that can be read and clicked.
 * Reduced motion makes recharts commit final geometry on first paint (a Pie
 * draws no path while animating).
 *
 * KILLS: deleting the `<Pie>`, deleting its `onClick`, keying the click by
 * array position into the wrong row, dropping `"subtree"`, losing the
 * select-again-to-clear toggle, and dropping the dim `opacity` on unselected
 * slices.
 */
import { fireEvent, render } from "@testing-library/react";

import SpendingDonutWidget from "@/components/dashboard/widgets/SpendingDonutWidget";
import { useDashboard } from "@/components/dashboard/DashboardDataProvider";
import { CHART_SERIES } from "@/lib/chart-colors";
import { renderChartsWithReducedMotion } from "@/tests/utils/recharts";

vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});

vi.mock("@/components/dashboard/DashboardDataProvider", () => ({
  useDashboard: vi.fn(),
}));

renderChartsWithReducedMotion();

// Ids deliberately not 0..n and not in index order, so a click mapped through
// the slice index instead of `donutData[idx].categoryId` cannot pass.
const DONUT = [
  { categoryId: 31, name: "Rent", value: 500 },
  { categoryId: 12, name: "Food", value: 300 },
  { categoryId: 77, name: "Fun", value: 200 },
];

function dash(over: Record<string, unknown> = {}) {
  return {
    donutData: DONUT,
    sortedSpending: DONUT.map((d, i) => ({ ...d, pct: d.value / 10, origIdx: i })),
    chartFilter: null,
    chartFilterName: null,
    chartFilterMatch: "subtree",
    setChartFilter: vi.fn(),
    spendingSort: { field: "amount", dir: "desc" },
    toggleSpendingSort: vi.fn(),
    rollupFailed: false,
    rollupLoading: false,
    onRetryRollup: vi.fn(),
    ...over,
  } as never;
}

const sectors = (c: HTMLElement) => [...c.querySelectorAll(".recharts-pie-sector")];
const sectorPath = (el: Element) => el.querySelector("path")!;

describe("SpendingDonutWidget: the Pie really renders", () => {
  it("draws one sector per slice, painted CHART_SERIES in order", () => {
    vi.mocked(useDashboard).mockReturnValue(dash());
    const { container } = render(<SpendingDonutWidget />);

    expect(sectors(container)).toHaveLength(3);
    const fills = sectors(container).map((s) => sectorPath(s).getAttribute("fill"));
    expect(fills).toEqual([CHART_SERIES[0], CHART_SERIES[1], CHART_SERIES[2]]);
    // A drawn arc, not an empty path: the donut ring has an inner and outer arc.
    for (const s of sectors(container)) {
      expect(sectorPath(s).getAttribute("d")).toMatch(/A/);
    }
  });

  it("sizes the slices by value: the same slice sweeps a different arc when its value changes", () => {
    vi.mocked(useDashboard).mockReturnValue(dash());
    const first = render(<SpendingDonutWidget />);
    const before = sectors(first.container).map((s) => sectorPath(s).getAttribute("d"));
    expect(new Set(before).size).toBe(3);
    first.unmount();

    const reshaped = [
      { categoryId: 31, name: "Rent", value: 100 },
      { categoryId: 12, name: "Food", value: 300 },
      { categoryId: 77, name: "Fun", value: 600 },
    ];
    vi.mocked(useDashboard).mockReturnValue(dash({ donutData: reshaped }));
    const second = render(<SpendingDonutWidget />);
    const after = sectors(second.container).map((s) => sectorPath(s).getAttribute("d"));
    expect(after[0]).not.toBe(before[0]);
    expect(after[2]).not.toBe(before[2]);
  });

  it("dims every slice except the selected subtree one", () => {
    vi.mocked(useDashboard).mockReturnValue(
      dash({ chartFilter: 12, chartFilterMatch: "subtree", chartFilterName: "Food" }),
    );
    const { container } = render(<SpendingDonutWidget />);
    const opacity = sectors(container).map((s) => sectorPath(s).getAttribute("opacity"));
    expect(opacity).toEqual(["0.3", "1", "0.3"]);
  });
});

describe("SpendingDonutWidget: a real click on a slice", () => {
  it("filters by the clicked slice's category id, as a subtree", () => {
    const setChartFilter = vi.fn();
    vi.mocked(useDashboard).mockReturnValue(dash({ setChartFilter }));
    const { container } = render(<SpendingDonutWidget />);

    fireEvent.click(sectors(container)[1]);

    // Food is index 1 and id 12: neither the index nor the first row's id.
    expect(setChartFilter).toHaveBeenCalledTimes(1);
    expect(setChartFilter).toHaveBeenCalledWith(12, "subtree");
  });

  it("clicking the already-selected slice clears the filter", () => {
    const setChartFilter = vi.fn();
    vi.mocked(useDashboard).mockReturnValue(
      dash({ setChartFilter, chartFilter: 77, chartFilterMatch: "subtree" }),
    );
    const { container } = render(<SpendingDonutWidget />);

    fireEvent.click(sectors(container)[2]);

    expect(setChartFilter).toHaveBeenCalledWith(null, "subtree");
  });

  it("an EXACT filter on the same id is not this slice's selection: a click switches to subtree", () => {
    const setChartFilter = vi.fn();
    vi.mocked(useDashboard).mockReturnValue(
      dash({ setChartFilter, chartFilter: 77, chartFilterMatch: "exact" }),
    );
    const { container } = render(<SpendingDonutWidget />);

    fireEvent.click(sectors(container)[2]);

    expect(setChartFilter).toHaveBeenCalledWith(77, "subtree");
  });
});
