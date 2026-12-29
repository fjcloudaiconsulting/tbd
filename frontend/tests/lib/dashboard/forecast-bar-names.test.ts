/**
 * TBD-326: forecast bar labels. The axis has room for about 15 characters, so
 * the name and the master are cut separately and both stay visible.
 */
import { describe, expect, it } from "vitest";

import {
  forecastBarNames,
  resolveChartFilterName,
} from "@/lib/dashboard/chart-filter-label";
import type { Category } from "@/lib/types";

/** Build an org from "Master > Sub" pairs. Returns categories and plan items. */
function org(...pairs: [master: string, sub: string][]) {
  const categories: Category[] = [];
  const add = (name: string, parent: Category | null) => {
    const cat = {
      id: categories.length + 1,
      name,
      type: "expense",
      parent_id: parent?.id ?? null,
      parent_name: parent?.name ?? null,
    } as Category;
    categories.push(cat);
    return cat;
  };
  const items = pairs.map(([master, sub]) => {
    const parent =
      categories.find((c) => c.parent_id === null && c.name === master) ??
      add(master, null);
    const cat = add(sub, parent);
    return { category_id: cat.id, category_name: cat.name };
  });
  return { categories, items };
}

/** Labels with the non-breaking spaces made readable. */
function names({ categories, items }: ReturnType<typeof org>) {
  return forecastBarNames(items, categories).map((n) =>
    n.replaceAll("\u00a0", " "),
  );
}

describe("forecastBarNames", () => {
  it("leaves unique names exactly as before: bare, cut at 12 characters", () => {
    expect(
      names(org(["Household", "Dining out"], ["Household", "Entertainment & Dining"])),
    ).toEqual(["Dining out", "Entertainmen..."]);
  });

  it("adds the master to a shared name", () => {
    expect(names(org(["Home", "Fuel"], ["Personal", "Fuel"]))).toEqual([
      "Fuel (Home)",
      "Fuel (Personal)",
    ]);
  });

  it("keeps the master visible when the shared name is long", () => {
    expect(
      names(
        org(
          ["Household", "Subscriptions and memberships"],
          ["Personal", "Subscriptions and memberships"],
        ),
      ),
    ).toEqual(["Subscr… (Hous…)", "Subscr… (Pers…)"]);
  });

  it("shows where two masters differ when they start the same", () => {
    expect(
      names(
        org(
          ["Personal expenses Anna", "Groceries"],
          ["Personal expenses Bruno", "Groceries"],
        ),
      ),
    ).toEqual(["Grocer… (…Anna)", "Grocer… (…Brun)"]);
  });

  it("keeps two different shared names apart when they start the same", () => {
    const labels = names(
      org(
        ["Household", "Insurance car"],
        ["Personal", "Insurance car"],
        ["Household", "Insurance home"],
        ["Personal", "Insurance home"],
      ),
    );
    expect(new Set(labels).size).toBe(4);
  });

  it("gives every namesake its own label when three masters overlap", () => {
    // Cutting each master where it first differs gives "…repa" twice here.
    const labels = names(
      org(
        ["Home repairs and care", "Groceries"],
        ["Home car repairs and care", "Groceries"],
        ["Home car insurance", "Groceries"],
      ),
    );
    expect(new Set(labels).size).toBe(3);
  });

  it("never exceeds the 15 characters a cut name already takes, and never wraps", () => {
    const { categories, items } = org(
      ["Household expenses", "Car insurance and tax"],
      ["Personal expenses", "Car insurance and tax"],
      ["Household expenses", "Fuel"],
      ["Personal expenses", "Fuel"],
    );
    for (const label of forecastBarNames(items, categories)) {
      expect(label.length).toBeLessThanOrEqual(15);
      // Recharts breaks a tick label at an ordinary space.
      expect(label).not.toContain(" ");
    }
  });

  it("qualifies exactly the categories the filter badge qualifies", () => {
    const { categories, items } = org(
      ["Home", "Fuel"],
      ["Personal", "Fuel"],
      ["Home", "Dining"],
      ["Fuel", "Dining out"],
    );
    // A master that shares its name with subcategories stays bare in both.
    const master = categories.find((c) => c.parent_id === null && c.name === "Fuel")!;
    const all = [...items, { category_id: master.id, category_name: master.name }];

    const bars = forecastBarNames(all, categories).map((n) => n.includes("("));
    const badges = all.map((it) =>
      resolveChartFilterName(it.category_id, {
        donutData: [],
        dashBudgets: [],
        forecastExpenseItems: all,
        categories,
      })!.includes("("),
    );
    expect(bars).toEqual([true, true, false, false, false]);
    expect(badges).toEqual(bars);
  });

  it("falls back to the bare name while the categories are not loaded", () => {
    const { items } = org(["Home", "Fuel"], ["Personal", "Fuel"]);
    expect(forecastBarNames(items, [])).toEqual(["Fuel", "Fuel"]);
  });
});
