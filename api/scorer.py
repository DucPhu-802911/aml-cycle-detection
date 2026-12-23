"""Stateless transaction scoring service for POST /api/score.

- Accepts JSON array, JSON {"transactions": [...], "history": [...]}, raw text/csv,
  or multipart/form-data CSV upload (with optional history_file).
- Hard limits: 5 MB payload, 20,000 total rows.
- Strict per-row validation (HTTP 422 with row/field/message details).
- Thread-safe per-IP sliding-window rate limiter (HTTP 429).
- 100% stateless: computes features in a short-lived in-memory DuckDB connection and
  scores with the frozen pure-NumPy LightGBM model. Nothing is stored or logged to disk.
"""
from __future__ import annotations

from collections import deque
import csv
from datetime import datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from pipeline.config import FX_TO_USD, SUPPORTED_CURRENCIES
from pipeline.tx_features import PAYMENT_FORMATS, compute_features_from_rows
from pipeline.tx_scoring import LightGBMNumpyModel, risk_band_from_score

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_ROWS = 20_000
MAX_ERRORS_REPORTED = 100
MAX_STR_LEN = 128
MAX_AMOUNT = 1e15
_SURROGATE_RE = re.compile("[\ud800-\udfff]")  # json.loads joins valid pairs: any left over is unpaired

_TS_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%d",
)

# Canonical field aliases (normalized lowercase with underscores)
_FIELD_ALIASES: dict[str, str] = {
    "timestamp": "timestamp",
    "ts": "timestamp",
    "date": "timestamp",
    "from_bank": "from_bank",
    "from_account": "from_account",
    "to_bank": "to_bank",
    "to_account": "to_account",
    "amount_paid": "amount_paid",
    "amount": "amount_paid",
    "payment_currency": "payment_currency",
    "currency": "payment_currency",
    "amount_received": "amount_received",
    "receiving_currency": "receiving_currency",
    "payment_format": "payment_format",
    "format": "payment_format",
    "tx_id": "tx_id",
    "transaction_id": "tx_id",
    "id": "tx_id",
    "is_history": "is_history",
    "history": "is_history",
}

_REQUIRED_FIELDS = (
    "timestamp",
    "from_bank",
    "from_account",
    "to_bank",
    "to_account",
    "amount_paid",
    "payment_currency",
    "payment_format",
)

_MODEL: LightGBMNumpyModel | None = None
_MODEL_LOCK = threading.Lock()


class SlidingWindowRateLimiter:
    """Lightweight in-memory sliding-window rate limiter keyed by client IP."""

    def __init__(self, max_requests: int = 15, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def check(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            # Periodic cleanup to keep memory bounded under high IP churn
            if len(self._buckets) > 2048:
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] < cutoff]
                for k in stale:
                    del self._buckets[k]
            dq = self._buckets.setdefault(key, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(math.ceil(dq[0] + self.window_seconds - now)))
                return False, retry_after
            dq.append(now)
            return True, 0


rate_limiter = SlidingWindowRateLimiter(
    max_requests=int(os.environ.get("SCORE_RATE_LIMIT_MAX", "15")),
    window_seconds=float(os.environ.get("SCORE_RATE_LIMIT_WINDOW_S", "60")),
)


def init_model(data_dir: str | Path) -> LightGBMNumpyModel | None:
    """Load the frozen pure-NumPy LightGBM model into memory once at startup."""
    global _MODEL
    model_path = Path(data_dir) / "aml_lgbm_model.json"
    with _MODEL_LOCK:
        if model_path.exists():
            _MODEL = LightGBMNumpyModel.load(model_path)
        else:
            _MODEL = None
        return _MODEL


def get_model(data_dir: str | Path | None = None) -> LightGBMNumpyModel:
    if _MODEL is None and data_dir is not None:
        init_model(data_dir)
    if _MODEL is None:
        raise HTTPException(
            status_code=503,
            detail="Transaction AML model artifact (aml_lgbm_model.json) is not loaded.",
        )
    return _MODEL


def _norm_key(raw: str) -> str:
    return raw.strip().lstrip("\ufeff").lower().replace(" ", "_").replace("-", "_")


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or len(s) > 40:
        return None
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    # ISO fallback (handles timezone suffix like +02:00 / Z by converting to naive UTC)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (ValueError, OverflowError):  # OverflowError: the UTC offset moves it outside years 1-9999
        return None


def _parse_pos_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip() if not isinstance(raw, (int, float)) else raw
    if s == "":
        return None
    try:
        v = float(s)
    except (TypeError, ValueError, OverflowError):  # OverflowError: a JSON integer beyond the double range
        return None
    if not math.isfinite(v) or v <= 0.0 or v > MAX_AMOUNT:
        return None
    return v


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "y")


