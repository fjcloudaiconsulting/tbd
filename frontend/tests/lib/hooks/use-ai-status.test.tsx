/**
 * AppShell mounts useAiStatus before the session is restored. Asking /ai/status without a token drew a 401 and a second
 * token refresh on every page load (found by e2e/smoke.spec.ts).
 */
import { apiFetch } from "@/lib/api";
import { useAiStatus } from "@/lib/hooks/use-ai-status";
import { renderHookWithSWR } from "@/tests/utils/render-with-swr";
import { waitFor } from "@testing-library/react";

// vitest.setup.ts stubs this hook out globally; this fence needs the real SWR call.
vi.unmock("@/lib/hooks/use-ai-status");
vi.mock("@/lib/api", () => ({ apiFetch: vi.fn() }));

let user: { id: number } | null;
vi.mock("@/components/auth/AuthProvider", () => ({ useAuth: () => ({ user }) }));

it("asks for the AI status only once the user is signed in", async () => {
  const status = { agent: { entitled: true } };
  vi.mocked(apiFetch).mockResolvedValue(status);
  user = null;

  const { result, rerender } = renderHookWithSWR(() => useAiStatus());
  expect(apiFetch).not.toHaveBeenCalled();
  expect(result.current).toBeUndefined();

  user = { id: 5 };
  rerender();
  await waitFor(() => expect(result.current).toEqual(status));
  expect(vi.mocked(apiFetch).mock.calls).toEqual([["/api/v1/ai/status"]]);
});
