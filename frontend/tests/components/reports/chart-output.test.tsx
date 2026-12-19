/**
 * TBD-446: report chart surfaces, REAL recharts output.
 *
 * ## What was missing
 *
 * `area-widget-chart.test.tsx` replaces recharts wholesale (`<Area>` becomes a
 * `<g data-testid>`), and the widget tests (`area-widget.test.tsx`,
 * `sparkline-widget.test.tsx`, `line-widget.test.tsx`) render under jsdom's 0x0
 * `ResponsiveContainer`, so they assert only on the title, the headline value
 * and the DOM legend outside the container. All of them stay green if the
 * chart renders nothing at all.
 *
 * Here only `ResponsiveContainer` is replaced (fixed size, via the shared
 * `rechartsWithFixedSize`), reduced motion makes recharts commit geometry on
 * first paint, and the assertions read the emitted SVG: the series curves, the
 * area fills, the sparkline curve, and path data derived from the rows.
 *
 * `report-legends-chart.test.tsx` already reads line strokes, area strokes and
 * pie fills for the legend ticket; this file does not repeat them. It pins the
 * output itself: that the series exist, are drawn from the data, and survive
 * the real widgets and their `next/dynamic` chart imports.
 *
 * Pie lives in `pie-widget-chart.test.tsx`.
 */
import { render, waitFor } from "@testing-library/react";

import { renderChartsWithReducedMotion } from "@/tests/utils/recharts";

import { renderWithSWR, screen } from "../../utils/render-with-swr";
import { mockReportSources } from "../../utils/mock-report-sources";
import LineWidgetChart from "@/components/reports/widgets/LineWidgetChart";
import AreaWidgetChart from "@/components/reports/widgets/AreaWidgetChart";
import SparklineWidgetChart from "@/components/reports/widgets/SparklineWidgetChart";
import AreaWidget from "@/components/reports/widgets/AreaWidget";
import SparklineWidget from "@/components/reports/widgets/SparklineWidget";
import { runQuery } from "@/lib/reports/api";
import type {
  AreaWidget as AreaWidgetType,
  SparklineWidget as SparklineWidgetType,
} from "@/lib/reports/types";

vi.mock("recharts", async () => {
  const { rechartsWithFixedSize } = await import("@/tests/utils/recharts");
  return rechartsWithFixedSize();
});

vi.mock("@/lib/api", () => ({
  apiFetch: (path: string) => mockReportSources()(path),
}));

vi.mock("@/lib/reports/api", () => ({ runQuery: vi.fn() }));

renderChartsWithReducedMotion();

const chart = (n: number) => `var(--color-chart-${n})`;

const ROWS = [
  { label: "Jan", s0: 100, s1: 200 },
  { label: "Feb", s0: 150, s1: 250 },
  { label: "Mar", s0: 90, s1: 300 },
];

/** Number of points in a recharts curve path (`M` plus one `L`/`C` per step). */
const segments = (d: string | null) => (d ?? "").match(/[LC]/g)?.length ?? 0;

async function mounted(container: HTMLElement, selector: string) {
  await waitFor(() => expect(container.querySelector(selector)).not.toBeNull());
}

