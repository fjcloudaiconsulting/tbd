import { act, renderHook, waitFor } from "@testing-library/react";

import { useAdminQuery } from "@/lib/hooks/use-admin-query";
import { serve } from "@/tests/utils/serve-api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

// The pages cover the rest (tests/app/admin-main-request.test.tsx). A plain
// renderHook is safe here: the hook never reads an earlier visit's cache.
it("reload counts as a request: fetching again, with the old error gone", async () => {
  let respond!: (value: string) => void;
  const fresh = new Promise<string>((resolve) => {
    respond = resolve;
  });
  serve([
    {
      path: "/api/v1/admin/things",
      sequence: [new Error("backend down"), fresh, new Promise(() => {})],
    },
  ]);
  const { result } = renderHook(() => useAdminQuery<string>("/api/v1/admin/things"));
  await waitFor(() => expect(result.current.error).toBe("backend down"));
  expect(result.current.fetching).toBe(false);

  act(() => void result.current.reload());
  await waitFor(() => expect(result.current.fetching).toBe(true));
  expect(result.current.error).toBe("");

  await act(async () => respond("fresh"));
  expect(result.current).toMatchObject({ data: "fresh", fetching: false, error: "" });

  // And a reload with data already on screen.
  act(() => void result.current.reload());
  await waitFor(() => expect(result.current.fetching).toBe(true));
  expect(result.current.data).toBe("fresh");
});
