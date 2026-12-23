/**
 * What the main fetch of the six admin pages must keep doing on SWR
 * (`useAdminQuery`): the auth gate, "Loading" on every request, the error
 * banner, and no request the user did not ask for.
 */
import type { ComponentType } from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";

import AdminAnalyticsPage from "@/app/admin/analytics/page";
import AdminAuditPage from "@/app/admin/audit/page";
import AdminOrgsPage from "@/app/admin/orgs/page";
import AdminRolesPage from "@/app/admin/roles/page";
import AdminSubscriptionsPage from "@/app/admin/subscriptions/page";
import AdminUsersPage from "@/app/admin/users/page";
import { useAuth } from "@/components/auth/AuthProvider";
import { apiFetch } from "@/lib/api";
import { renderWithSWR } from "@/tests/utils/render-with-swr";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock("@/components/auth/AuthProvider", () => ({ useAuth: vi.fn() }));

vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

const router = { push: vi.fn(), replace: vi.fn() };
const searchParams = new URLSearchParams();
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin",
  useSearchParams: () => searchParams,
}));

type PageCase = {
  name: string;
  Page: ComponentType;
  path: string;
  permission: string;
};

const LISTS: (PageCase & { header: RegExp; empty: RegExp })[] = [
  {
    name: "users",
    Page: AdminUsersPage,
    path: "/api/v1/admin/users?",
    permission: "users.view",
    header: /^Username/,
    empty: /No users match/,
  },
  {
    name: "orgs",
    Page: AdminOrgsPage,
    path: "/api/v1/admin/orgs?",
    permission: "orgs.view",
    header: /^Name/,
    empty: /No organizations match/,
  },
  {
    name: "roles",
    Page: AdminRolesPage,
    path: "/api/v1/admin/roles?",
    permission: "roles.manage",
    header: /^Slug/,
    empty: /No roles defined/,
  },
  {
    name: "subscriptions",
    Page: AdminSubscriptionsPage,
    path: "/api/v1/admin/subscriptions?",
    permission: "subscriptions.view",
    header: /^Organization/,
    empty: /No subscriptions match/,
  },
  {
    name: "audit",
    Page: AdminAuditPage,
    path: "/api/v1/admin/audit?",
    permission: "audit.view",
    header: /^Event type/,
    empty: /No audit events match/,
  },
];

const PAGES: PageCase[] = [
  ...LISTS,
  {
    name: "analytics",
    Page: AdminAnalyticsPage,
    path: "/api/v1/admin/analytics?",
    permission: "analytics.view",
  },
];

/** No rows, but enough of them elsewhere for the pagination to show. */
const EMPTY_PAGE = { items: [], total: 200, limit: 25, offset: 0 };

const apiFetchMock = vi.mocked(apiFetch);
const never = () => new Promise<never>(() => {});

/** Answers the page's main request with `main`, and its side requests with nothing. */
function serveMain(path: string, main: () => Promise<unknown>) {
  apiFetchMock.mockImplementation(((url: string) => {
    if (url.startsWith(path)) return main();
    if (url === "/api/v1/admin/permissions") {
      return Promise.resolve({ namespaces: {}, keys: [] });
    }
    if (url === "/api/v1/admin/orgs?limit=200") {
      return Promise.resolve({ items: [], total: 0 });
    }
    return Promise.reject(new Error(`unmocked ${url}`));
  }) as never);
}

function mainCalls(path: string) {
  return apiFetchMock.mock.calls.filter(([url]) => url.startsWith(path)).length;
}

function signIn(state: { user: object | null; loading: boolean }) {
  vi.mocked(useAuth).mockReturnValue(state as never);
}

beforeEach(() => {
  apiFetchMock.mockReset();
});

describe.each(PAGES)("admin $name: main request", ({ Page, path, permission }) => {
  const allowed = { id: 1, is_superadmin: false, permissions: [permission] };

  it("waits for auth to resolve", async () => {
    serveMain(path, never);
    signIn({ user: allowed, loading: true });
    const { rerender } = renderWithSWR(<Page />);
    await act(async () => {});
    expect(apiFetchMock).not.toHaveBeenCalled();

    signIn({ user: allowed, loading: false });
    rerender(<Page />);
    await waitFor(() => expect(mainCalls(path)).toBe(1));
  });

  it.each([
    ["signed out", null],
    ["signed in without the permission", { id: 1, is_superadmin: false, permissions: [] }],
  ])("is not made when %s", async (_state, user) => {
    serveMain(path, never);
    signIn({ user, loading: false });
    renderWithSWR(<Page />);
    await act(async () => {});
    expect(apiFetchMock).not.toHaveBeenCalled();
  });

  it("shows its error and is not repeated by a timer, focus or reconnect", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      serveMain(path, () => Promise.reject(new Error("backend down")));
      signIn({ user: allowed, loading: false });
      renderWithSWR(<Page />);
      expect(await screen.findByRole("alert")).toHaveTextContent("backend down");
      expect(screen.queryByText(/^Loading/)).toBeNull();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
        window.dispatchEvent(new Event("focus"));
        window.dispatchEvent(new Event("online"));
        await vi.advanceTimersByTimeAsync(1_000);
      });
      expect(mainCalls(path)).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe.each(LISTS)("admin $name: list states", ({ Page, path, permission, header, empty }) => {
  beforeEach(() => {
    signIn({
      user: { id: 1, is_superadmin: false, permissions: [permission] },
      loading: false,
    });
  });

  const sort = () => fireEvent.click(screen.getByRole("button", { name: header }));

  it("shows Loading on every request, also for a sort seen before, and keeps the pagination", async () => {
    serveMain(path, async () => EMPTY_PAGE);
    renderWithSWR(<Page />);
    await screen.findByText(empty);

    // Two sorts, then back to the first one: a URL that was already loaded.
    sort();
    await screen.findByText(empty);
    sort();
    await screen.findByText(empty);
    serveMain(path, never);
    sort();

    expect(screen.getByText(/^Loading/)).toBeInTheDocument();
    expect(screen.queryByText(empty)).toBeNull();
    expect(screen.getByRole("button", { name: /next page/i })).toBeInTheDocument();
  });

  it("clears the error once a new request starts", async () => {
    serveMain(path, () => Promise.reject(new Error("backend down")));
    renderWithSWR(<Page />);
    await screen.findByRole("alert");

    serveMain(path, async () => EMPTY_PAGE);
    sort();
    await screen.findByText(empty);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
