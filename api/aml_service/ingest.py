"""Ingest a tenant's transactions: validate, store idempotently, score new rows, raise alerts.

Contract:
- **Rows.** Required fields: external_id, ts, from_account, to_account, amount, currency. Optional:
  amount_received + currency_received (both or neither), payment_format, counterparty_name,
  counterparty_country.
- **Timestamps** need an explicit UTC offset; a naive timestamp is ambiguous and is rejected.
- **Currencies** must be ISO codes with a fixed reference rate in pipeline.config.FX_TO_USD. Any
  other code is rejected, never converted at 1.0 (no silent FX).
- **Scoring.** The frozen transaction model scores only newly stored rows whose payment_format is
  one the model knows. The other rows are stored and reported as not scored, with the reason.
- **History.** Model features use the tenant's stored transactions on the same accounts in the
  7 days before each row, the model's longest window. Local time for hour-of-day features is
  AML_LOCAL_TZ (default Asia/Ho_Chi_Minh).
- **Replays.** Replaying an Idempotency-Key with the same payload returns the stored result and
  re-runs alert creation for its inserted rows. Alerts are deduplicated, so an alert step that
  failed earlier is completed and nothing is doubled.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from pipeline.config import FX_TO_USD
from pipeline.tx_features import PAYMENT_FORMATS

from .repo import Repo

MAX_BATCH_ROWS = 5_000
MAX_HISTORY_ROWS = 15_000  # the scorer accepts at most 20,000 rows per call (batch + history)
MAX_ERRORS = 100
HISTORY_WINDOW = timedelta(days=7)

# ISO 4217 (and XBT for Bitcoin) -> the currency names the model and FX table use.
ISO_TO_MODEL_CURRENCY: dict[str, str] = {
    "USD": "US Dollar", "EUR": "Euro", "GBP": "UK Pound", "CHF": "Swiss Franc", "CAD": "Canadian Dollar",
    "AUD": "Australian Dollar", "ILS": "Shekel", "SAR": "Saudi Riyal", "BRL": "Brazil Real", "CNY": "Yuan",
    "MXN": "Mexican Peso", "INR": "Rupee", "RUB": "Ruble", "JPY": "Yen", "XBT": "Bitcoin", "VND": "VND",
}
assert set(ISO_TO_MODEL_CURRENCY.values()) <= set(FX_TO_USD), "every accepted currency needs a reference rate"
_FORMAT_BY_LOWER = {f.lower(): f for f in PAYMENT_FORMATS}
_FIELDS = (
    "external_id", "ts", "from_account", "to_account", "amount", "currency", "amount_received",
    "currency_received", "payment_format", "counterparty_name", "counterparty_country",
)


class IngestError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


def _local_tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("AML_LOCAL_TZ", "Asia/Ho_Chi_Minh"))


# -- parsing ---------------------------------------------------------------------------------------
def parse_json_payload(raw: bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IngestError(422, f"Body is not valid UTF-8 JSON: {exc}") from exc
    if isinstance(data, dict):
        data = data.get("transactions")
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise IngestError(422, 'Send a JSON array of transactions or {"transactions": [...]}.')
    return data


def parse_csv_payload(raw: bytes) -> list[dict[str, Any]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestError(422, "CSV must be UTF-8 encoded.") from exc
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise IngestError(422, "CSV needs a header row.")
    unknown = [f for f in reader.fieldnames if f and f.strip() not in _FIELDS]
    if unknown:
        raise IngestError(422, f"Unknown CSV columns: {', '.join(unknown)}. Allowed: {', '.join(_FIELDS)}.")
    return [{k.strip(): (v if v != "" else None) for k, v in row.items() if k} for row in reader]


# -- validation ------------------------------------------------------------------------------------
def _clean(value: Any, max_len: int = 128) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s[:max_len + 1] if s else None


def _amount(value: Any) -> Decimal | None:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= 0 or d != d.quantize(Decimal("0.0001")) or d >= Decimal("1e20"):
        return None
    return d.normalize()


def validate_rows(rows: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Return canonical rows, or raise 422 with per-row errors (the whole batch is rejected)."""
    if not rows:
        raise IngestError(422, "The batch is empty.")
    if len(rows) > MAX_BATCH_ROWS:
        raise IngestError(413, f"At most {MAX_BATCH_ROWS:,} transactions per batch (got {len(rows):,}).")
    errors: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def err(i: int, field: str, msg: str) -> None:
        if len(errors) < MAX_ERRORS:
            errors.append({"row": i, "field": field, "message": msg})

    for i, r in enumerate(rows):
        extra = set(r) - set(_FIELDS)
        if extra:
            err(i, ",".join(sorted(extra)), "unknown field")
        ext = _clean(r.get("external_id"))
        if not ext or len(ext) > 128:
            err(i, "external_id", "required, 1 to 128 characters")
        elif ext in seen:
            err(i, "external_id", "appears twice in the batch")
        else:
            seen.add(ext)
        ts_raw = _clean(r.get("ts"), 64)
        ts = None
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")) if ts_raw else None
        except ValueError:
            ts = None
        if ts is None:
            err(i, "ts", "required ISO 8601 timestamp")
        elif ts.tzinfo is None:
            err(i, "ts", "needs an explicit UTC offset, e.g. 2026-12-21T09:30:00+07:00")
        elif ts > now:
            err(i, "ts", "is in the future")
        frm, to = _clean(r.get("from_account")), _clean(r.get("to_account"))
        if not frm or len(frm) > 128:
            err(i, "from_account", "required, 1 to 128 characters")
        if not to or len(to) > 128:
            err(i, "to_account", "required, 1 to 128 characters")
        amount = _amount(r.get("amount"))
        if amount is None:
            err(i, "amount", "positive number with at most 4 decimals")
        cur = _clean(r.get("currency"), 8)
        if cur not in ISO_TO_MODEL_CURRENCY:
            err(i, "currency", f"must be one of {', '.join(sorted(ISO_TO_MODEL_CURRENCY))} (no reference rate otherwise)")
        amount_r_raw, cur_r = r.get("amount_received"), _clean(r.get("currency_received"), 8)
        amount_r = None
        if (amount_r_raw in (None, "")) != (cur_r is None):
            err(i, "amount_received", "amount_received and currency_received go together")
        elif cur_r is not None:
            amount_r = _amount(amount_r_raw)
            if amount_r is None:
                err(i, "amount_received", "positive number with at most 4 decimals")
            if cur_r not in ISO_TO_MODEL_CURRENCY:
                err(i, "currency_received", f"must be one of {', '.join(sorted(ISO_TO_MODEL_CURRENCY))}")
        country = _clean(r.get("counterparty_country"), 8)
        if country is not None and (len(country) != 2 or not country.isalpha() or not country.isupper()):
            err(i, "counterparty_country", "ISO 3166 alpha-2 code, e.g. VN")
        name = _clean(r.get("counterparty_name"), 300)
        if name is not None and len(name) > 300:
            err(i, "counterparty_name", "at most 300 characters")
        fmt = _clean(r.get("payment_format"), 64)
        out.append({
            "external_id": ext, "ts": ts.isoformat() if ts and ts.tzinfo else None, "from_account": frm,
            "to_account": to, "amount": str(amount) if amount is not None else None, "currency": cur,
            "amount_received": str(amount_r) if amount_r is not None else None, "currency_received": cur_r,
            "payment_format": fmt, "counterparty_name": name, "counterparty_country": country,
        })
    if errors:
        raise IngestError(422, {"message": "The batch was rejected; nothing was stored.", "errors": errors})
    return out


