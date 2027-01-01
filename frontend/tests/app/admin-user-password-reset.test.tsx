import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import AdminUserDetailPage from "@/app/admin/users/[user_id]/page";
import { ApiResponseError, apiFetch } from "@/lib/api";
import { useAuth } from "@/components/auth/AuthProvider";

// TBD-191 fences for the admin password-reset trigger UI on
// /admin/users/[user_id]. Follows tests/app/admin-user-email-recovery.test.tsx.
//
// ⚠ Every control is queried with getByRole(role, { name }) and never with
// getByLabelText: getByLabelText also matches the wrapping <label> element,
// so it passes against a field that has no accessible name at all and
// therefore cannot fence one.

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<typeof import("@/components/auth/AuthProvider")>(
    "@/components/auth/AuthProvider",
  );
  return {
    ...actual,
    useAuth: vi.fn(),
    AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  };
});

const replaceMock = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: replaceMock }),
  usePathname: () => "/admin/users/42",
  useParams: () => ({ user_id: "42" }),
}));

const SUPERADMIN = {
  id: 1,
  username: "root",
  email: "root@platform.io",
  first_name: null,
  last_name: null,
  phone: null,
  avatar_url: null,
  email_verified: true,
  role: "owner",
  org_id: 1,
  org_name: "Platform",
  billing_cycle_day: 1,
  is_superadmin: true,
  is_active: true,
  mfa_enabled: false,
};

// A verified, active, non-superadmin target: the only state the endpoint
// actually serves.
const TARGET = {
  id: 42,
  email: "ada@acme.io",
  username: "ada",
  display_name: "Ada Lovelace",
  is_superadmin: false,
  is_active: true,
  email_verified: true,
  pending_email: null as string | null,
  mfa_enabled: false,
  password_set: true,
  password_changed_at: null,
  sessions_invalidated_at: null,
  onboarded_at: null,
  created_at: "2026-04-15T10:00:00",
  phone: null,
  orgs: [{ org_id: 10, name: "Acme Co", role: "owner" }],
  recent_audit_events: [],
};

type Detail = typeof TARGET;

describe("TBD-191 admin password reset UI", () => {
  const apiFetchMock = vi.mocked(apiFetch);
  const useAuthMock = vi.mocked(useAuth);

  let served: Detail;
  let posted: unknown[];

  function serveApi() {
    apiFetchMock.mockImplementation((async (
      path: string,
      options?: { method?: string; body?: string },
    ) => {
      const method = (options?.method ?? "GET").toUpperCase();
      if (method === "GET") return served;
      if (method === "POST" && path.endsWith("/password-reset")) {
        posted.push(JSON.parse(options?.body ?? "{}"));
        return { user_id: 42, email: served.email };
      }
      throw new Error(`unexpected call ${method} ${path}`);
    }) as never);
  }

  function signIn(user: Record<string, unknown>) {
    useAuthMock.mockReturnValue({
      user: user as never,
      loading: false,
      needsSetup: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      refreshMe: vi.fn(),
    });
  }

  beforeEach(() => {
    apiFetchMock.mockReset();
    replaceMock.mockReset();
    served = { ...TARGET };
    posted = [];
    signIn(SUPERADMIN);
    serveApi();
  });

  async function openModal() {
    const trigger = await screen.findByRole("button", {
      name: /send password reset/i,
    });
    trigger.focus();
    fireEvent.click(trigger);
    return { trigger, dialog: await screen.findByRole("dialog") };
  }

  it("the button is absent when the actor lacks users.reset_credentials", async () => {
    signIn({
      ...SUPERADMIN,
      is_superadmin: false,
      permissions: ["users.view"],
    });

    render(<AdminUserDetailPage />);

    await screen.findByRole("heading", { name: "Ada Lovelace" });
    expect(
      screen.queryByRole("button", { name: /send password reset/i }),
    ).not.toBeInTheDocument();
  });

  it("the button is enabled on a verified active non-superadmin target", async () => {
    render(<AdminUserDetailPage />);

    const trigger = await screen.findByRole("button", {
      name: /send password reset/i,
    });
    expect(trigger).toBeEnabled();
  });

  it("the button is disabled with a visible reason on a superadmin / inactive / unverified target", async () => {
    for (const [patch, pattern] of [
      [{ is_superadmin: true }, /superadmin/i],
      [{ is_active: false }, /inactive|reactivate/i],
      [{ email_verified: false }, /not verified/i],
    ] as const) {
      served = { ...TARGET, ...patch };
      const view = render(<AdminUserDetailPage />);
      const trigger = await screen.findByRole("button", {
        name: /send password reset/i,
      });
      expect(trigger).toBeDisabled();
      expect(
        screen.getByTestId("password-reset-blocked-reason"),
      ).toHaveTextContent(pattern);
      view.unmount();
    }
  });

  it("the modal shows the destination address and says the operator never sees the link", async () => {
    render(<AdminUserDetailPage />);
    const { dialog } = await openModal();

    expect(dialog).toHaveTextContent("ada@acme.io");
    expect(dialog).toHaveTextContent(/never see the link/i);
  });

  it("submit is gated until the reason is at least 4 characters, then posts it trimmed", async () => {
    render(<AdminUserDetailPage />);
    const { trigger, dialog } = await openModal();

    const submit = within(dialog).getByRole("button", {
      name: /send reset link/i,
    });
    const reason = within(dialog).getByRole("textbox", { name: /^reason$/i });

    expect(submit).toBeDisabled();

    fireEvent.change(reason, { target: { value: "abc" } });
    expect(submit).toBeDisabled();
    expect(within(dialog).getByTestId("submit-blocked-reason")).toHaveTextContent(
      /at least 4 characters/i,
    );

    fireEvent.change(reason, { target: { value: "  lost access  " } });
    await waitFor(() => expect(submit).toBeEnabled());

    fireEvent.click(submit);
    await waitFor(() => {
      expect(posted).toEqual([{ reason: "lost access" }]);
    });
    await within(dialog).findByText(/reset link sent to/i);
    expect(dialog).toHaveTextContent("ada@acme.io");

    // The trap stays engaged on the success view: focus lands on Done,
    // Tab cannot leave the dialog, and focus returns to the trigger only
    // when the modal actually closes.
    const done = within(dialog).getByRole("button", { name: /done/i });
    expect(document.activeElement).toBe(done);
    fireEvent.keyDown(document, { key: "Tab" });
    expect(dialog.contains(document.activeElement)).toBe(true);

    fireEvent.click(done);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(document.activeElement).toBe(trigger);
  });

  it("a refusal code is mapped to a plain message and the modal stays open", async () => {
    apiFetchMock.mockImplementation((async (
      path: string,
      options?: { method?: string },
    ) => {
      const method = (options?.method ?? "GET").toUpperCase();
      if (method === "GET") return served;
      throw new ApiResponseError(
        409,
        "This account's email is not verified",
        "email_not_verified",
      );
    }) as never);

    render(<AdminUserDetailPage />);
    const { dialog } = await openModal();

    fireEvent.change(
      within(dialog).getByRole("textbox", { name: /^reason$/i }),
      { target: { value: "lost access" } },
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: /send reset link/i }),
    );

    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(/email is not verified/i);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