def _clean_str(raw: Any) -> tuple[str | None, str | None]:
    if raw is None or isinstance(raw, (dict, list)):
        return None, "must be a non-empty string"
    s = str(raw).strip()
    if not s:
        return None, "required field is empty"
    if len(s) > MAX_STR_LEN:
        return None, f"exceeds max length ({MAX_STR_LEN})"
    if _SURROGATE_RE.search(s):
        return None, "must not contain an unpaired surrogate"
    return s, None


_FORMAT_BY_LOWER = {f.lower(): f for f in PAYMENT_FORMATS}
_SUPPORTED_CURRENCIES_MSG = ", ".join(SUPPORTED_CURRENCIES)


def _validate_currency(raw: Any) -> tuple[str | None, str | None]:
    cur, err = _clean_str(raw)
    if err:
        return None, err
    assert cur is not None
    if cur not in FX_TO_USD:
        return None, f"unsupported currency {cur!r}; supported currencies: {_SUPPORTED_CURRENCIES_MSG}"
    return cur, None


def _validate_format(raw: Any) -> tuple[str | None, str | None]:
    """The canonical payment format; the model has no category for any other, so it is never scored as "other"."""
    fmt, err = _clean_str(raw)
    if err:
        return None, err
    assert fmt is not None
    canonical = _FORMAT_BY_LOWER.get(fmt.lower())
    if canonical is None:
        return None, f"unsupported payment format {fmt!r}; supported formats: {', '.join(PAYMENT_FORMATS)}"
    return canonical, None


def _normalize_bank_account(bank: str, acc: str) -> str:
    try:
        b = str(int(bank))
    except ValueError:
        b = bank
    return f"{b}_{acc}"


def parse_csv_bytes(raw_bytes: bytes, section: str = "transactions") -> list[dict[str, Any]]:
    """Parse UTF-8 CSV bytes into raw row dicts, handling IBM AML duplicate 'Account' header."""
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"CSV must be valid UTF-8: {exc}") from exc

    reader = csv.reader(io.StringIO(text))
    try:
        raw_headers = next(reader)
    except StopIteration as exc:
        raise HTTPException(status_code=422, detail="CSV file is empty (missing header row).") from exc
    except csv.Error as exc:
        raise HTTPException(status_code=422, detail=f"Invalid CSV: {exc}") from exc

    if not raw_headers or all(not h.strip() for h in raw_headers):
        raise HTTPException(status_code=422, detail="CSV header row is empty.")

    # Handle IBM AML raw header: Timestamp, From Bank, Account, To Bank, Account, ...
    headers: list[str] = []
    account_seen = 0
    for h in raw_headers:
        nk = _norm_key(h)
        if nk == "account":
            account_seen += 1
            headers.append("from_account" if account_seen == 1 else "to_account")
        else:
            headers.append(_FIELD_ALIASES.get(nk, nk))

    # Say which column is absent once, not as an empty value on every row (row 0 = the header).
    missing = [f for f in _REQUIRED_FIELDS if f not in headers]
    if missing:
        raise HTTPException(
            status_code=422,
            detail={
                "message": f"The CSV header lacks {len(missing)} required column(s): {', '.join(missing)}.",
                "total_errors": len(missing),
                "errors": [{"row": 0, "section": section, "field": f, "message": "column missing"} for f in missing],
            },
        )

    rows: list[dict[str, Any]] = []
    try:
        for row_vals in reader:
            if not row_vals or all(not c.strip() for c in row_vals):
                continue
            if len(rows) >= MAX_ROWS + 1:
                raise HTTPException(
                    status_code=413,
                    detail=f"Too many rows: maximum allowed is {MAX_ROWS:,} rows per request.",
                )
            obj: dict[str, Any] = {}
            for i, h in enumerate(headers):
                obj[h] = row_vals[i] if i < len(row_vals) else ""
            rows.append(obj)
    except csv.Error as exc:
        raise HTTPException(status_code=422, detail=f"Invalid CSV: {exc}") from exc
    return rows


