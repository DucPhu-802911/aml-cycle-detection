import { useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { Search as SearchIcon } from 'lucide-react'
import { type AccountBrief, buildPath, useApi } from '@/lib/api'
import { fmtInt } from '@/lib/format'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { AccountLink, ErrorBox, Loading, Page, RiskBadge, useDebounced } from '@/components/shared'

export function Accounts() {
  const [q, setQ] = useState('')
  const dq = useDebounced(q.trim(), 350)
  const search = useApi<AccountBrief[]>(dq.length >= 2 ? buildPath('/api/accounts/search', { q: dq }) : null)
  const top = useApi<AccountBrief[]>('/api/accounts/top')
  const rows = dq.length >= 2 ? search : top

  return (
    <Page
      title='Account lookup'
      description='The view an AML investigator starts from: pick an account to see its transactions, its counterparties and every round trip it takes part in. Only the 3,930 accounts that appear in at least one cycle are published in this demo.'
    >
      <Card>
        <CardHeader>
          <CardTitle>{dq.length >= 2 ? `Results for “${dq}”` : 'Most active accounts in cycles (≤ 24 h)'}</CardTitle>
          <CardDescription>Search by account number, bank (e.g. “Saudi”) or entity (e.g. “Corporation #5724”).</CardDescription>
        </CardHeader>
        <CardContent className='space-y-4'>
          <div className='relative max-w-md'>
            <SearchIcon className='absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground' />
            <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder='Account, bank or entity…' className='ps-8' />
          </div>
          {!rows.data && rows.isLoading && <Loading />}
          {!rows.data && rows.isError && <ErrorBox error={rows.error} />}
          {rows.data && <AccountTable rows={rows.data} />}
        </CardContent>
      </Card>
    </Page>
  )
}

function AccountTable({ rows }: { rows: AccountBrief[] }) {
  const navigate = useNavigate()
  if (!rows.length) return <p className='py-8 text-center text-sm text-muted-foreground'>No published account matches.</p>
  return (
    <div className='overflow-x-auto rounded-md border'>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Account</TableHead>
            <TableHead>Entity</TableHead>
            <TableHead>Bank</TableHead>
            <TableHead className='text-end'>Cycles (≤ 24 h)</TableHead>
            <TableHead>Highest risk (PIT 7d)</TableHead>
            <TableHead className='text-end'>Batch</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((r) => (
            <TableRow
              key={r.account}
              className='cursor-pointer'
              onClick={() => navigate({ to: '/accounts/$accountId', params: { accountId: r.account } })}
            >
              <TableCell><AccountLink id={r.account} /></TableCell>
              <TableCell>{r.entity_name}</TableCell>
              <TableCell className='text-muted-foreground'>{r.bank_name}</TableCell>
              <TableCell className='text-end tabular-nums'>{fmtInt(r.cycles_24h)}</TableCell>
              <TableCell><RiskBadge score={r.max_risk_pit ?? r.max_risk} /></TableCell>
              <TableCell className='text-end text-xs text-muted-foreground tabular-nums'>{r.max_risk_batch ?? '–'}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  )
}
