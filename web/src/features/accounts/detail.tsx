import { useState } from 'react'
import { Link, useNavigate } from '@tanstack/react-router'
import { ArrowDownLeft, ArrowLeft, ArrowUpRight } from 'lucide-react'
import { type AccountDetail as Detail, buildPath, useApi } from '@/lib/api'
import { getRiskScore } from '@/lib/risk'
import { fmtAmount, fmtHours, fmtInt, shortAccount } from '@/lib/format'
import { useLastSearch } from '@/lib/list-search'
import { useAppStore } from '@/stores/app-store'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { FlowGraph } from '@/components/flow-graph'
import {
  AccountLink,
  CycleLink,
  DateTime,
  ErrorBox,
  LabelBadge,
  LabelToggle,
  Legend,
  Loading,
  Page,
  RiskBadge,
  Stat,
  UnpublishedNote,
  WindowSlider,
  useDebounced,
} from '@/components/shared'

export function AccountDetail({ accountId }: { accountId: string }) {
  const { windowHours, setWindowHours } = useAppStore()
  const list = useLastSearch((s) => s.accounts)
  const w = useDebounced(windowHours)
  const q = useApi<Detail>(buildPath(`/api/accounts/${encodeURIComponent(accountId)}`, { window: w }))
  return (
    <Page
      title={
        <span className='flex items-center gap-3'>
          <Button variant='ghost' size='icon' asChild>
            <Link to='/accounts' search={list} aria-label='Back to accounts'>
              <ArrowLeft className='size-5' />
            </Link>
          </Button>
          <span className='font-mono'>{accountId}</span>
        </span>
      }
      description={q.data ? `${q.data.account.entity_name} · ${q.data.account.bank_name}` : undefined}
      actions={
        <>
          <WindowSlider value={windowHours} onChange={setWindowHours} />
          <LabelToggle />
        </>
      }
    >
      {!q.data && q.isLoading && <Loading />}
      {!q.data && q.isError && (
        <ErrorBox
          error={q.error}
          notFound={
            <>
              No published profile for this account: only accounts that appear in a round trip have one, and the
              address needs the bank prefix (bank_account).{' '}
              <Link to='/accounts' className='text-foreground underline'>Search accounts</Link>
            </>
          }
        />
      )}
      {q.data && <Body d={q.data} accountId={accountId} window={w} />}
    </Page>
  )
}

