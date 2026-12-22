# Transaction Monitoring Service

The research pipeline in this repository runs offline over IBM AML HI-Small. The monitoring service turns
the same detectors and model into a multi-tenant service that a bank (or the NeoViet360 demo) can send live
transactions to. It stores each new valid transaction (repeats are reported as duplicates or conflicts),
scores the eligible ones, screens the counterparty names of newly stored rows against sanctions lists,
runs the typology detectors every hour and lets analysts work the resulting alerts in cases.

Integration contract for senders: [INTEGRATION.md](INTEGRATION.md). Sanctions matcher and its evaluation:
[SANCTIONS.md](SANCTIONS.md). Model: [MODEL_CARD.md](MODEL_CARD.md).

## 1. Flow

```
bank / NeoViet360 ──X-API-Key──▶ POST /api/v1/transactions (JSON) or /api/v1/transactions/csv
                                   │  validate (whole-second ISO 8601 with offset, exact decimals, ≤ 5,000 rows)
                                   ▼
                     aml_ingest_batch  ── idempotent on (tenant, Idempotency-Key) and (tenant, external_id)
                                   │  stored first; the steps below never lose a stored batch
                   ┌───────────────┴────────────────┐
                   ▼                                ▼
   LightGBM scoring (tx_model alerts)     OFAC SDN + UN screening (sanctions alerts)
   history read point-in-time per          each distinct counterparty once,
   account group                           list versions recorded per batch
                   └───────────────┬────────────────┘
                                   ▼
                 alerts (dedupe key unique per tenant)  ◀── hourly typology detection
                                   │                         (2-3 hop cycles, fan-out,
                                   ▼                          pass-through; GitHub Actions)
        analysts (Supabase Auth) ── cases: open → assign/notes → propose → reviewer approves or returns
                                   │                    four-eyes; expected revision on writes to an open case
                                   ▼
                      STR draft (JSON / Markdown), labelled as a draft, never as the SBV form
```

If scoring or screening fails after the batch is stored, the response is **503** with the `batch_id` and
the `unfinished` steps. Replaying the same request (same `Idempotency-Key` and body) completes them without
duplicating rows or alerts.

## 2. Components

| Part | Code | Notes |
|---|---|---|
| Schema and RPCs | `supabase/migrations/20261221_aml_core.sql` … `20261225_aml_screening_commit.sql` | Five migrations; `supabase/schema.sql` is their concatenation (checked by a parity test). |
| Ingest API | `api/aml_service/ingest.py`, `routes.py` | API-key auth (prefix + SHA-256, never the key itself), JSON and CSV. |
| Screening | `api/aml_service/screening.py`, `aml_sanctions/` | Committed snapshot (20,643 entries), threshold 0.93 from `config/sanctions.yml`. |
| Detection | `aml_detection/`, `scripts/run_detection.py`, `.github/workflows/detection.yml` | DuckDB SQL ports of the Spark detectors; hourly sweep of active tenants. |
| Cases API | `api/aml_service/cases.py`, `auth.py` | Supabase Auth bearer tokens; roles only from `tenant_members`. |
| Web | `web/src/features/monitoring/` | Alert queue, case list, case detail, four-eyes actions, STR download. |
| Onboarding | `scripts/aml_onboard.py`, `scripts/aml_replay_demo.py` | Tenant + API key + members; HI-Small replay as live traffic. |

## 3. Security model

- **Database:** every function an API calls is `SECURITY DEFINER`, owned by `aml_owner`, with
  `search_path = pg_catalog, pg_temp`. Row-level security is on for every table. The `anon` and
  `authenticated` roles get no table, sequence or function privileges; only `service_role` executes entry points.
- **Tenancy:** the tenant comes from the API key (ingest) or from the caller's membership (cases), never from
  the request body. Cross-tenant reads return 404, non-members 403.
- **Four-eyes:** a case closes only through `aml_case_review` by a reviewer or admin who is not the proposer.
  The database enforces it; the web UI only mirrors the rule and fails closed.
- **Audit:** `case_events` and `aml_detection_runs` are append-only (UPDATE, DELETE and
  TRUNCATE raise); `batch_screenings` records which list versions screened each batch. Assign, notes,
  propose and review on an existing case carry `expected_revision`; a stale one is a 409.
