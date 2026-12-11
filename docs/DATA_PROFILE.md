# IBM AML HI-Small Raw Data Profile

> Reproducible script: [`scripts/profile_hi_small.py`](../scripts/profile_hi_small.py).
> Configure the read-only raw dataset path via `AML_RAW_DATA_DIR` (or `--raw-dir`):
> ```bash
> python scripts/profile_hi_small.py --raw-dir <path-to-hi-small-dir>
> ```
> Raw files are never copied into the repository or git. All figures below were measured directly from the raw files using DuckDB with explicit 11-column names (required because `HI-Small_Trans.csv` contains **two columns both named `Account`**).

## 1. Raw Files & Schema

| File | Size (bytes) | Size (MB / MiB) | Rows | Header / Structure |
|---|---:|---:|---:|---|
| `HI-Small_Trans.csv` | 475,664,283 | 475.66 MB (453.63 MiB) | 5,078,345 | `Timestamp, From Bank, Account, To Bank, Account, Amount Received, Receiving Currency, Amount Paid, Payment Currency, Payment Format, Is Laundering` |
| `HI-Small_accounts.csv` | 34,053,187 | 34.05 MB (32.48 MiB) | 518,581 | `Bank Name, Bank ID, Account Number, Entity ID, Entity Name` |
| `HI-Small_Patterns.txt` | 323,844 | 0.32 MB (0.31 MiB) | 370 attempts / 3,209 tx lines | `BEGIN LAUNDERING ATTEMPT - <TYPE>[: <DESC>]` ... `END LAUNDERING ATTEMPT` |

- **Duplicate header column:** `HI-Small_Trans.csv` declares `Account` twice (positions 3 and 5 for sender and receiver). Readers must supply explicit column names (`From Account`, `To Account`).
- **Bank code formatting:** `HI-Small_Trans.csv` zero-pads bank codes (e.g. `010`), whereas `HI-Small_accounts.csv` stores unpadded integer strings (`10`). Without integer normalization, **0 of 515,088** transacting accounts match `HI-Small_accounts.csv`. With integer normalization, **515,088 of 515,088** match (**0 orphan accounts**).

## 2. Core Counts, Date Range & Laundering Rate

| Metric | Raw `HI-Small_Trans.csv` | Recomputed Clean (L6, DuckDB) |
|---|---:|---:|
| Total transactions | 5,078,345 | 4,034,373 |
| Exact duplicate rows | 9 | 0 |
| Failed type casts / nulls | 0 | 0 |
| Non-positive amounts (`<= 0`) | 0 | 0 |
| Self-transfers (`src == dst`) | 591,212 (11 laundering) | 0 |
| Hub accounts dropped (`deg > 1,000`) | 15 accounts (452,751 rows, 633 laundering) | — |
| Laundering transactions (`Is Laundering = 1`) | 5,177 | 4,533 |
| Laundering rate | 0.101943% (1 in 981) | 0.112359% (1 in 890) |
| Cross-currency transactions | 72,170 (1.42%) | — |
| Timestamp range | `2022-09-01 00:00:00` → `2022-09-18 16:18:00` | `2022-09-01 00:00:00` → `2022-09-18 16:18:00` |
| Distinct calendar days | 18 | 18 |
| Distinct banks (raw string / normalized) | 30,528 / 30,470 | — |
| Distinct accounts (normalized `bank_account`) | 515,088 (515,080 account numbers without bank) | 419,097 |
| Accounts directory (`HI-Small_accounts.csv`) | 518,581 accounts · 30,470 banks (20,053 bank names) · 166,207 entities | 3,930 published in `accounts.parquet` (cycle participants only) |

### Daily Volume & Simulator Tail Structure

The 18 calendar days split sharply into **10 active simulation days** (`2022-09-01` to `2022-09-10`, 5,077,237 raw rows = **99.978%** of all traffic, 0.089% laundering) and an **8-day drain-out tail** (`2022-09-11` to `2022-09-18`, 1,108 raw rows = **0.022%** of traffic, **59.1%** raw laundering / **82.5%** clean laundering):

| Day | Raw Transactions | Raw Laundering | Raw Laundering Rate |
|---|---:|---:|---:|
| `2022-09-01` | 1,114,921 | 322 | 0.0289% |
| `2022-09-02` | 754,449 | 408 | 0.0541% |
| `2022-09-03` | 207,382 | 391 | 0.1885% |
| `2022-09-04` | 207,430 | 407 | 0.1962% |
| `2022-09-05` | 482,650 | 471 | 0.0976% |
| `2022-09-06` | 482,089 | 531 | 0.1101% |
| `2022-09-07` | 482,751 | 497 | 0.1030% |
| `2022-09-08` | 482,773 | 539 | 0.1116% |
| `2022-09-09` | 654,467 | 514 | 0.0785% |
| `2022-09-10` | 208,325 | 442 | 0.2122% |
| `2022-09-11` | 396 | 232 | 58.5859% |
| `2022-09-12` | 281 | 170 | 60.4982% |
| `2022-09-13` | 184 | 106 | 57.6087% |
| `2022-09-14` | 121 | 70 | 57.8512% |
| `2022-09-15` | 46 | 28 | 60.8696% |
| `2022-09-16` | 46 | 26 | 56.5217% |
| `2022-09-17` | 23 | 15 | 65.2174% |
| `2022-09-18` | 11 | 8 | 72.7273% |

