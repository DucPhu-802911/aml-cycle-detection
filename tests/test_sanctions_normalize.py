"""Unit tests for aml_sanctions.normalize."""

from __future__ import annotations

import pytest

from aml_sanctions.normalize import (
    HONORIFICS,
    LEGAL_SUFFIXES,
    canonical_sorted_name,
    normalize_basic,
    normalize_name,
    strip_diacritics,
    tokenize,
)


def test_vietnamese_diacritics_and_d_stroke():
    assert strip_diacritics("Đỗ Phi Khánh") == "do Phi Khanh"
    assert strip_diacritics("đặng thanh tùng") == "dang thanh tung"
    assert normalize_name("Nguyễn Văn Đức") == "nguyen van duc"
    assert normalize_name("ĐỖ PHI KHÁNH") == "do phi khanh"
    assert normalize_name("Hoàng Minh Quang") == "hoang minh quang"
    assert normalize_name("Trường Phát Lộc") == "truong phat loc"


def test_punctuation_and_whitespace_collapse():
    assert normalize_basic("  AL-QA'IDA / (TEST),  INC.  ") == "al qaida test inc"
    assert normalize_name("NGAN HANG LIEN DOANH VIET- NGA") == "ngan hang lien doanh viet nga"
    assert normalize_name("Ch'oe So’k Min") == "choe sok min"


def test_legal_suffixes_and_honorifics_stripped_for_matching():
    assert normalize_name("Công ty TNHH Thịnh Cường") == "thinh cuong"
    assert normalize_name("THINH CUONG CO., LTD.") == "thinh cuong"
    assert normalize_name("THINH CUONG COMPANY LIMITED") == "thinh cuong"
    assert normalize_name("Công ty Cổ phần Vận tải Quốc Việt") == "van tai quoc viet"
    assert normalize_name("Quốc Việt Marine Transport JSC") == "quoc viet marine transport"
    assert normalize_name("Mr. Mohsen Asadi") == "mohsen asadi"
    assert normalize_name("Dr. Frank Kakorere") == "frank kakorere"
    assert normalize_name("Shaykh Aminullah") == "aminullah"


def test_strip_affixes_can_be_disabled_and_never_returns_empty():
    assert normalize_name("Công ty TNHH Thịnh Cường", strip_affixes=False) == (
        "cong ty tnhh thinh cuong"
    )
    # Guard: a name consisting solely of legal suffixes must not collapse to empty string
    assert normalize_name("Company Limited") == "company limited"
    assert normalize_name("JSC") == "jsc"


def test_vietnamese_personal_name_tokens_not_mistaken_for_suffixes():
    # Common Vietnamese given/middle names like "Ba", "An", "Sa" should never be stripped
    assert tokenize("Nguyễn Văn Ba") == ["nguyen", "van", "ba"]
    assert tokenize("Trần Bá Dương") == ["tran", "ba", "duong"]


def test_token_order_invariance():
    assert canonical_sorted_name("HOANG, Minh Quang") == canonical_sorted_name("Hoàng Minh Quang")
    assert canonical_sorted_name("HOANG, Minh Quang") == canonical_sorted_name("Minh Quang Hoang")
    assert canonical_sorted_name("Đỗ Phi Khánh") == canonical_sorted_name("DO, Phi Khanh")
    assert canonical_sorted_name("Phi Khanh Do") == canonical_sorted_name("DO, Phi Khanh")


def test_documented_affix_sets_remain_small():
    assert "tnhh" in LEGAL_SUFFIXES
    assert "jsc" in LEGAL_SUFFIXES
    assert "mr" in HONORIFICS
    assert len(LEGAL_SUFFIXES) <= 30
    assert len(HONORIFICS) <= 20


@pytest.mark.parametrize("blank", ["", "   ", "---", ".,!"])
def test_blank_or_punctuation_only_returns_empty(blank: str):
    assert normalize_name(blank) == ""
    assert tokenize(blank) == []
