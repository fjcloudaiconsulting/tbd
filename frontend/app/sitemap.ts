import type { MetadataRoute } from "next";
import { siteUrl } from "@/lib/site";

// Per-request: siteUrl comes from runtime env, so this must not be prerendered at build.
export const dynamic = "force-dynamic";

// App-host sitemap (TBD-596): list only URLs that are self-canonical on the
// app host. Everything else is deliberately absent:
//   - /login: noindex (see app/login/page.tsx).
//   - /: redirects to /login.
//   - /privacy, /terms, /ai-terms, /features, /compare, /vs/*, /docs,
//     /docs/plans: canonicalise to the apex via apexCanonical, so the apex
//     sitemap (scripts/build-apex.sh) owns them.
// Adding a path here requires a self-canonical (tests/sitemap-canonical-self.test.ts).
export default function sitemap(): MetadataRoute.Sitemap {
  const lastModified = new Date();

  return [
    {
      url: `${siteUrl}/register`,
      lastModified,
      changeFrequency: "monthly",
      priority: 0.9,
    },
  ];
}