## 3. Currencies (15 Distinct)

Both `Payment Currency` and `Receiving Currency` share the same 15 currencies (with 72,170 cross-currency rows). Below is the raw `Payment Currency` distribution:

| Payment Currency | Raw Transactions | Raw Laundering | Laundering Rate |
|---|---:|---:|---:|
| US Dollar | 1,895,172 | 1,912 | 0.1009% |
| Euro | 1,168,297 | 1,372 | 0.1174% |
| Swiss Franc | 234,860 | 193 | 0.0822% |
| Yuan | 213,752 | 184 | 0.0861% |
| Shekel | 192,184 | 95 | 0.0494% |
| Rupee | 190,202 | 167 | 0.0878% |
| UK Pound | 180,738 | 132 | 0.0730% |
| Yen | 155,209 | 155 | 0.0999% |
| Ruble | 155,178 | 133 | 0.0857% |
| Bitcoin | 146,066 | 56 | 0.0383% |
| Canadian Dollar | 140,042 | 128 | 0.0914% |
| Australian Dollar | 136,769 | 127 | 0.0929% |
| Mexican Peso | 110,159 | 92 | 0.0835% |
| Saudi Riyal | 89,014 | 374 | 0.4202% |
| Brazil Real | 70,703 | 57 | 0.0806% |

## 4. Payment Formats (7 Raw → 6 Clean)

| Payment Format | Raw Transactions | Raw Laundering | Raw Laundering Rate | Clean (`payment_formats.parquet`) Tx | Clean Laundering |
|---|---:|---:|---:|---:|---:|
| Cheque | 1,864,331 | 324 | 0.0174% | 1,644,567 | 23 |
| Credit Card | 1,323,324 | 206 | 0.0156% | 1,184,468 | 0 |
| ACH | 600,797 | 4,483 | 0.7462% | 529,446 | 4,472 |
| Cash | 490,891 | 108 | 0.0220% | 398,164 | 0 |
| Reinvestment | 481,056 | 0 | 0.0000% | *(dropped at L5)* | *(dropped at L5)* |
| Wire | 171,855 | 0 | 0.0000% | 171,060 | 0 |
| Bitcoin | 146,091 | 56 | 0.0383% | 106,668 | 38 |

Two structural effects of cleaning stand out:
1. All 481,056 `Reinvestment` rows are self-transfers (`src == dst`) and are removed completely at L5, leaving 6 payment formats in `payment_formats.parquet`.
2. Removing the 15 Bank-70 hub accounts at L6 drops **633** laundering transactions — eliminating **100%** of `Credit Card` (206 → 0) and `Cash` (108 → 0) laundering and **92.9%** of `Cheque` laundering (324 → 23), while leaving `ACH` laundering almost untouched (4,483 → 4,472).

## 5. Laundering Patterns (`HI-Small_Patterns.txt`)

`HI-Small_Patterns.txt` contains **370** labeled laundering attempts spanning **3,209** distinct transactions (0 malformed headers; 3,198 of 3,209 survive cleaning in `patterns.parquet`). Notably, **1,968** raw transactions with `Is Laundering = 1` (38.0% of all 5,177 laundering rows) are **not** listed in `HI-Small_Patterns.txt`.

| Typology | Attempts | Transaction Lines | Distinct Transactions |
|---|---:|---:|---:|
| `CYCLE` | 54 | 287 | 287 |
| `GATHER-SCATTER` | 51 | 716 | 716 |
| `BIPARTITE` | 49 | 263 | 263 |
| `FAN-OUT` | 48 | 342 | 342 |
| `SCATTER-GATHER` | 44 | 626 | 626 |
| `STACK` | 43 | 466 | 466 |
| `RANDOM` | 41 | 191 | 191 |
| `FAN-IN` | 40 | 318 | 318 |
| **Total** | **370** | **3,209** | **3,209** |

### `CYCLE` Attempts by Hop Count

Only **23 of 54** `CYCLE` attempts (42.6% of attempts; 55 of 287 transactions = 19.2%) have 2–3 hops; the remaining **31 attempts** (232 transactions = 80.8%) have 4–12 hops and are structurally outside a 2–3 hop detector:

