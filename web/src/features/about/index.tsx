import { useApi, type ModelEvalResponse } from '@/lib/api'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { GITHUB_URL, Page } from '@/components/shared'

const STACK = [
  'LightGBM',
  'DuckDB',
  'NumPy',
  'PySpark 3.5',
  'dbt-duckdb',
  'Parquet',
  'FastAPI',
  'React 19',
  'TypeScript',
  'TanStack Router & Query',
  'shadcn/ui',
  'Recharts',
  'Render',
]

function pct(v: number | undefined | null, digits = 2) {
  if (v === undefined || v === null) return '—'
  return `${(v * 100).toFixed(digits)}%`
}

export function About() {
  const { data: evalData } = useApi<ModelEvalResponse>('/api/model/eval')

  const test = evalData?.hi_small.test_headline
  const tail11 = evalData?.hi_small.drain_out_tail_days_11_18
  const base = evalData?.baselines_on_hi_small_test
  const liActive = evalData?.li_small_out_of_sample?.active_days_1_10
  const liTail = evalData?.li_small_out_of_sample?.drain_out_tail_days_11_17

  return (
    <Page title='About this project' description='Method, measured model performance, honest limits and how to reproduce.'>
      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-2'>
        <Card>
          <CardHeader>
            <CardTitle>Question &amp; evolution</CardTitle>
          </CardHeader>
          <CardContent className='space-y-3 text-sm leading-relaxed'>
            <p>
              The original project asked whether 2–3 hop round-trip rules (each step ≤ 24 h) could surface money
              laundering at scale. Rigorous evaluation showed the standalone cycle rule is weak as a detector:
              transaction-level <b>F1 is only 5.7%–7.0%</b> against <code>Is Laundering</code> and{' '}
              <b>&lt; 1%</b> against labeled <code>CYCLE</code> attempts.
            </p>
            <p>
              To make detection genuinely useful, we added a <b>leak-free transaction-level LightGBM model</b>{' '}
              built on 70 strictly past-only (<code>&lt;= t</code>) behavioral, counterparty, burst, round-trip,
              and gather-scatter features computed in DuckDB and served statelessly in pure NumPy on Render Free
              (0.74 MB artifact, exact <code>0.00e+00</code> serving parity vs LightGBM).
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Method</CardTitle>
          </CardHeader>
          <CardContent>
            <ol className='list-decimal space-y-2 ps-5 text-sm leading-relaxed'>
              <li>
                <b>Strict temporal split (10 active days):</b> Train on Days 1–6 (60%, 3.25 M tx), validate &amp;
                select threshold on Days 7–8 (20%, 966k tx; <code>τ = 0.345</code>), and evaluate frozen on
                Days 9–10 (20%, 863k tx). The high-base-rate simulator drain-out tail (Days 11–18) is excluded from
                headline scores and reported separately.
              </li>
              <li>
                <b>Past-only features (<code>&lt;= t</code>):</b> Rolling 1h/24h/7d in/out degrees and amounts,
                exact causal distinct counterparties, fan-in/out bursts, reverse-pair round-trip gaps,
                gather-scatter ratios, amount novelty, and time since last transaction. Verified by automated
                future-shuffle leak tests.
              </li>
              <li>
                <b>Out-of-sample transfer:</b> Scored all 6.92 M rows of <b>IBM AML LI-Small</b> (half the illicit
                prevalence of HI-Small) using the frozen HI-Small model without retraining or retuning.
              </li>
              <li>
                <b>Explainable stateless serving:</b> <code>POST /api/score</code> evaluates uploaded CSV/JSON
                in memory (≤ 5 MB, ≤ 20k rows) and returns ranked risk scores with exact tree-path (Saabas)
                plain-language reason codes.
              </li>
            </ol>
          </CardContent>
        </Card>
      </div>

      {/* Measured ML & Baseline Comparison Card */}
      <Card>
        <CardHeader>
          <CardTitle>Measured Transaction-Level Detection Performance</CardTitle>
          <CardDescription>
            Every figure below is measured from <code>data/processed/model_eval.json</code> (reproducible via{' '}
            <code>scripts/train_tx_model.py</code>). Threshold <code>τ = {evalData ? evalData.model.threshold_selected_on_validation.toFixed(4) : '0.3450'}</code>{' '}
            selected strictly on HI-Small Validation (Days 7–8).
          </CardDescription>
        </CardHeader>
        <CardContent className='space-y-4'>
          <div className='overflow-x-auto'>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Model / Evaluation Slice</TableHead>
                  <TableHead className='text-right whitespace-normal'>PR-AUC</TableHead>
                  <TableHead className='text-right whitespace-normal'>F1 @ τ</TableHead>
                  <TableHead className='text-right whitespace-normal'>Precision</TableHead>
                  <TableHead className='text-right whitespace-normal'>Recall</TableHead>
                  <TableHead className='text-right whitespace-normal'>P@100 / P@500</TableHead>
                  <TableHead className='text-right whitespace-normal'>Recall @ 250/d</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody className='text-xs'>
                <TableRow className='bg-muted/40 font-medium'>
                  <TableCell className='min-w-48 whitespace-normal'>LightGBM (70 past-only features) — HI-Small Test (Days 9–10, 863k tx)</TableCell>
                  <TableCell className='text-right tabular-nums'>{test ? test.pr_auc.toFixed(4) : '0.5488'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{test ? pct(test.at_threshold.f1) : '60.03%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{test ? pct(test.at_threshold.precision) : '85.19%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{test ? pct(test.at_threshold.recall) : '46.34%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {test ? `${pct(test.precision_at_k['100']?.precision, 1)} / ${pct(test.precision_at_k['500']?.precision, 1)}` : '99.0% / 87.4%'}
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {test ? pct(test.daily_alert_budget['250']?.recall) : '46.34%'}
                  </TableCell>
                </TableRow>
                <TableRow>
                  <TableCell className='min-w-48 whitespace-normal'>Baseline: Degree-only LightGBM (HI-Small Test)</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? base.degree_only_lgbm.pr_auc.toFixed(4) : '0.0753'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.degree_only_lgbm.at_threshold.f1) : '15.88%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.degree_only_lgbm.at_threshold.precision) : '19.28%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.degree_only_lgbm.at_threshold.recall) : '13.49%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {base ? `${pct(base.degree_only_lgbm.precision_at_k['100']?.precision, 1)} / ${pct(base.degree_only_lgbm.precision_at_k['500']?.precision, 1)}` : '47.0% / 23.2%'}
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {base ? pct(base.degree_only_lgbm.daily_alert_budget['250']?.recall) : '14.23%'}
                  </TableCell>
                </TableRow>
                <TableRow>
                  <TableCell className='min-w-48 whitespace-normal'>Baseline: 2–3 hop Cycle Rule ≤ 24h (HI-Small Test)</TableCell>
                  <TableCell className='text-right tabular-nums'>—</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.cycle_rule_24h.f1) : '5.73%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.cycle_rule_24h.precision) : '11.04%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.cycle_rule_24h.recall) : '3.87%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>—</TableCell>
                  <TableCell className='text-right tabular-nums'>—</TableCell>
                </TableRow>
                <TableRow>
                  <TableCell className='min-w-48 whitespace-normal'>Baseline: Amount-only USD (HI-Small Test)</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? base.amount_only_usd.pr_auc.toFixed(4) : '0.0021'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.amount_only_usd.at_threshold.f1) : '0.66%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.amount_only_usd.at_threshold.precision) : '0.43%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{base ? pct(base.amount_only_usd.at_threshold.recall) : '1.46%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {base ? `${pct(base.amount_only_usd.precision_at_k['100']?.precision, 1)} / ${pct(base.amount_only_usd.precision_at_k['500']?.precision, 1)}` : '0.0% / 0.2%'}
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {base ? pct(base.amount_only_usd.daily_alert_budget['250']?.recall) : '0.42%'}
                  </TableCell>
                </TableRow>
                <TableRow>
                  <TableCell className='min-w-48 font-medium whitespace-normal'>
                    Out-of-sample (frozen): LI-Small Active Days 1–10 (6.92 M tx, 0.050% base rate)
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>{liActive ? liActive.pr_auc.toFixed(4) : '0.2282'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{liActive ? pct(liActive.at_threshold.f1) : '28.31%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{liActive ? pct(liActive.at_threshold.precision) : '63.45%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{liActive ? pct(liActive.at_threshold.recall) : '18.22%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {liActive ? `${pct(liActive.precision_at_k['100']?.precision, 1)} / ${pct(liActive.precision_at_k['500']?.precision, 1)}` : '99.0% / 88.4%'}
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {liActive ? pct(liActive.daily_alert_budget['250']?.recall) : '22.38%'}
                  </TableCell>
                </TableRow>
                <TableRow className='text-muted-foreground'>
                  <TableCell className='min-w-48 whitespace-normal'>
                    Separate tail (excluded from headline): HI-Small Days 11–18 (1,108 tx, 59.1% base rate)
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>{tail11 ? tail11.pr_auc.toFixed(4) : '0.9847'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{tail11 ? pct(tail11.at_threshold.f1) : '88.83%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{tail11 ? pct(tail11.at_threshold.precision) : '98.69%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>{tail11 ? pct(tail11.at_threshold.recall) : '80.76%'}</TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {tail11 ? `${pct(tail11.precision_at_k['100']?.precision, 1)} / ${pct(tail11.precision_at_k['500']?.precision, 1)}` : '100.0% / 99.6%'}
                  </TableCell>
                  <TableCell className='text-right tabular-nums'>
                    {tail11 ? pct(tail11.daily_alert_budget['250']?.recall) : '97.56%'}
                  </TableCell>
                </TableRow>
              </TableBody>
            </Table>
          </div>
          <p className='text-xs text-muted-foreground'>
            Full details, feature importance, LI-Small Days 9–10 window (PR-AUC 0.1894, F1 26.30%), and LI-Small
            drain-out tail Days 11–17 ({liTail ? `${liTail.rows} tx, F1 ${pct(liTail.at_threshold.f1)}` : '223 tx, F1 83.98%'})
            are documented in <code>docs/MODEL_CARD.md</code>.
          </p>
        </CardContent>
      </Card>

      <div className='grid gap-3 sm:gap-5.5 lg:grid-cols-2'>
        <Card>
          <CardHeader>
            <CardTitle>Limitations</CardTitle>
          </CardHeader>
          <CardContent>
            <ul className='list-disc space-y-2 ps-5 text-sm leading-relaxed'>
              <li>
                <b>Synthetic simulator bias.</b> IBM AML HI-Small and LI-Small are generated by AMLworld. 86.6% of
                the raw HI-Small laundering transactions (98.7% after cleaning) use <code>ACH</code> (22.0% of LightGBM gain); real banks face laundering
                across wires, cash, cards, and crypto and must train on local labels.
              </li>
              <li>
                <b>Prevalence shift on LI-Small.</b> Top-of-queue precision transfers cleanly (P@100 = 99.0%,
                P@500 = 88.4%, ROC-AUC = 0.9749), but PR-AUC drops from 0.5488 to 0.2282 and frozen-threshold F1
                drops from 60.03% to 28.31% under 2.2× lower prevalence (0.050% vs 0.111%) without threshold
                recalibration.
              </li>
              <li>
                <b>Drain-out tail excluded from headline.</b> HI-Small Days 11–18 (and the 450-tx clean Days 12–18
                slice at 93.6% laundering) have almost no background traffic; evaluating on them inflates F1 to ~89–90%.
              </li>
              <li>
                <b>Legacy cycle rules &amp; PIT scoring.</b> The cycle explorer screens default to leak-free{' '}
                <b>Point-in-Time (7d closed, <code>end_ts &lt;= t</code>)</b> scoring; retrospective batch counts
                are labeled separately for comparison.
              </li>
            </ul>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Stack &amp; data</CardTitle>
          </CardHeader>
          <CardContent className='space-y-4 text-sm leading-relaxed'>
            <div className='flex flex-wrap gap-1.5'>
              {STACK.map((s) => <Badge key={s} variant='secondary'>{s}</Badge>)}
            </div>
            <p>
              Data: <a className='underline' href='https://www.kaggle.com/datasets/ealtman2019/ibm-transactions-for-anti-money-laundering-aml' target='_blank' rel='noreferrer'>IBM Transactions for Anti Money Laundering</a>{' '}
              (HI-Small &amp; LI-Small; Altman et al., NeurIPS 2023 Datasets &amp; Benchmarks), licence CDLA-Sharing-1.0.
              Raw datasets are never committed to git.
            </p>
            <p>
              Source code, model card, and reproduction steps:{' '}
              <a className='underline' href={GITHUB_URL} target='_blank' rel='noreferrer'>GitHub repository</a>.
            </p>
          </CardContent>
        </Card>
      </div>
    </Page>
  )
}
