/**
 * Smoke test for /docs/plans, the Plans guide rewritten for the new
 * projection API in TBD-871. Verifies the page renders, the sections
 * covering tiers, projection, lifetime, compare, household and
 * lifecycle are present, and the SEO/JSON-LD pattern holds.
 */
import { render, screen } from "@testing-library/react";

import PlansDocsPage from "@/app/docs/plans/page";
import DocsPage from "@/app/docs/page";

vi.mock("@/components/ui/ThemeToggle", () => ({
  __esModule: true,
  default: () => null,
}));

vi.mock("@/components/ui/BackLink", () => ({
  __esModule: true,
  default: () => null,
}));

// The docs pages are async Server Components that read the per-request
// CSP nonce. next/headers is unavailable in Vitest; return "" so the
// inline JSON-LD scripts render without a nonce attribute.
vi.mock("@/lib/nonce", () => ({
  readNonce: async () => "",
}));

describe("/docs/plans", () => {
  it("renders the page heading and all six sections", async () => {
    render(await PlansDocsPage());
    expect(
      screen.getByRole("heading", { name: /plans guide/i, level: 1 }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("plans-docs-section-what")).toBeInTheDocument();
    expect(screen.getByTestId("plans-docs-section-projection")).toBeInTheDocument();
    expect(screen.getByTestId("plans-docs-section-lifetime")).toBeInTheDocument();
    expect(screen.getByTestId("plans-docs-section-compare")).toBeInTheDocument();
    expect(screen.getByTestId("plans-docs-section-household")).toBeInTheDocument();
    expect(screen.getByTestId("plans-docs-section-lifecycle")).toBeInTheDocument();
  });

  it("names the three tiers and explains goal toggles change nothing saved", async () => {
    render(await PlansDocsPage());
    const section = screen.getByTestId("plans-docs-section-what");
    expect(section.textContent).toMatch(/Essential/);
    expect(section.textContent).toMatch(/Want/);
    expect(section.textContent).toMatch(/Dream/);
    expect(section.textContent).toMatch(/nothing is saved/i);
  });

  it("explains the two lines and what they count", async () => {
    render(await PlansDocsPage());
    const section = screen.getByTestId("plans-docs-section-projection");
    expect(section.textContent).toMatch(/If nothing changes/);
    expect(section.textContent).toMatch(/With this plan/);
    expect(section.textContent).toMatch(
      /recurring items, your pending payments, all card debt, your other active plans, and your usual everyday income and spending/i,
    );
    expect(section.textContent).not.toMatch(/count only|not your past income or spending/i);
  });

  it("covers the lifetime view and calls it a projection, not advice", async () => {
    render(await PlansDocsPage());
    const section = screen.getByTestId("plans-docs-section-lifetime");
    expect(section.textContent).toMatch(/birth year/i);
    expect(section.textContent).toMatch(/depletion/i);
    expect(section.textContent).toMatch(/monthly contribution/i);
    expect(section.textContent).toMatch(/projection, not advice/i);
  });

  it("covers compare, household sharing and the single currency", async () => {
    render(await PlansDocsPage());
    const compare = screen.getByTestId("plans-docs-section-compare");
    expect(compare.textContent).toMatch(/two or three/i);
    // TBD-932: what the Compare screen counts, and its yearly figures.
    expect(compare.textContent).toMatch(/everyday money and your other active plans included/i);
    expect(compare.textContent).toMatch(/12 billing periods after the current one/i);
    expect(compare.textContent).toMatch(/a month left, or it goes over/i);
    expect(compare.textContent).toMatch(/one-time purchases are not in the yearly consequence/i);
    const household = screen.getByTestId("plans-docs-section-household");
    expect(household.textContent).toMatch(/every member/i);
    expect(household.textContent).toMatch(/one currency/i);
  });

  it("documents the lifecycle: Start, edit with confirmation, Finish, Delete", async () => {
    render(await PlansDocsPage());
    const section = screen.getByTestId("plans-docs-section-lifecycle");
    // Start's side effects.
    expect(section.textContent).toMatch(/master category/i);
    expect(section.textContent).toMatch(/tag/i);
    expect(section.textContent).toMatch(/funding series/i);
    expect(section.textContent).toMatch(/baseline/i);
    // Started-plan edits.
    expect(section.textContent).toMatch(/confirmation/i);
    // Finish and Delete.
    expect(section.textContent).toMatch(/read-only/i);
    expect(section.textContent).toMatch(/any state/i);
    expect(section.textContent).toMatch(/past Budgets, transactions and accounts/i);
  });

  it("names no subscription tier and no lifecycle actions that do not exist", async () => {
    render(await PlansDocsPage());
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/\bPro\b|\bpaid\b|\bfree tier\b|\bPremium\b/i);
    expect(text).not.toMatch(/\bPause\b|\bResume\b|\bArchive\b|\bRestore\b/);
  });

  it("links back to the Plans page and the docs home from the footer", async () => {
    render(await PlansDocsPage());
    const plansLink = screen.getByRole("link", { name: /^plans$/i });
    expect(plansLink).toHaveAttribute("href", "/plans");
    const docsHome = screen.getByRole("link", { name: /docs home/i });
    expect(docsHome).toHaveAttribute("href", "/docs");
  });
});

