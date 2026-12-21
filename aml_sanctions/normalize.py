"""Name normalisation and tokenisation for sanctions screening.

Rules:
1. Map non-decomposable Latin letters first (Vietnamese ``đ``/``Đ`` -> ``d``,
   plus standard European Latin letters such as ``ł``, ``ø``, ``ß``).
2. Unicode NFKD decomposition and strip combining diacritical marks (``Mn``).
3. Lowercase, drop apostrophes in-word, replace remaining punctuation with
   spaces, and collapse whitespace.
4. For matching only, remove a small, documented list of honorifics and
   corporate legal suffixes (including Vietnamese ``CONG TY``, ``TNHH``,
   ``CO., LTD``, ``JSC``). Never return an empty result if stripping would
   consume all tokens.
5. Tokenise and expose sorted token forms so token order (e.g., Vietnamese
   family-name-first vs Western given-name-first) does not affect matching.
"""

from __future__ import annotations

import re
import unicodedata

# Characters that do not decompose to ASCII base letters under Unicode NFKD.
_SPECIAL_LATIN_MAP: dict[str, str] = {
    "đ": "d",
    "Đ": "d",
    "ð": "d",
    "Ð": "d",
    "ł": "l",
    "Ł": "l",
    "ø": "o",
    "Ø": "o",
    "ß": "ss",
    "æ": "ae",
    "Æ": "ae",
    "œ": "oe",
    "Œ": "oe",
    "þ": "th",
    "Þ": "th",
}
_SPECIAL_LATIN_TABLE = str.maketrans(_SPECIAL_LATIN_MAP)

_APOSTROPHE_RE = re.compile(r"['’`ʼ]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Small, documented multi-word legal phrases stripped for matching only.
# Ordered longest-first so compound Vietnamese/international forms match cleanly.
MULTI_WORD_LEGAL_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("cong", "ty", "trach", "nhiem", "huu", "han"),
    ("cong", "ty", "co", "phan"),
    ("cong", "ty", "tnhh", "mtv"),
    ("cong", "ty", "tnhh"),
    ("cong", "ty"),
    ("limited", "liability", "company"),
    ("joint", "stock", "company"),
    ("joint", "stock"),
    ("co", "phan"),
    ("tnhh", "mtv"),
    ("co", "ltd"),
    ("pte", "ltd"),
    ("sdn", "bhd"),
    ("s", "a", "r", "l"),
    ("p", "j", "s", "c"),
    ("p", "l", "c"),
    ("l", "l", "c"),
    ("j", "s", "c"),
    ("s", "a"),
    ("b", "v"),
    ("n", "v"),
)

# Unambiguous single-token corporate legal suffixes stripped anywhere for matching.
LEGAL_SUFFIXES: frozenset[str] = frozenset(
    {
        "tnhh",
        "jsc",
        "cty",
        "ltd",
        "limited",
        "llc",
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "plc",
        "company",
        "gmbh",
        "sarl",
        "pjsc",
        "ojsc",
        "fzco",
        "fze",
        "dmcc",
        "bhd",
        "ooo",
        "zao",
    }
)

# Short 2-letter legal suffixes stripped only when trailing (and not the sole token)
# to avoid stripping personal name tokens such as "Co", "Sa", or "Ag" in names.
TRAILING_SHORT_LEGAL_SUFFIXES: frozenset[str] = frozenset(
    {
        "co",
        "sa",
        "ag",
        "bv",
        "nv",
        "lp",
        "kk",
        "ao",
    }
)

# Small, documented list of unambiguous personal honorifics stripped for matching.
HONORIFICS: frozenset[str] = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "miss",
        "dr",
        "prof",
        "sir",
        "madam",
        "sheikh",
        "shaikh",
        "shaykh",
        "haji",
        "hajji",
    }
)


