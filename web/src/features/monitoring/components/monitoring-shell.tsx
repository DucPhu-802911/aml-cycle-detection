import { type FormEvent, type ReactNode, useState } from 'react'
import { useLocation, useNavigate } from '@tanstack/react-router'
import {
  AlertTriangle,
  Building2,
  KeyRound,
  Loader2,
  LogOut,
  RefreshCw,
  ShieldOff,
} from 'lucide-react'
import { isMonitoringApiError } from '@/lib/monitoring-api'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Loading, Page } from '@/components/shared'
import { useMonitoring } from '../use-monitoring'
import { RoleBadge } from './badges'

export function MonitoringShell({
  title,
  description,
  actions,
  children,
}: {
  title: ReactNode
  description?: ReactNode
  actions?: ReactNode
  children: ReactNode
}) {
  const {
    configured,
    authLoading,
    session,
    userEmail,
    signOut,
    memberships,
    meLoading,
    meError,
    refetchMe,
    selectedTenantId,
    setSelectedTenantId,
    activeMembership,
  } = useMonitoring()

  const navigate = useNavigate()
  const pathname = useLocation({ select: (loc) => loc.pathname })

  async function handleTenantChange(nextTenantId: string) {
    // Leave a case page first: the old case id must never be requested under the new tenant.
    if (
      pathname.startsWith('/monitoring/cases/') &&
      pathname !== '/monitoring/cases/'
    ) {
      await navigate({ to: '/monitoring/cases' })
    }
    setSelectedTenantId(nextTenantId)
  }

  return (
    <Page title={title} description={description} actions={actions}>
      {!configured ? (
        <NotConfiguredState />
      ) : authLoading ? (
        <Loading label='Checking sign-in session…' />
      ) : !session ? (
        <SignInCard />
      ) : (
        <>
          <div className='flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-card px-3 py-2 text-sm'>
            <div className='flex flex-wrap items-center gap-2.5'>
              <span className='inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground'>
                <Building2 className='size-3.5' />
                Tenant
              </span>
              {memberships.length > 0 && selectedTenantId ? (
                <Select
                  value={selectedTenantId}
                  onValueChange={handleTenantChange}
                >
                  <SelectTrigger
                    size='sm'
                    className='min-w-44'
                    aria-label='Select tenant'
                  >
                    <SelectValue placeholder='Select tenant' />
                  </SelectTrigger>
                  <SelectContent>
                    {memberships.map((m) => (
                      <SelectItem key={m.tenant_id} value={m.tenant_id}>
                        <span className='flex items-center gap-2'>
                          <span>{m.tenant_name}</span>
                          <span className='text-xs text-muted-foreground capitalize'>
                            ({m.role})
                          </span>
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <span className='text-xs text-muted-foreground'>
                  {meLoading ? 'Loading…' : 'None'}
                </span>
              )}
              {activeMembership && <RoleBadge role={activeMembership.role} />}
            </div>

            <div className='flex items-center gap-2.5'>
              {userEmail && (
                <span className='text-xs text-muted-foreground'>
                  {userEmail}
                </span>
              )}
              <Button
                variant='outline'
                size='sm'
                className='h-7 text-xs'
                onClick={() => void signOut()}
              >
                <LogOut className='size-3.5' />
                Sign out
              </Button>
            </div>
          </div>

          {meLoading ? (
            <Loading label='Loading tenant memberships…' />
          ) : meError ? (
            <Alert variant='destructive'>
              <AlertTriangle className='size-4' />
              <AlertTitle>Could not load tenant memberships</AlertTitle>
              <AlertDescription className='space-y-3'>
                <p>
                  {isMonitoringApiError(meError)
                    ? meError.detail
                    : String((meError as Error)?.message ?? meError)}
                </p>
                <div className='flex items-center gap-2'>
                  <Button
                    size='sm'
                    variant='outline'
                    onClick={() => void refetchMe()}
                  >
                    <RefreshCw className='size-3.5' />
                    Retry
                  </Button>
                  <Button
                    size='sm'
                    variant='ghost'
                    onClick={() => void signOut()}
                  >
                    Sign out
                  </Button>
                </div>
              </AlertDescription>
            </Alert>
          ) : memberships.length === 0 ? (
            <Card>
              <CardHeader>
                <CardTitle className='text-base'>
                  No tenant memberships
                </CardTitle>
                <CardDescription>
                  Your account ({userEmail ?? 'signed in'}) is not assigned to
                  any active monitoring tenant yet. Ask an administrator to add
                  your user ID to a tenant with an analyst or reviewer role.
                </CardDescription>
              </CardHeader>
            </Card>
          ) : (
            children
          )}
        </>
      )}
    </Page>
  )
}

function NotConfiguredState() {
  return (
    <Card className='max-w-xl'>
      <CardHeader>
        <div className='flex items-center gap-2'>
          <ShieldOff className='size-5 text-status-warning' />
          <CardTitle className='text-base'>
            Monitoring sign-in is not configured
          </CardTitle>
        </div>
        <CardDescription>
          This deployment does not have Supabase Auth environment variables set
          for the AML monitoring service.
        </CardDescription>
      </CardHeader>
      <CardContent className='space-y-2 text-sm text-muted-foreground'>
        <p>
          Configure{' '}
          <code className='rounded bg-muted px-1 py-0.5 font-mono text-xs text-foreground'>
            VITE_AML_SUPABASE_URL
          </code>{' '}
          and{' '}
          <code className='rounded bg-muted px-1 py-0.5 font-mono text-xs text-foreground'>
            VITE_AML_SUPABASE_ANON_KEY
          </code>{' '}
          (see{' '}
          <code className='rounded bg-muted px-1 py-0.5 font-mono text-xs text-foreground'>
            web/.env.example
          </code>
          ) and rebuild or restart the dev server.
        </p>
        <p className='text-xs'>
          The research dashboard pages under Analysis and Engineering remain
          available without sign-in.
        </p>
      </CardContent>
    </Card>
  )
}

const DEMO_USERS = [
  { role: 'analyst', email: 'demo.analyst@aml-cycle.example' },
  { role: 'reviewer', email: 'demo.reviewer@aml-cycle.example' },
]

function SignInCard() {
  const { signIn } = useMonitoring()
  const demoPassword = (import.meta.env.VITE_AML_DEMO_PASSWORD ?? '').trim()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function handleSubmit(e: FormEvent) {
    e.preventDefault()
    if (!email.trim() || !password) {
      setError('Enter both email and password.')
      return
    }
    await submit(email, password)
  }

  async function submit(asEmail: string, withPassword: string) {
    setError(null)
    setSubmitting(true)
    try {
      const res = await signIn(asEmail, withPassword)
      if (res.error) {
        setError(res.error)
      }
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Card className='max-w-md'>
      <CardHeader>
        <div className='flex items-center gap-2'>
          <KeyRound className='size-4 text-muted-foreground' />
          <CardTitle className='text-base'>Sign in to Monitoring</CardTitle>
        </div>
        <CardDescription>
          Sign in with your AML monitoring email and password to view tenant
          alerts, manage cases, and export STR drafts.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={(e) => void handleSubmit(e)} className='space-y-4'>
          {error && (
            <Alert variant='destructive'>
              <AlertTriangle className='size-4' />
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          <div className='space-y-1.5'>
            <Label htmlFor='monitoring-email'>Email</Label>
            <Input
              id='monitoring-email'
              type='email'
              autoComplete='email'
              placeholder='analyst@example.com'
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={submitting}
              required
            />
          </div>
          <div className='space-y-1.5'>
            <Label htmlFor='monitoring-password'>Password</Label>
            <Input
              id='monitoring-password'
              type='password'
              autoComplete='current-password'
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={submitting}
              required
            />
          </div>
          <Button type='submit' className='w-full' disabled={submitting}>
            {submitting && <Loader2 className='size-4 animate-spin' />}
            Sign in
          </Button>
        </form>
        {demoPassword && (
          <div className='mt-5 space-y-3 border-t pt-4'>
            <p className='text-sm text-muted-foreground'>
              No account? Try the demo bank. The analyst opens cases and
              proposes a decision, the reviewer approves or returns it. The data
              is synthetic and resets every night.
            </p>
            <div className='grid gap-2 sm:grid-cols-2'>
              {DEMO_USERS.map((user) => (
                <Button
                  key={user.role}
                  type='button'
                  variant='outline'
                  disabled={submitting}
                  onClick={() => void submit(user.email, demoPassword)}
                >
                  Demo {user.role}
                </Button>
              ))}
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
