import type { ReactElement, ReactNode } from "react";
import {
  act,
  render,
  renderHook,
  type RenderHookOptions,
  type RenderHookResult,
  type RenderOptions,
  type RenderResult,
} from "@testing-library/react";
import { SWRConfig, type Cache } from "swr";

/**
 * Renders `ui` inside a fresh-cache `<SWRConfig>` so each test gets an
 * isolated SWR cache. SWR's default cache is module-scoped, which would
 * let one test's resolved data leak into a later test that mounts the
 * same hook. A per-call `Map` isolates the cache, and `dedupingInterval: 0`
 * disables request coalescing so back-to-back renders in a single test each
 * issue their own fetch.
 *
 * The returned `rerender` is overridden to re-wrap in the SAME `<SWRConfig>`,
 * so call sites can do `rerender(<Foo … />)` without re-introducing an inline
 * wrapper. The cache Map is created once per call and reused across rerenders
 * (the provider is only read on mount; a fresh Map would silently reset SWR
 * state mid-test).
 *
 * This is the single shared replacement for the ~20 hand-rolled
 * `renderIsolated` / inline `<SWRConfig value={{ provider: () => new Map() }}>`
 * wrappers that used to be copy-pasted across the test suite.
 *
 * `options` are forwarded to Testing Library's `render` (e.g. `wrapper`,
 * `container`), so call sites that need extra render config keep working.
 *
 * `await settled()` waits, inside act(), until no request in this cache is in
 * flight. A synchronous test body needs it: otherwise the response lands after
 * the test ends, outside act(). Call it right after rendering to test the loaded
 * state, or last when the test is about the state before the data arrives. It
 * fails when a request stays pending for a second.
 */
export function renderWithSWR(
  ui: ReactElement,
  options?: RenderOptions,
): RenderResult & { settled: () => Promise<void> } {
  const cache = new Map<string, { isValidating?: boolean }>();
  const withSWR = (node: ReactNode) => (
    <SWRConfig value={{ provider: () => cache as Cache, dedupingInterval: 0 }}>
      {node}
    </SWRConfig>
  );
  const inFlight = () => [...cache].filter(([, s]) => s.isValidating).map(([key]) => key);
  const result = render(withSWR(ui), options);
  return {
    ...result,
    rerender: (node: ReactNode) => result.rerender(withSWR(node)),
    // A loop: the render a response causes can start the next request.
    settled: async () => {
      do {
        await act(() => vi.waitFor(() => expect(inFlight()).toEqual([]), { interval: 1 }));
      } while (inFlight().length > 0);
    },
  };
}

/**
 * The `renderHook` counterpart of `renderWithSWR`: same per-call cache Map and
 * `dedupingInterval: 0`, reused across the renderHook's rerenders.
 */
export function renderHookWithSWR<Result, Props>(
  callback: (initialProps: Props) => Result,
  options?: RenderHookOptions<Props>,
): RenderHookResult<Result, Props> {
  const cache = new Map();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <SWRConfig value={{ provider: () => cache, dedupingInterval: 0 }}>
      {children}
    </SWRConfig>
  );
  return renderHook(callback, { ...options, wrapper });
}

export { screen, waitFor, fireEvent, act, within } from "@testing-library/react";
