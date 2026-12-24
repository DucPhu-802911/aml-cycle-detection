/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_URL?: string
  readonly VITE_GITHUB_URL?: string
  readonly VITE_AML_SUPABASE_URL?: string
  readonly VITE_AML_SUPABASE_ANON_KEY?: string
  readonly VITE_AML_DEMO_PASSWORD?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
