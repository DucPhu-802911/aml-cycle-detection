"""Unit tests for api.aml_service.ingest.parse_json_payload (no database)."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from api.aml_service.ingest import IngestError, parse_json_payload


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_non_standard_json_constants_are_422_not_strings(token):
    with pytest.raises(IngestError) as exc:
        parse_json_payload(f'[{{"external_id": {token}}}]'.encode())
    assert exc.value.status == 422 and token in str(exc.value.detail)


def test_an_integer_over_the_digit_limit_is_422_not_500():
    with pytest.raises(IngestError) as exc:
        parse_json_payload(b'[{"amount": ' + b"9" * 5000 + b"}]")
    assert exc.value.status == 422


def test_floats_stay_exact_decimals():
    assert parse_json_payload(b'{"transactions": [{"amount": 0.1}]}') == [{"amount": Decimal("0.1")}]


# -- validate_rows (T3 follow-up) ------------------------------------------------------------------
from datetime import datetime, timezone  # noqa: E402

from api.aml_service.ingest import validate_rows  # noqa: E402

_NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)


def _row(**over):
    row = {"external_id": "T1", "ts": "2026-12-01T09:00:00+07:00", "from_account": "A1", "to_account": "B1",
           "amount": "1500000", "currency": "VND", "payment_format": "Wire"}
    row.update(over)
    return row


def _errors(rows):
    with pytest.raises(IngestError) as exc:
        validate_rows(rows, _NOW)
    assert exc.value.status == 422
    return exc.value.detail["errors"]


@pytest.mark.parametrize("ts", [
    "2026-12-01T09:00:00.0000001+07:00",   # 100 ns: fromisoformat would truncate it to a whole second
    "2026-12-01T09:00:00.000000900Z",
    "2026-12-01T09:00:00,0000005+07:00",
])
def test_fractions_beyond_microseconds_reject_the_whole_batch(ts):
    errs = _errors([_row(external_id="OK"), _row(ts=ts)])
    assert [(e["row"], e["field"]) for e in errs] == [(1, "ts")] and "whole seconds" in errs[0]["message"]


def test_an_all_zero_fraction_is_a_whole_second():
    assert validate_rows([_row(ts="2026-12-01T09:00:00.000000000+07:00")], _NOW)[0]["ts"] == "2026-12-01T09:00:00+07:00"


@pytest.mark.parametrize("ts", ["0001-01-03T00:00:00+00:00", "0999-06-01T00:00:00+00:00",
                                "1969-12-31T23:59:59Z", "1970-01-01T06:59:59+07:00", "0001-01-01T00:00:00+05:00"])
def test_timestamps_before_1970_are_rejected(ts):
    errs = _errors([_row(ts=ts)])
    assert errs[0]["field"] == "ts" and "1970" in errs[0]["message"]


def test_the_epoch_itself_is_accepted():
    assert validate_rows([_row(ts="1970-01-01T07:00:00+07:00")], _NOW)[0]["ts"] == "1970-01-01T07:00:00+07:00"


@pytest.mark.parametrize("field", ["external_id", "from_account", "to_account", "counterparty_name",
                                   "payment_format", "counterparty_country", "amount"])
def test_nul_in_any_text_field_is_422(field):
    errs = _errors([_row(**{field: _row().get(field, "X") + "\x00"})])
    assert any(e["field"] == field and "NUL" in e["message"] for e in errs)


# -- parse_csv_payload: bounded work (T3 follow-up) -----------------------------------------------
import csv as _csv  # noqa: E402

_real_reader = _csv.reader

from api.aml_service import ingest as _ingest_mod  # noqa: E402
from api.aml_service.ingest import MAX_BATCH_ROWS, MAX_ERRORS, parse_csv_payload  # noqa: E402

_HEADER = "external_id,ts,from_account,to_account,amount,currency\n"


class _CountingReader:
    """Wraps csv.reader and counts the records the parser pulls."""

    pulled = 0

    def __init__(self, *args, **kwargs):
        self._it = _real_reader(*args, **kwargs)
        type(self).pulled = 0

    def __iter__(self):
        return self

    def __next__(self):
        row = next(self._it)
        type(self).pulled += 1
        return row

    @property
    def line_num(self):
        return self._it.line_num


def test_an_oversized_csv_is_413_after_reading_one_row_past_the_limit(monkeypatch):
    monkeypatch.setattr(_ingest_mod.csv, "reader", _CountingReader)
    n = MAX_BATCH_ROWS * 4
    body = _HEADER + "".join(f"C{i},2026-12-01T09:00:00+07:00,A,B,1,VND\n" for i in range(n))
    with pytest.raises(IngestError) as exc:
        parse_csv_payload(body.encode())
    assert exc.value.status == 413
    assert _CountingReader.pulled == MAX_BATCH_ROWS + 2  # header + limit + the first row past it


def test_rows_past_the_limit_are_never_parsed():
    # A broken quote after the limit would be a 422 if the whole file were parsed first.
    body = _HEADER + "".join(f"C{i},2026-12-01T09:00:00+07:00,A,B,1,VND\n" for i in range(MAX_BATCH_ROWS + 1))
    body += '"unterminated,2026\n'
    with pytest.raises(IngestError) as exc:
        parse_csv_payload(body.encode())
    assert exc.value.status == 413


def test_malformed_rows_keep_at_most_max_errors():
    body = _HEADER + "X,1\n" * (MAX_ERRORS * 30)
    with pytest.raises(IngestError) as exc:
        parse_csv_payload(body.encode())
    assert exc.value.status == 422
    errs = exc.value.detail["errors"]
    assert len(errs) == MAX_ERRORS and errs[0]["line"] == 2 and errs[-1]["line"] == MAX_ERRORS + 1


def test_a_csv_at_the_limit_is_accepted_and_blank_lines_do_not_count():
    body = _HEADER + "\n" + "".join(f"C{i},2026-12-01T09:00:00+07:00,A,B,1,VND\n\n" for i in range(MAX_BATCH_ROWS))
    rows = parse_csv_payload(body.encode())
    assert len(rows) == MAX_BATCH_ROWS and rows[0]["external_id"] == "C0"


# -- UTC windows, local hour (T3 follow-up) --------------------------------------------------------
def test_scorer_windows_use_utc_and_only_the_hour_is_local():
    from zoneinfo import ZoneInfo

    from api import scorer
    from pipeline.tx_features import FEATURE_NAMES, compute_features_from_rows

    def row(tx_id, ts, hist):
        return {"tx_id": tx_id, "timestamp": ts, "from_bank": "b1", "from_account": "A", "to_bank": "b2",
                "to_account": "B", "amount_paid": 100.0, "payment_currency": "Euro", "amount_received": 100.0,
                "receiving_currency": "Euro", "payment_format": "ACH", "is_history": hist}

    # Europe/Berlin: 00:30Z is 02:30 CEST, 01:10Z is 02:10 CET (the offset changes at 01:00Z).
    tuples, meta, _ = scorer.validate_and_prepare(
        [row("T", "2026-10-25 01:10:00", False)], [row("H", "2026-10-25 00:30:00", True)], ZoneInfo("Europe/Berlin"))
    assert [t[-1] for t in tuples] == [2, 2]
    ids, X = compute_features_from_rows(tuples)
    t = dict(zip(FEATURE_NAMES, X[list(ids).index(meta[0]["internal_row_id"])]))
    assert t["hour_of_day"] == 2 and t["src_out_cnt_1h"] == 2
    # Without a zone the scorer is unchanged: the hour is the timestamp's own hour.
    tuples, _, _ = scorer.validate_and_prepare([row("T", "2026-10-25 01:10:00", False)], [])
    ids, X = compute_features_from_rows(tuples)
    assert dict(zip(FEATURE_NAMES, X[0]))["hour_of_day"] == 1


@pytest.mark.parametrize("field", ["external_id", "from_account", "counterparty_name"])
def test_an_unpaired_surrogate_is_422_not_a_database_error(field):
    """JSON may escape half a character ("\\ud800"); PostgreSQL cannot store it."""
    rows = parse_json_payload(json.dumps([_row(**{field: "x\ud800"})]).encode())
    errs = _errors(rows)
    assert [e["field"] for e in errs] == [field] and "surrogate" in errs[0]["message"]


def test_an_unknown_field_name_never_breaks_the_error_response():
    errs = _errors([_row(**{"bad\ud800": 1})])
    json.dumps(errs, ensure_ascii=False).encode("utf-8")  # as the JSON response encodes it


def test_a_surrogate_pair_is_an_ordinary_character():
    raw = json.dumps([_row(counterparty_name="Shop \U0001F600")]).encode()
    assert validate_rows(parse_json_payload(raw), _NOW)[0]["counterparty_name"] == "Shop \U0001F600"


def test_deeply_nested_json_is_a_422():
    from api.aml_service import ingest

    with pytest.raises(ingest.IngestError) as err:
        ingest.parse_json_payload(b"[" * 100_000)
    assert err.value.status == 422
