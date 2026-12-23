"""Ingest a tenant's transactions: validate, store idempotently, score new rows, raise alerts.

Contract:
- **Rows.** Required fields: external_id, ts, from_account, to_account, amount, currency. Optional:
  amount_received + currency_received (both or neither), payment_format, counterparty_name,
  counterparty_country.
- **Types.** Text fields must be JSON strings. Amounts are strings or numbers; JSON numbers are read as
  exact decimals, never floats.
- **Timestamps** need an explicit UTC offset; a naive timestamp is ambiguous and is rejected.
  Timestamps must have whole seconds, because the model's features use one-second resolution; the raw
  text is checked, so a fraction beyond microseconds is rejected rather than truncated. Timestamps
  before 1970-01-01T00:00:00Z are rejected.
- **Text** never contains NUL (U+0000) or an unpaired surrogate, which PostgreSQL cannot store.
- **Currencies** must be ISO codes with a fixed reference rate in pipeline.config.FX_TO_USD. Any
  other code is rejected, never converted at 1.0 (no silent FX).
- **Scoring.** The frozen transaction model scores only newly stored rows whose payment_format and
  amounts are within what it supports. The other rows are stored and reported as not scored, with
  the reason.
- **History.** Model features use the tenant's stored transactions on the same accounts in the
  7 days before each row, the model's longest window. Only transactions the tenant had sent when
  this batch was stored count, so replaying a batch reproduces its scores. The read is newest first
  and paged, and any cap on it is reported. Windows, ordering and gaps use UTC; only hour-of-day uses local
  time in AML_LOCAL_TZ (default Asia/Ho_Chi_Minh), so a zone whose UTC offset changes (daylight
  saving, or a historical change) is handled correctly.
- **Sanctions.** Counterparty names of new rows are screened against OFAC SDN + UN (api.aml_service.screening);
  hits become sanctions alerts and the list versions are recorded per batch. A batch with more distinct
  counterparty names than AML_INLINE_SCREEN_MAX_NAMES (default 500) is screened in the background instead:
  the response reports sanctions.status = "pending" and the hourly worker completes it.
- **Replays.** Replaying an Idempotency-Key with the same payload returns the stored result and
  re-runs alert creation and screening for its inserted rows. Alerts are deduplicated, so an alert step that
  failed earlier is completed and nothing is doubled. A replay of a batch queued for background screening
  reports "pending" until the worker has screened it, then the recorded result; it never screens it itself.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pipeline.config import FX_TO_USD
from pipeline.tx_features import PAYMENT_FORMATS

from .repo import Repo

MAX_BATCH_ROWS = 5_000
MAX_HISTORY_ROWS = 15_000  # the scorer accepts at most 20,000 rows per call (batch + history)
HISTORY_PAGE = 1_000  # <= PostgREST's default row cap
HISTORY_FETCH_CAP: int | None = None  # rows fetched before stopping; default MAX_HISTORY_FETCH
MAX_HISTORY_FETCH = 200_000  # usable rows kept by one fetch for the whole batch; each group is then capped
MAX_HISTORY_SCAN_FACTOR = 4  # rows read (usable or not) stop at this multiple of the fetch cap
SCORER_MAX_ROWS = 20_000  # api.scorer.MAX_ROWS: batch + history rows per scoring call
MAX_ERRORS = 100
HISTORY_WINDOW = timedelta(days=7)
MAX_RPC_WINDOW = timedelta(days=31)
MAX_STORED_AMOUNT = Decimal("1e20")  # numeric(24, 4)
MAX_MODEL_AMOUNT = Decimal("1e15")  # api.scorer.MAX_AMOUNT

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
_REQUIRED_TEXT = ("external_id", "ts", "from_account", "to_account", "currency")
_OPTIONAL_TEXT = ("currency_received", "payment_format", "counterparty_name", "counterparty_country")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")  # json.loads joins valid pairs: any left over is unpaired
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
# The fraction of the seconds field in an ISO 8601 time (before any UTC offset).
_TS_FRACTION_RE = re.compile(r"T\d{2}:\d{2}:\d{2}[.,](\d+)")
MIN_TS = datetime(1970, 1, 1, tzinfo=timezone.utc)


class IngestError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


def local_tz() -> ZoneInfo:
    """The configured local zone, used only for the hour-of-day feature (any IANA zone)."""
    name = os.environ.get("AML_LOCAL_TZ", "Asia/Ho_Chi_Minh")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise IngestError(503, f"AML_LOCAL_TZ={name!r} is not a known time zone.") from exc


# -- parsing ---------------------------------------------------------------------------------------
def _reject_constant(token: str) -> Any:
    raise IngestError(422, f"Body is not valid JSON: {token} is not a JSON value.")


def parse_json_payload(raw: bytes) -> list[dict[str, Any]]:
    try:
        # NaN / Infinity are not JSON: rejected, never turned into the strings "NaN" / "Infinity".
        data = json.loads(raw.decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:  # JSONDecodeError, and int strings over the digit limit
        raise IngestError(422, f"Body is not valid UTF-8 JSON: {exc}") from exc
    except RecursionError as exc:
        raise IngestError(422, "Body is not valid JSON: nested too deeply.") from exc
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
    # Row by row: parsing stops as soon as the row limit is exceeded, and at most MAX_ERRORS errors are
    # kept, so an oversized or broken upload never costs more than the limit's worth of work.
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    out: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        first = next(reader, None)
        if first is None:
            raise IngestError(422, "CSV needs a header row.")
        header = [h.strip() for h in first]
        if any(not h for h in header):
            raise IngestError(422, "CSV header has an empty column name.")
        if len(set(header)) != len(header):
            raise IngestError(422, "CSV header repeats a column name.")
        unknown = [h for h in header if h not in _FIELDS]
        if unknown:
            raise IngestError(422, f"Unknown CSV columns: {', '.join(unknown)}. Allowed: {', '.join(_FIELDS)}.")
        n_rows = 0
        for n, cells in enumerate(reader, start=2):  # n: the record number, the header being 1
            if not cells:
                continue
            n_rows += 1
            if n_rows > MAX_BATCH_ROWS:
                raise IngestError(413, f"At most {MAX_BATCH_ROWS:,} transactions per batch (got more than {MAX_BATCH_ROWS:,}).")
            if len(cells) != len(header):
                if len(errors) < MAX_ERRORS:
                    errors.append({"line": n, "message": f"has {len(cells)} cells, the header has {len(header)}"})
                continue
            if not errors:  # once a row is malformed the batch is rejected: stop building rows
                out.append({h: (c if c != "" else None) for h, c in zip(header, cells)})
    except csv.Error as exc:
        raise IngestError(422, f"Malformed CSV: {exc}") from exc
    if errors:
        raise IngestError(422, {"message": "Malformed CSV rows; nothing was stored.", "errors": errors})
    return out


# -- validation ------------------------------------------------------------------------------------
def _amount(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        d = Decimal(value.strip()) if isinstance(value, str) else Decimal(value)
        if not d.is_finite() or d <= 0 or d >= MAX_STORED_AMOUNT:
            return None
        if d != d.quantize(Decimal("0.0001")):
            return None
    except (InvalidOperation, ValueError):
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
            # Escaped, so that an unencodable name can still be reported in the response.
            err(i, ",".join(sorted(extra)).encode("utf-8", "backslashreplace").decode(), "unknown field")
        for f in _FIELDS:
            if isinstance(r.get(f), str) and "\x00" in r[f]:
                err(i, f, "must not contain the NUL character")
            if isinstance(r.get(f), str) and _SURROGATE_RE.search(r[f]):
                err(i, f, "must not contain an unpaired surrogate")
        text: dict[str, str | None] = {}
        for f in _REQUIRED_TEXT + _OPTIONAL_TEXT:
            v = r.get(f)
            if v is None or (isinstance(v, str) and not v.strip()):
                text[f] = None
            elif isinstance(v, str):
                text[f] = v.strip()
            else:
                err(i, f, "must be a JSON string")
                text[f] = None
        ext = text["external_id"]
        if not ext or len(ext) > 128:
            err(i, "external_id", "required, 1 to 128 characters")
        elif ext in seen:
            err(i, "external_id", "appears twice in the batch")
        else:
            seen.add(ext)
        ts = None
        # fromisoformat drops digits past microseconds: check the raw fraction first.
        fraction = _TS_FRACTION_RE.search(text["ts"] or "")
        if fraction and fraction.group(1).strip("0"):
            ts = None
            err(i, "ts", "must have whole seconds: the model's features use one-second resolution")
        elif text["ts"]:
            try:
                ts = datetime.fromisoformat(text["ts"].replace("Z", "+00:00"))
            except ValueError:
                ts = None
            if ts is None:
                err(i, "ts", "required ISO 8601 timestamp")
        else:
            err(i, "ts", "required ISO 8601 timestamp")
        if ts is None:
            pass
        elif ts.tzinfo is None:
            err(i, "ts", "needs an explicit UTC offset, e.g. 2026-12-21T09:30:00+07:00")
        elif ts > now:
            err(i, "ts", "is in the future")
        elif ts < MIN_TS:
            err(i, "ts", "must be on or after 1970-01-01T00:00:00Z")
        elif ts.microsecond:
            err(i, "ts", "must have whole seconds: the model's features use one-second resolution")
        for f in ("from_account", "to_account"):
            if not text[f] or len(text[f]) > 128:
                err(i, f, "required, 1 to 128 characters")
        amount = _amount(r.get("amount"))
        if amount is None:
            err(i, "amount", "positive number below 1e20 with at most 4 decimals")
        if text["currency"] not in ISO_TO_MODEL_CURRENCY:
            err(i, "currency", f"must be one of {', '.join(sorted(ISO_TO_MODEL_CURRENCY))} (no reference rate otherwise)")
        amount_r_raw = r.get("amount_received")
        amount_r = None
        if (amount_r_raw in (None, "")) != (text["currency_received"] is None):
            err(i, "amount_received", "amount_received and currency_received go together")
        elif text["currency_received"] is not None:
            amount_r = _amount(amount_r_raw)
            if amount_r is None:
                err(i, "amount_received", "positive number below 1e20 with at most 4 decimals")
            if text["currency_received"] not in ISO_TO_MODEL_CURRENCY:
                err(i, "currency_received", f"must be one of {', '.join(sorted(ISO_TO_MODEL_CURRENCY))}")
        country = text["counterparty_country"]
        if country is not None and not _COUNTRY_RE.match(country):
            err(i, "counterparty_country", "ISO 3166 alpha-2 code, e.g. VN")
        if text["counterparty_name"] is not None and len(text["counterparty_name"]) > 300:
            err(i, "counterparty_name", "at most 300 characters")
        if text["payment_format"] is not None and len(text["payment_format"]) > 64:
            err(i, "payment_format", "at most 64 characters")
        out.append({
            "external_id": ext, "ts": ts.isoformat() if ts and ts.tzinfo else None,
            "from_account": text["from_account"], "to_account": text["to_account"],
            "amount": str(amount) if amount is not None else None, "currency": text["currency"],
            "amount_received": str(amount_r) if amount_r is not None else None,
            "currency_received": text["currency_received"], "payment_format": text["payment_format"],
            "counterparty_name": text["counterparty_name"], "counterparty_country": country,
        })
    if errors:
        raise IngestError(422, {"message": "The batch was rejected; nothing was stored.", "errors": errors})
    return out


def payload_sha256(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# -- scoring ---------------------------------------------------------------------------------------
def _ts(value: Any) -> datetime:
    """An aware timestamp in UTC (stored and validated timestamps always carry an offset)."""
    t = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t.astimezone(timezone.utc)


def _pseudo_bank(account: str) -> str:
    return "b" + hashlib.sha256(account.encode()).hexdigest()[:15]


def _scorer_row(r: dict[str, Any], *, history: bool) -> dict[str, Any]:
    # UTC wall time: the scorer's windows and gaps never see a local offset change. The scorer takes
    # hour_of_day in the local zone it is given (score_transactions(..., local_tz=...)).
    utc = _ts(r["ts"]).replace(tzinfo=None)
    received = r.get("amount_received") or r["amount"]
    received_cur = r.get("currency_received") or r["currency"]
    return {
        "tx_id": r["external_id"],
        "timestamp": utc.strftime("%Y-%m-%d %H:%M:%S"),
        # The service receives no bank codes. Each account gets its own placeholder bank, so bank-pair
        # features count only that account pair's activity and never unrelated accounts in the batch
        # (is_same_bank is 0 for every row; real bank codes are a documented follow-up).
        "from_bank": _pseudo_bank(r["from_account"]), "from_account": r["from_account"],
        "to_bank": _pseudo_bank(r["to_account"]), "to_account": r["to_account"],
        "amount_paid": float(Decimal(str(r["amount"]))),
        "payment_currency": ISO_TO_MODEL_CURRENCY[r["currency"]],
        "amount_received": float(Decimal(str(received))),
        "receiving_currency": ISO_TO_MODEL_CURRENCY[received_cur],
        "payment_format": _FORMAT_BY_LOWER[str(r["payment_format"]).lower()],
        "is_history": history,
    }


def _scorable(r: dict[str, Any]) -> str | None:
    """None when the model can score (or use) the row, otherwise the reason."""
    fmt = r.get("payment_format")
    if not fmt or str(fmt).lower() not in _FORMAT_BY_LOWER:
        return f"payment_format must be one of {', '.join(PAYMENT_FORMATS)} for model scoring"
    if r["currency"] not in ISO_TO_MODEL_CURRENCY or (r.get("currency_received") or r["currency"]) not in ISO_TO_MODEL_CURRENCY:
        return "currency has no reference rate"
    for f in ("amount", "amount_received"):
        if r.get(f) is not None and Decimal(str(r[f])) > MAX_MODEL_AMOUNT:
            return f"{f} is above the model's supported range (1e15)"
    return None


def account_groups(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Connected groups of rows: two rows are in one group when they share an account (directly or not)."""
    parent: dict[str, str] = {}

    def find(a: str) -> str:
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for r in rows:
        ra, rb = find(r["from_account"]), find(r["to_account"])
        if ra != rb:
            parent[rb] = ra
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(find(r["from_account"]), []).append(r)
    return list(groups.values())


