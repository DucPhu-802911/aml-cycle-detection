# Model Card — Transaction-Level AML LightGBM Classifier

> **Reproducible training & evaluation script:** [`scripts/train_tx_model.py`](../scripts/train_tx_model.py)
> **Machine-readable evaluation:** [`data/processed/model_eval.json`](../data/processed/model_eval.json)
> **Frozen serving artifact:** [`data/processed/aml_lgbm_model.json`](../data/processed/aml_lgbm_model.json) (**0.740 MB**, 305 trees, pure-NumPy serving parity diff `0.00e+00`)
> **Leak-free feature engine (shared train & serve):** [`pipeline/tx_features.py`](../pipeline/tx_features.py)
> **Pure-NumPy scorer & Saabas reason codes:** [`pipeline/tx_scoring.py`](../pipeline/tx_scoring.py)

---

## 1. Model Overview & Intended Use

- **Task:** Binary transaction-level money-laundering triage (`Is Laundering ∈ {0, 1}`), replacing the weak 2–3 hop rule-based cycle detector (which achieved ~5.7%–7.0% transaction-level F1 against `Is Laundering` and < 1% F1 against `CYCLE` attempts; see [`docs/EVALUATION.md`](EVALUATION.md)).
- **Model family:** LightGBM GBDT binary classifier (`num_leaves=31`, `max_depth=7`, `min_data_in_leaf=100`, `learning_rate=0.05`, `feature_fraction=0.8`, `bagging_fraction=0.8`, `lambda_l1=1.0`, `lambda_l2=5.0`, `scale_pos_weight=1.0`, early-stopped on validation `average_precision` at **305 trees**).
- **Serving architecture:** Exported to a self-contained JSON flat-array tree format (`0.740 MB`, no pickle) evaluated by a pure-NumPy tree engine (`pipeline/tx_scoring.py`) with exact path-based Saabas feature contributions for per-alert plain-language reason codes. Verified against `lightgbm.Booster.predict` on 5,000 test transactions with **`0.00e+00` maximum absolute difference**. Designed to run inside Render Free's 512 MB RAM budget without `lightgbm`, `scipy`, `pandas`, or `pyspark` at serve time.
- **Intended use:** Analyst alert triage and research benchmarking on transaction logs matching the IBM AML schema. **Not** suitable as a standalone automated blocking system or for production compliance without institution-specific training data, calibration, and governance.

---

## 2. Training Data, Strict Temporal Split & Leakage Controls

### Dataset & Split (IBM AML HI-Small, CDLA-Sharing-1.0)

All **5,078,345** raw transactions (`HI-Small_Trans.csv`, 5,177 laundering = 0.1019%) are scored without whole-period hub filtering (dropping hubs by full-dataset degree would leak future information and silently discard 633 laundering rows).

The 10 active simulation days (`2022-09-01` .. `2022-09-10`, covering 99.978% of traffic) are split strictly chronologically by calendar day:

| Split | Days | Rows | Laundering (`y = 1`) | Base Rate | Role |
|---|---|---:|---:|---:|---|
| **Train (60%)** | `2022-09-01` .. `2022-09-06` | 3,248,921 | 2,530 | 0.0779% | Model fitting only |
| **Validation (20%)** | `2022-09-07` .. `2022-09-08` | 965,524 | 1,036 | 0.1073% | Early stopping & threshold selection (`τ = 0.345041`) |
| **Test — Headline (20%)** | `2022-09-09` .. `2022-09-10` | 862,792 | 956 | 0.1108% | Frozen out-of-time evaluation |
| *Drain-out tail (Days 11–18)* | `2022-09-11` .. `2022-09-18` | 1,108 | 655 | 59.12% | *Excluded from headline; reported separately* |
| *Drain-out tail (Days 12–18)* | `2022-09-12` .. `2022-09-18` | 712 | 423 | 59.41% | *Raw counterpart of 450-tx (93.6% laund.) clean tail; separate* |

### Strict Past-Only Features (70 features, `<= t`, zero labels)

Every feature for a transaction at timestamp `t` is computed in DuckDB (`pipeline/tx_features.py`) strictly from transactions with timestamp `<= t` over bounded windows (`1h`, `24h`, `7d`):

