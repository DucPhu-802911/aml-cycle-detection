# Sanctions Screening Library (`aml_sanctions`)

> Reproducible evaluation script: [`scripts/eval_sanctions.py`](../scripts/eval_sanctions.py)
> Labelled evaluation pairs: [`data/sanctions/eval_pairs.jsonl`](../data/sanctions/eval_pairs.jsonl)
> Machine-readable report: [`data/sanctions/eval_report.json`](../data/sanctions/eval_report.json)
> Configuration: [`config/sanctions.yml`](../config/sanctions.yml)

---

## 1. Official Data Sources & Snapshot

`aml_sanctions` is a pure-Python screening library with no database dependency. It uses **only** two official public sanctions lists that permit commercial use (no OpenSanctions or third-party aggregators):

| List | Official Source | Snapshot Version | Entries | Raw SHA-256 (prefix) |
|---|---|---|---:|---|
| `OFAC_SDN` | U.S. Treasury OFAC SDN (`sdn.csv`, `alt.csv`, `add.csv`) | `2026-12-17` | 19,635 | `067395a42033` (`sdn.csv`) |
| `UN` | UN Security Council Consolidated List (`consolidated.xml`) | `2026-12-20` | 1,008 | `0469c9fccb72` (`consolidated.xml`) |
| **Total** | — | — | **20,643** | **23,372 aliases** (43,630 indexed Latin names) |

**Committed snapshot artifacts:**
- [`data/sanctions/entries.parquet`](../data/sanctions/entries.parquet): **784,050 bytes** (0.75 MB, ZSTD-compressed, well under the 5 MB budget)
- [`data/sanctions/manifest.json`](../data/sanctions/manifest.json): **1,099 bytes** (counts per list and entity type, publish versions, raw SHA-256s, content hash, and Parquet SHA-256)

**Unified Parquet schema (`entries.parquet`):**
`list`, `entry_id`, `entity_type` (`individual` | `entity` | `vessel` | `aircraft`), `primary_name`, `aliases` (`list<string>`), `dob`, `nationality`, `programs` (`list<string>`), `list_version`, `source_url`.

Breakdown by entity type in the committed snapshot:
- `entity`: 10,408
- `individual`: 8,336
- `vessel`: 1,556
- `aircraft`: 343

---

## 2. Normalisation Rules (`aml_sanctions/normalize.py`)

