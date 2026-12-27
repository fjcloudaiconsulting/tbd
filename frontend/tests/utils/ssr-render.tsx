import type { ReactElement } from "react";
import { act } from "react";
import { hydrateRoot, type Root } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { vi } from "vitest";

/**
 * TBD-265. Server-render a client component, then hydrate the same markup in
 * this jsdom under a different timezone and clock, so a render-time clock read
 * can be told apart from a deferred one.
 *
 * The server pass runs `renderToString` under `serverTz` (production Node is
 * UTC). Effects do not run during it. The hydration pass runs `hydrateRoot`
 * under `readerTz` inside `act`, so the mount effect flushes and the reader's
 * local date is observable; React reports hydration mismatches through
 * `onRecoverableError` and they are collected in `hydrationErrors`.
 *
 * Both passes see the same `instant`; only `process.env.TZ` changes, so the
 * two local dates disagree exactly as they do for a reader in another zone.
 * Only `Date` is faked — React's scheduler keeps real timers.
 *
 * During the server pass `window` is stubbed away via `vi.stubGlobal` (and
 * restored afterwards), so a `typeof window` branch takes the server path and
 * a wrong branch shows up as a hydration error. Other jsdom globals
 * (`document`, `navigator`, ...) still exist in that pass; do not rely on
 * them being absent to detect a server render.
 */
export type SplitClock = {
  /** IANA zone of the server pass (production Node runs UTC). */
  serverTz: string;
  /** IANA zone of the reading browser (the hydrating pass). */
  readerTz: string;
  /** ISO instant both passes see as "now". */
  instant: string;
};

export type HydratedResult = {
  /** Markup produced by `renderToString` under the server clock. */
  serverHtml: string;
  /** The live hydrated container, in the document until `unmount()`. */
  container: HTMLElement;
  /** Errors React reported as recoverable during hydration (mismatches). */
  hydrationErrors: unknown[];
  /** Unmount the hydrating root and remove the container. */
  unmount: () => Promise<void>;
};

export async function renderThenHydrate(
  ui: ReactElement,
  { serverTz, readerTz, instant }: SplitClock,
): Promise<HydratedResult> {
  const previousTz = process.env.TZ;
  // hydrateRoot + React.act require the act environment flag; RTL sets it for
  // render(), this helper does not go through RTL.
  const actHost = globalThis as typeof globalThis & {
    IS_REACT_ACT_ENVIRONMENT?: boolean;
  };
  const previousActEnv = actHost.IS_REACT_ACT_ENVIRONMENT;
  actHost.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(instant));
  const container = document.createElement("div");
  let root: Root | undefined;
  const hydrationErrors: unknown[] = [];
  try {
    process.env.TZ = serverTz;
    // Production Node has no `window`; hide jsdom's during the server pass so
    // `typeof window` branches take the server path.
    vi.stubGlobal("window", undefined);
    let serverHtml: string;
    try {
      serverHtml = renderToString(ui);
    } finally {
      vi.unstubAllGlobals();
    }
    process.env.TZ = readerTz;
    // serverHtml is this run's own renderToString output, not untrusted input.
    container.innerHTML = serverHtml;
    document.body.appendChild(container);
    await act(async () => {
      root = hydrateRoot(container, ui, {
        onRecoverableError: (error) => {
          hydrationErrors.push(error);
        },
      });
    });
    return {
      serverHtml,
      container,
      hydrationErrors,
      unmount: async () => {
        const prevActEnv = actHost.IS_REACT_ACT_ENVIRONMENT;
        actHost.IS_REACT_ACT_ENVIRONMENT = true;
        try {
          await act(async () => {
            root?.unmount();
          });
        } finally {
          actHost.IS_REACT_ACT_ENVIRONMENT = prevActEnv;
          container.remove();
        }
      },
    };
  } finally {
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
    vi.useRealTimers();
    actHost.IS_REACT_ACT_ENVIRONMENT = previousActEnv;
  }
}

/** Parse a server-rendered string into a detached node for DOM assertions. */
export function serverNode(serverHtml: string): HTMLElement {
  const host = document.createElement("div");
  host.innerHTML = serverHtml;
  return host;
}

/** Text content of a server-rendered string. */
export function serverText(serverHtml: string): string {
  return serverNode(serverHtml).textContent ?? "";
}
