# Agent Log: aml-currency-batch

- **Timestamp (UTC):** 2026-12-13T06:03:20Z
- **Repo:** aml
- **Branch:** agent/aml-currency-batch
- **Final status:** READY
- **Fix rounds used:** 2 / 2

## Tools and Models
- **Implementer:** agy / gemini-4-neon-high
- **Reviewer:** agy / gemini-4-hydrogen-high
- **Reviewer same vendor:** true
- **Tool fallbacks:**
  - reviewer (round 3): codex -> agy (codex quota/rate-limit error (review_4): OpenAI Codex v0.168.0
--------
workdir: C:\Users\AD\Downloads\aml-cycle-detection-git.wt\aml-currency-batch
model: gpt-6-astra
provider: openai
approval: never
sandbox: read-only
reasoning effort: hi)

## Task Summary
> Repo: aml-cycle-detection. Cross-vendor review finding (HIGH): unknown currencies still silently get a USD rate of 1.0 in three batch paths that bypass the new validator: pipeline/marts.py:20, pipeline/typologies.py:14, pipeline/run.py:142. Verified: the cycle mart converts 1,000,000 of an unknown currency into 1,000,000 USD.
> Fix: validate payment_currency and receiving_currency (non-null, in pipeline.config.SUPPORTED_CURRENCIES) once at batch ingestion, failing with a clear error that lists the bad values and their counts; remove all three 1.0 fallbacks and use pipeline.config.fx_case_sql / convert_to_usd everywhere. Grep the whole repo for any other FX lookup with a default (".get(", "ELSE 1", "1.0)") and fix it the same way. Tests: one test per path proving an unknown currency now raises instead of becoming USD, plus a test that the 15 original currencies and VND still convert exactly as before. Run the full pytest suite (non-Spark tests at minimum) and the web build if present. Do not change model artifacts.

## Files Changed
- `dbt/dbt_project.yml`
- `dbt/macros/fx_to_usd.sql`
- `dbt/models/schema.yml`
- `dbt/models/staging/stg_cycle_edges.sql`
- `pipeline/clean.py`
- `pipeline/config.py`
- `pipeline/marts.py`
- `pipeline/run.py`
- `pipeline/typologies.py`
- `tests/test_batch_currencies.py`
- `tests/test_batch_currencies_spark.py`
- `tests/test_dbt_currencies.py`

## Gate Results per Round
### Round 0: PASS
- Command `pytest`: PASS (174.813s)
- Command `web_build`: PASS (4.5s)
- Scope check: PASS
- Gate side effects restored: ['web/src/routeTree.gen.ts']
- `git diff --check`: PASS
- Forbidden paths: PASS
### Round 1: PASS
- Command `pytest`: PASS (186.968s)
- Command `web_build`: PASS (4.516s)
- Scope check: PASS
- Gate side effects restored: ['web/src/routeTree.gen.ts']
- `git diff --check`: PASS
- Forbidden paths: PASS
### Round 2: PASS
- Command `pytest`: PASS (186.11s)
- Command `web_build`: PASS (4.453s)
- Scope check: PASS
- Gate side effects restored: ['web/src/routeTree.gen.ts']
- `git diff --check`: PASS
- Forbidden paths: PASS
### Round 3: PASS
- Command `pytest`: PASS (215.203s)
- Command `web_build`: PASS (4.562s)
- Scope check: PASS
- Gate side effects restored: ['web/src/routeTree.gen.ts']
- `git diff --check`: PASS
- Forbidden paths: PASS

## Review Verdicts and Findings
### Round 0 (codex / gpt-6-astra): DO NOT SHIP
- HIGH | `pipeline/run.py:200` | Batch execution raises NameError because c24_keys now exists only inside round_trip_transactions; summary generation and subsequent exports fail. | Return the qualifying cycle count from the helper and update both summary references; add a runner regression test.
- HIGH | `dbt/models/staging/stg_cycle_edges.sql:29` | The remaining ELSE 1.0 converts 1,000,000 unknown-currency units or VND into 1,000,000 USD; VND should produce 38.52 USD. The repository-wide fallback removal is incomplete. | Expand the allowed scope to fix this dbt path using shared FX rates and currency validation; add unknown-currency and VND parity tests.
### Round 1 (codex / gpt-6-astra): DO NOT SHIP
- HIGH | `dbt/models/staging/stg_cycle_edges.sql:29` | Remaining ELSE 1.0 converts 1,000,000 unknown currency or VND into 1,000,000 USD, verified in memory; VND should yield 38.52 USD. The repository-wide fallback removal is incomplete. | Expand allowed scope to include dbt; validate both currencies, derive conversion rates from pipeline.config, and add unknown/null rejection and VND regression tests.
### Round 2 (codex / gpt-6-astra): DO NOT SHIP
- HIGH | `dbt/models/staging/stg_cycle_edges.sql:29` | Remaining ELSE 1.0 converts 1,000,000 unknown-currency units or VND into 1,000,000 USD; verified in DuckDB. This fails the repository-wide fallback-removal requirement. | Extend the allowed scope to dbt, use shared configured rates, reject unknown/NULL currencies, and add conversion regression tests.
### Round 3 (agy / gemini-4-hydrogen-high): SHIP
- No findings.