function Body({ d, accountId, window }: { d: Detail; accountId: string; window: number }) {
  const navigate = useNavigate()
  const showLabels = useAppStore((s) => s.showLabels)
  const [onlyCycle, setOnlyCycle] = useState(true)
  const s = d.summary

  const netEdges = d.network.edges.filter((e) => !onlyCycle || e.in_cycle)
  const used = new Set(netEdges.flatMap((e) => [e.source, e.target]))
  used.add(accountId)
  const nodes = d.network.nodes
    .filter((n) => used.has(n.id))
    .slice(0, 40)
    .map((n) => ({ id: n.id, label: n.focus ? 'You' : n.id.slice(-4), sublabel: shortAccount(n.id), focus: n.focus, clickable: n.published === true }))
  const nodeIds = new Set(nodes.map((n) => n.id))
  const edges = netEdges
    .filter((e) => nodeIds.has(e.source) && nodeIds.has(e.target))
    .map((e) => ({
      id: `${e.source}>${e.target}`,
      source: e.source,
      target: e.target,
      highlight: e.in_cycle,
      danger: showLabels && e.laundering > 0,
      lines: [`${e.transactions} tx${showLabels && e.laundering ? ` · ${e.laundering} labelled` : ''}`],
      title: `${e.source} → ${e.target}: ${e.transactions} transactions`,
    }))

  return (
    <>
      <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
        <Stat
          label='Highest risk (PIT 7d)'
          value={<RiskBadge score={s.max_risk_pit ?? s.max_risk} />}
          hint={`across ${fmtInt(s.cycles)} cycles (≤ ${window} h)${s.max_risk_batch !== null && s.max_risk_batch !== undefined ? ` · batch max ${s.max_risk_batch}` : ''}`}
        />
        <Stat label='Round trips' value={fmtInt(s.cycles)} hint={`${s.cycles_3hop} three-hop`} />
        <Stat label='Transactions (18 days)' value={fmtInt(s.transactions)} hint={`${fmtInt(d.account.out_degree)} sent · ${fmtInt(d.account.in_degree)} received`} />
        <Stat
          label='Counterparties'
          value={fmtInt(s.counterparties)}
          hint={showLabels ? `${fmtInt(s.laundering_transactions)} labelled-laundering transactions` : 'ground truth hidden'}
        />
      </div>

      <Card>
        <CardHeader className='flex flex-row flex-wrap items-start justify-between gap-2'>
          <div className='space-y-1.5'>
            <CardTitle>Network around this account</CardTitle>
            <CardDescription>Arrows aggregate all transactions between two accounts — hover or tap an arrow for counts, click a node to move to that account if its profile is published.</CardDescription>
          </div>
          <div className='flex gap-1 rounded-md border p-0.5 text-xs'>
            {[
              [true, 'Cycle links'],
              [false, 'All counterparties'],
            ].map(([v, l]) => (
              <button
                key={String(v)}
                onClick={() => setOnlyCycle(v as boolean)}
                className={`rounded px-2 py-1 ${onlyCycle === v ? 'bg-muted font-medium' : 'text-muted-foreground'}`}
              >
                {l as string}
              </button>
            ))}
          </div>
        </CardHeader>
        <CardContent className='space-y-2'>
          <Legend
            items={[
              { label: 'Part of a cycle', color: 'var(--viz-method)' },
              { label: 'Other flow', color: 'var(--viz-axis)' },
              ...(showLabels ? [{ label: 'Labelled laundering', color: 'var(--viz-laundering)', dashed: true }] : []),
            ]}
          />
          {edges.length ? (
            <FlowGraph
              layout='radial'
              nodes={nodes}
              edges={edges}
              height={nodes.length > 12 ? 620 : 480}
              labelsOnHover
              onNodeClick={(id) => id !== accountId && navigate({ to: '/accounts/$accountId', params: { accountId: id } })}
            />
          ) : (
            <p className='py-10 text-center text-sm text-muted-foreground'>No cycle at this window — widen it with the slider.</p>
          )}
          {d.network.nodes.length > 40 && <p className='text-xs text-muted-foreground'>Showing the first 40 of {d.network.nodes.length} accounts.</p>}
        </CardContent>
      </Card>

      <Tabs defaultValue='cycles'>
        <TabsList>
          <TabsTrigger value='cycles'>Cycles ({d.cycles.length})</TabsTrigger>
          <TabsTrigger value='tx'>Transactions ({fmtInt(s.transactions)})</TabsTrigger>
        </TabsList>
        <TabsContent value='cycles'>
          <Card>
            <CardContent className='overflow-x-auto'>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Cycle</TableHead>
                    <TableHead>Risk (PIT 7d)</TableHead>
                    <TableHead>Batch</TableHead>
                    <TableHead>Path</TableHead>
                    <TableHead>Start</TableHead>
                    <TableHead>Duration</TableHead>
                    <TableHead className='text-end'>Amount out</TableHead>
                    <TableHead>Ground truth</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.cycles.map((c) => (
                    <TableRow key={c.cycle_id}>
                      <TableCell><CycleLink id={c.cycle_id} /></TableCell>
                      <TableCell><RiskBadge score={getRiskScore(c, 'pit')} /></TableCell>
                      <TableCell className='text-xs text-muted-foreground tabular-nums'>{getRiskScore(c, 'batch')}</TableCell>
                      <TableCell className='font-mono text-xs'>
                        {[...c.path, c.path[0]].map((a) => (a === accountId ? 'You' : a.slice(a.indexOf('_') + 1))).join(' → ')}
                      </TableCell>
                      <TableCell className='text-xs tabular-nums'><DateTime value={c.start_ts} /></TableCell>
                      <TableCell className='tabular-nums'>{fmtHours(c.duration_h)}</TableCell>
                      <TableCell className='text-end whitespace-nowrap tabular-nums'>{fmtAmount(c.amount_out, c.currency_out)}</TableCell>
                      <TableCell><LabelBadge laundering={c.is_laundering} /></TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        </TabsContent>
        <TabsContent value='tx'>
          <Card>
            <CardContent className='overflow-x-auto'>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Time</TableHead>
                    <TableHead>Direction</TableHead>
                    <TableHead>Counterparty</TableHead>
                    <TableHead className='text-end'>Amount</TableHead>
                    <TableHead>Format</TableHead>
                    <TableHead>Label</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.transactions.map((t) => (
                    <TableRow key={t.tx_id}>
                      <TableCell className='text-xs whitespace-nowrap tabular-nums'>{t.ts}</TableCell>
                      <TableCell>
                        {t.direction === 'out' ? (
                          <span className='inline-flex items-center gap-1 text-sm'><ArrowUpRight className='size-3.5' /> sent</span>
                        ) : (
                          <span className='inline-flex items-center gap-1 text-sm text-muted-foreground'><ArrowDownLeft className='size-3.5' /> received</span>
                        )}
                      </TableCell>
                      <TableCell><AccountLink id={t.direction === 'out' ? t.dst : t.src} published={t.counterparty_published === true} /></TableCell>
                      <TableCell className='text-end whitespace-nowrap tabular-nums'>{fmtAmount(t.amount_paid, t.currency_paid)}</TableCell>
                      <TableCell><Badge variant='secondary'>{t.payment_format}</Badge></TableCell>
                      <TableCell><LabelBadge laundering={t.label === 1} /></TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              {d.transactions.some((t) => !t.counterparty_published) && <UnpublishedNote />}
              {s.transactions > d.transactions.length && (
                <p className='mt-2 text-xs text-muted-foreground'>Showing the first {d.transactions.length} transactions.</p>
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
    </>
  )
}
