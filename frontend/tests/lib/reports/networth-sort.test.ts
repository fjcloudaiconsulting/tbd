/**
 * TBD-485. The `networth` source honours `sort`, and the widget factory seeds
 * one for spending charts. Switching a widget to Net worth keeps that seed and
 * lands on `month`, so sending it would redraw every such chart, saved ones
 * included: bars in value order, lines cut to their oldest periods.
 */
import { emptyWidget } from "@/components/reports/widgetKit";
import { buildQueryAst, buildSeriesQueryAst } from "@/lib/reports/useReportQuery";
import type {
  Dataset,
  Dimension,
  Measure,
  SortSpec,
  Widget,
  WidgetType,
} from "@/lib/reports/types";

const NET_WORTH: Measure = { agg: "sum", field: "net_worth" };

const SORTED_TYPES: WidgetType[] = [
  "bar",
  "stacked_bar",
  "line",
  "area",
  "table",
  "pie",
  "sparkline",
];

/** A factory widget moved to another source, keeping its seeded sort. */
function moved(type: WidgetType, dataset: Dataset, dimensions: Dimension[]) {
  const seeded = emptyWidget(type, "w_1");
  const widget = {
    ...seeded,
    config: { ...seeded.config, dataset, dimensions },
  } as Widget;
  const { sort } = seeded.config as { sort?: SortSpec };
  // Without a seed these cases would pass for the wrong reason.
  expect(sort).toBeDefined();
  return { widget, sort };
}

function sentSorts(widget: Widget) {
  return [
    buildQueryAst(widget, undefined).sort,
    buildSeriesQueryAst(widget, NET_WORTH, undefined).sort,
  ];
}

describe("the sort sent for net worth (TBD-485)", () => {
  describe.each(SORTED_TYPES)("%s", (type) => {
    it.each<Dimension[][]>([
      [["month"]],
      [["week"]],
      [["day"]],
      [["month", "currency"]],
      [["currency", "month"]],
    ])("omits the seeded sort over %j", (dimensions) => {
      const { widget } = moved(type, "networth", dimensions);
      expect(sentSorts(widget)).toEqual([undefined, undefined]);
    });

    it("keeps the seeded sort by currency, where there is no time axis", () => {
      const { widget, sort } = moved(type, "networth", ["currency"]);
      expect(sentSorts(widget)).toEqual([sort, sort]);
    });

    it("keeps the seeded sort over time on another source", () => {
      const { widget, sort } = moved(type, "transactions", ["month"]);
      expect(sentSorts(widget)).toEqual([sort, sort]);
    });
  });
});
