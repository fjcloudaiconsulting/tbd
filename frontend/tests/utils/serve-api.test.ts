import { apiFetch } from "@/lib/api";

import { serve } from "./serve-api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

const call = apiFetch as unknown as (path: string, init?: { method?: string }) => Promise<unknown>;

describe("serve", () => {
  beforeEach(() => {
    vi.mocked(apiFetch).mockReset();
  });

  it("routes by path prefix and leaves an unmatched path throwing, not defaulting", async () => {
    serve([{ path: "/api/v1/accounts", body: [{ id: 1 }] }]);

    await expect(call("/api/v1/accounts?page=2")).resolves.toEqual([{ id: 1 }]);
    await expect(call("/api/v1/categories")).rejects.toThrow(
      "unmocked GET /api/v1/categories",
    );
  });

  it("distinguishes GET from POST on the same path", async () => {
    serve([
      { path: "/api/v1/settings/ai-providers/consent", body: { has_consent: false } },
      {
        path: "/api/v1/settings/ai-providers/consent",
        method: "POST",
        body: { has_consent: true },
      },
    ]);

    await expect(call("/api/v1/settings/ai-providers/consent")).resolves.toEqual({
      has_consent: false,
    });
    await expect(
      call("/api/v1/settings/ai-providers/consent", { method: "POST" }),
    ).resolves.toEqual({ has_consent: true });
  });

  it("rejects when the matched reply is an Error", async () => {
    const failure = new Error("network down");
    serve([{ path: "/api/v1/import/confirm", method: "POST", body: failure }]);

    await expect(call("/api/v1/import/confirm", { method: "POST" })).rejects.toBe(failure);
  });

  it("serves a sequence in order and throws once exhausted", async () => {
    const timeout = new Error("timed out");
    serve([
      {
        path: "/api/v1/auth/refresh",
        method: "POST",
        sequence: [timeout, { access_token: "restored-token" }],
      },
    ]);

    await expect(call("/api/v1/auth/refresh", { method: "POST" })).rejects.toBe(timeout);
    await expect(call("/api/v1/auth/refresh", { method: "POST" })).resolves.toEqual({
      access_token: "restored-token",
    });
    await expect(call("/api/v1/auth/refresh", { method: "POST" })).rejects.toThrow(
      "called 3 times, but only 2 replies were queued",
    );
  });
});
