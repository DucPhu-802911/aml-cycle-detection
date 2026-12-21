"""Replay a slice of the HI-Small research data into the monitoring API as if it were live traffic.

    python scripts/aml_replay_demo.py --api https://aml-cycle-api.onrender.com --key amlk_... --rows 2000

- Uses data/processed/account_transactions.parquet (the committed HI-Small subset). The laundering
  labels are never sent; they stay in the research data for evaluation.
- Timestamps keep their gaps but are shifted so the newest replayed row lands one hour before now.
  The rows are sent with an explicit +07:00 offset, at whole-second precision.
- Currencies are mapped from the dataset's names to ISO codes. Rows in a currency without a reference
  rate are skipped and counted, never converted at 1.0. Amounts are sent with 4 decimals, and rows that
  would round to 0 are skipped and counted too.
- Batches use deterministic Idempotency-Keys (uuid5 of the slice and batch number), so running the
  same replay twice stores nothing twice.
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api.aml_service.ingest import ISO_TO_MODEL_CURRENCY  # noqa: E402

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


def to_api_rows(raw: list[dict[str, Any]], now: datetime) -> tuple[list[dict[str, Any]], int]:
    if not raw:
        return [], 0
    parsed = [datetime.strptime(str(r["ts"])[:16], "%Y-%m-%d %H:%M") for r in raw]
    shift = (now.astimezone(VN).replace(tzinfo=None) - timedelta(hours=1)) - max(parsed)
    out, skipped = [], 0
    for r, ts in zip(raw, parsed):
        cur, cur_r = MODEL_TO_ISO.get(r["currency_paid"]), MODEL_TO_ISO.get(r["currency_received"])
        if cur is None or cur_r is None:
            skipped += 1
            continue
        # The API keeps 4 decimals; tiny amounts (e.g. some Bitcoin rows) would round to 0 and are skipped.
        if round(r["amount_paid"], 4) <= 0 or round(r["amount_received"], 4) <= 0:
            skipped += 1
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


def replay(client: Any, api_key: str, rows: list[dict[str, Any]], *, batch_size: int = 500, slice_id: str = "demo") -> dict:
    """Send rows with deterministic Idempotency-Keys; `client` is an httpx-compatible client."""
    totals = {"batches": 0, "replayed_batches": 0, "inserted": 0, "duplicates": 0, "conflicts": 0, "scored": 0, "alerts_created": 0, "errors": []}
    for n, chunk in enumerate(batches(rows, batch_size)):
        idem = str(uuid.uuid5(NAMESPACE, f"{slice_id}:{n}:{chunk[0]['external_id']}:{len(chunk)}"))
        resp = client.post("/api/v1/transactions", content=json.dumps({"transactions": chunk}),
                           headers={"X-API-Key": api_key, "Idempotency-Key": idem, "Content-Type": "application/json"})
        totals["batches"] += 1
        if resp.status_code not in (200, 201):
            totals["errors"].append({"batch": n, "status": resp.status_code, "detail": resp.text[:300]})
            continue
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
    args = ap.parse_args(argv)
    rows, skipped = to_api_rows(load_rows(args.rows, args.offset), datetime.now(timezone.utc))
    with httpx.Client(base_url=args.api.rstrip("/"), timeout=120) as client:
        totals = replay(client, args.key, rows, batch_size=args.batch_size, slice_id=f"{args.offset}:{args.rows}")
    totals["skipped_no_reference_rate"] = skipped
    print(json.dumps(totals, indent=2))
    return 0 if not totals["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
