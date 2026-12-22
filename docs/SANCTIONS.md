# Sanctions Screening Library (`aml_sanctions`)

> Reproducible evaluation script: [`scripts/eval_sanctions.py`](../scripts/eval_sanctions.py)
> Labelled evaluation pairs: [`data/sanctions/eval_pairs.jsonl`](../data/sanctions/eval_pairs.jsonl)
> Machine-readable report: [`data/sanctions/eval_report.json`](../data/sanctions/eval_report.json)
> Configuration: [`config/sanctions.yml`](../config/sanctions.yml)

---

## 1. Official Data Sources & Snapshot

`aml_sanctions` is a pure-Python screening library with no database dependency. It uses **only** two official public sanctions lists that permit commercial use (no OpenSanctions or third-party aggregators):

| List | Official Source | Snapshot Version | Entries | Aliases | Raw SHA-256 (prefix) |
|---|---|---|---:|---:|---|
| `OFAC_SDN` | U.S. Treasury OFAC SDN (`sdn.csv`, `alt.csv`, `add.csv`) | `2026-12-17` | 19,635 | 24,578 | `067395a42033` (`sdn.csv`) |
| `UN` | UN Security Council Consolidated List (`consolidated.xml`) | `2026-12-20` | 1,008 | 3,165 | `0469c9fccb72` (`consolidated.xml`) |
| **Total** | — | — | **20,643** | **27,743** | **indexed keys** (incl. Unicode original-script & mixed-script sub-keys) |

**Committed snapshot artifacts:**
- [`data/sanctions/entries.parquet`](../data/sanctions/entries.parquet): **869,289 bytes** (0.83 MiB, ZSTD-compressed, well under the 5 MB budget; SHA-256 `200a54f43b36...`)
- [`data/sanctions/manifest.json`](../data/sanctions/manifest.json): **1,282 bytes** (snapshot ID `20261221T195518Z_d3c30f684c74`, entry/alias/address counts by list, counts by entity type, publish versions, raw SHA-256s, semantic content SHA-256 `d3c30f684c74...`, and Parquet SHA-256)

**Unified Parquet schema (`entries.parquet`):**
`list`, `entry_id`, `entity_type` (`individual` | `entity` | `vessel` | `aircraft`), `primary_name`, `aliases` (`list<string>`), `alias_dobs` (`list<string>`), `alias_qualities` (`list<string>`), `dob` (single dates or `start..end` ranges), `nationality` (all `<NATIONALITY><VALUE>` values; not fabricated from addresses for individuals), `address_countries` (`list<string>`), `programs` (`list<string>`), `list_version`, `source_url`.

Breakdown by entity type in the committed snapshot:
- `entity`: 10,408
- `individual`: 8,336
- `vessel`: 1,556
- `aircraft`: 343

**Data integrity guarantees (`fetch.py` & `parse.py`):**
- Payload validation (strict UTF-8 decoding, HTML WAF rejection, `\x1a` EOF trimming, minimum column counts per OFAC CSV) executes **inside** the retry/failover loop so invalid HTTP 200 responses fail over to `fallback_urls`.
- Cross-file OFAC link-key validation (`alt.csv` & `add.csv` -> `sdn.csv`) and separate drift checks for entries, aliases, and addresses run before publishing.
- `fetch.py` publishes versioned bundles (`releases/<release_id>/`) via a single atomic pointer switch (`raw/manifest.json`); `parse.py` verifies all four raw file SHA-256s before parsing, computes `entries_content_sha256` over semantic fields only (ignoring nightly UN `dateGenerated` bumps), verifies `parquet_sha256` before skipping on `--skip-if-unchanged`, and rolls back `entries.parquet` if writing `manifest.json` fails.

---

## 2. Normalisation Rules (`aml_sanctions/normalize.py`)

