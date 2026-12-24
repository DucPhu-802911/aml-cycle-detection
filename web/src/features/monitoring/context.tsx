import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type Session } from '@supabase/supabase-js'
import { toast } from 'sonner'
import {
  createMonitoringClient,
  shouldRetryMonitoringQuery,
} from '@/lib/monitoring-api'
import { getSupabaseClient, isMonitoringAuthConfigured } from '@/lib/supabase'
import {
  type KeyValueStorage,
  TENANT_STORAGE_KEY,
  applySessionUser,
  meQueryKey,
  rejectOnAuthError,
  remoteSignOutWarning,
  signOutAndClear,
  switchTenant,
} from './session-cache'
import {
  MonitoringContext,
  type MonitoringContextValue,
} from './use-monitoring'

function localStore(): KeyValueStorage | null {
  try {
    return window.localStorage
  } catch {
    return null
  }
}

function readStoredTenant(): string | null {
  try {
    return localStore()?.getItem(TENANT_STORAGE_KEY) ?? null
  } catch {
    return null
  }
}

export function MonitoringProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient()
  const supabase = getSupabaseClient()
  const [authLoading, setAuthLoading] = useState<boolean>(
    isMonitoringAuthConfigured
  )
  const [session, setSession] = useState<Session | null>(null)
  const [storedTenantId, setStoredTenantId] = useState<string | null>(() =>
    readStoredTenant()
  )

  const accessToken = session?.access_token ?? null
  const userKey = session?.user?.id ?? null

  useEffect(() => {
    if (!supabase) return
    let active = true
    const apply = (next: Session | null) => {
      if (!active) return
      // Session ended (expiry, sign-out in another tab) or another user: the app-wide cache and the
      // stored tenant are dropped, also when this happened while the monitoring pages were unmounted.
      if (applySessionUser(queryClient, localStore(), next?.user?.id ?? null)) {
        setStoredTenantId(null)
      }
      setSession(next)
      setAuthLoading(false)
    }
    void supabase.auth
      .getSession()
      .then(({ data }) => apply(data.session ?? null))
      .catch(() => apply(null)) // never leave the page loading forever
    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((_event, nextSession) =>
      apply(nextSession ?? null)
    )
    return () => {
      active = false
      subscription.unsubscribe()
    }
  }, [supabase, queryClient])

  // The token is read from Supabase's own session on every request (always the refreshed one) and is
  // never put in a query key or the cache.
  const client = useMemo(
    () =>
      createMonitoringClient({
        getAccessToken: async () => {
          if (!supabase) return null
          const { data } = await supabase.auth.getSession()
          return data.session?.access_token ?? null
        },
      }),
    [supabase]
  )

  const {
    data: meData,
    isLoading: meIsLoading,
    error: meError,
    refetch: refetchMeQuery,
  } = useQuery({
    queryKey: meQueryKey(userKey),
    queryFn: () => client.getMe(),
    enabled: Boolean(userKey),
    staleTime: 60_000,
    retry: shouldRetryMonitoringQuery,
  })

  const memberships = useMemo(
    () => meData?.memberships ?? [],
    [meData?.memberships]
  )

  const activeMembership = useMemo(() => {
    if (memberships.length === 0) return null
    if (storedTenantId) {
      const found = memberships.find((m) => m.tenant_id === storedTenantId)
      if (found) return found
    }
    return memberships[0]
  }, [memberships, storedTenantId])

  const selectedTenantId = activeMembership?.tenant_id ?? null

  const setSelectedTenantId = useCallback(
    (tenantId: string) => {
      switchTenant(queryClient, localStore(), selectedTenantId, tenantId)
      setStoredTenantId(tenantId)
    },
    [queryClient, selectedTenantId]
  )

  const signIn = useCallback(
    async (email: string, password: string) => {
      if (!supabase) {
        return { error: 'Monitoring sign-in is not configured.' }
      }
      const { error } = await supabase.auth.signInWithPassword({
        email: email.trim(),
        password,
      })
      if (error) {
        return { error: error.message }
      }
      return { error: null }
    },
    [supabase]
  )

  const signOut = useCallback(async () => {
    // Local cleanup always runs; a failed server sign-out is reported as a warning, never thrown.
    const { remoteError } = await signOutAndClear(
      supabase
        ? rejectOnAuthError(() => supabase.auth.signOut({ scope: 'local' }))
        : null,
      queryClient,
      localStore()
    )
    setSession(null)
    setStoredTenantId(null)
    const warning = remoteSignOutWarning(remoteError)
    if (warning) toast.warning(warning)
  }, [queryClient, supabase])

  const refetchMe = useCallback(() => refetchMeQuery(), [refetchMeQuery])

  const value = useMemo<MonitoringContextValue>(
    () => ({
      configured: isMonitoringAuthConfigured,
      authLoading,
      session,
      accessToken,
      userEmail: session?.user?.email ?? null,
      userId: meData?.user_id ?? session?.user?.id ?? null,
      signIn,
      signOut,
      client,
      memberships,
      meLoading: Boolean(userKey) && meIsLoading,
      meError,
      refetchMe,
      selectedTenantId,
      setSelectedTenantId,
      activeMembership,
    }),
    [
      authLoading,
      session,
      accessToken,
      meData?.user_id,
      userKey,
      meIsLoading,
      meError,
      signIn,
      signOut,
      client,
      memberships,
      refetchMe,
      selectedTenantId,
      setSelectedTenantId,
      activeMembership,
    ]
  )

  return (
    <MonitoringContext.Provider value={value}>
      {children}
    </MonitoringContext.Provider>
  )
}
