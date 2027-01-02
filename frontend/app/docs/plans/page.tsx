import Link from "next/link";
import type { Metadata } from "next";
import ThemeToggle from "@/components/ui/ThemeToggle";
import BackLink from "@/components/ui/BackLink";
import { readNonce } from "@/lib/nonce";
import { apexCanonical, apexUrl, pageSocialMeta, siteName } from "@/lib/site";

const description =
  "How Plans works: goals in three tiers, your balance with and without a plan, the lifetime view, comparing plans and the yearly consequence, and the lifecycle.";

// Canonicalize to the apex host (served on both apex and app subdomain).
export const metadata: Metadata = {
  title: "Plans guide",
  description,
  alternates: {
    canonical: apexCanonical("/docs/plans"),
  },
  ...pageSocialMeta({
    title: `Plans guide · ${siteName}`,
    description,
    path: apexCanonical("/docs/plans"),
  }),
  robots: { index: true, follow: true },
};

// Structured data for rich results + AI-engine entity resolution.
// Reuse the SAME Organization @id the landing page declares so the
// graph links to the one canonical Organization node. URLs point at
// the apex. We omit author / datePublished — no truthful value exists.
// isPartOf points at the WebSite node (schema.org expects a CreativeWork,
// not the Organization); publisher stays the Organization. Both @ids
// match the landing page's nodes so the graph resolves to one site.
const orgId = `${apexUrl}/#organization`;
const websiteId = `${apexUrl}/#website`;

const techArticleLd = {
  "@context": "https://schema.org",
  "@type": "TechArticle",
  headline: "Plans guide",
  description,
  url: apexCanonical("/docs/plans"),
  inLanguage: "en",
  isPartOf: { "@id": websiteId },
  publisher: { "@id": orgId },
};

const breadcrumbLd = {
  "@context": "https://schema.org",
  "@type": "BreadcrumbList",
  itemListElement: [
    {
      "@type": "ListItem",
      position: 1,
      name: "Home",
      item: apexCanonical("/"),
    },
    {
      "@type": "ListItem",
      position: 2,
      name: "Docs",
      item: apexCanonical("/docs"),
    },
    {
      "@type": "ListItem",
      position: 3,
      name: "Plans",
      item: apexCanonical("/docs/plans"),
    },
  ],
};

const structuredData = [techArticleLd, breadcrumbLd];

const sections = [
  { id: "what-is-plans", label: "What is a plan?" },
  { id: "projection", label: "With and without the plan" },
  { id: "lifetime", label: "The lifetime view" },
  { id: "compare", label: "Compare plans" },
  { id: "household", label: "Sharing and currency" },
  { id: "lifecycle", label: "The lifecycle" },
];