describe("LineWidgetChart draws its series", () => {
  it("one curve per series, each a real path through every row", async () => {
    const { container } = render(
      <LineWidgetChart
        rows={ROWS}
        seriesKeys={["s0", "s1"]}
        labels={["A", "B"]}
        seriesColors={[chart(1), chart(2)]}
        format="number"
        smooth={false}
      />,
    );
    await mounted(container, ".recharts-line-curve");

    const curves = [...container.querySelectorAll(".recharts-line-curve")];
    expect(curves).toHaveLength(2);
    for (const c of curves) {
      const d = c.getAttribute("d")!;
      expect(d).toMatch(/^M/);
      // `smooth={false}` is type="linear": a straight L per step, so three rows
      // are exactly two segments. Fails if the data is not what is drawn.
      expect(segments(d)).toBe(ROWS.length - 1);
    }
  });

  it("a series with different values draws a different curve", async () => {
    const { container } = render(
      <LineWidgetChart
        rows={ROWS}
        seriesKeys={["s0", "s1"]}
        labels={["A", "B"]}
        seriesColors={[chart(1), chart(2)]}
        format="number"
      />,
    );
    await mounted(container, ".recharts-line-curve");
    const [d0, d1] = [...container.querySelectorAll(".recharts-line-curve")].map((c) =>
      c.getAttribute("d"),
    );
    expect(d0).not.toBe(d1);
  });

  it("monotone by default, linear when smooth is false", async () => {
    const smooth = render(
      <LineWidgetChart
        rows={ROWS}
        seriesKeys={["s0"]}
        labels={["A"]}
        seriesColors={[chart(1)]}
        format="number"
      />,
    );
    await mounted(smooth.container, ".recharts-line-curve");
    expect(smooth.container.querySelector(".recharts-line-curve")!.getAttribute("d")).toMatch(/C/);
    smooth.unmount();

    const straight = render(
      <LineWidgetChart
        rows={ROWS}
        seriesKeys={["s0"]}
        labels={["A"]}
        seriesColors={[chart(1)]}
        format="number"
        smooth={false}
      />,
    );
    await mounted(straight.container, ".recharts-line-curve");
    const d = straight.container.querySelector(".recharts-line-curve")!.getAttribute("d")!;
    expect(d).toMatch(/L/);
    expect(d).not.toMatch(/C/);
  });
});

describe("AreaWidgetChart draws its areas", () => {
  it("one filled area and one stroke curve per series, filled by its gradient", async () => {
    const { container } = render(
      <AreaWidgetChart
        rows={ROWS}
        seriesKeys={["s0", "s1"]}
        labels={["A", "B"]}
        seriesColors={[chart(1), chart(2)]}
        format="number"
        widgetId="w"
      />,
    );
    await mounted(container, ".recharts-area-area");

    const areas = [...container.querySelectorAll(".recharts-area-area")];
    expect(areas).toHaveLength(2);
    expect(areas.map((a) => a.getAttribute("fill"))).toEqual(["url(#grad-w-0)", "url(#grad-w-1)"]);
    // The fill is a closed shape under the curve, not an empty path.
    for (const a of areas) expect(a.getAttribute("d")).toMatch(/^M[\s\S]*Z$/);
    expect(container.querySelectorAll(".recharts-area-curve")).toHaveLength(2);
  });

  it("stacking moves the second series' shape: it rides on the first instead of the axis", async () => {
    const overlaid = render(
      <AreaWidgetChart
        rows={ROWS}
        seriesKeys={["s0", "s1"]}
        labels={["A", "B"]}
        seriesColors={[chart(1), chart(2)]}
        format="number"
        widgetId="o"
      />,
    );
    await mounted(overlaid.container, ".recharts-area-area");
    const flat = [...overlaid.container.querySelectorAll(".recharts-area-area")].map((a) =>
      a.getAttribute("d"),
    );
    overlaid.unmount();

    const stacked = render(
      <AreaWidgetChart
        rows={ROWS}
        seriesKeys={["s0", "s1"]}
        labels={["A", "B"]}
        seriesColors={[chart(1), chart(2)]}
        stackId="s"
        format="number"
        widgetId="o"
      />,
    );
    await mounted(stacked.container, ".recharts-area-area");
    const piled = [...stacked.container.querySelectorAll(".recharts-area-area")].map((a) =>
      a.getAttribute("d"),
    );
    // Stacking moves the second series' baseline onto the first, so its drawn
    // shape changes (the shared y scale also grows, so both series differ).
    expect(piled[1]).not.toBe(flat[1]);
    expect(piled[0]).not.toBe(piled[1]);
  });
});

