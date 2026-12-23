import { act, renderHook, waitFor } from "@testing-library/react";

import { apiFetch } from "@/lib/api";
import { useAdminQuery } from "@/lib/hooks/use-admin-query";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

// The pages cover the rest (tests/app/admin-main-request.test.tsx). A plain
// renderHook is safe here: the hook never reads an earlier visit's cache.
it("reload counts as a request: fetching again, with the old error gone", async () => {
  vi.mocked(apiFetch).mockRejectedValueOnce(new Error("backend down"));
  const { result } = renderHook(() => useAdminQuery<string>("/api/v1/admin/things"));
  await waitFor(() => expect(result.current.error).toBe("backend down"));
  expect(result.current.fetching).toBe(false);

  let respond = (_: string) => {};
  vi.mocked(apiFetch).mockImplementationOnce(
    () => new Promise((resolve) => (respond = resolve as typeof respond)),
  );
  act(() => void result.current.reload());
  await waitFor(() => expect(result.current.fetching).toBe(true));
  expect(result.current.error).toBe("");

  await act(async () => respond("fresh"));
  expect(result.current).toMatchObject({ data: "fresh", fetching: false, error: "" });

  // And a reload with data already on screen.
  vi.mocked(apiFetch).mockImplementationOnce(() => new Promise(() => {}));
  act(() => void result.current.reload());
  await waitFor(() => expect(result.current.fetching).toBe(true));
  expect(result.current.data).toBe("fresh");
});
