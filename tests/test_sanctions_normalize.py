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
    # Common Vietnamese given/middle names like "Ba", "An", "Sa", "Cơ", "Cô" should never be stripped
    assert tokenize("Nguyễn Văn Ba") == ["nguyen", "van", "ba"]
    assert tokenize("Trần Bá Dương") == ["tran", "ba", "duong"]
    assert tokenize("Nguyễn Văn Sa") == ["nguyen", "van", "sa"]
    assert tokenize("Nguyễn Văn Sa", entity_type="individual") == ["nguyen", "van", "sa"]
    assert tokenize("Nguyễn Văn Cơ") == ["nguyen", "van", "co"]
    assert tokenize("Nguyễn Thị Cô", entity_type="individual") == ["nguyen", "thi", "co"]


def test_per_entity_type_normalization_preserves_individual_ag_and_initials():
    # Tuareg "Ag" personal name tokens must never be stripped for individuals or unknown entity_type
    assert canonical_sorted_name("HITTA, Sidan Ag", entity_type="individual") == (
        canonical_sorted_name("Sidan Ag Hitta", entity_type="individual")
    )
    assert tokenize("HITTA, Sidan Ag", entity_type="individual") == ["hitta", "sidan", "ag"]
    assert canonical_sorted_name("GHALI, Iyad ag", entity_type="individual") == (
        canonical_sorted_name("IYAD AG GHALI", entity_type="individual")
    )
    assert canonical_sorted_name("MOUSSA, Bah Ag", entity_type="individual") == (
        canonical_sorted_name("BAH AG MOUSSA", entity_type="individual")
    )
    # Personal initials "S. A." must not be stripped
    assert tokenize("S. A. Rahman", entity_type="individual") == ["s", "a", "rahman"]
    assert tokenize("S. A. Rahman") == ["s", "a", "rahman"]
    # Entity-only trailing short suffix works when entity_type="entity"
    assert tokenize("ACME TRADING AG", entity_type="entity") == ["acme", "trading"]
    assert tokenize("ACME TRADING S.A.", entity_type="entity") == ["acme", "trading"]


def test_compound_corporate_suffixes_and_acronym_protection():
    # S.A. DE C.V. and compound Latin-American corporate suffixes stripped cleanly for entities
    assert normalize_name(
        "PROLIMPH QUIMICOS EN GENERAL, S.A. DE C.V.", entity_type="entity"
    ) == "prolimph quimicos en general"
    assert normalize_name(
        "GEX EXPLORE S. DE R.L. DE C.V.", entity_type="entity"
    ) == "gex explore"
    assert normalize_name(
        "GRUPO MINERO BARRA PACIFICO, S.A.P.I. DE C.V.", entity_type="entity"
    ) == "grupo minero barra pacifico"
    assert normalize_name("AVIANDINA S.A.C.", entity_type="entity") == "aviandina"
    # Mid-acronym S.A. inside M.A.T.S.A. must NOT be corrupted while trailing S.A. DE C.V. is stripped
    assert tokenize("M.A.T.S.A. S.A. DE C.V.", entity_type="entity") == ["m", "a", "t", "s", "a"]
    # Bare S.A.S. E.U. must not collapse to corrupted fragments
    assert tokenize("S.A.S. E.U.", entity_type="entity") == ["s", "a", "s", "e", "u"]
    assert normalize_name("ACME GROUP S.A.S. E.U.", entity_type="entity") == "acme group"


def test_unicode_original_script_preserved_and_latin_key_separate():
    from aml_sanctions.normalize import normalize_latin

    # Arabic and Cyrillic original-script names must NOT vanish to empty strings
    ar = "صدام حسين التكريتي"
    assert normalize_name(ar, entity_type="individual") == ar
    assert tokenize(ar, entity_type="individual") == ["صدام", "حسين", "التكريتي"]
    assert normalize_latin(ar) == ""

    cyr = "Иван Петров"
    assert normalize_name(cyr, entity_type="individual") == "иван петров"
    assert normalize_latin(cyr) == ""

    # Latin names produce identical Latin and Unicode keys
    assert normalize_latin("Đỗ Phi Khánh", entity_type="individual") == "do phi khanh"


def test_left_single_quote_apostrophe_not_splitting_arabic_transliteration():
    # U+2018 (‘) appears in UN Arabic transliterations like al-Sha‘iri
    assert tokenize("Husayn al-Salihin Salih al-Sha\u2018iri", entity_type="individual") == [
        "husayn",
        "al",
        "salihin",
        "salih",
        "al",
        "shairi",
    ]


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


@pytest.mark.parametrize("name", ["Сергей Андреевич", "أحمد آل خليفة", "Їжак Ёлкин", "Nguyễn Đức", "김정은"])
def test_equivalent_unicode_encodings_give_the_same_key(name: str):
    """UN names hold letters such as й precomposed; a caller may send them decomposed (NFD)."""
    import unicodedata

    nfc, nfd = unicodedata.normalize("NFC", name), unicodedata.normalize("NFD", name)
    assert nfc != nfd
    assert tokenize(nfd) == tokenize(nfc) and strip_diacritics(nfd) == strip_diacritics(nfc)