def strip_diacritics(text: str) -> str:
    """Fold Vietnamese ``đ``/``Đ`` (and similar Latin strokes) and strip NFKD marks."""
    if not text:
        return ""
    folded = text.translate(_SPECIAL_LATIN_TABLE)
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def normalize_basic(text: str) -> str:
    """Normalise text without removing honorifics or legal suffixes."""
    cleaned = strip_diacritics(text).lower()
    cleaned = _APOSTROPHE_RE.sub("", cleaned)
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _strip_multi_word_phrases(tokens: list[str]) -> list[str]:
    result = list(tokens)
    for phrase in MULTI_WORD_LEGAL_SUFFIXES:
        plen = len(phrase)
        if len(result) < plen:
            continue
        out: list[str] = []
        i = 0
        while i < len(result):
            if tuple(result[i : i + plen]) == phrase:
                i += plen
            else:
                out.append(result[i])
                i += 1
        result = out
    return result


def strip_affixes_from_tokens(tokens: list[str]) -> list[str]:
    """Remove documented honorifics and legal suffixes from a token list.

    If stripping would remove every token, the original tokens are preserved.
    """
    if not tokens:
        return []

    filtered = _strip_multi_word_phrases(tokens)
    filtered = [
        tok
        for tok in filtered
        if tok not in HONORIFICS and tok not in LEGAL_SUFFIXES
    ]
    while len(filtered) > 1 and filtered[-1] in TRAILING_SHORT_LEGAL_SUFFIXES:
        filtered.pop()

    return filtered if filtered else list(tokens)


def tokenize(text: str, *, strip_affixes: bool = True) -> list[str]:
    """Normalise ``text`` and split into tokens."""
    basic = normalize_basic(text)
    if not basic:
        return []
    tokens = basic.split(" ")
    if strip_affixes:
        return strip_affixes_from_tokens(tokens)
    return tokens


def normalize_name(text: str, *, strip_affixes: bool = True) -> str:
    """Normalise a personal, company, vessel, or aircraft name for matching."""
    return " ".join(tokenize(text, strip_affixes=strip_affixes))


def canonical_sorted_name(text: str, *, strip_affixes: bool = True) -> str:
    """Return a token-order-invariant normalised form (tokens sorted alphabetically)."""
    tokens = tokenize(text, strip_affixes=strip_affixes)
    if not tokens:
        return ""
    return " ".join(sorted(tokens))


_MONTH_MAP: dict[str, str] = {
    "jan": "01",
    "january": "01",
    "feb": "02",
    "february": "02",
    "mar": "03",
    "march": "03",
    "apr": "04",
    "april": "04",
    "may": "05",
    "jun": "06",
    "june": "06",
    "jul": "07",
    "july": "07",
    "aug": "08",
    "august": "08",
    "sep": "09",
    "sept": "09",
    "september": "09",
    "oct": "10",
    "october": "10",
    "nov": "11",
    "november": "11",
    "dec": "12",
    "december": "12",
}
_DMY_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_MY_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_YEAR_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")


def normalize_date_text(raw: str) -> str | None:
    """Normalise a date string into ``YYYY-MM-DD``, ``YYYY-MM``, or ``YYYY``."""
    text = raw.strip()
    if not text:
        return None
    iso_m = _ISO_DATE_RE.search(text)
    if iso_m:
        return f"{iso_m.group(1)}-{iso_m.group(2)}-{iso_m.group(3)}"
    dmy_m = _DMY_RE.search(text)
    if dmy_m:
        day = int(dmy_m.group(1))
        month = _MONTH_MAP.get(dmy_m.group(2).lower())
        year = dmy_m.group(3)
        if month and 1 <= day <= 31:
            return f"{year}-{month}-{day:02d}"
    my_m = _MY_RE.search(text)
    if my_m:
        month = _MONTH_MAP.get(my_m.group(1).lower())
        year = my_m.group(2)
        if month:
            return f"{year}-{month}"
    y_m = _YEAR_RE.search(text)
    if y_m:
        return y_m.group(1)
    return None
