"""Replay a slice of the HI-Small research data into the monitoring API as if it were live traffic.

    python scripts/aml_replay_demo.py --api https://aml-cycle-api.onrender.com --key amlk_... --rows 2000

- Uses data/processed/account_transactions.parquet (the committed HI-Small subset). The laundering
  labels are never sent; they stay in the research data for evaluation.
- Timestamps keep their gaps but are shifted so the newest replayed row lands on the anchor
  (--anchor, default: the start of the current UTC hour minus one hour). The anchor is printed; pass it again
  to retry the same replay. Rows are sent with an explicit +07:00 offset, at whole-second precision.
- Currencies are mapped from the dataset's names to ISO codes. Rows in a currency without a reference
  rate are skipped and counted, never converted at 1.0. Amounts are sent with 4 decimals, and rows that
  would round to 0 are skipped and counted too.
- Batches use deterministic Idempotency-Keys (uuid5 of the slice, the anchor and the batch), so running
  the same replay again stores nothing twice. A different anchor gives new keys, but the transaction ids are
  the same, so those rows come back as conflicts (same id, other time) and are not stored again either.
- Transient failures (429, 5xx, network errors) are retried with the same Idempotency-Key. If a batch still
  fails, the replay stops there: later batches are never sent ahead of an earlier one.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api.aml_service.ingest import ISO_TO_MODEL_CURRENCY, MAX_BATCH_ROWS  # noqa: E402

MODEL_TO_ISO = {v: k for k, v in ISO_TO_MODEL_CURRENCY.items()}
VN = timezone(timedelta(hours=7))
NAMESPACE = uuid.UUID("6f1c7c2e-8a7e-4c55-9d0e-6a3a0e2f7b11")


def load_rows(limit: int, offset: int = 0) -> list[dict[str, Any]]:
    import duckdb

    path = ROOT / "data" / "processed" / "account_transactions.parquet"
    con = duckdb.connect(":memory:")
    rows = con.execute(
        "select tx_id, ts, src, dst, amount_paid, currency_paid, amount_received, currency_received, payment_format "
        "from read_parquet(?) order by ts, tx_id limit ? offset ?", [str(path), limit, offset]
    ).fetchall()
    con.close()
    cols = ["tx_id", "ts", "src", "dst", "amount_paid", "currency_paid", "amount_received", "currency_received", "payment_format"]
    return [dict(zip(cols, r)) for r in rows]


def default_anchor(now: datetime) -> datetime:
    """Start of the current UTC hour minus one hour: stable for an hour, always in the past."""
    return now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


def to_api_rows(raw: list[dict[str, Any]], anchor: datetime) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Shift the rows so the newest one lands on `anchor` (an aware datetime, at or before now).

    Returns (rows, skipped) where skipped counts rows left out by reason: ``no_reference_rate`` (a currency
    without an ISO code / reference rate) and ``rounds_to_zero`` (an amount that is 0 at 4 decimals).
    """
    skipped = {"no_reference_rate": 0, "rounds_to_zero": 0}
    if not raw:
        return [], skipped
    parsed = [datetime.strptime(str(r["ts"])[:16], "%Y-%m-%d %H:%M") for r in raw]
    shift = anchor.astimezone(VN).replace(tzinfo=None, microsecond=0) - max(parsed)
    out = []
    for r, ts in zip(raw, parsed):
        cur, cur_r = MODEL_TO_ISO.get(r["currency_paid"]), MODEL_TO_ISO.get(r["currency_received"])
        if cur is None or cur_r is None:
            skipped["no_reference_rate"] += 1
            continue
        # The API keeps 4 decimals; tiny amounts (e.g. some Bitcoin rows) would round to 0 and are skipped.
        if round(r["amount_paid"], 4) <= 0 or round(r["amount_received"], 4) <= 0:
            skipped["rounds_to_zero"] += 1
            continue
        local = (ts + shift).replace(microsecond=0, tzinfo=VN)
        out.append({
            "external_id": f"hi-small-{r['tx_id']}",
            "ts": local.isoformat(),
            "from_account": str(r["src"]),
            "to_account": str(r["dst"]),
            "amount": f"{r['amount_paid']:.4f}",
            "currency": cur,
            "amount_received": f"{r['amount_received']:.4f}",
            "currency_received": cur_r,
            "payment_format": r["payment_format"],
        })
    return out, skipped


def batches(rows: list[dict[str, Any]], size: int) -> Iterable[list[dict[str, Any]]]:
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


TRANSIENT = {429, 500, 502, 503, 504}


