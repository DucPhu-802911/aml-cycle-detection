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
