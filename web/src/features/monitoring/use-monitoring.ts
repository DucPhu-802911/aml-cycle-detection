import { createContext, useContext } from 'react'
import { type Session } from '@supabase/supabase-js'
import {
  type MonitoringClient,
  type TenantMembership,
} from '@/lib/monitoring-api'

export type MonitoringContextValue = {
  configured: boolean
  authLoading: boolean
  session: Session | null
  accessToken: string | null
  userEmail: string | null
  userId: string | null
  signIn: (email: string, password: string) => Promise<{ error: string | null }>
  signOut: () => Promise<void>
  client: MonitoringClient
  memberships: TenantMembership[]
  meLoading: boolean
  meError: unknown
  refetchMe: () => Promise<unknown>
  selectedTenantId: string | null
  setSelectedTenantId: (tenantId: string) => void
  activeMembership: TenantMembership | null
}

export const MonitoringContext = createContext<MonitoringContextValue | null>(
  null
)

export function useMonitoring(): MonitoringContextValue {
  const ctx = useContext(MonitoringContext)
  if (!ctx) {
    throw new Error('useMonitoring must be used within a MonitoringProvider')
  }
  return ctx
}
