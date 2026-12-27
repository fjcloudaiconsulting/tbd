import React from "react";
import ForecastPlansClient from "@/app/forecast-plans/ForecastPlansClient";
import { apiFetch } from "@/lib/api";
import type { BillingPeriod, ForecastPlan } from "@/lib/types";
import {
  renderThenHydrate,
  serverNode,
  serverText,
  type SplitClock,
} from "../utils/ssr-render";

// TBD-265: server-render + hydrate fences for the two clock decisions in
// ForecastPlansClient (deferred local date, and `isCurrentPeriod` staying
// outside the deferral). Each test names the wrong implementation it kills.

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/forecast-plans",
  useSearchParams: () => ({ get: () => null }),
}));
vi.mock("@/components/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="app-shell">{children}</div>
  ),
}));
vi.mock("@/components/auth/AuthProvider", () => ({
  useAuth: vi.fn(() => ({ user: { id: 1, role: "member", is_superadmin: false } })),
}));
vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, apiFetch: vi.fn() };
});

// Same instant, different local dates: UTC 2026-06-30 23:30 is 2026-07-01
// 11:30 in Auckland (UTC+12 in July). A test that let both passes use one zone
// would pass against the wrong implementations below.
const CLOCKS: SplitClock = {
  serverTz: "UTC",
  readerTz: "Pacific/Auckland",
  instant: "2026-06-30T23:30:00Z",
};

const FALLBACK_GUIDANCE = "Set up your financial plan for this billing period.";
const PAST_GUIDANCE =
  "Review how your plan compared to actual results for this closed period.";
const CURRENT_GUIDANCE =
  "Track your planned vs actual income and expenses for the current period.";

const api = vi.mocked(apiFetch) as unknown as ReturnType<typeof vi.fn>;

beforeEach(() => {
  api.mockReset();
  // Mount effects issue fetches; a promise that never settles keeps their
  // state updates from landing after act() has ended (no act warnings).
  api.mockImplementation(() => new Promise(() => {}));
});

function mount(periods: BillingPeriod[]) {
  return renderThenHydrate(
    <ForecastPlansClient
      initialPeriods={periods}
      initialCategories={[]}
      initialPlan={null as ForecastPlan | null}
    />,
    CLOCKS,
  );
}

// The "current" badge is its own leaf span with exactly that text; the
// guidance sentence also says "current period", so a substring check on the
// whole tree would not tell the badge apart.
function hasCurrentPill(root: ParentNode): boolean {
  return Array.from(root.querySelectorAll("span")).some(
    (el) => el.children.length === 0 && el.textContent === "current",
  );
}

describe("TBD-265 F1: server-rendered tree carries no clock-derived label", () => {
  // Upcoming for the UTC server's 30 Jun, current_by_calendar for the
  // Auckland reader's 1 Jul.
  const UPCOMING_ON_SERVER: BillingPeriod = {
    id: 1,
    start_date: "2026-07-01",
    end_date: "2026-07-31",
  };

  it("server HTML shows the no-clock fallback, never future", async () => {
    // Kills: reading `today` during render (useState initialiser or direct
    // todayISO()), which marks this period "future" on the UTC server pass.
    const r = await mount([UPCOMING_ON_SERVER]);
    try {
      const text = serverText(r.serverHtml);
      expect(text).toContain(FALLBACK_GUIDANCE);
      expect(text).not.toContain("future");
      expect(text).not.toContain(PAST_GUIDANCE);
      expect(r.hydrationErrors).toEqual([]);
    } finally {
      await r.unmount();
    }
  });
});

describe("TBD-265 F2: hydrated tree carries the reader's local date", () => {
  // current_by_calendar for the UTC server's 30 Jun, past for the Auckland
  // reader's 1 Jul.
  const JUST_CLOSED_FOR_READER: BillingPeriod = {
    id: 2,
    start_date: "2026-05-01",
    end_date: "2026-06-30",
  };

  it("the reader sees the reader's date (past), not the UTC server's date", async () => {
    // Kills: the effect reading the UTC date (toISOString().slice(0, 10)),
    // which reads 30 Jun and leaves the fallback guidance; also kills removing
    // the effect (today stays null) and any render-time clock read (server
    // and client first pass disagree, captured as a hydration error).
    const r = await mount([JUST_CLOSED_FOR_READER]);
    try {
      const before = serverText(r.serverHtml);
      expect(before).toContain(FALLBACK_GUIDANCE);
      expect(before).not.toContain(PAST_GUIDANCE);
      expect(r.hydrationErrors).toEqual([]);

      const hydrated = r.container.textContent ?? "";
      expect(hydrated).toContain(PAST_GUIDANCE);
      expect(hydrated).not.toContain(FALLBACK_GUIDANCE);
      expect(hydrated).not.toContain(CURRENT_GUIDANCE);
    } finally {
      await r.unmount();
    }
  });
});

describe("TBD-265 F3: isCurrentPeriod stays outside the deferral", () => {
  const OPEN_PERIOD: BillingPeriod = {
    id: 3,
    start_date: "2026-06-01",
    end_date: null,
  };

  it("server HTML already shows the current period and hides the Today button", async () => {
    // Kills: gating isCurrentPeriod behind `today` (selectedPeriod && today ?
    // isOpenPeriod(selectedPeriod) : false), and the subtler pill-only
    // `{isCurrentPeriod && today && (` on the badge. On the server pass today
    // is null, so the "current" pill (and, for the broader mutation, the
    // guidance) vanish and the Today button appears.
    const r = await mount([OPEN_PERIOD]);
    try {
      const beforeNode = serverNode(r.serverHtml);
      const before = beforeNode.textContent ?? "";
      expect(hasCurrentPill(beforeNode)).toBe(true);
      expect(before).toContain(CURRENT_GUIDANCE);
      expect(before).not.toContain("Today");
      expect(r.hydrationErrors).toEqual([]);

      const hydrated = r.container.textContent ?? "";
      expect(hasCurrentPill(r.container)).toBe(true);
      expect(hydrated).toContain(CURRENT_GUIDANCE);
      expect(hydrated).not.toContain("Today");
    } finally {
      await r.unmount();
    }
  });
});
