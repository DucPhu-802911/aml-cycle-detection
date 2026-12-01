# RoundTrip AML — Multi-Typology Anti-Money Laundering Detection

[![CI](https://github.com/DucPhu-802911/aml-cycle-detection/actions/workflows/ci.yml/badge.svg)](https://github.com/DucPhu-802911/aml-cycle-detection/actions/workflows/ci.yml) [![Live Demo](https://img.shields.io/badge/Live%20Demo-aml--cycle--web.onrender.com-46E3B7?logo=render&logoColor=white)](https://aml-cycle-web.onrender.com)

**Can we detect money-laundering networks — round-trip cycles, fan-out structuring, and gather-scatter mules — across 5.08 million bank transactions with zero future leakage, and rank cases by real business impact?**

A production-style Medallion data pipeline (**PySpark → Parquet → dbt-duckdb**) over **5.08 million synthetic transactions** (IBM AML HI-Small) that runs three label-free AML detectors, scores cases with a **point-in-time (trailing 7-day)** explainable risk model, and serves an interactive **FastAPI + DuckDB + React** investigation dashboard with a live What-If Risk Simulator and 1-click SAR report export.

**Live demo:** https://aml-cycle-web.onrender.com · **API:** https://aml-cycle-api.onrender.com/docs

> Free hosting: the API sleeps after 15 minutes idle and takes ~30–60 s to wake up. The dashboard ships pre-computed static snapshots, so every main page and the What-If simulator load instantly while the API wakes up.

![Overview](docs/screenshots/overview.png)

## Key Results (all rules calibrated strictly on dev day `2022-09-05`, evaluated across 18 days)

| Metric | Result |
|---|---|
| Transactions processed | 5,078,345 raw → 4,034,373 after 6 cleaning layers (5 coded DQ assertions) |
| **Round-trip cycles** (2–3 hops, ≤ 24 h/step) | **1,322** two-hop · **63** three-hop · precision **11.1%** (**11.0×** baseline) · recall **5.1%** |
| **Fan-out structuring** (ACH ≥ 5 distinct recipients/day) | **565** alerts · precision **9.9%** (**13.0×** baseline) · recall **6.6%** |
| **Gather-scatter mule** (ACH ≥ 3 in & ≥ 2 out/day) | **76** alerts · precision **32.8%** (**22.1×** baseline · **292×** lift) · recall **3.4%** |
| **Combined multi-typology ensemble** | **2,026** alerts · precision **11.7%** (**23.0×** baseline) · recall **14.2%** (**2.8×** vs cycles alone) · **~$528.1M** USD laundering flow captured |
| **Point-in-time risk score** (trailing 7-day, zero leakage) | Hold-out top 200 cases: **90.0%** laundering (outperforming whole-period batch **87.5%** vs **19.1%** random) |
| **dbt-duckdb Medallion tests** | **5** Silver/Gold models · **32** automated schema + singular zero-leakage tests (**37/37 pass** in CI) |

## Architecture (Medallion: Bronze → Silver → Gold)

```mermaid
flowchart LR
  A[Bronze: HI-Small CSV<br/>5.08 M rows · 476 MB] --> B[Silver: PySpark batch<br/>6-layer cleaning<br/>Cycles · Fan-Out · Pass-Through]
  B --> C[(Parquet<br/>11 tables · ~3 MB)]
  C --> D[Gold: dbt-duckdb<br/>5 models · 32 tests<br/>PIT 7d risk score]
  D --> E[Serving: FastAPI + DuckDB<br/>Docker · Render]
  E --> F[React · shadcn/ui<br/>Simulator · SAR · Graphs]
```

The heavy PySpark job never runs per request. The serving layer reads ~3 MB of Parquet into in-memory DuckDB, responding in <100 ms inside a 512 MB free instance.

## Engineering Decisions Worth Discussing

- **Zero-leakage Point-in-Time scoring (`risk_score_pit`).** Replacing whole-period account repeat counts with a strict trailing 7-day window (`start_ts - 7 days .. start_ts`) eliminates future leakage — enforced by the singular dbt test `assert_pit_never_exceeds_batch` — and actually improves hold-out Precision@200 from **87.5% → 90.0%**.
- **Multi-typology recall without sacrificing precision.** Adding ACH Fan-Out and Gather-Scatter Pass-Through detectors calibrated solely on `2022-09-05` nearly triples transaction recall (**5.1% → 14.2%**) while lifting ensemble precision (**11.1% → 11.7%**, **23×** the equal-budget amount baseline).
- **Bounded multi-step self-join + search once, filter forever.** Cycles are searched once at 72 h storing `max_gap_h`, so any window slider value `W ∈ [1, 72]` is an exact filter.
- **Empirical FX normalization.** Simulator USD exchange rates for all 15 currencies are derived directly from cross-currency rows in the dataset, enabling dollar-impact simulation alongside Precision/Recall.
- **Cleaning that drops 0 rows can still matter most.** Stripping leading zeros from bank codes (`010` → `10`) fixes a join that would otherwise match 0 of 225k accounts; dropping 15 hub accounts (> 1,000 tx) bounds join fan-out with its exact recall cost (633 laundering tx) disclosed transparently.
- **Medallion data contracts (`dbt-duckdb`) + Docker.** Silver views and Gold marts are validated by 32 automated dbt tests in GitHub Actions CI alongside PySpark unit tests and Vite production builds.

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
| **Overview** | Executive Summary & 1-click jump to the top 3-hop laundering case, KPIs, daily trends, baseline comparison, payment formats |
| **Alert queue & Simulator** | Point-in-Time (7d) vs Whole-period toggle, **live What-If weight & capacity simulator** with USD captured, analyst workload, and browser-saved case decisions |
| **Multi-typology** | Side-by-side Precision/Recall/USD lift across Round-Trip, Fan-Out, Gather-Scatter, and Combined Ensemble + filterable typology alerts |
| **Cycle explorer** | Server-side filtering, sorting, pagination and CSV export for all 4,232 cycles (≤ 72 h) |
| **Cycle detail & SAR** | Interactive money-flow graph (`A → B → C → A`), dual PIT/Batch score breakdown, and **1-click SAR (.md) download & clipboard export** |
| **Account lookup** | Investigator ego network, profile, cycles and transaction history |
| **Window sensitivity** | Precision / recall / baseline trade-off from 1 h to 72 h |
| **Data pipeline** | Bronze → Silver → Gold Medallion architecture, 6-layer cleaning funnel, dbt-duckdb model/test catalog, Spark benchmarks |

| | |
|---|---|
| ![Alert queue — PIT vs Batch toggle + What-If simulator](docs/screenshots/alerts.png) | ![Multi-typology — recall 5.1% → 14.2%, $528M captured](docs/screenshots/typologies.png) |
| ![Cycle C3-00289 — A → B → C → A flow, PIT/Batch score, SAR export](docs/screenshots/cycle-detail.png) | ![Data pipeline — Medallion + dbt-duckdb 32 tests](docs/screenshots/pipeline.png) |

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
python -m pipeline.run --transactions data/raw/HI-Small_Trans.csv \
    --accounts data/raw/HI-Small_accounts.csv --patterns data/raw/HI-Small_Patterns.txt
python -m pipeline.marts                           # DuckDB: cycle marts + PIT 7d risk score
python -m api.export_snapshot                      # static snapshots for instant frontend load

# 2. dbt-duckdb Medallion build & tests (37/37 checks)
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

## Data & Limitations

- **Data:** [IBM Transactions for Anti Money Laundering](https://www.kaggle.com/datasets/ealtman2019/ibm-transactions-for-anti-money-laundering-aml), HI-Small subset (Altman et al., NeurIPS 2023), licence CDLA-Sharing-1.0. Raw files are not redistributed; only small analytical tables are committed.
- **Synthetic simulator:** Labels are complete, which real banks never have; absolute precision/recall rates do not transfer 1:1 to production banking data.
- **Recall trade-off:** Even with three typologies combined (14.2% recall), rules serve as a high-precision prioritisation layer alongside broader transaction monitoring models.
