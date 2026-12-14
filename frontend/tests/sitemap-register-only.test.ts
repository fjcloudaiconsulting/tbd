import { describe, it, expect } from "vitest";
import sitemap from "@/app/sitemap";
import robots from "@/app/robots";

const paths = () => sitemap().map((entry) => new URL(entry.url).pathname);

describe("app-host sitemap.ts (TBD-596)", () => {
  it("lists /register", () => {
    expect(paths()).toContain("/register");
  });

  it("omits /login (noindex, see app/login/page.tsx)", () => {
    expect(paths()).not.toContain("/login");
  });

  it("lists only /register: the rest canonicalise to the apex or redirect", () => {
    expect(paths()).toEqual(["/register"]);
  });
});

describe("app-host robots.ts (TBD-596)", () => {
  it("emits the sitemap pointer and no host directive", () => {
    const r = robots();
    expect(r.sitemap).toMatch(/\/sitemap\.xml$/);
    expect(r).not.toHaveProperty("host");
  });
});