1. **Account in/out degree & amounts (1h / 24h / 7d):** sender outgoing and incoming, receiver incoming and outgoing (`src_out_*`, `dst_in_*`, `src_in_*`, `dst_out_*`).
2. **Counterparties & pair familiarity:** exact causal distinct counterparties over 1h / 24h / 7d via `+1/-1` interval sweeps (`src_unique_dst_*`, `dst_unique_src_*`, `src_unique_src_24h`, `dst_unique_dst_24h`), pair counts (`pair_cnt_24h`, `pair_cnt_7d`, `pair_is_new_7d`).
3. **Fan-in / fan-out bursts:** `src_fanout_burst_1h_24h`, `dst_fanin_burst_1h_24h`, `src_out_unique_ratio_24h`, `dst_in_unique_ratio_24h`.
4. **Round-trip & gather-scatter signals:** reverse-pair (`dst -> src`) counts, amount, minimum gap in hours, return ratio (`rev_pair_*`), pass-through count, gather-scatter product (`src_gather_scatter_24h`, `dst_gather_scatter_24h`), inflow-to-outflow amount match.
5. **Currency / format / bank-pair:** categorical `payment_format_id`, `is_ach`, `payment_currency_id`, `receiving_currency_id`, `is_cross_currency`, `fx_implied_ratio`, `is_same_bank`, `is_self_transfer`, `bank_pair_cnt_24h`.
6. **Amount novelty:** `log_amount_usd`, `amount_is_round`, `src_amt_vs_mean_7d`, `dst_amt_vs_mean_7d`, `src_amt_z_7d`.
7. **Time since last tx:** `src_sec_since_last_out`, `dst_sec_since_last_in`, `src_sec_since_last_in`, `hour_of_day`.
8. **Rolling in/out ratios:** `src_inout_cnt_ratio_24h`, `src_inout_amt_ratio_24h`, `src_inout_amt_ratio_7d`, `dst_inout_cnt_ratio_24h`, `dst_inout_amt_ratio_24h`.

**Automated leak verification:** `tests/test_tx_features.py` verifies bit-for-bit equality of all 70 past features (`ts <= t_cut`) when future rows (`ts > t_cut`) are shuffled, mutated, or deleted, as well as invariance to input row ordering under same-minute ties.

---

## 3. Headline Results — HI-Small Out-of-Time Test (Days 9–10)

Threshold **`τ = 0.345041`** was chosen strictly on Validation Days 7–8 (Validation PR-AUC **0.6477**, F1 **68.71%**, Precision **93.97%**, Recall **54.15%**) and frozen before scoring Test Days 9–10 (**862,792 tx**, **956 laundering**, base rate **0.1108%**):

### 3.1 Model vs. Baselines (HI-Small Test Days 9–10)

| Model / Baseline | PR-AUC | ROC-AUC | F1 @ val τ | Precision @ val τ | Recall @ val τ | P@100 | P@500 | P@1000 | Recall @ 100/d | Recall @ 250/d | Recall @ 500/d |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **LightGBM (70 past-only features)** | **0.5488** | **0.9814** | **60.03%** | **85.19%** | **46.34%** | **99.0%** | **87.4%** | **50.5%** | **20.71%** | **46.34%** | **53.35%** |
| Degree-only LightGBM (18 degree features) | 0.0753 | 0.8807 | 15.88% | 19.28% | 13.49% | 47.0% | 23.2% | 15.0% | 9.52% | 14.23% | 17.57% |
| Rule: 2–3 hop cycles (`<= 24h`, `τ = 0`) | — | — | 5.73% | 11.04% | 3.87% | — | — | — | — | — | — |
| Rule: 2–3 hop cycles + PIT (`>= 60`) | — | — | 5.28% | 89.66% | 2.72% | — | — | — | — | — | — |
| Amount-only (`log_amount_usd`) | 0.0021 | 0.7292 | 0.66% | 0.43% | 1.46% | 0.0% | 0.2% | 0.2% | 0.10% | 0.42% | 0.73% |
| Degree-only heuristic (`src_out + dst_in 24h`) | 0.0010 | 0.4219 | 0.30% | 0.16% | 3.97% | 0.0% | 0.0% | 0.0% | 0.10% | 0.10% | 0.10% |

