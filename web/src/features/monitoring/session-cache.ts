import { type QueryClient } from '@tanstack/react-query'

/**
 * Who may see cached monitoring data. The query client is app-wide and outlives the monitoring pages,
 * so these rules key everything off the signed-in user id (persisted next to the tenant choice) rather
 * than off component state that is lost when the provider unmounts.
 */
export const TENANT_STORAGE_KEY = 'aml-monitoring-tenant'
export const USER_STORAGE_KEY = 'aml-monitoring-user'

// Every query whose data belongs to one tenant.
export const TENANT_SCOPED_KEYS = [
  ['monitoring', 'alerts'],
  ['monitoring', 'cases'],
  ['monitoring', 'case'],
] as const

export type KeyValueStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>

/** The `me` query is keyed by user id, never by the access token. */
export function meQueryKey(userId: string | null) {
  return ['monitoring', 'me', userId] as const
}

function safe<T>(fn: () => T, fallback: T): T {
  try {
    return fn()
  } catch {
    return fallback // storage quota or privacy mode
  }
}

export function clearMonitoringCache(queryClient: QueryClient, storage: KeyValueStorage | null) {
  void queryClient.cancelQueries({ queryKey: ['monitoring'] })
  queryClient.removeQueries({ queryKey: ['monitoring'] })
  if (storage) {
    safe(() => storage.removeItem(TENANT_STORAGE_KEY), undefined)
    safe(() => storage.removeItem(USER_STORAGE_KEY), undefined)
  }
}

/**
 * Apply a session change. Clears every cached monitoring query and the stored tenant when the session
 * ended or belongs to someone other than the user the cache was filled for. Returns true when it cleared.
 */
export function applySessionUser(
  queryClient: QueryClient,
  storage: KeyValueStorage | null,
  nextUser: string | null
): boolean {
  const storedUser = storage ? safe(() => storage.getItem(USER_STORAGE_KEY), null) : null
  const storedTenant = storage ? safe(() => storage.getItem(TENANT_STORAGE_KEY), null) : null
  const cachedUsers = queryClient
    .getQueryCache()
    .findAll({ queryKey: ['monitoring', 'me'] })
    .map((q) => q.queryKey[2] ?? null)
    .filter((u) => u !== null) // the idle query of a page that waits for the session holds no data
  const hasMonitoringData =
    queryClient.getQueryCache().findAll({ queryKey: ['monitoring'] }).length > 0
  const otherUser =
    (storedUser !== null && storedUser !== nextUser) ||
    cachedUsers.some((u) => u !== nextUser)
  // Signed out: anything left behind goes, including a tenant choice stored without a user id.
  const shouldClear =
    nextUser === null
      ? hasMonitoringData || storedUser !== null || storedTenant !== null
      : otherUser
  if (shouldClear) {
    clearMonitoringCache(queryClient, storage)
  }
  if (storage && nextUser !== null) {
    safe(() => storage.setItem(USER_STORAGE_KEY, nextUser), undefined)
  }
  return shouldClear
}

/** Switching tenant drops every tenant-scoped query so no other tenant's data stays in memory. */
export function switchTenant(
  queryClient: QueryClient,
  storage: KeyValueStorage | null,
  currentTenant: string | null,
  nextTenant: string
) {
  if (nextTenant !== currentTenant) {
    for (const key of TENANT_SCOPED_KEYS) {
      void queryClient.cancelQueries({ queryKey: [...key] })
      queryClient.removeQueries({ queryKey: [...key] })
    }
  }
  if (storage) {
    safe(() => storage.setItem(TENANT_STORAGE_KEY, nextTenant), undefined)
  }
}

/** Sign out: local cleanup always runs, and a failed network sign-out never surfaces as a rejection. */
export async function signOutAndClear(
  remoteSignOut: (() => Promise<unknown>) | null,
  queryClient: QueryClient,
  storage: KeyValueStorage | null
): Promise<{ remoteError: unknown }> {
  let remoteError: unknown = null
  try {
    if (remoteSignOut) await remoteSignOut()
  } catch (err) {
    remoteError = err
  } finally {
    clearMonitoringCache(queryClient, storage)
  }
  return { remoteError }
}

/**
 * Supabase's `auth.signOut()` resolves with `{ error }` instead of rejecting when the server-side
 * sign-out fails. Wrap it so that error reaches `signOutAndClear` as a rejection (and is reported).
 */
export function rejectOnAuthError(
  signOut: () => Promise<{ error: unknown }>
): () => Promise<void> {
  return async () => {
    const { error } = await signOut()
    if (error) throw error
  }
}

/** A short, non-blocking message for a sign-out that only succeeded on this device. */
export function remoteSignOutWarning(remoteError: unknown): string | null {
  if (!remoteError) return null
  const detail =
    remoteError instanceof Error
      ? remoteError.message
      : typeof remoteError === 'object' && remoteError !== null && 'message' in remoteError
        ? String((remoteError as { message: unknown }).message)
        : String(remoteError)
  return `Signed out on this device, but the server sign-out failed${detail ? `: ${detail}` : ''}. Other sessions may stay signed in until they expire.`
}