describe("SparklineWidgetChart draws its trend line", () => {
  const SPARK = [
    { label: "Jan", value: 100 },
    { label: "Feb", value: 220 },
    { label: "Mar", value: 160 },
    { label: "Apr", value: 300 },
  ];

  it("one curve, in the accent colour, through every row", async () => {
    const { container } = render(
      <SparklineWidgetChart rows={SPARK} format="number" />,
    );
    await mounted(container, ".recharts-line-curve");

    const curves = container.querySelectorAll(".recharts-line-curve");
    expect(curves).toHaveLength(1);
    expect(curves[0].getAttribute("stroke")).toBe("var(--color-accent)");
    expect(curves[0].getAttribute("d")).toMatch(/^M/);
    // monotone: one cubic per step between the four rows.
    expect(segments(curves[0].getAttribute("d"))).toBe(SPARK.length - 1);
  });

  it("draws a different line for different data", async () => {
    const a = render(<SparklineWidgetChart rows={SPARK} format="number" />);
    await mounted(a.container, ".recharts-line-curve");
    const before = a.container.querySelector(".recharts-line-curve")!.getAttribute("d");
    a.unmount();

    const b = render(
      <SparklineWidgetChart rows={[...SPARK].reverse()} format="number" />,
    );
    await mounted(b.container, ".recharts-line-curve");
    expect(b.container.querySelector(".recharts-line-curve")!.getAttribute("d")).not.toBe(before);
  });

  it("mounts a Tooltip", async () => {
    const { container } = render(<SparklineWidgetChart rows={SPARK} format="number" />);
    await mounted(container, ".recharts-line-curve");
    expect(container.querySelector(".recharts-tooltip-wrapper")).not.toBeNull();
  });
});

describe("the real widgets reach the chart through next/dynamic", () => {
  const runQueryMock = vi.mocked(runQuery);

  beforeEach(() => {
    runQueryMock.mockReset();
  });

  it("AreaWidget draws an area from the query rows", async () => {
    runQueryMock.mockResolvedValue({
      rows: [
        { month: "2026-01", value: 100 },
        { month: "2026-02", value: 180 },
        { month: "2026-03", value: 120 },
      ],
      meta: { row_count: 3, truncated: false, query_ms: 1 },
    });
    const widget: AreaWidgetType = {
      id: "w_area_out",
      type: "area",
      title: "Spend trend",
      grid: { x: 0, y: 0, w: 6, h: 4 },
      config: {
        dataset: "transactions",
        measures: [{ measure: { agg: "sum", field: "amount" } }],
        dimensions: ["month"],
        sort: { by: "dimension", dir: "asc" },
        limit: 12,
        stacked: false,
      },
    };
    const { container } = renderWithSWR(<AreaWidget widget={widget} />);
    await mounted(container, ".recharts-area-area");

    expect(container.querySelectorAll(".recharts-area-area")).toHaveLength(1);
    expect(container.querySelector(".recharts-area-area")!.getAttribute("fill")).toBe(
      "url(#grad-w_area_out-0)",
    );
    expect(screen.getByText("Spend trend")).toBeInTheDocument();
  });

  it("SparklineWidget draws its trend line beside the headline value", async () => {
    runQueryMock.mockResolvedValue({
      rows: [
        { month: "2026-01", value: 100 },
        { month: "2026-02", value: 220 },
      ],
      meta: { row_count: 2, truncated: false, query_ms: 1 },
    });
    const widget: SparklineWidgetType = {
      id: "w_spark_out",
      type: "sparkline",
      title: "Cash flow",
      grid: { x: 0, y: 0, w: 3, h: 2 },
      config: {
        dataset: "transactions",
        measure: { agg: "sum", field: "amount" },
        dimensions: ["month"],
        sort: { by: "dimension", dir: "asc" },
        limit: 12,
      },
    };
    const { container } = renderWithSWR(<SparklineWidget widget={widget} />);
    await mounted(container, ".recharts-line-curve");

    expect(container.querySelectorAll(".recharts-line-curve")).toHaveLength(1);
    expect(screen.getByTestId("sparkline-widget-value").textContent).toContain("220");
  });
});
