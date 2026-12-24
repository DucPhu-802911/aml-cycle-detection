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
   account group                           list versions recorded per batch;
                                           > AML_INLINE_SCREEN_MAX_NAMES distinct
                                           names: queued, screened by the hourly
                                           worker (sanctions.status = "pending")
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

### Background screening of large batches

A batch whose newly stored rows carry more distinct counterparty names than `AML_INLINE_SCREEN_MAX_NAMES`
(default 500; a non-integer value makes ingest answer 503 before anything is stored) is stored and scored in
the request as usual, but its screening is deferred:

1. The ingest queues the batch (`aml_defer_screening`, table `batch_screening_queue`) and answers 201 with
   `sanctions: {"status": "pending", "distinct_names", "rows_to_screen", "enqueued_at", ...}`, not a 503.
2. The hourly detection workflow first runs `scripts/run_screening.py`
   (`api/aml_service/screening_worker.py`). It claims one batch at a time with a lease
   (`aml_claim_pending_screening`, `FOR UPDATE SKIP LOCKED`; default lease 15 min), reads the rows the batch
   stored (`aml_read_batch_names`), screens them with `screening.screen_targets` (the inline code path:
   same snapshot handling, dedupe keys and list-version record) and commits with `aml_screen_commit`, which
   also marks the queue row done in the same transaction. It stops after 50 batches or 20 minutes.
3. Replays of a queued batch answer `pending` until the worker has committed, then the recorded result.
   A replay never screens a queued batch itself, even if the threshold changed, so only one snapshot ever
   screens a batch. Clients can also poll `GET /api/v1/batches/{batch_id}/screening`.

Concurrency and failures: two workers never hold the same batch (locked rows are skipped and a running
lease is not claimable). A worker that dies leaves a lease that expires; the next run takes the batch over
(`attempts` counts claims). If a stale worker still commits, the first commit wins and the late one reports
the recorded screening (`aml_screen_commit` is idempotent per batch). A failed batch records `last_error`
and keeps its lease until it expires, so it is retried by a later run, not in a loop (hourly, then once a day after
5 attempts; it is never dropped); the screening step's
failure does not skip detection but fails the workflow at the end.

## 2. Components

