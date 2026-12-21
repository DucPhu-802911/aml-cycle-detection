import { createClient, type SupabaseClient } from '@supabase/supabase-js'

const SUPABASE_URL = (import.meta.env.VITE_AML_SUPABASE_URL ?? '').trim()
const SUPABASE_ANON_KEY = (
  import.meta.env.VITE_AML_SUPABASE_ANON_KEY ?? ''
).trim()

export function isSupabaseConfigured(
  url: string | undefined,
  anonKey: string | undefined
): boolean {
  return Boolean(url?.trim() && anonKey?.trim())
}

export const isMonitoringAuthConfigured = isSupabaseConfigured(
  SUPABASE_URL,
  SUPABASE_ANON_KEY
)

let cachedClient: SupabaseClient | null = null

export function getSupabaseClient(): SupabaseClient | null {
  if (!isMonitoringAuthConfigured) return null
  if (!cachedClient) {
    cachedClient = createClient(SUPABASE_URL, SUPABASE_ANON_KEY)
  }
  return cachedClient
}
