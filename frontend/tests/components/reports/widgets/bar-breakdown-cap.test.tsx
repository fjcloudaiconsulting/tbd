/**
 * TBD-382 — the two-dimension limit caps PRIMARY BUCKETS, not (primary,
 * secondary) PAIRS (Defect C, ruling R3).
 *
 * Fences F6, F7, F21, F24 and guard F19.
 *
 * With two dimensions a backend row is a PAIR, so `limit: 10` returned at most
 * ten pairs in total — every affected bar under-reported its own total. R3
 * raises the AST limit to MAX_LIMIT and turns `config.limit` into a
 * client-side cap on primaries, applied AFTER the pivot and BEFORE the
 * "Other" fold.
 */
import { fireEvent, renderWithSWR, screen, waitFor } from "../../../utils/render-with-swr";

import BarWidget from "@/components/reports/widgets/BarWidget";
import type {
  BarWidget as BarWidgetType,
  StackedBarWidget as StackedBarWidgetType,
} from "@/lib/reports/types";
import { runQuery } from "@/lib/reports/api";
import { downloadCsv } from "@/lib/reports/csv";
import { mockReportSources } from "../../../utils/mock-report-sources";

vi.mock("@/lib/api", () => ({
  apiFetch: (path: string) => mockReportSources()(path),
}));

vi.mock("@/lib/reports/api", () => ({
  runQuery: vi.fn(),
}));

// Keep the real serializer so the CSV fences read the actual file content.
vi.mock("@/lib/reports/csv", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/reports/csv")>();
  return { ...actual, downloadCsv: vi.fn() };
});

vi.mock("@/components/reports/widgets/BarWidgetChart", () => ({
  default: (props: {
    rows: Array<Record<string, number | string>>;
    secondaryValues: string[];
    seriesKeys: string[];
  }) => (
    <div
      data-testid="bar-chart-stub"
      data-rows={JSON.stringify(props.rows)}
      data-labels={JSON.stringify(props.rows.map((r) => String(r.label)))}
      data-secondary-values={JSON.stringify(props.secondaryValues)}
      data-series-keys={JSON.stringify(props.seriesKeys)}
    />
  ),
}));

function makeStacked(
  overrides: Partial<StackedBarWidgetType["config"]> = {},
): StackedBarWidgetType {
  return {
    id: `w_sb_${Math.random().toString(36).slice(2, 10)}`,
    type: "stacked_bar",
    title: "Stacked",
    grid: { x: 0, y: 0, w: 12, h: 4 },
    config: {
      dataset: "transactions",
      measures: [{ measure: { agg: "sum", field: "amount" } }],
      dimensions: ["month", "category"],
      ...overrides,
    },
  };
}

function makeBar(overrides: Partial<BarWidgetType["config"]> = {}): BarWidgetType {
  return {
    id: `w_bar_${Math.random().toString(36).slice(2, 10)}`,
    type: "bar",
    title: "Bar",
    grid: { x: 0, y: 0, w: 6, h: 4 },
    config: {
      dataset: "transactions",
      measure: { agg: "sum", field: "amount" },
      dimensions: ["category", "account"],
      ...overrides,
    },
  };
}

async function labels(): Promise<string[]> {
  const stub = await screen.findByTestId("bar-chart-stub");
  return JSON.parse(stub.getAttribute("data-labels") ?? "[]");
}

