# Detection Quality Evaluation

> Reproducible script: [`scripts/evaluate_detection.py`](../scripts/evaluate_detection.py)
> Machine-readable output: [`data/processed/evaluation.json`](../data/processed/evaluation.json)
> ```bash
> python scripts/evaluate_detection.py --raw-dir <path-to-hi-small-dir>
> ```

## 1. Exact Matching Rules

To avoid ambiguous accounting between cycle alerts, transaction labels, and multi-transaction schemes in `HI-Small_Patterns.txt`, every metric in this report uses one of four explicit rules:

1. **Rule M1 — Exact `CYCLE` Attempt Match (primary for `HI-Small_Patterns.txt` `CYCLE` schemes):**
   A detected cycle $c$ with transaction ID set $T(c)$ ($|T(c)| \in \{2, 3\}$) matches a ground-truth attempt $p$ with transaction ID set $T(p)$ if and only if **$T(c) = T(p)$** (exact transaction-set equality, equivalent to `cycle_key` equality).
   - Precision $= \text{matched attempts} / \text{detected cycles}$; Recall $= \text{matched attempts} / \text{total attempts in scope}$.
2. **Rule M2 — Partial Overlap Attempt Match:**
   A pattern attempt $p$ is overlap-matched if at least one transaction in $p$ appears in any detected cycle in scope: $|T(p) \cap \bigcup_c T(c)| \ge 1$.
3. **Rule M3 — Transaction-Level Match:**
   A transaction `tx_id` is flagged iff it appears in at least one detected cycle in scope. Evaluated against `Is Laundering = 1` (clean denominator: **4,533**; raw denominator: **5,177**) and against each typology's clean transaction set in `HI-Small_Patterns.txt`.
4. **Rule M4 — Cycle-Level `Is Laundering` Match & Time-Split Attribution:**
   - **Strict (`is_laundering`):** every step in the cycle has `Is Laundering = 1` (`laundering_steps == hops`).
   - **Any-step:** at least one step has `Is Laundering = 1` (`laundering_steps >= 1`).
   - **Time-split assignment:** every cycle and every pattern attempt is assigned strictly by its **closing calendar day** (`end_day = YYYY-MM-DD` of its maximum transaction timestamp), preventing future-closure leakage across the train/test boundary.

---

## 2. Full-Dataset Detection Quality

### 2.1 Against `CYCLE` Attempts in `HI-Small_Patterns.txt`

As a standalone detector of the simulator's labeled `CYCLE` attempts, the 2–3 hop bounded cycle rule has **very low precision (< 0.5%) and low F1 (< 1%)**:

| Target Set | Window | Matching Rule | TP | Predicted | Actual | Precision | Recall | F1 |
|---|---|---|---:|---:|---:|---:|---:|---:|
| All `CYCLE` attempts (2–12 hops) | `<= 24h` | M1 Exact tx-set | 6 | 1,385 | 54 | 0.43% | 11.11% | 0.83% |
| All `CYCLE` attempts (2–12 hops) | `<= 24h` | M2 Any-tx overlap | 16 | — | 54 | — | 29.63% | — |
| 2–3 hop `CYCLE` attempts only | `<= 24h` | M1 Exact tx-set | 6 | 1,385 | 23 | 0.43% | 26.09% | 0.85% |
| 2–3 hop `CYCLE` attempts only | `<= 24h` | M2 Any-tx overlap | 14 | — | 23 | — | 60.87% | — |
| All `CYCLE` attempts (2–12 hops) | `<= 72h` | M1 Exact tx-set | 20 | 4,232 | 54 | 0.47% | 37.04% | 0.93% |
| All `CYCLE` attempts (2–12 hops) | `<= 72h` | M2 Any-tx overlap | 24 | — | 54 | — | 44.44% | — |
| 2–3 hop `CYCLE` attempts only | `<= 72h` | M1 Exact tx-set | 20 | 4,232 | 23 | 0.47% | 86.96% | 0.94% |
| 2–3 hop `CYCLE` attempts only | `<= 72h` | M2 Any-tx overlap | 21 | — | 23 | — | 91.30% | — |