- **Errors:** database errors are tagged (`[AML_VALIDATION]` 422, `[AML_CONFLICT]` 409, `[AML_FORBIDDEN]` 403,
  `[AML_NOT_FOUND]` 404); anything untagged is a 503 without internals.
- **Web session:** the access token stays in Supabase's session; it is never part of a query key or cache.
  A tenant switch drops the cached alerts and cases of the previous tenant; sign-out, session end and a user
  change drop all cached monitoring data.

## 4. Point-in-time rules

- `received_at` and batch `created_at` are stamped by the database clock (`clock_timestamp()`) after the
  ingest lock. Transaction timestamps (`ts`) must be whole seconds (enforced in SQL).
- Scoring reads an account's history only from batches whose per-tenant sequence number is at most the
  scored batch's own, so a batch never sees rows stored after it.
- Detection reads the window `[as_of − since_hours, as_of]` restricted to rows received by `as_of`; `as_of`
  defaults to the database clock (`aml_db_now()`), never the job host's clock.
- Alerts are upserted on a dedupe key, so re-running detection over overlapping windows creates no duplicates.

## 5. API (prefix `/api/v1`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/transactions` | `X-API-Key` (or `Authorization: Bearer <key>`) + `Idempotency-Key` | Ingest up to 5,000 JSON rows; body ≤ 5 MiB = 5,242,880 bytes (413); 60 requests / 60 s per key in each API process, counted in memory (429 with `Retry-After`) |
| POST | `/transactions/csv` | same | Same rules, CSV body |
| GET | `/me` | Bearer | The caller's tenant memberships and roles |
| GET | `/tenants/{tenant_id}/alerts` | Bearer (member) | Keyset-paged alerts, status filter |
| GET / POST | `/tenants/{tenant_id}/cases` | Bearer (member) | List cases; open a case from alerts |
| GET | `/tenants/{tenant_id}/cases/{case_id}` | Bearer (member) | Case, alerts, transactions, events |
| POST | `…/cases/{case_id}/assign`, `/notes`, `/propose` | Bearer (member) | Analyst actions, `expected_revision` |
| POST | `…/cases/{case_id}/review` | Bearer (reviewer/admin, not the proposer) | Approve (close) or return |
| GET | `…/cases/{case_id}/str-draft?format=json\|md` | Bearer (member) | STR draft for the compliance officer |

## 6. Operations

- **Supabase project:** `aml-monitoring`. The maintainer applied the five migrations on 2026-12-21/22 with the
  Supabase CLI and checked them there (32 `aml_*` functions, RLS on every public table). This is not
  verifiable from the repository; re-check after any new migration.
- **API on Render** needs `AML_SUPABASE_URL`, `AML_SUPABASE_SERVICE_ROLE_KEY` and `AML_SUPABASE_ANON_KEY`;
  the web build needs `VITE_AML_SUPABASE_URL` and `VITE_AML_SUPABASE_ANON_KEY` (see `web/.env.example`).
- **Hourly detection** runs only when the repository secrets `AML_SUPABASE_URL` and
  `AML_SUPABASE_SERVICE_ROLE_KEY` exist; otherwise the workflow skips with a notice.
- **Sanctions refresh:** `.github/workflows/sanctions_refresh.yml` rebuilds the snapshot daily and refuses
  a list whose size drifts more than 20%.
- **Tests:** `pytest` runs everything; the PostgreSQL tests (`tests/db`, `tests/test_detection_e2e.py`) need
  `AML_TEST_DATABASE_URL` pointing at a disposable PostgreSQL 16 and run in CI job `test-db-postgres`.

## 7. Limits

- Screening 5,000 distinct counterparty names (the largest batch) runs inside the request;
  `tests/db/test_screening_api.py` bounds the screening step at < 90 s. The committed benchmark
  `data/sanctions/bench_screening.json` (`scripts/bench_screening.py`, 5,000 distinct synthetic names, single
  machine) measured 3.46 s in total, 0.69 ms mean and 1.21 ms p95 per name (17.65 s for the pre-optimisation code in the same run). Senders should keep batches
  small; a background screening job is planned.
- Detection is label-free and was calibrated on synthetic data (HI-Small); its precision there does not
  transfer to a real bank without recalibration.
- The STR draft is a working document. It is not the State Bank of Vietnam's official form.
