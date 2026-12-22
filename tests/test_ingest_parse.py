"""Unit tests for api.aml_service.ingest.parse_json_payload (no database)."""
from __future__ import annotations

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
