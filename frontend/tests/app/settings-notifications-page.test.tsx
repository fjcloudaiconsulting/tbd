import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import NotificationsPage from "@/app/settings/notifications/page";
import { apiFetch } from "@/lib/api";
import { useAuth } from "@/components/auth/AuthProvider";
import type { NotificationPreferences } from "@/lib/types";
import { serve } from "@/tests/utils/serve-api";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/components/auth/AuthProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/auth/AuthProvider")
  >("@/components/auth/AuthProvider");
  return {
    ...actual,
    useAuth: vi.fn(),
    AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/settings/notifications",
  useSearchParams: () => new URLSearchParams(),
}));

function makePrefs(
  overrides: Partial<NotificationPreferences> = {},
): NotificationPreferences {
  return {
    email_security: true,
    email_account: true,
    email_org_admin: true,
    email_org_activity: false,
    in_app_security: true,
    in_app_account: true,
    in_app_org_admin: true,
    in_app_org_activity: false,
    email_cc_statement: true,
    in_app_cc_statement: true,
    ...overrides,
  };
}

function mockAuth() {
  vi.mocked(useAuth).mockReturnValue({
    user: {
      id: 1,
      username: "alice",
      email: "alice@acme.io",
      role: "member",
      org_name: "Acme",
      is_superadmin: false,
    } as never,
    loading: false,
    billingUiEnabled: false,
    refreshMe: vi.fn().mockResolvedValue(undefined),
  } as never);
}

// The preference PUTs only: an unrelated request above the page must not
// shift these assertions.
const prefsPuts = () =>
  vi.mocked(apiFetch).mock.calls.filter(
    ([url, init]) =>
      url === "/api/v1/notifications/preferences" &&
      (init as { method?: string } | undefined)?.method === "PUT",
  );

beforeEach(() => {
  vi.mocked(apiFetch).mockReset();
  mockAuth();
});

