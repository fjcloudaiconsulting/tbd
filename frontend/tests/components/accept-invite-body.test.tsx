import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import AcceptInviteBody from "@/components/auth/AcceptInviteBody";
import { ApiResponseError, apiFetch, signInWithAccessToken } from "@/lib/api";
import { useAuth } from "@/components/auth/AuthProvider";
import { serve } from "@/tests/utils/serve-api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn(), setAccessToken: vi.fn(), signInWithAccessToken: vi.fn() };
});

vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<typeof import("@/components/auth/AuthProvider")>(
    "@/components/auth/AuthProvider",
  );
  return { ...actual, useAuth: vi.fn() };
});

const pushMock = vi.fn();
// Reads the live URL, as Next.js does: once the page strips ?token= from the
// address bar (FE-03), useSearchParams no longer returns it.
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

const PREVIEW = "/api/v1/orgs/invitations/preview";
const ACCEPT = "/api/v1/orgs/invitations/accept";

describe("AcceptInviteBody", () => {
  const apiFetchMock = vi.mocked(apiFetch);
  const setAccessTokenMock = vi.mocked(signInWithAccessToken);
  const useAuthMock = vi.mocked(useAuth);
  const refreshMeMock = vi.fn();

  // The accept POST only: an unrelated POST from an effect on `submitting`
  // must not shift the body assertion.
  const acceptPosts = () =>
    apiFetchMock.mock.calls.filter(
      ([url, init]) =>
        url === ACCEPT &&
        (init as { method?: string } | undefined)?.method === "POST",
    );

  beforeEach(() => {
    apiFetchMock.mockReset();
    setAccessTokenMock.mockReset();
    refreshMeMock.mockReset();
    pushMock.mockReset();
    window.history.replaceState(null, "", "/accept-invite?token=valid-token");
    useAuthMock.mockReturnValue({
      user: null,
      loading: false,
      needsSetup: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      refreshMe: refreshMeMock,
    });
  });

  it("loads the preview, submits the accept request, and routes to /dashboard", async () => {
    serve([
      {
        path: PREVIEW,
        method: "POST",
        body: {
          org_name: "Acme",
          email: "newbie@acme.io",
          role: "member",
          is_reactivation: false,
        },
      },
      { path: ACCEPT, method: "POST", body: { access_token: "fresh-jwt" } },
    ]);

    render(<AcceptInviteBody />);

    await screen.findByText(/Acme/);
    fireEvent.change(screen.getByLabelText(/Username/i), {
      target: { value: "newbie" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "strong-pw-1234" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Accept/i }));

    await waitFor(() => {
      const calls = acceptPosts();
      expect(calls).toHaveLength(1);
      expect(calls[0]).toEqual([
        ACCEPT,
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            token: "valid-token",
            username: "newbie",
            password: "strong-pw-1234",
          }),
        }),
      ]);
    });
    await waitFor(() => {
      expect(setAccessTokenMock).toHaveBeenCalledWith("fresh-jwt");
      expect(pushMock).toHaveBeenCalledWith("/dashboard");
    });
  });

  it("drops the invite token from the address bar before the preview request (FE-03)", async () => {
    let urlAtPreview = "";
    serve([
      {
        path: PREVIEW,
        method: "POST",
        get body() {
          urlAtPreview = window.location.href;
          return {
            org_name: "Acme",
            email: "newbie@acme.io",
            role: "member",
            is_reactivation: false,
          };
        },
      },
    ]);

    render(<AcceptInviteBody />);

    await screen.findByText(/Acme/);
    // TBD-738: the token travels in the POST body, never in the request URL.
    expect(apiFetchMock).toHaveBeenCalledWith(PREVIEW, {
      method: "POST",
      body: JSON.stringify({ token: "valid-token" }),
    });
    for (const [url] of apiFetchMock.mock.calls) {
      expect(String(url)).not.toContain("valid-token");
    }
    expect(urlAtPreview).not.toContain("valid-token");
    expect(window.location.pathname).toBe("/accept-invite");
    expect(window.location.search).toBe("");
  });

  it("shows the unavailable message when preview returns 410", async () => {
    serve([
      {
        path: PREVIEW,
        method: "POST",
        body: new ApiResponseError(
          410, "This invitation is no longer available.",
          "invitation_unavailable",
        ),
      },
    ]);
    render(<AcceptInviteBody />);
    await screen.findByText(/no longer available/i);
    expect(
      screen.queryByRole("button", { name: /Accept/i }),
    ).toBeNull();
  });

  it("locks the username field and uses the existing username on reactivation", async () => {
    serve([
      {
        path: PREVIEW,
        method: "POST",
        body: {
          org_name: "Acme",
          email: "rejoiner@acme.io",
          role: "admin",
          is_reactivation: true,
          existing_username: "rejoiner",
        },
      },
      { path: ACCEPT, method: "POST", body: { access_token: "tok" } },
    ]);

    render(<AcceptInviteBody />);

    const usernameInput = await screen.findByLabelText<HTMLInputElement>(/Username/i);
    expect(usernameInput.value).toBe("rejoiner");
    expect(usernameInput.readOnly).toBe(true);

    fireEvent.change(screen.getByLabelText(/New password/i), {
      target: { value: "brand-new-pw-1234" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Rejoin/i }));

    await waitFor(() => {
      const calls = acceptPosts();
      expect(calls).toHaveLength(1);
      expect(calls[0]).toEqual([
        ACCEPT,
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            token: "valid-token",
            username: "rejoiner",
            password: "brand-new-pw-1234",
          }),
        }),
      ]);
    });
  });
});