def _windows(times: list[datetime]) -> list[tuple[datetime, datetime]]:
    """Merge [t - 7 days, t] intervals, keeping every merged window within the 31-day RPC limit."""
    out: list[list[datetime]] = []
    for t in sorted(times):
        start = t - HISTORY_WINDOW
        if out and start <= out[-1][1] and t - out[-1][0] <= MAX_RPC_WINDOW:
            out[-1][1] = max(out[-1][1], t)
        else:
            out.append([start, t])
    return [(a, b) for a, b in out]


def load_history(repo: Repo, tenant_id: str, batch_id: str, accounts: list[str],
                 times: list[datetime], usable: Any = None) -> tuple[list[dict[str, Any]], bool]:
    """Newest-first, paged history for the batch's accounts; truncated=True if a cap was reached.

    Rows for which ``usable(row)`` is false (the model cannot use them) are dropped as they are read
    and never count toward the cap, so they cannot crowd out usable history. The number of rows read
    is bounded separately (MAX_HISTORY_SCAN_FACTOR x the cap), and reaching it is reported too.
    """
    rows: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    truncated = False
    cap = HISTORY_FETCH_CAP if HISTORY_FETCH_CAP is not None else MAX_HISTORY_FETCH
    scan_cap = cap * MAX_HISTORY_SCAN_FACTOR
    for since, until in sorted(_windows(times), key=lambda w: w[1], reverse=True):  # newest window first
        if truncated:
            break
        cursor: tuple[Any, Any] = (None, None)
        while True:
            page = repo.call("aml_read_account_history", {
                "p_tenant_id": tenant_id, "p_batch_id": batch_id, "p_accounts": accounts,
                "p_since": since, "p_until": until, "p_before_ts": cursor[0], "p_before_id": cursor[1],
                "p_limit": HISTORY_PAGE,
            }) or []
            for h in page:
                ext = h["external_id"]
                if ext in seen:  # windows can overlap at their edges
                    continue
                if usable is not None and not usable(h):
                    seen.add(ext)
                    if len(seen) >= scan_cap:
                        truncated = True
                        break
                    continue
                if len(rows) >= cap or len(seen) >= scan_cap:
                    truncated = True
                    break
                seen.add(ext)
                rows[ext] = h
            if truncated or len(page) < HISTORY_PAGE:
                break
            cursor = (page[-1]["ts"], page[-1]["external_id"])
    return list(rows.values()), truncated