def parse_json_bytes(raw_bytes: bytes) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse JSON body as either [...] or {'transactions': [...], 'history': [...]}."""
    try:
        body = json.loads(raw_bytes.decode("utf-8"))
    except RecursionError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload: nested too deeply.") from exc
    except ValueError as exc:  # not UTF-8, not JSON, or an integer over Python's digit limit
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

    if isinstance(body, list):
        tx_rows = body
        hist_rows: list[Any] = []
    elif isinstance(body, dict) and "transactions" in body:
        tx_rows = body.get("transactions")
        hist_rows = body.get("history") or []
        if not isinstance(tx_rows, list) or not isinstance(hist_rows, list):
            raise HTTPException(
                status_code=422,
                detail="'transactions' and optional 'history' must be JSON arrays.",
            )
    else:
        raise HTTPException(
            status_code=422,
            detail="JSON body must be an array of transactions or an object with a 'transactions' array.",
        )

    if len(tx_rows) + len(hist_rows) > MAX_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"Too many rows ({len(tx_rows) + len(hist_rows):,}): maximum allowed is {MAX_ROWS:,}.",
        )

    def _canonicalize_list(items: list[Any], section: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "message": "Validation failed",
                        "total_errors": 1,
                        "errors": [{"row": idx, "section": section, "field": "_row", "message": "must be a JSON object"}],
                    },
                )
            norm = {_FIELD_ALIASES.get(_norm_key(str(k)), _norm_key(str(k))): v for k, v in item.items()}
            out.append(norm)
        return out

    return _canonicalize_list(tx_rows, "transactions"), _canonicalize_list(hist_rows, "history")


def validate_and_prepare(
    tx_rows: list[dict[str, Any]],
    hist_rows: list[dict[str, Any]] | None = None,
    local_tz: ZoneInfo | None = None,
) -> tuple[list[tuple], list[dict[str, Any]], int]:
    """Strictly validate all rows and return (duckdb_tuples, target_meta, history_count).

    With `local_tz`, every timestamp is read as UTC: windows and gaps use UTC, and only hour_of_day
    uses the local time in that zone (correct across UTC-offset changes such as daylight saving).

    Raises HTTP 422 with structured per-row errors if any row fails validation.
    """
    hist_rows = hist_rows or []
    total_rows = len(tx_rows) + len(hist_rows)
    if total_rows > MAX_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"Too many rows ({total_rows:,}): maximum allowed is {MAX_ROWS:,}.",
        )

    errors: list[dict[str, Any]] = []
    total_errors = 0

    def add_err(row_num: int, section: str, field: str, msg: str) -> None:
        nonlocal total_errors
        total_errors += 1
        if len(errors) < MAX_ERRORS_REPORTED:
            errors.append({"row": row_num, "section": section, "field": field, "message": msg})

    tuples: list[tuple] = []
    target_meta: list[dict[str, Any]] = []
    hist_count = 0
    row_id = 0

    def process_batch(batch: list[dict[str, Any]], section: str, force_history: bool) -> None:
        nonlocal row_id, hist_count
        for idx, r in enumerate(batch, start=1):
            row_ok = True
            ts = _parse_timestamp(r.get("timestamp"))
            if ts is None:
                add_err(idx, section, "timestamp", "invalid or missing timestamp (use YYYY-MM-DD HH:MM)")
                row_ok = False

            fb, err = _clean_str(r.get("from_bank"))
            if err:
                add_err(idx, section, "from_bank", err)
                row_ok = False

            fa, err = _clean_str(r.get("from_account"))
            if err:
                add_err(idx, section, "from_account", err)
                row_ok = False

            tb, err = _clean_str(r.get("to_bank"))
            if err:
                add_err(idx, section, "to_bank", err)
                row_ok = False

            ta, err = _clean_str(r.get("to_account"))
            if err:
                add_err(idx, section, "to_account", err)
                row_ok = False

            amt_paid = _parse_pos_float(r.get("amount_paid"))
            if amt_paid is None:
                add_err(idx, section, "amount_paid", f"must be a finite number > 0 and <= {MAX_AMOUNT:g}")
                row_ok = False

            pcur, err = _validate_currency(r.get("payment_currency"))
            if err:
                add_err(idx, section, "payment_currency", err)
                row_ok = False

            fmt, err = _validate_format(r.get("payment_format"))
            if err:
                add_err(idx, section, "payment_format", err)
                row_ok = False

            tx_id_raw = r.get("tx_id")
            if isinstance(tx_id_raw, str) and _SURROGATE_RE.search(tx_id_raw):
                add_err(idx, section, "tx_id", "must not contain an unpaired surrogate")
                row_ok = False

            raw_recv = r.get("amount_received")
            if raw_recv is None or str(raw_recv).strip() == "":
                amt_recv = amt_paid
            else:
                amt_recv = _parse_pos_float(raw_recv)
                if amt_recv is None:
                    add_err(idx, section, "amount_received", f"must be a finite number > 0 and <= {MAX_AMOUNT:g} when provided")
                    row_ok = False

            raw_rcur = r.get("receiving_currency")
            if raw_rcur is None or str(raw_rcur).strip() == "":
                rcur = pcur
            else:
                rcur, err = _validate_currency(raw_rcur)
                if err:
                    add_err(idx, section, "receiving_currency", err)
                    row_ok = False

            if not row_ok:
                continue

            assert ts is not None and fb is not None and fa is not None
            assert tb is not None and ta is not None and amt_paid is not None
            assert amt_recv is not None and pcur is not None and rcur is not None and fmt is not None

            row_id += 1
            tup: tuple = (
                row_id,
                ts,
                fb,
                fa,
                tb,
                ta,
                amt_recv,
                rcur,
                amt_paid,
                pcur,
                fmt,
            )
            if local_tz is not None:
                tup = (*tup, ts.replace(tzinfo=timezone.utc).astimezone(local_tz).hour)
            tuples.append(tup)

            is_hist = force_history or _parse_bool(r.get("is_history"))
            if is_hist:
                hist_count += 1
            else:
                tx_id = str(tx_id_raw).strip()[:MAX_STR_LEN] if tx_id_raw not in (None, "") else None
                target_meta.append({
                    "internal_row_id": row_id,
                    "row_index": idx,
                    "tx_id": tx_id,
                    "timestamp": ts.strftime("%Y-%m-%d %H:%M"),
                    "from_account": _normalize_bank_account(fb, fa),
                    "to_account": _normalize_bank_account(tb, ta),
                    "amount_paid": round(amt_paid, 2),
                    "payment_currency": pcur,
                    "amount_received": round(amt_recv, 2),
                    "receiving_currency": rcur,
                    "payment_format": fmt,
                })

    process_batch(hist_rows, "history", force_history=True)
    process_batch(tx_rows, "transactions", force_history=False)

    if total_errors > 0:
        raise HTTPException(
            status_code=422,
            detail={
                "message": f"Validation failed on {total_errors} field(s).",
                "total_errors": total_errors,
                "errors": errors,
            },
        )

    if not target_meta:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "No target transactions to score (upload at least one non-history transaction).",
                "total_errors": 1,
                "errors": [{"row": 0, "section": "transactions", "field": "_rows", "message": "empty"}],
            },
        )

    return tuples, target_meta, hist_count


def score_transactions(
    tx_rows: list[dict[str, Any]],
    hist_rows: list[dict[str, Any]] | None,
    model: LightGBMNumpyModel,
    local_tz: ZoneInfo | None = None,
    exclude_reasons: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Compute leak-free features in an isolated in-memory DuckDB and score with frozen model.

    `local_tz`: timestamps are UTC and hour_of_day is taken in this zone (see validate_and_prepare).
    `exclude_reasons`: reason codes the caller has no real input for (see LightGBMNumpyModel.explain_row).
    """
    t0 = time.perf_counter()
    tuples, target_meta, hist_count = validate_and_prepare(tx_rows, hist_rows, local_tz)

    row_ids, X = compute_features_from_rows(tuples)
    id_to_pos = {int(rid): i for i, rid in enumerate(row_ids)}

    target_positions = [id_to_pos[m["internal_row_id"]] for m in target_meta]
    X_target = X[target_positions]

    probs, contrib = model.predict_with_contributions(X_target)
    thr = model.threshold

    results: list[dict[str, Any]] = []
    high_n = med_n = low_n = flagged_n = 0
    for i, meta in enumerate(target_meta):
        p = float(probs[i])
        score_100 = round(p * 100.0, 2)
        band = risk_band_from_score(score_100, thr)
        flagged = p >= thr
        if flagged:
            flagged_n += 1
        if band == "High":
            high_n += 1
        elif band == "Medium":
            med_n += 1
        else:
            low_n += 1

        reasons = model.explain_row(X_target[i], contrib[i], top_k=3, exclude=exclude_reasons)
        results.append({
            "row_index": meta["row_index"],
            "tx_id": meta["tx_id"],
            "timestamp": meta["timestamp"],
            "from_account": meta["from_account"],
            "to_account": meta["to_account"],
            "amount_paid": meta["amount_paid"],
            "payment_currency": meta["payment_currency"],
            "amount_received": meta["amount_received"],
            "receiving_currency": meta["receiving_currency"],
            "payment_format": meta["payment_format"],
            "risk_probability": round(p, 6),
            "risk_score": score_100,
            "risk_band": band,
            "flagged": flagged,
            "reasons": reasons,
        })

    results.sort(key=lambda r: (-r["risk_probability"], r["row_index"]))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return {
        "model": {
            "version": str(model.metadata.get("version", "1.0")),
            "trained_on": model.metadata.get("trained_on", "HI-Small active days 1-6"),
            "threshold": round(thr, 6),
            "threshold_pct": round(thr * 100.0, 2),
            "num_trees": len(model.trees),
            "num_features": len(model.feature_names),
        },
        "summary": {
            "scored_rows": len(results),
            "history_rows": hist_count,
            "flagged_alerts": flagged_n,
            "high_risk": high_n,
            "medium_risk": med_n,
            "low_risk": low_n,
            "elapsed_ms": elapsed_ms,
        },
        "results": results,
    }