| Part | Code | Notes |
|---|---|---|
| Schema and RPCs | `supabase/migrations/20261221_aml_core.sql` … `20270102_aml_demo_tenant.sql` | Thirteen migrations; `supabase/schema.sql` is their concatenation (checked by a parity test). |
| Ingest API | `api/aml_service/ingest.py`, `routes.py` | API-key auth (prefix + SHA-256, never the key itself), JSON and CSV. |
| Screening | `api/aml_service/screening.py`, `aml_sanctions/` | Committed snapshot (20,643 entries on 2026-12-21; the current count is in `data/sanctions/manifest.json`), threshold 0.93 from `config/sanctions.yml`. |
| Background screening | `api/aml_service/screening_worker.py`, `scripts/run_screening.py` | Large batches queued by the ingest; run hourly before detection. |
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
- **Audit:** `case_events`, `aml_alert_events` and `aml_detection_runs` are append-only (UPDATE, DELETE and
  TRUNCATE raise; the one exception is the nightly reset of a demo tenant's own `case_events`); `batch_screenings` records which list versions screened each batch. Assign, notes,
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
- **Escalation.** A fan-out or pass-through alert is one per account and day. While it is still open, a later run
  that finds a higher severity replaces its severity, transactions, reasons, evidence and `as_of`; the replaced
  values go to the append-only `aml_alert_events`. Alerts in a case or closed never change.
- **Late rows.** Rows received since the tenant's last successful run whose `ts` is too old for the trailing window
  to hold their whole pattern (older than `since_hours` minus two step gaps) are swept in their own window around
  each such UTC day (`aml_late_transaction_days`). One run sweeps at most 62 days, newest first; the rest is counted
  in `details.late_days_skipped` and printed as a workflow warning. Load a longer backfill in parts, one hourly run apart.

## 5. API (prefix `/api/v1`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/transactions` | `X-API-Key` (or `Authorization: Bearer <key>`) + `Idempotency-Key` | Ingest up to 5,000 JSON rows; body ≤ 5 MiB = 5,242,880 bytes (413); 60 requests / 60 s per key in each API process, counted in memory (429 with `Retry-After`) |
| POST | `/transactions/csv` | same | Same rules, CSV body |
| GET | `/batches/{batch_id}/screening` | `X-API-Key` | The batch's sanctions screening: recorded result, or `pending` while a large batch is queued |
| GET | `/health/jobs` | none | Whether the scheduled jobs start: `ok`, `warning` (200) or `failing` (503), with the reasons; no tenant data |
| GET | `/me` | Bearer | The caller's tenant memberships and roles |
| GET | `/tenants/{tenant_id}/alerts` | Bearer (member) | Keyset-paged alerts, status filter |
| GET / POST | `/tenants/{tenant_id}/cases` | Bearer (member) | List cases; open a case from alerts |
| GET | `/tenants/{tenant_id}/cases/{case_id}` | Bearer (member) | Case, alerts, transactions, events |
| POST | `…/cases/{case_id}/assign`, `/notes`, `/propose` | Bearer (member) | Analyst actions, `expected_revision` |
| POST | `…/cases/{case_id}/review` | Bearer (reviewer/admin, not the proposer) | Approve (close) or return |
| GET | `…/cases/{case_id}/str-draft?format=json\|md` | Bearer (member) | STR draft for the compliance officer |

Calls are limited to 240 per minute and address before any key or token is looked up. From a browser, only the web app's
origin may call `/api/v1` (`AML_V1_CORS_ORIGINS`, comma-separated; the default is the production site and local
development). Server-to-server calls send no `Origin` and are not affected.

## 6. Operations

- **Supabase project:** `aml-monitoring`. The first nine migrations (up to `20261229`) are applied (the last on 2026-12-23) with the
  Supabase CLI; the source of the 37 live `aml_*` functions was compared with the repository and matches. This
  is not verifiable from the repository; re-check after any new migration.
- **API on Render** needs `AML_SUPABASE_URL`, `AML_SUPABASE_SERVICE_ROLE_KEY` and `AML_SUPABASE_ANON_KEY`;
  the web build needs `VITE_AML_SUPABASE_URL` and `VITE_AML_SUPABASE_ANON_KEY` (see `web/.env.example`).
- **Schedules.** GitHub starts scheduled workflows hours late on this repository (the hourly detection ran three
  times in the first 18 hours of 2026-12-22 UTC). Supabase `pg_cron` therefore starts `detection.yml` every hour
  and `sanctions_refresh.yml` daily at 03:00 UTC ([`ops/aml_schedules.sql`](../ops/aml_schedules.sql)), using a
  fine-grained GitHub token (this repository, Actions read/write) kept in Supabase Vault as
  `github_aml_dispatch_token`. The GitHub schedules stay as a backstop; both jobs are safe to repeat. When the
  token expires, replace it with `vault.update_secret`.
- **Job health.** `pg_net` is asynchronous, so `cron.job_run_details` says "succeeded" even when GitHub refuses the
  start. Every request is therefore recorded in `aml_workflow_dispatches`, and the job `aml-dispatch-check` (every
  15 minutes) copies GitHub's answer there. `GET /api/v1/health/jobs` and the last step of the hourly workflow
  (`scripts/check_job_health.py`, which turns the run red so GitHub notifies the owner) report a refused or missing
  answer, a schedule that stopped, batches that failed screening 5 times, and, when GitHub sends it, a token expiry
  less than 14 days away. They also warn when the sanctions snapshot has not changed for more than
  14 days (`SNAPSHOT_STALE_DAYS`); ingest then adds `sanctions.snapshot_warning` and keeps screening. After the token expires, the workflow still runs from GitHub's own, late schedule.
- **Retention.** `aml-dispatch-check` deletes `cron.job_run_details` after 30 days and dispatch records after 90.
  `aml_detection_runs`, `aml_alert_events` and `case_events` are audit records and are never deleted (about 8,800
  small detection-run rows per tenant and year).
- **Migrations `20261230` to `20270101`** must be applied before the code that needs them is deployed or merged (the
  hourly workflow runs from `main`): detection calls `aml_late_transaction_days` and `aml_read_job_health`. Then
  re-run `ops/aml_schedules.sql`.
- **Hourly detection** runs only when the repository secrets `AML_SUPABASE_URL` and
  `AML_SUPABASE_SERVICE_ROLE_KEY` exist; otherwise the workflow skips with a notice. It screens queued
  batches (`scripts/run_screening.py`) before the detection sweep.
- **Migration `20261228_aml_deferred_screening.sql`** (applied) is required by this code: the ingest calls `aml_read_screening_status` on replays and `aml_defer_screening` for large
  batches.
- **Migration `20261229_aml_evidence_checks.sql`** only tightens input checks in `aml_upsert_alerts` and
  `aml_record_screening`. The API and workers already send what it requires, so it could be applied independently of a
  deploy (applied).
- **Sanctions refresh:** `.github/workflows/sanctions_refresh.yml` rebuilds the snapshot daily and refuses
  a list whose size drifts more than 20%.
- **Demo.** The tenant "Demo bank" (`tenants.is_demo`) has two public accounts, an analyst and a reviewer, behind the
  buttons on the sign-in card (`VITE_AML_DEMO_PASSWORD`). Its transactions are a replay of HI-Small rows. Every night at
  00:17 ICT `aml_reset_demo()` deletes its cases and leaves three example cases; it takes at most 500 case actions in 24
  hours. The case log of every other tenant stays append-only. Setup: [`ops/aml_demo.sql`](../ops/aml_demo.sql).
- **Tests:** `pytest` runs everything; the PostgreSQL tests (`tests/db`, `tests/test_detection_e2e.py`) need
  `AML_TEST_DATABASE_URL` pointing at a disposable PostgreSQL 16 and run in CI job `test-db-postgres`.

## 7. Limits

- Up to `AML_INLINE_SCREEN_MAX_NAMES` (default 500) distinct counterparty names are screened inside the
  request; larger batches are screened by the hourly worker, so their sanctions alerts can arrive up to about
  an hour (plus the worker's own run) after ingest. The committed benchmark
  `data/sanctions/bench_screening.json` (`scripts/bench_screening.py`, 5,000 distinct synthetic names, single
  machine) measured 3.46 s in total, 0.69 ms mean and 1.21 ms p95 per name (17.65 s for the pre-optimisation
  code in the same run); `tests/db/test_screening_api.py` bounds a 5,000-name screening step at < 90 s.
- Only batches queued by the ingest are picked up by the worker. A batch whose inline screening failed (503)
  is completed by replaying the request, as before; nothing sweeps batches that were never replayed.
- The ingest API takes no bank codes. Each account gets its own placeholder bank, so the model's `is_same_bank`
  is always 0 and `bank_pair_cnt_24h` counts one account pair only. Reasons about the bank corridor are left out for that
  reason. In a sample of 667 transactions of 2022-09-08 (published accounts only) placeholder and real banks
  flagged the same 6 transactions, and no probability moved by more than 0.0088: an indication, not proof.
- Detection is label-free and was calibrated on synthetic data (HI-Small); its precision there does not
  transfer to a real bank without recalibration.
- The STR draft is a working document. It is not the State Bank of Vietnam's official form.
