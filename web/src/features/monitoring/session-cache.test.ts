import { QueryClient } from '@tanstack/react-query'
import { describe, expect, it } from 'vitest'
import {
  TENANT_STORAGE_KEY,
  USER_STORAGE_KEY,
  applySessionUser,
  meQueryKey,
  rejectOnAuthError,
  remoteSignOutWarning,
  signOutAndClear,
  switchTenant,
} from './session-cache'

function memoryStorage() {
  const data = new Map<string, string>()
  return {
    data,
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, v),
    removeItem: (k: string) => void data.delete(k),
  }
}

function seed(qc: QueryClient, user: string, tenant: string) {
  qc.setQueryData(meQueryKey(user), { user_id: user, memberships: [] })
  qc.setQueryData(['monitoring', 'alerts', tenant, 'open'], { pages: [] })
  qc.setQueryData(['monitoring', 'cases', tenant, 'all'], { pages: [] })
  qc.setQueryData(['monitoring', 'case', tenant, 'c1'], { case: {} })
}

const monitoringKeys = (qc: QueryClient) =>
  qc.getQueryCache().findAll({ queryKey: ['monitoring'] }).map((q) => q.queryKey)

describe('session cache rules', () => {
  it('never puts the access token in a query key', () => {
    expect(meQueryKey('user-1')).toEqual(['monitoring', 'me', 'user-1'])
  })

  it('switching tenant drops every tenant-scoped query and keeps the user', () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    seed(qc, 'u1', 'tA')
    switchTenant(qc, storage, 'tA', 'tB')
    expect(monitoringKeys(qc)).toEqual([meQueryKey('u1')])
    expect(storage.getItem(TENANT_STORAGE_KEY)).toBe('tB')
  })

  it('re-selecting the same tenant keeps its data', () => {
    const qc = new QueryClient()
    seed(qc, 'u1', 'tA')
    switchTenant(qc, memoryStorage(), 'tA', 'tA')
    expect(monitoringKeys(qc)).toHaveLength(4)
  })

  it('a session that ended clears everything, also after the provider was unmounted', () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    expect(applySessionUser(qc, storage, 'u1')).toBe(false)
    seed(qc, 'u1', 'tA')
    storage.setItem(TENANT_STORAGE_KEY, 'tA')
    // The provider unmounted (user left /monitoring); the session expired meanwhile; it remounts.
    expect(applySessionUser(qc, storage, null)).toBe(true)
    expect(monitoringKeys(qc)).toEqual([])
    expect(storage.getItem(TENANT_STORAGE_KEY)).toBeNull()
    expect(storage.getItem(USER_STORAGE_KEY)).toBeNull()
  })

  it('another user signing in on the same browser never sees the previous user data', () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    applySessionUser(qc, storage, 'u1')
    seed(qc, 'u1', 'tA')
    storage.setItem(TENANT_STORAGE_KEY, 'tA')
    expect(applySessionUser(qc, storage, 'u2')).toBe(true)
    expect(monitoringKeys(qc)).toEqual([])
    expect(storage.getItem(TENANT_STORAGE_KEY)).toBeNull()
    expect(storage.getItem(USER_STORAGE_KEY)).toBe('u2')
  })

  it('a cached me query of another user clears even without a stored user', () => {
    const qc = new QueryClient()
    seed(qc, 'u1', 'tA')
    expect(applySessionUser(qc, memoryStorage(), 'u2')).toBe(true)
    expect(monitoringKeys(qc)).toEqual([])
  })

  it('a token refresh for the same user keeps the cache', () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    applySessionUser(qc, storage, 'u1')
    seed(qc, 'u1', 'tA')
    expect(applySessionUser(qc, storage, 'u1')).toBe(false)
    expect(monitoringKeys(qc)).toHaveLength(4)
  })

  it('a reload keeps the tenant choice: the idle query without a user is not another user', () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    storage.setItem(USER_STORAGE_KEY, 'u1')
    storage.setItem(TENANT_STORAGE_KEY, 'tB')
    // Before the session is known the page mounts its `me` query for user null (disabled, no data).
    qc.getQueryCache().build(qc, { queryKey: meQueryKey(null) })
    expect(applySessionUser(qc, storage, 'u1')).toBe(false)
    expect(storage.getItem(TENANT_STORAGE_KEY)).toBe('tB')
  })

  it('sign-out cleans up locally even when the network sign-out fails, without rejecting', async () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    applySessionUser(qc, storage, 'u1')
    seed(qc, 'u1', 'tA')
    storage.setItem(TENANT_STORAGE_KEY, 'tA')
    const result = await signOutAndClear(() => Promise.reject(new Error('offline')), qc, storage)
    expect(result.remoteError).toBeInstanceOf(Error)
    expect(monitoringKeys(qc)).toEqual([])
    expect(storage.data.size).toBe(0)
  })

  it('a signed-out session clears a stored tenant even when no user id was stored', () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    storage.setItem(TENANT_STORAGE_KEY, 'tA')
    expect(applySessionUser(qc, storage, null)).toBe(true)
    expect(storage.data.size).toBe(0)
  })

  it('nothing stored and nothing cached: a signed-out session clears nothing', () => {
    expect(applySessionUser(new QueryClient(), memoryStorage(), null)).toBe(false)
  })

  it('a server sign-out that resolves with an error is reported, and local cleanup still runs', async () => {
    const qc = new QueryClient()
    const storage = memoryStorage()
    applySessionUser(qc, storage, 'u1')
    seed(qc, 'u1', 'tA')
    const serverError = { message: 'Auth session missing', status: 500 }
    const result = await signOutAndClear(
      rejectOnAuthError(() => Promise.resolve({ error: serverError })),
      qc,
      storage
    )
    expect(result.remoteError).toBe(serverError)
    expect(monitoringKeys(qc)).toEqual([])
    expect(storage.data.size).toBe(0)
    expect(remoteSignOutWarning(result.remoteError)).toContain('Auth session missing')
  })

  it('a successful server sign-out gives no warning', async () => {
    const result = await signOutAndClear(
      rejectOnAuthError(() => Promise.resolve({ error: null })),
      new QueryClient(),
      memoryStorage()
    )
    expect(result.remoteError).toBeNull()
    expect(remoteSignOutWarning(result.remoteError)).toBeNull()
    expect(remoteSignOutWarning(new Error('offline'))).toContain('offline')
  })
})