**Why the `CYCLE`-attempt numbers are so low:**
1. **Hop ceiling:** 31 of the 54 `CYCLE` attempts (57.4% of attempts, 232 of 287 `CYCLE` transactions = 80.8%) have **4 to 12 hops** and can never match a 2–3 hop search.
2. **Inter-step latency:** Among the 23 2–3 hop `CYCLE` attempts, **17** have a step gap exceeding 24 hours (only 6 close with `max_gap_h <= 24h`), and **3** exceed 72 hours (73–79h).
3. **Background & cross-typology loops:** At `<= 24h`, 1,379 of the 1,385 detected cycles are *not* exact `CYCLE` attempts — 1,053 contain zero laundering steps, and 265 fully-laundering cycles arise from *other* laundering typologies whose accounts trade back and forth.

### 2.2 Against `Is Laundering` Labels

| Slice | Window | Detected Cycles | All-Steps Laund. Cycles (Prec.) | Any-Step Laund. Cycles (Prec.) | Flagged Tx | Tx TP | Tx Precision | Tx Recall (Clean 4,533) | Tx F1 (Clean) | Tx Recall (Raw 5,177) | Tx F1 (Raw) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| All (2–3 hops) | `<= 24h` | 1,385 | 271 (19.57%) | 332 (23.97%) | 2,086 | 231 | 11.07% | 5.10% | 6.98% | 4.46% | 6.36% |
| 2-hop only | `<= 24h` | 1,322 | 224 (16.94%) | 281 (21.26%) | 2,063 | 216 | 10.47% | 4.77% | 6.55% | — | — |
| 3-hop only | `<= 24h` | 63 | 47 (74.60%) | 51 (80.95%) | 92 | 54 | 58.70% | 1.19% | 2.34% | — | — |
| All (2–3 hops) | `<= 72h` | 4,232 | 1,075 (25.40%) | 1,352 (31.95%) | 5,038 | 362 | 7.19% | 7.99% | 7.56% | 6.99% | 7.09% |
| 2-hop only | `<= 72h` | 3,584 | 629 (17.55%) | 811 (22.63%) | 4,950 | 330 | 6.67% | 7.28% | 6.96% | — | — |
| 3-hop only | `<= 72h` | 648 | 446 (68.83%) | 541 (83.49%) | 440 | 143 | 32.50% | 3.15% | 5.75% | — | — |

Of the 231 flagged laundering transactions at `<= 24h`, **196** belong to attempts in `HI-Small_Patterns.txt` and **35** are unpatterned `Is Laundering = 1` transactions (at `<= 72h`: **269** patterned and **93** unpatterned).

### 2.3 Detection Breakdown by Pattern Typology (`HI-Small_Patterns.txt`)

At **`W = 24h`** (1,385 detected cycles, 2,086 flagged transactions):

| Pattern Type | Attempts | Exact Attempt TP (M1) | Overlap Attempts (M2) | Attempt Overlap Recall | Cycles Touching Pattern | Clean Pattern Tx | Flagged Tx TP (M3) | Tx Precision | Tx Recall | Tx F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `CYCLE` | 54 | 6 | 16 | 29.63% | 81 | 287 | 36 | 1.73% | 12.54% | 3.03% |
| `GATHER-SCATTER` | 51 | 4 | 17 | 33.33% | 117 | 705 | 41 | 1.97% | 5.82% | 2.94% |
| `SCATTER-GATHER` | 44 | 1 | 14 | 31.82% | 88 | 626 | 29 | 1.39% | 4.63% | 2.14% |
| `STACK` | 43 | 5 | 14 | 32.56% | 86 | 466 | 27 | 1.29% | 5.79% | 2.12% |
| `FAN-OUT` | 48 | 0 | 15 | 31.25% | 53 | 342 | 19 | 0.91% | 5.56% | 1.57% |
| `FAN-IN` | 40 | 0 | 11 | 27.50% | 53 | 318 | 17 | 0.81% | 5.35% | 1.41% |
| `RANDOM` | 41 | 0 | 12 | 29.27% | 33 | 191 | 14 | 0.67% | 7.33% | 1.23% |
| `BIPARTITE` | 49 | 0 | 13 | 26.53% | 35 | 263 | 13 | 0.62% | 4.94% | 1.11% |

At **`W = 72h`** (4,232 detected cycles, 5,038 flagged transactions):