| `pattern_desc` (and exact tx count) | Attempts | Transactions | Detectable by 2–3 hop search? |
|---|---:|---:|---|
| `Max 2 hops` (2 tx) | 14 | 28 | Yes |
| `Max 3 hops` (3 tx) | 9 | 27 | Yes |
| `Max 4 hops` (4 tx) | 7 | 28 | No |
| `Max 5 hops` (5 tx) | 3 | 15 | No |
| `Max 6 hops` (6 tx) | 1 | 6 | No |
| `Max 7 hops` (7 tx) | 5 | 35 | No |
| `Max 8 hops` (8 tx) | 4 | 32 | No |
| `Max 10 hops` (10 tx) | 6 | 60 | No |
| `Max 11 hops` (11 tx) | 4 | 44 | No |
| `Max 12 hops` (12 tx) | 1 | 12 | No |
| **Total** | **54** | **287** | **23 / 54 attempts (55 / 287 tx)** |

## 6. Mismatches vs Repo Artifacts (`data/processed/*.json`, `README.md`, `web/`)

Our independent DuckDB cleaning funnel matches `data/processed/pipeline_meta.json` **row-for-row** (`5,078,345 → 5,078,336 → 4,487,124 → 4,034,373`; laundering `5,177 → 5,166 → 4,533`; `419,097` clean accounts; `15` hubs; `0` orphans). However, comparing the raw dataset against `data/processed/*.json`, `README.md`, and `web/` uncovered the following mismatches:

1. **`time_range` shifted by +7 hours in `data/processed/pipeline_meta.json`:**
   - Raw `HI-Small_Trans.csv` and clean `cycle_edges.parquet` span **`2022-09-01 00:00:00` to `2022-09-18 16:18:00`**.
   - `data/processed/pipeline_meta.json` reports **`["2022-09-01 07:00:00", "2022-09-18 23:18:00"]`** — shifted +7 hours because `pipeline/run.py` collected Spark UTC `Timestamp` values into Python local `datetime` (UTC+7) via `.first()` and stringified them instead of formatting in UTC with `F.date_format`.
2. **Account count mismatch in `README.md` (`225k` claimed vs `518,581` actual):**
   - `README.md` claims bank-code normalization *"fixes a join that would otherwise match 0 of 225k accounts"*.
   - Actual counts: **`HI-Small_accounts.csv` has 518,581 accounts**, **`HI-Small_Trans.csv` uses 515,088 distinct accounts**, and **clean L6 data has 419,097 accounts** (0 of 515,088 match without normalization).
3. **Parquet table count mismatch in `README.md` (`11 tables` claimed vs `10` actual):**
   - `README.md` architecture diagram lists *"Parquet 11 tables · ~3 MB"*.
   - `data/processed/` actually contains **10 Parquet tables** totaling **3.06 MB** (`accounts`, `account_transactions`, `baseline_rank`, `cycle_edges`, `cycles`, `daily`, `patterns`, `payment_formats`, `typology_alerts`, `typology_summary`), plus 2 JSON files (`pipeline_meta.json`, `benchmark.json`).
4. **Raw CSV size notation (`476 MB` vs `475.66 MB` / `453.63 MiB`):**
   - `README.md` and `web/src/features/pipeline/index.tsx` state `476 MB raw`. Exact size of `HI-Small_Trans.csv` is **475,664,283 bytes** (475.66 MB decimal / 453.63 MiB binary).
5. **Payment formats omitted in clean table (`7` raw vs `6` in `payment_formats.parquet`):**
   - `payment_formats.parquet` reports 6 formats (`Reinvestment` is absent because 100% of its 481,056 raw rows are self-transfers dropped at L5), and does not disclose that L6 hub removal drops 100% of `Credit Card` and `Cash` laundering rows.
6. **Stale/contradictory claims about risk scoring (`web/src/features/about/index.tsx` & `README.md`):**
   - `web/src/features/about/index.tsx` claims *"Risk score uses whole-period counts (batch review setting); a real-time system would need trailing windows"*, contradicting the implemented PIT trailing 7-day score in `README.md`, `pipeline/marts.py`, `dbt`, and the Alert Queue UI.
   - `README.md` and `web/src/features/cycles/detail.tsx` describe the PIT window as `start_ts - 7 days .. start_ts` (the A2 point-in-time leakage bug, since cycles are only knowable once they close at `end_ts`).
7. **Unmodeled 18-day tail structure in `README.md`:**
   - `README.md` summarizes evaluation as *"evaluated across 18 days"* without noting that 99.978% of transactions occur in days 1–10 and days 11–18 are a 1,108-row simulator drain-out tail with a 59.1% raw (82.5% clean) laundering rate.