def _post_with_retries(client: Any, chunk: list[dict[str, Any]], headers: dict[str, str], *, attempts: int,
                       backoff: float, sleep=time.sleep) -> tuple[Any, str | None]:
    """POST one batch, retrying transient failures with the same Idempotency-Key. Returns (response, error)."""
    body = json.dumps({"transactions": chunk})
    last_error = None
    for attempt in range(attempts):
        try:
            resp = client.post("/api/v1/transactions", content=body, headers=headers)
        except Exception as exc:  # httpx.HTTPError and friends: the request may or may not have landed
            resp, last_error = None, f"{type(exc).__name__}: {exc}"[:300]
        else:
            if resp.status_code not in TRANSIENT:
                return resp, None
            last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
        if attempt + 1 < attempts:
            wait = backoff * (2 ** attempt)
            retry_after = resp.headers.get("Retry-After") if resp is not None else None
            if retry_after and retry_after.isdigit():
                wait = max(wait, float(retry_after))
            sleep(min(wait, 120.0))
    return None, last_error


def replay(client: Any, api_key: str, rows: list[dict[str, Any]], *, batch_size: int = 500, slice_id: str = "demo",
           attempts: int = 5, backoff: float = 2.0, sleep=time.sleep) -> dict:
    """Send rows in order with deterministic Idempotency-Keys; `client` is an httpx-compatible client.

    Stops at the first batch that still fails after retries, so history is never sent out of order.
    """
    if not 1 <= batch_size <= MAX_BATCH_ROWS:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_ROWS}")
    totals = {"batches": 0, "replayed_batches": 0, "inserted": 0, "duplicates": 0, "conflicts": 0, "scored": 0,
              "alerts_created": 0, "errors": [], "stopped_at_batch": None}
    for n, chunk in enumerate(batches(rows, batch_size)):
        idem = str(uuid.uuid5(NAMESPACE, f"{slice_id}:{n}:{chunk[0]['external_id']}:{len(chunk)}"))
        headers = {"X-API-Key": api_key, "Idempotency-Key": idem, "Content-Type": "application/json"}
        resp, error = _post_with_retries(client, chunk, headers, attempts=attempts, backoff=backoff, sleep=sleep)
        totals["batches"] += 1
        if resp is None or resp.status_code not in (200, 201):
            status = resp.status_code if resp is not None else None
            detail = error if resp is None else resp.text[:300]
            totals["errors"].append({"batch": n, "status": status, "detail": detail})
            totals["stopped_at_batch"] = n
            break
        body = resp.json()
        if body.get("replayed"):
            totals["replayed_batches"] += 1
            continue
        totals["inserted"] += body["inserted"]
        totals["duplicates"] += len(body["duplicates"])
        totals["conflicts"] += len(body["conflicts"])
        totals["scored"] += body["scored"]
        totals["alerts_created"] += body["alerts_created"]
    return totals


def main(argv: list[str] | None = None) -> int:
    import httpx

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--api", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--rows", type=int, default=2000)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--anchor", help="ISO time the newest row lands on (default: start of this UTC hour - 1 h); "
                                     "reuse the printed value to retry the same replay")
    args = ap.parse_args(argv)
    if not 1 <= args.batch_size <= MAX_BATCH_ROWS:
        ap.error(f"--batch-size must be between 1 and {MAX_BATCH_ROWS}")
    now = datetime.now(timezone.utc)
    try:
        anchor = datetime.fromisoformat(args.anchor) if args.anchor else default_anchor(now)
    except ValueError:
        ap.error(f"--anchor is not an ISO 8601 time: {args.anchor!r}")
    if anchor.tzinfo is None:
        ap.error("--anchor needs a UTC offset, e.g. 2026-12-22T03:00:00+00:00")
    if anchor > now:
        ap.error("--anchor must not be in the future")
    anchor = anchor.astimezone(timezone.utc).replace(microsecond=0)
    rows, skipped = to_api_rows(load_rows(args.rows, args.offset), anchor)
    with httpx.Client(base_url=args.api.rstrip("/"), timeout=120) as client:
        totals = replay(client, args.key, rows, batch_size=args.batch_size,
                        slice_id=f"{args.offset}:{args.rows}:{anchor.isoformat()}")
    totals["anchor"] = anchor.isoformat()
    totals["skipped_no_reference_rate"] = skipped["no_reference_rate"]
    totals["skipped_rounds_to_zero"] = skipped["rounds_to_zero"]
    print(json.dumps(totals, indent=2))
    return 0 if not totals["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
