import { vi } from "vitest";

import { apiFetch } from "@/lib/api";

/**
 * Path- and METHOD-addressable `apiFetch` mock.
 *
 * Replaces ordered `mockResolvedValueOnce` queues, which are consumed in call
 * order regardless of arguments: any new fetch above a component under test
 * shifts every later response by one and fails an assertion that points at the
 * wrong file entirely.
 *
 * - Each call is routed by `path` prefix and `init?.method` (default `GET`), so
 *   an unrelated fetch on another route cannot consume this route's reply.
 * - An unmatched route THROWS rather than returning a default, so a missing
 *   route stays as loud as the queue made it and names the method + URL. A
 *   catch-all `Promise.resolve([])` would make every un-mocked endpoint fail
 *   open.
 * - `body` answers every call to the route. `sequence` answers successive
 *   calls in order, for retry paths that hit the same method + path more than
 *   once; it throws once exhausted so an extra call is visible. An `Error`
 *   entry (in `body` or `sequence`) rejects the call.
 * - Route order matters for overlapping paths: put the more specific prefix
 *   first.
 */
export type ServeRoute =
  | { path: string; method?: string; body: unknown }
  | { path: string; method?: string; sequence: unknown[] };

export function serve(routes: ServeRoute[]): void {
  const cursors = routes.map(() => 0);
  vi.mocked(apiFetch).mockImplementation(
    (async (path: unknown, init?: { method?: string }) => {
      const url = String(path);
      const method = init?.method ?? "GET";
      for (let i = 0; i < routes.length; i += 1) {
        const route = routes[i];
        if (!url.startsWith(route.path) || (route.method ?? "GET") !== method) continue;
        if ("sequence" in route) {
          const index = cursors[i];
          cursors[i] += 1;
          if (index >= route.sequence.length) {
            throw new Error(
              `serve: ${method} ${url} was called ${index + 1} times, but only ${route.sequence.length} replies were queued`,
            );
          }
          const reply = route.sequence[index];
          if (reply instanceof Error) throw reply;
          return reply as never;
        }
        if (route.body instanceof Error) throw route.body;
        return route.body as never;
      }
      throw new Error(`unmocked ${method} ${url}`);
    }) as never,
  );
}
