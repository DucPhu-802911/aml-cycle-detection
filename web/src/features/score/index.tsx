import { useMemo, useState } from 'react'
import {
  AlertTriangle,
  Download,
  FileSpreadsheet,
  FileUp,
  Loader2,
  ShieldCheck,
  Sparkles,
} from 'lucide-react'
import {
  scoreCsvUpload,
  type ScoreApiError,
  type ScoreResponse,
  type ScoreResultRow,
} from '@/lib/api'
import { buildSafeCsv, triggerCsvDownload } from '@/lib/csv-safe'
import { Page, Stat } from '@/components/shared'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { cn } from '@/lib/utils'

const MAX_BYTES = 5 * 1024 * 1024
const PAGE_SIZE = 50

const TEMPLATE_CSV = [
  'timestamp,from_bank,from_account,to_bank,to_account,amount_paid,payment_currency,amount_received,receiving_currency,payment_format,tx_id,is_history',
  '2022-09-08 09:00,010,80001001,020,80002001,4500.00,US Dollar,4500.00,US Dollar,ACH,HIST-001,true',
  '2022-09-08 10:15,020,80002001,030,80003001,4450.00,US Dollar,4450.00,US Dollar,ACH,HIST-002,true',
  '2022-09-09 08:30,010,80001001,020,80002001,9800.00,US Dollar,9800.00,US Dollar,ACH,TX-1001,false',
  '2022-09-09 09:05,020,80002001,010,80001001,9650.00,US Dollar,9650.00,US Dollar,ACH,TX-1002,false',
  '2022-09-09 09:40,020,80002001,040,80004001,3100.00,US Dollar,3100.00,US Dollar,ACH,TX-1003,false',
  '2022-09-09 11:20,050,80005001,050,80005002,125.50,Euro,125.50,Euro,Credit Card,TX-1004,false',
  // An account that collects from 8 senders and pays on to 8 recipients, then a ninth: this last row alerts.
  '2022-09-05 08:00,070,80007001,060,80006001,14000.00,US Dollar,14000.00,US Dollar,ACH,HIST-003,true',
  '2022-09-05 18:00,060,80006001,170,80017001,13300.00,US Dollar,13300.00,US Dollar,ACH,HIST-004,true',
  '2022-09-05 19:40,071,80007002,060,80006001,14182.00,US Dollar,14182.00,US Dollar,ACH,HIST-005,true',
  '2022-09-06 05:40,060,80006001,171,80017002,13446.30,US Dollar,13446.30,US Dollar,ACH,HIST-006,true',
  '2022-09-06 07:20,072,80007003,060,80006001,14364.00,US Dollar,14364.00,US Dollar,ACH,HIST-007,true',
  '2022-09-06 17:20,060,80006001,172,80017003,13592.60,US Dollar,13592.60,US Dollar,ACH,HIST-008,true',
  '2022-09-06 19:00,073,80007004,060,80006001,14546.00,US Dollar,14546.00,US Dollar,ACH,HIST-009,true',
  '2022-09-07 05:00,060,80006001,173,80017004,13738.90,US Dollar,13738.90,US Dollar,ACH,HIST-010,true',
  '2022-09-07 06:40,074,80007005,060,80006001,14728.00,US Dollar,14728.00,US Dollar,ACH,HIST-011,true',
  '2022-09-07 16:40,060,80006001,174,80017005,13885.20,US Dollar,13885.20,US Dollar,ACH,HIST-012,true',
  '2022-09-07 18:20,075,80007006,060,80006001,14910.00,US Dollar,14910.00,US Dollar,ACH,HIST-013,true',
  '2022-09-08 04:20,060,80006001,175,80017006,14031.50,US Dollar,14031.50,US Dollar,ACH,HIST-014,true',
  '2022-09-08 06:00,076,80007007,060,80006001,15092.00,US Dollar,15092.00,US Dollar,ACH,HIST-015,true',
  '2022-09-08 16:00,060,80006001,176,80017007,14177.80,US Dollar,14177.80,US Dollar,ACH,HIST-016,true',
  '2022-09-08 17:40,077,80007008,060,80006001,15274.00,US Dollar,15274.00,US Dollar,ACH,HIST-017,true',
  '2022-09-09 03:40,060,80006001,177,80017008,14324.10,US Dollar,14324.10,US Dollar,ACH,HIST-018,true',
  '2022-09-09 15:20,060,80006001,199,80019001,13300.00,US Dollar,13300.00,US Dollar,ACH,TX-1005,false',
].join('\r\n') + '\r\n'