describe("Notification preferences settings page", () => {
  it("renders the email toggles from the loaded preferences", async () => {
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    render(<NotificationsPage />);

    expect(
      await screen.findByRole("switch", { name: /account email notifications/i }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByRole("switch", {
        name: /organization activity email notifications/i,
      }),
    ).toHaveAttribute("aria-checked", "false");
    expect(apiFetch).toHaveBeenCalledWith("/api/v1/notifications/preferences");
  });

  it("keeps the security toggle on and disabled", async () => {
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    render(<NotificationsPage />);

    const security = await screen.findByRole("switch", {
      name: /security email notifications/i,
    });
    expect(security).toHaveAttribute("aria-checked", "true");
    expect(security).toBeDisabled();
  });

  it("clicking the locked security toggle is a no-op and never PUTs email_security: false", async () => {
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    render(<NotificationsPage />);

    const security = await screen.findByRole("switch", {
      name: /security email notifications/i,
    });
    expect(security).toHaveAttribute("aria-checked", "true");

    // The user tries to switch security off; the locked toggle must ignore it.
    fireEvent.click(security);
    expect(security).toHaveAttribute("aria-checked", "true");

    // Saving afterwards keeps email_security on; no PUT ever carries false.
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() =>
      expect(apiFetch).toHaveBeenLastCalledWith(
        "/api/v1/notifications/preferences",
        expect.objectContaining({ method: "PUT" }),
      ),
    );
    const [, opts] = prefsPuts().at(-1)!;
    const sent = JSON.parse((opts as { body: string }).body);
    expect(sent.email_security).toBe(true);

    // Belt and suspenders: no preference PUT anywhere carried email_security: false.
    for (const [, callOpts] of prefsPuts()) {
      const body = (callOpts as { body?: string } | undefined)?.body;
      if (body) expect(JSON.parse(body).email_security).not.toBe(false);
    }
  });

  it("toggles a category and PUTs the full preference shape", async () => {
    serve([
      { path: "/api/v1/notifications/preferences", body: makePrefs() },
      { path: "/api/v1/notifications/preferences", method: "PUT", body: makePrefs({ email_org_activity: true }) },
    ]);

    render(<NotificationsPage />);

    const orgActivity = await screen.findByRole("switch", {
      name: /organization activity email notifications/i,
    });
    fireEvent.click(orgActivity);
    expect(orgActivity).toHaveAttribute("aria-checked", "true");

    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() =>
      expect(apiFetch).toHaveBeenLastCalledWith(
        "/api/v1/notifications/preferences",
        expect.objectContaining({ method: "PUT" }),
      ),
    );
    const [, opts] = prefsPuts().at(-1)!;
    const sent = JSON.parse((opts as { body: string }).body);
    // In-app channel fields ride along untouched; only the email side changed.
    expect(sent).toMatchObject({
      email_org_activity: true,
      in_app_security: true,
      in_app_org_activity: false,
    });
    expect(
      await screen.findByText(/notification preferences saved/i),
    ).toBeInTheDocument();
  });

  it("renders the in-app toggles from the loaded preferences", async () => {
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    render(<NotificationsPage />);

    expect(
      await screen.findByRole("switch", {
        name: /account in-app notifications/i,
      }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByRole("switch", {
        name: /organization activity in-app notifications/i,
      }),
    ).toHaveAttribute("aria-checked", "false");
    // Both channels of all five categories are present.
    expect(screen.getAllByRole("switch")).toHaveLength(10);
  });

  it("shows the in-app security switch on and disabled even if the loaded value is false", async () => {
    // A stale persisted in_app_security=false must not render as a lying OFF —
    // the switch is hardcoded on (backend force-coerces the column).
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs({ in_app_security: false }) }]);
    render(<NotificationsPage />);

    const security = await screen.findByRole("switch", {
      name: /security in-app notifications/i,
    });
    expect(security).toHaveAttribute("aria-checked", "true");
    expect(security).toBeDisabled();
  });

  it("toggles an in-app category and PUTs the full preference shape", async () => {
    serve([
      { path: "/api/v1/notifications/preferences", body: makePrefs() },
      { path: "/api/v1/notifications/preferences", method: "PUT", body: makePrefs({ in_app_org_admin: false }) },
    ]);

    render(<NotificationsPage />);

    const orgAdminInApp = await screen.findByRole("switch", {
      name: /organization \(admin\) in-app notifications/i,
    });
    expect(orgAdminInApp).toHaveAttribute("aria-checked", "true");
    fireEvent.click(orgAdminInApp);
    expect(orgAdminInApp).toHaveAttribute("aria-checked", "false");

    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() =>
      expect(apiFetch).toHaveBeenLastCalledWith(
        "/api/v1/notifications/preferences",
        expect.objectContaining({ method: "PUT" }),
      ),
    );
    const [, opts] = prefsPuts().at(-1)!;
    const sent = JSON.parse((opts as { body: string }).body);
    // Only the toggled in-app field changed; the full eight-field shape is
    // otherwise identical to the loaded prefs.
    expect(sent).toEqual({
      ...makePrefs(),
      in_app_org_admin: false,
    });
  });

  it("renders the Credit card statements category with both toggles", async () => {
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    render(<NotificationsPage />);

    expect(
      await screen.findByText("Credit card statements"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("switch", {
        name: /credit card statements email notifications/i,
      }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByRole("switch", {
        name: /credit card statements in-app notifications/i,
      }),
    ).toHaveAttribute("aria-checked", "true");
  });

  it("shows an error when loading preferences fails", async () => {
    serve([
      { path: "/api/v1/notifications/preferences", body: new Error("nope") },
    ]);
    render(<NotificationsPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent(/nope/i);
  });

  // ── TBD-323 ────────────────────────────────────────────────────────────
  it("T10 fence: a channel switch's name is exact and survives a toggle on the same node; locked stays really disabled", async () => {
    // Kills: an action- or state-phrased name at this site (the regex queries
    // above would pass "Disable account email notifications").
    serve([{ path: "/api/v1/notifications/preferences", body: makePrefs() }]);
    render(<NotificationsPage />);
    const sw = await screen.findByRole("switch", { name: "Account email notifications" });
    expect(sw).toHaveAttribute("aria-checked", "true");
    fireEvent.click(sw);
    const after = screen.getByRole("switch", { name: "Account email notifications" });
    expect(after).toBe(sw);
    expect(after).toHaveAttribute("aria-checked", "false");
    expect(screen.getByRole("switch", { name: "Security email notifications" })).toBeDisabled();
  });

  it("T17b fence: while the page save is in flight, switches stay focusable but ignore clicks", async () => {
    // Kills: real `disabled` while saving (keyboard focus lost), and a toggle
    // accepted mid-save, which would show a state the in-flight PUT did not send.
    let resolvePut!: (v: unknown) => void;
    vi.mocked(apiFetch).mockImplementation((async (_p: unknown, init?: { method?: string }) => {
      if (init?.method === "PUT") return new Promise((r) => { resolvePut = r; });
      return makePrefs();
    }) as never);
    render(<NotificationsPage />);
    const sw = await screen.findByRole("switch", { name: "Account email notifications" });
    fireEvent.click(screen.getByRole("button", { name: /save changes/i }));
    await waitFor(() => expect(sw).toHaveAttribute("aria-disabled", "true"));
    expect(sw).not.toBeDisabled();
    fireEvent.click(sw);
    expect(sw).toHaveAttribute("aria-checked", "true");
    resolvePut(makePrefs());
    await waitFor(() => expect(sw).not.toHaveAttribute("aria-disabled"));
  });
});