describe("two-dimension limit caps primary buckets (TBD-382 R3)", () => {
  const runQueryMock = vi.mocked(runQuery);

  beforeEach(() => {
    runQueryMock.mockReset();
  });

  // ── F6 ────────────────────────────────────────────────────────────────
  it("F6: 12 primaries with limit 10 keeps the ten with the largest SUMMED total", async () => {
    // Rows arrive in the compiler's default value-desc order over PAIRS.
    // C11 is deliberately shaped so its LARGEST pair is small (100) while
    // its TOTAL (300) beats C10's (252) and C12's (292): "keep backend
    // order and take the first ten" would keep C12 and drop C11, which is
    // the wrong answer.
    const rows: Array<{ category: string; account: string; value: number }> = [];
    const push = (category: string, x: number, y: number, z: number) => {
      rows.push({ category, account: "X", value: x });
      rows.push({ category, account: "Y", value: y });
      rows.push({ category, account: "Z", value: z });
    };
    for (let i = 1; i <= 9; i += 1) push(`C${String(i).padStart(2, "0")}`, 300, 1, 1);
    push("C10", 250, 1, 1); // total 252 — the smallest, must drop
    push("C11", 100, 100, 100); // total 300 — must SURVIVE on total
    push("C12", 290, 1, 1); // total 292 — must drop
    rows.sort((a, b) => b.value - a.value);

    runQueryMock.mockResolvedValueOnce({
      rows,
      meta: { row_count: rows.length, truncated: false, query_ms: 5 },
    });

    renderWithSWR(
      <BarWidget
        widget={makeBar({ sort: { by: "value", dir: "desc" }, limit: 10 })}
      />,
    );

    const shown = await labels();
    expect(shown).toHaveLength(10);
    expect(shown).toContain("C11");
    expect(shown).not.toContain("C10");
    expect(shown).not.toContain("C12");
  });

  // ── F7 ────────────────────────────────────────────────────────────────
  it("F7: a time primary keeps the MOST RECENT N months, ascending, with no gaps", async () => {
    // 14 months, limit 12, `sort` ABSENT — so the compiler applied its
    // default ORDER BY value DESC over pairs and the oldest months arrive
    // FIRST (they carry the largest values). "Keep backend order, take the
    // first twelve" therefore keeps the twelve OLDEST months.
    const months: string[] = [];
    for (let i = 0; i < 14; i += 1) {
      const year = 2025 + Math.floor(i / 12);
      const month = (i % 12) + 1;
      months.push(`${year}-${String(month).padStart(2, "0")}`);
    }
    const rows: Array<{ month: string; category: string; value: number }> = [];
    months.forEach((m, i) => {
      rows.push({ month: m, category: "Rent", value: (14 - i) * 100 });
      rows.push({ month: m, category: "Food", value: 10 });
    });
    rows.sort((a, b) => b.value - a.value);

    runQueryMock.mockResolvedValueOnce({
      rows,
      meta: { row_count: rows.length, truncated: false, query_ms: 7 },
    });

    renderWithSWR(
      <BarWidget widget={makeStacked({ sort: undefined, limit: 12 })} />,
    );

    const shown = await labels();
    // The twelve MOST RECENT, in ascending chronological order, no gaps.
    expect(shown).toEqual(months.slice(2));
    expect(shown).not.toContain(months[0]);
    expect(shown).not.toContain(months[1]);
  });

  // ── F21 ───────────────────────────────────────────────────────────────
  it("F21: primaries are capped BEFORE the 'Other' fold ranks secondaries", async () => {
    // Ten primaries carry secondaries A..H. An eleventh primary carries a
    // single "Ghost" secondary worth 600 — smaller than any surviving
    // primary's total (690), so the cap drops it. Fold-FIRST would rank
    // Ghost (grand total 600) above the real, visible G (500) and H (400),
    // awarding Ghost a legend entry and a palette slot while it contributes
    // ZERO to every rendered bar, and burying G and H in "Other".
    const rows: Array<{ category: string; account: string; value: number }> = [];
    const common: Array<[string, number]> = [
      ["A", 100],
      ["B", 100],
      ["C", 100],
      ["D", 100],
      ["E", 100],
      ["F", 100],
      ["G", 50],
      ["H", 40],
    ];
    for (let i = 1; i <= 10; i += 1) {
      for (const [acct, v] of common) {
        rows.push({ category: `P${String(i).padStart(2, "0")}`, account: acct, value: v });
      }
    }
    rows.push({ category: "P11", account: "Ghost", value: 600 });
    rows.sort((a, b) => b.value - a.value);

    runQueryMock.mockResolvedValueOnce({
      rows,
      meta: { row_count: rows.length, truncated: false, query_ms: 8 },
    });

    renderWithSWR(
      <BarWidget
        widget={makeBar({ sort: { by: "value", dir: "desc" }, limit: 10 })}
      />,
    );

    const legend = await screen.findByTestId("bar-widget-legend");
    const items = screen
      .getAllByTestId("bar-widget-legend-item")
      .map((el) => el.textContent);

    // Ghost never reached a rendered bar, so it never reaches the legend.
    expect(items).not.toContain("Ghost");
    // Eight surviving secondaries is NOT more than the palette, so nothing
    // folds: G and H keep their own entries.
    expect(legend).not.toHaveTextContent("Other");
    expect(items).toContain("G");
    expect(items).toContain("H");
    expect(items).toHaveLength(8);
  });

  // ── F24 ───────────────────────────────────────────────────────────────
  it("F24: with no config.limit, a 2-dimension widget renders all 12 primaries", async () => {
    const rows: Array<{ category: string; account: string; value: number }> = [];
    for (let i = 1; i <= 12; i += 1) {
      rows.push({ category: `C${String(i).padStart(2, "0")}`, account: "X", value: 100 + i });
    }
    rows.sort((a, b) => b.value - a.value);

    runQueryMock.mockResolvedValueOnce({
      rows,
      meta: { row_count: rows.length, truncated: false, query_ms: 3 },
    });

    renderWithSWR(<BarWidget widget={makeBar({ limit: undefined })} />);

    const shown = await labels();
    expect(shown).toHaveLength(12);
    // …and the AST asked for the whole pair space, not ten pairs.
    expect(runQueryMock.mock.calls[0][0].limit).toBe(500);
  });

  // ── F19 (guard) ───────────────────────────────────────────────────────
  it("F19 guard: a 1-dimension stacked_bar with no limit does not silently inherit bar's 10", async () => {
    runQueryMock.mockResolvedValueOnce({
      rows: [{ month: "2026-01", value: 5 }],
      meta: { row_count: 1, truncated: false, query_ms: 1 },
    });

    renderWithSWR(
      <BarWidget
        widget={makeStacked({ dimensions: ["month"], limit: undefined })}
      />,
    );

    await waitFor(() => expect(runQueryMock).toHaveBeenCalledTimes(1));
    expect(runQueryMock.mock.calls[0][0].limit).toBe(100);
  });

  it("F19 guard: a 1-dimension bar with no limit keeps its own 10", async () => {
    runQueryMock.mockResolvedValueOnce({
      rows: [{ category: "Food", value: 5 }],
      meta: { row_count: 1, truncated: false, query_ms: 1 },
    });

    renderWithSWR(
      <BarWidget widget={makeBar({ dimensions: ["category"], limit: undefined })} />,
    );

    await waitFor(() => expect(runQueryMock).toHaveBeenCalledTimes(1));
    expect(runQueryMock.mock.calls[0][0].limit).toBe(10);
  });
});