*Notes:*
- At a realistic operational queue of **250 alerts/day** (500 alerts across 2 test days), LightGBM catches **443 of 956** laundering transactions (**46.34% recall**, **88.60% precision**, **800× lift** over base rate), compared with 14.23% recall for degree-only LightGBM and 0.42% recall for amount-only.
- Because only 956 positives exist in the entire 2-day test split, P@1000 is naturally bounded above by `956 / 1000 = 95.6%`; LightGBM captures **505 / 956 (52.82%)** in the top 1,000 rows out of 862,792.

### 3.2 HI-Small Drain-Out Tail (Reported Separately — Excluded from Headline)

Days 11–18 are a simulator drain-out artifact where normal background traffic nearly disappears (59.1% raw / up to 93.6% clean laundering rate):

| Tail Slice | Rows | Positives | Base Rate | PR-AUC | ROC-AUC | F1 @ τ | Precision @ τ | Recall @ τ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| HI-Small Days 11–18 (raw) | 1,108 | 655 | 59.12% | 0.9847 | 0.9757 | 88.83% | 98.69% | 80.76% |
| HI-Small Days 12–18 (raw; 450-tx clean tail) | 712 | 423 | 59.41% | 0.9889 | 0.9830 | 90.37% | 98.88% | 83.22% |

These tail figures are **not** representative of live traffic because almost any high-activity filter looks artificially strong at a ~60%–94% base rate.

---

## 4. Out-of-Sample Generalization — IBM AML LI-Small (Frozen Model, Zero Retraining)

Downloaded `IBM-AML-LI-Small.zip` (CDLA-Sharing-1.0, HuggingFace `LordNR/AMLGraphX-IBM-AML`) to `C:/Users/AD/Downloads/aml-data` outside git after verifying every zip entry for path traversal, absolute paths, and symlinks (`scripts/download_li_small.py`). Scored all **6,924,049** rows using the **frozen** HI-Small model (`aml_lgbm_model.json`, `τ = 0.345041`) with **zero retraining and zero threshold tuning**:

| LI-Small Slice | Rows | Positives | Base Rate | PR-AUC | ROC-AUC | F1 @ frozen τ | Prec. @ τ | Recall @ τ | P@100 | P@500 | P@1000 | Recall @ 100/d | Recall @ 250/d |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Active Days 1–10 (headline OOS)** | **6,923,826** | **3,431** | **0.0496%** | **0.2282** | **0.9749** | **28.31%** | **63.45%** | **18.22%** | **99.0%** | **88.4%** | **62.6%** | **18.30%** | **22.38%** |
| Days 9–10 (same calendar window) | 1,174,450 | 668 | 0.0569% | 0.1894 | 0.9658 | 26.30% | 50.21% | 17.81% | 76.0% | 27.8% | 16.6% | 17.52% | 22.01% |
| *Drain-out tail Days 11–17 (separate)* | *223* | *134* | *60.09%* | *0.9776* | *0.9629* | *83.98%* | *100.0%* | *72.39%* | *100.0%* | *60.1%†* | *60.1%†* | *100.0%* | *100.0%* |
| All 17 days (combined) | 6,924,049 | 3,565 | 0.0515% | 0.2546 | 0.9758 | 31.07% | 66.73% | 20.25% | 100.0% | 91.6% | 70.5% | 21.37% | 25.30% |

*† Only 223 rows exist in LI-Small Days 11–17 (`k_effective = 223`).*

### Honest Assessment of Out-of-Sample Transfer
1. **What transfers well:** Ranking discrimination remains strong (`ROC-AUC = 0.9749`), and top-of-queue analyst precision is very high (**P@100 = 99.0%** / 1,998× lift, **P@500 = 88.4%** / 1,784× lift, **P@1000 = 62.6%** / 1,263× lift across 6.92M transactions).
2. **What degrades:** PR-AUC drops from **0.5488 → 0.2282** and F1 at the frozen HI-Small cutoff drops from **60.03% → 28.31%** (recall **46.34% → 18.22%**). Three factors explain this honestly:
   - **Prevalence shift:** LI-Small has **2.2× lower** illicit prevalence (`0.0496%` vs `0.1108%` on HI-Small Test), which directly lowers PR-AUC and shifts optimal probability cutoffs downward.
   - **Cold-start early days:** LI-Small Active Days 1–10 includes Days 1–2 where 7-day rolling windows are still warming up, whereas HI-Small Test (Days 9–10) has a full 7-day trailing history.
   - **Simulator regime shift:** HI-Small and LI-Small come from different AMLworld simulator runs with distinct account populations and laundering-to-background ratios; deploying across institutions requires threshold recalibration (or local retraining) on labeled local alerts.