| Pattern Type | Attempts | Exact Attempt TP (M1) | Overlap Attempts (M2) | Attempt Overlap Recall | Cycles Touching Pattern | Clean Pattern Tx | Flagged Tx TP (M3) | Tx Precision | Tx Recall | Tx F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `CYCLE` | 54 | 20 | 24 | 44.44% | 355 | 287 | 57 | 1.13% | 19.86% | 2.14% |
| `GATHER-SCATTER` | 51 | 4 | 18 | 35.29% | 460 | 705 | 59 | 1.17% | 8.37% | 2.05% |
| `SCATTER-GATHER` | 44 | 7 | 15 | 34.09% | 403 | 626 | 35 | 0.69% | 5.59% | 1.24% |
| `STACK` | 43 | 12 | 15 | 34.88% | 377 | 466 | 33 | 0.66% | 7.08% | 1.20% |
| `FAN-OUT` | 48 | 0 | 15 | 31.25% | 215 | 342 | 26 | 0.52% | 7.60% | 0.97% |
| `FAN-IN` | 40 | 0 | 11 | 27.50% | 236 | 318 | 21 | 0.42% | 6.60% | 0.78% |
| `RANDOM` | 41 | 0 | 15 | 36.59% | 229 | 191 | 19 | 0.38% | 9.95% | 0.73% |
| `BIPARTITE` | 49 | 0 | 19 | 38.78% | 186 | 263 | 19 | 0.38% | 7.22% | 0.72% |

Notice that a few `GATHER-SCATTER` (4), `SCATTER-GATHER` (1 at 24h / 7 at 72h), and `STACK` (5 at 24h / 12 at 72h) attempts have 2–3 transactions that happen to form a closed cycle and therefore match under M1. Across all typologies, detected cycles overlap **26%–33%** of attempts at 24h because launderer accounts are reused across overlapping schemes in HI-Small.

---

## 3. Chronological 60% / 40% Time-Based Split

All thresholds (step-gap window $W \in \{1..72\}$ hours and PIT risk score cutoff $\tau \in \{0..100\}$) were selected **strictly on the first 60% of days** and frozen before evaluating on the **last 40% of days**.

### 3.1 Primary Split: All 18 Calendar Days (61.1% Train / 38.9% Test)

- **Train (11 days):** `2022-09-01` .. `2022-09-11` — 4,033,923 clean tx, 4,112 laundering (0.102% base rate).
- **Test (7 days):** `2022-09-12` .. `2022-09-18` — **450 clean tx, 421 laundering (93.6% base rate)**.

> **Honest caveat on the 18-day calendar split:** As documented in [`docs/DATA_PROFILE.md`](DATA_PROFILE.md), days 11–18 of HI-Small are a simulator drain-out tail with almost no normal background traffic. Consequently, **100% of detected cycles closing in days 12–18 are laundering** trivially, while recall remains very low (< 4%) and exact `CYCLE`-attempt detection is nearly zero:

| Threshold Selection (chosen on Train Days 1–11) | Test Window / Score Cutoff | Test Cycles | Test Tx TP / Pred / Act | Test Tx Prec. | Test Tx Recall | Test Tx F1 | Test Exact `CYCLE` (TP / Pred / Act) | Test `CYCLE` F1 |
|---|---|---:|---|---:|---:|---:|---|---:|
| Best tx F1 window on train | `W* = 72h`, `tau = 0` | 37 | 16 / 16 / 421 | 100.00% | 3.80% | 7.32% | 1 / 37 / 9 (P 2.70%, R 11.11%) | 4.35% |
| Best exact-`CYCLE` F1 window on train | `W_cyc* = 2h`, `tau = 0` | 1 | 2 / 2 / 421 | 100.00% | 0.48% | 0.95% | 0 / 1 / 9 (P 0.00%, R 0.00%) | 0.00% |
| Fixed repo default window | `W = 24h`, `tau = 0` | 6 | 9 / 9 / 421 | 100.00% | 2.14% | 4.19% | 0 / 6 / 9 (P 0.00%, R 0.00%) | 0.00% |
| Fixed `W = 24h` + best PIT score cutoff on train | `W = 24h`, `tau* = 60` | 6 | 9 / 9 / 421 | 100.00% | 2.14% | 4.19% | 0 / 6 / 9 (P 0.00%, R 0.00%) | 0.00% |
| `W* = 72h` + best cycle-F1 PIT cutoff on train | `W* = 72h`, `tau* = 60` | 36 | 14 / 14 / 421 | 100.00% | 3.33% | 6.44% | 0 / 36 / 9 (P 0.00%, R 0.00%) | 0.00% |

### 3.2 Sensitivity Split: 10 Active Simulation Days (60.0% Train / 40.0% Test)

To measure out-of-time generalization with realistic background noise in *both* splits, we also evaluate the exact 60/40 split of the 10 active simulation days (covering **99.98%** of all transactions):

