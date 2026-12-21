# AML Transaction Monitoring — implementation plan (2026-12-21)

## Goal
Turn the RoundTrip AML research pipeline into a **transaction-monitoring service for fintechs**. A tenant sends its transactions through an API or a CSV upload. The service stores them, scores and screens them, raises alerts continuously, and gives analysts an investigation workflow ending in a suspicious-transaction-report (STR) decision. NeoViet360 is the first tenant.

The existing research pipeline (HI-Small Medallion, typology detectors, PIT scoring, LightGBM transaction model, dashboard) stays. It is the evaluated engine that the service reuses.

## Decisions (user, verbatim, 2026-12-21)
- **Database:** "Project Supabase mới (Recommended)". A new free Supabase project `aml-monitoring`, ref `moobcojxoygevvwdjlly`, region ap-northeast-2. It is separate from VN.
- **Sanctions:** "OFAC SDN + UN (Recommended)". Only public lists that allow commercial use: OFAC SDN (incl. its alias file) and the UN Security Council consolidated list.
- **Review:** "Tối đa 3 vòng (Recommended)". Each PR gets at most 3 review rounds by dot and Gemini. After round 3, fix the HIGHs that remain and merge. MEDIUM/LOW findings go to follow-up briefs.
- **Work split** (from the 2026-12-20 decisions): Gemini and Claude both write code, and dot and Gemini both review.

## Invariants
- **Point in time.** Every score, rule and alert at time `t` uses only transactions with `ts <= t` that the tenant had sent by then. No future rows are used.
- **No silent FX.** An amount in an unknown currency is rejected, never converted at 1.0. This is the existing fleet rule `no_fx_fallback_one`.
- **Tenant isolation.** RLS is on for every table. Every function takes the tenant from the authenticated API key or JWT, never from the request body.
- **Append-only audit.** Case events and alert state changes are never updated or deleted.
- **Honest numbers.** Every metric in the README and docs comes from a committed artifact or a run log.

## Architecture
- **API (FastAPI, `api/`)**
  - Existing read-only research endpoints stay as they are.
  - New `/api/v1/*` service endpoints.
  - Stores to Supabase through PostgREST RPC calls with the service-role key: `SECURITY DEFINER` functions owned by a dedicated `aml_owner` role. This is the pattern the VN desk already uses in production.
- **Auth**
  - Ingestion uses per-tenant API keys. Only a SHA-256 hash and a prefix are stored.
  - Analysts use Supabase Auth JWTs. Roles `analyst` and `reviewer` come from `tenant_members`, never from JWT metadata.
- **Jobs (GitHub Actions)**
  - Daily sanctions-list refresh.
  - Per-tenant detection sweep that runs the typology detectors on the trailing window.

## Tasks
| # | Task | Owner | Depends on |
|---|---|---|---|
| T1 | Supabase schema, RLS, RPCs and PostgreSQL 16 tests (`supabase/migrations`, `supabase/schema.sql`, `tests/db/`) | Claude | — |
| T2 | Sanctions library: fetch and parse OFAC SDN + UN, normalise Vietnamese and Latin names, fuzzy matching, a labelled evaluation set with measured precision and recall, daily refresh workflow | Gemini | — |
| T3 | Ingest API `/api/v1/transactions` (JSON and CSV): API-key auth, Idempotency-Key, validation (VND included), persistence, synchronous transaction score and alert creation | Claude | T1 |
| T3b | Sanctions screening in ingestion: screen counterparty names of new rows with the T2 library, raise deduplicated sanctions alerts, record the list versions per batch (`aml_record_screening`) even without hits, complete on replay | Claude | T2, T3 |
| T4 | Continuous detection: the typology detectors over each tenant's persisted transactions on a trailing window (point in time), deduplicated alerts, scheduled job | Gemini | T1 |
| T5 | Case management | Claude: API; Gemini: web | T3, T4 |
| T6 | Demo tenant and NeoViet onboarding | Claude | T3 |
| T7 | Docs, README, evaluation numbers, CV bullets | Gemini + Claude | all |

T5 covers:
- Alert queue, then a case.
- Assign, notes, escalate.
- Reviewer close with the four-eyes rule: the reviewer differs from the analyst.
- STR draft export.
- Web pages in the existing React app, behind Supabase Auth.

T6 covers:
- Tenant onboarding script and API-key issuance.
- A replay of a HI-Small slice as live traffic.
- A documented contract that NeoViet uses in its own phase.

Order: T1 and T2 in parallel, then T3 and T4 in parallel, T3b once T2 and T3 are merged, then T5, then T6 and T7. (T3b was split out of T3 on 2026-12-21 so that T3 could merge while T2 was still in review.)

## T1 schema (Claude)
- **Tables:**
  - `tenants`
  - `tenant_members` (user_id, role)
  - `api_keys` (prefix, sha256 hash, revoked_at)
  - `ingest_batches` (idempotency key, payload hash, stored result)
  - `transactions`: tenant, external_id unique per tenant, ts, from/to account, amounts and currencies, payment format, counterparty names, `received_at`
  - `alerts`: tenant, source (`tx_model` | `typology` | `sanctions`), dedupe key unique per tenant, score, evidence jsonb, status
  - `cases`, `case_alerts`
  - `case_events` (append-only)
  - `sanctions_list_versions`: which list version screened a batch. Sanctions hits are stored as alerts with `source = 'sanctions'`; their evidence holds the list, entry id, matched name and score. The entries themselves stay in the committed snapshot the matcher reads.
- **RPCs:**
  - `aml_ingest_batch`: idempotent on the tenant plus the idempotency key, and on the tenant plus the external id.
  - `aml_upsert_alerts`
  - `aml_case_open`, `aml_case_assign`, `aml_case_note`.
  - `aml_case_propose` (analyst proposes `str_filed` or `no_action` with a reason) and `aml_case_review` (a reviewer approves, which closes the case, or returns it). The reviewer must differ from the proposer.
  - Every case write carries an expected revision; a stale one is rejected.
  - `aml_read_alerts` and `aml_read_case` with keyset paging.
- **Tests:** the migrations run on the local PostgreSQL 16 used by the VN desk tests (`agent-fleet/pg16`). Covered: tenant isolation, idempotent replay, four-eyes close, append-only triggers, and a parity test between `schema.sql` and the migrations.
- **Live:** apply the migrations to `aml-monitoring` with the Supabase CLI, then verify the tables, functions and RLS.
