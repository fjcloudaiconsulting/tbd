"use client";

/**
 * SWR hook for the main request of an admin page. `path` is the full request
 * URL, or null while auth is unresolved or the permission is missing: a null
 * key makes no request.
 *
 * The cache key is new on every visit to a path, unlike the bare-path keys of
 * the reference-data hooks (`use-accounts` et al.). These pages clamp their
 * offset against `data.total`, and SWR hands out a cached response before it
 * revalidates: a total from an earlier visit would send the user back from a
 * page that exists by now. SWR tells functions in a key apart by identity, so
 * the loader is what makes the key new. The key is state, not a memo: React may
 * drop a memo, and that would refetch.
 *
 * `data` keeps the previous response while the next one loads. `fetching` is
 * true during every request, reloads included, and `error` is empty meanwhile.
 */
import { useState } from "react";
import useSWR from "swr";

import { apiFetch, extractErrorMessage } from "@/lib/api";

function newKey<T>(path: string | null) {
  return path === null ? null : ([path, () => apiFetch<T>(path)] as const);
}

export function useAdminQuery<T>(path: string | null) {
  const [key, setKey] = useState(() => newKey<T>(path));
  if ((key?.[0] ?? null) !== path) setKey(newKey<T>(path));

  const { data, error, isValidating, mutate } = useSWR(key, ([, load]) => load(), {
    keepPreviousData: true,
    revalidateOnFocus: false,
    revalidateOnReconnect: false,
    shouldRetryOnError: false,
  });
  return {
    data,
    fetching: isValidating,
    error: error && !isValidating ? extractErrorMessage(error, "Failed to load") : "",
    reload: () => mutate(),
  };
}
