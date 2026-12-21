# Integrating with the AML monitoring service

This is for a fintech that sends its transactions to the service. NeoViet360 is the first tenant.

## 1. Onboarding
The operator runs `scripts/aml_onboard.py --tenant <name> --currency VND --member <user>:analyst --member <user>:reviewer`. This:
- creates the tenant;
- prints one API key (`amlk_<prefix>_<secret>`), shown once. Only its SHA-256 is stored;
- adds the tenant's analysts and reviewers. They must be Supabase Auth users of the AML project.

## 2. Sending transactions
`POST /api/v1/transactions` with `Content-Type: application/json`, or `POST /api/v1/transactions/csv` with a CSV that uses the same column names.

| Header | Value |
|---|---|
| `X-API-Key` (or `Authorization: Bearer`) | the tenant's key |
| `Idempotency-Key` | a UUID per batch. Retrying the same batch with the same key and body returns the stored result (200). The same key with another body is a 409. |

Body: `{"transactions": [...]}`, 1 to 5,000 rows, at most 5 MB.

| Field | Required | Rules |
|---|---|---|
| `external_id` | yes | your unique id, 1–128 characters. Resending it with the same content is reported as a duplicate; with different content, as a conflict. The stored row is never overwritten. |
| `ts` | yes | ISO 8601 with an explicit offset and whole seconds, e.g. `2026-12-21T09:30:00+07:00`. Not in the future. |
| `from_account`, `to_account` | yes | strings, 1–128 characters. |
| `amount`, `currency` | yes | amount > 0 with at most 4 decimals, below 1e20. `currency` must have a reference rate: VND, USD, EUR, GBP, CHF, CAD, AUD, ILS, SAR, BRL, CNY, MXN, INR, RUB, JPY, XBT. Other codes are rejected, never converted at 1.0. |
| `amount_received`, `currency_received` | together or neither | same rules |
| `payment_format` | no | the model scores only `ACH`, `Cheque`, `Credit Card`, `Cash`, `Reinvestment`, `Wire`, `Bitcoin`. Other formats are stored and listed as `not_scored` with the reason. |
| `counterparty_name`, `counterparty_country` | no | name up to 300 characters; country as ISO 3166 alpha-2 |

One invalid row rejects the whole batch (422, with per-row errors). Nothing is stored.

Response (201 when new, 200 when replayed):

| Field | Meaning |
|---|---|
| `batch_id`, `replayed` | the stored batch, and whether this was a replay |
| `inserted` | new rows stored |
| `duplicates`, `conflicts` | known external ids, identical or changed |
| `scored`, `not_scored` | rows the model scored, and rows it skipped with the reason |
| `alerts_created`, `alerts_flagged` | alerts raised by this call, and rows the model flagged |
| `history_rows`, `history_truncated` | history used for scoring, and whether its cap was reached |
| `model` | version and threshold |

## 3. What happens to a batch
- **Model scoring.** Each new row is scored by the frozen transaction model. The features use only this tenant's earlier activity on the same accounts in the prior 7 days, as stored when the batch arrived.
- **Model alerts.** A flagged row becomes a `tx_model` alert. Alerts are deduplicated, so retries never double them.
- **Typology sweep** (T4). A scheduled sweep runs the round-trip, fan-out and pass-through detectors over the tenant's stored transactions and raises `typology` alerts.
- **Sanctions screening** (T3b). Counterparty names are screened against OFAC SDN and the UN consolidated list when that step ships.

## 4. Analysts
Analysts and reviewers sign in with Supabase Auth and use `/api/v1/tenants/{tenant_id}/...`:
- **Alerts:** list them.
- **Cases:** open a case from alerts, then assign, note and propose `str_filed` or `no_action`. A reviewer, never the proposer, approves or returns the case. Every step is in the case timeline.
- **STR draft:** export it as JSON or Markdown. It is a draft for the compliance officer, not the State Bank of Vietnam's official form.

## 5. NeoViet360 mapping (proposed)
| NeoViet360 | Service field |
|---|---|
| payment or transfer id | `external_id` |
| payer / payee virtual account | `from_account` / `to_account` |
| amount in VND | `amount`, `currency = "VND"` |
| VietQR / NAPAS instant transfer | `payment_format = "Wire"` (see the note below) |
| counterparty name and bank country | `counterparty_name`, `counterparty_country` |

Note: the transaction model was trained on IBM's synthetic HI-Small data, whose payment formats are US-style. "Wire" is the closest format for instant interbank transfers. Scores on NeoViet traffic have not been validated; treat them as triage signals and re-evaluate on labelled NeoViet data before relying on thresholds.

## 6. Demo traffic
`scripts/aml_replay_demo.py --api <url> --key <key> --rows 2000` replays a slice of the committed HI-Small data. The timestamps are shifted to the recent past and the labels are never sent. Its Idempotency-Keys are deterministic, so running it twice stores nothing twice.