/**
 * TBD-487: the client-side cap says what it dropped, and the CSV keeps it.
 */
describe("a capped break-down admits the drop (TBD-487)", () => {
  const runQueryMock = vi.mocked(runQuery);
  const downloadMock = vi.mocked(downloadCsv);

  beforeEach(() => {
    runQueryMock.mockReset();
    downloadMock.mockReset();
  });

  type Pair = { category: string; account: string; value: number };

  /** `n` primaries, two pairs each, C001 the largest total. */
  function primaries(n: number): Pair[] {
    const rows: Pair[] = [];
    for (let i = 1; i <= n; i += 1) {
      const category = `C${String(i).padStart(3, "0")}`;
      rows.push({ category, account: "X", value: (n - i + 1) * 10 });
      rows.push({ category, account: "Y", value: 1 });
    }
    return rows;
  }

  function serve(rows: Array<Record<string, string | number>>, over = {}) {
    runQueryMock.mockResolvedValueOnce({
      rows,
      meta: { row_count: rows.length, truncated: false, query_ms: 1, ...over },
    });
  }

  async function notice() {
    const button = await screen.findByTestId("widget-notices");
    return {
      tone: button.getAttribute("data-tone"),
      name: button.getAttribute("aria-label"),
      text: screen.getByTestId("widget-notices-summary").textContent,
    };
  }

  async function exportedCsv(): Promise<string[][]> {
    const button = await screen.findByTestId("widget-csv-export");
    await waitFor(() => expect(button).not.toBeDisabled());
    fireEvent.click(button);
    const [, csv] = downloadMock.mock.calls[0];
    return (csv as string)
      .trim()
      .split("\r\n")
      .map((line) => line.split(","));
  }

  // KILLS: "always capped", and `>=` for `>` at the boundary.
  it("says nothing when every primary fits, including exactly at the cap", async () => {
    serve(primaries(10));
    renderWithSWR(<BarWidget widget={makeBar({ limit: 10 })} />);

    expect(await labels()).toHaveLength(10);
    expect(screen.queryByTestId("widget-notices")).not.toBeInTheDocument();
  });

  // KILLS: counting (primary, secondary) PAIRS: 26 rows come back here, and
  // three PRIMARIES go.
  it("emits exactly one quiet notice with the number of dropped primaries", async () => {
    serve(primaries(13));
    renderWithSWR(<BarWidget widget={makeBar({ limit: 10 })} />);

    expect(await labels()).toHaveLength(10);
    expect(await notice()).toEqual({
      tone: "quiet",
      name: "Data note for Bar: 1 note",
      text: "Showing the 10 groups with the highest totals; 3 more are not drawn.",
    });
  });

  // KILLS: wiring only `config.limit`. The default cap drops too.
  it("covers the default cap when the widget has no limit", async () => {
    serve(primaries(102));
    renderWithSWR(<BarWidget widget={makeBar({ limit: undefined })} />);

    expect(await labels()).toHaveLength(100);
    expect((await notice()).text).toBe(
      "Showing the 100 groups with the highest totals; 2 more are not drawn.",
    );
  });

  // KILLS: one sentence for all three branches of `capPrimaryBuckets`.
  it.each([
    [
      "value asc",
      { by: "value", dir: "asc" } as const,
      ["C013", "C012", "C011"],
      "Showing the 3 groups with the lowest totals; 10 ranked higher are not drawn.",
    ],
    [
      "dimension",
      { by: "dimension", dir: "asc" } as const,
      ["C001", "C002", "C003"],
      "Showing 3 groups; 10 more are not drawn.",
    ],
  ])("names the end a %s sort dropped", async (_name, sort, kept, text) => {
    serve(primaries(13));
    renderWithSWR(<BarWidget widget={makeBar({ sort, limit: 3 })} />);

    expect(await labels()).toEqual(kept);
    expect((await notice()).text).toBe(text);
  });

  it("names the earlier periods on a time primary, for a stacked_bar", async () => {
    serve(
      ["2026-01", "2026-02", "2026-03", "2026-04"].map((month) => ({
        month,
        category: "Food",
        value: 5,
      })),
    );
    renderWithSWR(<BarWidget widget={makeStacked({ limit: 3 })} />);

    expect(await labels()).toEqual(["2026-02", "2026-03", "2026-04"]);
    expect((await notice()).text).toBe(
      "Showing the most recent 3 periods; 1 earlier period in this range is not drawn.",
    );
  });

  // The reason the bar's tone is quiet. "Other" folds SECONDARIES inside one
  // kept primary, the cap drops whole primaries, so every drawn segment is
  // still complete. KILLS: any change that makes the fold lose a value under
  // the cap, which would make the quiet tone a lie.
  it("stays quiet with an 'Other' fold because each drawn bar is still exact", async () => {
    const rows: Pair[] = [];
    for (let p = 1; p <= 5; p += 1) {
      for (let s = 1; s <= 11; s += 1) {
        rows.push({ category: `P${p}`, account: `S${s}`, value: p * 100 + s });
      }
    }
    serve(rows);
    renderWithSWR(<BarWidget widget={makeBar({ limit: 3 })} />);

    const stub = await screen.findByTestId("bar-chart-stub");
    const keys: string[] = JSON.parse(stub.getAttribute("data-series-keys")!);
    const drawn: Array<Record<string, number | string>> = JSON.parse(
      stub.getAttribute("data-rows")!,
    );
    expect(JSON.parse(stub.getAttribute("data-secondary-values")!)).toContain("Other");
    expect(drawn.map((r) => r.label)).toEqual(["P5", "P4", "P3"]);
    for (const bar of drawn) {
      const whole = rows
        .filter((r) => r.category === bar.label)
        .reduce((sum, r) => sum + r.value, 0);
      expect(keys.reduce((sum, k) => sum + Number(bar[k]), 0)).toBe(whole);
    }
    expect((await notice()).tone).toBe("quiet");
  });

  // KILLS: one notice swallowing the other, and an unqualified ranking claim
  // over totals the server already cut short.
  it("shows both facts when the server truncated too", async () => {
    serve(primaries(13), {
      row_count: 500,
      truncated: true,
      truncated_end: "lowest-ranked",
    });
    renderWithSWR(<BarWidget widget={makeBar({ limit: 10 })} />);

    expect(await notice()).toEqual({
      tone: "loud",
      name: "Data warning for Bar: 2 notes",
      text:
        "Only the first 500 rows of the break-down were returned. The values " +
        "drawn are sums over only what came back, so they under-report. " +
        "Of what came back, showing the 10 groups with the highest totals; " +
        "3 more are not drawn.",
    });
  });

  // The server limits a one-dimension bar, so nothing is dropped here.
  it("never emits the notice on a one-dimension bar", async () => {
    serve(primaries(6).filter((r) => r.account === "X"));
    renderWithSWR(
      <BarWidget widget={makeBar({ dimensions: ["category"], limit: 3 })} />,
    );

    expect(await labels()).toHaveLength(6);
    expect(screen.queryByTestId("widget-notices")).not.toBeInTheDocument();
  });

  // KILLS: exporting the capped rows, and dropping the column of a secondary
  // that only exists under a dropped primary.
  it("keeps the dropped primaries and their secondaries in the CSV", async () => {
    serve([...primaries(4), { category: "Small", account: "Ghost", value: 2 }]);
    renderWithSWR(<BarWidget widget={makeBar({ limit: 2 })} />);

    expect(await labels()).toEqual(["C001", "C002"]);
    expect(await exportedCsv()).toEqual([
      ["Category", "Ghost", "X", "Y"],
      ["C001", "0", "40", "1"],
      ["C002", "0", "30", "1"],
      ["C003", "0", "20", "1"],
      ["C004", "0", "10", "1"],
      ["Small", "2", "0", "0"],
    ]);
  });

  // KILLS: choosing CSV columns by a non-zero GRAND total. A net measure can
  // cancel out across primaries while each cell is real.
  it("keeps a CSV column whose values cancel out", async () => {
    serve([
      { category: "A", account: "X", value: 50 },
      { category: "B", account: "X", value: 40 },
      { category: "A", account: "Refunds", value: 7 },
      { category: "B", account: "Refunds", value: -7 },
    ]);
    renderWithSWR(<BarWidget widget={makeBar({ limit: 1 })} />);

    expect(await labels()).toEqual(["A"]);
    expect(await exportedCsv()).toEqual([
      ["Category", "Refunds", "X"],
      ["A", "7", "50"],
      ["B", "-7", "40"],
    ]);
  });

  // KILLS: choosing CSV columns by any non-zero CELL. A returned pair can net
  // to exactly zero, and without its column the omitted month names no account.
  it("keeps the CSV column of a returned pair that nets to zero", async () => {
    serve([
      { month: "2026-02", account: "Checking", value: 32 },
      { month: "2026-01", account: "Savings", value: 0 },
    ]);
    renderWithSWR(
      <BarWidget
        widget={makeBar({
          dimensions: ["month", "account"],
          measure: { agg: "sum", field: "net_amount" },
          limit: 1,
        })}
      />,
    );

    expect(await labels()).toEqual(["2026-02"]);
    expect(await exportedCsv()).toEqual([
      ["Month", "Checking", "Savings"],
      ["2026-01", "0", "0"],
      ["2026-02", "32", "0"],
    ]);
  });
});
