// TBD-592: /ai-terms publishes the version an org consents to. The backend twin
// (backend/tests/test_ai_terms_version_frontend_contract.py) pins the same fixture
// to the enforced default, so the published and enforced versions cannot drift.
import React from "react";
import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import AiTermsPage from "@/app/ai-terms/page";
import PrivacyPolicyPage from "@/app/privacy/page";
import { AI_TERMS_VERSION } from "@/lib/aiTerms";
import fixture from "./fixtures/ai-terms-version.json";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => "/ai-terms",
}));

describe("/ai-terms", () => {
  it("FENCE: the constant equals the shared fixture", () => {
    expect(AI_TERMS_VERSION).toBe(fixture.version);
  });

  it("renders the version and no em dash", () => {
    const t = render(<AiTermsPage />).container.textContent ?? "";
    expect(t).toContain(`Version ${fixture.version}`);
    expect(t).not.toMatch(/—/);
  });

  it.each([AiTermsPage, PrivacyPolicyPage])("explains who can confirm changes on %s", (Page) => {
    const text = render(<Page />).container.textContent?.replace(/\s+/g, " ");
    expect(text).toContain("its own proposal with the same token");
    expect(text).toContain("Change an existing budget amount");
    expect(text).toContain("also changes the type of its subcategories");
    expect(text).toContain("Automatic access never sets this rule");
    expect(text).toContain("pending transactions in the series that still have the old value");
    expect(text).toContain("if another account is already the default");
    expect(text).toContain("only you can confirm the proposal. Open The Better Decision in your browser");
    expect(text).toContain("change a transaction amount");
    expect(text).toContain("even with automatic access");
    expect(text).toContain("sign-in never get automatic access");
    expect(text).toContain("at most 10 minutes. It can expire sooner");
    expect(text).toContain("48 hours after the proposal was made");
  });

  it("covers budget and forecast plan suggestions (TBD-882)", () => {
    const t = render(<AiTermsPage />).container.textContent ?? "";
    expect(t).toMatch(/budget suggestions,\s+forecast plan suggestions,/);
  });

  it("names the own-key providers and no longer offers Ollama (TBD-584)", () => {
    // An editorial edit that narrows processing keeps the version (the fence above).
    const t = render(<AiTermsPage />).container.textContent ?? "";
    expect(t).toMatch(/OpenAI, Anthropic, or an OpenAI-compatible\s+service such as OpenRouter\)/);
    expect(t).not.toMatch(/ollama/i);
  });

  it("claims no DPA or SCCs, and states the AI exception to EU storage", () => {
    const t = render(<AiTermsPage />).container.textContent ?? "";
    expect(t).not.toMatch(/data processing agreement|Standard Contractual Clauses|\bDPA\b|\bSCCs?\b/);
    expect(t).toMatch(/may process it outside the EU, including in the\s+United States/);
  });
});