describe("/docs has a link to /docs/plans", () => {
  it("renders the Plans guide link in core concepts", async () => {
    render(await DocsPage());
    const link = screen.getByTestId("docs-plans-link");
    expect(link).toHaveAttribute("href", "/docs/plans");
  });
});

describe("docs structured data (JSON-LD)", () => {
  function parseLd(container: HTMLElement) {
    return Array.from(
      container.querySelectorAll('script[type="application/ld+json"]'),
    ).map((s) => JSON.parse(s.textContent ?? "{}"));
  }

  // Same node @ids the landing page declares, so the docs entities link
  // into the one canonical site graph. isPartOf → WebSite (a CreativeWork,
  // per schema.org); publisher → Organization.
  const orgId = "https://thebetterdecision.com/#organization";
  const websiteId = "https://thebetterdecision.com/#website";

  it("/docs emits a TechArticle + BreadcrumbList linked to the Organization @id", async () => {
    const { container } = render(await DocsPage());
    const blocks = parseLd(container);
    const types = blocks.map((b) => b["@type"]);
    expect(types).toContain("TechArticle");
    expect(types).toContain("BreadcrumbList");

    const article = blocks.find((b) => b["@type"] === "TechArticle");
    expect(article.url).toBe("https://thebetterdecision.com/docs/");
    expect(article.inLanguage).toBe("en");
    expect(article.isPartOf).toEqual({ "@id": websiteId });
    expect(article.publisher).toEqual({ "@id": orgId });
    // No fabricated authorship fields.
    expect(article.author).toBeUndefined();
    expect(article.datePublished).toBeUndefined();

    const crumb = blocks.find((b) => b["@type"] === "BreadcrumbList");
    expect(crumb.itemListElement.map((i: { name: string }) => i.name)).toEqual([
      "Home",
      "Docs",
    ]);
  });

  it("/docs/plans emits a TechArticle + 3-level BreadcrumbList", async () => {
    const { container } = render(await PlansDocsPage());
    const blocks = parseLd(container);
    const article = blocks.find((b) => b["@type"] === "TechArticle");
    expect(article.url).toBe("https://thebetterdecision.com/docs/plans/");
    expect(article.isPartOf).toEqual({ "@id": websiteId });
    expect(article.publisher).toEqual({ "@id": orgId });

    const crumb = blocks.find((b) => b["@type"] === "BreadcrumbList");
    expect(crumb.itemListElement.map((i: { name: string }) => i.name)).toEqual([
      "Home",
      "Docs",
      "Plans",
    ]);
  });
});
