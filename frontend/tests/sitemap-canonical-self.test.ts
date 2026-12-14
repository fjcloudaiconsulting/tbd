import { describe, it, expect } from "vitest";
import type { Metadata } from "next";
import sitemap from "@/app/sitemap";
import { apexUrl, siteUrl } from "@/lib/site";

import { metadata as registerMetadata } from "@/app/register/page";

// Drift fence (TBD-596): every URL in the app-host sitemap must be
// self-canonical on the app host. A page that canonicalises to the apex
// (apexCanonical) belongs in the apex sitemap, not here. Adding a path to
// sitemap.ts without registering its metadata below fails the build.
const pageMetadata: Record<string, Metadata> = {
  "/register": registerMetadata,
};

describe("app-host sitemap entries are self-canonical", () => {
  const paths = sitemap().map((entry) => new URL(entry.url).pathname);

  it.each(paths)("%s has page metadata registered in this test", (path) => {
    expect(pageMetadata).toHaveProperty([path]);
  });

  it.each(paths)("%s canonical is the app host, not the apex", (path) => {
    const canonical = String(pageMetadata[path]?.alternates?.canonical);
    expect([path, `${siteUrl}${path}`]).toContain(canonical);
    expect(canonical.startsWith(apexUrl)).toBe(false);
  });
});