---

## 5. Top Feature Importance (LightGBM Gain) & Reason Codes

Top 12 features by LightGBM total split gain (full top-25 in `data/processed/model_eval.json`):

| Rank | Feature | Gain Share | Splits | Signal Family |
|---:|---|---:|---:|---|
| 1 | `is_ach` | 22.00% | 37 | Payment rail |
| 2 | `pair_cnt_7d` | 10.74% | 162 | Counterparty familiarity |
| 3 | `src_in_amt_7d` | 10.36% | 248 | Sender inflow (pass-through) |
| 4 | `src_sec_since_last_in` | 5.33% | 286 | Rapid relay / pass-through latency |
| 5 | `is_cross_currency` | 3.23% | 27 | Currency / FX corridor |
| 6 | `payment_format_id` | 3.17% | 85 | Payment rail |
| 7 | `dst_in_amt_1h` | 2.96% | 225 | Receiver 1h inflow burst |
| 8 | `src_out_cnt_1h` | 2.51% | 109 | Sender 1h velocity burst |
| 9 | `dst_sec_since_last_in` | 2.28% | 339 | Receiver inter-arrival cadence |
| 10 | `log_amount_usd` | 1.95% | 277 | Transaction amount |
| 11 | `src_out_amt_1h` | 1.86% | 223 | Sender 1h outflow burst |
| 12 | `rev_pair_min_gap_h` | 1.79% | 75 | Direct 2-hop round-trip gap |

Every scored transaction receives up to **3 plain-language reason codes** computed from exact tree-path (Saabas) log-odds contributions grouped into compliance categories (`PASS_THROUGH`, `PAYMENT_RAIL`, `RAPID_RELAY`, `ROUND_TRIP`, `FAN_OUT_BURST`, `FAN_IN_BURST`, `GATHER_SCATTER`, `AMOUNT_NOVELTY`, `COUNTERPARTY_NOVELTY`, `CURRENCY_CORRIDOR`, etc.). Example from HI-Small Test Rank #1 (`score = 99.83`, `Is Laundering = 1`):
- `PASS_THROUGH` (+3.63): *"Pass-through activity: sender received 3 & sent 2 tx in 24h"*
- `PAYMENT_RAIL` (+2.27): *"Uses ACH payment rail"*
- `RAPID_RELAY` (+2.09): *"Forwarded funds 0 min after last incoming transfer"*

---

## 6. Known Limitations & Risks

1. **Synthetic simulator bias (`is_ach` concentration):** In IBM AML HI-Small, 86.6% of raw laundering transactions use `ACH` (`is_ach` accounts for 22.0% of total LightGBM gain). Real financial institutions face laundering across wires, cash, crypto, and cards as well; this rail prior will NOT transfer 1:1 to non-IBM datasets.
2. **Cold-start history on uploaded CSVs:** When a user scores a small uploaded CSV via `POST /api/score` without prior history rows, 24h/7d trailing account features have limited context. Supplying up to 7 days of past context via `history` / `history_file` (or `is_history=true` rows) restores full feature quality.
3. **Prevalence & threshold calibration:** As shown on LI-Small, the fixed probability threshold (`0.345041`) loses recall when base rates change. Compliance teams should operate on a daily alert budget (top-K triage) or recalibrate thresholds on local validation data.
4. **No bank codes in the monitoring service:** `/api/v1` receives none, so each account gets a placeholder bank: `is_same_bank` is always 0, `bank_pair_cnt_24h` counts one account pair, and bank-corridor reasons are left out (see `docs/MONITORING.md` §7). `POST /api/score` and the published results use real bank codes.
5. **Stateless privacy guarantee:** `POST /api/score` enforces 5 MB / 20,000-row limits, strict per-row validation (HTTP 422), per-IP rate limiting (HTTP 429), `Cache-Control: no-store`, and performs all computation in an ephemeral in-memory DuckDB instance without storing uploaded transactions.