export default async function PlansDocsPage() {
  // Per-request CSP nonce so the JSON-LD inline scripts pass the strict
  // prod CSP. readNonce() returns "" on the apex static export (no
  // request context); conditionally spread the prop, same as app/page.tsx.
  const nonce = await readNonce();
  const nonceProp = nonce ? { nonce } : {};
  return (
    <div className="relative min-h-screen px-4 py-12">
      {structuredData.map((block) => (
        <script
          key={block["@type"]}
          type="application/ld+json"
          {...nonceProp}
          dangerouslySetInnerHTML={{
            __html: JSON.stringify(block).replace(/<\/script>/gi, "<\\/script>"),
          }}
        />
      ))}
      <ThemeToggle className="absolute right-6 top-6" />
      <article className="mx-auto max-w-2xl">
        <header className="mb-10">
          <BackLink />
          <p className="mt-6 text-xs uppercase tracking-[0.12em] text-text-muted">
            Docs · Plans
          </p>
          <h1 className="mt-2 font-display text-3xl font-semibold text-text-primary">
            Plans guide
          </h1>
          <p className="mt-2 text-sm text-text-muted">
            A plan is a set of goals on a single page, projected over
            your real books so you can see what committing to them would
            do, before anything is saved anywhere else.
          </p>
          <nav
            aria-label="On this page"
            className="mt-6 rounded-lg border border-border bg-surface p-4"
            data-testid="plans-docs-nav"
          >
            <p className="mb-2 text-xs font-semibold uppercase tracking-[0.12em] text-text-muted">
              On this page
            </p>
            <ul className="grid gap-1.5 text-sm sm:grid-cols-2">
              {sections.map((s) => (
                <li key={s.id}>
                  <a
                    href={`#${s.id}`}
                    className="text-text-secondary hover:text-text-primary"
                  >
                    {s.label}
                  </a>
                </li>
              ))}
            </ul>
          </nav>
        </header>

        <div className="space-y-8 text-text-primary [&_h2]:font-display [&_h2]:text-xl [&_h2]:font-semibold [&_h2]:mb-3 [&_h2]:mt-8 [&_h3]:font-display [&_h3]:text-base [&_h3]:font-semibold [&_h3]:mb-2 [&_h3]:mt-6 [&_p]:text-sm [&_p]:leading-relaxed [&_p]:text-text-secondary [&_ul]:list-disc [&_ul]:pl-5 [&_ul]:text-sm [&_ul]:leading-relaxed [&_ul]:text-text-secondary [&_ol]:list-decimal [&_ol]:pl-5 [&_ol]:text-sm [&_ol]:leading-relaxed [&_ol]:text-text-secondary [&_li]:mt-1 [&_code]:rounded [&_code]:bg-surface [&_code]:px-1 [&_code]:py-0.5 [&_code]:text-xs">
          <section data-testid="plans-docs-section-what">
            <h2 id="what-is-plans">What is a plan?</h2>
            <p>
              A plan is a named set of goals (a holiday, a car fund, a
              renovation, retirement) that you try on against your real
              accounts, recurring items and budgets. Goals come in four
              kinds: a one-time expense, a monthly expense, a savings
              target, and retirement.
            </p>
            <h3>The three tiers</h3>
            <p>
              Every goal sits in one of three tiers:{" "}
              <strong>Essential</strong>, <strong>Want</strong> and{" "}
              <strong>Dream</strong>. They group your goals by how
              much they matter to you. Each tier shows its total, so
              you can see at a glance what to keep or drop when a plan
              doesn&#39;t fit. The tiers organise the view; they do not
              change how money is allocated in the projection.
            </p>
            <p>
              Each goal has a toggle. Switching a goal on or off only
              changes the projection in front of you. Nothing is saved
              and nothing moves on your books, so you can try a goal on
              and off freely while you decide.
            </p>
          </section>

          <section data-testid="plans-docs-section-projection">
            <h2 id="projection">With and without the plan</h2>
            <p>
              The Plans page looks 24 billing periods ahead and draws two
              lines of what you have, less card debt, on one chart:
            </p>
            <ul>
              <li>
                <strong>If nothing changes</strong>: where your money
                heads without this plan.
              </li>
              <li>
                <strong>With this plan</strong>: the same, with the
                plan&#39;s monthly amounts and purchases taken off.
              </li>
            </ul>
            <p>
              Both lines count your recurring items, your pending payments,
              all card debt, your other active plans, and your usual everyday
              income and spending, taken from your past months. Money in a
              goal&#39;s own account is not in them. Keep your salary and
              regular bills up to date in Recurring, so they count on the
              right dates.
            </p>
            <p>
              The gap between the two lines at any month is what the
              plan costs you there.
            </p>
          </section>

          <section data-testid="plans-docs-section-lifetime">
            <h2 id="lifetime">The lifetime view</h2>
            <p>
              The lifetime tier carries your recurring income and expenses
              far past 24 months, without your everyday spending: through the
              year you turn 100 with a birth
              year, or across the next 40 years on a plain date axis
              without one. Long goals like retirement read on their own
              scale.
            </p>
            <ul>
              <li>
                <strong>Birth year</strong> is optional. With it, the
                axis shows your age; without it, the axis shows dates.
              </li>
              <li>
                <strong>Expected return %</strong> and{" "}
                <strong>inflation %</strong> both default to 0, so the
                baseline shows contributions with no growth and no
                erosion. Set your own assumptions to see nominal and
                inflation-adjusted lines diverge.
              </li>
              <li>
                <strong>Depletion</strong> is the first month the
                projected balance of your everyday accounts (the free
                pool, not the goal accounts) goes below zero. It is
                shown as an age when a birth year is set, as a date
                otherwise.
              </li>
              <li>
                <strong>Required monthly contribution</strong> appears
                for an enabled goal that has its own account and a
                target date: what to put in each month to reach a
                savings target, to cover a one-time expense saved in
                that account on its date, or to keep a retirement
                goal&#39;s payouts going from the target date.
              </li>
            </ul>
            <p>
              This is a projection, not advice. It replays the numbers
              you give it over your own books; it does not tell you what
              you should do.
            </p>
          </section>

          <section data-testid="plans-docs-section-compare">
            <h2 id="compare">Compare plans</h2>
            <p>
              With two or more plans that are not finished, Compare puts two
              or three side by side, with one &ldquo;With&rdquo; line per
              plan on the chart. Each line counts what the plan&#39;s own page
              counts, everyday money and your other active plans included,
              and ends on the same balance. The summary table names the
              end-of-horizon balance, how much the plan changes your path,
              and the yearly consequence for each plan. Comparing is
              read-only and changes nothing about the plans or your data.
            </p>
            <h3>The yearly consequence</h3>
            <p>
              This is what the 12 billing periods after the current one
              leave, once your everyday spending and the plan&#39;s monthly
              amounts are taken off. It is stated in words, both directions:
              about so much a month <strong>left</strong>, or it{" "}
              <strong>goes over</strong> by about so much a month, each with
              the total over the next year. A year that ends ahead can still
              have lean months, and those are named too, with the first one
              they start in.
            </p>
            <p>
              The plan&#39;s one-time purchases are not in the yearly
              consequence; the balances include them. A purchase that has no
              price, or that does not happen within the 24 periods, is in
              neither, and the table says so.
            </p>
          </section>

          <section data-testid="plans-docs-section-household">
            <h2 id="household">Sharing and currency</h2>
            <p>
              A plan is shared with the household: every member of your
              organization can see it. Its creator, or an owner or
              admin, is who changes it.
            </p>
            <p>
              Plans run in one currency, the organization&#39;s. A plan&#39;s
              accounts and series must be in that currency, so every
              figure on the page is directly comparable.
            </p>
          </section>

          <section data-testid="plans-docs-section-lifecycle">
            <h2 id="lifecycle">The lifecycle</h2>
            <p>
              A plan starts as a <strong>draft</strong>: a playground
              with no side effects outside itself. Its lifecycle is
              Start, run, Finish, with Delete available in any state.
            </p>
            <h3>Start</h3>
            <p>
              Starting a plan makes it real. In one step it creates:
            </p>
            <ul>
              <li>
                the plan&#39;s category (a master category, or the one
                you linked), with a subcategory per enabled goal;
              </li>
              <li>
                a tag named after the plan;
              </li>
              <li>
                the funding series: savings and retirement goals get a
                recurring monthly transfer into the goal&#39;s account, a
                one-time expense gets a single expense on its date, and
                a monthly expense gets a monthly expense series;
              </li>
              <li>
                a Budget on the plan&#39;s category for the current period
                and every later period that already exists, but only
                when the plan has a monthly budget or at least one
                expense goal (one-time or monthly); a plan of only
                savings and retirement goals gets none;
              </li>
              <li>
                a frozen baseline projection: the plan as drafted, so
                later months can be read against where it started.
              </li>
            </ul>
            <p>
              A started plan is <strong>Active</strong>. Editing it is
              discouraged and asks for a confirmation first, and only
              some fields can still change, never a goal&#39;s account or
              its funding series, and a started goal cannot be disabled.
            </p>
            <h3>Finish</h3>
            <p>
              Finishing an active plan winds it down: it stops the
              funding series and drops the plan&#39;s Budgets in periods
              after the current one. The current Budget and everything
              before it stay as history, and a finished plan is a
              read-only record.
            </p>
            <h3>Delete</h3>
            <p>
              Deleting works in any state. It removes the plan and its
              goals. For a started plan it first does what Finish does
              (stops the series and drops future Budgets), then removes
              the plan itself. Past Budgets, transactions and accounts
              are kept, and the category and tag the plan made stay
              behind as ordinary ones you can reuse or remove.
            </p>
          </section>
        </div>

        <footer className="mt-12 border-t border-border pt-6 text-xs text-text-muted">
          See also:{" "}
          <Link href="/docs" className="underline hover:text-text-primary">
            Docs home
          </Link>{" "}
          ·{" "}
          <Link href="/plans" className="underline hover:text-text-primary">
            Plans
          </Link>
        </footer>
      </article>
    </div>
  );
}
