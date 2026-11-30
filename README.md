# RoundTrip AML — detecting money that comes back

**Can we find chains of bank transfers that return money to the sending account within 2–3 steps — and how many of them are money laundering?**

A batch data pipeline (PySpark) over **5.08 million synthetic transactions** that detects 2- and 3-hop round trips, evaluates them against a single-transaction baseline, ranks them for review with an explainable risk score, and serves everything through a FastAPI + DuckDB API to an interactive React dashboard.

**Live demo:** `https://<your-static-site>.onrender.com` · **API:** `https://<your-api>.onrender.com/docs`

> Free hosting: the API sleeps after 15 minutes idle and takes ~30–60 s to wake up. The dashboard shows pre-computed snapshots meanwhile, so the main pages load instantly.

![Overview](docs/screenshots/overview.png)

## Results (default rule: each step ≤ 24 h after the previous one)

| | |
|---|---|
| Transactions processed | 5,078,345 raw → 4,034,373 after 6 cleaning layers |
| Round trips found | **1,322** two-hop · **63** three-hop |
| Fully-laundering round trips | 224 two-hop (17%) · 47 three-hop (**75%**) |
| Alert precision (transaction level) | **11.1%** vs **1.0%** for the same number of largest-amount transactions → **11×** better, **99×** the base rate (0.11%) |
| Coverage (recall) | 5.1% of laundering transactions — a precise prioritisation signal, not a stand-alone detector |
| Ranked review queue (17 hold-out days) | top 200 cases: **88%** are laundering vs 19% when reviewed in random order |

The risk score uses no labels. Its four additive rules were chosen on one development day (2022-09-05) and evaluated on the other 17 days.

## Architecture

```mermaid
flowchart LR
  A[HI-Small CSV<br/>5.08 M rows · 476 MB] --> B[PySpark batch<br/>6-layer cleaning<br/>bounded self-joins]
  B --> C[(Parquet<br/>9 tables · 2.9 MB)]
  C --> D[DuckDB marts<br/>cycle features · risk score]
  D --> E[FastAPI<br/>SQL on in-memory DuckDB]
  E --> F[React · shadcn/ui<br/>TanStack Router/Query · Recharts]
```

The Spark job never runs per request. The heavy work (5 M rows, a 15 M-row join) runs once, offline. The web tier only reads ~3 MB of results, so it fits on a free 512 MB instance.

## Engineering decisions worth discussing

- **Bounded multi-step self-join.** Step 1 joins step 2 on `receiver = next sender` and `0 ≤ Δt ≤ window`. The third step joins on *two* keys (`next sender` and `returns to origin`), so the 3-hop search never materialises 3-step paths.
- **Search once, filter forever.** Cycles are searched at 72 h and each one stores its largest step gap. The cycle set for any window W ≤ 72 h is then exactly `max_gap_h ≤ W`, so the dashboard's window slider is recomputed live, not approximated from a few presets.
- **Cleaning that does not drop rows can still matter most.** Bank codes have leading zeros in the transactions file (`010`) and none in the accounts file (`10`). A naive join matches **0 of 225 k** accounts on a single day. Account keys are `bank + account number` because account numbers repeat across banks.
- **Data-quality checks as code.** Unique ids, no self-transfers, positive amounts, no null timestamps and no orphan accounts are asserted on every run, and the job fails if any check fails. A row-count reconciliation is kept for every layer.
- **Hub filter with a measured cost.** 15 accounts with more than 1,000 transactions (all bank 70) are dropped to bound join fan-out. This also removes 633 laundering transactions, and the cost is reported rather than hidden.
- **Windows-friendly Spark.** Spark only computes; small results are collected through Arrow and written with pyarrow, so the pipeline also runs on Windows without `winutils`.

### Measured performance (local[*], 14 cores, 8 GB driver; best of 2 runs)

| Experiment | Result |
|---|---|
| Scaling: 1 → 3 → 9 → 18 days | 3.1 s → 4.5 s → 10.1 s → 10.1 s for the 24 h cycle search (0.42 M → 4.03 M clean rows) |
| Caching the clean edge table | 65.1 s → 9.8 s (**6.6×**) |
| `spark.sql.shuffle.partitions` 200 → 16 | 27.7 s → 9.8 s (**2.8×**) |
| Also caching 2-step paths | no extra gain once edges are cached (10.7 s) |
| End-to-end batch (clean + search + export) | 71 s |