function BandBadge({ band, score }: { band: ScoreResultRow['risk_band']; score: number }) {
  const dot =
    band === 'High'
      ? 'bg-status-critical'
      : band === 'Medium'
        ? 'bg-status-warning'
        : 'bg-status-good'
  return (
    <span className='inline-flex items-center gap-1.5 text-sm tabular-nums'>
      <span className={cn('size-2 rounded-full', dot)} />
      <span className='font-semibold'>{score.toFixed(1)}</span>
      <span className='text-xs text-muted-foreground'>{band}</span>
    </span>
  )
}

export function ScoreData() {
  const [file, setFile] = useState<File | null>(null)
  const [historyFile, setHistoryFile] = useState<File | null>(null)
  const [inputKey, setInputKey] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<ScoreApiError | null>(null)
  const [response, setResponse] = useState<ScoreResponse | null>(null)

  // Filtering & pagination for ranked results
  const [bandFilter, setBandFilter] = useState<'ALL' | 'FLAGGED' | 'High' | 'Medium' | 'Low'>('ALL')
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)

  const handleDownloadTemplate = () => {
    triggerCsvDownload('aml_score_template.csv', TEMPLATE_CSV)
  }

  const handleLoadAndScoreSample = async () => {
    const sample = new File([TEMPLATE_CSV], 'aml_score_template.csv', { type: 'text/csv' })
    setFile(sample)
    setHistoryFile(null)
    setInputKey((k) => k + 1) // new pickers: the old ones would keep naming the user's own files
    await runScoring(sample, null)
  }

  const runScoring = async (mainFile: File | null, histFile: File | null) => {
    if (!mainFile) return
    const totalSize = mainFile.size + (histFile?.size ?? 0)
    if (totalSize > MAX_BYTES) {
      const err = new Error(
        `Selected file(s) total ${(totalSize / (1024 * 1024)).toFixed(2)} MB, exceeding the 5 MB stateless upload limit.`
      ) as ScoreApiError
      err.status = 413
      setError(err)
      return
    }
    setLoading(true)
    setError(null)
    try {
      const res = await scoreCsvUpload(mainFile, histFile)
      setResponse(res)
      setBandFilter('ALL')
      setSearch('')
      setPage(1)
    } catch (e) {
      setError(e as ScoreApiError)
      setResponse(null)
    } finally {
      setLoading(false)
    }
  }

  const filteredRows = useMemo(() => {
    if (!response) return []
    const q = search.trim().toLowerCase()
    // The rank is the place among all scored transactions, whatever the filter shows.
    const ranked = response.results.map((r, i) => ({ ...r, rank: i + 1 }))
    return ranked.filter((r) => {
      if (bandFilter === 'FLAGGED' && !r.flagged) return false
      if ((bandFilter === 'High' || bandFilter === 'Medium' || bandFilter === 'Low') && r.risk_band !== bandFilter) {
        return false
      }
      if (!q) return true
      return (
        (r.tx_id ?? '').toLowerCase().includes(q) ||
        r.from_account.toLowerCase().includes(q) ||
        r.to_account.toLowerCase().includes(q) ||
        r.payment_format.toLowerCase().includes(q) ||
        r.reasons.some(
          (rs) =>
            rs.code.toLowerCase().includes(q) ||
            rs.label.toLowerCase().includes(q) ||
            rs.detail.toLowerCase().includes(q)
        )
      )
    })
  }, [response, bandFilter, search])

  const totalPages = Math.max(1, Math.ceil(filteredRows.length / PAGE_SIZE))
  const safePage = Math.min(page, totalPages)
  const pageRows = filteredRows.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE)

  const handleExportResults = () => {
    if (!response) return
    const headers = [
      'rank',
      'row_index',
      'tx_id',
      'timestamp',
      'from_account',
      'to_account',
      'amount_paid',
      'payment_currency',
      'amount_received',
      'receiving_currency',
      'payment_format',
      'risk_score',
      'risk_probability',
      'risk_band',
      'flagged',
      'reason_codes',
      'reasons_plain_language',
    ]
    const csvRows = filteredRows.map((r) => ({
      rank: r.rank,
      row_index: r.row_index,
      tx_id: r.tx_id ?? '',
      timestamp: r.timestamp,
      from_account: r.from_account,
      to_account: r.to_account,
      amount_paid: r.amount_paid,
      payment_currency: r.payment_currency,
      amount_received: r.amount_received,
      receiving_currency: r.receiving_currency,
      payment_format: r.payment_format,
      risk_score: r.risk_score,
      risk_probability: r.risk_probability,
      risk_band: r.risk_band,
      flagged: r.flagged,
      reason_codes: r.reasons.map((x) => x.code).join(' | '),
      reasons_plain_language: r.reasons.map((x) => `${x.label}: ${x.detail}`).join(' ; '),
    }))
    const csv = buildSafeCsv(headers, csvRows)
    triggerCsvDownload('aml_scored_alerts.csv', csv)
  }

  return (
    <Page
      title='Score my data'
      description='Upload a CSV of transactions to score with the leak-free LightGBM model and get ranked alerts with plain-language reason codes.'
      actions={
        <div className='flex flex-wrap items-center gap-2'>
          <Button variant='outline' size='sm' onClick={handleDownloadTemplate}>
            <Download className='me-1.5 size-4' />
            Template CSV
          </Button>
          <Button
            variant='secondary'
            size='sm'
            disabled={loading}
            onClick={handleLoadAndScoreSample}
          >
            <Sparkles className='me-1.5 size-4' />
            Try sample CSV
          </Button>
        </div>
      }
    >
      {/* Stateless privacy & limit notice */}
      <div className='flex items-start gap-2 rounded-md border bg-muted/40 px-3 py-2 text-xs text-muted-foreground'>
        <ShieldCheck className='size-4 shrink-0 text-status-good' />
        <span>
          <b>Stateless scoring:</b> uploaded files are processed strictly in memory and never stored.
          Supports IBM AML CSV format (including duplicate <code>Account</code> columns) or clean template CSV,
          up to <b>5 MB</b> and <b>20,000 rows</b>. Optional <code>is_history=true</code> rows or a separate
          history CSV supply past-only (<code>&lt;= t</code>) context without appearing in alerts.
        </span>
      </div>

      {/* Upload form card */}
      <Card>
        <CardHeader>
          <CardTitle className='text-base'>Upload transaction CSV</CardTitle>
          <CardDescription>
            Required columns: <code>timestamp</code>, <code>from_bank</code>, <code>from_account</code>,{' '}
            <code>to_bank</code>, <code>to_account</code>, <code>amount_paid</code>, <code>payment_currency</code>,{' '}
            <code>payment_format</code>.
          </CardDescription>
        </CardHeader>
        <CardContent className='space-y-4'>
          <div className='grid gap-4 md:grid-cols-2'>
            <div className='space-y-1.5'>
              <label className='text-xs font-medium text-muted-foreground' htmlFor='main-csv-input'>
                Transactions CSV (required, ≤ 5 MB)
              </label>
              <Input
                key={`main-${inputKey}`}
                id='main-csv-input'
                type='file'
                accept='.csv,text/csv'
                onChange={(e) => {
                  setFile(e.target.files?.[0] ?? null)
                  setError(null)
                }}
              />
              {file && (
                <p className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                  <FileSpreadsheet className='size-3.5' />
                  {file.name} ({(file.size / 1024).toFixed(1)} KB)
                </p>
              )}
            </div>

            <div className='space-y-1.5'>
              <label className='text-xs font-medium text-muted-foreground' htmlFor='hist-csv-input'>
                Optional history CSV (past context only)
              </label>
              <Input
                key={`hist-${inputKey}`}
                id='hist-csv-input'
                type='file'
                accept='.csv,text/csv'
                onChange={(e) => {
                  setHistoryFile(e.target.files?.[0] ?? null)
                  setError(null)
                }}
              />
              {historyFile && (
                <p className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                  <FileSpreadsheet className='size-3.5' />
                  {historyFile.name} ({(historyFile.size / 1024).toFixed(1)} KB)
                </p>
              )}
            </div>
          </div>

          <div className='flex flex-wrap items-center gap-3'>
            <Button
              disabled={!file || loading}
              onClick={() => runScoring(file, historyFile)}
            >
              {loading ? (
                <>
                  <Loader2 className='me-1.5 size-4 animate-spin' />
                  Scoring transactions…
                </>
              ) : (
                <>
                  <FileUp className='me-1.5 size-4' />
                  Score transactions
                </>
              )}
            </Button>
            {response && (
              <Button variant='outline' disabled={filteredRows.length === 0} onClick={handleExportResults}>
                <Download className='me-1.5 size-4' />
                Export CSV ({filteredRows.length.toLocaleString()} rows, formula-safe)
              </Button>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Structured validation / API error display */}
      {error && (
        <Card className='border-status-critical/50'>
          <CardHeader className='pb-2'>
            <CardTitle className='flex items-center gap-2 text-base text-status-critical'>
              <AlertTriangle className='size-4' />
              {error.status === 422
                ? 'CSV validation failed'
                : error.status === 429
                  ? 'Rate limit reached'
                  : error.status === 413
                    ? 'Upload limit exceeded'
                    : 'Scoring request failed'}
            </CardTitle>
            <CardDescription>{error.message}</CardDescription>
          </CardHeader>
          {error.rowErrors && error.rowErrors.length > 0 && (
            <CardContent>
              <p className='mb-2 text-xs text-muted-foreground'>
                Showing {error.rowErrors.length} of {error.totalErrors ?? error.rowErrors.length} validation error(s):
              </p>
              <div className='max-h-64 overflow-auto rounded-md border'>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead className='w-20'>Row</TableHead>
                      <TableHead className='w-28'>Section</TableHead>
                      <TableHead className='w-40'>Field</TableHead>
                      <TableHead>Error</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {error.rowErrors.map((e, i) => (
                      <TableRow key={`${e.row}-${e.field}-${i}`}>
                        <TableCell className='font-mono text-xs'>{e.row === 0 ? 'header' : e.row}</TableCell>
                        <TableCell className='text-xs'>{e.section ?? 'transactions'}</TableCell>
                        <TableCell className='font-mono text-xs'>{e.field}</TableCell>
                        <TableCell className='text-xs'>{e.message}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </CardContent>
          )}
        </Card>
      )}

      {/* Ranked results */}
      {response && (
        <>
          <div className='grid gap-4 sm:grid-cols-2 lg:grid-cols-4'>
            <Stat
              label='Scored transactions'
              value={response.summary.scored_rows.toLocaleString()}
              hint={
                response.summary.history_rows > 0
                  ? `+ ${response.summary.history_rows.toLocaleString()} past-context rows`
                  : 'All rows evaluated in memory'
              }
            />
            <Stat
              label='Flagged alerts'
              value={response.summary.flagged_alerts.toLocaleString()}
              hint={`Score ≥ ${response.model.threshold_pct.toFixed(1)} (val-chosen cutoff)`}
            />
            <Stat
              label='Risk bands (H / M / L)'
              value={`${response.summary.high_risk} / ${response.summary.medium_risk} / ${response.summary.low_risk}`}
              hint={`${response.model.num_trees} trees · ${response.model.num_features} past-only features`}
            />
            <Stat
              label='Scoring latency'
              value={`${response.summary.elapsed_ms.toFixed(0)} ms`}
              hint='Pure-NumPy LightGBM + DuckDB'
            />
          </div>

          <Card>
            <CardHeader className='flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between'>
              <div>
                <CardTitle className='text-base'>Ranked alerts & plain-language reasons</CardTitle>
                <CardDescription>
                  Sorted highest risk first. Reasons reflect exact tree-path (Saabas) feature contributions.
                </CardDescription>
              </div>
              <div className='flex flex-wrap items-center gap-2'>
                {(['ALL', 'FLAGGED', 'High', 'Medium', 'Low'] as const).map((b) => (
                  <Button
                    key={b}
                    size='sm'
                    variant={bandFilter === b ? 'default' : 'outline'}
                    onClick={() => {
                      setBandFilter(b)
                      setPage(1)
                    }}
                  >
                    {b === 'ALL' ? 'All' : b === 'FLAGGED' ? 'Flagged' : b}
                  </Button>
                ))}
                <Input
                  placeholder='Filter account, tx ID, reason…'
                  value={search}
                  onChange={(e) => {
                    setSearch(e.target.value)
                    setPage(1)
                  }}
                  className='h-8 w-60'
                />
              </div>
            </CardHeader>
            <CardContent className='space-y-3'>
              <div className='overflow-x-auto rounded-md border'>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead className='w-12'>#</TableHead>
                      <TableHead className='w-32'>Risk score</TableHead>
                      <TableHead className='w-36'>Timestamp</TableHead>
                      <TableHead>From → To</TableHead>
                      <TableHead className='text-right'>Amount</TableHead>
                      <TableHead className='w-28'>Format</TableHead>
                      <TableHead>Top reasons</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {pageRows.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={7} className='py-8 text-center text-sm text-muted-foreground'>
                          No transactions match the current filter.
                        </TableCell>
                      </TableRow>
                    ) : (
                      pageRows.map((row) => {
                        const { rank } = row
                        return (
                          <TableRow key={`${row.row_index}-${rank}`}>
                            <TableCell className='font-mono text-xs text-muted-foreground'>
                              {rank}
                            </TableCell>
                            <TableCell>
                              <div className='flex flex-col gap-1'>
                                <BandBadge band={row.risk_band} score={row.risk_score} />
                                {row.flagged && (
                                  <Badge
                                    variant='outline'
                                    className='w-fit border-status-critical/50 px-1.5 py-0 text-[10px] text-status-critical'
                                  >
                                    Alert
                                  </Badge>
                                )}
                              </div>
                            </TableCell>
                            <TableCell className='font-mono text-xs whitespace-nowrap'>
                              {row.timestamp}
                              {row.tx_id && (
                                <div className='text-[11px] text-muted-foreground'>{row.tx_id}</div>
                              )}
                            </TableCell>
                            <TableCell className='font-mono text-xs whitespace-nowrap'>
                              <div>{row.from_account}</div>
                              <div className='text-muted-foreground'>→ {row.to_account}</div>
                            </TableCell>
                            <TableCell className='text-right font-mono text-xs whitespace-nowrap'>
                              <div>{row.amount_paid.toLocaleString(undefined, { maximumFractionDigits: 2 })}</div>
                              <div className='text-[11px] text-muted-foreground'>{row.payment_currency}</div>
                            </TableCell>
                            <TableCell className='text-xs'>{row.payment_format}</TableCell>
                            <TableCell className='min-w-72'>
                              <ul className='space-y-1 text-xs'>
                                {row.reasons.map((rs) => (
                                  <li key={rs.code} className='flex flex-wrap items-baseline gap-1.5'>
                                    <Badge variant='secondary' className='px-1.5 py-0 font-mono text-[10px]'>
                                      {rs.code}
                                    </Badge>
                                    <span>{rs.detail}</span>
                                    <span className='font-mono text-[10px] text-muted-foreground'>
                                      ({rs.impact >= 0 ? '+' : ''}{rs.impact.toFixed(2)})
                                    </span>
                                  </li>
                                ))}
                              </ul>
                            </TableCell>
                          </TableRow>
                        )
                      })
                    )}
                  </TableBody>
                </Table>
              </div>

              {totalPages > 1 && (
                <div className='flex items-center justify-between text-xs text-muted-foreground'>
                  <span>
                    Showing {(safePage - 1) * PAGE_SIZE + 1}–
                    {Math.min(safePage * PAGE_SIZE, filteredRows.length)} of{' '}
                    {filteredRows.length.toLocaleString()} rows
                  </span>
                  <div className='flex items-center gap-2'>
                    <Button
                      size='sm'
                      variant='outline'
                      disabled={safePage <= 1}
                      onClick={() => setPage((p) => Math.max(1, p - 1))}
                    >
                      Previous
                    </Button>
                    <span>
                      Page {safePage} / {totalPages}
                    </span>
                    <Button
                      size='sm'
                      variant='outline'
                      disabled={safePage >= totalPages}
                      onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                    >
                      Next
                    </Button>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </>
      )}
    </Page>
  )
}