- **Train (6 days, 60.0%):** `2022-09-01` .. `2022-09-06` — 2,424,605 clean tx, 2,134 laundering (0.088% base rate).
- **Test (4 days, 40.0%):** `2022-09-07` .. `2022-09-10` — 1,609,053 clean tx, 1,747 laundering (0.109% base rate; 22 `CYCLE` attempts closing in test).

| Threshold Selection (chosen on Train Days 1–6) | Frozen Setting | Test Cycles | Test All-Laund. Cycles | Test Tx TP / Pred / Act | Test Tx Prec. | Test Tx Recall | Test Tx F1 | Test Exact `CYCLE` (TP / Pred / Act) | Test `CYCLE` F1 |
|---|---|---:|---:|---|---:|---:|---:|---|---:|
| Best tx F1 window on train | `W* = 30h`, `tau = 0` | 704 | 139 (19.74%) | 95 / 968 / 1,747 | 9.81% | 5.44% | 7.00% | 2 / 704 / 22 (P 0.28%, R 9.09%) | 0.55% |
| Best exact-`CYCLE` F1 window on train | `W_cyc* = 2h`, `tau = 0` | 45 | 9 (20.00%) | 19 / 81 / 1,747 | 23.46% | 1.09% | 2.08% | 0 / 45 / 22 (P 0.00%, R 0.00%) | 0.00% |
| Fixed repo default window | `W = 24h`, `tau = 0` | 550 | 103 (18.73%) | 83 / 792 / 1,747 | 10.48% | 4.75% | 6.54% | 2 / 550 / 22 (P 0.36%, R 9.09%) | 0.70% |
| Fixed `W = 24h` + train-tuned PIT cutoff | `W = 24h`, `tau* = 60` | 100 | 95 (95.00%) | 60 / 66 / 1,747 | 90.91% | 3.43% | 6.62% | 0 / 100 / 22 (P 0.00%, R 0.00%) | 0.00% |
| `W* = 30h` + train-tuned PIT cutoff | `W* = 30h`, `tau* = 60` | 138 | 130 (94.20%) | 68 / 78 / 1,747 | 87.18% | 3.89% | 7.45% | 0 / 138 / 22 (P 0.00%, R 0.00%) | 0.00% |

*(Note: on the active 40% test split at `W = 24h`, `tau* = 60` and the fixed `High >= 75` band select the exact same 100 cycles because no cycle in the test pool lands strictly in `[60, 74]`, yielding within-pool cycle Precision **95.00%**, Recall **92.23%**, F1 **93.60%**.)*

**Key honest takeaways from the active-period out-of-time test:**
1. **Unthresholded cycle detection (`tau = 0`) has low overall F1 (6.5%–7.0% vs `Is Laundering`; < 1% vs `CYCLE` attempts)** because recall is capped around 4.8%–5.4% and ~80% of raw cycles are benign.
2. **PIT risk scoring (`risk_score_pit >= 60` / `>= 75`) generalizes strongly for triaging laundering hubs:** on the unseen last 4 active days, it achieves **95.0% cycle precision** (95/100) and **90.9% transaction precision** (60/66) — a **~837× lift** over the 0.109% test base rate — while keeping transaction recall at **3.43%**.
3. **High-scoring PIT alerts do NOT recover standalone `CYCLE` attempts:** at `tau* = 60`, exact `CYCLE`-attempt recall on test drops to **0 / 22 (0.0%)** because the +45 repeat-account rule rewards accounts embedded in high-frequency multi-typology laundering networks, whereas isolated `CYCLE` schemes appear only once.

---

## 4. Measured Impact of the A2 Point-in-Time (`start_ts` → `end_ts`) Fix

Replacing the buggy `b.start_ts <= a.start_ts` trailing-7d join with the leak-free closed-cycle condition `b.end_ts <= a.end_ts AND b.end_ts >= a.end_ts - INTERVAL 7 DAYS` affected a substantial share of cycles in HI-Small:

- **Across all 4,232 cycles (`<= 72h`):** **1,623** cycles changed `account_cycles_pit` and **146** cycles changed `risk_score_pit`.
- **At the default `<= 24h` window (1,385 cycles):** **432** cycles changed `account_cycles_pit` (**223** previously leaked unclosed future cycles; **209** previously missed already-closed cycles) and **56** cycles changed `risk_score_pit`.
- **Hold-out Precision@200 (17 non-dev days, `<= 24h`):** moved from **90.0%** (buggy `start_ts`) to **91.0%** (fixed `end_ts`), compared with **87.5%** whole-period batch and **19.1%** random order.