def score_and_alert(repo: Repo, tenant_id: str, batch_id: str, rows: list[dict[str, Any]], inserted: set[str],
                    tz: ZoneInfo) -> dict[str, Any]:
    from api import scorer
    from api.db import DATA_DIR

    targets, not_scored = [], []
    for r in rows:
        if r["external_id"] not in inserted:
            continue
        reason = _scorable(r)
        if reason:
            not_scored.append({"external_id": r["external_id"], "reason": reason})
        else:
            targets.append(r)
    out: dict[str, Any] = {"scored": 0, "not_scored": not_scored, "alerts_created": 0, "alerts_flagged": 0,
                           "alert_ids": [], "history_rows": 0, "history_truncated": False}
    if not targets:
        return out
    model = scorer.get_model(DATA_DIR)
    target_ids = {r["external_id"] for r in targets}
    # One paged history fetch for the whole batch, then per-group history and caps computed locally:
    # a row's features never depend on unrelated accounts, and the number of RPCs does not grow with
    # the number of groups.
    groups = account_groups(targets)
    group_of: dict[str, int] = {}
    for gi, g in enumerate(groups):
        for r in g:
            group_of[r["from_account"]] = gi
            group_of[r["to_account"]] = gi
    all_accounts = sorted(group_of)
    # Only rows the model can use count toward the caps (fetch cap here, per-group cap below).
    history, truncated = load_history(
        repo, tenant_id, batch_id, all_accounts, [_ts(r["ts"]) for r in targets],
        usable=lambda h: h["external_id"] not in target_ids and _scorable(h) is None,
    )
    out["history_truncated"] = truncated
    group_hist: list[list[dict[str, Any]]] = [[] for _ in groups]
    for h in history:
        for gi in {group_of.get(h["from_account"]), group_of.get(h["to_account"])} - {None}:
            group_hist[gi].append(h)
    for gi, hist in enumerate(group_hist):
        if len(hist) > MAX_HISTORY_ROWS:  # keep the most recent rows; reported, never hidden
            group_hist[gi] = sorted(hist, key=lambda h: (_ts(h["ts"]), h["external_id"]))[-MAX_HISTORY_ROWS:]
            out["history_truncated"] = True
    # Pack groups into as few scoring calls as fit the scorer's row limit (features are per account/pair,
    # so groups scored together stay independent).
    calls: list[tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]] = []
    cur_t: list[dict[str, Any]] = []
    cur_h: dict[str, dict[str, Any]] = {}
    for g, hist in zip(groups, group_hist):
        extra = {h["external_id"]: h for h in hist if h["external_id"] not in cur_h}
        if cur_t and len(cur_t) + len(g) + len(cur_h) + len(extra) > SCORER_MAX_ROWS:
            calls.append((cur_t, cur_h))
            cur_t, cur_h = [], {}
            extra = {h["external_id"]: h for h in hist}
        cur_t = cur_t + g
        cur_h.update(extra)
    if cur_t:
        calls.append((cur_t, cur_h))
    results: list[dict[str, Any]] = []
    hist_counts: dict[str, int] = {}
    for gi, g in enumerate(groups):
        for r in g:
            hist_counts[r["external_id"]] = len(group_hist[gi])
    out["history_rows"] = sum(len(h) for h in group_hist)
    for call_targets, call_hist in calls:
        result = scorer.score_transactions(
            [_scorer_row(r, history=False) for r in call_targets],
            [_scorer_row(h, history=True) for h in call_hist.values()],
            model,
            local_tz=tz,
            exclude_reasons=frozenset({"BANK_CORRIDOR"}),  # the banks are placeholders (_scorer_row)
        )
        out["model"] = {"version": result["model"]["version"], "threshold": result["model"]["threshold"]}
        results.extend(result["results"])
    out["scored"] = len(results)
    result = {"model": out["model"], "results": results}
    by_id = {r["external_id"]: r for r in targets}
    flagged = [res for res in result["results"] if res["flagged"]]
    received_at = None
    if flagged:  # a clean batch needs no extra round trip
        # as_of is when the database stored the batch: the database clock, stable across replays.
        received_at = repo.call("aml_batch_received_at", {"p_tenant_id": tenant_id, "p_batch_id": batch_id})
        received_at = received_at.isoformat() if isinstance(received_at, datetime) else str(received_at)
    alerts = []
    for res in flagged:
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
                         "risk_score": res["risk_score"], "history_rows": hist_counts.get(res["tx_id"], 0), "transaction_ts": r["ts"],
                         "batch_id": batch_id},
            "as_of": received_at,
        })
    out["alerts_flagged"] = len(alerts)
    if alerts:
        created = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant_id, "p_alerts": alerts}) or {}
        out["alert_ids"] = list(created.get("created") or [])
        out["alerts_created"] = len(out["alert_ids"])
    return out


