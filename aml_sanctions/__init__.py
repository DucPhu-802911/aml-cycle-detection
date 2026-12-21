"""Pure-Python sanctions screening library (OFAC SDN + UN Security Council).

Uses only official public lists allowing commercial use:
- OFAC SDN (``sdn.csv``, ``alt.csv``, ``add.csv``)
- UN Security Council consolidated list (``consolidated.xml``)
"""

from aml_sanctions.config import SanctionsConfig, load_config
from aml_sanctions.match import Hit, SanctionsScreener, get_default_screener, screen
from aml_sanctions.normalize import (
    HONORIFICS,
    LEGAL_SUFFIXES,
    MULTI_WORD_LEGAL_SUFFIXES,
    TRAILING_DOTTED_LEGAL_SUFFIXES,
    TRAILING_SHORT_LEGAL_SUFFIXES,
    canonical_sorted_name,
    normalize_basic,
    normalize_latin,
    normalize_name,
    strip_diacritics,
    tokenize,
)

__all__ = [
    "HONORIFICS",
    "LEGAL_SUFFIXES",
    "MULTI_WORD_LEGAL_SUFFIXES",
    "TRAILING_DOTTED_LEGAL_SUFFIXES",
    "TRAILING_SHORT_LEGAL_SUFFIXES",
    "Hit",
    "SanctionsConfig",
    "SanctionsScreener",
    "canonical_sorted_name",
    "get_default_screener",
    "load_config",
    "normalize_basic",
    "normalize_latin",
    "normalize_name",
    "screen",
    "strip_diacritics",
    "tokenize",
]
