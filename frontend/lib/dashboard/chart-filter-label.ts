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

/**
 * Resolve the filter badge's text for `chartFilter`.
 *
 * The label is looked up from data already in memory: the rolled-up donut
 * slice, then the budget bars, then the forecast expense bars (the only source
 * that can name a subcategory). The filter itself is a category id; this
 * function only decides what the badge SAYS.
 *
 * TBD-326: two subcategories under different masters may share a name. When
 * the selected category is a subcategory and another subcategory in the org's
 * categories has the same name, qualify it as "Name (Master)" so the badge is
 * not ambiguous. A unique name, or a master category, stays unqualified. If
 * the category list is missing or does not know the id, keep the bare label.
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

  const cat = categories.find((c) => c.id === chartFilter);
  if (!cat || cat.parent_id == null) return name;

  // Ambiguity is among subcategories sharing a name: two masters sharing one
  // is out of scope for TBD-326, and a master with the same name as a sub is
  // not the "Name (Master)" case either.
  const sameName = categories.filter(
    (c) => c.parent_id != null && c.name === cat.name,
  );
  if (sameName.length <= 1) return name;

  const master =
    cat.parent_name ??
    categories.find((c) => c.id === cat.parent_id)?.name ??
    null;
  return master ? `${name} (${master})` : name;
}