def ingest(repo: Repo, tenant_id: str, idempotency_key: str, source: str, raw_rows: list[dict[str, Any]],
           now: datetime) -> tuple[int, dict[str, Any]]:
    try:
        key = str(uuid.UUID(idempotency_key))
    except (TypeError, ValueError, AttributeError) as exc:
        raise IngestError(400, "Idempotency-Key header must be a UUID.") from exc
    tz = local_tz()  # a misconfigured zone fails before anything is stored
    from .screening import inline_max_names, screen_or_defer

    try:
        max_inline_names = inline_max_names()  # likewise a misconfigured screening threshold
    except ValueError as exc:
        raise IngestError(503, str(exc)) from exc
    rows = validate_rows(raw_rows, now)
    stored = repo.call("aml_ingest_batch", {
        "p_tenant_id": tenant_id, "p_idempotency_key": key, "p_payload_sha256": payload_sha256(rows),
        "p_source": source, "p_rows": rows,
    })
    batch_id = str(stored["batch_id"])
    inserted = set(stored.get("inserted") or [])

    # The two post-storage steps run independently: a model failure never skips screening, and the
    # reverse. Once the batch is stored, any failure of either step (including a 4xx from an internal
    # RPC) is reported as a 503 that names the batch and the unfinished steps; replaying the request
    # completes them, idempotently. The caller's input was already accepted, so it is never blamed.
    unfinished: list[str] = []
    first_error: Exception | None = None
    scoring: dict[str, Any] = {}
    try:
        scoring = score_and_alert(repo, tenant_id, batch_id, rows, inserted, tz)
    except Exception as exc:  # noqa: BLE001
        unfinished.append("model_scoring")
        first_error = first_error or exc
    sanctions: dict[str, Any] = {}
    try:
        received_at = repo.call("aml_batch_received_at", {"p_tenant_id": tenant_id, "p_batch_id": batch_id})
        received_at = received_at.isoformat() if isinstance(received_at, datetime) else str(received_at)
        sanctions = screen_or_defer(repo, tenant_id, batch_id, rows, inserted, received_at,
                                    max_inline_names=max_inline_names, replayed=bool(stored.get("replayed")))
    except Exception as exc:  # noqa: BLE001
        unfinished.append("sanctions_screening")
        first_error = first_error or exc
    if unfinished:
        raise IngestError(503, {
            "message": "The batch was stored but some steps did not complete; replay the same request "
                       "(same Idempotency-Key and body) to complete them.",
            "batch_id": batch_id, "unfinished": unfinished,
        }) from first_error
    body = {
        "batch_id": stored["batch_id"], "replayed": bool(stored.get("replayed")),
        "row_count": stored["row_count"], "inserted": len(stored.get("inserted") or []),
        "duplicates": stored.get("duplicates") or [], "conflicts": stored.get("conflicts") or [],
        "sanctions": sanctions,
        **scoring,
    }
    return (200 if body["replayed"] else 201), body