1. **Special Latin folding + NFKD diacritic stripping:** Vietnamese `đ`/`Đ` maps to `d` (alongside `ð`, `ł`, `ø`, `ß`, `æ`, `œ`, `þ`), followed by Unicode `NFKD` decomposition and removal of combining marks (`Mn`). Example: `Đỗ Phi Khánh` → `do phi khanh`.
2. **Case & punctuation:** Lowercase, drop in-word apostrophes (`'`, `’`, `` ` ``), replace remaining non-alphanumeric punctuation with spaces, and collapse whitespace.
3. **Honorifics & legal suffixes (removed for matching only):**
   - Multi-word phrases: `cong ty trach nhiem huu han`, `cong ty co phan`, `cong ty tnhh mtv`, `cong ty tnhh`, `cong ty`, `limited liability company`, `joint stock company`, `joint stock`, `co phan`, `tnhh mtv`, `co ltd`, `pte ltd`, `sdn bhd`, `s a r l`, `p j s c`, `p l c`, `l l c`, `j s c`, `s a`, `b v`, `n v`.
   - Single-token legal suffixes: `tnhh`, `jsc`, `cty`, `ltd`, `limited`, `llc`, `inc`, `incorporated`, `corp`, `corporation`, `plc`, `company`, `gmbh`, `sarl`, `pjsc`, `ojsc`, `fzco`, `fze`, `dmcc`, `bhd`, `ooo`, `zao`.
   - Trailing-only 2-letter suffixes (when >1 token remains): `co`, `sa`, `ag`, `bv`, `nv`, `lp`, `kk`, `ao`.
   - Unambiguous honorifics: `mr`, `mrs`, `ms`, `miss`, `dr`, `prof`, `sir`, `madam`, `sheikh`, `shaikh`, `shaykh`, `haji`, `hajji`.
   - Non-empty guard: if affix stripping would remove every token, the pre-strip tokens are preserved.
4. **Token-order invariance:** Tokens are compared in sorted canonical order so Vietnamese family-name-first (`Hoàng Minh Quang`), OFAC comma-inverted (`HOANG, Minh Quang`), and Western order (`Minh Quang Hoang`) all produce identical normalised keys.

---

## 3. Blocking & Matching (`aml_sanctions/match.py`)

Public API:

```python
from aml_sanctions import screen

hits = screen("Đỗ Phi Khánh", entity_type="individual", dob="1980-03-04")
```

- **Pre-filtering (blocking):** Combines an O(1) exact sorted-token index, an IDF-weighted token inverted index (`max_token_df: 4000`), and a character 3-gram + prefix inverted index (`max_trigram_df: 6000`), capping fuzzy scoring at `max_candidates: 350` while always preserving exact normalised matches.
- **Similarity score (RapidFuzz, in `[0.0, 1.0]`):**
  - `0.45 * token_sort_ratio + 0.20 * guarded_token_set_ratio + 0.35 * jaro_winkler(sorted_query, sorted_candidate)`.
  - `token_set_ratio` is capped at `token_sort_ratio + 0.12` when the length ratio between query and candidate is below `0.65`, preventing short single-token subset false positives.
  - Optional DOB adjustment (when both caller and entry supply a DOB): `+0.05` exact date match, `+0.02` same year, `-0.08` clear mismatch (>1 year apart).
- **Explainability:** Each `Hit` returns `list`, `entry_id`, `entity_type`, `primary_name`, `matched_name`, `is_alias`, `score`, `reasons` (match class, alias/primary flag, token-order/diacritics flags, DOB status, and exact `token_sort`/`token_set`/`jaro_winkler` values), `dob`, `nationality`, and `programs`.
- **Config-driven thresholds:** All thresholds, weights, DOB adjustments, and blocking parameters live in [`config/sanctions.yml`](../config/sanctions.yml).

---

## 4. Evaluation Methodology & Measured Results

### 4.1 Dev / Test Split Discipline

[`data/sanctions/eval_pairs.jsonl`](../data/sanctions/eval_pairs.jsonl) contains **200 labelled queries** split cleanly 50/50:

- **`dev` (100 queries):** 50 positives + 50 negatives. Used exclusively to select the operating threshold.
- **`test` (100 queries):** 50 positives + 50 negatives, with **zero entity overlap** (`(list, entry_id)`) against `dev` positives and **zero query overlap** against `dev` negatives. Never used for tuning.

Positive categories cover exact matches, Vietnamese diacritics & `đ`/`Đ` & legal suffixes, token-order swaps, OFAC/UN aliases, 1–2 character typos, and transliterations/honorifics across all four entity types (`individual`, `entity`, `vessel`, `aircraft`). Negative categories cover common Vietnamese and English personal/company names plus 18 Vietnamese and 18 international near-miss hard negatives.

On `dev`, the highest-scoring negative (Vietnamese hard negative `'Hoàng Minh Tuấn'` vs `OFAC_SDN:57035 'HOANG, Minh Quang'`) scored `0.9237` and the lowest-scoring positive (typo `'Nusret Imamovik'` vs `UN:6908529 'NUSRET IMAMOVIC'`) scored `0.9473`. The threshold was set to **`0.93`** in [`config/sanctions.yml`](../config/sanctions.yml) and frozen before running on `test`.

### 4.2 Metrics at Configured Threshold (`threshold = 0.93`)

| Split | Queries (Pos / Neg) | TP | FP | FN | TN | Precision | Recall | F1 | FPR |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`dev`** (tuning) | 100 (50 / 50) | 50 | 0 | 0 | 50 | **1.0000** | **1.0000** | **1.0000** | **0.0000** |
| **`test`** (held-out) | 100 (50 / 50) | 49 | 0 | 1 | 50 | **1.0000** | **0.9800** | **0.9899** | **0.0000** |
| **Overall** | 200 (100 / 100) | 99 | 0 | 1 | 100 | 1.0000 | 0.9900 | 0.9950 | 0.0000 |

- **Held-out `test` false negative (1/50):** `test-044` (`"Prolimph Quimicos en Generl"` vs `OFAC_SDN:54664 "PROLIMPH QUIMICOS EN GENERAL, S.A. DE C.V."`) scored `0.8506` because it combines a typo with a Mexican corporate suffix (`S.A. DE C.V.`) outside the small legal-suffix list.
- **Note on `top1_target_recall` in `eval_report.json`:** Several UN-listed entities are dual-listed identically on OFAC SDN (both scoring `1.0000`), and deterministic tie-breaking orders `OFAC_SDN` before `UN`, so `top1_target_recall` (0.80 dev / 0.70 test) reflects cross-list tie ordering while exact target-entry recall within returned hits is 1.00 dev / 0.98 test.

### 4.3 Threshold Sweep

| Threshold | Dev Precision | Dev Recall | Dev F1 | Dev FPR | Test Precision | Test Recall | Test F1 | Test FPR |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.70` | 0.6944 | 1.0000 | 0.8197 | 0.4400 | 0.7143 | 1.0000 | 0.8333 | 0.4000 |
| `0.74` | 0.7463 | 1.0000 | 0.8547 | 0.3400 | 0.7463 | 1.0000 | 0.8547 | 0.3400 |
| `0.78` | 0.8197 | 1.0000 | 0.9009 | 0.2200 | 0.8621 | 1.0000 | 0.9259 | 0.1600 |
| `0.80` | 0.8333 | 1.0000 | 0.9091 | 0.2000 | 0.8929 | 1.0000 | 0.9434 | 0.1200 |
| `0.82` | 0.8772 | 1.0000 | 0.9346 | 0.1400 | 0.9434 | 1.0000 | 0.9709 | 0.0600 |
| `0.84` | 0.8929 | 1.0000 | 0.9434 | 0.1200 | 0.9434 | 1.0000 | 0.9709 | 0.0600 |
| `0.86` | 0.8929 | 1.0000 | 0.9434 | 0.1200 | 0.9800 | 0.9800 | 0.9800 | 0.0200 |
| `0.88` | 0.8929 | 1.0000 | 0.9434 | 0.1200 | 0.9800 | 0.9800 | 0.9800 | 0.0200 |
| `0.90` | 0.9434 | 1.0000 | 0.9709 | 0.0600 | 1.0000 | 0.9800 | 0.9899 | 0.0000 |
| `0.92` | 0.9804 | 1.0000 | 0.9901 | 0.0200 | 1.0000 | 0.9800 | 0.9899 | 0.0000 |
| **`0.93` (cfg)** | **1.0000** | **1.0000** | **1.0000** | **0.0000** | **1.0000** | **0.9800** | **0.9899** | **0.0000** |
| `0.94` | 1.0000 | 1.0000 | 1.0000 | 0.0000 | 1.0000 | 0.9800 | 0.9899 | 0.0000 |
| `0.96` | 1.0000 | 0.9800 | 0.9899 | 0.0000 | 1.0000 | 0.9600 | 0.9796 | 0.0000 |
| `0.98` | 1.0000 | 0.9200 | 0.9583 | 0.0000 | 1.0000 | 0.8600 | 0.9247 | 0.0000 |

### 4.4 Measured Latency (Full 20,643-Entry / 43,630-Name Snapshot)

Measured across 600 warm calls (3 passes over all 200 eval queries):

| Metric | Measured (ms) | Target |
|---|---:|---:|
| Cold index load (once per process) | 1,624.93 | — |
| Mean single-call latency | 3.51 | < 50 ms |
| **p50 latency** | **3.16** | < 50 ms |
| **p95 latency** | **6.80** | < 50 ms |
| p99 latency | 8.91 | < 50 ms |
| Max latency | 13.39 | < 50 ms |

---

## 5. Daily Refresh Workflow

[`.github/workflows/sanctions_refresh.yml`](../.github/workflows/sanctions_refresh.yml) runs daily at `03:00 UTC` and supports manual `workflow_dispatch`:

1. `python -m aml_sanctions.fetch` downloads official OFAC SDN CSVs and UN XML into `data/sanctions/raw/` (gitignored) with timeouts, retries, SHA-256 verification, and atomic staging. Any failure or empty payload raises `FetchError` without modifying existing files.
2. `python -m aml_sanctions.parse --validate-against-existing --max-count-drift 0.20 --skip-if-unchanged` parses the raw files, refuses empty lists or per-list count drifts outside ±20%, and skips rewriting when the canonical content hash is unchanged.
3. Commits and pushes `data/sanctions/entries.parquet` and `data/sanctions/manifest.json` **only** when content changed.
