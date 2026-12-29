import type { Category } from "@/lib/types";

interface DonutDatumLike {
  categoryId: number;
  name: string;
}

interface BudgetLike {
  category_id: number;
  category_name: string;
}

interface ForecastExpenseItemLike {
  category_id: number;
  category_name: string;
}

/** A master's name, whether or not the API sent it along with the child. */
function masterName(
  cat: Category,
  categories: readonly Category[],
): string | null {
  return (
    cat.parent_name ??
    categories.find((c) => c.id === cat.parent_id)?.name ??
    null
  );
}

/**
 * The one rule for "is this category's name ambiguous", shared by the filter
 * badge and the forecast bars (TBD-326).
 *
 * Returns the master that tells the category apart, plus the masters of every
 * subcategory sharing its name (its own included). Null when the name needs no
 * qualifying: it is unique, it belongs to a master, or the category list is
 * missing or does not know the id.
 *
 * Ambiguity is among subcategories sharing a name: two masters sharing one is
 * out of scope for TBD-326, and a master with the same name as a sub is not
 * the "Name (Master)" case either.
 */
function ambiguousMaster(
  categoryId: number,
  categories: readonly Category[],
): { master: string; allMasters: string[] } | null {
  const cat = categories.find((c) => c.id === categoryId);
  if (!cat || cat.parent_id == null) return null;

  const sameName = categories.filter(
    (c) => c.parent_id != null && c.name === cat.name,
  );
  const master = masterName(cat, categories);
  if (sameName.length <= 1 || !master) return null;

  return {
    master,
    allMasters: sameName
      .map((c) => masterName(c, categories))
      .filter((m) => m !== null),
  };
}

/**
 * Resolve the filter badge's text for `chartFilter`.
 *
 * The label is looked up from data already in memory: the rolled-up donut
 * slice, then the budget bars, then the forecast expense bars (the only source
 * that can name a subcategory). The filter itself is a category id; this
 * function only decides what the badge SAYS. An ambiguous name reads
 * "Name (Master)", see `ambiguousMaster`; any other name stays bare.
 */
export function resolveChartFilterName(
  chartFilter: number | null,
  sources: {
    donutData: readonly DonutDatumLike[];
    dashBudgets: readonly BudgetLike[];
    forecastExpenseItems: readonly ForecastExpenseItemLike[];
    categories: readonly Category[];
  },
): string | null {
  if (chartFilter === null) return null;

  const { donutData, dashBudgets, forecastExpenseItems, categories } = sources;
  const name =
    donutData.find((d) => d.categoryId === chartFilter)?.name ??
    dashBudgets.find((b) => b.category_id === chartFilter)?.category_name ??
    forecastExpenseItems.find((it) => it.category_id === chartFilter)
      ?.category_name ??
    null;
  if (name === null) return null;

  const ambiguous = ambiguousMaster(chartFilter, categories);
  return ambiguous ? `${name} (${ambiguous.master})` : name;
}

/** Characters of category text on a forecast bar label before it is cut. */
const BAR_NAME_MAX = 12;
/** The name's share of them on an ambiguous label; the master gets the rest. */
const AMBIGUOUS_NAME_MAX = 7;

/** Index of the first character where two different strings differ. */
function firstDifference(a: string, b: string): number {
  let i = 0;
  while (i < a.length && a[i] === b[i]) i += 1;
  return i;
}

/**
 * Cut each text to `max` characters so that no two come out the same.
 *
 * A text keeps its start when that already sets it apart ("Hous…"). Otherwise
 * it keeps the part where it leaves the text most like it ("…Anna"). If every
 * such cut is taken, it stays whole: too long beats ambiguous.
 */
function cutApart(texts: readonly string[], max: number): Map<string, string> {
  const room = max - 1; // one character goes to the ellipsis
  const cuts = new Map<string, string>();
  const taken = new Set<string>();

  for (const text of new Set(texts)) {
    let cut = text;
    if (text.length > max) {
      const differences = texts
        .filter((other) => other !== text)
        .map((other) => firstDifference(text, other))
        .sort((a, b) => b - a);
      const candidates =
        (differences[0] ?? 0) < room
          ? [`${text.slice(0, room).trimEnd()}…`]
          : differences.map(
              (at) =>
                `…${text.slice(Math.min(at, text.length - room)).slice(0, room).trim()}`,
            );
      cut = candidates.find((c) => !taken.has(c)) ?? text;
    }
    cuts.set(text, cut);
    taken.add(cut);
  }
  return cuts;
}

/**
 * Labels for the "Forecast by Category" bars, one per item, in item order.
 *
 * A name that is not ambiguous stays bare, cut at 12 characters. An ambiguous
 * one (same rule as the badge) also carries its master. Name and master are
 * cut separately, because cutting "Name (Master)" as a whole would cut off the
 * part that tells the bars apart. The result is no longer than a cut bare name
 * (15 characters), and its spaces do not break: Recharts would otherwise wrap
 * the label onto a second line.
 */
export function forecastBarNames(
  items: readonly ForecastExpenseItemLike[],
  categories: readonly Category[],
): string[] {
  const rows = items.map((it) => ({
    name: it.category_name,
    ambiguous: ambiguousMaster(it.category_id, categories),
  }));
  const shortNames = cutApart(
    rows.filter((r) => r.ambiguous).map((r) => r.name),
    AMBIGUOUS_NAME_MAX,
  );

  return rows.map(({ name, ambiguous }) => {
    if (!ambiguous) {
      return name.length > BAR_NAME_MAX
        ? name.slice(0, BAR_NAME_MAX) + "..."
        : name;
    }
    const shortName = shortNames.get(name) ?? name;
    const shortMaster = cutApart(
      ambiguous.allMasters,
      BAR_NAME_MAX - Math.min(shortName.length, AMBIGUOUS_NAME_MAX),
    ).get(ambiguous.master);
    return `${shortName} (${shortMaster})`.replaceAll(" ", "\u00a0");
  });
}