On the course data split (3 days, 06–08 Sep) the refactored code reproduces the original assignment exactly: 1,831,214 two-step paths, 359 two-hop and 17 three-hop cycles.

## Dashboard pages

| Page | What it shows |
|---|---|
| Overview | KPIs, answer to the question, cycles per day, method vs baseline, laundering by payment format and scheme |
| Alert queue | Cases ranked by risk score with the reasons behind it, review decisions (stored in the browser), review capacity vs cases found |
| Cycle explorer | Server-side filters, sorting, pagination and CSV export for all 4,232 cycles (≤ 72 h) |
| Cycle detail | Money-flow graph (A → B → C → A) with time, amount and format on each step; score breakdown; related cycles |
| Account lookup | Investigator view: account profile, ego network, cycles and transactions |
| Window sensitivity | Precision / recall / baseline from 1 h to 72 h |
| Data pipeline | Cleaning funnel, quality checks, Spark benchmarks, recovery of labelled CYCLE schemes |

| | |
|---|---|
| ![Alert queue](docs/screenshots/alerts.png) | ![Cycle detail](docs/screenshots/cycle-detail.png) |
| ![Pipeline](docs/screenshots/pipeline.png) | ![Sensitivity](docs/screenshots/sensitivity.png) |

## Run it locally

Requirements: Python 3.12, Java 8/11/17 (for Spark only), Node 20+.

```bash
python -m venv .venv && .venv/Scripts/activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# 1. Batch pipeline (optional: data/processed is committed)
#    Download HI-Small_Trans.csv, HI-Small_accounts.csv and HI-Small_Patterns.txt from Kaggle into data/raw/
python -m pipeline.run --transactions data/raw/HI-Small_Trans.csv \
    --accounts data/raw/HI-Small_accounts.csv --patterns data/raw/HI-Small_Patterns.txt
python -m pipeline.marts                 # DuckDB: cycle table + risk score
python -m pipeline.benchmark --transactions data/raw/HI-Small_Trans.csv   # optional, ~5 min
python -m api.export_snapshot            # static snapshots for the frontend

# 2. API
uvicorn api.main:app --port 8765         # http://localhost:8765/docs

# 3. Web
cd web && npm install && npm run dev     # http://localhost:5173 (proxies /api to :8765)

# Tests
pytest -q tests                          # cycle search on a tiny graph with a known answer
```

## Deploy (Render, free)

1. Push this repository to GitHub.
2. On Render: **New → Blueprint** and select the repository. `render.yaml` creates two services:
   - `aml-cycle-api`: a Python web service (`uvicorn api.main:app`);
   - `aml-cycle-web`: a static site built from `web/`, with its API URL wired in automatically.
3. Once both services are live, update the Live demo / API links at the top of this README with your Render URLs.

## Project structure

```
pipeline/   PySpark batch job: clean.py (6 layers + checks), cycles.py (self-joins),
            patterns.py, run.py (orchestration/export), marts.py (DuckDB), benchmark.py
api/        FastAPI app: db.py (DuckDB in memory), service.py (all SQL), main.py (routes)
data/processed/   small Parquet outputs served by the API (committed)
web/        React + TypeScript dashboard (based on satnaing/shadcn-admin, MIT)
tests/      pytest: cycle detection on a hand-built graph
```

## Data & limitations

- **Data:** [IBM Transactions for Anti Money Laundering](https://www.kaggle.com/datasets/ealtman2019/ibm-transactions-for-anti-money-laundering-aml), HI-Small subset (Altman et al., *Realistic Synthetic Financial Transactions for Anti-Money Laundering Models*, NeurIPS 2023 Datasets & Benchmarks), licence CDLA-Sharing-1.0. Raw files are not redistributed. Only aggregates and the accounts that appear in cycles are published.
- **The data is synthetic.** It comes from an agent-based simulator, and its labels are complete, which real banks never have. Rates and behaviour do not transfer 1:1 to real data.
- **Recall is low (~5%).** Round trips are one laundering typology among many.
- **The risk score uses whole-period counts** (a batch review setting). A real-time system would need trailing windows.

## Origin

This project started as an individual assignment for *Big Data Analytics in Finance* (topic RT04, round-trip detection). It was then rebuilt as a reproducible pipeline, API and dashboard, and extended from 3 days to the full 18-day dataset.
