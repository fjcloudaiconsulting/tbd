import type { MetadataRoute } from "next";
import { siteUrl } from "@/lib/site";

// Per-request: siteUrl comes from runtime env, so this must not be prerendered at build.
export const dynamic = "force-dynamic";

export default function robots(): MetadataRoute.Robots {
  return {
    rules: [
      {
        userAgent: "*",
        allow: ["/", "/login", "/register", "/privacy", "/terms", "/ai-terms", "/docs", "/docs/plans", "/features", "/compare", "/vs"],
        disallow: [
          "/dashboard",
          "/accounts",
          "/transactions",
          "/budgets",
          "/categories",
          "/forecast-plans",
          "/recurring",
          "/import",
          "/profile",
          "/settings",
          "/admin",
          "/system",
          "/setup",
          "/onboarding",
          "/accept-invite",
          "/forgot-password",
          "/verify-email",
          "/reset-password",
          "/mfa-verify",
          "/signup",
          "/auth",
          "/api",
        ],
      },
    ],
    // No `host` directive (TBD-596): it is non-standard and the sitemap
    // pointer below already advertises the canonical host.
    sitemap: `${siteUrl}/sitemap.xml`,
  };
}