1. **Special Latin folding + script-aware Unicode normalisation:** Vietnamese `đ`/`Đ` maps to `d` (alongside `ð`, `ł`, `ø`, `ß`, `æ`, `œ`, `þ`), text is composed (NFC) first so equivalent encodings of a name give one key, Latin characters are NFKD-decomposed with combining marks (`Mn`) stripped, while non-Latin scripts (Arabic, Cyrillic, CJK, Hangul) are preserved under NFKC with combining marks and Arabic tatweel removed so all 385 UN original-script aliases remain searchable. A dedicated ASCII Latin key is exposed via `normalize_latin()`.
2. **Case & punctuation:** Lowercase, drop in-word apostrophes (`'`, `’`, `‘`, `` ` ``, `ʼ`), replace remaining non-alphanumeric punctuation with spaces, and collapse whitespace.
3. **Entity-type-aware affix stripping (matching only):**
   - `individual`: strips unambiguous personal honorifics (`mr`, `mrs`, `ms`, `miss`, `dr`, `prof`, `sir`, `madam`, `sheikh`, `shaikh`, `shaykh`, `haji`, `hajji`) **only**; never strips corporate suffixes (preserving personal name tokens such as Tuareg `Ag`, Vietnamese `Sa`/`Cơ`/`Cô`, and initials like `S. A.`).
   - `entity`: strips compound corporate phrases longest-first (`cong ty trach nhiem huu han`, `s de r l de c v`, `s a p i de c v`, `s a de c v`, `s a s e u`, `cong ty co phan`, `cong ty tnhh`, `limited liability company`, `joint stock company`, `co ltd`, `pte ltd`, `sdn bhd`, etc.), single-token `LEGAL_SUFFIXES`, and trailing dotted / 2-letter suffixes (`s a s`, `s a c`, `s a l`, `s r l`, `s a`, `b v`, `n v`, `co`, `sa`, `ag`, `bv`, `nv`, `lp`, `kk`, `ao`) with an acronym-adjacency guard so names like `M.A.T.S.A. S.A. DE C.V.` strip only the trailing legal suffix (`["m", "a", "t", "s", "a"]`).
   - `vessel` / `aircraft`: preserves all tokens.
   - `None` (unknown): strips unambiguous honorifics and unambiguous multi-word/single-token corporate suffixes while preserving ambiguous short tokens (`sa`, `co`, `ag`, `s a`, `b v`, `n v`). When `screen(..., entity_type=None)` is called, the screener evaluates each candidate using the query form normalised for that candidate's entity type.
   - Non-empty guard: if stripping would remove every token, pre-strip tokens are preserved.
4. **Token-order invariance:** Tokens are indexed and compared in sorted canonical order and token-aligned order so Vietnamese family-name-first (`Hoàng Minh Quang`), OFAC comma-inverted (`HOANG, Minh Quang`), Western order (`Minh Quang Hoang`), and initial-letter transliterations (`Mutassim Gadhafi` vs `MUTASSIM QADHAFI`) all align cleanly.

---

## 3. Blocking & Matching (`aml_sanctions/match.py`)

Public API:

```python
from aml_sanctions import screen

hits = screen("Đỗ Phi Khánh", entity_type="individual", dob="1980-03-04")
```

- **Pre-filtering (blocking):** Combines an O(1) exact sorted-token index, an IDF-weighted token inverted index (`max_token_df: 5000`), and a character 3-gram + prefix/suffix bigram + short-token skip-bigram (`first_last` for 3–4 char tokens) inverted index (`max_trigram_df: 12000`), ranking candidates with candidate-length normalisation (`score / sqrt(tokens + 0.35 * grams)`) up to `max_candidates: 600` while always preserving exact normalised matches.
- **Similarity score (RapidFuzz, full precision in `[0.0, 1.0]`):**
  - `0.45 * max(token_sort_ratio, token_aligned_ratio) + 0.20 * guarded_token_set_ratio + 0.35 * max(jaro_winkler(sorted), jaro_winkler(aligned))`.
  - `token_set_ratio` is capped at `tsort + 0.12` when the length ratio between query and candidate is below `0.65`, preventing short single-token subset false positives.
  - **DOB & alias-DOB handling:** Parses single dates and explicit `start..end` ranges (`OFAC ... to ...`, `UN BETWEEN`), checking both entry DOBs and per-alias `DATE_OF_BIRTH` records: `+0.05` exact `YYYY-MM-DD` match, `+0.02` year/in-range match, `-0.08` clear mismatch (>1 year outside all valid DOBs/ranges).
  - **Alias quality:** Preserves UN `Good`/`Low` alias quality on `Hit.alias_quality` and `Hit.reasons`; a `Low`-quality alias of any length takes `-0.08` unless a date of birth matches (exact or year), so it never fires on the name alone; with a matching DOB it takes only `-0.015`.
  - **Full-precision scores:** `Hit.score` retains full floating-point precision (matching `screen()` cutoff checks identically in evaluation).
- **Config-driven thresholds:** All thresholds, weights, DOB adjustments, and blocking parameters live in [`config/sanctions.yml`](../config/sanctions.yml).

---

## 4. Evaluation Methodology & Measured Results

### 4.1 Dev / Test Split Discipline & Provenance

[`data/sanctions/eval_pairs.jsonl`](../data/sanctions/eval_pairs.jsonl) contains **200 labelled queries** split cleanly 50/50:

- **`dev` (100 queries, 61 unique source entities):** 50 positives + 50 negatives. Used exclusively (`--dev-only`) to select the operating threshold.
- **`test` (100 queries, 64 unique source entities):** 50 positives + 50 negatives. The threshold was never tuned on it, but it is not fully independent of development: ten of its queries (`test-001`, `004`, `009`, `040`–`044`, `058`, `096`) also appear in the unit tests, some as regression cases for matcher fixes. Without them the held-out result is recall 38/42 = 0.905 and 0/48 false positives, against 46/50 = 0.920 and 0/50 with them (re-run on the committed snapshot, 2026-12-23).
- **Leakage guarantee:** Source entities are partitioned strictly between `dev` and `test` **before** generating both positive queries and hard negatives (including `dob_mismatch_negative` and dual-listed `acceptable_matches`). Every hard negative records `source_list` and `source_entry_id`, and `scripts/eval_sanctions.py` automatically asserts zero entity overlap and zero query overlap on every run.
- **Immutable provenance:** [`data/sanctions/eval_report.json`](../data/sanctions/eval_report.json) records SHA-256 digests binding the results to the exact snapshot (`parquet_sha256: 200a54f43b36...`, `entries_content_sha256: d3c30f684c74...`), evaluation set (`pairs_sha256: 35afb44e31dd...`), and config (`config_sha256: c8c753beb78a...`).

Positive categories per split (50): `diacritics_vn` (6), `exact` (7), `original_script` Arabic/Cyrillic (2), `token_order_swap` incl. Tuareg `Ag` (9), `omitted_middle` (3), `alias` incl. per-alias DOB (10), `typo` incl. short-token early edits & `S.A. DE C.V.` (8), and genuine unlisted `transliteration` (5), with `entity_type=None` queries included across both splits. Negative categories per split (50): `common_vn_person` (8), `common_en_person` (6), `common_vn_company` (7), `common_en_company` (5), `hard_negative_vn` (9), `hard_negative_intl` (10), and `dob_mismatch_negative` (5).

On `dev`, `threshold = 0.93` achieves the highest F1 (`0.9592`, FPR `0.0200`) while cleanly rejecting all 5/5 exact-name `dob_mismatch_negative` queries (which score `1.00 - 0.08 = 0.92 < 0.93`). `threshold = 0.93` was frozen in [`config/sanctions.yml`](../config/sanctions.yml) before measuring on `test`.

### 4.2 Metrics at Configured Threshold (`threshold = 0.93`)

Evaluation reports **query-level** precision/recall/F1/FPR alongside **hit-level** precision (`HitP_strict` counting only the single labelled target ID; `HitP_acceptable` counting verified dual-listed OFAC+UN counterparts of the exact same entity while still penalizing distinct-entity collisions and ambiguous homonyms):

| Split | Queries (Pos / Neg) | TP | FP | FN | TN | Query P | Recall | F1 | FPR | Hits | HitP (strict) | HitP (acceptable) | Extra Alerts (Unexplained) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`dev`** (tuning) | 100 (50 / 50) | 47 | 1 | 3 | 49 | **0.9792** | **0.9400** | **0.9592** | **0.0200** | 63 | 0.7460 | 0.9524 | 16 (3) |
| **`test`** (held-out) | 100 (50 / 50) | 46 | 0 | 4 | 50 | **1.0000** | **0.9200** | **0.9583** | **0.0000** | 64 | 0.7188 | 0.9531 | 18 (3) |
| **Overall** | 200 (100 / 100) | 93 | 1 | 7 | 99 | 0.9894 | 0.9300 | 0.9588 | 0.0100 | 127 | 0.7323 | 0.9528 | 34 (6) |

**Honest error & extra-alert analysis (`threshold = 0.93`):**
- **`dev` FP (1/50):** `dev-085` (`"Ngân hàng Liên doanh Việt - Thái"` vs `OFAC_SDN:34538 "NGAN HANG LIEN DOANH VIET- NGA"`, score `0.9352`) — 5 of 6 tokens identical with a 25-char shared prefix.
- **`dev` FNs (3/50):** `dev-026` (`"Olimzhon Sadikov"`, omitted patronymic, `0.8367`), `dev-027` (`"Maksim Viktorov"`, omitted patronymic + translit, `0.8921`), `dev-047` (`"Dmitry Abakumov"`, 2-char translit vs `Dmytro`, `0.8990`).
- **Held-out `test` FNs (4/50):** 3 are `omitted_middle` Russian patronymic omissions (`test-025` `"Nikolay Yezersky"` `0.8548`, `test-026` `"Ivan Vakhromeyev"` `0.8167`, `test-027` `"Ekaterina Potanina"` `0.8953`), reflecting the deliberate `token_set` subset guard that prevents single-token false positives; the fourth is the alias `test-028` `"Abou Abdallah al Faransi"` (`UN:6908483`), which scores `0.92`, just under the cutoff. All 5/5 unlisted transliterations, 8/8 typos (including `S.A. DE C.V.` and short-token edits), 2/2 original-script queries, and 5/5 DOB-mismatch negatives succeeded on `test`.
- **Extra alerts on `test` positives (3 unexplained; per-query detail in `data/sanctions/eval_report.json`):** `test-009` (`"TERIBERKA"`, flagged `ambiguous: true`) returns both `OFAC_SDN:37058` (IMO 8931748) and `OFAC_SDN:37136` (IMO 9081291) because both sanctioned vessels share the identical name; `test-033` (`"Korea Daesong Trading Corporation"`) also returns the near-homonym `KOREA TAESONG TRADING COMPANY` (`OFAC_SDN:12219` & `UN:6908559`, score `0.9484`). The remaining 15 extra hits on `test` are verified dual-listed OFAC+UN entries of the exact same entity.

### 4.3 Threshold Sweep

| Threshold | Dev QueryP | Dev HitP (acc) | Dev Recall | Dev F1 | Dev FPR | Test QueryP | Test HitP (acc) | Test Recall | Test F1 | Test FPR |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `0.70` | 0.5747 | 0.1245 | 1.0000 | 0.7299 | 0.7400 | 0.5952 | 0.1461 | 1.0000 | 0.7463 | 0.6800 |
| `0.74` | 0.6667 | 0.1915 | 1.0000 | 0.8000 | 0.5000 | 0.6410 | 0.2152 | 1.0000 | 0.7813 | 0.5600 |
| `0.78` | 0.7042 | 0.3103 | 1.0000 | 0.8264 | 0.4200 | 0.7353 | 0.3202 | 1.0000 | 0.8475 | 0.3600 |
| `0.80` | 0.7463 | 0.3865 | 1.0000 | 0.8547 | 0.3400 | 0.7463 | 0.3869 | 1.0000 | 0.8547 | 0.3400 |
| `0.82` | 0.7812 | 0.4737 | 1.0000 | 0.8772 | 0.2800 | 0.7538 | 0.4476 | 0.9800 | 0.8522 | 0.3200 |
| `0.84` | 0.8033 | 0.6139 | 0.9800 | 0.8829 | 0.2400 | 0.8305 | 0.5079 | 0.9800 | 0.8991 | 0.2000 |
| `0.86` | 0.8167 | 0.6739 | 0.9800 | 0.8909 | 0.2200 | 0.8421 | 0.6117 | 0.9600 | 0.8972 | 0.1800 |
| `0.88` | 0.8305 | 0.7209 | 0.9800 | 0.8991 | 0.2000 | 0.8571 | 0.7412 | 0.9600 | 0.9057 | 0.1600 |
| `0.90` | 0.8393 | 0.7500 | 0.9400 | 0.8868 | 0.1800 | 0.8868 | 0.8158 | 0.9400 | 0.9126 | 0.1200 |
| `0.92` | 0.8545 | 0.8108 | 0.9400 | 0.8952 | 0.1600 | 0.9038 | 0.8732 | 0.9400 | 0.9216 | 0.1000 |
| **`0.93` (cfg)** | **0.9792** | **0.9524** | **0.9400** | **0.9592** | **0.0200** | **1.0000** | **0.9531** | **0.9200** | **0.9583** | **0.0000** |
| `0.94` | 1.0000 | 0.9825 | 0.9000 | 0.9474 | 0.0000 | 1.0000 | 0.9524 | 0.9000 | 0.9474 | 0.0000 |
| `0.96` | 1.0000 | 0.9804 | 0.8200 | 0.9011 | 0.0000 | 1.0000 | 0.9825 | 0.8600 | 0.9247 | 0.0000 |
| `0.98` | 1.0000 | 0.9792 | 0.7800 | 0.8764 | 0.0000 | 1.0000 | 0.9800 | 0.7600 | 0.8636 | 0.0000 |

### 4.4 Measured Latency (Full 20,643-Entry Snapshot)

Measured across 600 warm calls (3 passes over all 200 eval queries), re-measured on 2026-12-22 after the
sound upper-bound pruning in `_score_candidates`. The pruning only skips candidates that cannot reach the
threshold, and the re-run gives the same dev and test metrics as above. Single machine, local run (wall-clock); source: `data/sanctions/eval_report.json` (`latency_ms`, and `latency_ms_before_pruning` for the earlier column).

| Metric | Measured (ms) | Before pruning (ms) | Target |
|---|---:|---:|---:|
| Cold index load (once per process) | 1,900.52 | 1,700.91 | — |
| Mean single-call latency | 2.96 | 7.39 | < 50 ms |
| **p50 latency** | **2.87** | 7.48 | < 50 ms |
| **p95 latency** | **5.16** | 11.01 | < 50 ms |
| p99 latency | 6.36 | 12.27 | < 50 ms |
| Max latency | 9.09 | 13.64 | < 50 ms |

The table above is the eval-set measurement before the blocking speed-up below; it is kept as published.

### 4.5 Batch Throughput (5,000 Distinct Names)

Screening inside ingest (`api/aml_service/screening.py`) screens each distinct counterparty once per batch
with `SanctionsScreener.screen_many` and caches results per snapshot. Candidate blocking sums the token and
gram postings with NumPy (`np.bincount`, which adds in the same order as the former per-candidate dict, so
every blocking score is bit-identical), each name is normalised once for all entity types, and the scoring
loop's own pruning checks run vectorised before it. Results are unchanged:
`tests/test_sanctions_screen_equivalence.py` compares hits, query forms and the ordered candidate list with
a frozen copy of the previous code (`tests/sanctions_reference/`) on every eval query, listed names and
their variants, and random unlisted names, and the eval re-run gives identical dev and test metrics.

`scripts/bench_screening.py` screens 5,000 distinct synthetic names (fixed seed; 4% are typo or word-order
variants of listed names) and writes `data/sanctions/bench_screening.json`. Single machine, one run,
wall-clock; both screeners timed in the same run on the same names (233 hits each):

| 5,000 distinct names | Current | Before (frozen copy) |
|---|---:|---:|
| Total, one `screen` call per name | 3.46 s | 17.65 s |
| Total, `screen_many` (what the ingest calls) | 3.62 s | — |
| Per name, mean | 0.69 ms | 3.53 ms |
| Per name, p95 | 1.21 ms | 6.35 ms |

These are matcher times only: request parsing, storage, model scoring and the alert commit are not included.
Some upper-cased variants equal the listed name, because most listed names are already upper case. The JSON
records the threshold, `max_hits` and `max_candidates` used.

`tests/db/test_screening_api.py` screens 5,000 distinct names through the same batch path and asserts the
step stays under 90 s (a generous bound for slower hosts).

### 4.6 Limits: inline vs background screening

- **Inline limit.** The ingest screens a batch in the request only when its newly stored rows carry at most
  `AML_INLINE_SCREEN_MAX_NAMES` distinct counterparty names (default 500). Larger batches are queued
  (`batch_screening_queue`, migration `20261228_aml_deferred_screening.sql`) and the response reports
  `sanctions.status = "pending"`.
- **Background worker.** `scripts/run_screening.py` runs hourly in `.github/workflows/detection.yml` before
  detection, at most 50 batches or 20 minutes per run, one leased batch at a time. It uses
  `screening.screen_targets`, the inline code path, so the snapshot handling (data and versions from one
  file copy), the alert dedupe keys (`sanctions:<external_id>:<list>:<entry_id>`), `as_of` (the batch's
  receipt time) and the recorded list versions are the same as for an inline batch. A test screens the same
  batch inline for one tenant and in the background for another and compares alerts and versions.
- **One snapshot per batch.** The first `aml_screen_commit` of a batch wins; a replay or a late worker
  reports the recorded screening and never re-screens with a newer snapshot.
- **Latency.** Sanctions alerts of a background batch exist only after the worker has run (up to about an
  hour later, plus GitHub Actions scheduling delay).

---

## 5. Daily Refresh Workflow

[`.github/workflows/sanctions_refresh.yml`](../.github/workflows/sanctions_refresh.yml) runs daily at `03:00 UTC` and supports manual `workflow_dispatch`, split into two least-privilege jobs:

1. **`build-and-verify` (`permissions: contents: read`):** installs pinned refresh dependencies from [`aml_sanctions/requirements-refresh.txt`](../aml_sanctions/requirements-refresh.txt), runs `python -m aml_sanctions.fetch`, runs `python -m aml_sanctions.parse --validate-against-existing --skip-if-unchanged` (using `config/sanctions.yml` as the single source of truth for drift bounds), verifies snapshot size < 5 MB and `parquet_sha256` consistency, runs `pytest` on the sanctions tests except those marked `snapshot_ids` (they pin entry ids of the committed snapshot), and uploads `entries.parquet` + `manifest.json` as an artifact only if semantic content changed.
2. **`publish-snapshot` (`permissions: contents: write`, runs only when `changed == 'true'`):** downloads the verified artifact, re-verifies snapshot size and `parquet_sha256` against `manifest.json`, and commits/pushes only `data/sanctions/entries.parquet` and `data/sanctions/manifest.json`.


## Round-2 review changes (2026-12-22)
- **Weak OFAC aliases.** a.k.a. names that OFAC gives only inside Remarks are now indexed as weak (`low`-quality) aliases, so a match on one alone carries the low-quality penalty. Total aliases went from 23,372 to 27,717. This +21.4% jump in OFAC aliases was intended, so this one rebuild ran without the ±20% alias drift gate. The gate applies again from the next refresh.
- **UN alias notes.** Bounded patterns read a date of birth ("DOB:", "born in", "DPOB") and original-script spellings ("In Arabic: ..."). A spelling counts only if it contains non-Latin letters.
- **Honorifics** are dropped only at the start of an individual's name.
- **Download checks.** Any malformed OFAC row or unlinked alias/address id fails the refresh; the official files currently have none. The three OFAC files must share one publication date.
- **Snapshot integrity.** The matcher refuses a Parquet snapshot that does not match `manifest.json` (SHA-256 and snapshot id).
- **Daily refresh tests.** Tests that assert specific listed entries are marked `snapshot_ids` and skipped by the daily refresh, because a legitimate delisting must not block publication.
- **Re-measured numbers** after the rebuild (same 200-query set, threshold 0.93). Test: query precision 1.0000, recall 0.9400, FPR 0.0000, hit precision 0.7121 strict / 0.9394 acceptable. Latency p95 10.64 ms.


## Round-3 review changes (2026-12-22)
- **Weak aliases.** A low-quality alias (UN "Low" or an OFAC Remarks a.k.a.) never fires on its own: without a matching date of birth it takes the full -0.08 penalty, whatever its length. Common names such as "Ali Mohammed" no longer fire on a weak alias. The cost: one more held-out positive, which matched only through a low-quality alias and no DOB, is now missed. Test recall went from 0.94 to 0.92.
- **Original-script spellings** in alias notes are also read without a leading "In" ("original script: ...", "name original script: ...") and from entity aliases. Total aliases: 27,743.
- **Strict CSV.** CSV is read strictly, so a truncated quoted field fails the refresh. An sdn.csv row without an id or a name fails the parse.
- **OFAC publication day.** The three OFAC files must share one known publication day, taken from publish_date or else the Last-Modified header in either format.
- **Atomic snapshot.** The Parquet snapshot carries its own manifest (versions, counts, raw hashes), so one atomic file replace publishes data and versions together. A lagging `manifest.json` only logs a warning, and a row count that differs from the embedded manifest fails closed.
- **Honorifics.** A title after the comma of "SURNAME, Title Given" is a title.
- **Daily refresh** runs every sanctions test, including the full-snapshot latency check and blocked-vs-brute-force recall on sampled variants. Only assertions about specific listed ids are skipped.
- **Re-measured numbers.** Test: query precision 1.0000, recall 0.9200, FPR 0.0000, hit precision 0.7188 strict / 0.9531 acceptable. p95 latency 11.01 ms.
