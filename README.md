# RoundTrip AML — Multi-Typology Anti-Money Laundering Detection

[![CI](https://github.com/DucPhu-802911/aml-cycle-detection/actions/workflows/ci.yml/badge.svg)](https://github.com/DucPhu-802911/aml-cycle-detection/actions/workflows/ci.yml) [![Live Demo](https://img.shields.io/badge/Live%20Demo-aml--cycle--web.onrender.com-46E3B7?logo=render&logoColor=white)](https://aml-cycle-web.onrender.com)

**Can we detect money-laundering networks — round-trip cycles, fan-out structuring, and gather-scatter mules — across 5.08 million bank transactions with zero future leakage, and rank cases by real business impact?**

A production-style Medallion data pipeline (**PySpark → Parquet → dbt-duckdb**) over **5.08 million synthetic transactions** (IBM AML HI-Small) that runs three label-free AML detectors, scores cases with a **point-in-time (trailing 7-day)** explainable risk model, and serves an interactive **FastAPI + DuckDB + React** investigation dashboard with a live What-If Risk Simulator and 1-click SAR report export.

**Live demo:** https://aml-cycle-web.onrender.com · **API:** https://aml-cycle-api.onrender.com/docs

> Free hosting: the API sleeps after 15 minutes idle and takes ~30–60 s to wake up. The dashboard ships pre-computed static snapshots, so every main page and the What-If simulator load instantly while the API wakes up.

![Investigation desk: the highest risk cycle with its money flow, the alert queue and the detection figures](docs/screenshots/overview.png)

## Key Results

### Rule detectors (calibrated strictly on dev day `2022-09-05`, evaluated across 18 days)

| Metric | Result |
|---|---|
| Transactions processed | 5,078,345 raw → 4,034,373 after 6 cleaning layers (5 coded DQ assertions) |
| **Round-trip cycles** (2–3 hops, ≤ 24 h/step) | **1,322** two-hop · **63** three-hop · precision **11.1%** (**11.0×** baseline) · recall **5.1%** |
| **Fan-out structuring** (ACH ≥ 5 distinct recipients/day) | **565** alerts · precision **9.9%** (**13.0×** baseline) · recall **6.6%** |
| **Gather-scatter mule** (ACH ≥ 3 in & ≥ 2 out/day) | **76** alerts · precision **32.8%** (**22.1×** baseline · **292×** lift) · recall **3.4%** |
| **Combined multi-typology ensemble** | **2,026** alerts · precision **11.7%** (**23.0×** baseline) · recall **14.2%** (**2.8×** vs cycles alone) · **~$528.1M** USD laundering flow captured |
| **Point-in-time risk score** (trailing 7-day closed cycles, `end_ts <= t`) | Hold-out top 200 cases: **91.0%** laundering (outperforming whole-period batch **87.5%** vs **19.1%** random) |
| **dbt-duckdb Medallion tests** | **5** Silver/Gold models · **38** schema + singular PIT-integrity tests (`dbt build` on main in CI, dbt-tests job log of 2026-12-21: **PASS=43**, models + tests; job green again in [run 51082863339](https://github.com/DucPhu-802911/aml-cycle-detection/actions/runs/51082863339)) |

### Transaction model (LightGBM, 70 past-only features)

Trained on days 1–6, threshold frozen on days 7–8, then tested on days it had never seen
([docs/MODEL_CARD.md](docs/MODEL_CARD.md)):

| Test set | Laundering caught at 250 alerts/day | Recall at the frozen threshold | Precision at the frozen threshold | PR-AUC |
|---|---:|---:|---:|---:|
| **HI-Small, days 9–10** (862,792 transactions, 956 laundering) | **46.3%** (443 of 956, precision **88.6%**) | 46.3% | 85.2% | 0.549 |
| **LI-Small, days 1–10**, another simulated bank with less laundering, no retraining (6,923,826 transactions) | **22.4%** | 18.2% | 63.5% | 0.228 |

- The model does not carry over unchanged: on the second dataset it catches about half as much. A real bank would
  have to recalibrate or retrain it on its own cases.
- Do not read 14.2% → 46.3% as an improvement. The rules are scored on 18 days and the model on two; on those same
  two days the cycle rule alone catches 3.9%.
- All data is synthetic (IBM AML), with complete labels that a real bank never has.

## Transaction Monitoring Service (multi-tenant)

The same model and detectors also run as a multi-tenant service that a bank or fintech (first: the
NeoViet360 demo) can send transactions to. It targets free tiers and has not processed real bank traffic
([docs/MONITORING.md](docs/MONITORING.md), sender contract [docs/INTEGRATION.md](docs/INTEGRATION.md)):

- **Ingest API** (`POST /api/v1/transactions` for JSON, `POST /api/v1/transactions/csv` for CSV, API key per tenant): idempotent on the
  `Idempotency-Key` and on each transaction id; ISO 8601 timestamps with an explicit UTC offset (for example `+07:00`) at whole-second precision, and exact
  decimal amounts.
- **Scoring:** the LightGBM model scores each new eligible transaction against the account's point-in-time
  history; rows it cannot score (unsupported payment format, out-of-range amount) are stored and reported
  as `not_scored` with the reason.
- **Sanctions screening:** counterparties are checked against **OFAC SDN + UN** (20,643 entries on 2026-12-21, refreshed daily; threshold
  0.93; on a 100-query held-out test set built from the lists: query precision **1.00**, recall **0.92**,
  FPR **0.00**; ten of those queries also appear in unit tests, and recall without them is 0.905; p95
  **5.16 ms** per name measured locally). The
  list versions that screened every batch are recorded ([docs/SANCTIONS.md](docs/SANCTIONS.md)).
- **Hourly typology detection** (2–3 hop cycles, fan-out, pass-through) over a trailing window read
  point-in-time from PostgreSQL; alerts are deduplicated, and runs are recorded in an append-only log (a
  run that fails before its record is written can be missing from it).
- **Case management:** analysts sign in with Supabase Auth, open cases from alerts, add notes and propose a
  decision; a different reviewer approves or returns it (four-eyes, enforced in the database). An STR draft
  (JSON / Markdown) is exported for the compliance officer.
- **Security:** row-level security on every table, `SECURITY DEFINER` functions as the only entry points,
  ingest takes the tenant from the API key; the case API checks the tenant in the path against the signed-in
  user's membership and never trusts a tenant in the body; append-only audit.

## Architecture (Medallion: Bronze → Silver → Gold)

```mermaid
flowchart LR
  A[Bronze: HI-Small CSV<br/>5.08 M rows · 475.7 MB] --> B[Silver: PySpark batch<br/>6-layer cleaning<br/>Cycles · Fan-Out · Pass-Through]
  B --> C[(Parquet<br/>10 tables · 3.1 MB)]
  C --> D[Gold: dbt-duckdb<br/>5 models · 38 tests<br/>PIT 7d closed-cycle score]
  D --> E[Serving: FastAPI + DuckDB<br/>Docker · Render]
  E --> F[React · shadcn/ui<br/>Simulator · SAR · Graphs]
```

The heavy PySpark job never runs per request. The serving layer reads ~3 MB of Parquet into in-memory DuckDB inside a 512 MB free instance. Measured on a laptop without network time, the read endpoints take about 2–30 ms and the window sweep (`/api/sensitivity`) about 85 ms; the free Render instance is slower (0.8–1.0 s for the sweep, network included).

## Engineering Decisions Worth Discussing

- **Zero-leakage Point-in-Time scoring (`risk_score_pit`).** Replacing whole-period account repeat counts with a strict trailing 7-day window over **already-closed** cycles (`end_ts - 7 days .. end_ts`, since a cycle is knowable only when it closes) eliminates future leakage — enforced by the singular dbt test `assert_pit_closed_window_integrity` — and lifts hold-out Precision@200 from **87.5% → 91.0%**. Single-source-of-truth scoring logic lives in `pipeline/scoring.py`, and a parity test verifies `pipeline/marts.py` and `dbt` produce identical tables.
- **Multi-typology recall without sacrificing precision.** Adding ACH Fan-Out and Gather-Scatter Pass-Through detectors calibrated solely on `2022-09-05` nearly triples transaction recall (**5.1% → 14.2%**) while lifting ensemble precision (**11.1% → 11.7%**, **23×** the equal-budget amount baseline).
- **Bounded multi-step self-join + search once, filter forever.** Cycles are searched once at 72 h storing `max_gap_h`, so any window slider value `W ∈ [1, 72]` is an exact filter.
- **Empirical FX normalization.** Simulator USD exchange rates for all 15 currencies are derived directly from cross-currency rows in the dataset, enabling dollar-impact simulation alongside Precision/Recall.
- **Cleaning that drops 0 rows can still matter most.** Stripping leading zeros from bank codes (`010` → `10`) fixes a join that would otherwise match 0 of 515,088 transacting accounts (518,581 in `HI-Small_accounts.csv`); dropping 15 hub accounts (> 1,000 tx) bounds join fan-out with its exact recall cost (633 laundering tx) disclosed transparently.
- **Medallion data contracts (`dbt-duckdb`) + Docker.** Silver views and Gold marts are validated by 38 automated dbt tests in GitHub Actions CI alongside Python unit/parity tests and Vite production builds.

### Measured Spark Performance (`local[*]`, 14 cores, 8 GB driver)

| Experiment | Result |
|---|---|
| Scaling: 1 → 3 → 9 → 18 days | 3.1 s → 4.5 s → 10.1 s → 10.1 s (0.42 M → 4.03 M clean rows) |
| Caching the clean edge table | 65.1 s → 9.8 s (**6.6×**) |
| `spark.sql.shuffle.partitions` 200 → 16 | 27.7 s → 9.8 s (**2.8×**) |
| End-to-end batch (clean + cycles + multi-typology + export) | **82 s** |

## Dashboard Pages

| Page | What it shows |
|---|---|
| **Investigation desk** (home) | The highest risk cycle as a money-flow ring, the top of the alert queue, detection figures, a live window slider, recall by rule, and the way into every tool. There is no sidebar: `Ctrl K` finds any tool, cycle (`c3 289`) or account |
| **Cycle alerts & Risk simulator** | Point-in-Time (7d) vs Whole-period toggle, **live What-If weight & capacity simulator** with USD captured, analyst workload, and browser-saved case decisions |
| **Multi-typology** | Side-by-side Precision/Recall/USD lift across Round-Trip, Fan-Out, Gather-Scatter, and Combined Ensemble + filterable typology alerts |
| **Cycle explorer** | Server-side filtering, sorting, pagination and CSV export for all 4,232 cycles (≤ 72 h) |
| **Cycle detail & SAR** | Money-flow ring (`A → B → C → A`), 7-day and batch score breakdown, review decision, transaction trail, next case in the queue, and **1-click SAR (.md) download & clipboard export** |
| **Account lookup** | Investigator ego network, profile, cycles and transaction history |
| **Window sensitivity** | Precision / recall / baseline trade-off from 1 h to 72 h, cycles per day, payment formats and laundering schemes |
| **Data pipeline** | Bronze → Silver → Gold Medallion architecture, 6-layer cleaning funnel, dbt-duckdb model/test catalog, Spark benchmarks |

| | |
|---|---|
| ![Cycle alerts — PIT vs Batch toggle + What-If simulator](docs/screenshots/alerts.png) | ![Multi-typology — recall 5.1% → 14.2%, $528M captured](docs/screenshots/typologies.png) |
| ![Cycle C3-00289 — A → B → C → A flow, PIT/Batch score, SAR export](docs/screenshots/cycle-detail.png) | ![Data pipeline — Medallion + dbt-duckdb 38 tests](docs/screenshots/pipeline.png) |

On a phone, tables become stacked rows and the ring gets its own drawing. Light and dark themes.

![Home and cycle detail on a phone](docs/screenshots/phone.png)

## Run Locally

### Option A — 1-command Docker Compose (API + Web)
```bash
docker compose up --build
# Web: http://localhost:8080  |  API docs: http://localhost:8765/docs
```

### Option B — Full Developer & Batch Setup
Requirements: Python 3.12, Java 17 (for Spark only), Node 20+.

```bash
python -m venv .venv && .venv/Scripts/activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# 1. Batch pipeline (optional: data/processed is committed)
# Point AML_RAW_DATA_DIR at your read-only HI-Small directory (never copy raw CSVs into the repo):
#   set AML_RAW_DATA_DIR=C:/path/to/hi-small
python -m pipeline.run --raw-dir "$AML_RAW_DATA_DIR"
python -m pipeline.marts                           # DuckDB: cycle marts + PIT 7d closed-cycle risk score
python -m api.export_snapshot                      # static snapshots for instant frontend load

# 1b. Reproducible raw data profile & detection quality evaluation (DuckDB, no Spark required)
python scripts/profile_hi_small.py --raw-dir "$AML_RAW_DATA_DIR"
python scripts/evaluate_detection.py --raw-dir "$AML_RAW_DATA_DIR"

# 2. dbt-duckdb Medallion build & tests (43 nodes: 5 models + 38 tests)
pip install dbt-duckdb
cd dbt && dbt build --profiles-dir . && cd ..

# 3. API & Web
uvicorn api.main:app --port 8765                   # http://localhost:8765/docs
cd web && npm install && npm run dev               # http://localhost:5173

# 4. Unit tests (PySpark cycles + multi-typology)
pytest -q tests
```

## Deploy (Render, free)

1. Push this repository to GitHub.
2. On Render: **New → Blueprint** and select the repository. [render.yaml](render.yaml) creates `aml-cycle-api` (Python) and `aml-cycle-web` (Static CDN) automatically.
3. Monitoring service (optional): set `AML_SUPABASE_URL`, `AML_SUPABASE_SERVICE_ROLE_KEY` and `AML_SUPABASE_ANON_KEY` on the API, `VITE_AML_SUPABASE_URL` and `VITE_AML_SUPABASE_ANON_KEY` on the web build, and the repository secrets `AML_SUPABASE_URL` / `AML_SUPABASE_SERVICE_ROLE_KEY` for hourly detection. Without them the research dashboard works as before; a valid monitoring request that needs the database then answers 503 (requests with a missing key, token or header are refused first with 400/401/415). For ingest only, the API can use `AML_DATABASE_URL` (direct PostgreSQL) instead of the Supabase pair; that needs `psycopg`, which `api/requirements.txt` does not install, and analyst sign-in still needs `AML_SUPABASE_URL` and `AML_SUPABASE_ANON_KEY`.

## Data & Limitations

- **Data & profiling:** [IBM Transactions for Anti Money Laundering](https://www.kaggle.com/datasets/ealtman2019/ibm-transactions-for-anti-money-laundering-aml), HI-Small subset (Altman et al., NeurIPS 2023), licence CDLA-Sharing-1.0. Raw files are not redistributed; only small analytical tables are committed. See [docs/DATA_PROFILE.md](docs/DATA_PROFILE.md) for the raw dataset profile (including the 10-day active window vs 8-day simulator drain-out tail) and artifact audit.
- **Synthetic simulator:** Labels are complete, which real banks never have; absolute precision/recall rates do not transfer 1:1 to production banking data.
- **Monitoring API without bank codes:** `/api/v1` receives no bank codes, so the model's bank features are placeholders there ([details](docs/MODEL_CARD.md)); the dashboard and `POST /api/score` use real ones.
- **Honest detection limits:** See [docs/EVALUATION.md](docs/EVALUATION.md) for full metrics and 60%/40% chronological time splits. Against the 54 labeled `CYCLE` attempts in `HI-Small_Patterns.txt` (31 of which span 4–12 hops), exact transaction-set match precision is **0.43%** at 24 h (6/54 recall, F1 0.83%) and **0.47%** at 72 h (20/54 recall, F1 0.93%); most laundering cycles detected come from accounts reused across other typologies. Even with three typologies combined (14.2% clean recall), rules serve as a high-precision prioritisation layer rather than a stand-alone detector.

## License

The code is released under the [MIT License](LICENSE). The IBM dataset, the OFAC and UN lists, the admin template in `web/` and third-party packages keep their own terms.