def payload_sha256(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# -- scoring ---------------------------------------------------------------------------------------
def _scorer_row(r: dict[str, Any], tz: ZoneInfo, *, history: bool) -> dict[str, Any]:
    ts = datetime.fromisoformat(str(r["ts"])) if not isinstance(r["ts"], datetime) else r["ts"]
    local = ts.astimezone(tz).replace(tzinfo=None)
    received = r.get("amount_received") or r["amount"]
    received_cur = r.get("currency_received") or r["currency"]
    return {
        "tx_id": r["external_id"],
        "timestamp": local.strftime("%Y-%m-%d %H:%M:%S"),
        "from_bank": "0", "from_account": r["from_account"],
        "to_bank": "0", "to_account": r["to_account"],
        "amount_paid": float(r["amount"]),
        "payment_currency": ISO_TO_MODEL_CURRENCY[r["currency"]],
        "amount_received": float(received),
        "receiving_currency": ISO_TO_MODEL_CURRENCY[received_cur],
        "payment_format": _FORMAT_BY_LOWER[str(r["payment_format"]).lower()],
        "is_history": history,
    }


def _scorable(r: dict[str, Any]) -> str | None:
    """None when the model can score the row, otherwise the reason."""
    fmt = r.get("payment_format")
    if not fmt or str(fmt).lower() not in _FORMAT_BY_LOWER:
        return f"payment_format must be one of {', '.join(PAYMENT_FORMATS)} for model scoring"
    if r["currency"] not in ISO_TO_MODEL_CURRENCY or (r.get("currency_received") or r["currency"]) not in ISO_TO_MODEL_CURRENCY:
        return "currency has no reference rate"
    return None


def score_and_alert(repo: Repo, tenant_id: str, rows: list[dict[str, Any]], inserted: set[str]) -> dict[str, Any]:
    from api import scorer
    from api.db import DATA_DIR

    tz = _local_tz()
    targets, not_scored = [], []
    for r in rows:
        if r["external_id"] not in inserted:
            continue
        reason = _scorable(r)
        if reason:
            not_scored.append({"external_id": r["external_id"], "reason": reason})
        else:
            targets.append(r)
    out: dict[str, Any] = {"scored": 0, "not_scored": not_scored, "alerts_created": 0, "alert_ids": [],
                           "history_rows": 0, "history_truncated": False}
    if not targets:
        return out
    accounts = sorted({r["from_account"] for r in targets} | {r["to_account"] for r in targets})
    ts_values = [datetime.fromisoformat(r["ts"]) for r in targets]
    history = repo.call("aml_read_account_history", {
        "p_tenant_id": tenant_id, "p_accounts": accounts,
        "p_since": min(ts_values) - HISTORY_WINDOW, "p_until": max(ts_values), "p_limit": 50_000,
    }) or []
    target_ids = {r["external_id"] for r in targets}
    hist = [h for h in history if h["external_id"] not in target_ids and _scorable(h) is None]
    if len(hist) > MAX_HISTORY_ROWS:  # keep the most recent rows; reported, never hidden
        hist = sorted(hist, key=lambda h: (str(h["ts"]), h["external_id"]))[-MAX_HISTORY_ROWS:]
        out["history_truncated"] = True
    out["history_rows"] = len(hist)

    model = scorer.get_model(DATA_DIR)
    result = scorer.score_transactions(
        [_scorer_row(r, tz, history=False) for r in targets],
        [_scorer_row(h, tz, history=True) for h in hist],
        model,
    )
    out["scored"] = len(result["results"])
    out["model"] = {"version": result["model"]["version"], "threshold": result["model"]["threshold"]}
    by_id = {r["external_id"]: r for r in targets}
    alerts = []
    for res in result["results"]:
        if not res["flagged"]:
            continue
        r = by_id[res["tx_id"]]
        alerts.append({
            "source": "tx_model",
            "dedupe_key": f"tx_model:{r['external_id']}",
            "account": r["from_account"],
            "tx_external_ids": [r["external_id"]],
            "score": res["risk_probability"],
            "severity": "high" if res["risk_band"] == "High" else "medium",
            "reasons": res["reasons"],
            "evidence": {"model_version": result["model"]["version"], "threshold": result["model"]["threshold"],
                         "risk_score": res["risk_score"], "history_rows": len(hist)},
            "as_of": r["ts"],
        })
    if alerts:
        created = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant_id, "p_alerts": alerts}) or {}
        out["alert_ids"] = list(created.get("created") or [])
        out["alerts_created"] = len(out["alert_ids"])
    out["alerts_flagged"] = len(alerts)
    return out


def ingest(repo: Repo, tenant_id: str, idempotency_key: str, source: str, raw_rows: list[dict[str, Any]],
           now: datetime) -> tuple[int, dict[str, Any]]:
    try:
        key = str(uuid.UUID(idempotency_key))
    except (TypeError, ValueError, AttributeError) as exc:
        raise IngestError(400, "Idempotency-Key header must be a UUID.") from exc
    rows = validate_rows(raw_rows, now)
    stored = repo.call("aml_ingest_batch", {
        "p_tenant_id": tenant_id, "p_idempotency_key": key, "p_payload_sha256": payload_sha256(rows),
        "p_source": source, "p_rows": rows,
    })
    scoring = score_and_alert(repo, tenant_id, rows, set(stored.get("inserted") or []))
    body = {
        "batch_id": stored["batch_id"], "replayed": bool(stored.get("replayed")),
        "row_count": stored["row_count"], "inserted": len(stored.get("inserted") or []),
        "duplicates": stored.get("duplicates") or [], "conflicts": stored.get("conflicts") or [],
        **scoring,
    }
    return (200 if body["replayed"] else 201), body
